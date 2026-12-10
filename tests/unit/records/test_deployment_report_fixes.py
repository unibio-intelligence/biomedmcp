"""Synthetic regression coverage for the hosted deployment recheck."""

import pytest
from clinical_trials_helpers import study
from fastmcp import Client
from jsonschema import Draft202012Validator
from native_helpers import HTTP, PUBMED
from test_research_contracts import Adapters

from biomedmcp.contracts import Provenance
from biomedmcp.dispatch import execute
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError
from biomedmcp.mcp.server import create_server
from biomedmcp.native import PREVIOUS_REVISION, REVISION
from biomedmcp.native.literature import Literature, article_id, explain_publication_dates, rank_articles
from biomedmcp.recovery import parse_uri
from biomedmcp.runtime import ProviderRuntime, digest


class AuditAdapters(Adapters):
    def __init__(self, *trial_pages):
        super().__init__()
        self.trial_pages = iter(trial_pages)
        self.ingredient = "ATORVASTATIN"

    async def call(self, source, operation, params):
        if source == "mygene":
            return await super().call(source, operation, params)
        self.calls.append((source, operation, params))
        if source == "clinical-trials":
            return next(self.trial_pages)
        if source == "chembl":
            return {"molecule_chembl_id": params["chembl_id"], "pref_name": self.ingredient}
        if source == "orange-book":
            return {"results": [{"Ingredient": "ATORVASTATIN CALCIUM", "Appl_No": "020702"}], "total_found": 1}
        raise AssertionError(source)


async def test_chemical_id_and_name_scope_same_ingredient_queries(monkeypatch):
    adapters = AuditAdapters()
    service = ResearchService(adapters=adapters)
    labels = []

    async def fda(endpoint, query, *, limit):
        labels.append((endpoint, query.casefold(), limit))
        return [{"id": "verified-label"}]

    monkeypatch.setattr(service.providers, "fda", fda)
    arguments = {"entity": "drug", "sections": ["label", "approvals"], "freshness": "fresh"}
    for identity in ("atorvastatin", "chembl1487"):
        result = await execute(service, "get_record", {"id": identity, **arguments}, scope="audit")
        assert all(result.sections[name].outcome == "data" for name in arguments["sections"])
    assert labels[0] == labels[1]
    assert [call[2]["ingredient"].casefold() for call in adapters.calls if call[0] == "orange-book"] == [
        "atorvastatin", "atorvastatin",
    ]
    assert result.query["qualified_identity"]["input_chembl_id"] == "CHEMBL1487"
    assert {proof.source for proof in result.provenance} == {"chembl", "openfda", "orange-book"}

    adapters.ingredient = None
    before = len(labels)
    unresolved = await execute(service, "get_record", {"id": "CHEMBL1488", **arguments}, scope="audit")
    assert unresolved.sections["label"].error["code"] == "unresolved_identity"
    assert unresolved.sections["approvals"].outcome == "error" and len(labels) == before


async def test_connector_related_control_and_reader_actions_are_callable(monkeypatch):
    monkeypatch.setenv("UBI_PROFILE", "local")
    monkeypatch.setenv("UBI_BUILD_REVISION", "a" * 40)
    first = {"studies": [study("NCT00000001")], "totalCount": 2, "nextPageToken": "next"}
    second = {"studies": [study("NCT00000002")], "totalCount": 2}
    service = ResearchService(adapters=AuditAdapters(first, second))
    proof = Provenance(evidence_id="e-audit", source="pubmed", content_hash="synthetic")
    retained = await service.evidence.publish(list(range(40)), proof, {}, scope="local")
    async with Client(create_server(service=service)) as client:
        tools = {tool.name: tool.input_schema for tool in await client.list_tools()}
        root = (await client.call_tool("get_capabilities", {})).data
        assert {tool["name"] for tool in root["tools"]} == set(tools)
        assert root["build_revision"] == "a" * 40
        assert all("allOf" not in tools[tool] for tool in ("search_records", "get_record"))
        page = (await client.call_tool(
            "find_related", {"entity": "gene", "id": "BRAF", "relation": "trials", "limit": 1}
        )).data
        action = next(action for action in page["next_actions"] if action["tool"] == "find_related")
        Draft202012Validator(tools[action["tool"]]).validate(action["arguments"])
        other = (await client.call_tool(action["tool"], action["arguments"])).data
        assert other["query"]["relation_from"] == page["query"]["relation_from"]
        assert other["records"][0]["url"].endswith("NCT00000002")
        assert page["records"][0]["url"].endswith("NCT00000001")
        action = retained["action"]
        Draft202012Validator(tools[action["tool"]]).validate(action["arguments"])
        view = (await client.call_tool(action["tool"], action["arguments"])).data
        assert view["value"] == list(range(25))
        followup = view["next_action"]
        tail = (await client.call_tool(followup["tool"], followup["arguments"])).data
        assert tail["value"] == list(range(25, 40))
        assert tail["snapshot_sha256"] == view["snapshot_sha256"] == retained["snapshot_sha256"]
    with pytest.raises(ResearchError) as denied:
        await execute(service, "read_evidence", {"uri": retained["uri"]}, scope="another-account")
    assert denied.value.code == "evidence_unavailable"


