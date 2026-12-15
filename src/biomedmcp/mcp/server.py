"""The single public MCP boundary."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext

from mcp.types import Icon, ToolAnnotations
from pydantic import BaseModel
from starlette.responses import JSONResponse

from .. import __version__, local_boundary
from ..auth_branding import DISPLAY_NAME, LOGO_URL
from ..content_boundary import SOURCE_POLICY
from ..dispatch import execute as dispatch
from ..domain import ResearchService
from ..errors import ResearchError
from ..examples import by_id, guide_examples
from ..examples import description as example_description
from ..public_release import PROFILE, SCOPE, check_input
from ..public_release import active as public_release_active
from ..request_telemetry import phase, request_trace
from ..runtime import ProviderRuntime
from .http_security import PublicMCP, trust_policy

READ = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)
LOCAL_READ = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

# Hosted probes include fresh TLS/accounting setup. Keep the aggregate deadline
# below the container (3s) and load-balancer (5s) health-check timeouts.
DEPENDENCY_PROBE_TIMEOUT = 2


def server_instructions():
    from ..public_catalog import exposed_tools

    tasks = "search_literature, search_trials, get_variant_evidence" + (
        " and analyze_study" if "analyze_study" in exposed_tools() else ""
    )
    return (
        f"Public biomedical research. Use {tasks} for their scientific tasks. Use search_records/get_record for remaining records, find_related for linked records, build_dossier for declared dossiers, and get_capabilities for sections, workflows and source operation schemas. Preserve source, species, release and section outcomes. A provider failure is not evidence of absence. Dossier sections are compact: follow their next_actions for complete sections. "
        + SOURCE_POLICY
        + (" " + SCOPE if public_release_active() else "")
    )


def create_server(*, service=None, settings=None, ledger=None, boundary=None, credential_context=None,
                  evidence_cache_factory=None):
    from ..logging_safety import install_log_redaction

    install_log_redaction()
    boundary = boundary or local_boundary
    AuthSettings = boundary.AuthSettings
    build_auth, build_ledger = boundary.build_auth, boundary.build_ledger
    current_context, accounted = boundary.current_context, boundary.accounted
    dependencies_ready, close_auth = boundary.dependencies_ready, boundary.close_auth
    close_ledger = getattr(boundary, "close_ledger", None)
    ServiceError = boundary.ServiceError
    settings = settings or AuthSettings.from_env(default_url="https://biomedmcp.unibiointelligence.com")
    ledger = ledger or build_ledger(settings.profile)
    state = {"service": service, "ready": False}
    readiness_gate = asyncio.Lock()
    if settings.profile == "hosted" and len(os.getenv("UBI_CURSOR_KEY", "")) < 32:
        raise ValueError("UBI_CURSOR_KEY is required in hosted mode and must have at least 32 characters")

    @asynccontextmanager
    async def lifespan(server):
        if service is not None:
            state["ready"] = True
            try:
                yield
            finally:
                state["ready"] = False
            return
        from .. import transport

        try:
            async with AsyncExitStack() as connections:
                async with asyncio.timeout(DEPENDENCY_PROBE_TIMEOUT):
                    await dependencies_ready(settings, ledger)
                    redis = None
                    if settings.redis_url:
                        from redis.asyncio import Redis

                        redis = Redis.from_url(settings.redis_url)
                        connections.push_async_callback(redis.aclose)
                    runtime = ProviderRuntime(redis=redis)
                    await runtime.check_dependencies()
                    evidence_cache = None
                    if evidence_cache_factory is not None:
                        evidence_cache = await connections.enter_async_context(evidence_cache_factory())
                    transport.configure(redis=redis)
                    connections.push_async_callback(transport.shutdown)
                    state["service"] = ResearchService(runtime=runtime, evidence_cache=evidence_cache)
                state["ready"] = True
                try:
                    yield
                finally:
                    state["ready"] = False
        finally:
            try:
                await close_auth(server.auth)
            finally:
                if close_ledger is not None:
                    await close_ledger(ledger)

    server = PublicMCP(
        DISPLAY_NAME,
        icons=[Icon(src=LOGO_URL, mime_type="image/svg+xml")],
        version=__version__,
        dereference_schemas=False,
        auth=build_auth(settings),
        lifespan=lifespan,
        instructions=server_instructions(),
    )
    server.http_trusted_hosts, server.http_trusted_origins = trust_policy(settings)

    def research_service():
        if state["service"] is None:
            raise ResearchError(
                "source_unavailable", "The public research service is not ready.", retryable=True
            )
        return state["service"]

    async def run(name, params, fn, *, key=None, cost=1):
        async def operation():
            with phase("operation"):
                value = await fn(context.cache_scope)
            return value.model_dump(mode="json") if isinstance(value, BaseModel) else value

        context = current_context(settings.resource)
        manager = (
            credential_context(context)
            if credential_context is not None and name != "evidence_read" and not getattr(context, "anonymous", False)
            else nullcontext()
        )
        async with manager:
            from ..provider_credentials import active_credentials

            credentials = active_credentials.get()
            accounting_params = (
                params
                if credentials is None
                else {"operation_params": params, "provider_credential_partition": credentials.partition}
            )
            with phase("accounting"):
                batch = getattr(research_service(), "runtime", None) if name == "run_batch" and key else None
                return await accounted(
                    ledger, context, "public." + name, accounting_params, operation, key=key, cost=cost,
                    **({"batch_cache": batch.cache} if getattr(batch, "cache", None) is not None else {}),
                )

    from ..output_contracts import output_schema
    from ..public_catalog import TITLES, connector_schema, exposed_tools, registered_tools, tool_description
    from ..utility_contracts import UTILITY_DESCRIPTIONS, validate_utility
    from .catalog_tool import CatalogTool

    async def invoke_catalog(name, arguments):
        try:
            return await invoke_public(name, arguments)
        except ServiceError as exc:
            raise ResearchError(
                getattr(exc, "code", "access_denied"),
                "The hosted access or accounting operation could not complete.",
                retryable=getattr(exc, "retryable", False),
            ) from None

    async def invoke_public(name, arguments):
        check_input(arguments)
        utility = validate_utility(name, arguments)
        if name == "read_evidence":
            from ..recovery import parse_uri

            parse_uri(utility.uri)
            return await run("evidence_read", {"uri": utility.uri},
                             lambda scope: research_service().read_evidence(utility.uri, scope=scope))
        if name == "get_quota":
            value = await ledger.snapshot(current_context(settings.resource).account_id)
            return {**value, "schema_version": "1.0"}
        if name == "get_capabilities":
            context = current_context(settings.resource)
            admission = getattr(boundary, "admit_public_read", None)
            if admission is not None:
                await admission(context)
            value = await dispatch(research_service(), name, arguments, scope=context.cache_scope)
            if settings_url := getattr(server, "provider_key_settings_url", None):
                from ..provider_credentials import PROVIDERS

                value["provider_key_settings"] = {
                    "url": settings_url,
                    "providers": sorted(PROVIDERS),
                    "instructions": "Sign in to manage your provider keys. The connector uses saved keys only with a separate use grant.",
                }
                if use_action := getattr(server, "provider_key_use_action", None):
                    value["provider_key_settings"]["use_action"] = use_action
            return value
        if name == "run_batch":
            calls = [call.model_dump(mode="json") for call in utility.calls]
            return await run(
                name,
                {"release_profile": PROFILE, "calls": calls} if public_release_active() else calls,
                lambda scope: dispatch(research_service(), name, {"calls": calls}, scope=scope),
                key=utility.idempotency_key,
                cost=len(calls),
            )
        return await run(
            name,
            arguments,
            lambda scope: dispatch(research_service(), name, arguments, scope=scope),
        )

    utility_descriptions = {
        **UTILITY_DESCRIPTIONS,
        "get_quota": "Show this request's research allowance and reset times. Anonymous quotas are per outbound network; a connector that changes networks can see a fresh zero. Sign in for an account allowance that follows you across networks.",
    }
    utility_titles = {"run_batch": "Run batched reads", "get_capabilities": "List capabilities",
                      "get_quota": "Check quota", "read_evidence": "Read evidence snapshot"}
    exposed = exposed_tools()

    def tool_schema(name):
        value = connector_schema(name)
        if name == "run_batch":
            # Batches may name only tools this deployment serves.
            operation = value["$defs"]["BatchCall"]["properties"]["operation"]
            operation["enum"] = [item for item in operation["enum"] if item in exposed or item not in TITLES]
        return value

    for name in registered_tools():
        description = (
            tool_description(name) if name in TITLES else utility_descriptions[name] if name == "read_evidence"
            else example_description(utility_descriptions[name], name)
        )
        server.add_tool(
            CatalogTool(
                name=name,
                title=TITLES.get(name) or utility_titles[name],
                description=f"{SCOPE} {description}" if public_release_active() else description,
                parameters=tool_schema(name),
                output_schema=output_schema(name),
                annotations=LOCAL_READ if name in {"get_capabilities", "get_quota", "read_evidence"} else READ,
                runner=invoke_catalog,
            )
        )

    def static_output(operation, build, *, boundary_name="mcp_resource"):
        with request_trace(operation, boundary_name) as observation:
            with phase("authentication"):
                current_context(settings.resource)
            with phase("output_encoding"):
                value = build()
            observation.complete(value, output_state="static_output_constructed")
            return value

    def guide_text():
        return (
            "Use the named scientific task tools for papers (search_literature), trials (search_trials)"
            + (
                ", variant evidence (get_variant_evidence) and study analysis (analyze_study)"
                if "analyze_study" in exposed
                else " and variant evidence (get_variant_evidence)"
            )
            + "; search_records/get_record cover remaining records. Resolve ambiguity with resolve_entity before joining biological records. For deeper source functionality inspect get_capabilities. Dossiers (build_dossier) return compact sections with follow-up requests for complete sections and preserve partial failures.\n\n"
            + SOURCE_POLICY
            + ("\n\n" + SCOPE if public_release_active() else "")
            + "\n\nSelected typed scientific records have optional schemas at biomedmcp://schemas/records/{family}, where family is literature, trial, variant, expression, qtl, study or study_derived. Read a schema when validating those records; schema availability does not grant source permissions or establish provider health."
            + "\n\n"
            + guide_examples(hidden=frozenset(TITLES) - set(exposed))
        )

    @server.resource("biomedmcp://guide")
    async def guide() -> str:
        return static_output("resource_guide", guide_text)

    @server.resource("biomedmcp://schemas/result")
    async def result_schema() -> dict:
        return static_output("resource_result_schema", lambda: output_schema("get_record"))

    @server.resource("biomedmcp://schemas/evidence")
    async def evidence_schema() -> dict:
        from ..recovery import EvidenceResponse

        return static_output("resource_evidence_schema", EvidenceResponse.model_json_schema)

    @server.resource("biomedmcp://schemas/records/{family}")
    async def scientific_record_schema(family: str) -> dict:
        from ..record_schemas import record_schema

        return static_output("resource_record_schema", lambda: record_schema(family))

    from ..recovery import TEMPLATE

    @server.resource(TEMPLATE, mime_type="application/json")
    async def evidence_range(handle: str, selector: str, start: str, count: str) -> str:
        with request_trace("evidence_read", "mcp_resource") as observation:
            value = await read_range(handle, selector, start, count)
            observation.complete(json.loads(value), output_state="resource_json_constructed")
            return value

    async def read_range(handle: str, selector: str, start: str, count: str) -> str:
        from ..recovery import PREFIX, parse_uri

        uri = f"{PREFIX}{handle}/{selector}/{start}/{count}"
        parse_uri(uri)
        try:
            value = await run(
                "evidence_read",
                {"uri": uri},
                lambda scope: research_service().read_evidence(uri, scope=scope),
            )
        except ServiceError as exc:
            raise ResearchError(
                getattr(exc, "code", "access_denied"),
                "The hosted evidence access or accounting operation could not complete.",
                retryable=getattr(exc, "retryable", False),
            ) from None
        except ResearchError:
            raise
        except Exception:  # noqa: BLE001 -- sanitize before the resource SDK logs
            raise ResearchError("internal_error", "The evidence resource could not be read.") from None
        with phase("output_encoding"):
            return json.dumps(value, ensure_ascii=False, allow_nan=False)

    @server.prompt()
    async def target_research(gene: str) -> str:
        def build():
            arguments = by_id("target-dossier").arguments
            arguments["focus"] = gene
            return (
                "Call build_dossier with arguments "
                + json.dumps(arguments)
                + "; distinguish curated assertions, predictions, observational evidence and unavailable sources."
            )

        return static_output("prompt_target_research", build, boundary_name="mcp_prompt")

    @server.custom_route("/health", methods=["GET"])
    async def health(request):
        return JSONResponse({"status": "alive", "product": "biomedmcp"})

    @server.custom_route("/readyz", methods=["GET"])
    async def ready(request):
        healthy = state["ready"]
        if healthy:
            try:
                # Bound both gate admission and all dependency work. Readiness
                # cannot stack unbounded probes or stall the liveness route.
                async with asyncio.timeout(DEPENDENCY_PROBE_TIMEOUT), readiness_gate:
                    await dependencies_ready(settings, ledger)
                    runtime = getattr(state["service"], "runtime", None)
                    if runtime is not None:
                        await runtime.check_dependencies()
                    if evidence_cache_factory is not None and service is None:
                        await state["service"].evidence.cache.redis.ping()
            except Exception:  # noqa: BLE001 -- readiness must return a sanitized unavailable status
                healthy = False
        return JSONResponse({"ready": healthy, "auth": settings.profile}, status_code=200 if healthy else 503)

    return server


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--transport", choices=["stdio", "http"], default=os.getenv("MCP_TRANSPORT", "stdio"))
    parser.add_argument("--host", default=os.getenv("FASTMCP_SERVER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("FASTMCP_SERVER_PORT", "8000")))
    args = parser.parse_args(argv)
    if (
        os.getenv("UBI_PROFILE") == "local"
        and args.transport == "http"
        and args.host not in {"127.0.0.1", "localhost", "::1"}
        and os.getenv("UBI_LOCAL_CONTAINER") != "1"
    ):
        parser.error("Anonymous local HTTP must bind loopback; use a hosted profile for remote access.")
    server = create_server()
    server.run(
        transport=args.transport,
        **(
            {"host": args.host, "port": args.port, "stateless_http": True} if args.transport == "http" else {}
        ),
    )
