"""ChEMBL public search applies predicates and retains comparable assay measurements."""

import httpx
import pytest

from biomedmcp import transport
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError

TARGET = {"target_chembl_id": "CHEMBL203", "tax_id": 9606, "organism": "Homo sapiens"}
SELECTOR = {"target_chembl_id": "CHEMBL203", "activity_type": "IC50"}


@pytest.fixture
def chembl_wire(monkeypatch):
    monkeypatch.setenv("UBI_RELEASE_PROFILE", "public-research-v1")
    original_client = httpx.AsyncClient
    calls = []

    def install(handler, *, target=TARGET, versions=None):
        releases = iter(versions) if versions else None

        def respond(request):
            calls.append(request)
            if request.url.path.endswith("/status.json"):
                version = next(releases) if releases else "ChEMBL_42"
                return httpx.Response(200, json={"chembl_db_version": version})
            if request.url.path.endswith("/target/CHEMBL203.json"):
                return httpx.Response(200, json=target)
            value = handler(request)
            return value if isinstance(value, httpx.Response) else httpx.Response(200, json=value)

        monkeypatch.setattr(transport, "AsyncClient", lambda **kw: original_client(
            transport=httpx.MockTransport(respond)
        ))
        return ResearchService(), calls

    return install


def activity(activity_id, molecule, *, value="10", assay="CHEMBL11", units="nM", **changes):
    return {
        "activity_id": activity_id, "molecule_chembl_id": molecule, "assay_chembl_id": assay,
        "target_chembl_id": "CHEMBL203", "target_organism": "Homo sapiens", "standard_type": "IC50",
        "standard_units": units, "standard_value": value, "standard_relation": "=",
        "canonical_smiles": "fixture-unselected", **changes,
    }


def page(collection, rows, *, offset=0, total=None):
    return {collection: rows, "page_meta": {"offset": offset, "total_count": total if total is not None else len(rows)}}


async def test_property_search_applies_all_filters_and_issues_continuation(chembl_wire):
    def respond(request):
        q = request.url.params
        assert request.url.path.endswith("/molecule.json")
        assert float(q["molecule_properties__full_mwt__gte"]) == 170
        assert float(q["molecule_properties__full_mwt__lte"]) == 190
        assert float(q["molecule_properties__alogp__gte"]) == -1
        assert float(q["molecule_properties__alogp__lte"]) == 2
        assert q["molecule_properties__hbd__lte"] == "0"
        assert q["molecule_properties__hba__lte"] == "5"
        assert q["molecule_properties__num_ro5_violations__lte"] == "1"
        offset = int(q["offset"])
        row = {"molecule_chembl_id": f"CHEMBL{25 + offset}", "pref_name": "fixture compound",
               "molecule_structures": {"value": "fixture-unselected"}, "molecule_properties": {
                   "full_mwt": "180.16", "alogp": "1.31", "hbd": 0, "hba": 4, "num_ro5_violations": 0,
               }}
        return page("molecules", [row], offset=offset, total=2)

    service, _ = chembl_wire(respond)
    params = {"min_mw": 170, "max_mw": 190, "min_logp": -1, "max_logp": 2, "max_hbd": 0,
              "max_hba": 5, "ro5_compliant": True, "limit": 1}
    first = await service.source("chembl", "advanced_property_search", params, scope="a")
    action, = first.next_actions
    following = await service.source(**action["arguments"], scope="a")
    assert first.sections["chembl"].data["records"][0]["id"] == "CHEMBL25"
    assert following.sections["chembl"].data["records"][0]["id"] == "CHEMBL26"
    for result in (first, following):
        assert result.provenance[0].source_version == "ChEMBL_42"
        assert "fixture-unselected" not in result.model_dump_json()


async def test_activity_bounds_use_exact_units_and_reject_out_of_range_rows(chembl_wire):
    def respond(request):
        q = request.url.params
        assert float(q["standard_value__gte"]) == 0 and float(q["standard_value__lte"]) == 10
        assert q["standard_units"] == "nM" and q["standard_relation"] == "="
        assert q["target_organism"] == "Homo sapiens"
        return page("activities", [activity(1, "CHEMBL25", value="10.01")])

    service, calls = chembl_wire(respond)
    params = {**SELECTOR, "min_value": 0, "max_value": 10}
    with pytest.raises(ResearchError, match="require explicit standardized units"):
        await service.source("chembl", "search_bioactivities", params, scope="a")
    assert not calls
    result = await service.source("chembl", "search_bioactivities", {**params, "units": "nM"}, scope="a")
    assert result.sections["chembl"].error["code"] == "invalid_source_response"


