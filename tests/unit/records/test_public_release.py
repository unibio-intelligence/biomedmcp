"""Review-candidate policy through its registered connector and shared dispatcher."""

import hashlib
import json
import runpy
import sqlite3
import tarfile
from contextlib import closing
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest
from clinical_trials_helpers import study
from fastmcp import Client
from native_helpers import HTTP, PUBMED

from biomedmcp import transport
from biomedmcp.contracts import Provenance
from biomedmcp.dispatch import execute
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError
from biomedmcp.mcp.http_security import RequestBudget
from biomedmcp.mcp.server import create_server
from biomedmcp.public_release import GRANTS, PROFILE, SOURCE_PORTALS, protected_input
from biomedmcp.runtime import ProviderRuntime

pytestmark = pytest.mark.source_permissions


@pytest.fixture(autouse=True)
def profile(monkeypatch):
    monkeypatch.setenv("UBI_PROFILE", "local")
    monkeypatch.setenv("UBI_RELEASE_PROFILE", PROFILE)
    monkeypatch.delenv("UBI_ORCID_PUBLIC_INDEX", raising=False)
    monkeypatch.delenv("UBI_ORCID_PUBLIC_INDEX_SHA256", raising=False)


@pytest.mark.parametrize("operation,arguments", [
    ("search_literature", {"query": "Patient chart: FIXTURE-PRIVATE-921"}),
    ("build_dossier", {"workflow": "drug_review", "focus": "my medical record FIXTURE-PRIVATE-921"}),
    ("run_batch", {"calls": [{"operation": "get_record", "arguments": {"patient_name": "FIXTURE-PRIVATE-921"}}]}),
    ("query_source", {"source": "orange-book", "operation": "search_generic_equivalents", "params": {"ingredient": "Patient ID: FIXTURE-PRIVATE-921"}}),
])
async def test_protected_input_precedes_dispatch_accounting_and_validation(operation, arguments, caplog):
    http = HTTP()
    service = ResearchService(http=http)
    async with Client(create_server(service=service), mode="legacy") as client:
        result = (await client.call_tool_mcp(operation, arguments)).structured_content
    assert result["error"]["code"] == "protected_patient_input"
    assert "FIXTURE-PRIVATE-921" not in json.dumps(result) + caplog.text
    assert not http.calls and not service.runtime.cache.values


async def test_http_body_stops_before_sdk_parsing_even_in_nested_calls(caplog):
    async def sink(scope, receive, send):
        pytest.fail("Protected body reached the SDK or downstream middleware")

    message = {"method": "tools/call", "params": {"name": "run_batch", "arguments": {"calls": [
        {"operation": "get_record", "arguments": {"patient_chart": "FIXTURE-PRIVATE-921"}},
    ]}}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=RequestBudget(sink)), base_url="https://fixture.test") as client:
        response = await client.post("/mcp", json=message)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "protected_patient_input"
    assert "FIXTURE-PRIVATE-921" not in response.text + caplog.text


@pytest.mark.parametrize("text", ["PMID:28304224", "Alice Smith[Author]", "Outcomes of Patients With Hypertension",
                                 "NCT02392559", "LDLR", "NM_000518.5:c.20A>T", "Public atorvastatin FDA labeling"])
def test_public_research_language_remains_valid(text):
    assert protected_input({"query": text}) is None


@pytest.mark.parametrize("text", ["Should I increase this statin dose?", "Am I eligible for NCT02392559?", "Enroll me in NCT02392559"])
async def test_personal_decisions_are_separate_from_private_records(text):
    http = HTTP()
    with pytest.raises(ResearchError) as denied:
        await execute(ResearchService(http=http), "search_literature", {"query": text}, scope="audit")
    assert denied.value.code == "personal_medical_request" and not http.calls


async def test_public_pubmed_metadata_and_unavailable_fulltext_are_distinct():
    fixture = PUBMED.replace("BRAF V600E showed a response.", "FIXTURE-HELD-PUBLISHER-ABSTRACT")
    http = HTTP(fixture)
    service = ResearchService(http=http)
    async with Client(create_server(service=service)) as client:
        capabilities = (await client.call_tool("get_capabilities", {})).data
        enabled = set(GRANTS) - {"orcid"}
        assert {row["id"] for row in capabilities["sources"] if row["configured"]} == enabled
        source_access = {row["id"]: row for row in capabilities["sources"] if "connector_access" in row}
        assert len(source_access) == 49
        assert {key: row["original_source_url"] for key, row in source_access.items()} == SOURCE_PORTALS
        assert {key for key, row in source_access.items() if row["connector_access"] == "scoped_data"} == enabled
        held = (await client.call_tool("get_capabilities", {"source": "who"})).data
        assert held["connector_access"] == "provider_link" and not held["configured"]
        assert held["original_source_url"] == SOURCE_PORTALS["who"]
        assert {row["name"] for row in capabilities["tools"]} == {tool.name for tool in await client.list_tools()}
        request = {"entity": "article", "id": "PMID:123", "sections": ["record", "fulltext"]}
        response = (await client.call_tool("get_record", request)).data
    assert response["outcome"] == "partial"
    assert response["sections"]["record"]["data"]["url"].endswith("/123/")
    assert response["sections"]["fulltext"]["error"]["code"] == "source_license_unreleased"
    assert "FIXTURE-HELD-PUBLISHER-ABSTRACT" not in json.dumps(response) + repr(service.runtime.cache.values)
    assert len(http.calls) == 1 and "efetch.fcgi" in http.calls[0][1]


