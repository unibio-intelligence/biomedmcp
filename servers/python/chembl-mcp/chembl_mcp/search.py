"""Qualified ChEMBL descriptor and activity pages for public research."""

import asyncio
import json
import math
import re
from collections import defaultdict

from fastmcp.exceptions import ToolError

from biomedmcp.decoding import retained_provider_error
from biomedmcp.errors import ResearchError
from biomedmcp.native.shapes import collection, invalid_shape
from biomedmcp.pagination import ProviderPage, page_payload
from biomedmcp.public_release import gated

from .properties import number

ACCESSION = r"CHEMBL[1-9][0-9]*"
ACTIVITY_OPERATIONS = {"search_bioactivities", "compare_compound_activities"}
SEARCH_OPERATIONS = {*ACTIVITY_OPERATIONS, "advanced_property_search"}
PROPERTY_BOUNDS = {
    "min_mw": ("full_mwt", "gte"), "max_mw": ("full_mwt", "lte"),
    "min_logp": ("alogp", "gte"), "max_logp": ("alogp", "lte"),
    "max_hbd": ("hbd", "lte"), "max_hba": ("hba", "lte"),
}
DESCRIPTOR_COUNTS = {"hbd", "hba", "num_ro5_violations"}
WINDOW = 25
MAX_OFFSET = 100_000


def invalid(message):
    raise ResearchError("invalid_parameters", message)


def bounds(params, lower, upper, *, nonnegative=False):
    low, high = params.get(lower), params.get(upper)
    for value in (low, high):
        if value is not None and (
            type(value) not in (int, float) or abs(value) > 1e20 or not math.isfinite(value)
            or nonnegative and value < 0
        ):
            invalid("Use finite numeric bounds in the supported range.")
    if low is not None and high is not None and low > high:
        invalid("The minimum must be less than or equal to the maximum.")


def validate(operation, params):
    if operation != "compare_compound_activities" and (
        not 1 <= params.get("limit", WINDOW) <= WINDOW or not 0 <= params.get("offset", 0) <= MAX_OFFSET
    ):
        invalid("Use a page size of 1–25 and an offset from 0 to 100000.")
    if operation == "advanced_property_search":
        bounds(params, "min_mw", "max_mw", nonnegative=True)
        bounds(params, "min_logp", "max_logp")
        if any(params.get(key) is not None and not 0 <= params[key] <= 1000 for key in ("max_hbd", "max_hba")):
            invalid("Use a hydrogen-bond count between 0 and 1000.")
        if not params.get("ro5_compliant") and all(params.get(key) is None for key in PROPERTY_BOUNDS):
            invalid("Select at least one descriptor filter.")
        return
    if not re.fullmatch(ACCESSION, params.get("target_chembl_id") or ""):
        invalid("Use one exact human ChEMBL target accession.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _/.-]{0,31}", params.get("activity_type") or ""):
        invalid("Supply one exact standardized activity type such as IC50.")
    if operation == "compare_compound_activities":
        ids = params.get("molecule_chembl_ids", [])
        if not 2 <= len(ids) <= 5 or len(set(ids)) != len(ids) or any(not re.fullmatch(ACCESSION, x) for x in ids):
            invalid("Select two to five distinct ChEMBL compound accessions.")
        return
    for field in ("molecule_chembl_id", "assay_chembl_id"):
        if params.get(field) is not None and not re.fullmatch(ACCESSION, params[field]):
            invalid("Use exact ChEMBL compound and assay accessions.")
    bounds(params, "min_value", "max_value")
    units = params.get("units")
    if units is not None and (not units.strip() or len(units) > 32 or not units.isprintable()):
        invalid("Use exact standardized measurement units.")
    if not units and any(params.get(key) is not None for key in ("min_value", "max_value")):
        invalid("Numeric activity bounds require explicit standardized units.")


def page_rows(payload, key, limit, offset):
    rows = collection(payload, (key,))
    meta = payload.get("page_meta")
    if not isinstance(meta, dict):
        invalid_shape()
    total = meta.get("total_count")
    if (type(total) is not int or total < 0 or meta.get("offset") != offset
            or len(rows) != min(limit, max(0, total - offset))):
        invalid_shape()
    return rows, total