async def test_trial_country_and_human_phase_preserve_registry_scope():
    def trial(n, locations):
        row = study(f"NCT{n:08d}")
        row["protocolSection"]["contactsLocationsModule"] = {"locations": locations}
        return row

    adapters = AuditAdapters(
        {"studies": [trial(1, []), trial(2, [{"country": "France"}]), trial(3, [{"country": "United States"}])],
         "totalCount": 3},
    )
    service = ResearchService(adapters=adapters)
    args = {"query": "synthetic", "filters": {"phase": "phase 2/3", "status": "completed", "country": "United States"}}
    result = await execute(service, "search_trials", args, scope="audit")
    assert [row["url"].split("/")[-1] for row in result.records] == ["NCT00000003"]
    assert adapters.calls[0][2]["phase"] == "PHASE2_PHASE3"
    assert adapters.calls[0][2]["status"] == "COMPLETED"
    assert result.query["execution"]["source_pagination"]["clinical-trials"]["filtered_rows"] == 2
    for filter, code in (({"phase": "PHASE6"}, "invalid_parameters"), ({"country": "France", "source": "nci"}, "unsupported_filter")):
        with pytest.raises(ResearchError) as invalid:
            await execute(service, "search_trials", {**args, "filters": filter}, scope="audit")
        assert invalid.value.code == code
    assert len(adapters.calls) == 1


@pytest.mark.parametrize("identifier", ["doi:10.1234/SYNTHETIC", "https://doi.org/10.1234/SYNTHETIC", "10.1234/synthetic"])
async def test_copied_doi_resolves_and_pubmed_date_basis_survives(identifier):
    http = HTTP({"esearchresult": {"idlist": ["123"], "count": "1"}}, PUBMED)
    result = await Literature(http).search_source(
        "pubmed", identifier, {"date_from": "2020-01-01", "date_basis": "online"}, 2,
    )
    assert result[0]["doi"] == "10.1234/synthetic"
    params = http.calls[0][2]["params"]
    assert '"10.1234/synthetic"[Article Identifier]' in params["term"]
    assert '"2020/01/01"[EPDAT]' in params["term"] and "datetype" not in params
    assert result[0]["publication_dates"][0]["basis"] == "issue"


def test_legacy_wiley_doi_copies_and_resolver_links():
    from urllib.parse import quote

    doi = "10.1002/(SICI)1097-0142(19980215)82:4<757::AID-CNCR19>3.0.CO;2-C"
    assert article_id(doi) == ("doi", doi.lower())
    assert article_id("https://doi.org/" + quote(doi, safe="/")) == ("doi", doi.lower())


def test_federated_date_sort_uses_year_of_provider_reported_season():
    season = {"basis": "issue", "value": "2026 Winter", "precision": "provider_text"}
    month = {"basis": "issue", "value": "2025-12", "precision": "month"}
    rows = [
        {"pmid": "123", "sources": ["europepmc"], "publication_dates": [month]},
        {"pmid": "456", "sources": ["pubmed"], "publication_dates": [season]},
    ]
    for row in rows:
        explain_publication_dates(row, row["sources"][0], {"sort": "date"})
    ranked = rank_articles(rows, "fixture", sort="date")
    assert [row["pmid"] for row in ranked] == ["456", "123"]
    assert ranked[0]["publication_dates"] == [season]


@pytest.mark.parametrize("output", ["summary", "full"])
async def test_pubmed_filter_explains_online_match_and_preserves_issue_precision(output):
    xml = PUBMED.replace("<Article>", '<Article PubModel="Electronic-Print">').replace(
        "</Article>", '<ArticleDate DateType="Electronic"><Year>2025</Year><Month>12</Month>'
        "<Day>04</Day></ArticleDate></Article>"
    )
    xml = xml.replace(
        "<PubDate><Year>2024</Year><Month>03</Month><Day>12</Day></PubDate>",
        "<PubDate><Year>2026</Year></PubDate>",
    )
    http = HTTP({"esearchresult": {"idlist": ["123"], "count": "1"}}, xml)
    service = ResearchService(http=http)
    args = {"query": "PMID:123", "output": output, "filters": {
        "source": "pubmed", "date_from": "2025-01-01", "date_to": "2025-12-31", "sort": "date",
    }}
    result = await execute(service, "search_literature", args, scope="audit")
    row = result.records[0]
    assert {"basis": "issue", "value": "2026", "precision": "year"} in row["publication_dates"]
    online = {"basis": "online", "value": "2025-12-04", "precision": "day"}
    assert row["publication_date_matches"][0]["reported_dates_in_range"] == [online]
    assert row["publication_date_orders"] == [{"source": "pubmed", "rule": "provider_publication_date_order"}]
    assert result.query["execution"]["ranking"] == "provider"
    assert result.query["execution"]["date_sort_rule"] == "selected_provider_publication_date_order"


