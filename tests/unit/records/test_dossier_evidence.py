import asyncio
import time
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from biomedmcp.contracts import Provenance, ResearchResult, Section
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError
from biomedmcp.public_catalog import ADAPTERS


async def test_dossier_with_snapshot_capacity_failure_preserves_scientific_sections():
    from biomedmcp.dispatch import finalize

    result = ResearchResult(outcome="data", sections={"record": Section(
        outcome="data", data={"id": "fixture"}, truncated=True,
        recovery={"snapshot_status": "unavailable", "reason": "snapshot_storage_capacity"},
    )})
    response = await finalize(ResearchService(), result, scope="audit", operation="build_dossier",
                              arguments={"workflow": "drug_review", "focus": "atorvastatin"})
    assert response.outcome == "data" and response.sections["record"].data == {"id": "fixture"}
    assert response.next_actions == []
    assert any("Retained evidence is unavailable" in warning for warning in response.warnings)


@pytest.mark.source_permissions
@pytest.mark.parametrize("workflow,focus,acquired,limits", [
    ("drug_review", "atorvastatin", {"label", "regulatory", "approvals"},
     ["safety", "shortage", "related_trials"]),
    ("variant_dossier", "rs7412", {"clinvar"}, ["population", "civic", "related_articles"]),
])
async def test_scoped_dossiers_report_omitted_defaults_as_coverage(monkeypatch, workflow, focus, acquired, limits):
    from biomedmcp.dispatch import execute

    monkeypatch.setenv("UBI_RELEASE_PROFILE", "public-research-v1")
    service = ResearchService()
    async def provider_section(_entity, _id, section, _request, _context, *, source):
        assert section in acquired
        return {"records": [{"id": "fixture", "source": source}]}

    monkeypatch.setattr(service.providers, "section", provider_section)
    monkeypatch.setattr(service, "search", AsyncMock(return_value=ResearchResult(
        outcome="data", records=[{"pmid": "123", "title": "Fixture"}],
    )))
    relate = AsyncMock(side_effect=AssertionError("out-of-scope relation"))
    monkeypatch.setattr(service, "relate", relate)
    result = await execute(service, "build_dossier", {"workflow": workflow, "focus": focus}, scope="audit")
    assert result.outcome == "data"
    assert result.query["coverage_limits"] == limits
    assert acquired <= result.sections.keys() and not (set(limits) & result.sections.keys())
    relate.assert_not_awaited()


@pytest.fixture
def dossier_clock(monkeypatch):
    from biomedmcp import dispatch

    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dispatch, "COMPOSED_TIMEOUT", 1)

    async def advance(delta):
        clock[0] += delta
        for _ in range(25):
            await asyncio.sleep(0)

    return advance


async def test_dossier_returns_completed_sections_before_outer_deadline(monkeypatch, dossier_clock):
    from biomedmcp.dispatch import execute

    service = ResearchService()
    cancelled = set()

    async def slow(name):
        try:
            await asyncio.Future()
        finally:
            cancelled.add(name)

    async def section(entity, value, name, request, context, *, source):
        if name == "regulatory":
            return await slow(name)
        assert name == "label"
        return {"records": [{"id": "completed-label"}]}

    async def search(*args, **kwargs):
        if kwargs.get("_plan_only"):
            return None
        return await slow("literature")

    monkeypatch.setattr(service.providers, "section", section)
    monkeypatch.setattr(service, "search", search)
    monkeypatch.setattr(service, "relate", AsyncMock(return_value=ResearchResult(outcome="empty")))
    monkeypatch.setattr(service.evidence, "publish", AsyncMock(return_value={}))
    task = asyncio.create_task(execute(
        service, "build_dossier", {"workflow": "drug_review", "focus": "example", "sections": ["label", "regulatory"]},
        scope="test",
    ))

    await dossier_clock(0)
    await dossier_clock(0.65)
    await dossier_clock(0.15)
    await dossier_clock(0.15)
    completed_in_budget = task.done()
    await dossier_clock(0.10)
    result = await task
    assert completed_in_budget
    assert result.outcome == "partial"
    assert result.sections["label"].data["records"][0]["id"] == "completed-label"
    assert result.sections["label"].evidence_ids == [result.provenance[0].evidence_id]
    assert result.sections["regulatory"].error["code"] in {"operation_timeout", "source_timeout"}
    assert result.sections["literature"].error["code"] == "source_timeout"
    assert any(
        action["tool"] == "get_record" and action["arguments"]["sections"] == ["regulatory"]
        for action in result.next_actions
    )
    assert any(action["tool"] == "search_literature" for action in result.next_actions)
    assert cancelled == {"regulatory", "literature"}


