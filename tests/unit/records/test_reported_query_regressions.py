"""Regression cases from the December 7 real-client research audit."""

from copy import deepcopy

import pytest
from native_helpers import HTTP
from test_research_contracts import Adapters

from biomedmcp.contracts import Entity, GetRequest, Provenance, ResearchResult, Section
from biomedmcp.dispatch import execute
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError
from biomedmcp.native.literature import Literature


def paper(**changes):
    return {"id": "123", "source": "MED", "title": "Synthetic CRISPR study",
            "firstPublicationDate": "2026-01-15", "isOpenAccess": "Y", **changes}


@pytest.mark.parametrize("sort,expected", [("date", "FIRST_PDATE_D desc"), ("citations", "CITED desc")])
async def test_epmc_sort_is_separate_from_all_boolean_predicates(sort, expected):
    http = HTTP({"resultList": {"result": [paper()]}})
    result = await Literature(http).search_source("europepmc", "CRISPR base editing",
        {"no_preprints": True, "date_from": "2025-01-01", "sort": sort}, 3)
    params = http.calls[0][2]["params"]
    assert params["sort"] == expected
    assert params["query"] == "(CRISPR base editing) AND NOT SRC:PPR AND FIRST_PDATE:[2025-01-01 TO 3000-01-01]"
    assert result[0]["pmid"] == "123"


@pytest.mark.parametrize("row,filters", [
    (paper(source="PPR"), {"no_preprints": True}),
    (paper(pubTypeList={"pubType": ["preprint"]}), {"no_preprints": True}),
    (paper(firstPublicationDate="2024-12-31"), {"date_from": "2025-01-01"}),
    (paper(firstPublicationDate="2027-01-01"), {"date_to": "2026-12-07"}),
    (paper(firstPublicationDate=None), {"date_from": "2025-01-01"}),
    (paper(isOpenAccess="N"), {"open_access": True}),
])
async def test_contradictory_epmc_rows_are_not_successful_filtered_evidence(row, filters):
    with pytest.raises(ResearchError) as caught:
        await Literature(HTTP({"resultList": {"result": [row]}})).search_source("europepmc", "CRISPR", filters, 3)
    assert caught.value.code == "invalid_source_response"


ACTIVE = {"_id": "MONDO:0800504", "mondo": {"mondo": "MONDO:0800504", "label": "idiopathic pulmonary fibrosis", "is_obsolete": False}}
DOG = {"_id": "MONDO:1011543", "mondo": {"mondo": "MONDO:1011543", "label": "idiopathic pulmonary fibrosis, dog"}}
OLD = {"_id": "MONDO:0008345", "mondo": {"mondo": "MONDO:0008345", "label": "obsolete idiopathic pulmonary fibrosis", "is_obsolete": True, "consider": ["MONDO:0800497", "MONDO:0800504"]}}


class Diseases(Adapters):
    def __init__(self, rows=None):
        super().__init__()
        self.rows = [DOG, ACTIVE] if rows is None else rows

    async def call(self, source, operation, params):
        self.calls.append((source, operation, params))
        if source == "mydisease" and operation == "search_disease":
            return {"hits": deepcopy(self.rows), "total": len(self.rows)}
        if source == "mydisease" and operation == "get_disease_by_id":
            return deepcopy(OLD if params["disease_id"] == OLD["_id"] else ACTIVE)
        raise AssertionError((source, operation))


async def test_exact_disease_label_precedes_animal_hits_without_score_identity():
    service = ResearchService(adapters=Diseases())
    result = await service.resolve("idiopathic pulmonary fibrosis", entity=Entity.disease, scope="audit")
    assert result.records[0]["_id"] == ACTIVE["_id"]
    assert result.outcome == "data" and result.query["resolution_policy"]["exact_matches"] == 1
    assert "preferred disease label" in result.query["resolution_policy"]["rule"]


async def test_obsolete_disease_never_queries_associations_or_silently_redirects():
    http = HTTP()
    result = await ResearchService(adapters=Diseases(), http=http).get(
        GetRequest(entity="disease", id=OLD["_id"], sections=["genes", "phenotypes"]), scope="audit")
    assert result.outcome == "ambiguous" and not http.calls
    assert result.sections["identity"].data["obsolete"]
    assert result.sections["identity"].data["consider"] == OLD["mondo"]["consider"]
    assert {x["arguments"]["id"] for x in result.next_actions} == set(OLD["mondo"]["consider"])


