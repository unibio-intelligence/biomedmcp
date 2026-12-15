"""Continuation must describe provider coverage, independently of visible rows."""

import json
from unittest.mock import AsyncMock

import pytest
from clinical_trials_helpers import study
from native_helpers import HTTP as NativeHTTP

from biomedmcp.contracts import SearchRequest
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError
from biomedmcp.pagination import page_payload
from biomedmcp.runtime import ProviderRuntime, digest


class HTTP(NativeHTTP):
    def __init__(self, *responses):
        converted = []
        for row in responses:
            if isinstance(row, dict) and "data" in row:
                values = [{"source": "MED", "id": p.get("pmid", p["id"]),
                           "pmid": p.get("pmid", p["id"]),
                           "doi": p.get("doi"), "title": p.get("title")}
                          for p in row["data"]]
                item = {"resultList": {"result": values}}
                if "total" in row: item["hitCount"] = row["total"]
                if "next" in row: item["nextCursorMark"] = str(row["next"])
                converted.append(item)
            else: converted.append(row)
        super().__init__(*converted)


def paper(n):
    return {"id": str(n), "title": f"BRAF {n}"}


def request(entity="article", source="europepmc", **kwargs):
    return SearchRequest(entity=entity, query="BRAF", limit=2, filters={"source": source}, **kwargs)


def large_trial_pages(total=96):
    from random import Random

    random = Random(24)
    rows = []
    for number in range(1, total + 1):
        row = study(f"NCT{number:08d}")
        row["protocolSection"]["descriptionModule"] = {
            "detailedDescription": "".join(random.choices("abcde fghi", k=80_000))
        }
        rows.append(row)
    return [
        {
            "studies": rows[offset : offset + 20],
            "totalCount": total,
            **({"nextPageToken": str(offset + 20)} if offset + 20 < total else {}),
        }
        for offset in range(0, total, 20)
    ]


async def test_large_trial_windows_retain_every_result_and_advance_provider_tokens():
    service = ResearchService()
    adapter = AsyncMock(side_effect=large_trial_pages())
    service.providers.adapter = adapter
    req = SearchRequest(entity="trial", query="synthetic", limit=3, filters={"source": "clinical-trials"})
    cursor = None
    for start in range(1, 97, 3):
        result = await service.search(req.model_copy(update={"cursor": cursor}), scope="test")
        assert [row["identities"][0]["value"] for row in result.records] == [
            f"NCT{n:08d}" for n in range(start, start + 3)
        ]
        cursor = result.next_cursor
        assert bool(cursor) is (start + 3 <= 96)
        if start == 1:
            first_cursor = cursor
            first_window = result.query["execution"]["source_pagination"]["clinical-trials"]
            assert first_window["raw_count"] == first_window["consumed_offset"] == 20
            assert first_window["total"] == 96 and not first_window["accessible_window_exhausted"]
            with pytest.raises(ResearchError, match="different query/account") as mismatch:
                await service.search(req.model_copy(update={"cursor": cursor}), scope="other")
            assert mismatch.value.code == "invalid_cursor"
            changed_filters = req.filters.model_copy(update={"status": "RECRUITING"})
            with pytest.raises(ResearchError, match="different query/account") as mismatch:
                changed = req.model_copy(update={"cursor": cursor, "filters": changed_filters})
                await service.search(changed, scope="test")
            assert mismatch.value.code == "invalid_cursor"
    assert [call.kwargs.get("page_token") for call in adapter.call_args_list] == [None, "20", "40", "60", "80"]
    service.runtime.cache.values.pop(f"page:{digest(first_cursor)}:overflow:0")
    with pytest.raises(ResearchError, match="Page state expired") as evicted:
        await service.search(req.model_copy(update={"cursor": first_cursor}), scope="test")
    assert evicted.value.code == "expired_cursor" and adapter.await_count == 5