async def test_pubmed_date_search_preserves_provider_order_across_pages():
    def xml_rows(ids):
        # EFetch batch order differs from the sorted ESearch ID stream.
        wrapper, content = PUBMED.split("<PubmedArticle>", 1)
        entry = content.split("</PubmedArticle>", 1)[0]
        records = []
        for pmid, date in ids:
            record = entry.replace("<PMID>123</PMID>", f"<PMID>{pmid}</PMID>")
            record = record.replace("10.1234/synthetic", f"10.1234/synthetic-{pmid}")
            record = record.replace("PMC123", f"PMC{pmid}")
            record = record.replace("<PublicationType>Retracted Publication</PublicationType>", "")
            record = record.replace("<Month>03</Month><Day>12</Day>", date)
            records.append("<PubmedArticle>" + record + "</PubmedArticle>")
        return wrapper + "".join(records) + "</PubmedArticleSet>"

    http = HTTP(
        {"esearchresult": {"idlist": ["125", "124"], "count": "4"}},
        xml_rows([("124", "<Month>06</Month>"), ("125", "<Month>06</Month>")]),
        {"esearchresult": {"idlist": ["123", "126"], "count": "4"}},
        xml_rows([("126", "<Month>09</Month><Day>30</Day>"), ("123", "")]),
    )
    service = ResearchService(http=http)
    args = {"query": "synthetic", "limit": 2, "filters": {"source": "pubmed", "sort": "date", "ranking_mode": "provider"}}
    first = await execute(service, "search_literature", args, scope="audit")
    action = next(action for action in first.next_actions if action["tool"] == "search_literature")
    second = await execute(service, action["tool"], action["arguments"], scope="audit")
    assert [[record["pmid"] for record in page.records] for page in (first, second)] == [["125", "124"], ["123", "126"]]
    assert [record["ranking"]["provider_order_position"] for page in (first, second) for record in page.records] == [1, 2, 3, 4]
    assert not second.next_cursor


async def test_country_aliases_replay_same_scope_and_reject_another_country():
    def trial(n, country):
        row = study(f"NCT{n:08d}")
        protocol = row["protocolSection"]
        protocol["designModule"]["phases"] = ["PHASE3"]
        protocol["conditionsModule"]["conditions"] = ["Familial hypercholesterolemia"]
        protocol["contactsLocationsModule"] = {"locations": [{"country": country}]} if country else {}
        return row

    rows = [trial(n, "United States") for n in range(1, 9)] + [trial(9, "Canada"), trial(10, None)]
    records = {row["protocolSection"]["identificationModule"]["nctId"]: row for row in rows}
    page = {"studies": rows, "totalCount": len(rows)}

    class ReviewerTrials(AuditAdapters):
        async def call(self, source, operation, params):
            if operation == "get_study_details":
                assert source == "clinical-trials"
                self.calls.append((source, operation, params))
                return records[params["nct_id"]]
            return await super().call(source, operation, params)

    adapters = ReviewerTrials(page, page, page)
    service = ResearchService(adapters=adapters)
    filters = {"source": "clinical-trials", "phase": "PHASE3", "status": "COMPLETED", "country": "US"}
    args = {"query": "familial hypercholesterolemia", "filters": filters, "limit": 4, "freshness": "fresh"}
    first = await execute(service, "search_trials", args, scope="audit")
    canonical = await execute(service, "search_trials", {**args, "filters": {**filters, "country": "United States"}}, scope="audit")
    alternate = await execute(service, "search_trials", {**args, "filters": {**filters, "country": "USA"}}, scope="audit")
    first_pages = [[row["identities"][0]["value"] for row in result.records] for result in (first, canonical, alternate)]
    assert len(first_pages[0]) == 4 and first_pages[0] == first_pages[1] == first_pages[2]
    alias_action = next(action for action in first.next_actions if action["tool"] == "search_trials")
    action = next(action for action in canonical.next_actions if action["tool"] == "search_trials")
    alias_second = await execute(service, alias_action["tool"], alias_action["arguments"], scope="audit")
    second = await execute(service, action["tool"], action["arguments"], scope="audit")
    assert [row["identities"] for row in alias_second.records] == [row["identities"] for row in second.records]
    ids = first_pages[0] + [row["identities"][0]["value"] for row in second.records]
    assert len(second.records) == 4 and len(set(ids)) == len(ids) == 8
    for result in (first, canonical, alternate, alias_second, second):
        assert result.query["filters"] == {**filters, "country": "United States"}
        assert all(row["phases"] == ["PHASE3"] and row["status"] == "COMPLETED" for row in result.records)
    for nct_id in ids:
        record = await execute(service, "get_record", {"entity": "trial", "id": nct_id, "sections": ["locations"]}, scope="audit")
        assert any(site["country"] == "United States" for site in record.sections["locations"].data["locations"])
    with pytest.raises(ResearchError) as mismatched:
        await execute(service, "search_trials", {**action["arguments"], "filters": {**filters, "country": "CA"}}, scope="audit")
    assert mismatched.value.code == "invalid_cursor"
    with pytest.raises(ResearchError) as invalid:
        await execute(service, "search_trials", {**args, "filters": {"country": "Zzz Invalid Country"}}, scope="audit")
    assert invalid.value.details == [{"path": "$.filters.country", "constraint": "registry_country"}]
    searches = [params for _, operation, params in adapters.calls if operation == "search_studies"]
    assert len(searches) == 3
    assert all((params["location"], params["phase"], params["status"]) == ("United States", "PHASE3", "COMPLETED") for params in searches)