async def test_europepmc_citations_and_original_article_link_survive_recovery():
    fixture = {"id": "123", "source": "MED", "title": "Fixture citation",
               "firstPublicationDate": "2025-01-02", "abstractText": "FIXTURE-RESTRICTED",
               "authorList": {"author": [{"fullName": "Fixture Author", "affiliation": "FIXTURE-RESTRICTED"}]}}
    payload = {"hitCount": 1, "resultList": {"result": [fixture]}}
    http = HTTP(payload, payload)
    service = ResearchService(http=http)
    search = await execute(service, "search_literature", {
        "query": "PMID:123", "filters": {"source": "europepmc"},
    }, scope="audit")
    assert search.outcome == "data" and search.records[0]["pmid"] == "123"
    result = await execute(service, "get_record", {
        "entity": "article", "id": "PMID:123", "sources": ["europepmc"], "sections": ["record", "fulltext"],
    }, scope="audit")
    assert result.outcome == "partial"
    record = result.sections["record"]
    assert record.data["url"] == "https://europepmc.org/article/MED/123"
    assert SOURCE_PORTALS["europepmc"] in " ".join(record.warnings)
    retained = await service.read_evidence(record.recovery["uri"], scope="audit")
    assert retained["value"]["url"] == record.data["url"]
    assert "FIXTURE-RESTRICTED" not in (
        search.model_dump_json() + result.model_dump_json() + json.dumps(retained) + repr(service.runtime.cache.values)
    )
    assert len(http.calls) == 2 and all(call[1].endswith("/search") for call in http.calls)


async def test_ema_projects_human_registry_fields_before_search_and_recovery():
    fixture = {
        "category": "Human", "ema_product_number": "EMEA/H/C/000001", "name_of_medicine": "Fixture",
        "active_substance": "imatinib", "medicine_status": "Authorised",
        "medicine_url": "https://www.ema.europa.eu/en/medicines/human/EPAR/fixture",
        "therapeutic_indication": "FIXTURE-MANUFACTURER-TEXT",
    }
    release = "2026-12-09T06:02:44Z"
    payload = {"meta": {"timestamp": release, "total_records": 2}, "data": [fixture, {
        **fixture, "category": "Veterinary", "name_of_medicine": "FIXTURE-ANIMAL",
    }]}
    http = HTTP(payload, payload)
    service = ResearchService(http=http)
    search = await execute(service, "search_records", {
        "entity": "drug", "query": "imatinib", "filters": {"source": "ema"},
    }, scope="audit")
    assert search.outcome == "data" and [row["id"] for row in search.records] == [fixture["ema_product_number"]]
    result = await execute(service, "get_record", {
        "entity": "drug", "id": fixture["ema_product_number"], "sources": ["ema"], "sections": ["record"],
    }, scope="audit")
    record = result.sections["record"]
    assert record.outcome == "data" and result.provenance[0].source_version == release
    retained = await service.read_evidence(record.recovery["uri"], scope="audit")
    assert retained["value"]["records"][0]["url"] == fixture["medicine_url"]
    unpadded = await execute(ResearchService(http=HTTP(payload)), "get_record", {
        "entity": "drug", "id": "EMEA/H/C/1", "sources": ["ema"], "sections": ["record"],
    }, scope="audit")
    assert unpadded.sections["record"].data["records"][0]["id"] == fixture["ema_product_number"]
    assert "FIXTURE-MANUFACTURER-TEXT" not in repr(service.runtime.cache.values)
    assert "FIXTURE-ANIMAL" not in search.model_dump_json() + json.dumps(retained)


async def test_batch_rejects_held_source_operation_and_keeps_approved_results():
    http = HTTP(PUBMED)
    args = {"calls": [
        {"operation": "query_source", "arguments": {"source": "europepmc", "operation": "get_full_text", "params": {"id": "PMC123"}}},
        {"operation": "get_record", "arguments": {"entity": "article", "id": "PMID:123"}},
    ]}
    result = await execute(ResearchService(http=http), "run_batch", args, scope="audit")
    assert result["outcome"] == "partial"
    assert result["results"][0]["error"]["code"] == "source_license_unreleased"
    assert SOURCE_PORTALS["europepmc"] in result["results"][0]["error"]["correction"]
    assert result["results"][1]["outcome"] == "data" and len(http.calls) == 1


