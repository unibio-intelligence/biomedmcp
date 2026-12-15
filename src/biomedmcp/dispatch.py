"""One validated operation contract for CLI, MCP and embedded callers."""

from __future__ import annotations

import asyncio
import time
from contextlib import nullcontext

from pydantic import ValidationError

from .content_boundary import mark_source_data
from .errors import SOURCE_ACCESS_ERRORS, ResearchError, error_result, invalid_parameters
from .output_contracts import batch_outcome, validate_output
from .public_catalog import ADAPTERS, native_request, public_capabilities, validated_action
from .public_release import active as public_release_active
from .public_release import check_input, gated
from .receipts import attach_receipt, participating_sources
from .request_telemetry import phase, request_trace
from .runtime import deadline_share, operation_deadline, remaining_budget
from .utility_contracts import validate_utility

REQUEST_TIMEOUT = 75
COMPOSED_TIMEOUT = 120


async def finalize(service, result, *, scope, operation, arguments):
    from .dossier_view import compact_dossier, strip_empty_filters

    # The query echo repeats only filters the caller or service actually set.
    strip_empty_filters(result.query)
    if operation == "build_dossier":
        compact_dossier(result, ADAPTERS[operation].validate_python(arguments).model_dump(exclude_none=True))
    mark_source_data(result)
    # Retain exact merged/computed rows before offering a bounded read.
    from .evidence import retain_composed_recovery

    await retain_composed_recovery(
        result, store=getattr(service, "evidence", None), scope=scope, operation=operation
    )
    result.next_actions.extend(recovery_actions(result, operation, arguments))
    actions = [validated_action(action) for action in result.next_actions]
    allowed_actions = []
    for action in actions:
        try:
            # Verify source-specific contracts and ownership without acquiring
            # evidence or executing the suggested request.
            await prepare(service, action["tool"], action["arguments"], scope=scope)
        except ResearchError as exc:
            if public_release_active() and exc.code in SOURCE_ACCESS_ERRORS:
                continue
            raise ResearchError(
                "invalid_output", "The service generated an invalid follow-up request."
            ) from None
        allowed_actions.append(action)
    result.next_actions = allowed_actions
    # Revalidate mutated output, including its response byte budget.
    from .contracts import ResearchResult, defer_dossier_budget

    budget_token = defer_dossier_budget.set(False)
    try:
        bounded = ResearchResult.model_validate(result.model_dump(mode="json"))
        return attach_receipt(bounded, operation, arguments)
    finally:
        defer_dossier_budget.reset(budget_token)


def recovery_actions(result, operation, arguments):
    recovery = [
        section.recovery for section in result.sections.values() if section.truncated
    ]
    composed = result.query.get("output_omissions", {}).get("composed_recovery", {})
    recovery.append(composed)
    uris = dict.fromkeys(
        item["uri"] for item in recovery if item.get("snapshot_status") == "available" and item.get("uri")
    )
    actions = [{"tool": "read_evidence", "arguments": {"uri": uri}} for uri in uris]
    unavailable = not actions and any(item.get("snapshot_status") == "unavailable" for item in recovery)
    capacity = [item for item in recovery if item.get("reason") == "snapshot_storage_capacity"]
    for item in capacity:
        item["followup_status"] = "terminal_for_snapshot"
    if capacity:
        result.warnings.append("The snapshot could not be retained. Follow any listed source-page actions for additional records.")
    if unavailable and operation == "build_dossier":
        result.warnings.append("Retained evidence is unavailable. Use the listed section actions or repeat the dossier.")
    if (
        unavailable and not capacity
        and operation in {"get_record", "get_variant_evidence", "search_literature",
                          "search_records", "search_trials", "query_source"}
        and not arguments.get("cursor")
    ):
        action = {"tool": operation, "arguments": {**arguments, "freshness": "fresh"}}
        if action not in result.next_actions:
            result.warnings.append("Retained evidence is unavailable. The fresh follow-up acquires a new provider result.")
            actions.append(action)
    return actions


async def prepare(service, operation, arguments, *, scope):
    if public_release_active() and operation == "analyze_study":
        raise gated("study")
    if operation == "read_evidence":
        from .recovery import parse_uri

        uri = validate_utility(operation, arguments).uri
        parse_uri(uri)
        return lambda: service.read_evidence(uri, scope=scope)
    scoped_variant_defaults = False
    try:
        model = ADAPTERS[operation].validate_python(arguments)
        scoped_variant_defaults = (
            public_release_active() and operation == "get_variant_evidence"
            and "sections" not in model.model_fields_set and not model.sources
        )
        operation, model = native_request(operation, model)
    except ValidationError as exc:
        error = invalid_parameters(exc)
        if isinstance(arguments, dict) and (
            (operation in {"get_record", "search_records"} and arguments.get("entity") == "sequence")
            or (operation == "query_source" and arguments.get("source") == "ncbi-records")
        ):
            from .source_licensing import require

            require("ncbi-records")
            error.correction = "Use the ncbi-records query_source operation shown in get_capabilities(source='ncbi-records')."
        if (
            operation == "get_record"
            and isinstance(arguments, dict)
            and arguments.get("entity") == "gene"
            and isinstance(arguments.get("sections"), list)
            and "annotations" in arguments["sections"]
        ):
            error.correction = 'Gene ontology annotations use get_record(entity="gene",id=...,sections=["go"]). Other gene sections are listed by get_capabilities(entity="gene").'
        raise error from None
    except KeyError:
        raise invalid_parameters() from None
    if operation in {"search", "get"}:
        function = getattr(service, operation)
        if scoped_variant_defaults:
            model, limits = service.reviewed_defaults(model)
            await function(model, scope=scope, _plan_only=True)

            async def get_with_coverage():
                result = await function(model, scope=scope)
                service.note_default_coverage(result, limits)
                return result

            return get_with_coverage
        await function(model, scope=scope, _plan_only=True)
        return lambda: function(model, scope=scope)
    function = service.source if operation == "query_source" else getattr(service, operation)
    params = model.model_dump(exclude_none=True)
    if operation == "query_source":
        await service.source(model.source, model.operation, model.params, scope=scope, _plan_only=True)
    else:
        await function(**params, scope=scope, _plan_only=True)
    return lambda: function(**params, scope=scope)


