"""FDA Orange Book product identity and release-bound generic result windows."""

import re

from biomedmcp.errors import ResearchError, invalid_parameters
from biomedmcp.pagination import page_payload

PORTAL = "https://www.accessdata.fda.gov/scripts/cder/ob/"
APPLICATION = re.compile(r"(NDA|ANDA)\s*([0-9]{1,6})", re.IGNORECASE)
PRODUCT_FIELDS = (
    "Ingredient", "Trade_Name", "Applicant", "Dosage_Form", "Route", "Strength", "Appl_Type", "Appl_No",
    "Product_No", "TE_Code", "Approval_Date", "RLD", "RS", "Type",
)


def normalized(value):
    return " ".join(value.casefold().split())


def ingredients(value):
    return tuple(sorted(normalized(part) for part in value.split(";") if part.strip()))


def application_key(row):
    return ("NDA" if row["Appl_Type"] == "N" else "ANDA") + row["Appl_No"]


def product_order(row):
    return application_key(row), row["Product_No"], row["Strength"], row["Trade_Name"]


def release_info(frame, fallback):
    return {"source_release": frame.attrs.get("source_release", fallback), "url": PORTAL}


def exact_products(frame, field, value):
    if field == "Ingredient":
        expected = ingredients(value)
        mask = frame[field].map(lambda observed: ingredients(observed) == expected)
    else:
        mask = frame[field].map(normalized) == normalized(value)
    return frame[mask]


def product_rows(frame):
    if not {"Appl_Type", "Appl_No", "Product_No"} <= set(frame):
        raise ResearchError("invalid_source_response", "Orange Book product identifiers are unavailable.")
    extra = ("Authorized_Generic",) if "Authorized_Generic" in frame else ()
    rows = frame[[field for field in (*PRODUCT_FIELDS, *extra) if field in frame]].to_dict(orient="records")
    for row in rows:
        if row["Appl_Type"] not in {"A", "N"} or not re.fullmatch(r"[0-9]{1,6}", row["Appl_No"]):
            raise ResearchError("invalid_source_response", "Orange Book returned an invalid product application.")
        row["Appl_No"] = row["Appl_No"].zfill(6)
    return sorted(rows, key=product_order)


def applications(rows):
    groups = {}
    for row in rows:
        app = application_key(row)
        group = groups.setdefault(app, {"application_number": app, "trade_names": set(), "ingredients": set()})
        group["trade_names"].add(row["Trade_Name"])
        group["ingredients"].add(row["Ingredient"])
    return [{**group, "trade_names": sorted(group["trade_names"]), "ingredients": sorted(group["ingredients"])}
            for group in groups.values()]


def approval_products(frame, value, limit, *, fallback):
    value = value.strip()
    match = APPLICATION.fullmatch(value)
    if match and int(match[2]) != 0:
        kind, number = match[1].upper(), match[2].zfill(6)
        mask = (frame["Appl_Type"] == kind[0]) & (frame["Appl_No"].str.zfill(6) == number)
        rows = product_rows(frame[mask])
        identity = {"application_number": kind + number, "match": "exact_application"}
    else:
        # Generic (ANDA) products usually list the ingredient as their trade name, so an exact
        # ingredient set takes precedence: it contains every such product and the reference first.
        rows = product_rows(exact_products(frame, "Ingredient", value))
        if not rows and not (brands := exact_products(frame, "Trade_Name", value)).empty:
            authorities = brands[brands["RLD"] == "Yes"]
            rows = product_rows(authorities if not authorities.empty else brands)
            identity = {"trade_name": value, "match": "exact_trade_name"}
        else:
            rows.sort(key=lambda row: row.get("RLD") != "Yes")
            identity = {"ingredient": value, "match": "exact_ingredient_set"}
            if not rows and ";" not in value:
                rows = product_rows(frame[frame["Ingredient"].str.contains(value, case=False, regex=False)])
                identity["match"] = "ingredient_text_discovery"
    candidates = applications(rows)
    data = {**release_info(frame, fallback), "identity": identity, "total_found": len(rows)}
    if identity["match"] == "exact_trade_name" and len(candidates) > 1:
        return {**data, "resolution": "ambiguous", "results": [], "application_candidates": candidates[:10]}
    if len(candidates) == 1:
        data["identity"] = {**identity, **candidates[0]}
    return {**data, "results": rows[:limit], **({"resolution": "empty"} if not rows else {})}