async def test_cpic_exposes_guideline_references_with_original_links():
    row = {"guideline_name": "Published test guideline",
           "guideline_url": "https://www.clinpgx.org/guideline/PA123",
           "genes": [{"symbol": "CYP2C19", "url": "FIXTURE-UNREVIEWED-LINK"}],
           "recommendation": "FIXTURE-UNREVIEWED-DOSE"}
    http = HTTP([row])
    service = ResearchService(http=http)
    result = await execute(service, "get_record", {
        "entity": "pgx", "id": "CYP2C19", "sections": ["guidelines", "recommendations"],
    }, scope="audit")
    assert result.outcome == "partial"
    assert result.sections["guidelines"].data["records"] == [{
        "name": row["guideline_name"], "url": row["guideline_url"], "genes": ["CYP2C19"],
    }]
    assert result.sections["recommendations"].error["code"] == "source_license_unreleased"
    assert len(http.calls) == 1 and http.calls[0][2]["params"]["select"] == "guideline_name,guideline_url,genes"
    assert "FIXTURE-UNREVIEWED" not in repr(service.runtime.cache.values)


async def test_gtr_search_and_exact_accession_return_contact_free_registry_metadata():
    accession = "GTR000007406"
    raw = {"result": {"uids": ["7406"], "7406": {
        "uid": "7406", "accession": accession, "testname": "Registry test", "testtype": "Clinical",
        "directorlist": [{"name": "FIXTURE-DIRECTOR"}], "testurl": "https://untrusted.example/",
        "summary": "FIXTURE-TEST-SUBMITTER",
    }}}
    http = HTTP({"esearchresult": {"count": "1", "idlist": ["7406"]}}, raw, raw)
    service = ResearchService(http=http)
    search = await execute(service, "search_records", {
        "entity": "diagnostic", "query": "FGFR3", "filters": {"source": "gtr"},
    }, scope="audit")
    assert search.records[0]["id"] == accession
    assert search.records[0]["url"] == f"https://www.ncbi.nlm.nih.gov/gtr/tests/{accession}/"
    fetched = await execute(service, "get_record", {
        "entity": "diagnostic", "id": accession, "sections": ["record"],
    }, scope="audit")
    assert fetched.sections["record"].data["records"][0]["id"] == accession
    assert "FIXTURE-" not in fetched.model_dump_json() + repr(service.runtime.cache.values)
    assert "untrusted.example" not in fetched.model_dump_json() + repr(service.runtime.cache.values)


@pytest.mark.parametrize("source", ["pubtator", "litsense2"])
async def test_text_mining_sources_return_citations_without_publisher_passages(source):
    fixture = {"pmid": 123, "pmcid": "PMC123", "title": "Provider record",
               "text": "FIXTURE-PUBLISHER-PASSAGE", "abstract": "FIXTURE-PUBLISHER-ABSTRACT"}
    http = HTTP({"results": [fixture]} if source == "pubtator" else [fixture])
    service = ResearchService(http=http)
    result = await execute(service, "search_literature", {
        "query": "research topic", "filters": {"source": source},
    }, scope="audit")
    assert result.outcome == "data" and result.records[0]["content_scope"] == "bibliographic"
    assert result.records[0]["url"] == "https://pubmed.ncbi.nlm.nih.gov/123/"
    assert "FIXTURE-PUBLISHER" not in result.model_dump_json() + repr(service.runtime.cache.values)


async def test_dailymed_label_locator_explains_scope_and_bypasses_label_text():
    set_id = "12345678-1234-1234-1234-123456789abc"
    release = "Dec 08, 2026 09:54:31PM EST"
    payload = {"metadata": {"current_page": 1, "db_published_date": release, "total_elements": 1},
               "data": [{"setid": set_id, "published_date": "Dec 02, 2026", "spl_version": 4,
                         "title": "FIXTURE-MANUFACTURER-LABEL"}]}
    service = ResearchService(http=HTTP(payload, payload))
    capabilities = await execute(service, "get_capabilities", {"entity": "drug"}, scope="audit")
    assert capabilities["sections"]["label"] == "dailymed"
    request = {"entity": "drug", "id": "imatinib", "sections": ["label"]}
    for args in (request, {**request, "id": set_id, "sources": ["dailymed"]}):
        result = await execute(service, "get_record", args, scope="audit")
        assert result.outcome == "data" and result.provenance[0].source_version == release
        assert result.sections["label"].data["records"] == [{
            "set_id": set_id, "published_date": "Dec 02, 2026", "label_version": 4,
            "url": f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={set_id}",
        }]
        assert "FIXTURE-MANUFACTURER" not in result.model_dump_json() + repr(service.runtime.cache.values)


async def test_pmc_exact_citation_metadata_leaves_body_at_original_source():
    uid = "3531155"
    accession = "PMC" + uid
    mock = HTTP({"result": {"uids": [uid], uid: {"uid": uid, "title": "Fixture citation",
        "articleids": [{"idtype": "pmcid", "value": accession}, {"idtype": "pmid", "value": "23193275"}],
        "abstract": "FIXTURE-PMC-ABSTRACT",
    }}})
    service = ResearchService(http=mock)
    result = await execute(service, "get_record", {
        "entity": "article", "id": accession, "sources": ["pmc"], "sections": ["record", "fulltext"],
    }, scope="audit")
    assert result.outcome == "partial" and result.sections["record"].data["pmcid"] == accession
    assert result.sections["record"].data["url"] == f"https://pmc.ncbi.nlm.nih.gov/articles/{accession}/"
    assert result.sections["fulltext"].error["code"] == "source_license_unreleased"
    assert len(mock.calls) == 1 and "esummary.fcgi" in mock.calls[0][1]
    assert "FIXTURE-PMC-ABSTRACT" not in result.model_dump_json() + repr(service.runtime.cache.values)


