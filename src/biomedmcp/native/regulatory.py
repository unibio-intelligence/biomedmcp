"""Native public EMA/WHO feed readers; no silent cross-region identity merge.

Names return candidates. EU authorisation, WHO prequalification and US approval
remain distinct regulatory facts, never a single inferred approval status.
"""

import csv
import io
import re
from datetime import datetime
from urllib.parse import urlsplit

from ..errors import ResearchError
from ..pagination import page_payload
from .http import ProviderHTTP
from .shapes import invalid_shape

EMA = "https://www.ema.europa.eu/en/documents/report/"
EMA_FEEDS = {
    "record": "medicines-output-medicines_json-report_en.json",
    "regulatory": "medicines-output-post_authorisation_json-report_en.json",
    "referrals": "referrals-output-json-report_en.json",
    "psusas": "medicines-output-periodic_safety_update_report_single_assessments-output-json-report_en.json",
    "safety": "dhpc-output-json-report_en.json",
    "shortage": "shortages-output-json-report_en.json",
}
WHO = "https://extranet.who.int/prequal/"
WHO_FEEDS = {
    "finished_pharma": (
        "medicines/prequalified/finished-pharmaceutical-products/export?page&_format=csv",
        {"WHO REFERENCE NUMBER", "INN, DOSAGE FORM AND STRENGTH", "APPLICANT"},
    ),
    "api": (
        "medicines/prequalified/active-pharmaceutical-ingredients/export?page&_format=csv",
        {"WHO PRODUCT ID", "INN", "APPLICANT ORGANIZATION"},
    ),
    "vaccine": ("vaccines/prequalified/export", {"VACCINE TYPE", "COMMERCIAL NAME", "MANUFACTURER"}),
    "ivd": (
        "vitro-diagnostics/prequalified/in-vitro-diagnostics/export?page&_format=csv",
        {"product code", "product name", "pathogen/disease/marker", "manufacturer name"},
    ),
}
EMA_PRODUCT = re.compile(r"EMEA/H/C/[0-9]+", re.IGNORECASE)
DAILYMED = "https://dailymed.nlm.nih.gov/dailymed"
SET_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.IGNORECASE)
EMA_FIELDS = {
    "name_of_medicine": "name",
    "ema_product_number": "id",
    "active_substance": "active_substance",
    "medicine_status": "medicine_status",
    "opinion_status": "opinion_status",
    "european_commission_decision_date": "european_commission_decision_date",
    "last_updated_date": "last_updated_date",
    "medicine_url": "url",
}


def public_ema(value, query, limit, offset):
    """Select human register facts before matching, caching or preserving evidence."""
    if not isinstance(value, dict) or not isinstance(value.get("meta"), dict):
        invalid_shape()
    rows, metadata = value.get("data"), value["meta"]
    release = metadata.get("timestamp")
    if (
        not isinstance(rows, list) or type(metadata.get("total_records")) is not int
        or metadata["total_records"] != len(rows) or not isinstance(release, str)
    ):
        invalid_shape()
    try:
        if datetime.fromisoformat(release).utcoffset() is None:
            invalid_shape()
    except ValueError:
        invalid_shape()
    products = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("category"), str):
            invalid_shape()
        if row["category"].casefold() != "human":
            continue
        record = {
            name: row[field] for field, name in EMA_FIELDS.items()
            if isinstance(row.get(field), str) and row[field]
        }
        product_id = record.get("id", "")
        if not EMA_PRODUCT.fullmatch(product_id) or not record.get("name"):
            invalid_shape()
        key = product_id.rsplit("/", 1)[1].lstrip("0")
        if not key or key in products:
            invalid_shape()
        try:
            url = urlsplit(record.get("url", ""))
        except ValueError:
            invalid_shape()
        if (
            url.scheme != "https" or url.netloc != "www.ema.europa.eu"
            or not url.path.startswith("/en/medicines/human/") or url.query or url.fragment
        ):
            invalid_shape()
        products[key] = record
    if EMA_PRODUCT.fullmatch(query.strip()):
        key = query.strip().rsplit("/", 1)[1].lstrip("0")
        if not key:
            raise ResearchError("invalid_identifier", "EMA product numbers require a positive product identifier.")
        exact = products.get(key)
        matches = [exact] if exact else []
    else:
        searchable = [
            {"name": row["name"], "active_substance": row.get("active_substance"), "id": row["id"]}
            for row in products.values()
        ]
        by_id = {row["id"]: row for row in products.values()}
        matches = [by_id[row["id"]] for row in candidates(searchable, query, len(searchable), 0)]
    records = matches[offset : offset + limit]
    end = offset + len(records)
    return {
        **page_payload(
            records, raw_count=len(records), total=len(matches), exhausted=end >= len(matches),
            next_offset=end if end < len(matches) else None, exhaustion_basis="total",
        ),
        "source": "ema",
        "source_release": release,
        "url": records[0]["url"] if len(records) == 1 else "https://www.ema.europa.eu/en/medicines",
        "jurisdiction": "EU",
        "match_policy": "EMA product numbers match exactly. Names and ingredients return human medicine candidates.",
    }


