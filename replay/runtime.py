"""Per-run recording/replay sessions and conservative semantic comparison."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from decimal import Decimal
import json
from pathlib import Path
import subprocess
from typing import Any

from tools.contracts import ToolResult
from .contracts import (
    ExpectedOutcome, ModelConfiguration, ModelInteraction, ReplayBundle, ScenarioPayload,
    SourceMetadata, ToolInteraction, canonical_json, content_hash, write_bundle_atomic,
)
from .errors import ReplayAbort


_ACTIVE: ContextVar[tuple[object, str] | None] = ContextVar("restoka_replay_session", default=None)
_IDENTIFIER_FIELDS = frozenset({
    "id", "order_id", "approval_id", "submission_id", "request_id", "message_id",
    "tool_call_id",
})
_TECHNICAL_STATE_FIELDS = frozenset({"created_at", "updated_at"})


def active_session():
    value = _ACTIVE.get()
    return value[0] if value is not None else None


def active_event_id() -> str | None:
    value = _ACTIVE.get()
    return value[1] if value is not None else None


@contextmanager
def bind_session(session, event_id: str):
    token = _ACTIVE.set((session, event_id))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def _git_commit(root: Path) -> str | None:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root,
                            capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def _json_value(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return _json_value(value.model_dump(mode="json"))
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _first_difference(expected: Any, actual: Any, path: str = "$") -> str | None:
    if type(expected) is not type(actual):
        return path
    if isinstance(expected, dict):
        if expected.keys() != actual.keys():
            missing = sorted(expected.keys() - actual.keys())
            extra = sorted(actual.keys() - expected.keys())
            name = (missing or extra or [""])[0]
            return f"{path}.{name}"
        for key in expected:
            if (difference := _first_difference(expected[key], actual[key], f"{path}.{key}")) is not None:
                return difference
        return None
    if isinstance(expected, list):
        if len(expected) != len(actual):
            return f"{path}.length"
        for index, (left, right) in enumerate(zip(expected, actual)):
            if (difference := _first_difference(left, right, f"{path}[{index}]")) is not None:
                return difference
        return None
    return None if expected == actual else path


class RecordingSession:
    """Own one replay.json and update it atomically at every completed boundary."""

    def __init__(self, path: Path, *, run_id: str, scenario: ScenarioPayload,
                 run_config: dict[str, Any], runner, prompt_blocks: dict[str, str],
                 fixture_sha256: str):
        self.path = path
        self._owned = False
        self.trace_ids: dict[str, str] = {}
        self.interactions: list[ModelInteraction | ToolInteraction] = []
        root = Path(__file__).resolve().parents[1]
        generation = copy.deepcopy(run_config.get("generation_parameters") or {})
        generation["context_projection"] = runner.context_projection
        generation["tool_projection"] = runner.tool_projection
        generation["review_projection"] = runner.effective_review_projection
        if response_format := getattr(runner.client, "response_format", None):
            generation["response_format"] = copy.deepcopy(response_format)
        budget = asdict(runner.context_budget)
        self.bundle = ReplayBundle(
            status="incomplete", synthetic=True,
            source=SourceMetadata(
                run_id=run_id, git_commit=_git_commit(root), scenario_id=scenario.scenario_id,
                scenario_sha256=content_hash(scenario.model_dump(mode="json")),
                fixture_sha256=fixture_sha256,
            ),
            run_config=copy.deepcopy(run_config), scenario=scenario,
            model=ModelConfiguration(
                model=runner.model, model_version=runner.model_version,
                prompt_version=runner.prompt_version, prompt_blocks=copy.deepcopy(prompt_blocks),
                temperature=runner.temperature, max_rounds=runner.max_rounds,
                context_budget=budget, generation_parameters=generation,
                input_price_per_million=(str(runner.input_price_per_million)
                                         if runner.input_price_per_million is not None else None),
                output_price_per_million=(str(runner.output_price_per_million)
                                          if runner.output_price_per_million is not None else None),
            ),
            interactions=[], expected=None,
        )
        self._write()

    def _write(self):
        self.bundle = self.bundle.model_copy(update={
            "source": self.bundle.source.model_copy(update={"trace_ids": dict(self.trace_ids)}),
            "interactions": list(self.interactions),
        })
        write_bundle_atomic(self.path, self.bundle, allow_owned_update=self._owned)
        self._owned = True

    def record_trace(self, event_id: str, trace_id: str):
        self.trace_ids[event_id] = trace_id
        self._write()

    def record_model(self, request: dict[str, Any], *, response=None, error=None):
        event_id = active_event_id()
        if not event_id:
            raise RuntimeError("Model recording has no active event")
        if error is not None:
            from llm.clients import ModelTimeoutError
            error_type = "model_timeout" if isinstance(error, ModelTimeoutError) else "model_error"
            entry = ModelInteraction(sequence=len(self.interactions), event_id=event_id,
                request=_json_value(request), request_sha256=content_hash(_json_value(request)),
                outcome="error", error_type=error_type)
        else:
            entry = ModelInteraction(sequence=len(self.interactions), event_id=event_id,
                request=_json_value(request), request_sha256=content_hash(_json_value(request)),
                outcome="response", response=_json_value(response))
        self.interactions.append(entry)
        self._write()

    def record_tool(self, *, name: str, tool_kind: str, arguments: Any,
                    tool_call_id: str | None, result: ToolResult, executed: bool,
                    blocked_stage: str | None = None, fault: dict[str, Any] | None = None):
        event_id = active_event_id()
        if not event_id:
            return
        serialized = result.model_dump(mode="json")
        error = serialized.get("error") or {}
        arguments = _json_value(arguments)
        self.interactions.append(ToolInteraction(
            sequence=len(self.interactions), event_id=event_id, name=name,
            tool_kind=tool_kind, arguments=arguments, arguments_sha256=content_hash(arguments),
            tool_call_id=tool_call_id, result=serialized, executed=executed,
            blocked_stage=blocked_stage, error_code=error.get("code"),
            operation_outcome=error.get("operation_outcome"), fault=_json_value(fault),
        ))
        self._write()

    def finalize(self, *, final_result: dict[str, Any], event_results: list[dict[str, Any]],
                 business_state: dict[str, Any] | None, changes: dict[str, Any] | None):
        expected = ExpectedOutcome(final_result=_json_value(final_result),
            event_results=_json_value(event_results), business_state=_json_value(business_state),
            changes=_json_value(changes))
        self.bundle = self.bundle.model_copy(update={"status": "complete", "expected": expected})
        self._write()


def record_gateway_tool(**kwargs):
    session = active_session()
    if session is not None and hasattr(session, "record_tool"):
        session.record_tool(**kwargs)
    elif session is not None and hasattr(session, "compare_tool"):
        session.compare_tool(**kwargs)


class ReplayExecutionSession:
    """Consume one ordered source interaction stream and build safe divergence evidence."""

    def __init__(self, bundle: ReplayBundle, bundle_sha256: str):
        self.bundle = bundle
        self.bundle_sha256 = bundle_sha256
        self.cursor = 0
        self.id_map: dict[str, str] = {}  # source -> replay
        self.divergences: list[dict[str, Any]] = []
        self.replay_trace_ids: dict[str, str] = {}
        self.actual_outcome: dict[str, Any] | None = None

    def _abort(self, category: str, message: str, *, expected=None, actual=None):
        divergence = {"sequence": self.cursor, "category": category, "message": message}
        if expected is not None:
            divergence["expected_sha256"] = content_hash(_json_value(expected))
        if actual is not None:
            divergence["actual_sha256"] = content_hash(_json_value(actual))
        if expected is not None and actual is not None:
            divergence["field_path"] = _first_difference(_json_value(expected), _json_value(actual))
        self.divergences.append(divergence)
        raise ReplayAbort(category, message)

    def _next(self, expected_type: str):
        if self.cursor >= len(self.bundle.interactions):
            self._abort("recording_exhausted", "Recorded interactions were exhausted")
        interaction = self.bundle.interactions[self.cursor]
        if interaction.type != expected_type:
            self._abort("interaction_sequence_mismatch",
                        f"Expected {interaction.type} interaction, observed {expected_type}")
        if interaction.event_id != active_event_id():
            self._abort("event_sequence_mismatch", "Interaction belongs to another scenario event")
        return interaction

    def _to_source_ids(self, value: Any) -> Any:
        reverse = {replay: source for source, replay in self.id_map.items()}

        def normalize(item, key=None):
            if isinstance(item, dict):
                return {name: normalize(value, name) for name, value in item.items()}
            if isinstance(item, list):
                return [normalize(value, key) for value in item]
            if isinstance(item, str):
                if key in _IDENTIFIER_FIELDS and item in reverse:
                    return reverse[item]
                if key in ("content", "arguments"):
                    try:
                        decoded = json.loads(item)
                    except (TypeError, ValueError):
                        return item
                    return json.dumps(normalize(decoded), ensure_ascii=False, separators=(",", ":"))
            return item
        return normalize(_json_value(value))

    def _to_replay_ids(self, value: Any) -> Any:
        def translate(item, key=None):
            if isinstance(item, dict):
                result = {name: translate(value, name) for name, value in item.items()}
                if key == "function" and isinstance(result.get("arguments"), str):
                    try:
                        decoded = json.loads(result["arguments"])
                        result["arguments"] = json.dumps(translate(decoded), ensure_ascii=False,
                                                         separators=(",", ":"))
                    except (TypeError, ValueError):
                        pass
                return result
            if isinstance(item, list):
                return [translate(value, key) for value in item]
            if isinstance(item, str) and key in _IDENTIFIER_FIELDS:
                return self.id_map.get(item, item)
            if isinstance(item, str) and key == "content":
                try:
                    decoded = json.loads(item)
                except (TypeError, ValueError):
                    return item
                return json.dumps(translate(decoded), ensure_ascii=False, separators=(",", ":"))
            return item
        return translate(copy.deepcopy(value))

    def replay_model(self, request: dict[str, Any]):
        expected = self._next("model")
        normalized = self._to_source_ids(request)
        normalized_expected = self._to_source_ids(expected.request)
        if normalized != normalized_expected:
            self._abort("model_request_mismatch", "Current model request differs from the recording",
                        expected=normalized_expected, actual=normalized)
        self.cursor += 1
        if expected.outcome == "error":
            return expected.error_type, None
        response = self._to_replay_ids(expected.response)
        response["_restoka_replay"] = True
        return "response", response

    def _learn_generated_ids(self, expected: ToolInteraction, actual_result: dict[str, Any]):
        if expected.name != "prepare_draft" or not expected.result.get("ok") or not actual_result.get("ok"):
            return
        source = expected.result.get("data")
        actual = actual_result.get("data")
        if not isinstance(source, dict) or not isinstance(actual, dict):
            return
        anchors = ("operation_id", "idempotency_key")
        if not any(source.get(key) and source.get(key) == actual.get(key) for key in anchors):
            return
        if isinstance(source.get("id"), str) and isinstance(actual.get("id"), str):
            self.id_map[source["id"]] = actual["id"]

    def compare_tool(self, *, name: str, tool_kind: str, arguments: Any,
                     tool_call_id: str | None, result: ToolResult, executed: bool,
                     blocked_stage: str | None = None, fault: dict[str, Any] | None = None):
        expected = self._next("tool")
        actual_result = result.model_dump(mode="json")
        self._learn_generated_ids(expected, actual_result)
        actual = {
            "name": name, "tool_kind": tool_kind,
            "arguments": self._to_source_ids(arguments),
            "tool_call_id": self._to_source_ids({"tool_call_id": tool_call_id})["tool_call_id"],
            "result": self._to_source_ids(actual_result), "executed": executed,
            "blocked_stage": blocked_stage, "fault": _json_value(fault),
        }
        source = {
            "name": expected.name, "tool_kind": expected.tool_kind,
            "arguments": expected.arguments, "tool_call_id": expected.tool_call_id,
            "result": expected.result, "executed": expected.executed,
            "blocked_stage": expected.blocked_stage, "fault": expected.fault,
        }
        if actual != source:
            self._abort("tool_result_mismatch", "Tool execution differs from the recording",
                        expected=source, actual=actual)
        self.cursor += 1

    def record_trace(self, event_id: str, trace_id: str):
        self.replay_trace_ids[event_id] = trace_id

    def set_actual_outcome(self, *, final_result, event_results, business_state, changes):
        self.actual_outcome = {
            "final_result": _json_value(final_result), "event_results": _json_value(event_results),
            "business_state": _json_value(business_state), "changes": _json_value(changes),
        }

    def source_trace_id(self, event_id: str) -> str | None:
        return self.bundle.source.trace_ids.get(event_id)

    def telemetry_metadata(self, event_id: str) -> dict[str, Any]:
        return {
            "replay_is_replay": True, "replay_mode": "execution",
            "replay_source_trace_id": self.source_trace_id(event_id),
            "replay_bundle_sha256": self.bundle_sha256, "replay_llm_source": "recorded",
        }

    def _normalize_state(self, value: Any) -> Any:
        value = self._to_source_ids(value)
        if isinstance(value, dict):
            normalized = {key: self._normalize_state(item) for key, item in value.items()
                          if key not in _TECHNICAL_STATE_FIELDS}
            events = normalized.get("business_events")
            if isinstance(events, dict) and isinstance(events.get("rows"), list):
                semantic_rows = [{key: item for key, item in row.items() if key != "id"}
                                 if isinstance(row, dict) else row for row in events["rows"]]
                events["rows"] = sorted(semantic_rows, key=canonical_json)
            return normalized
        if isinstance(value, list):
            return [self._normalize_state(item) for item in value]
        return value

    def finish(self, record: dict[str, Any], current_git_commit: str | None) -> dict[str, Any]:
        if self.cursor != len(self.bundle.interactions):
            self.divergences.append({
                "sequence": self.cursor, "category": "unused_recorded_interactions",
                "message": "Replay completed before all recorded interactions were consumed",
            })
        expected = self.bundle.expected
        actual = self.actual_outcome or {
            "final_result": record.get("result"),
            "event_results": [step.get("result") for step in record.get("step_results", [])],
            "business_state": record.get("database_state"), "changes": record.get("changes"),
        }
        if expected is not None and not self.divergences:
            comparisons = {
                "final_result": self._normalize_state(actual["final_result"]) ==
                                self._normalize_state(expected.final_result),
                "event_results": self._normalize_state(actual["event_results"]) ==
                                 self._normalize_state(expected.event_results),
                "business_state": self._normalize_state(actual["business_state"]) ==
                                  self._normalize_state(expected.business_state),
                "changes": self._normalize_state(actual["changes"]) ==
                           self._normalize_state(expected.changes),
            }
            failed = next((name for name, ok in comparisons.items() if not ok), None)
            if failed:
                expected_value = getattr(expected, failed)
                actual_value = actual[failed]
                self.divergences.append({"sequence": self.cursor, "category": f"{failed}_mismatch",
                                         "message": f"Replay {failed} differs from source",
                                         "field_path": _first_difference(
                                             self._normalize_state(expected_value),
                                             self._normalize_state(actual_value))})
        else:
            comparisons = {}
        equivalent = not self.divergences
        source_failed = expected is not None and expected.final_result.get("technical_status") != "completed"
        status = ("reproduced_source_failure" if equivalent and source_failed else
                  "equivalent" if equivalent else "diverged")
        return {
            "format": "restoka-replay-report", "format_version": 1,
            "status": status, "equivalent": equivalent,
            "source_run_id": self.bundle.source.run_id,
            "source_trace_ids": self.bundle.source.trace_ids,
            "replay_run_id": record.get("run_id"), "replay_trace_ids": self.replay_trace_ids,
            "source_git_commit": self.bundle.source.git_commit,
            "replay_git_commit": current_git_commit,
            "bundle_validation": "valid", "bundle_sha256": self.bundle_sha256,
            "model_records_total": sum(item.type == "model" for item in self.bundle.interactions),
            "model_records_used": sum(item.type == "model" for item in self.bundle.interactions[:self.cursor]),
            "unused_interactions": len(self.bundle.interactions) - self.cursor,
            "tool_sequence_match": not any(row["category"].startswith(("tool_", "interaction_"))
                                           for row in self.divergences),
            "comparisons": comparisons,
            "first_divergence": self.divergences[0] if self.divergences else None,
            "divergences": self.divergences,
        }