def make_page(rows, total, offset):
    end = offset + len(rows)
    exhausted = end >= total
    bounded = not exhausted and end > MAX_OFFSET
    result = page_payload(
        rows, raw_count=len(rows), total=total, exhausted=exhausted or bounded,
        next_offset=None if exhausted or bounded else end,
        exhaustion_basis="bounded_snapshot" if bounded else "total",
    )
    result["pagination"] = ProviderPage.model_validate(result["_provider_page"]).public_metadata()
    if bounded:
        result["section_outcomes"] = {"coverage": "partial"}
        result["warnings"] = ["The provider has more records beyond the supported offset."]
    return result


def checked_number(value, *, integer=False):
    try:
        return number(value, integer=integer)
    except ValueError:
        invalid_shape()


def matches(value, expected, relation):
    return value is not None and (value >= expected if relation == "gte" else value <= expected)


async def property_page(request, identity, version, params):
    limit, offset = params.get("limit", WINDOW), params.get("offset", 0)
    restrictions = {
        (field, relation): params[name] for name, (field, relation) in PROPERTY_BOUNDS.items()
        if params.get(name) is not None
    }
    if params.get("ro5_compliant"):
        restrictions["num_ro5_violations", "lte"] = 1
    wire = {f"molecule_properties__{field}__{relation}": value for (field, relation), value in restrictions.items()}
    payload = await request("molecule", {**wire, "limit": limit, "offset": offset, "order_by": "molecule_chembl_id"})
    rows, total = page_rows(payload, "molecules", limit, offset)
    records = []
    for row in rows:
        compound = identity(row, version)
        raw = row.get("molecule_properties")
        if not isinstance(raw, dict) or (compound.get("pref_name") is not None and not isinstance(compound["pref_name"], str)):
            invalid_shape()
        values = {
            field: checked_number(raw.get(field), integer=field in DESCRIPTOR_COUNTS)
            for field in ("full_mwt", "alogp", "hbd", "hba", "num_ro5_violations")
        }
        if (any(values[field] is not None and values[field] < 0 for field in DESCRIPTOR_COUNTS)
                or values["full_mwt"] is not None and values["full_mwt"] <= 0
                or values["num_ro5_violations"] is not None and values["num_ro5_violations"] > 4
                or any(not matches(values[field], expected, relation)
                       for (field, relation), expected in restrictions.items())):
            invalid_shape()
        records.append({"id": compound["molecule_chembl_id"], "url": compound["url"],
                        "name": compound.get("pref_name"), "descriptors": values})
    if len({row["id"] for row in records}) != len(records):
        invalid_shape()
    return {**make_page(records, total, offset),
            "descriptor_units": {"full_mwt": "g/mol", "alogp": "dimensionless", "hbd": "count", "hba": "count",
                                 "num_ro5_violations": "count"}}


async def require_human_target(request, target):
    row = await request("target", chembl_id=target)
    if not isinstance(row, dict) or row.get("target_chembl_id") != target:
        invalid_shape()
    if row.get("tax_id") != 9606 or row.get("organism") != "Homo sapiens":
        raise gated("chembl", message="Public activity routes serve exact human targets.")