def test_bonaire_matches_the_registry_country():
    from biomedmcp.trial_records import country_name

    assert country_name("Bonaire, Saint Eustatius and Saba") == "Bonaire, Saint Eustatius and Saba"


async def test_version_bump_keeps_compatible_cursors_and_snapshots_in_their_original_scope(monkeypatch):
    key = b"synthetic-cursor-key-across-a-version-upgrade"
    service = ResearchService(runtime=ProviderRuntime(cursor_key=key))
    query = {"implementation": REVISION, "entity": "trial", "query": "synthetic"}
    legacy = service.runtime.cursors.encode(query={**query, "implementation": PREVIOUS_REVISION}, scope="audit", offset=3)
    assert service.runtime.cursors.decode(legacy, query=query, scope="audit") == 3
    with pytest.raises(ResearchError):
        service.runtime.cursors.decode(legacy, query=query, scope="different-caller")

    proof = Provenance(evidence_id="e-legacy", source="pubmed", content_hash="synthetic")
    with monkeypatch.context() as legacy_store:
        # This previous release used a bare nonce for account-scoped snapshots.
        legacy_store.setattr(service.evidence, "signing_key", None)
        stored = await service.evidence.publish([1, 2, 3], proof, {}, scope="audit")
    handle, *_ = parse_uri(stored["uri"])
    cache = service.runtime.cache
    current_key = service.evidence.key("audit", handle)
    value = await cache.get(current_key)
    cache.values.pop(current_key)
    value.pop("snapshot_sha256")
    value["implementation"] = PREVIOUS_REVISION
    value["snapshot_sha256"] = digest(value)
    await cache.put(service.evidence.key("audit", handle, revision=PREVIOUS_REVISION), value, 60)
    assert (await service.read_evidence(stored["uri"], scope="audit"))["value"] == [1, 2, 3]
    with pytest.raises(ResearchError):
        await service.read_evidence(stored["uri"], scope="different-caller")

    monkeypatch.setenv("UBI_RELEASE_PROFILE", "public-research-v1")
    with pytest.raises(ResearchError):
        await service.read_evidence(stored["uri"], scope="audit")


async def test_gwas_synonym_discovery_and_exact_study_routes():
    trait = {"obo_id": "EFO:0001234", "type": "class", "label": "low density lipoprotein cholesterol",
             "synonym": ["LDL cholesterol"]}
    http = HTTP(
        {"response": {"docs": [trait], "numFound": 1, "start": 0}},
        {"response": {"docs": [trait], "numFound": 1, "start": 0}},
        {"accession_id": "GCST90091549", "disease_trait": "synthetic GWAS control", "pubmed_id": 123},
    )
    service = ResearchService(http=http)
    for label in ("LDL cholesterol", trait["label"]):
        result = await execute(service, "search_records", {"entity": "gwas", "query": label}, scope="audit")
        assert result.records[0]["record_type"] == "gwas_trait"
        assert result.next_actions[0]["arguments"]["filters"] == {"trait": trait["obo_id"]}
    study_result = await execute(service, "get_record", {"entity": "gwas", "id": "GCST90091549"}, scope="audit")
    assert study_result.sections["record"].data["record_type"] == "gwas_study"
    assert study_result.sections["record"].data["pubmed_id"] == "123"
    assert http.calls[-1][1].endswith("/studies/GCST90091549")