async def test_geo_exact_human_series_projects_only_registry_metadata():
    accession = "GSE1000"
    http = HTTP({"esearchresult": {"count": "1", "idlist": ["200001000"]}},
                {"result": {"uids": ["200001000"], "200001000": {
                    "uid": "200001000", "accession": accession, "taxon": "Homo sapiens",
                    "title": "Fixture study", "n_samples": 3, "samples": ["FIXTURE-UNREVIEWED"],
                }}})
    service = ResearchService(http=http)
    args = {"source": "ncbi-records", "operation": "get", "params": {"database": "geo", "accession": accession}}
    result = await execute(service, "query_source", args, scope="audit")
    assert result.sections["ncbi-records"].data["records"] == [{
        "id": accession, "title": "Fixture study", "species": 9606, "reported_sample_count": 3,
        "url": "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE1000",
    }]
    assert http.calls[0][2]["params"]["term"] == "GSE1000[Accession] AND gse[ETYP]"
    assert "FIXTURE-UNREVIEWED" not in result.model_dump_json() + repr(service.runtime.cache.values)
    args["params"]["accession"] = "GSM1000"
    with pytest.raises(ResearchError) as denied:
        await execute(service, "query_source", args, scope="audit")
    assert denied.value.code == "source_license_unreleased" and len(http.calls) == 2


async def test_geo_nonhuman_series_is_outside_scope():
    http = HTTP({"esearchresult": {"count": "1", "idlist": ["200001000"]}},
                {"result": {"uids": ["200001000"], "200001000": {
                    "uid": "200001000", "accession": "GSE1000", "taxon": "Mus musculus",
                    "title": "FIXTURE-HELD-NONHUMAN", "n_samples": 3,
                }}})
    result = await execute(ResearchService(http=http), "query_source", {
        "source": "ncbi-records", "operation": "get", "params": {"database": "geo", "accession": "GSE1000"},
    }, scope="audit")
    assert result.outcome == "unavailable"
    assert result.sections["ncbi-records"].error["code"] == "source_license_unreleased"
    assert "FIXTURE-HELD-NONHUMAN" not in result.model_dump_json()


@pytest.mark.parametrize("public", [True, False])
async def test_cbioportal_study_requires_explicit_public_read_permission(public):
    study_id = "fixture_study"
    http = HTTP({"studyId": study_id, "publicStudy": public, "readPermission": True,
                 "name": "Fixture study", "cancerTypeId": "brca", "pmid": "123,123,456",
                 "description": "FIXTURE-UNREVIEWED", "allSampleCount": 9})
    service = ResearchService(http=http)
    result = await execute(service, "query_source", {
        "source": "cbioportal", "operation": "get_study_reference", "params": {"study_id": study_id},
    }, scope="audit")
    section = result.sections["cbioportal"]
    if public:
        assert section.data == {"source": "cbioportal", "study_id": study_id, "name": "Fixture study",
                                "cancer_type_id": "brca", "pmids": ["123", "456"],
                                "url": "https://www.cbioportal.org/study/summary?id=fixture_study"}
    else:
        assert section.error["code"] == "source_license_unreleased"
    assert "FIXTURE-UNREVIEWED" not in result.model_dump_json() + repr(service.runtime.cache.values)


@pytest.mark.parametrize("source", ["omnipath", "enrichment"])
async def test_scoped_aggregators_return_only_approved_primary_sources(monkeypatch, source):
    original = httpx.AsyncClient
    if source == "omnipath":
        operation, params = "get_interactions", {"proteins": "TP53", "limit": 1}
        wire = [{
            "source": "P04637", "target": "P51587", "source_genesymbol": "TP53", "target_genesymbol": "BRCA2",
            "evidences": {"directed": [], "negative": [], "undirected": [], "positive": [
                {"resource": "SIGNOR", "via": None, "dataset": "omnipath", "references": ["123"]},
                {"resource": "FIXTURE-UNREVIEWED", "references": ["456"]},
            ]},
        }]
        expected = {"type": "positive", "pmids": ["123"]}
    else:
        operation, params = "gene_set", {"genes": ["BRCA1", "BRCA2"]}
        wire = {"meta": {"version": "fixture-v1"}, "result": [{
            "source": "REAC", "native": "REAC:R-HSA-123", "name": "Fixture pathway", "p_value": 0.01,
            "effective_domain_size": 100, "intersection_size": 2, "query_size": 2, "term_size": 10,
            "intersections": ["FIXTURE-UNREVIEWED"],
        }]}
        expected = "https://reactome.org/content/detail/R-HSA-123"

    def respond(request):
        if source == "omnipath":
            assert request.url.params["license"] == "commercial"
            assert request.url.params["resources"] == "SIGNOR"
            assert request.url.params["partners"] == "TP53"
        else:
            query = json.loads(request.content)
            assert query["no_evidences"] and query["sources"] == ["REAC"]
        return httpx.Response(200, json=wire)

    monkeypatch.setattr(transport, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond)))
    service = ResearchService()
    result = await execute(service, "query_source", {
        "source": source, "operation": operation, "params": params,
    }, scope="audit")
    data = result.sections[source].data
    if source == "omnipath":
        assert data["records"][0]["assertions"] == [expected]
        assert data["primary_source"]["name"] == "SIGNOR"
    else:
        assert data["records"][0]["url"] == expected and data["source_release"] == "fixture-v1"
    assert "FIXTURE-UNREVIEWED" not in result.model_dump_json() + repr(service.runtime.cache.values)