async def test_negative_evidence_distinguishes_a_timeout_from_empty_sources(monkeypatch, dossier_clock):
    from biomedmcp.dispatch import execute

    service = ResearchService()
    cancelled = asyncio.Event()

    async def search(entity, source, query, filters, limit, offset):
        if source != "europepmc":
            return []
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(service.providers, "search", search)
    monkeypatch.setattr(service.evidence, "publish", AsyncMock(return_value={}))
    task = asyncio.create_task(execute(
        service, "build_dossier", {"workflow": "negative_evidence", "focus": "synthetic no-match query"},
        scope="test",
    ))
    await dossier_clock(0)
    await dossier_clock(0.90)
    completed_in_budget = task.done()
    await dossier_clock(0.15)
    result = await task
    assert completed_in_budget and cancelled.is_set()
    assert result.outcome == "partial" and not result.records
    assert not result.query["universal_absence"]
    assert result.sections["pubmed"].outcome == "empty"
    assert result.sections["europepmc"].error["code"] == "operation_timeout"


@pytest.mark.parametrize("workflow,sections", [("target_dossier", ["expression"]), ("drug_review", ["label"])])
async def test_dossier_total_failure_is_distinct_from_empty(monkeypatch, workflow, sections):
    from biomedmcp.dispatch import execute

    service = ResearchService()
    failure = ResearchError("source_unavailable", "Synthetic provider outage.")
    async def failed_acquisition(*args, **kwargs):
        if not kwargs.get("_plan_only"):
            raise failure

    monkeypatch.setattr(service.providers, "gene", AsyncMock(side_effect=failure))
    monkeypatch.setattr(service.providers, "section", AsyncMock(side_effect=failure))
    monkeypatch.setattr(service, "search", AsyncMock(side_effect=failed_acquisition))
    monkeypatch.setattr(service, "relate", AsyncMock(side_effect=failed_acquisition))
    result = await execute(
        service, "build_dossier", {"workflow": workflow, "focus": "example", "sections": sections}, scope="test"
    )
    assert result.outcome in {"error", "unavailable"} and not result.records and not result.provenance
    if workflow == "drug_review":
        # A failed related search keeps the section name clients read on success.
        assert result.sections["related_trials"].outcome == "unavailable"
        assert "related_evidence" not in result.sections
    if workflow == "target_dossier":
        assert set(result.sections) == {"identity"}
        service.providers.section.assert_not_awaited()
        service.search.assert_not_awaited()


def evidence_result(entity, outcome="data", *, truncated=False):
    source = "clinical-trials" if entity == "trial" else "pubmed"
    proof = Provenance(evidence_id=f"ev_{source}", source=source, content_hash="sentinel-hash")
    return ResearchResult(
        entity=entity,
        outcome=outcome,
        records=[{"id": "NCT01234567" if entity == "trial" else "1234", "sentinel": "retained evidence"}]
        if outcome in {"data", "partial"}
        else [],
        sections={
            source: Section(
                outcome=outcome,
                evidence_ids=[proof.evidence_id],
                error={"code": "provider_failed"} if outcome == "unavailable" else None,
            )
        },
        provenance=[proof] if outcome in {"data", "partial"} else [],
        warnings=["Constituent warning"],
        query={
            "entity": entity,
            "query": "sentinel",
            "limit": 5,
            "filters": {},
            "execution": {"requested_filters": {}},
        },
        next_cursor="constituent-cursor" if truncated else None,
        next_actions=[{
            "tool": "search",
            "arguments": {"entity": entity, "query": "sentinel", "limit": 5, "cursor": "constituent-cursor"},
        }] if truncated else [],
        truncated=truncated,
    )