async def test_mcp_full_trial_output_keeps_byte_limited_rows_until_exhaustion(monkeypatch):
    from fastmcp import Client

    from biomedmcp.mcp.server import create_server

    monkeypatch.setenv("UBI_PROFILE", "local")
    service = ResearchService()
    service.providers.adapter = AsyncMock(side_effect=large_trial_pages(total=20))
    args = {
        "query": "synthetic", "limit": 5, "filters": {"source": "clinical-trials"},
        "output": "full", "freshness": "fresh",
    }
    ids = []
    async with Client(create_server(service=service)) as client:
        for _ in range(20):
            wire = await client.call_tool_mcp("search_trials", args)
            assert not wire.is_error
            page = wire.structured_content
            assert 0 < len(page["records"]) < args["limit"]
            assert len(json.dumps(page, ensure_ascii=False).encode()) <= 120_000
            proofs = {proof["evidence_id"] for proof in page["provenance"]}
            for row in page["records"]:
                assert row["evidence_ids"] and set(row["evidence_ids"]) <= proofs
                assert len(row["protocolSection"]["descriptionModule"]["detailedDescription"]) == 80_000
                ids.append(row["identities"][0]["value"])
            if page["next_cursor"] is None:
                break
            args["cursor"] = page["next_cursor"]
    assert page["next_cursor"] is None
    assert ids == [f"NCT{n:08d}" for n in range(1, 21)]
    assert service.providers.adapter.await_count == 1






async def test_duplicate_only_window_does_not_end_provider_coverage():
    http = HTTP(
        {"data": [paper(0), paper(1)], "next": 2, "total": 6},
        {"data": [paper(0), paper(1)], "next": 4, "total": 6},
        {"data": [paper(4), paper(5)], "total": 6},
    )
    service = ResearchService(http=http)
    req = request()
    first = await service.search(req, scope="test")
    second = await service.search(req.model_copy(update={"cursor": first.next_cursor}), scope="test")
    assert {r["pmid"] for r in second.records} == {"4", "5"}
    assert second.next_cursor is None


async def test_ctgov_opaque_token_resumes_without_prefix_replay():
    service = ResearchService()
    service.providers.adapter = AsyncMock(
        side_effect=[
            {
                "studies": [
                    {"id": identifier, **study(identifier)} for identifier in ["NCT00000001", "NCT00000002"]
                ],
                "nextPageToken": "OPAQUE/+=",
                "totalCount": 3,
            },
            {"studies": [{"id": "NCT00000003", **study("NCT00000003")}], "totalCount": 3},
        ]
    )
    req = request("trial", "clinical-trials")
    first = await service.search(req, scope="test")
    second = await service.search(req.model_copy(update={"cursor": first.next_cursor}), scope="test")
    assert second.records[0]["id"] == "NCT00000003" and second.next_cursor is None
    assert second.records[0]["record_type"] == "trial"
    supporting = set(second.records[0]["evidence_ids"])
    assert supporting <= {proof.evidence_id for proof in second.provenance}
    assert supporting.isdisjoint({proof.evidence_id for proof in first.provenance})
    calls = service.providers.adapter.call_args_list
    assert len(calls) == 2 and calls[1].kwargs["page_token"] == "OPAQUE/+="
    assert "OPAQUE" not in first.model_dump_json()


async def test_europepmc_resumes_returned_cursor_with_fixed_page_size():
    http = HTTP(
        {
            "resultList": {"result": [{"source": "MED", "id": str(n)} for n in (0, 1)]},
            "hitCount": 3,
            "nextCursorMark": "OPAQUE/+=",
            "request": {"cursorMark": "*"},
        },
        {"resultList": {"result": [{"source": "MED", "id": "2"}]}, "hitCount": 3},
    )
    service = ResearchService(http=http)
    req = request(source="europepmc")
    first = await service.search(req, scope="test")
    second = await service.search(req.model_copy(update={"cursor": first.next_cursor}), scope="test")
    assert second.records[0]["pmid"] == "2" and second.next_cursor is None
    assert [c[2]["params"]["pageSize"] for c in http.calls] == [2, 2]
    assert http.calls[1][2]["params"]["cursorMark"] == "OPAQUE/+="


