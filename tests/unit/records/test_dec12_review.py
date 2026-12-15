"""Production review regressions through the public MCP handlers."""

from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import jsonschema
import pytest
from clinical_trials_helpers import study
from fastmcp import Client
from test_dec11_review import (
    registry as orange_registry,  # noqa: F401 - shared pinned FDA release fixture
)

from biomedmcp import transport
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError
from biomedmcp.examples import release_examples
from biomedmcp.mcp.server import create_server
from biomedmcp.native.identity import qualify_gene

pytestmark = pytest.mark.source_permissions

GCK = {"entity": "gene", "id": "2645", "species": 9606, "sections": ["record", "protein", "pathways"]}
NCT = "NCT06274346"
URL = "https://clinicaltrials.gov/study/" + NCT
TRIAL_SEARCH = {"query": "osteoarthritis walking exercise", "filters": {"source": "clinical-trials"}, "limit": 3}


@pytest.fixture(autouse=True)
def public_mcp_profile(monkeypatch):
    monkeypatch.setenv("UBI_PROFILE", "local")
    monkeypatch.setenv("UBI_RELEASE_PROFILE", "public-research-v1")


async def call(client, tool, args):
    return (await client.call_tool_mcp(tool, args)).structured_content


def protein(accession, gene, gene_id, *, species=9606, reviewed=False):
    return {
        "primaryAccession": accession, "genes": [{"geneName": {"value": gene}}],
        "organism": {"taxonId": species},
        "entryType": "UniProtKB reviewed (Swiss-Prot)" if reviewed else "UniProtKB unreviewed (TrEMBL)",
        "uniProtKBCrossReferences": [{"database": "GeneID", "id": gene_id}],
    }


@pytest.fixture
def gene_catalog(monkeypatch):
    gene = {"_id": "2645", "symbol": "GCK", "taxid": 9606, "entrezgene": 2645,
            "ensembl": {"gene": "ENSG00000106633"}, "HGNC": "4195"}
    gene["qualified_identity"] = qualify_gene(gene, 9606)
    alias = protein("Q12851", "MAP4K2", "5871", reviewed=True)
    canonical = protein("P35557", "GCK", "2645", reviewed=True)
    canonical["uniProtKBCrossReferences"].append({
        "database": "Ensembl", "id": "ENST00000345378.7", "isoformId": "P35557-2",
        "properties": [{"key": "GeneId", "value": "ENSG00000106633.18"}],
    })
    isoform = protein("P35557-2", "GCK", "2645")
    state = {"rows": [alias, canonical, isoform], "failure": False}
    service = ResearchService()
    monkeypatch.setattr(service.providers, "gene", AsyncMock(return_value=gene))

    async def source(source, operation, params):
        if source == "reactome":
            return {"records": [{"id": "R-HSA-70171"}]}
        assert source == "uniprot" and operation == "query_proteins"
        if params["query_type"] == "accession":
            return deepcopy({"P35557": canonical, "Q12851": alias}[params["query"]])
        assert params["query"] == "gene_exact:GCK AND organism_id:9606"
        assert "xref_geneid" in params["fields"]
        if state["failure"]:
            raise ResearchError("source_unavailable", "Fixture UniProt unavailable.", retryable=True)
        return {"results": deepcopy(state["rows"]), "source_release": "2026_04"}

    monkeypatch.setattr(service.adapters, "call", AsyncMock(side_effect=source))
    return service, state, alias


async def test_public_gene_proteins_require_stable_taxon_match_and_preserve_isoforms(gene_catalog):
    service, _, _ = gene_catalog
    async with Client(create_server(service=service)) as client:
        record = await call(client, "get_record", GCK)
        section = record["sections"]["protein"]
        assert section["outcome"] == "data"
        data = section["data"]
        assert [row["primaryAccession"] for row in data["results"]] == ["P35557", "P35557-2"]
        assert data["results"][0]["isoform_accessions"] == ["P35557-2"]
        assert data["unverified_candidates"] == [{
            "primaryAccession": "Q12851", "taxon_id": 9606,
            "primary_genes": ["MAP4K2"], "match_type": "unverified_alias",
        }]
        evidence = data["results"][0]["identity_evidence"]
        assert (evidence["entrez_id"], evidence["taxon_id"], evidence["source"]) == ("2645", 9606, "uniprot")
        assert evidence["protein_accession"] == "P35557"
        assert {"database": "GeneID", "id": "2645"} in evidence["cross_references"]
        assert "uniProtKBCrossReferences" not in data["results"][0]
        proof = next(row for row in record["provenance"] if row["source"] == "uniprot")
        assert set(proof["sources"]) == {"mygene", "uniprot"} and proof["source_version"] == "2026_04"
        for accession, symbol in (("P35557", "GCK"), ("Q12851", "MAP4K2")):
            direct = await call(client, "get_record", {"entity": "protein", "id": accession, "sections": ["record"]})
            assert direct["sections"]["record"]["data"]["genes"][0]["geneName"]["value"] == symbol