async def execute(service, operation, arguments, *, scope):
    check_input(arguments)
    with request_trace(operation, "embedded") as observation, phase("dispatch"):
        value = await _bounded_execute(service, operation, arguments, scope=scope)
        observation.complete(value, output_state="scientific_result_constructed")
        return value


async def _bounded_execute(service, operation, arguments, *, scope):
    budget = remaining_budget(
        COMPOSED_TIMEOUT if operation in {"run_batch", "build_dossier"} else REQUEST_TIMEOUT
    )
    deadline = time.monotonic() + budget
    token = operation_deadline.set(deadline)
    from .contracts import defer_dossier_budget

    budget_token = defer_dossier_budget.set(operation == "build_dossier")
    try:
        async with asyncio.timeout_at(deadline):
            return await _execute(service, operation, arguments, scope=scope)
    except TimeoutError:
        raise ResearchError(
            "operation_timeout",
            "The complete request deadline elapsed; no absence can be inferred.",
            retryable=True,
        ) from None
    finally:
        defer_dossier_budget.reset(budget_token)
        operation_deadline.reset(token)


async def _execute(service, operation, arguments, *, scope):
    utility = validate_utility(operation, arguments)
    if operation == "read_evidence":
        return await (await prepare(service, operation, arguments, scope=scope))()
    if operation == "get_quota":
        return {
            "schema_version": "1.0",
            "enabled": False,
            "profile": "local",
            "message": "Hosted quota requires --url.",
        }
    if operation == "get_capabilities":
        if utility.diagnose:
            if utility.entity is not None:
                raise invalid_parameters()
            from .diagnostics import diagnose

            return public_capabilities(await diagnose(service, source=utility.source))
        return public_capabilities(await service.capabilities(source=utility.source, entity=utility.entity))
    if operation == "run_batch":
        prepared = []
        from .public_catalog import exposed_tools

        exposed = exposed_tools()
        # Every request is validated before any provider is contacted.
        for index, request in enumerate(utility.calls):
            try:
                if request.operation not in exposed:
                    raise invalid_parameters()
                prepared.append(await prepare(service, request.operation, request.arguments, scope=scope))
            except ResearchError as exc:
                if public_release_active() and exc.code in SOURCE_ACCESS_ERRORS:
                    prepared.append(exc)
                    continue
                for field in exc.details:
                    field["path"] = f"$.calls[{index}].arguments" + field["path"][1:]
                raise

        async def one(fn, request):
            receipt_token = participating_sources.set(set())
            try:
                if isinstance(fn, ResearchError):
                    raise fn
                result = await fn()
                result = await finalize(
                    service,
                    result,
                    scope=scope,
                    operation=request.operation,
                    arguments=request.arguments,
                )
                value = result.model_dump(mode="json")
                validate_output(request.operation, value)
                return value
            except (ResearchError, TimeoutError) as exc:
                return error_result(
                    exc
                    if isinstance(exc, ResearchError)
                    else ResearchError(
                        "source_timeout",
                        "Source deadline elapsed; no absence can be inferred.",
                        retryable=True,
                    )
                )
            except Exception:  # noqa: BLE001 -- one failed item must preserve successful peer evidence
                return error_result(
                    ResearchError("internal_error", "The public operation could not complete.")
                )
            finally:
                participating_sources.reset(receipt_token)

        results = await asyncio.gather(
            *(one(fn, call) for fn, call in zip(prepared, utility.calls, strict=True))
        )
        return {"schema_version": "1.0", "outcome": batch_outcome(results), "results": results}
    receipt_token = participating_sources.set(set())
    try:
        # Reserve part of a dossier's wall-clock budget for final validation,
        # evidence recovery metadata and receipt assembly.
        acquisition = deadline_share(0.85, max_reserve=2) if operation == "build_dossier" else nullcontext()
        with acquisition:
            result = await (await prepare(service, operation, arguments, scope=scope))()
        return await finalize(service, result, scope=scope, operation=operation, arguments=arguments)
    finally:
        participating_sources.reset(receipt_token)