async def test_federated_overflow_is_retained_with_original_evidence():
    service = ResearchService(runtime=ProviderRuntime(cursor_key=b"p" * 32))

    async def search(entity, source, query, filters, limit, offset):
        return (
            [{"pmid": f"{source}-{offset + n}", "title": "BRAF"} for n in range(limit)] if not offset else []
        )

    service.providers.search = search
    req = SearchRequest(entity="article", query="BRAF", limit=2)
    all_rows, evidence = [], set()
    cursor = None
    for _ in range(6):
        result = await service.search(req.model_copy(update={"cursor": cursor}), scope="test")
        all_rows.extend(r["pmid"] for r in result.records)
        evidence.update(p.evidence_id for p in result.provenance)
        assert all(set(r["evidence_ids"]) <= evidence for r in result.records)
        cursor = result.next_cursor
        if cursor is None:
            break
    assert len(all_rows) == len(set(all_rows)) == 6
    assert cursor is None


@pytest.mark.parametrize("change", ["account", "query", "tamper"])
async def test_scoped_cursor_rejects_changes_before_provider_io(change):
    http = HTTP({"data": [paper(0), paper(1)], "next": 2, "total": 4})
    service = ResearchService(http=http)
    req = request()
    first = await service.search(req, scope="test")
    cursor = first.next_cursor
    if change == "tamper":
        cursor = ("a" if cursor[0] != "a" else "b") + cursor[1:]
    with pytest.raises(ResearchError, match="Cursor"):
        await service.search(
            req.model_copy(update={"cursor": cursor, "query": "TP53" if change == "query" else "BRAF"}),
            scope="other" if change == "account" else "test",
        )
    assert len(http.calls) == 1




async def test_gwas_p_value_filter_preserves_raw_page_continuation():
    from gwas_helpers import page, row

    http = HTTP(
        page(
            [
                row(1, p_value=0.1, pvalue_mantissa=1, pvalue_exponent=-1),
                row(2, p_value=0.2, pvalue_mantissa=2, pvalue_exponent=-1),
            ],
            total=4,
            size=2,
        ),
        page(
            [
                row(3, p_value=1e-10, pvalue_mantissa=1, pvalue_exponent=-10),
                row(4, p_value=1e-12, pvalue_mantissa=1, pvalue_exponent=-12),
            ],
            total=4,
            size=2,
            number=1,
        ),
    )
    result = await ResearchService(http=http).search(
        SearchRequest(entity="gwas", query="BRAF", limit=2, filters={"p_value": 1e-8}), scope="test"
    )
    assert {r["id"] for r in result.records} == {"3", "4"}
    assert result.next_cursor is None
    assert [c[2]["params"]["page"] for c in http.calls] == [0, 1]
    page = result.query["execution"]["source_pagination"]["gwas"]
    assert page["raw_rows_scanned"] == 4 and page["filtered_rows"] == 2


async def test_exact_variant_filter_preserves_raw_page_continuation():
    def hit(n, gene):
        return {"_id": str(n), "snpeff": {"ann": {"genename": gene, "hgvs_p": "p.Val600Glu"}}}

    http = HTTP(
        {"hits": [hit(0, "OTHER"), hit(1, "OTHER")], "total": 4},
        {"hits": [hit(2, "BRAF"), hit(3, "BRAF")], "total": 4},
    )
    result = await ResearchService(http=http).search(
        SearchRequest(entity="variant", query="BRAF", limit=2, filters={"gene": "BRAF", "hgvsp": "V600E"}),
        scope="test",
    )
    assert {r["_id"] for r in result.records} == {"2", "3"}
    assert result.next_cursor is None
    assert [c[2]["params"]["from"] for c in http.calls] == [0, 2]