def plain(value):
    if isinstance(value, dict):
        return " ".join(plain(v) for v in value.values())
    if isinstance(value, list):
        return " ".join(plain(v) for v in value)
    return re.sub(r"<[^>]*>", " ", str(value or "")).casefold()


def candidates(rows, query, limit, offset, manufacturer=None):
    tokens = re.findall(r"[\w-]+", query.casefold())
    if not tokens:
        raise ResearchError("invalid_parameters", "Use a nonempty product or active ingredient query.")
    matches = []
    for row in rows:
        # Word boundaries prevent polio from matching poliovirus-like names
        # accidentally by substring; candidates still require identity review.
        haystack = plain(row)
        if all(re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", haystack) for t in tokens):
            if manufacturer:
                maker = " ".join(
                    plain(v)
                    for k, v in row.items()
                    if any(word in k.casefold() for word in ["manufacturer", "applicant", "holder"])
                )
                if manufacturer.casefold() not in maker:
                    continue
            matches.append(row)
    return matches[offset : offset + limit]


class Regulatory:
    def __init__(self, http=None):
        self.http = http or ProviderHTTP()

    async def ema(self, query, section="record", limit=10, offset=0):
        from ..public_release import active, gated

        public = active()
        if public and section != "record":
            raise gated("ema")
        url = EMA + EMA_FEEDS[section]
        value = await self.http.get(url)
        if public:
            return public_ema(value, query, limit, offset)
        if isinstance(value, list):
            rows = value
        elif isinstance(value, dict):
            rows = next(
                (
                    value[k]
                    for k in ["data", "medicines", "results", "rows"]
                    if isinstance(value.get(k), list)
                ),
                None,
            )
            if rows is None and value and all(isinstance(v, dict) for v in value.values()):
                rows = list(value.values())
        else:
            rows = None
        if rows is None:
            raise ResearchError(
                "invalid_source_response", "EMA feed shape changed; no negative evidence can be inferred."
            )
        return {
            "records": candidates(rows, query, limit, offset),
            "source": "ema",
            "url": url,
            "jurisdiction": "EU",
            "section": section,
            "match_policy": "Literal query terms; candidate records require ingredient/product identity review.",
            "regulatory_meaning": "EMA authorisation or post-authorisation activity; not US approval.",
        }

    async def daily_med(self, query):
        query = query.strip()
        if not query:
            raise ResearchError("invalid_parameters", "Use a public medicine name or DailyMed label SET ID.")
        selector = "setid" if SET_ID.fullmatch(query) else "drug_name"
        limit = 25
        result = await self.http.get(
            DAILYMED + "/services/v2/spls.json", params={selector: query, "pagesize": limit, "page": 1}
        )
        if not isinstance(result, dict) or not isinstance(result.get("metadata"), dict):
            invalid_shape()
        meta, rows = result["metadata"], result.get("data")
        total, release = meta.get("total_elements"), meta.get("db_published_date")
        if (
            not isinstance(rows, list) or type(total) is not int or total < 0
            or len(rows) != min(limit, total) or not isinstance(release, str) or not release
            or meta.get("current_page") != 1
        ):
            invalid_shape()
        records = {}
        for row in rows:
            if not isinstance(row, dict):
                invalid_shape()
            identifier, version, published = row.get("setid"), row.get("spl_version"), row.get("published_date")
            if (
                not isinstance(identifier, str) or not SET_ID.fullmatch(identifier)
                or type(version) is not int or version < 1 or not isinstance(published, str) or not published
            ):
                invalid_shape()
            identifier = identifier.lower()
            if identifier in records or (selector == "setid" and identifier != query.lower()):
                invalid_shape()
            records[identifier] = {
                "set_id": identifier, "label_version": version, "published_date": published,
                "url": DAILYMED + "/drugInfo.cfm?setid=" + identifier,
            }
        return {
            "source": "dailymed", "source_release": release, "url": DAILYMED + "/",
            "records": list(records.values()), "reported_total": total, "returned": len(records),
        }

    async def who(self, query, product_type="finished_pharma", limit=10, offset=0, manufacturer=None):
        path, required = WHO_FEEDS[product_type]
        url = WHO + path
        text = await self.http.get(url, text=True)
        if len(text.encode()) > 4_000_000:
            raise ResearchError("response_too_large", "WHO export exceeded 4 MB.")
        reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
        headers = [" ".join(name.split()).casefold() for name in reader.fieldnames or []]
        expected = {" ".join(name.split()).casefold() for name in required}
        if len(set(headers)) != len(headers) or not expected <= set(headers):
            raise ResearchError(
                "invalid_source_response", "WHO export headers changed; no negative evidence can be inferred."
            )
        rows = list(reader)
        return {
            "records": candidates(rows, query, limit, offset, manufacturer),
            "source": "who-ivd" if product_type == "ivd" else "who",
            "url": url,
            "product_type": product_type,
            "regulatory_meaning": "WHO prequalification; this is not a national marketing authorisation.",
            "match_policy": "Literal query terms and optional manufacturer; review record identity.",
        }