@pytest.mark.parametrize("source", ["monarch", "mydisease"])
async def test_mondo_lookup_requires_matching_defining_ontology(source):
    mondo = "MONDO:0005148"
    label = "Fixture label"
    if source == "monarch":
        provider = {"id": mondo, "name": label, "category": "biolink:Disease", "xref": ["FIXTURE-UNREVIEWED"]}
    else:
        provider = {"_id": mondo, "mondo": {"mondo": mondo, "label": label}, "umls": "FIXTURE-UNREVIEWED"}
    primary = {"obo_id": mondo, "label": label, "ontology_name": "mondo",
               "is_defining_ontology": True, "is_obsolete": False}
    operation = "get_mondo_reference" if source == "monarch" else "get_mondo_annotation"
    arguments = {"source": source, "operation": operation, "params": {"mondo_id": mondo}}
    http = HTTP(provider, {"_embedded": {"terms": [primary]}})
    service = ResearchService(http=http)
    result = await execute(service, "query_source", arguments, scope="audit")
    assert result.sections[source].data["label"] == label
    assert result.sections[source].data["primary_source"]["license"] == "CC-BY-4.0"
    assert "FIXTURE-UNREVIEWED" not in result.model_dump_json() + repr(service.runtime.cache.values)
    conflicting = HTTP(provider, {"_embedded": {"terms": [{**primary, "label": "Different term"}]}})
    mismatch = await execute(ResearchService(http=conflicting), "query_source", arguments, scope="audit")
    assert mismatch.sections[source].error["code"] == "identity_mismatch"


async def test_mychem_cross_reference_exposes_only_exact_primary_pubchem_fields():
    inchikey = "BSYNRYMUTXBXSQ-UHFFFAOYSA-N"
    http = HTTP({"_id": inchikey, "pubchem": {"cid": 2244, "inchikey": inchikey, "_license": "http://bit.ly/2AqoLOc"},
                 "drugbank": "FIXTURE-UNREVIEWED"})
    service = ResearchService(http=http)
    result = await execute(service, "query_source", {
        "source": "mychem", "operation": "get_pubchem_reference", "params": {"inchikey": inchikey},
    }, scope="audit")
    assert result.sections["mychem"].data["url"] == "https://pubchem.ncbi.nlm.nih.gov/compound/2244"
    assert http.calls[0][2]["params"]["fields"] == "pubchem.cid,pubchem.inchikey"
    assert "FIXTURE-UNREVIEWED" not in result.model_dump_json() + repr(service.runtime.cache.values)


@pytest.mark.parametrize("change,observed", [("V600E", 7), ("V600K", None), ("K600E", None)])
async def test_cancer_hotspots_v3_uses_exact_residue_and_retains_attribution(change, observed):
    row = {
        "hugoSymbol": "BRAF", "type": "single residue", "residue": "V600",
        "aminoAcidPosition": {"start": 600, "end": 600}, "transcriptId": "ENST00000288602",
        "tumorCount": 12, "variantAminoAcid": {"E": 7},
        "tumorTypeComposition": {"FIXTURE-OMITTED": 12},
    }
    mock = HTTP([row, {**row, "type": "in-frame indel"}, {**row, "residue": "X327"}])
    service = ResearchService(http=mock)
    result = await execute(service, "get_variant_evidence", {
        "id": "BRAF " + change, "sections": ["hotspots"],
    }, scope="audit")
    section = result.sections["hotspots"]
    if change == "K600E":
        assert result.outcome == "error" and section.error["code"] == "identity_mismatch"
        return
    assert result.outcome == "data" and result.provenance[0].source_version == "Cancer Hotspots v3"
    assert mock.calls[0][1:] == (
        "https://www.cancerhotspots.org/api/hotspots/single/byGene/BRAF", {"params": {"version": "v3"}},
    )
    assert len(section.data["records"]) == 1
    record = section.data["records"][0]
    assert record["transcript_id"] == "ENST00000288602"
    assert record["residue_tumor_count"] == 12 and record["requested_substitution_tumor_count"] == observed
    assert record["requested_substitution_status"] == ("reported_in_hotspot" if observed else "not_reported")
    retained = await service.read_evidence(section.recovery["uri"], scope="audit")
    assert retained["value"]["database_license"]["id"] == "ODbL-1.0"
    assert retained["provenance"][0]["source_version"] == "Cancer Hotspots v3"
    assert "FIXTURE-OMITTED" not in (result.model_dump_json() + repr(service.runtime.cache.values) + str(retained))