@pytest.mark.parametrize("token", ["X" * 6000, "OPAQUE"])
async def test_provider_tokens_are_preserved_before_visible_string_bounds(token):
    service = ResearchService()
    service.providers.adapter = AsyncMock(
        side_effect=[
            {
                "studies": [
                    {"id": identifier, **study(identifier)} for identifier in ["NCT00000001", "NCT00000002"]
                ],
                "nextPageToken": token,
            },
            {"studies": []},
        ]
    )
    req = request("trial", "clinical-trials")
    first = await service.search(req, scope="test")
    await service.search(req.model_copy(update={"cursor": first.next_cursor}), scope="test")
    assert service.providers.adapter.call_args_list[1].kwargs["page_token"] == token
    assert token not in first.model_dump_json()


@pytest.mark.parametrize("token", ["X" * 8193, "", [], 42])
async def test_invalid_opaque_tokens_fail_closed(token):
    service = ResearchService()
    service.providers.adapter = AsyncMock(return_value={"studies": [], "nextPageToken": token})
    result = await service.search(request("trial", "clinical-trials"), scope="test")
    assert result.outcome == "error" and result.next_cursor is None
    assert result.sections["clinical-trials"].error["code"] == "invalid_source_response"


async def test_nonadvancing_numeric_continuation_fails_closed():
    from biomedmcp.pagination import page_payload

    service = ResearchService()
    service.providers.search = AsyncMock(return_value=page_payload([], raw_count=0, total=20,
                                                                   exhausted=False, next_offset=0))
    result = await service.search(request(), scope="test")
    assert result.outcome == "error" and result.next_cursor is None


async def test_provider_failure_does_not_erase_earlier_window_or_peer_evidence():
    service = ResearchService()
    from biomedmcp.pagination import page_payload

    async def search(entity, source, query, filters, limit, offset):
        if source == "europepmc":
            if offset == 0:
                return page_payload([{"pmid": "0"}], raw_count=2, exhausted=False, next_offset=2)
            raise ResearchError("source_unavailable", "Provider unavailable.")
        return page_payload([], raw_count=0, exhausted=True)

    service.providers.search = search
    result = await service.search(SearchRequest(entity="article", query="BRAF", limit=2), scope="test")
    assert result.records[0]["pmid"] == "0"
    assert result.outcome == "partial" and result.next_cursor
    assert result.sections["europepmc"].error["code"] == "source_unavailable"
    assert result.sections["pubmed"].outcome == "empty"


async def test_new_alias_for_delivered_article_is_suppressed_on_later_pages():
    http = HTTP(
        {"data": [{**paper(0), "pmid": "1"}, paper(1001)], "next": 2},
        {"data": [{**paper(2), "pmid": "1", "doi": "10.1234/x"}, paper(1003)], "next": 4},
        {"data": [{**paper(4), "doi": "10.1234/x"}, paper(1005)]},
    )
    service = ResearchService(http=http)
    req = request()
    first = await service.search(req, scope="test")
    second = await service.search(req.model_copy(update={"cursor": first.next_cursor}), scope="test")
    assert {r["pmid"] for r in second.records} == {"1003", "1005"}
    assert second.next_cursor is None


def test_independent_cursor_snapshots_cannot_collide_within_same_second(monkeypatch):
    from biomedmcp import runtime

    monkeypatch.setattr(runtime.time, "time", lambda: 100)
    codec = runtime.CursorCodec(b"s" * 32)
    a = codec.encode(query={}, scope="a", offset=2)
    b = codec.encode(query={}, scope="a", offset=2)
    assert a != b
    assert codec.decode(a, query={}, scope="a") == codec.decode(b, query={}, scope="a") == 2


async def test_expired_page_state_fails_before_provider_io():
    http = HTTP({"data": [paper(0), paper(1)], "next": 2})
    service = ResearchService(http=http)
    req = request()
    first = await service.search(req, scope="test")
    service.runtime.cache.values.clear()
    with pytest.raises(ResearchError) as caught:
        await service.search(req.model_copy(update={"cursor": first.next_cursor}), scope="test")
    assert caught.value.code == "expired_cursor" and len(http.calls) == 1


