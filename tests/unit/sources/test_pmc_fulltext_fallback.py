"""The connector pilot's Europe PMC outage must not hide available PMC text."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client
from native_helpers import HTTP, JATS, PUBMED

from biomedmcp.dispatch import execute
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError
from biomedmcp.mcp.server import create_server
from biomedmcp.native.literature import Literature
from biomedmcp.runtime import ProviderRuntime


def paper(accession="123", count=120):
    body = "".join(f"<p>Result {i}.</p>" for i in range(1, count + 1))
    return (
        '<pmc-articleset><article><front><article-meta>'
        f'<article-id pub-id-type="pmc">{accession}</article-id>'
        '<permissions><license><license-p>Article-specific terms</license-p></license></permissions>'
        f'</article-meta></front><body>{body}</body></article></pmc-articleset>'
    )


def request(**updates):
    return {"entity": "article", "id": "PMC123", "sections": ["fulltext"],
            "section_parameters": {"fulltext": {"view": "lines"}}, **updates}


async def test_mcp_discovers_configured_pmc_fulltext_and_assets_without_a_key(monkeypatch):
    monkeypatch.setenv("UBI_PROFILE", "local")
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    wire = HTTP()
    async with Client(create_server(service=ResearchService(http=wire))) as client:
        catalog = (await client.call_tool("get_capabilities", {})).data
        pmc = (await client.call_tool("get_capabilities", {"source": "pmc"})).data

    sources = {row["id"]: row for row in catalog["sources"]}
    assert "pmc" in sources
    assert sources["pmc"]["configured"] is True
    assert pmc["configured"] is True
    assert pmc["reason"] is None
    assert pmc["health"] == "not_probed"
    assert {
        section
        for route in pmc["canonical_routes"]
        if route["tool"] == "get_record" and route.get("sources") == ["pmc"]
        for section in route["sections"]
    } == {"fulltext", "assets"}
    assert not wire.calls


@pytest.mark.parametrize("code", ["source_unavailable", "operation_timeout"])
async def test_outage_fallback_has_ncbi_evidence_and_pins_following_window(code):
    wire = HTTP(ResearchError(code, "Synthetic provider outage"), paper(), paper())
    service = ResearchService(http=wire)
    result = await execute(service, "get_record", request(), scope="pilot")
    section = result.sections["fulltext"]
    assert section.data["lines"][0] == {"number": 1, "text": "Result 1."}
    assert len(section.data["lines"]) == 100
    assert section.data["license"] == "Article-specific terms"
    assert result.provenance[0].source == "pmc"
    assert result.receipt.sources == ["europepmc", "pmc"]
    assert any(code in w and "NCBI PMC" in w for w in section.warnings)
    action = result.next_actions[0]
    assert action["arguments"]["sources"] == ["pmc"]
    second = await execute(service, action["tool"], action["arguments"], scope="pilot")
    assert second.sections["fulltext"].data["lines"][0]["number"] == 101
    assert len(wire.calls) == 3
    assert wire.calls[1][2]["params"]["db"] == "pmc"
    assert wire.calls[1][2]["params"]["id"] == "123"


@pytest.mark.parametrize("sources", [None, ["europepmc"], ["pmc"]])
async def test_pmc_outline_under_end_to_end_deadline(monkeypatch, sources):
    from biomedmcp import dispatch

    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dispatch, "REQUEST_TIMEOUT", 1)
    calls, cancelled = [], []

    class Wire(HTTP):
        async def get(self, url, **kwargs):
            if "europepmc" in url:
                calls.append("europepmc")
                try:
                    await asyncio.Future()
                finally:
                    cancelled.append("europepmc")
            calls.append("pmc")
            return paper(count=1).replace("<body>", "<body><sec><title>Results</title>").replace("</body>", "</sec></body>")

    service = ResearchService(http=Wire(), runtime=ProviderRuntime(operation_timeout=0.9 if sources else 1))
    monkeypatch.setattr(service.evidence, "publish", AsyncMock(return_value={}))
    arguments = request(section_parameters={"fulltext": {"view": "outline"}})
    if sources:
        arguments["sources"] = sources
    task = asyncio.create_task(execute(service, "get_record", arguments, scope="pilot"))
    for delta in (0, 0.75, 0.20):
        clock[0] += delta
        for _ in range(40):
            await asyncio.sleep(0)
    completed_in_budget = task.done()
    clock[0] += 0.10
    result = await task
    assert completed_in_budget
    section = result.sections["fulltext"]
    expected = sources or ["europepmc", "pmc"]
    assert calls == result.receipt.sources == expected
    assert cancelled == [source for source in expected if source == "europepmc"]
    if sources == ["europepmc"]:
        assert section.outcome == "unavailable" and section.error["code"] == "operation_timeout"
    else:
        assert section.outcome == "data" and section.data["pmcid"] == "PMC123"
        assert section.data["outline"][0]["title"] == "Results"
        assert result.provenance[0].source == "pmc"
    if sources is None:
        assert any("operation_timeout" in warning for warning in section.warnings)


async def test_filtered_literature_outage_keeps_source_and_publication_constraints():
    wire = HTTP(ResearchError("operation_timeout", "Synthetic transport timeout."))
    result = await execute(
        ResearchService(http=wire), "search_literature",
        {"query": "synthetic study", "filters": {"source": "europepmc", "open_access": True, "no_preprints": True}},
        scope="pilot",
    )
    assert result.sections["europepmc"].error["code"] == "operation_timeout" and not result.records
    assert result.receipt.sources == ["europepmc"] and len(wire.calls) == 1
    term = wire.calls[0][2]["params"]["query"]
    assert "OPEN_ACCESS:Y" in term and "NOT SRC:PPR" in term


@pytest.mark.parametrize("code", ["source_unavailable", "operation_timeout"])
async def test_explicit_europepmc_does_not_silently_change_sources(code):
    wire = HTTP(ResearchError(code, "Synthetic outage"))
    result = await execute(ResearchService(http=wire), "get_record", request(sources=["europepmc"]), scope="pilot")
    assert result.sections["fulltext"].error["code"] == code
    assert len(wire.calls) == 1 and not result.provenance


@pytest.mark.parametrize("code", ["source_access_denied", "source_connection_rejected", "invalid_source_response"])
async def test_access_and_validation_failures_are_not_hidden_by_fallback(code):
    wire = HTTP(ResearchError(code, "Synthetic failure"))
    result = await execute(ResearchService(http=wire), "get_record", request(), scope="pilot")
    assert result.sections["fulltext"].error["code"] == code
    assert len(wire.calls) == 1


async def test_both_providers_unavailable_is_not_empty_evidence():
    wire = HTTP(ResearchError("source_unavailable", "First outage"),
                ResearchError("source_unavailable", "Second outage"))
    result = await execute(ResearchService(http=wire), "get_record", request(), scope="pilot")
    assert result.sections["fulltext"].outcome == "unavailable"
    assert not result.provenance
    assert result.receipt.sources == ["europepmc", "pmc"]


@pytest.mark.parametrize("xml,code", [
    (paper("456"), "identity_mismatch"),
    (JATS, "identity_mismatch"),
    ("<pmc-articleset/>", "invalid_source_response"),
    ("<pmc-articleset>" + JATS + JATS + "</pmc-articleset>", "invalid_source_response"),
    (('<article><front><article-meta><article-id pub-id-type="pmc">123</article-id>'
      '</article-meta></front></article>'), "source_unavailable"),
])
async def test_ncbi_requires_one_matching_full_article(xml, code):
    with pytest.raises(ResearchError) as error:
        await Literature(HTTP(xml)).fulltext("PMC123", source="pmc")
    assert error.value.code == code


async def test_native_ncbi_pmid_bridge_and_continuation_keep_identity():
    wire = HTTP(PUBMED, paper(), paper())
    service = ResearchService(http=wire)
    result = await execute(service, "get_record", request(id="PMID:123", sources=["pmc", "pubmed"]), scope="pilot")
    assert result.provenance[0].sources == ["pmc", "pubmed"]
    action = result.next_actions[0]
    assert action["arguments"]["id"] == "PMC123"
    assert action["arguments"]["sources"] == ["pmc"]
    following = await execute(service, action["tool"], action["arguments"], scope="pilot")
    assert following.sections["fulltext"].data["lines"][0]["number"] == 101


async def test_ncbi_assets_are_metadata_and_keep_the_actual_source():
    xml = JATS.replace('<article-meta>', '<article-meta><article-id pub-id-type="pmc">123</article-id>')
    data = await Literature(HTTP(xml)).fulltext("PMC123", view="assets", source="pmc")
    assert data["assets"][0]["source"] == "pmc"
    assert data["assets"][0]["retrieval"] == "metadata_only"


@pytest.mark.source_permissions
async def test_public_pmc_read_retains_article_specific_permissions():
    from biomedmcp.source_licensing import review

    result = await execute(ResearchService(http=HTTP(paper())), "get_record", request(sources=["pmc"]), scope="pilot")
    assert result.provenance[0].source == "pmc"
    assert review("pmc")["license"] == "article_specific"
    assert review("ncbi")["license"] == "LicenseRef-NCBI-PublicData"
    assert any("article_specific" in w for w in result.sections["fulltext"].warnings)