async def test_public_gene_proteins_keep_alias_species_and_provider_failure_distinct(gene_catalog):
    service, state, alias = gene_catalog
    query = {**GCK, "freshness": "fresh"}
    async with Client(create_server(service=service)) as client:
        state["rows"] = [alias]
        only_alias = (await call(client, "get_record", query))["sections"]["protein"]
        assert only_alias["outcome"] == "ambiguous" and only_alias["data"]["results"] == []
        state["rows"] = [protein("P35557", "GCK", "2645", species=10090)]
        wrong_species = (await call(client, "get_record", query))["sections"]["protein"]
        assert wrong_species["outcome"] == "empty" and wrong_species["data"]["match_status"] == "unresolved"
        state["failure"] = True
        unavailable = (await call(client, "get_record", query))["sections"]["protein"]
        assert unavailable["outcome"] == "unavailable" and unavailable["error"]["retryable"]


@pytest.fixture
def trial_registry(monkeypatch):
    state = {NCT: False, "NCT04980300": True, "NCT02392559": False}
    requested = []
    original = httpx.AsyncClient

    def response(request):
        path = request.url.path
        if path == "/api/v2/version":
            return httpx.Response(200, json={"dataTimestamp": "2026-12-11T10:00:00"})
        assert request.url.host == "clinicaltrials.gov"
        nct_id = path.rsplit("/", 1)[-1]
        if nct_id == "studies":
            search = True
            nct_id = NCT
        else:
            search = False
            requested.append(nct_id)
        record = study(nct_id)
        record["hasResults"] = state[nct_id]
        if state[nct_id] is None:
            record.pop("hasResults")
        record["protocolSection"]["identificationModule"]["briefTitle"] = "Walking exercise for knee osteoarthritis"
        if search:
            return httpx.Response(200, json={"studies": [record], "totalCount": 1})
        assert "ResultsSection" not in request.url.params["fields"]
        return httpx.Response(200, json=record)

    monkeypatch.setattr(transport, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(response)))
    return state, requested


async def test_public_trial_search_emits_same_record_url_and_executable_lookup(trial_registry):
    _, requested = trial_registry
    async with Client(create_server(service=ResearchService())) as client:
        search = await call(client, "search_trials", TRIAL_SEARCH)
        row, = search["records"]
        assert row["nct_id"] == NCT and row["url"] == URL
        action = row["lookup_action"]
        assert action["tool"] == "get_record" and action["arguments"]["id"] == NCT
        for args in (action["arguments"], {**action["arguments"], "id": row["url"]}):
            opened = (await call(client, action["tool"], args))["sections"]["record"]["data"]
            assert (opened["nct_id"], opened["url"], opened["status"]) == (NCT, URL, row["status"])
    assert requested and set(requested) == {NCT}


@pytest.mark.parametrize("identifier", [NCT, NCT.lower(), URL + "/", URL + "?tab=results&rank=1"])
async def test_public_trial_uses_one_canonical_registry_identifier(trial_registry, identifier):
    _, requested = trial_registry
    async with Client(create_server(service=ResearchService())) as client:
        result = await call(client, "get_record", {"entity": "trial", "id": identifier, "sections": ["record"]})
    assert requested == [NCT]
    assert result["sections"]["record"]["data"]["nct_id"] == result["provenance"][0]["record_id"] == NCT


@pytest.mark.parametrize("identifier", ["https://example.org/study/" + NCT, "NCT123", NCT + " NCT04980300",
                                        URL + "?id=NCT04980300"])
async def test_public_trial_invalid_identifier_keeps_valid_batch_peer(trial_registry, identifier):
    _, requested = trial_registry
    async with Client(create_server(service=ResearchService())) as client:
        batch = await call(client, "run_batch", {"calls": [
            {"operation": "get_record", "arguments": {"entity": "trial", "id": URL}},
            {"operation": "get_record", "arguments": {"entity": "trial", "id": identifier}},
        ]})
    valid, invalid = batch["results"]
    assert requested == [NCT] and valid["sections"]["record"]["data"]["nct_id"] == NCT
    assert invalid["error"]["code"] == "invalid_identifier"
    assert NCT in invalid["error"]["correction"] and "$.id" in invalid["error"]["fields"]