async def test_local_reranking_scope_is_reported_as_window():
    result = await ResearchService(http=HTTP({"data": [paper(0)]})).search(request(), scope="test")
    assert result.query["execution"]["sort_scope"] == "window"


async def test_sorted_federation_uses_only_qualified_provider_routes():
    service = ResearchService()
    service.providers.search = AsyncMock(return_value=[])
    result = await service.search(
        SearchRequest(entity="article", query="BRAF", filters={"sort": "date"}), scope="test"
    )
    assert result.query["execution"]["sources"] == ["pubmed", "europepmc"]
    assert result.query["execution"]["sort_scope"] == "federated_windows"
    assert "globally exhaustive" in result.warnings[0]


async def test_actual_mcp_literature_continuation_retains_eligible_records(monkeypatch):
    from fastmcp import Client

    from biomedmcp.mcp.server import create_server

    monkeypatch.setenv("UBI_PROFILE", "local")
    http = HTTP(
        {"data": [paper(0), paper(1)], "next": 2},
        {"data": [paper(0), paper(1)], "next": 4},
        {"data": [paper(4), paper(5)]},
    )
    async with Client(create_server(service=ResearchService(http=http))) as client:
        params = {"query": "BRAF", "limit": 2, "filters": {"source": "europepmc"}}
        first = (await client.call_tool("search_literature", params)).data
        second = (
            await client.call_tool("search_literature", {**params, "cursor": first["next_cursor"]})
        ).data
        assert {r["pmid"] for r in second["records"]} == {"4", "5"}
        assert second["next_cursor"] is None


# Other searches surface an unavailable cache as an explicit retryable error
# (tests/redis/test_runtime_redis.py); every search reports a budget miss as partial.
@pytest.mark.parametrize("entity,unavailable", [("trial", False), ("trial", True), ("article", False)])
async def test_storage_budget_does_not_advertise_an_unrecoverable_cursor(monkeypatch, unavailable, entity):
    if entity == "trial":
        service = ResearchService()
        service.providers.adapter = AsyncMock(return_value={
            "studies": [study(f"NCT{i:08d}") for i in range(1, 4)], "totalCount": 3,
        })
        req = request("trial", "clinical-trials")
    else:
        service = ResearchService(http=HTTP({"data": [paper(0), paper(1), paper(2)], "next": 3}))
        req = request()
    cache_put = service.runtime.cache.put

    async def put(key, value, ttl):
        if not key.startswith("page:"):
            return await cache_put(key, value, ttl)
        if unavailable:
            raise ResearchError("cache_unavailable", "Cache unavailable.", retryable=True)
        return False

    monkeypatch.setattr(service.runtime.cache, "put", put)
    result = await service.search(req, scope="test")
    assert result.next_cursor is None
    assert result.outcome == "partial" and result.records and result.truncated
    assert any("Coverage is incomplete" in warning for warning in result.warnings)


@pytest.mark.parametrize("oversized", ["manifest", "cursor_budget"])
async def test_split_continuation_checks_every_write_before_storing_any(oversized):
    from biomedmcp.pagination import MAX_CONTINUATION_BYTES, store_continuation
    from biomedmcp.runtime import ResultCache

    cache, writes = ResultCache(), []
    cache_put = cache.put

    async def put(key, value, ttl):
        writes.append(key)
        return await cache_put(key, value, ttl)

    cache.put = put
    row_text = "x" * 50_000
    pending_rows = MAX_CONTINUATION_BYTES // 50_000 + 1 if oversized == "cursor_budget" else 30
    state = {
        "seen": [], "providers": {}, "sections": {},
        "evidence": [{"text": "e" * 1_000_000}] if oversized == "manifest" else [],
        "pending": [{"text": row_text} for _ in range(pending_rows)],
    }
    assert await store_continuation(cache, "page:test", state, split_overflow=True) is False
    # Only the rejected single-value attempt is made; no orphaned parts remain.
    assert writes == ["page:test"] and not cache.values


