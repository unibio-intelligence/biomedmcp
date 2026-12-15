"""Utility and protocol request validation before sessions or provider I/O."""

from typing import Any

from pydantic import Field, ValidationError

from .contracts import BatchCall, Entity, StrictModel
from .errors import invalid_parameters


class NoArguments(StrictModel):
    pass


class BatchRequest(StrictModel):
    calls: list[BatchCall] = Field(min_length=1, max_length=10)
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Authenticated hosted batches reserve quota once per key. Identical retries replay the retained result for up to ten minutes.",
    )


class CapabilityRequest(StrictModel):
    source: str | None = Field(default=None, min_length=1, max_length=128)
    entity: Entity | None = None
    diagnose: bool = Field(default=False, strict=True, description="Report configuration and offline qualification; does not probe live source health.")


class DiagnosisRequest(StrictModel):
    source: str | None = Field(default=None, min_length=1, max_length=128)


class ReadResourceRequest(StrictModel):
    uri: str = Field(min_length=1, max_length=2048)


class GetPromptRequest(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, str] = Field(default_factory=dict, max_length=16)


UTILITY_MODELS = {"run_batch": BatchRequest, "get_capabilities": CapabilityRequest, "get_quota": NoArguments,
                  "read_evidence": ReadResourceRequest}
UTILITY_DESCRIPTIONS = {
    "get_capabilities": "List tool routes and source configuration. Use diagnose=true for offline qualification and diagnostic metadata.",
    "get_quota": "Show this caller's research allowance and reset times.",
    "run_batch": "Run one to ten independent reads in parallel. Argument validation errors reject the batch before provider reads. Identifiers checked at read time such as trial registry IDs, successes and read failures are returned per call, as are source access restrictions in the public research profile. Authenticated hosted calls with a key reserve research quota once and replay the retained result for up to ten minutes. Transport rate limits still apply.",
    "read_evidence": "Read a bounded range of a retained evidence snapshot using an exact URI returned by the service.",
}
PROTOCOL_MODELS = {
    "tools": NoArguments,
    "resources": NoArguments,
    "prompts": NoArguments,
    "read-resource": ReadResourceRequest,
    "get-prompt": GetPromptRequest,
}


def validate_utility(operation: str, arguments: Any):
    model = {**UTILITY_MODELS, **PROTOCOL_MODELS, "diagnose": DiagnosisRequest}.get(operation)
    if model is None:
        return None
    try:
        return model.model_validate(arguments)
    except ValidationError as exc:
        error = invalid_parameters(exc)
        if operation == "run_batch" and any(field["path"] == "$.calls" for field in error.details):
            error.correction = "Supply one to ten independent research calls in calls."
        raise error from None