@pytest.mark.parametrize("posted", [True, False, None])
async def test_public_trial_posting_flag_is_independent_of_outcome_table_access(trial_registry, posted):
    state, _ = trial_registry
    nct_id = "NCT04980300"
    state[nct_id] = posted
    async with Client(create_server(service=ResearchService())) as client:
        result = await call(client, "get_record", {"entity": "trial", "id": nct_id, "sections": ["record", "outcomes"]})
    assert result["outcome"] == "partial"
    record = result["sections"]["record"]["data"]
    assert record["has_results"] is posted
    assert record["results_missingness"] == ("not_supplied" if posted is None else "reported")
    availability = {"status": "unavailable", "reason": "operation_not_enabled",
                    "url": "https://clinicaltrials.gov/study/" + nct_id}
    assert record["results_availability"] == availability
    outcomes = result["sections"]["outcomes"]
    assert outcomes["outcome"] == "unavailable" and outcomes["data"] == {"nct_id": nct_id, **availability}
    assert "resultsSection" not in record


async def test_trial_public_guidance_and_examples_match_advertised_sections(trial_registry):
    async with Client(create_server(service=ResearchService())) as client:
        cap = await call(client, "get_capabilities", {"entity": "trial"})
        assert set(cap["sections"]) == {"arms", "eligibility", "locations"}
        for tool in await client.list_tools():
            if tool.name in {"search_trials", "get_record"}:
                assert "has_results" in tool.description and "Follow the study URL for outcome tables" in tool.description
        for example in release_examples():
            if example.arguments.get("entity") == "trial":
                assert set(example.arguments.get("sections", [])) <= set(cap["sections"]) | {"record"}
                result = await call(client, example.operation, example.arguments)
                assert result["outcome"] == "data"


@pytest.mark.parametrize(("params", "valid"), [
    ({"brand_name": "Caduet"}, True), ({"ingredient": "AMLODIPINE BESYLATE; ATORVASTATIN CALCIUM"}, True),
    ({"brand_name": "Caduet", "ingredient": None}, True),
    ({"brand_name": None, "ingredient": "AMLODIPINE BESYLATE; ATORVASTATIN CALCIUM"}, True),
    ({"brand_name": "Caduet", "ingredient": "ibuprofen"}, False),
    ({"brand_name": "Caduet", "ingredient": "AMLODIPINE BESYLATE; ATORVASTATIN CALCIUM"}, False),
    ({"brand_name": None, "ingredient": None}, False), ({"brand_name": None}, False),
    ({"brand_name": "  "}, False), ({"brand_name": "", "ingredient": "ibuprofen"}, False), ({}, False),
])
@pytest.mark.usefixtures("orange_registry")
async def test_orange_book_generic_lookup_schema_and_runtime_agree(monkeypatch, params, valid):
    from orange_book_mcp import server

    load = AsyncMock(side_effect=server._fetch_orange_book_file)
    monkeypatch.setattr(server, "_fetch_orange_book_file", load)
    async with Client(create_server(service=ResearchService())) as client:
        caps = await call(client, "get_capabilities", {"source": "orange-book"})
        operation = next(op for op in caps["operations"] if op["name"] == "search_generic_equivalents")
        assert "exactly one nonblank field" in operation["description"]
        assert jsonschema.Draft202012Validator(operation["input_schema"]).is_valid(params) == valid
        result = await call(client, "query_source", {
            "source": "orange-book", "operation": "search_generic_equivalents", "params": params,
        })
    assert load.await_count == int(valid)
    if valid:
        assert result["outcome"] == "data"
    else:
        error = result["error"]
        assert error["code"] == "invalid_parameters" and not error["retryable"]
        assert set(error["fields"]) == {"$.params.brand_name", "$.params.ingredient"}
        assert "brand_name" in error["correction"] and "ingredient" in error["correction"]


@pytest.mark.usefixtures("orange_registry")
async def test_orange_book_valid_missing_brand_and_upstream_error_remain_distinct(monkeypatch):
    from orange_book_mcp import server

    args = {"source": "orange-book", "operation": "search_generic_equivalents",
            "params": {"brand_name": "Unknown test brand"}, "freshness": "fresh"}
    async with Client(create_server(service=ResearchService())) as client:
        missing = await call(client, "query_source", args)
        assert missing["outcome"] == "empty"
        monkeypatch.setattr(server, "_fetch_orange_book_file", AsyncMock(
            side_effect=ResearchError("source_unavailable", "Fixture FDA registry unavailable.", retryable=True)
        ))
        failure = await call(client, "query_source", args)
        assert failure["outcome"] == "unavailable" and failure["sections"]["orange-book"]["error"]["retryable"]