async def test_bounded_source_limit_is_not_reported_as_exhaustive_absence():
    from biomedmcp.runtime import digest

    service = ResearchService(http=HTTP({"data": [paper(0), paper(1)], "next": 2}))
    req = request()
    first = await service.search(req, scope="test")
    key = "page:" + digest(first.next_cursor)
    state = await service.runtime.cache.get(key)
    state["providers"]["europepmc"]["offset"] = 1000
    await service.runtime.cache.put(key, state, 3600)
    result = await service.search(req.model_copy(update={"cursor": first.next_cursor}), scope="test")
    assert not result.records and result.next_cursor is None
    assert result.outcome == "partial" and result.truncated
    assert any("coverage is incomplete" in warning.lower() for warning in result.warnings)


@pytest.mark.parametrize("records", [[], [paper(0)]], ids=["zero", "nonzero"])
async def test_inaccessible_provider_total_is_partial(records):
    service = ResearchService(http=HTTP({"data": records, "total": 10000}))
    result = await service.search(request(), scope="test")
    assert len(result.records) == len(records)
    assert result.next_cursor is None
    assert result.outcome == result.sections["europepmc"].outcome == "partial"
    assert result.truncated and result.sections["europepmc"].truncated
    assert any("Coverage is incomplete" in warning for warning in result.warnings)
    assert result.query["execution"]["source_pagination"]["europepmc"]["total"] == 10000


@pytest.mark.parametrize(("records", "outcome"), [([], "empty"), ([paper(0)], "data")])
async def test_provider_matching_total_is_complete(records, outcome):
    service = ResearchService(http=HTTP({"data": records, "total": len(records)}))
    result = await service.search(request(), scope="test")
    assert result.outcome == result.sections["europepmc"].outcome == outcome
    assert len(result.records) == len(records)
    assert not result.next_cursor and not result.sections["europepmc"].truncated
    assert not any("Coverage is incomplete" in warning for warning in result.warnings)
    if not records:
        assert not result.truncated


async def test_federated_search_preserves_complete_source_alongside_coverage_gap():
    service = ResearchService()

    async def search(_entity, source, *_args, **_kwargs):
        records = [{"pmid": "123", "title": "BRAF"}] if source == "pubmed" else []
        total = 10000 if source == "europepmc" else len(records)
        return page_payload(records, raw_count=len(records), total=total, exhausted=True)

    service.providers.search = search
    result = await service.search(
        SearchRequest(entity="article", query="BRAF", limit=2), scope="test"
    )
    assert result.outcome == "partial" and result.truncated
    assert result.sections["europepmc"].outcome == "partial"
    assert result.sections["pubmed"].outcome == "data"
    assert [row["pmid"] for row in result.records] == ["123"]


async def test_retained_source_statuses_have_provenance_on_overflow_pages():
    service = ResearchService()
    service.providers.search = AsyncMock(
        side_effect=lambda entity, source, *args: [{"pmid": f"{source}-{n}"} for n in range(2)]
    )
    req = SearchRequest(entity="article", query="BRAF", limit=2)
    first = await service.search(req, scope="test")
    second = await service.search(req.model_copy(update={"cursor": first.next_cursor}), scope="test")
    ids = {p.evidence_id for p in second.provenance}
    assert all(set(section.evidence_ids) <= ids for section in second.sections.values())
    assert all(set(row["evidence_ids"]) <= ids for row in second.records)


