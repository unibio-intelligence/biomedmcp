"""Exercise the deployed MCP tool contract against one pinned mouse record."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client

from biomedmcp.domain import ResearchService
from biomedmcp.mcp.server import create_server
from biomedmcp.native.identity import qualify_gene

pytestmark = pytest.mark.source_permissions

REQUEST = {"entity": "gene", "id": "22059", "species": 10090, "sections": ["record"], "freshness": "fresh"}
POINTER = "/ensembl/0/transcript"
TAIL = ["ENSMUST00000599926", "ENSMUST00000599927"]
EXPECTED = [f"ENSMUST{i:011d}" for i in range(1, 26)] + TAIL


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setenv("UBI_PROFILE", "local")
    monkeypatch.setenv("UBI_RELEASE_PROFILE", "public-research-v1")
    record = {
        "_id": "22059", "entrezgene": "22059", "taxid": 10090, "symbol": "Trp53", "_version": 100,
        "url": "https://mygene.info/v3/gene/22059",
        "ensembl": [{"gene": "ENSMUSG00000059552", "transcript": list(EXPECTED), "protein": ["excluded"]},
                    {"gene": "ENSMSIG00000025886", "transcript": ["excluded"]}],
    }
    record["qualified_identity"] = qualify_gene(record, 10090)
    service = ResearchService()

    async def gene(value, species):
        assert (value, species) == ("22059", 10090)
        return deepcopy(record)

    monkeypatch.setattr(service.providers, "gene", AsyncMock(side_effect=gene))
    return service, record


@pytest.fixture
def at_capacity(registry, monkeypatch):
    service, _ = registry
    writer = AsyncMock(return_value=False)
    monkeypatch.setattr(service.evidence.cache, "put_evidence", writer)
    return writer


async def call(client, tool, arguments):
    response = await client.call_tool_mcp(tool, arguments)
    return response.structured_content


async def follow(client, action):
    return await call(client, action["tool"], action["arguments"])


def assert_initial(result):
    section = result["sections"]["record"]
    recovery = section["recovery"]
    omission, = [item for item in recovery["omissions"] if item["pointer"] == POINTER]
    assert section["outcome"] == "data" and section["truncated"]
    assert section["data"]["ensembl"][0]["transcript"] == EXPECTED[:25]
    assert (omission["total"], omission["delivered"], omission["omitted"]) == (27, 25, 2)
    assert section["data"]["qualified_identity"]["species"] == 10090
    assert section["data"]["qualified_identity"]["entrez_id"] == "22059"
    assert result["provenance"][0]["source"] == "mygene"
    assert result["provenance"][0]["record_id"] == "22059"
    return recovery, omission


async def test_mouse_mcp_retained_snapshot_reads_the_complete_transcript_set(registry):
    service, _ = registry
    async with Client(create_server(service=service)) as client:
        result = await call(client, "get_record", REQUEST)
        recovery, omission = assert_initial(result)
        assert recovery["snapshot_status"] == "available"
        reader, = result["next_actions"]
        assert reader["tool"] == "read_evidence"
        retained = await follow(client, reader)
        assert retained["snapshot_sha256"] == recovery["snapshot_sha256"]
        assert retained["value"]["qualified_identity"]["species"] == 10090
        assert retained["value"]["qualified_identity"]["entrez_id"] == "22059"
        assert retained["provenance"][0]["source"] == "mygene"
        assert retained["provenance"][0]["record_id"] == "22059"

        tail = await call(client, "read_evidence", {"uri": omission["uri"]})
        assert tail["snapshot_sha256"] == retained["snapshot_sha256"]
        assert tail["pointer"] == POINTER
        assert tail["range"] == {"start": 25, "end_exclusive": 27, "total": 27, "unit": "items"}
        assert tail["value"] == TAIL
        assert result["sections"]["record"]["data"]["ensembl"][0]["transcript"] + tail["value"] == EXPECTED
    assert service.providers.gene.await_count == 1


async def test_mouse_mcp_at_capacity_continues_without_snapshot(registry, at_capacity):
    service, _ = registry
    async with Client(create_server(service=service)) as client:
        result = await call(client, "get_record", REQUEST)
        recovery, omission = assert_initial(result)
        assert recovery["snapshot_status"] == "unavailable"
        assert recovery["reason"] == "snapshot_storage_capacity"
        assert recovery["followup_status"] == "terminal_for_snapshot"
        assert not omission.get("uri") and "action" not in recovery
        metadata = recovery["transcript_followup"]
        assert (metadata["status"], metadata["source"], metadata["start"], metadata["total"]) == (
            "available", "mygene", 25, 27,
        )
        continuation, = result["next_actions"]
        assert continuation["tool"] == "get_record"
        assert continuation["arguments"]["sections"] == ["transcripts"]
        assert continuation["arguments"]["sources"] == ["mygene"]
        following = await follow(client, continuation)
        section = following["sections"]["transcripts"]
        assert following["outcome"] == section["outcome"] == "data" and not section["truncated"]
        data = section["data"]
        assert data["transcripts"] == TAIL and set(data["transcripts"]).isdisjoint(EXPECTED[:25])
        assert result["sections"]["record"]["data"]["ensembl"][0]["transcript"] + data["transcripts"] == EXPECTED
        assert (data["gene_id"], data["species"], data["ensembl_gene_id"]) == ("22059", 10090, "ENSMUSG00000059552")
        assert data["page"] == {"start": 25, "end_exclusive": 27, "total": 27, "exhausted": True}
        assert data["transcript_sha256"] == metadata["transcript_sha256"]
        assert following["provenance"][0]["source"] == "mygene"
        assert following["provenance"][0]["record_id"] == "22059"
        assert set(data) == {"gene_id", "species", "ensembl_gene_id", "transcripts", "transcript_sha256", "page", "url"}
        assert not following["next_actions"]
    assert at_capacity.await_count == 1
    assert service.providers.gene.await_count == 2


@pytest.mark.parametrize("change", ["record_version", "reorder"])
async def test_mouse_mcp_rejects_stale_transcript_continuation(registry, at_capacity, change):
    service, record = registry
    async with Client(create_server(service=service)) as client:
        result = await call(client, "get_record", REQUEST)
        continuation, = result["next_actions"]
        if change == "record_version":
            record["_version"] += 1
        else:
            record["ensembl"][0]["transcript"].reverse()
        following = await follow(client, continuation)
        section = following["sections"]["transcripts"]
        assert section["error"]["code"] == "source_version_changed"
        assert section["data"] is None
        restart, = following["next_actions"]
        assert restart["arguments"]["sections"] == ["record"]
        refreshed = await follow(client, restart)
        assert refreshed["sections"]["record"]["data"]["ensembl"][0]["transcript"] == record["ensembl"][0]["transcript"][:25]


async def test_mouse_mcp_at_capacity_complete_record_needs_no_followup(registry, at_capacity):
    service, record = registry
    record["ensembl"][0]["transcript"] = EXPECTED[:25]
    async with Client(create_server(service=service)) as client:
        result = await call(client, "get_record", REQUEST)
    section = result["sections"]["record"]
    assert section["data"]["ensembl"][0]["transcript"] == EXPECTED[:25]
    assert not section["truncated"]
    assert not section["recovery"]["omissions"]
    assert "transcript_followup" not in section["recovery"]
    assert not result["next_actions"]
    assert at_capacity.await_count == 1


async def test_mouse_mcp_continuation_binds_identity_source_and_page(registry, at_capacity):
    service, _ = registry
    async with Client(create_server(service=service)) as client:
        result = await call(client, "get_record", REQUEST)
        continuation, = result["next_actions"]
        original = continuation["arguments"]
        for changes in ({"species": 9606}, {"id": "22060"}, {"sources": ["gtex"]}):
            rejected = await call(client, "get_record", {**original, **changes})
            assert rejected["error"]["code"] == "invalid_cursor"
        changed = deepcopy(original)
        changed["section_parameters"]["transcripts"]["page"] = 0
        rejected = await call(client, "get_record", changed)
        assert rejected["error"]["code"] == "invalid_parameters"
        no_cursor = await call(client, "get_record", {
            **REQUEST, "sections": ["transcripts"],
            "section_parameters": {"transcripts": {"page": 1, "limit": 10}},
        })
        assert no_cursor["error"]["code"] == "unsupported_species"
        mouse_gtex = await call(client, "get_record", {**REQUEST, "sections": ["expression"]})
        assert mouse_gtex["error"]["code"] == "unsupported_species"
    assert service.providers.gene.await_count == 1


async def test_mouse_mcp_unqualified_array_is_terminal_at_capacity(registry, at_capacity):
    service, record = registry
    record["ensembl"][0]["transcript"][-1] = "unqualified"
    async with Client(create_server(service=service)) as client:
        result = await call(client, "get_record", REQUEST)
    recovery, _ = assert_initial(result)
    assert recovery["followup_status"] == "terminal_for_snapshot"
    assert "transcript_followup" not in recovery
    assert not result["next_actions"]


async def test_mouse_mcp_single_annotation_object_continues_at_capacity(registry, at_capacity):
    service, record = registry
    record["ensembl"] = record["ensembl"][0]
    record["qualified_identity"] = qualify_gene(record, 10090)
    async with Client(create_server(service=service)) as client:
        result = await call(client, "get_record", REQUEST)
        recovery = result["sections"]["record"]["recovery"]
        assert result["sections"]["record"]["data"]["ensembl"]["transcript"] == EXPECTED[:25]
        assert recovery["transcript_followup"]["pointer"] == "/ensembl/transcript"
        continuation, = result["next_actions"]
        following = await follow(client, continuation)
    data = following["sections"]["transcripts"]["data"]
    assert data["transcripts"] == TAIL and data["ensembl_gene_id"] == "ENSMUSG00000059552"
    assert data["page"] == {"start": 25, "end_exclusive": 27, "total": 27, "exhausted": True}
