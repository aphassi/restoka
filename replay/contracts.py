"""Versioned, strict JSON contracts for local replay artifacts."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


FORMAT_ID = "restoka-execution-replay"
FORMAT_VERSION = 1


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def content_hash(value: Any) -> str:
    return sha256(canonical_json(value).encode("utf-8")).hexdigest()


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SourceMetadata(StrictModel):
    run_id: str = Field(min_length=1)
    trace_ids: dict[str, str] = Field(default_factory=dict)
    git_commit: str | None = None
    scenario_id: str = Field(min_length=1)
    scenario_sha256: str = Field(min_length=64, max_length=64)
    fixture_sha256: str = Field(min_length=64, max_length=64)


class ScenarioPayload(StrictModel):
    legacy: bool
    scenario_id: str
    fixture: dict[str, Any]
    events: list[dict[str, Any]]
    legacy_input: Any = None


class ModelConfiguration(StrictModel):
    model: str
    model_version: str
    prompt_version: str
    prompt_blocks: dict[str, str]
    temperature: float
    max_rounds: int
    context_budget: dict[str, int]
    generation_parameters: dict[str, Any]
    input_price_per_million: str | None = None
    output_price_per_million: str | None = None


class ModelInteraction(StrictModel):
    sequence: int = Field(ge=0)
    type: Literal["model"] = "model"
    event_id: str
    request: dict[str, Any]
    request_sha256: str = Field(min_length=64, max_length=64)
    outcome: Literal["response", "error"]
    response: dict[str, Any] | None = None
    error_type: Literal["model_timeout", "model_error"] | None = None

    @model_validator(mode="after")
    def validate_outcome(self):
        if self.outcome == "response" and (self.response is None or self.error_type is not None):
            raise ValueError("A model response needs response data and no error type")
        if self.outcome == "error" and (self.error_type is None or self.response is not None):
            raise ValueError("A model error needs a safe error type and no response")
        if content_hash(self.request) != self.request_sha256:
            raise ValueError("Model request hash mismatch")
        return self


class ToolInteraction(StrictModel):
    sequence: int = Field(ge=0)
    type: Literal["tool"] = "tool"
    event_id: str
    name: str
    tool_kind: str
    arguments: Any
    arguments_sha256: str = Field(min_length=64, max_length=64)
    tool_call_id: str | None = None
    result: dict[str, Any]
    executed: bool
    blocked_stage: str | None = None
    error_code: str | None = None
    operation_outcome: str | None = None
    fault: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_arguments(self):
        if content_hash(self.arguments) != self.arguments_sha256:
            raise ValueError("Tool arguments hash mismatch")
        return self


class ExpectedOutcome(StrictModel):
    final_result: dict[str, Any]
    event_results: list[dict[str, Any]]
    business_state: dict[str, Any] | None
    changes: dict[str, Any] | None


class ReplayBundle(StrictModel):
    format: Literal["restoka-execution-replay"] = FORMAT_ID
    format_version: Literal[1] = FORMAT_VERSION
    status: Literal["complete", "incomplete"]
    synthetic: Literal[True] = True
    source: SourceMetadata
    run_config: dict[str, Any]
    scenario: ScenarioPayload
    model: ModelConfiguration
    interactions: list[ModelInteraction | ToolInteraction]
    expected: ExpectedOutcome | None = None
    integrity_sha256: str | None = None

    @model_validator(mode="after")
    def validate_sequence_and_status(self):
        if [item.sequence for item in self.interactions] != list(range(len(self.interactions))):
            raise ValueError("Replay interactions must form one contiguous ordered sequence")
        if self.status == "complete" and self.expected is None:
            raise ValueError("A complete replay bundle needs its expected outcome")
        return self

    def integrity_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude={"integrity_sha256"})

    def calculated_integrity(self) -> str:
        return content_hash(self.integrity_payload())


def load_replay_bundle(path: str | Path, *, require_complete: bool = True) -> ReplayBundle:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        bundle = ReplayBundle.model_validate(raw)
    except Exception as error:
        raise ValueError("corrupted_bundle") from error
    if bundle.integrity_sha256 is None or bundle.integrity_sha256 != bundle.calculated_integrity():
        raise ValueError("corrupted_bundle")
    if require_complete and bundle.status != "complete":
        raise ValueError("incomplete_bundle")
    return bundle


def write_bundle_atomic(path: str | Path, bundle: ReplayBundle, *, allow_owned_update: bool = False) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.parent.chmod(0o700)
    if target.exists() and not allow_owned_update:
        raise FileExistsError(f"Replay artifact already exists: {target}")
    completed = bundle.model_copy(update={"integrity_sha256": bundle.calculated_integrity()})
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(completed.model_dump(mode="json"), output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
        target.chmod(0o600)
    finally:
        if temporary.exists():
            temporary.unlink()