@pytest.mark.parametrize("workflow", ["drug_review", "disease_landscape"])
@pytest.mark.parametrize("outcome", ["data", "empty", "partial", "unavailable", "ambiguous", "error"])
@pytest.mark.asyncio
async def test_dossier_retains_constituent_trials_and_scientific_status(monkeypatch, workflow, outcome):
    service = ResearchService()
    constituent = evidence_result("trial", outcome, truncated=outcome in {"data", "partial"})
    papers = evidence_result("article")

    async def get(*args, **kwargs):
        return ResearchResult(
            outcome="data", sections={"record": Section(outcome="data", data={"id": "focus"})}
        )

    async def search(*args, **kwargs):
        return deepcopy(papers)

    async def relate(*args, **kwargs):
        return deepcopy(constituent)

    monkeypatch.setattr(service, "get", get)
    monkeypatch.setattr(service, "search", search)
    monkeypatch.setattr(service, "relate", relate)
    if workflow == "disease_landscape":
        monkeypatch.setattr(
            service,
            "_disease_discovery",
            AsyncMock(
                return_value=(
                    Section(
                        outcome="data",
                        data={"id": "sentinel", "label": "Disease label", "source": "mydisease"},
                    ),
                    None,
                )
            ),
        )
    result = await service.research(workflow, "MONDO:0000001" if workflow == "disease_landscape" else "sentinel", scope="public")
    section = result.sections["related_trials"]
    assert section.outcome == constituent.outcome
    assert section.data["records"] == constituent.records
    assert section.data["provider_status"] == {
        key: value.model_dump(mode="json") for key, value in constituent.sections.items()
    }
    assert section.data["next_cursor"] == constituent.next_cursor
    assert section.truncated == constituent.truncated
    assert section.warnings == constituent.warnings
    assert section.evidence_ids == [p.evidence_id for p in constituent.provenance]
    assert all(p in result.provenance for p in constituent.provenance)
    assert result.truncated == constituent.truncated
    assert result.outcome == ("data" if outcome in {"data", "empty"} else "partial")
    assert result.sections["literature"].data["records"] == papers.records
    continuation = section.data["continuation"]
    if constituent.next_cursor:
        assert continuation["tool"] == "search_trials"
        next_request = ADAPTERS[continuation["tool"]].validate_python(continuation["arguments"])
        assert next_request.cursor == constituent.next_cursor
        assert next_request.query == constituent.query["query"]
    else:
        assert continuation is None


@pytest.mark.asyncio
async def test_real_trial_search_records_survive_dossier_composition(monkeypatch):
    service = ResearchService()

    async def provider_search(entity, source, query, filters, limit, offset=0):
        return {"records": [{"id": f"NCT0123456{i}", "title": "Sentinel trial"} for i in range(limit)]}

    async def get(*args, **kwargs):
        return ResearchResult(
            outcome="data", sections={"record": Section(outcome="data", data={"id": "drug"})}
        )

    monkeypatch.setattr(service.providers, "search", provider_search)
    monkeypatch.setattr(service, "get", get)
    from biomedmcp.contracts import Entity

    constituent = await service.relate(Entity.drug, "drug", "trials", scope="public", limit=5)
    dossier = await service.research("drug_review", "drug", scope="public")
    retained = dossier.sections["related_trials"]
    assert retained.data["records"] == constituent.records
    assert retained.data["records"][0]["id"] == "NCT01234560"
    from biomedmcp.runtime import digest

    # Nonces distinguish independent snapshots, even in the same second.
    assert retained.data["continuation"]["arguments"]["cursor"] == retained.data["next_cursor"]
    retained_state = await service.runtime.cache.get("page:" + digest(retained.data["next_cursor"]))
    constituent_state = await service.runtime.cache.get("page:" + digest(constituent.next_cursor))
    for name in ("seen", "pending", "providers", "sections"):
        assert retained_state[name] == constituent_state[name]
    assert [p["content_hash"] for p in retained_state["evidence"]] == [
        p["content_hash"] for p in constituent_state["evidence"]
    ]
    assert retained.evidence_ids == [proof.evidence_id for proof in constituent.provenance]
