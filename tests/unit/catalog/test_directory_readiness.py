"""Directory readiness: demo-only study gating, honest catalog text and error guidance."""

import json

import pytest
from fastmcp import Client

from biomedmcp import public_catalog, studies
from biomedmcp.auth_branding import DISPLAY_NAME
from biomedmcp.dispatch import execute
from biomedmcp.domain import ResearchService
from biomedmcp.errors import ResearchError, correction_for
from biomedmcp.extensions import ExtendedSources
from biomedmcp.mcp.server import create_server, server_instructions
from biomedmcp.source_licensing import notice


@pytest.fixture(autouse=True)
def local_server_profile(monkeypatch):
    """The public server factory runs locally; hosted study policy is patched per test."""
    monkeypatch.setenv("UBI_PROFILE", "local")


@pytest.fixture
def hosted_without_study(monkeypatch):
    """Hosted study policy without a configured release (the production default)."""
    monkeypatch.setattr(studies, "demo_study_allowed", lambda: False)
    monkeypatch.delenv("UBI_PUBLIC_STUDY_DIR", raising=False)
    monkeypatch.delenv("UBI_PUBLIC_STUDY_MANIFEST", raising=False)


def write_manifest(tmp_path, *entries):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"studies": list(entries)}))
    return manifest


def test_hosted_profile_never_serves_the_bundled_demo(monkeypatch):
    monkeypatch.setenv("UBI_PROFILE", "hosted")
    monkeypatch.delenv("UBI_PUBLIC_STUDY_DIR", raising=False)
    monkeypatch.delenv("UBI_PUBLIC_STUDY_MANIFEST", raising=False)
    assert not studies.demo_study_allowed()
    assert not studies.public_study_release_configured()
    with pytest.raises(ResearchError) as caught:
        studies.study_paths()
    assert caught.value.code == "source_unavailable"
    available, reason = ExtendedSources().availability("study")
    assert not available and "non-synthetic" in reason


def test_hosted_study_exposure_requires_an_enabled_non_synthetic_release(monkeypatch, tmp_path):
    monkeypatch.setenv("UBI_PROFILE", "hosted")
    monkeypatch.setenv("UBI_PUBLIC_STUDY_DIR", str(tmp_path))
    synthetic = {"id": "ubi_synthetic", "enabled": True, "synthetic": True}
    disabled = {"id": "real_disabled", "enabled": False}
    monkeypatch.setenv("UBI_PUBLIC_STUDY_MANIFEST", str(write_manifest(tmp_path, synthetic, disabled)))
    assert not studies.public_study_release_configured()
    assert "analyze_study" not in public_catalog.exposed_tools()
    real = {"id": "real_cohort", "enabled": True}
    monkeypatch.setenv("UBI_PUBLIC_STUDY_MANIFEST", str(write_manifest(tmp_path, synthetic, real)))
    assert studies.public_study_release_configured()
    assert "analyze_study" in public_catalog.exposed_tools()


def test_local_development_keeps_the_demo_study():
    assert studies.demo_study_allowed()
    assert "analyze_study" in public_catalog.exposed_tools()
    assert "analyze_study" in server_instructions()


async def test_hidden_study_tool_is_absent_from_every_discovery_surface(hosted_without_study):
    assert "analyze_study" not in public_catalog.exposed_tools()
    async with Client(create_server(service=ResearchService())) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert "analyze_study" not in tools
        batch = tools["run_batch"].inputSchema["$defs"]["BatchCall"]["properties"]["operation"]["enum"]
        assert "analyze_study" not in batch and "get_record" in batch
        capabilities = (await client.call_tool("get_capabilities", {})).structured_content
        assert "analyze_study" not in {tool["name"] for tool in capabilities["tools"]}
        assert "analyze_study" not in capabilities["routing"]
        guide = (await client.read_resource("biomedmcp://guide"))[0].text
        assert "analyze_study" not in guide
    assert "analyze_study" not in server_instructions()


async def test_batch_rejects_a_hidden_study_call_before_acquisition(hosted_without_study):
    call = {"operation": "analyze_study", "arguments": {"analysis": "top_mutated", "study": "ubi_synthetic"}}
    with pytest.raises(ResearchError) as caught:
        await execute(ResearchService(), "run_batch", {"calls": [call]}, scope="test")
    assert caught.value.code == "invalid_parameters"


async def test_model_visible_text_names_no_other_connector():
    server = create_server(service=ResearchService())
    async with Client(server) as client:
        tools = await client.list_tools()
        guide = (await client.read_resource("biomedmcp://guide"))[0].text
    text = " ".join([server.instructions, guide, *(tool.description or "" for tool in tools)])
    assert "Ubi platform" not in text and "Ubi modeling" not in text
    assert "query_source(source=patents)" not in text


def test_unreleased_sections_and_sources_are_not_advertised():
    variant = public_catalog.schema("get_variant_evidence")["properties"]["sections"]["items"]["enum"]
    assert {"oncokb", "cosmic", "cgi", "conservation"}.isdisjoint(variant)
    assert {"clinvar", "population", "civic"} <= set(variant)
    record = public_catalog.schema("get_record")["properties"]["sections"]["items"]["enum"]
    assert "disgenet" not in record and "expression" in record
    sources = public_catalog.schema("query_source")["properties"]["source"]["enum"]
    assert "patents" not in sources and "chembl" in sources
    description = public_catalog.DESCRIPTIONS["get_variant_evidence"]
    assert "oncokb" not in description and "cosmic" not in description


def test_operation_map_still_documents_every_native_primitive():
    primitives = {row["primitive"] for row in public_catalog.operation_map()}
    assert "get/variant/oncokb" in primitives and "get/gene/disgenet" in primitives


def test_error_guidance_names_the_recovery_tool():
    assert "resolve_entity" in correction_for("unresolved_identity")
    unreleased = correction_for("source_license_unreleased")
    assert "retrying will not change" in unreleased and "Retry later" not in unreleased


def test_license_notice_keeps_terms_without_unresolved_rights_wording():
    text = notice("clinical-trials")
    assert "https://clinicaltrials.gov/about-site/terms-conditions" in text
    assert "owner policy" in text and "conditional" in text
    assert "unresolved" not in text


def test_display_name_has_no_protocol_suffix():
    assert DISPLAY_NAME == "Ubi BioMed"
    assert "MCP" not in DISPLAY_NAME


async def test_study_capabilities_link_schemas_instead_of_inlining_them():
    async with Client(create_server(service=ResearchService())) as client:
        value = (await client.call_tool("get_capabilities", {"source": "study"})).structured_content
        assert "record_schemas" not in value
        uri = value["record_schema_resources"]["study_derived"]
        schema = json.loads((await client.read_resource(uri))[0].text)
    assert schema["$id"] == uri
    assert len(json.dumps(value)) < 16000


async def test_entity_discovery_lists_only_released_sections():
    service = ResearchService()
    gene = await execute(service, "get_capabilities", {"entity": "gene"}, scope="test")
    variant = await execute(service, "get_capabilities", {"entity": "variant"}, scope="test")
    assert "disgenet" not in gene["sections"] and "expression" in gene["sections"]
    assert {"oncokb", "cosmic", "cgi", "conservation"}.isdisjoint(variant["sections"])
    assert "disgenet" not in gene.get("section_dependencies", {})