async def test_long_search_keeps_page_citations_bounded_and_every_record_visible():
    total = 680
    service = ResearchService()
    service.evidence.publish = AsyncMock(return_value={})

    async def search(_entity, _source, _query, _filters, limit, offset, **_kwargs):
        stop = min(total, offset + limit)
        rows = [{"pmid": str(10000 + i), "title": "Synthetic search fixture"}
                for i in range(offset, stop)]
        return page_payload(
            rows, raw_count=len(rows), total=total,
            next_offset=stop if stop < total else None, exhausted=stop == total,
        )

    service.providers.search = search
    req = SearchRequest(entity="article", query="Synthetic search fixture", limit=2,
                        output="full", filters={"source": "europepmc"})
    cursor = None
    widths = []
    for offset in range(0, total, 2):
        result = await service.search(req.model_copy(update={"cursor": cursor}), scope="long-pagination-fixture")
        assert [row["pmid"] for row in result.records] == [str(10000 + offset), str(10001 + offset)]
        ids = {proof.evidence_id for proof in result.provenance}
        assert len(ids) == 1
        assert all(set(row["evidence_ids"]) == ids for row in result.records)
        assert set(result.sections["europepmc"].evidence_ids) == ids
        cursor = result.next_cursor
        assert bool(cursor) == (offset + 2 < total)
        widths.append(len(result.model_dump_json().encode()))
    assert max(widths) < 10_000 and max(widths) - min(widths) < 1024


async def test_search_retains_only_reachable_recovery_in_the_request_scope(monkeypatch):
    from biomedmcp import recovery
    from biomedmcp.dispatch import execute
    from biomedmcp.runtime import ResultCache

    cache = ResultCache()
    service = ResearchService(evidence_cache=cache)
    account = "account:search-fixture"
    cache.put_evidence = AsyncMock(wraps=cache.put_evidence)
    original = "Synthetic evidence " + "a" * 6000
    service.providers.search = AsyncMock(return_value=page_payload(
        [{"pmid": "12345", "title": "Synthetic evidence", "abstract": original}],
        raw_count=1, total=1, exhausted=True,
    ))
    arguments = {"query": "Synthetic evidence", "limit": 2, "filters": {"source": "europepmc"}}

    full = await execute(service, "search_literature", {**arguments, "output": "full"}, scope=account)
    assert full.records[0]["abstract"] == original
    assert not any(action["tool"] == "read_evidence" for action in full.next_actions)
    assert cache.put_evidence.await_count == 0

    result = await execute(service, "search_literature", {**arguments, "output": "summary"}, scope=account)
    assert result.records[0].get("abstract") != original
    pending = result.query["output_omissions"]["composed_recovery"]
    actions = [action for action in result.next_actions if action["tool"] == "read_evidence"]
    assert [action["arguments"]["uri"] for action in actions] == [pending["uri"]]
    assert cache.put_evidence.await_count == 1

    snapshot = await execute(service, "read_evidence", actions[0]["arguments"], scope=account)
    records_uri = next(child["uri"] for child in snapshot["children"] if child["field"] == "records")
    records = await execute(service, "read_evidence", {"uri": records_uri}, scope=account)
    row = await execute(service, "read_evidence", {"uri": records["children"][0]["uri"]}, scope=account)
    pointer = next(child["uri"] for child in row["children"] if child["field"] == "abstract")
    chunks = []
    for _ in range(10):
        part = await execute(service, "read_evidence", {"uri": pointer}, scope=account)
        chunks.append(part["value"])
        pointer = part.get("next_uri")
        if pointer is None:
            break
    assert pointer is None and "".join(chunks) == original
    assert snapshot["snapshot_sha256"] == pending["snapshot_sha256"]
    with pytest.raises(ResearchError) as wrong_account:
        await execute(service, "read_evidence", actions[0]["arguments"], scope="account:different-fixture")
    assert wrong_account.value.code == "evidence_unavailable"

    now = recovery.time.time()
    monkeypatch.setattr(recovery.time, "time", lambda: now + recovery.TTL + 1)
    with pytest.raises(ResearchError) as expired:
        await execute(service, "read_evidence", actions[0]["arguments"], scope=account)
    assert expired.value.code == "evidence_expired"