async def test_cancer_hotspots_provider_identity_drift_is_an_error():
    service = ResearchService(http=HTTP([{"hugoSymbol": "KRAS"}]))
    result = await execute(service, "get_variant_evidence", {
        "id": "BRAF V600E", "sections": ["hotspots"],
    }, scope="audit")
    assert result.outcome == "error"
    assert result.sections["hotspots"].error["code"] == "identity_mismatch"


async def test_orcid_public_profile_uses_only_the_attested_cc0_snapshot(monkeypatch, tmp_path):
    from biomedmcp.native import orcid_snapshot

    known, absent = "0000-0002-1825-0097", "0000-0001-5109-3700"
    path = tmp_path / "snapshot.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA application_id={orcid_snapshot.APPLICATION_ID}")
        db.execute("CREATE TABLE profiles (id INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE manifest (snapshot_date TEXT, profile_count INTEGER)")
        db.execute("INSERT INTO manifest VALUES (?, 1)", (orcid_snapshot.SNAPSHOT_DATE,))
        db.execute("INSERT INTO profiles VALUES (?)", (orcid_snapshot.numeric_id(known),))
        db.commit()
    monkeypatch.setattr(orcid_snapshot, "PROFILE_COUNT", 1)
    wire = HTTP()
    service = ResearchService(http=wire)
    held = await execute(service, "get_capabilities", {"source": "orcid"}, scope="audit")
    assert held["connector_access"] == "provider_link"
    monkeypatch.setenv("UBI_ORCID_PUBLIC_INDEX", str(path))
    monkeypatch.setenv("UBI_ORCID_PUBLIC_INDEX_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    current = await execute(service, "get_capabilities", {"source": "orcid"}, scope="audit")
    assert current["connector_access"] == "scoped_data" and current["configured"]
    arguments = {"entity": "author", "id": "orcid:" + known}
    first = await execute(service, "get_record", arguments, scope="audit")
    section = first.sections["record"]
    assert first.outcome == "data" and first.provenance[0].source_version.endswith("(2026-10-13)")
    assert section.data["records"] == [{"id": known, "url": "https://orcid.org/" + known}]
    assert section.data["dataset"]["license"] == "https://creativecommons.org/publicdomain/zero/1.0/"
    missing = await execute(service, "get_record", {**arguments, "id": "orcid:" + absent}, scope="audit")
    assert missing.outcome == "partial"
    assert missing.sections["record"].data["records"] == []
    assert missing.sections["record"].data["snapshot_membership"] == "not_listed"
    assert missing.provenance[0].source_version.endswith("(2026-10-13)")
    with path.open("ab") as output:
        output.write(b"changed")
    altered = await execute(service, "get_record", arguments, scope="audit")
    assert altered.sections["record"].error["code"] == "source_unavailable"
    assert not wire.calls


def test_orcid_import_persists_only_unique_ids(tmp_path):
    archive_io = BytesIO()
    sample = (
        'id,value\nNone,"Author, Example [0000-0002-1825-0097]"\n'
        '10.1000/fixture,"Author, Example [0000-0002-1825-0097]"\n'
        'None,[0000-0001-5109-3700]\n'
    ).encode()
    with tarfile.open(fileobj=archive_io, mode="w:gz") as archive:
        duplicate = b"id,value\nNone,[0000-0001-5109-3700]\n"
        for filename, content in [("1-2.csv", sample), ("3-4.csv", duplicate)]:
            member = tarfile.TarInfo("doi_orcid_index_2026/" + filename)
            member.size = len(content)
            archive.addfile(member, BytesIO(content))
    script = Path(__file__).parents[3] / "scripts/import-orcid-public-index.py"
    compile_index = runpy.run_path(str(script))["compile_index"]
    compile_index.__globals__["PROFILE_COUNT"] = 2
    archive_io.seek(0)
    output = tmp_path / "members.sqlite"
    compile_index(archive_io, output)
    with closing(sqlite3.connect(output)) as db:
        assert db.execute("SELECT id FROM profiles ORDER BY id").fetchall() == [(15109370,), (21825009,)]
    assert b"Example" not in output.read_bytes()


async def test_hpa_recovers_only_its_human_gene_aggregates(monkeypatch):
    from biomedmcp.native import hpa_public

    ensembl = "ENSG00000000003"
    raw = BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr(hpa_public.MEMBER, hpa_public.HEADER + b"\n"
                         b"ENSG00000000003\tTSPAN6\tliver\t20.8\t25.9\t19.3\n"
                         b"ENSG00000000005\tFIXTURE-OTHER-GENE\tbrain\t1\t0\t5.4\n")
    http = HTTP(raw.getvalue())
    monkeypatch.setattr(hpa_public, "EXPORT_SHA256", hashlib.sha256(raw.getvalue()).hexdigest())
    service = ResearchService(http=http)
    original_record = service.providers.record

    async def qualified_gene(entity, value, **kwargs):
        if entity == "gene":
            return {"qualified_identity": {"symbol": "TSPAN6"}, "ensembl_id": ensembl}
        return await original_record(entity, value, **kwargs)

    monkeypatch.setattr(service.providers, "record", qualified_gene)
    result = await execute(service, "get_record", {
        "entity": "gene", "id": ensembl, "sections": ["hpa"],
    }, scope="audit")
    section = result.sections["hpa"]
    assert result.outcome == "data" and result.provenance[0].source_version == "26.0"
    assert section.data["records"] == [{"gene": ensembl, "gene_symbol": "TSPAN6", "tissue": "liver",
                                         "value": 19.3, "unit": "nTPM"}]
    assert http.calls[0][1] == hpa_public.URL
    assert http.calls[0][2]["redirect_to"] == hpa_public.CURRENT_URL
    retained = await service.read_evidence(section.recovery["uri"], scope="audit")
    assert retained["value"]["records"] == section.data["records"]
    assert "FIXTURE-OTHER-GENE" not in repr(service.runtime.cache.values) + json.dumps(retained)


@pytest.mark.parametrize("redirect_allowed", [True, False])
async def test_hpa_versioned_url_only_follows_the_publisher_download(monkeypatch, redirect_allowed):
    from biomedmcp.native import hpa_public
    from biomedmcp.native.http import ProviderHTTP

    real = httpx.AsyncClient
    urls = []

    def download(request):
        urls.append(str(request.url))
        if len(urls) == 1:
            target = hpa_public.CURRENT_URL if redirect_allowed else hpa_public.SITE + "/unexpected"
            return httpx.Response(302, headers={"Location": target})
        return httpx.Response(200, content=b"fixture")

    monkeypatch.setattr(transport, "AsyncClient", lambda **kwargs: real(transport=httpx.MockTransport(download)))
    request = ProviderHTTP().request("GET", hpa_public.URL, binary=True, redirect_to=hpa_public.CURRENT_URL)
    if redirect_allowed:
        assert await request == b"fixture"
        assert urls == [hpa_public.URL, hpa_public.CURRENT_URL]
    else:
        with pytest.raises(ResearchError) as denied:
            await request
        assert denied.value.code == "source_contract_changed" and urls == [hpa_public.URL]


def test_public_profile_licenses_and_source_releases(monkeypatch):
    from biomedmcp.source_licensing import notice, review

    monkeypatch.delenv("UBI_RELEASE_PROFILE")
    assert review("reactome")["license"] == "CC-BY-4.0"
    assert review("orcid")["license"] != "CC0-1.0"
    monkeypatch.setenv("UBI_RELEASE_PROFILE", "public-research-v1")
    assert review("reactome")["license"] == review("orcid")["license"] == "CC0-1.0"
    assert "CC0 pathway database records" in notice("reactome", version="95")
    for source, license_name in [("cbioportal", "ODbL-1.0"), ("alphamissense", "CC-BY-4.0"),
                                 ("protein-atlas", "CC-BY-4.0"), ("surechembl", "CC-BY-4.0")]:
        text = notice(source, version="fixture-release")
        assert license_name in text and "Source release: fixture-release." in text
    assert "None" not in notice("chembl")
    assert review("cancerhotspots")["reviewed_on"] == "2026-12-09"


async def test_trial_registry_shows_approved_criteria_and_provider_processing_date(monkeypatch):
    service_time = "2026-12-08T10:00:05"
    http = HTTP({"dataTimestamp": service_time}, {"dataTimestamp": service_time})
    service = ResearchService(http=http)
    raw = study("NCT02392559")
    raw["protocolSection"]["eligibilityModule"].update(minimumAge="18 Years", eligibilityCriteria="FIXTURE-HELD-CRITERIA")
    raw["protocolSection"]["contactsLocationsModule"]["centralContacts"] = [{"name": "FIXTURE-HELD-CONTACT"}]

    async def checked_trial(source, operation, params):
        assert (source, operation, params["nct_id"]) == ("clinical-trials", "get_study_details", "NCT02392559")
        return raw

    monkeypatch.setattr(service.adapters, "call", checked_trial)
    result = await execute(service, "get_record", {
        "entity": "trial", "id": "NCT02392559", "sections": ["eligibility", "contacts"],
    }, scope="audit")
    assert result.outcome == "partial"
    assert result.sections["eligibility"].data["minimumAge"] == "18 Years"
    assert result.provenance[0].source_version == service_time
    assert result.sections["contacts"].error["code"] == "source_license_unreleased"
    assert "FIXTURE-HELD" not in result.model_dump_json() + repr(service.runtime.cache.values)


async def test_clinvar_recovery_checks_the_canonical_ncbi_permission(monkeypatch):
    from biomedmcp.native import clinvar

    service = ResearchService(http=HTTP())

    async def public_assertions(*args):
        return {"record_type": "clinvar_assertions", "records": [{"source": "ClinVar", "id": "VCV000000001"}]}

    monkeypatch.setattr(clinvar, "assertions", public_assertions)
    result = await execute(service, "get_variant_evidence", {
        "id": "rs11591147", "sections": ["clinvar"],
    }, scope="audit")
    retained = result.sections["clinvar"].recovery
    action = retained["action"]
    data = await execute(service, action["tool"], action["arguments"], scope="audit")
    assert data["snapshot_sha256"] == retained["snapshot_sha256"]
    assert data["provenance"][0]["sources"] == ["ncbi"]


async def test_retained_evidence_is_bound_to_profile_caller_and_permissions(monkeypatch):
    key = b"synthetic-cursor-key-for-public-snapshots"
    service = ResearchService(runtime=ProviderRuntime(cursor_key=key))
    fixture = list(range(60))
    proof = Provenance(evidence_id="e-evidence", source="pubmed", content_hash="synthetic")
    stored = await service.evidence.publish(fixture, proof, {}, scope="originating-user")
    args = stored["action"]["arguments"]
    first = await execute(service, "read_evidence", args, scope="originating-user")
    second = await execute(service, "read_evidence", first["next_action"]["arguments"], scope="originating-user")
    assert first["value"] + second["value"] == fixture[:50]
    assert first["snapshot_sha256"] == second["snapshot_sha256"] == stored["snapshot_sha256"]
    with pytest.raises(ResearchError) as wrong_caller:
        await execute(service, "read_evidence", args, scope="other-user")
    assert wrong_caller.value.code == "evidence_unavailable"
    held = await service.evidence.publish(fixture, proof.model_copy(update={"source": "who"}), {}, scope="originating-user")
    with pytest.raises(ResearchError) as denied:
        await execute(service, "read_evidence", held["action"]["arguments"], scope="originating-user")
    assert denied.value.code == "source_access_denied"
    monkeypatch.delenv("UBI_RELEASE_PROFILE")
    assert ProviderRuntime(cursor_key=key).cursors.key != service.runtime.cursors.key


@pytest.mark.parametrize("source,operation,params", [
    ("pdb", "get_structure_info", {"pdb_id": "4HHB", "format": "mmcif"}),
    ("ensembl", "map_coordinates", {"region": "1:1000-1200", "species": "mus_musculus",
                                     "source_assembly": "GRCm38", "target_assembly": "GRCm39"}),
    ("chembl", "search_compounds", {"query": "aspirin", "search_type": "similarity", "smiles": "CC"}),
    ("chembl", "get_compound_details", {"chembl_id": "CHEMBL25", "include_structure": True}),
    ("gtex", "get_sample", {"sample_id": "public-fixture"}),
    ("openfda", "search_recalls", {"query": "fixture", "recall_type": "device"}),
    ("reactome", "get_pathway_diagram", {"pathway_id": "R-HSA-191273"}),
])
async def test_new_provider_grants_reject_other_content_before_acquisition(source, operation, params):
    service = ResearchService(http=HTTP())
    with pytest.raises(ResearchError) as caught:
        await execute(service, "query_source", {"source": source, "operation": operation, "params": params}, scope="audit")
    assert caught.value.code == "source_license_unreleased"
    assert not service.runtime.cache.values


async def test_public_uniprot_projects_before_cache_and_recovery(monkeypatch):
    service = ResearchService(http=HTTP())

    async def protein(source, operation, params):
        assert (source, operation, params["include_features"]) == ("uniprot", "query_proteins", False)
        return {"primaryAccession": "P04637", "organism": {"taxonId": 9606},
                "sequence": {"length": 393, "value": "FIXTURE-PRIVATE-SEQUENCE"},
                "features": [{"description": "FIXTURE-HELD-FEATURE"}]}

    monkeypatch.setattr(service.adapters, "call", protein)
    result = await execute(service, "get_record", {"entity": "protein", "id": "P04637", "sections": ["record"]}, scope="audit")
    section = result.sections["record"]
    assert section.data["primaryAccession"] == "P04637" and section.data["sequence"] == {"length": 393}
    action = section.recovery["action"]
    recovered = await execute(service, action["tool"], action["arguments"], scope="audit")
    assert recovered["value"]["sequence"] == {"length": 393}
    assert "FIXTURE-" not in result.model_dump_json() + repr(service.runtime.cache.values)


async def test_public_chembl_retains_release_and_approved_identity_only(monkeypatch):
    from chembl_mcp import server

    calls = []

    async def provider(endpoint, params=None, chembl_id=None):
        calls.append(endpoint)
        if endpoint == "status":
            return {"chembl_db_version": "ChEMBL_36"}
        assert chembl_id == "CHEMBL25"
        return {"molecule_chembl_id": "CHEMBL25", "pref_name": "ASPIRIN", "max_phase": 4,
                "molecule_structures": {"canonical_smiles": "FIXTURE-HELD-STRUCTURE"}}

    monkeypatch.setattr(server, "chembl_api_request", provider)
    service = ResearchService(http=HTTP())
    result = await execute(service, "query_source", {"source": "chembl", "operation": "get_compound_details",
                                                        "params": {"chembl_id": "CHEMBL25"}}, scope="audit")
    section = result.sections["chembl"]
    assert section.data["source_release"] == "ChEMBL_36"
    assert section.data["pref_name"] == "ASPIRIN" and calls == ["status", "molecule", "status"]
    assert "FIXTURE-HELD-STRUCTURE" not in result.model_dump_json() + repr(service.runtime.cache.values)
