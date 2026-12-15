"""Deterministic regressions for the December 11 connector review."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pandas as pd
import pytest
from native_helpers import HTTP, PUBMED

from biomedmcp.contracts import ResearchResult
from biomedmcp.dispatch import execute
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError

PAIR = "AMLODIPINE BESYLATE; ATORVASTATIN CALCIUM"
GENERIC = "AMLODIPINE BESYLATE AND ATORVASTATIN CALCIUM"
CUTOFF = {"snapshot_status": "unavailable", "reason": "snapshot_storage_capacity"}


def product(app, number, *, trade=GENERIC, ingredient=PAIR, rld="No", kind="A", **extra):
    return {
        "Appl_Type": kind, "Appl_No": app, "Product_No": number, "Trade_Name": trade,
        "Ingredient": ingredient, "Dosage_Form": "TABLET", "Route": "ORAL", "Strength": "5MG;10MG",
        "RLD": rld, "RS": "No", "TE_Code": "AB", "Applicant": "FIXTURE",
        "Approval_Date": "20200101", "Type": "RX", "Authorized_Generic": "No", **extra,
    }


@pytest.fixture(autouse=True)
def public_profile(monkeypatch):
    monkeypatch.setenv("UBI_PROFILE", "local")
    monkeypatch.setenv("UBI_RELEASE_PROFILE", "public-research-v1")


@pytest.fixture
def registry(monkeypatch):
    from orange_book_mcp import server

    rows = [
        product("021540", "001", trade="CADUET", kind="N", rld="Yes"),
        product("021540", "002", trade="CADUET", kind="N", rld="Yes", Strength="10MG;10MG"),
        product("090001", "001"),
        product("090001", "002", Strength="10MG;10MG"),
        product("021540", "003", kind="N", Authorized_Generic="Yes"),
        product("021540", "004", kind="N"),
        product("090002", "001", ingredient="AMLODIPINE BESYLATE"),
        product("099001", "001", trade="NO GENERIC BRAND", ingredient="REFERENCE ONLY", kind="N", rld="Yes"),
    ]
    release = {"url": server.ORANGE_BOOK_ZIP_URL, "sha256": "a" * 64}

    async def fetch(_):
        frame = pd.DataFrame(rows)
        frame.attrs["source_release"] = dict(release)
        return frame

    monkeypatch.setattr(server, "_fetch_orange_book_file", fetch)
    return rows, release


async def test_brand_application_ingredient_and_dossier_keep_approval_identity(registry, monkeypatch):
    service = ResearchService()
    monkeypatch.setattr(service.providers, "fda", AsyncMock(return_value=[{"id": "caduet-label"}]))
    monkeypatch.setattr(service, "search", AsyncMock(return_value=ResearchResult(outcome="empty")))
    common = {"entity": "drug", "sections": ["approvals"]}
    brand = await execute(service, "get_record", {**common, "id": " cAdUeT ", "sections": ["record", "label", "approvals"]}, scope="a")
    dossier = await execute(service, "build_dossier", {
        "workflow": "drug_review", "focus": "Caduet", "sections": ["label", "approvals"],
    }, scope="a")
    app = await execute(service, "get_record", {**common, "id": " nda 021540 "}, scope="a")
    combination = await execute(service, "get_record", {**common, "id": PAIR}, scope="a")
    for result in (brand, dossier, app, combination):
        approval = result.sections["approvals"]
        assert approval.outcome == "data" and approval.data["url"].startswith("https://www.accessdata.fda.gov/")
        assert all(row["Ingredient"] == PAIR for row in approval.data["results"])
        assert any(row["Appl_No"] == "021540" and row["RLD"] == "Yes" for row in approval.data["results"])
        assert any(p.source == "orange-book" and p.source_version == "a" * 64 for p in result.provenance)
    for result in (brand, dossier):
        assert result.sections["approvals"].data["identity"]["application_number"] == "NDA021540"
        assert result.sections["label"].outcome == "data"
        assert any(p.source == "openfda" for p in result.provenance)


async def test_exact_ingredient_approval_window_includes_reference(registry):
    rows, _ = registry
    rows.extend(product(str(95000 + index), "001") for index in range(30))
    result = await execute(ResearchService(), "get_record", {
        "entity": "drug", "id": PAIR, "sections": ["approvals"],
    }, scope="a")
    approvals = result.sections["approvals"].data
    assert approvals["total_found"] > len(approvals["results"])
    assert approvals["results"][0]["Appl_No"] == "021540"
    assert approvals["results"][0]["RLD"] == "Yes"


async def test_ingredient_named_generics_resolve_to_ingredient_set(registry):
    rows, _ = registry
    single = "ATORVASTATIN CALCIUM"
    rows.extend([
        product("020702", "001", trade="LIPITOR", ingredient=single, kind="N", rld="Yes"),
        product("091001", "001", trade=single, ingredient=single),
        product("091002", "001", trade=single, ingredient=single),
    ])
    result = await execute(ResearchService(), "get_record", {
        "entity": "drug", "id": "atorvastatin calcium", "sections": ["approvals"],
    }, scope="a")
    approvals = result.sections["approvals"].data
    assert result.outcome != "ambiguous" and approvals["identity"]["match"] == "exact_ingredient_set"
    assert [row["Appl_No"] for row in approvals["results"]] == ["020702", "091001", "091002"]
    assert approvals["results"][0]["RLD"] == "Yes"


async def test_ambiguous_brand_issues_exact_application_actions(registry):
    rows, _ = registry
    rows.append(product("027777", "001", trade="CADUET", kind="N", rld="Yes"))
    service = ResearchService()
    result = await execute(service, "get_record", {"entity": "drug", "id": "Caduet", "sections": ["approvals"]}, scope="a")
    assert result.outcome == "ambiguous"
    actions = [a for a in result.next_actions if a["tool"] == "get_record"]
    assert {a["arguments"]["id"] for a in actions} == {"NDA021540", "NDA027777"}
    follow = await execute(service, actions[0]["tool"], actions[0]["arguments"], scope="a")
    assert follow.sections["approvals"].data["identity"]["match"] == "exact_application"


def generic_args(**params):
    return {"source": "orange-book", "operation": "search_generic_equivalents", "params": params}


async def test_generic_counts_product_roles_and_empty_matches(registry):
    service = ResearchService()
    for name, limit in (("Caduet", 50), (" caduet ", 2)):
        result = await execute(service, "query_source", generic_args(brand_name=name, limit=limit), scope="a")
        data = result.sections["orange-book"].data
        assert data["reference_drug"] == "CADUET" and data["reference_application"] == "NDA021540"
        assert data["generic_count"] == 3 and data["count_unit"] == "FDA product rows"
        assert len(data["reference_products"]) == 2 and all(row["RLD"] == "Yes" for row in data["reference_products"])
        assert all(row["Ingredient"] == PAIR and row["RLD"] == "No" for row in data["generics"])
        assert all(row["Product_No"] and row["Strength"] and row["Dosage_Form"] for row in data["generics"])
        if limit == 50:
            assert any(row["role"] == "authorized_generic" and row["Appl_Type"] == "N" for row in data["generics"])
    for params in ({"brand_name": "Caduet QZ-0-test-no-drug"}, {"ingredient": "Imaginary fixture ingredient"},
                   {"brand_name": "NO GENERIC BRAND"}):
        result = await execute(service, "query_source", generic_args(**params), scope="a")
        data = result.sections["orange-book"].data
        assert result.outcome == "empty" and data["generic_count"] == 0 and not data["generics"]
        if params.get("brand_name") == "NO GENERIC BRAND":
            assert data["reference_application"] == "NDA099001" and data["reference_products"]


async def test_failed_registry_never_becomes_empty(registry, monkeypatch):
    from orange_book_mcp import server

    monkeypatch.setattr(server, "_fetch_orange_book_file", AsyncMock(side_effect=ResearchError(
        "source_unavailable", "Fixture registry unavailable.", retryable=True,
    )))
    service = ResearchService()
    response = await execute(service, "query_source", generic_args(brand_name="Caduet"), scope="a")
    assert response.outcome == "unavailable" and response.sections["orange-book"].error["retryable"]


@pytest.mark.parametrize("healthy", [False, True])
async def test_generics_followup_advances_at_capacity_and_preserves_release(registry, monkeypatch, healthy):
    rows, release = registry
    rows.extend(product(str(95000 + i), "001") for i in range(50))
    service = ResearchService()
    if not healthy:
        monkeypatch.setattr(service.evidence, "publish", AsyncMock(return_value=dict(CUTOFF)))
    result = await execute(service, "query_source", generic_args(brand_name="Caduet", limit=50), scope="a")
    section = result.sections["orange-book"]
    assert section.truncated and len(section.data["generics"]) == 25
    action = next(a for a in result.next_actions if a["tool"] == "query_source")
    assert action["arguments"]["params"]["offset"] == 25
    assert action["arguments"]["params"]["release_sha256"] == release["sha256"]
    following = await execute(service, action["tool"], action["arguments"], scope="a")
    assert following.provenance[0].source_version == result.provenance[0].source_version
    first_ids = {row["Appl_No"] for row in section.data["generics"]}
    assert first_ids.isdisjoint(row["Appl_No"] for row in following.sections["orange-book"].data["generics"])
    assert all(row["RLD"] == "No" for row in following.sections["orange-book"].data["generics"])
    if healthy:
        omission = next(o for o in section.recovery["omissions"] if o["pointer"] == "/generics")
        retained = await execute(service, "read_evidence", {"uri": omission["uri"]}, scope="a")
        assert retained["value"] == following.sections["orange-book"].data["generics"]
    else:
        assert section.recovery["reason"] == "snapshot_storage_capacity"
        assert len(result.next_actions) == 1
    release["sha256"] = "b" * 64
    changed = deepcopy(action["arguments"])
    changed["freshness"] = "fresh"
    rejected = await execute(service, action["tool"], changed, scope="a")
    assert rejected.sections["orange-book"].error["code"] == "source_version_changed"


async def test_mouse_nested_transcripts_have_terminal_capacity_result(monkeypatch):
    service = ResearchService()
    gene = {"_id": "22059", "symbol": "Trp53", "taxid": 10090,
            "qualified_identity": {"symbol": "Trp53", "species": 10090},
            "ensembl": {"transcript": [f"ENSMUST{i:011d}" for i in range(27)]}}
    monkeypatch.setattr(service.providers, "gene", AsyncMock(return_value=gene))
    monkeypatch.setattr(service.evidence, "publish", AsyncMock(return_value=dict(CUTOFF)))
    value = await execute(service, "get_record", {
        "entity": "gene", "id": "22059", "species": 10090, "sections": ["record"],
    }, scope="a")
    section = value.sections["record"]
    assert section.truncated and len(section.data["ensembl"]["transcript"]) == 25
    assert section.recovery["followup_status"] == "terminal_for_snapshot"
    assert not value.next_actions


@pytest.mark.parametrize("identifier", ["123", "PMID:123", " PMID #123. ", "pmid 123", "PMID=123;"])
async def test_copied_pmids_preserve_typed_retraction_links(identifier):
    links = "".join(f'<CommentsCorrections RefType="RetractionIn"><PMID>{pmid}</PMID></CommentsCorrections>'
                    for pmid in (20137807, 15016483))
    original = PUBMED.replace("</MedlineCitation>", f"<CommentsCorrectionsList>{links}</CommentsCorrectionsList></MedlineCitation>")
    service = ResearchService(http=HTTP(original))
    result = await execute(service, "get_record", {
        "entity": "article", "id": identifier, "sections": ["record"], "sources": ["pubmed"],
    }, scope="a")
    data = result.sections["record"].data
    assert data["pmid"] == "123" and data["is_retracted"] is True and "abstract" not in data
    assert {row["pmid"] for row in data["retraction_links"]} == {"20137807", "15016483"}
    assert all(row["relationship"] == "RetractionIn" and row["url"].endswith(row["pmid"] + "/")
               for row in data["retraction_links"])


async def test_retraction_notice_preserves_direction_and_rejects_multiple_identifiers():
    from biomedmcp.native.literature import article_id

    notice = PUBMED.replace("Retracted Publication", "Retraction Notice").replace(
        "</MedlineCitation>", '<CommentsCorrectionsList><CommentsCorrections RefType="RetractionOf">'
        '<PMID>9500320</PMID></CommentsCorrections></CommentsCorrectionsList></MedlineCitation>',
    )
    service = ResearchService(http=HTTP(notice))
    record = await execute(service, "get_record", {"entity": "article", "id": "123"}, scope="a")
    metadata = record.sections["record"].data
    assert "Retraction Notice" in metadata["publication_types"] and metadata["is_retracted"] is False
    assert metadata["retraction_links"][0]["relationship"] == "RetractionOf"
    for value in ("PMID:123 and PMID:456", "read PMID:123"):
        with pytest.raises(ResearchError) as error:
            article_id(value)
        assert error.value.details[0]["path"] == "$.id"
    assert article_id("DOI:10.1234/example.") == ("doi", "10.1234/example.")
    assert article_id("PMCID:PMC123") == ("pmcid", "PMC123")


@pytest.mark.parametrize("output", ["summary", "full"])
async def test_search_and_evidence_retain_public_retraction_metadata(output):
    links = '<CommentsCorrectionsList><CommentsCorrections RefType="RetractionIn">' \
            '<PMID>20137807</PMID></CommentsCorrections></CommentsCorrectionsList>'
    original = PUBMED.replace("</MedlineCitation>", links + "</MedlineCitation>")
    service = ResearchService(http=HTTP({"esearchresult": {"idlist": ["123"], "count": "1"}}, original, original))
    result = await execute(service, "search_literature", {
        "query": "123[PMID]", "filters": {"source": "pubmed"}, "output": output,
    }, scope="a")
    record, = result.records
    assert record["is_retracted"] is True and "abstract" not in record
    assert record["retraction_links"][0]["pmid"] == "20137807"
    detail = await execute(service, "get_record", {"entity": "article", "id": "123"}, scope="a")
    uri = detail.sections["record"].recovery["uri"]
    retained = await execute(service, "read_evidence", {"uri": uri}, scope="a")
    assert retained["value"]["retraction_links"] == record["retraction_links"]