async def activity_page(request, params, *, exact=False):
    limit, offset = params.get("limit", WINDOW), params.get("offset", 0)
    selectors = {
        key: params[key] for key in ("target_chembl_id", "molecule_chembl_id", "assay_chembl_id")
        if params.get(key) is not None
    }
    selectors.update(standard_type=params["activity_type"], target_organism="Homo sapiens")
    if params.get("units") is not None:
        selectors["standard_units"] = params["units"]
    limits = {relation: params[key] for key, relation in (("min_value", "gte"), ("max_value", "lte"))
              if params.get(key) is not None}
    if exact or limits:
        selectors["standard_relation"] = "="
        selectors["standard_value__isnull"] = "false"
    wire = {**selectors, **{f"standard_value__{op}": value for op, value in limits.items()}}
    payload = await request("activity", {**wire, "limit": limit, "offset": offset, "order_by": "activity_id"})
    rows, total = page_rows(payload, "activities", limit, offset)
    records = []
    for row in rows:
        if any(row.get(key) != val for key, val in selectors.items() if not key.endswith("__isnull")):
            invalid_shape()
        keys = ("molecule_chembl_id", "assay_chembl_id", "document_chembl_id")
        if any(not isinstance(row.get(key), str) or not re.fullmatch(ACCESSION, row[key]) for key in keys[:2]):
            invalid_shape()
        doc = row.get("document_chembl_id")
        activity_id = row.get("activity_id")
        if ((doc is not None and (not isinstance(doc, str) or not re.fullmatch(ACCESSION, doc)))
                or type(activity_id) is not int or activity_id < 1):
            invalid_shape()
        value = checked_number(row.get("standard_value"))
        units, relation = row.get("standard_units"), row.get("standard_relation")
        if (units is not None and (not isinstance(units, str) or len(units) > 64)
                or relation is not None and relation not in ("=", "<", ">", "<=", ">=", "~")
                or any(not matches(value, expected, op) for op, expected in limits.items())):
            invalid_shape()
        if exact and value is None:
            invalid_shape()
        records.append({
            "id": activity_id, **{key: row.get(key) for key in keys},
            "target_chembl_id": selectors["target_chembl_id"], "standard_type": selectors["standard_type"],
            "standard_units": units, "standard_relation": relation, "standard_value": value,
            "url": f"https://www.ebi.ac.uk/chembl/explore/assay/{row['assay_chembl_id']}",
        })
    if len({row["id"] for row in records}) != len(records):
        invalid_shape()
    return make_page(records, total, offset)


async def compare_activities(request, params):
    compounds = params["molecule_chembl_ids"]
    selectors = {key: params[key] for key in ("target_chembl_id", "activity_type")}

    async def acquire(compound):
        try:
            async with asyncio.timeout(15):
                return await activity_page(
                    request, {**selectors, "molecule_chembl_id": compound}, exact=True,
                ), None
        except TimeoutError:
            return None, ResearchError("source_timeout", "ChEMBL did not respond in time.", retryable=True)
        except ResearchError as exc:
            return None, exc
        except ToolError as exc:
            try:
                return None, retained_provider_error(json.loads(str(exc)))
            except ValueError:
                return None, ResearchError("upstream_error", "ChEMBL returned an unreadable error.", retryable=True)

    windows = await asyncio.gather(*(acquire(compound) for compound in compounds))
    failures = [error for _, error in windows if error is not None]
    if len(failures) == len(windows):
        # No compound was read, so an empty comparison would misstate the provider failure as absence.
        codes = {error.code for error in failures}
        raise ResearchError(
            codes.pop() if len(codes) == 1 else "source_unavailable",
            "ChEMBL activities could not be read for any requested compound.",
            retryable=any(error.retryable for error in failures),
        )
    grouped = defaultdict(list)
    statuses, coverage, unmatched = {}, {}, []
    for compound, (page, error) in zip(compounds, windows, strict=True):
        if error:
            statuses[compound] = {"outcome": "unavailable", "code": error.code}
            continue
        records = page["records"]
        provider = page["_provider_page"]
        coverage[compound] = {"returned": len(records), "provider_total": provider["total"],
                              "window_exhausted": provider["exhausted"]}
        statuses[compound] = {"outcome": "data" if records else "empty"}
        for row in records:
            if row["standard_units"]:
                grouped[row["assay_chembl_id"], row["standard_units"]].append(row)
            else:
                unmatched.append(row)
    comparisons = []
    for (assay_id, units), rows in grouped.items():
        if len({row["molecule_chembl_id"] for row in rows}) > 1:
            comparisons.append({"assay_chembl_id": assay_id, "standard_units": units, "records": rows})
        else:
            unmatched.extend(rows)
    return {
        "comparison_groups": comparisons, "unmatched_activities": unmatched, "compound_coverage": coverage,
        "section_outcomes": statuses, "target_chembl_id": params["target_chembl_id"],
        "standard_type": params["activity_type"],
        **({"resolution": "empty"} if all(status["outcome"] == "empty" for status in statuses.values()) else {}),
        "warnings": [
            "Only exact measurements from the same assay and units are displayed side by side.",
            "Each compound is bounded to its first 25 measurements. Unmatched rows do not establish absence.",
        ],
    }
