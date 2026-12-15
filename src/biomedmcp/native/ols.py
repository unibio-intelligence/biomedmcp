"""OLS v1 HPO contracts: search candidates and one exact ontology term.

Ontology definitions, obsolete/replacement assertions and synonym scopes remain
source data. Only the documented HPO class projection is accepted for search.
"""

import re

from ..pagination import page_payload
from .shapes import collection, invalid_shape

BASE = "https://www.ebi.ac.uk/ols4/api"
# The substance and the GWAS measurement are distinct EFO entries. Use this
# verified measurement as a discovery candidate for the common shorthand.
GWAS_MEASUREMENT_QUERIES = {
    "ldl cholesterol": "low density lipoprotein cholesterol measurement",
    "low density lipoprotein cholesterol": "low density lipoprotein cholesterol measurement",
}


def _object(value):
    if (
        not isinstance(value, dict)
        or value.get("error")
        or value.get("errors")
        or value.get("success") is False
    ):
        invalid_shape()
    return value


def _text(value):
    if not isinstance(value, str) or not value.strip():
        invalid_shape()
    return value


def _count(value):
    if type(value) is not int or value < 0:
        invalid_shape()
    return value


def _strings(value):
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        invalid_shape()


def _xrefs(value):
    if not isinstance(value, list):
        invalid_shape()
    for row in value:
        _object(row)
        for key in ("database", "id", "description", "url"):
            if row.get(key) is not None and not isinstance(row[key], str):
                invalid_shape()


def term(row, *, requested_id=None, search=False):
    """Require consistent identity before normalizing an executable ID."""
    _object(row)
    identity = _text(row.get("obo_id"))
    if not re.fullmatch(r"HP:\d{7}", identity) or (requested_id is not None and identity != requested_id):
        invalid_shape()
    short_form = identity.replace(":", "_")
    if row.get("short_form") != short_form or row.get("iri") not in {
        "http://purl.obolibrary.org/obo/" + short_form,
        "https://purl.obolibrary.org/obo/" + short_form,
    }:
        invalid_shape()
    if row.get("ontology_name") != "hp" or row.get("ontology_prefix") != "HP":
        invalid_shape()
    _text(row.get("label"))
    if search and row.get("type") != "class":
        invalid_shape()
    for key in ("is_obsolete", "is_defining_ontology", "has_children", "is_root", "is_preferred_root"):
        if key in row and type(row[key]) is not bool:
            invalid_shape()
    if search and (row.get("is_obsolete") is True or row.get("is_defining_ontology") is False):
        invalid_shape()
    for key in (
        "description",
        "synonyms",
        "exact_synonyms",
        "related_synonyms",
        "narrow_synonyms",
        "broad_synonyms",
        "in_subset",
    ):
        if row.get(key) is not None:
            _strings(row[key])
    for key in ("term_replaced_by", "ontology_iri", "lang"):
        if row.get(key) is not None:
            _text(row[key])
    if row.get("annotation") is not None:
        _object(row["annotation"])
    if row.get("obo_xref") is not None:
        _xrefs(row["obo_xref"])
    if row.get("obo_definition_citation") is not None:
        citations = row["obo_definition_citation"]
        if not isinstance(citations, list):
            invalid_shape()
        for citation in citations:
            _object(citation)
            _text(citation.get("definition"))
            if citation.get("oboXrefs") is not None:
                _xrefs(citation["oboXrefs"])
    if row.get("obo_synonym") is not None:
        synonyms = row["obo_synonym"]
        if not isinstance(synonyms, list):
            invalid_shape()
        for synonym in synonyms:
            _object(synonym)
            _text(synonym.get("name"))
            for key in ("scope", "type"):
                if synonym.get(key) is not None:
                    _text(synonym[key])
            if synonym.get("xrefs") is not None:
                _xrefs(synonym["xrefs"])
    result = {**row, "id": identity}
    if row.get("id") is not None and row["id"] != identity:
        result["source_record_id"] = _text(row["id"])
    return result


async def search(http, query, limit, offset):
    payload = _object(
        await http.get(
            BASE + "/search",
            params={
                "q": query,
                "ontology": "hp",
                "rows": limit,
                "start": offset,
                "type": "class",
                "local": "true",
            },
        )
    )
    rows = collection(payload, ("response", "docs"))
    response = _object(payload["response"])
    total, start = _count(response.get("numFound")), _count(response.get("start"))
    if (
        start != offset
        or len(rows) > limit
        or (rows and offset + len(rows) > total)
        or (not rows and offset < total)
    ):
        invalid_shape()
    if "responseHeader" in payload:
        header = _object(payload["responseHeader"])
        if type(header.get("status")) is not int or header["status"] != 0:
            invalid_shape()
    normalized = [term(row, search=True) for row in rows]
    if len({row["id"] for row in normalized}) != len(normalized):
        invalid_shape()
    exhausted = offset + len(rows) >= total
    return page_payload(
        normalized,
        raw_count=len(rows),
        total=total,
        exhausted=exhausted,
        next_offset=None if exhausted else offset + len(rows),
        exhaustion_basis="total",
    )


async def record(http, identity):
    payload = _object(await http.get(BASE + "/ontologies/hp/terms", params={"obo_id": identity}))
    rows = collection(payload, ("_embedded", "terms"))
    page = _object(payload.get("page"))
    counts = {key: _count(page.get(key)) for key in ("size", "totalElements", "totalPages", "number")}
    # The exact-ID controller returns a single-item PageImpl or HTTP 404.
    # Empty/multiple/incomplete 200 responses are not exact identity results.
    if len(rows) != 1 or counts != {"size": 1, "totalElements": 1, "totalPages": 1, "number": 0}:
        invalid_shape()
    return term(rows[0], requested_id=identity)