async def test_fresh_disease_read_refreshes_the_obsolescence_gate():
    class ChangingDisease(Diseases):
        record = deepcopy(ACTIVE)

        async def call(self, source, operation, params):
            assert (source, operation) == ("mydisease", "get_disease_by_id")
            self.calls.append((source, operation, params))
            return deepcopy(self.record)

    adapters, http = ChangingDisease(), HTTP()
    service = ResearchService(adapters=adapters, http=http)
    first = await service.get(GetRequest(entity="disease", id=ACTIVE["_id"], sections=["record"]), scope="audit")
    assert first.outcome == "data"
    adapters.record["mondo"].update(is_obsolete=True, label="obsolete synthetic disease")
    result = await service.get(GetRequest(entity="disease", id=ACTIVE["_id"], sections=["genes"], freshness="fresh"), scope="audit")
    assert result.outcome == "ambiguous" and not http.calls
    assert len(adapters.calls) == 2


async def test_obsolete_disease_does_not_turn_failed_identity_into_trial_absence(monkeypatch):
    service = ResearchService(adapters=Diseases())
    async def forbidden(*args, **kwargs):
        raise AssertionError("Obsolete identifiers must not reach discovery")
    monkeypatch.setattr(service, "search", forbidden)
    result = await service.relate(Entity.disease, OLD["_id"], "trials", scope="audit")
    assert result.outcome == "ambiguous" and "obsolete" in result.sections["identity"].warnings[-1]


async def test_disease_name_dossier_dispatches_canonical_id_before_sections(monkeypatch):
    service = ResearchService(adapters=Diseases())
    ids = []
    async def get(request, **kwargs):
        if kwargs.get("_plan_only"):
            return None
        ids.append(request.id)
        return ResearchResult(entity="disease", outcome="data", sections={"genes": Section(outcome="data", data={"id": request.id})})
    async def no_papers(*args, **kwargs):
        return ResearchResult(outcome="empty", query={"execution": {}})
    monkeypatch.setattr(service, "get", get)
    original_search = service.search
    async def search(request, **kwargs):
        return await original_search(request, **kwargs) if request.entity == Entity.disease else await no_papers()
    monkeypatch.setattr(service, "search", search)
    monkeypatch.setattr(service, "relate", no_papers)
    result = await service.research("disease_landscape", "idiopathic pulmonary fibrosis", scope="audit", sections=["genes"])
    assert ids == [ACTIVE["_id"]] and result.sections["genes"].data["id"] == ACTIVE["_id"]


async def test_p53_alias_rank_improves_without_auto_resolution_or_transcript_bloat():
    class Genes(Adapters):
        async def call(self, source, operation, params):
            assert source == "mygene" and operation == "query_genes"
            return {"hits": [
                {"_id": "643401", "symbol": "PURPL", "taxid": 9606, "alias": ["LINC01021"], "_score": 5,
                 "ensembl": {"gene": "ENSG00000213751", "transcript": ["ENST000001"] * 200}},
                {"_id": "7157", "symbol": "TP53", "taxid": 9606, "alias": ["P53"], "_score": 4,
                 "ensembl": {"gene": "ENSG00000141510", "transcript": ["ENST000002"] * 100}},
            ], "total": 2}
    result = await ResearchService(adapters=Genes()).resolve("p53", entity=Entity.gene, scope="audit")
    assert result.outcome == "ambiguous" and result.query["resolution_policy"]["exact_matches"] == 0
    assert result.records[0]["symbol"] == "TP53" and result.records[0]["identity_match"] == "alias"
    assert result.records[0]["ensembl"] == [{"gene": "ENSG00000141510"}]
    assert result._omitted_evidence["records"][0]["ensembl"]["transcript"] == ["ENST000002"] * 100
    assert result.next_actions[0]["arguments"]["id"] == "7157"


async def test_dossier_preview_precedes_envelope_omission_and_keeps_recovery(monkeypatch):
    service = ResearchService()
    original = {"records": [{"id": "synthetic-label", "indications_and_usage": ["Long label evidence. " * 15000]}]}
    async def research(*args, **kwargs):
        return ResearchResult(entity="drug", outcome="data", sections={"label": Section(outcome="data", data=deepcopy(original))},
                              provenance=[Provenance(evidence_id="ev_synthetic", source="openfda", content_hash="synthetic")], query={"id": "synthetic"})
    monkeypatch.setattr(service, "research", research)
    result = await execute(service, "build_dossier", {"workflow": "drug_review", "focus": "synthetic", "sections": ["label"]}, scope="audit")
    label = result.sections["label"]
    assert label.data["records"][0]["id"] == "synthetic-label"
    assert label.data["records"][0]["indications_and_usage"][0].startswith("Long label evidence.")
    assert label.truncated and label.recovery["dossier_view"]["field_excerpts"]
    assert result.next_actions[0]["arguments"]["sections"] == ["label"]
    assert len(result.model_dump_json().encode()) <= 120000
    assert result.query["output_omissions"]["composed_recovery"]["snapshot_status"] == "available"
    # Public result validation outside dossier composition still enforces its budget.
    ordinary = ResearchResult(entity="drug", outcome="data", sections={"label": Section(outcome="data", data=original)})
    assert "omitted" in ordinary.sections["label"].data