async def test_activity_comparison_groups_only_same_assays_and_units(chembl_wire):
    def respond(request):
        q = request.url.params
        assert q["standard_relation"] == "=" and q["target_chembl_id"] == "CHEMBL203"
        molecule = q["molecule_chembl_id"]
        if molecule == "CHEMBL27":
            return httpx.Response(503)
        if molecule == "CHEMBL25":
            rows = [activity(1, molecule), activity(2, molecule, assay="CHEMBL12", units="uM")]
        else:
            rows = [activity(3, molecule), activity(4, molecule, assay="CHEMBL12")]
        return page("activities", rows)

    service, _ = chembl_wire(respond)
    result = await service.source("chembl", "compare_compound_activities", {
        **SELECTOR, "molecule_chembl_ids": ["CHEMBL25", "CHEMBL26", "CHEMBL27"],
    }, scope="a")
    assert result.outcome == "partial"
    data = result.sections["chembl"].data
    comparison, = data["comparison_groups"]
    assert [row["id"] for row in comparison["records"]] == [1, 3]
    assert {row["id"] for row in data["unmatched_activities"]} == {2, 4}
    assert data["section_outcomes"]["CHEMBL27"]["outcome"] == "unavailable"
    assert "fixture-unselected" not in result.model_dump_json()


async def test_activity_comparison_failure_is_not_empty(chembl_wire):
    def respond(request):
        if request.url.params["molecule_chembl_id"] in {"CHEMBL27", "CHEMBL28"}:
            return httpx.Response(503)
        return page("activities", [])

    service, _ = chembl_wire(respond)
    failed = await service.source("chembl", "compare_compound_activities", {
        **SELECTOR, "molecule_chembl_ids": ["CHEMBL27", "CHEMBL28"],
    }, scope="a")
    assert failed.sections["chembl"].outcome == "unavailable"
    assert failed.sections["chembl"].error["code"] == "source_unavailable"
    assert failed.sections["chembl"].error["retryable"] is True
    mixed = await service.source("chembl", "compare_compound_activities", {
        **SELECTOR, "molecule_chembl_ids": ["CHEMBL25", "CHEMBL27"],
    }, scope="a")
    assert "resolution" not in mixed.sections["chembl"].data
    assert mixed.sections["chembl"].data["section_outcomes"]["CHEMBL25"]["outcome"] == "empty"


async def test_activity_search_rejects_nonhuman_target_before_measurements(chembl_wire):
    service, calls = chembl_wire(lambda _: pytest.fail("Unqualified target reached activity endpoint"),
                                target={**TARGET, "tax_id": 10090, "organism": "Mus musculus"})
    result = await service.source("chembl", "search_bioactivities", SELECTOR, scope="a")
    assert result.sections["chembl"].error["code"] == "operation_not_enabled"
    assert len(calls) == 2


async def test_search_discards_results_if_chembl_release_changes(chembl_wire):
    service, _ = chembl_wire(lambda _: page("activities", [activity(1, "CHEMBL25")]),
                             versions=["ChEMBL_42", "ChEMBL_43"])
    result = await service.source("chembl", "search_bioactivities", SELECTOR, scope="a")
    assert result.sections["chembl"].error["code"] == "source_version_changed"
    assert not result.provenance


async def test_public_search_cannot_reuse_raw_self_hosted_cache(chembl_wire, monkeypatch):
    service, calls = chembl_wire(lambda _: page("activities", [activity(1, "CHEMBL25")]))
    with monkeypatch.context() as self_hosted:
        self_hosted.delenv("UBI_RELEASE_PROFILE")
        raw = await service.source("chembl", "search_bioactivities", SELECTOR, scope="a")
        assert "fixture-unselected" in raw.model_dump_json()
    qualified = await service.source("chembl", "search_bioactivities", SELECTOR, scope="a")
    assert qualified.outcome == "data" and not qualified.provenance[0].cached
    assert "fixture-unselected" not in qualified.model_dump_json()
    assert len(calls) == 5