def formulation(row):
    return tuple(normalized(row.get(key, "")) for key in ("Dosage_Form", "Route", "Strength"))


def generic_products(frame, brand, ingredient, limit, offset, release_sha256, *, fallback):
    data = release_info(frame, fallback)
    if release_sha256 is not None and release_sha256 != data["source_release"].get("sha256"):
        raise ResearchError("source_version_changed", "Orange Book changed since this page was issued. Restart the search.")
    references = []
    if brand:
        references = product_rows(exact_products(frame[frame["RLD"] == "Yes"], "Trade_Name", brand))
        candidates = applications(references)
        data["reference_drug"] = references[0]["Trade_Name"] if references else brand.strip()
        if not references:
            return {**data, "resolution": "empty", "match": "no_exact_reference_brand",
                    "generic_count": 0, "generics": [], "reference_products": []}
        if len(candidates) > 1:
            return {**data, "resolution": "ambiguous", "application_candidates": candidates[:10],
                    "generic_count": None, "generics": [], "reference_products": []}
        data["reference_application"] = candidates[0]["application_number"]
        ingredient = references[0]["Ingredient"]
    data["ingredient"] = ingredient.strip()
    data["reference_products"] = references
    reference_forms = {formulation(row) for row in references}
    matches = product_rows(exact_products(frame, "Ingredient", ingredient))
    rows = []
    for row in matches:
        authorized = normalized(str(row.pop("Authorized_Generic", ""))) in {"yes", "true"}
        if row["RLD"] == "Yes" or (references and formulation(row) not in reference_forms):
            continue
        codes = re.split(r"[;,\s]+", row.get("TE_Code", "").upper())
        if authorized or (row["Appl_Type"] == "A" and any(code.startswith("AB") for code in codes)):
            rows.append({**row, "role": "authorized_generic" if authorized else "anda_generic"})
    stop = offset + min(limit, 25)
    selected = rows[offset:offset + limit]
    exhausted = stop >= len(rows)
    page = page_payload([], raw_count=len(selected), total=len(rows), exhausted=exhausted,
                        next_offset=None if exhausted else stop, exhaustion_basis="total")
    return {
        **data, "_provider_page": page["_provider_page"], "generics": selected, "generic_count": len(rows),
        "count_unit": "FDA product rows", "match": "exact_ingredient_set",
        **({"resolution": "empty"} if not selected else {}),
    }


LOOKUP_FIELDS = ("brand_name", "ingredient")
LOOKUP_GUIDANCE = "Set exactly one nonblank field: brand_name or ingredient. Omit the other field or set it to null."


def generic_lookup_schema(schema):
    nonblank = {"type": "string", "pattern": r"\S"}
    for name in LOOKUP_FIELDS:
        schema["properties"][name]["anyOf"] = [nonblank, {"type": "null"}]
    schema["oneOf"] = [
        {"required": [selected], "properties": {
            selected: nonblank, unused: {"type": "null"},
        }}
        for selected, unused in (LOOKUP_FIELDS, reversed(LOOKUP_FIELDS))
    ]


def validate_generic_lookup(brand, ingredient):
    supplied = [value for value in (brand, ingredient) if value is not None]
    if len(supplied) != 1 or not isinstance(supplied[0], str) or not supplied[0].strip():
        raise ResearchError(
            "invalid_parameters", "Choose one Orange Book generic-equivalent lookup field.",
            correction=LOOKUP_GUIDANCE,
            details=[{"path": "$.params." + name, "constraint": "exactly_one_nonblank_lookup"} for name in LOOKUP_FIELDS],
        )


def validate_generic(brand, ingredient, limit, offset, release_sha256):
    validate_generic_lookup(brand, ingredient)
    if not 1 <= limit <= 100 or not 0 <= offset <= 100_000:
        raise invalid_parameters()
    if (offset and release_sha256 is None) or (
        release_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", release_sha256)
    ):
        raise invalid_parameters()