async def mondo_version(http):
    payload = _object(await http.get(BASE + "/ontologies/mondo"))
    config = _object(payload.get("config"))
    version = _text(config.get("version"))
    if payload.get("ontologyId") != "mondo" or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
        invalid_shape()
    return version


def mondo_identity(row, version):
    _object(row)
    identity = _text(row.get("obo_id"))
    if not re.fullmatch(r"MONDO:\d{7}", identity):
        invalid_shape()
    short_form = identity.replace(":", "_")
    if (
        row.get("ontology_name") != "mondo" or row.get("ontology_prefix") != "MONDO"
        or row.get("short_form") != short_form or row.get("is_obsolete") is True
        or row.get("is_defining_ontology") is False or row.get("iri") not in {
            "http://purl.obolibrary.org/obo/" + short_form,
            "https://purl.obolibrary.org/obo/" + short_form,
        }
    ):
        invalid_shape()
    return {
        "id": identity, "label": _text(row.get("label")), "source_release": version,
        "url": "https://purl.obolibrary.org/obo/" + short_form,
        "attribution": "Mondo Disease Ontology", "license": "CC-BY-4.0",
        "license_url": "https://creativecommons.org/licenses/by/4.0/",
    }


async def mondo_search(http, query, limit, offset):
    version = await mondo_version(http)
    payload = _object(await http.get(BASE + "/search", params={
        "q": query, "ontology": "mondo", "rows": limit, "start": offset,
        "type": "class", "local": "true", "obsoletes": "false",
    }))
    rows = collection(payload, ("response", "docs"))
    response = _object(payload["response"])
    total, start = _count(response.get("numFound")), _count(response.get("start"))
    if start != offset or len(rows) != min(limit, max(0, total - offset)):
        invalid_shape()
    if _object(payload.get("responseHeader")).get("status") != 0:
        invalid_shape()
    if any(row.get("type") != "class" for row in rows):
        invalid_shape()
    records = [mondo_identity(row, version) for row in rows]
    if len({row["id"] for row in records}) != len(records):
        invalid_shape()
    await check_mondo_version(http, version)
    end = offset + len(rows)
    page = page_payload(
        records, raw_count=len(rows), total=total, exhausted=end >= total,
        next_offset=end if end < total else None, exhaustion_basis="total",
    )
    return {**page, "source_release": version}


async def check_mondo_version(http, expected):
    if await mondo_version(http) != expected:
        from ..errors import ResearchError

        raise ResearchError("source_version_changed", "The MONDO release changed during acquisition.", retryable=True)


async def mondo_record(http, identity):
    version = await mondo_version(http)
    payload = _object(await http.get(BASE + "/ontologies/mondo/terms", params={"obo_id": identity}))
    rows = collection(payload, ("_embedded", "terms"))
    if len(rows) != 1 or _object(payload.get("page")).get("totalElements") != 1:
        invalid_shape()
    result = mondo_identity(rows[0], version)
    if result["id"] != identity:
        invalid_shape()
    await check_mondo_version(http, version)
    return result


async def gwas_traits(http, query, limit, offset):
    lookup = GWAS_MEASUREMENT_QUERIES.get(" ".join(query.casefold().split()), query)
    payload = _object(await http.get(
        BASE + "/search",
        params={"q": lookup, "ontology": "efo", "rows": limit, "start": offset, "type": "class"},
    ))
    rows = collection(payload, ("response", "docs"))
    response = _object(payload["response"])
    total, start = _count(response.get("numFound")), _count(response.get("start"))
    if start != offset or len(rows) > limit or (rows and offset + len(rows) > total) or (not rows and offset < total):
        invalid_shape()
    if "responseHeader" in payload and _object(payload["responseHeader"]).get("status") != 0:
        invalid_shape()
    normalized = []
    for row in rows:
        identity = _text(row.get("obo_id"))
        if not re.fullmatch(r"(?:EFO|MONDO|HP):\d+", identity):
            continue
        if row.get("type") != "class" or row.get("is_obsolete") is True:
            continue
        title = _text(row.get("label"))
        synonyms = row.get("synonym") or row.get("synonyms") or []
        _strings(synonyms)
        key = " ".join(query.casefold().split())
        match = next((
            scope for scope, names in (("preferred_label", [title]), ("ontology_synonym", synonyms))
            if key in {" ".join(name.casefold().split()) for name in names}
        ), "candidate")
        if lookup != query and title.casefold() == lookup.casefold():
            match = "mapped_measurement_candidate"
        normalized.append({
            "id": identity,
            "record_type": "gwas_trait",
            "label": title,
            "match_scope": match,
            "url": "https://www.ebi.ac.uk/gwas/efotraits/" + identity.replace(":", "_"),
        })
    exhausted = offset + len(rows) >= total
    return page_payload(
        sorted(normalized, key=lambda row: {
            "preferred_label": 0, "ontology_synonym": 1, "mapped_measurement_candidate": 1, "candidate": 2,
        }[row["match_scope"]]),
        raw_count=len(rows), total=total, exhausted=exhausted,
        next_offset=None if exhausted else offset + len(rows),
        filtered_count=len(rows) - len(normalized), exhaustion_basis="total",
    )
