"""Local JSON traces; telemetry clocks never supply business timestamps."""

from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
from threading import RLock
from time import perf_counter, time_ns
from uuid import uuid4

from opentelemetry.context import Context
from opentelemetry.trace import (NonRecordingSpan, Status, StatusCode, format_span_id,
                                 format_trace_id, get_current_span, set_span_in_context)
from pydantic import BaseModel
from common.structured_logging import log_event

from .telemetry import CENTRAL_ATTRIBUTE_ALLOWLIST, pseudonymize_identifier, restoka_tracer


def json_value(value):
    if isinstance(value, BaseModel):
        return json_value(value.model_dump(mode="json"))
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_value(v) for v in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value

    return "[unsupported object]"


def safe_value(value, *, redact_free_text=True):
    value = json_value(value)
    def clean(v, key=""):
        key = key.lower()
        if any(word in key for word in ("password", "secret", "api_key", "authorization", "database_url", "cookie", "credential")) or key in ("token", "access_token", "user_id", "decided_by", "email", "phone"):
            return "[redacted]"
    
        if redact_free_text and (key in ("text", "body", "content", "message", "reason", "prompt", "response")
                                 or key == "arguments" and isinstance(v, str)) and v is not None:
            raw = json.dumps(v, sort_keys=True, ensure_ascii=False).encode()
            return "[redacted sha256:" + sha256(raw).hexdigest() + "]"
    
        if isinstance(v, dict):
            return {k: clean(item, k) for k, item in v.items()}
    
        if isinstance(v, list):
            return [clean(item, key) for item in v]
    
        if isinstance(v, str):
            v = re.sub(r"(?i)(bearer\s+|sk-)[\w.\-]+", "[redacted]", v)
            v = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[redacted email]", v)
            v = re.sub(r"\w+://[^\s]+", "[redacted URL]", v)
        
        return v
    
    return clean(value)


class TraceCollector:
    def __init__(self, run_id=None, *, scenario_id=None, event_id=None, process_id=None,
                 conversation_id=None, organization_id=None, user_id=None, free_text=False,
                 replay_metadata=None):
        if free_text and not _synthetic_free_text_enabled():
            raise ValueError("trace_free_text requires RESTOKA_ENVIRONMENT=test|synthetic and "
                             "RESTOKA_SYNTHETIC_TRACE_FREE_TEXT=1")
        self.run_id = run_id or uuid4().hex
        self.trace_id = None
        self._root_context = Context()
        self.spans = []
        self.links = dict(scenario_id=scenario_id, event_id=event_id, process_id=process_id, conversation_id=conversation_id)
        self.central_links = {
            "restoka.organization_id_hash": pseudonymize_identifier(organization_id),
            "restoka.user_id_hash": pseudonymize_identifier(user_id),
            "restoka.conversation_id_hash": pseudonymize_identifier(conversation_id),
        }
        self.replay_metadata = dict(replay_metadata or {})
        self.free_text = free_text
        self._lock = RLock()

    @contextmanager
    def span(self, operation, *, arguments=None, kind="tool", telemetry_input=None,
             telemetry_name=None, observed_ns=None, parent_context=None):
        started = perf_counter()
        started_ns, ended_ns = observed_ns if observed_ns is not None else (time_ns(), None)
        parent = get_current_span(parent_context).get_span_context()
        if not parent.is_valid or format_trace_id(parent.trace_id) != self.trace_id:
            parent_context = self._root_context
            parent = get_current_span(parent_context).get_span_context()

        with restoka_tracer().start_as_current_span(telemetry_name or operation, context=parent_context,
                start_time=started_ns, end_on_exit=False, record_exception=False, set_status_on_exception=False) as observed:
            span_context = observed.get_span_context()
            if self.trace_id is None:
                self.trace_id = format_trace_id(span_context.trace_id)
                self._root_context = set_span_in_context(NonRecordingSpan(span_context), Context())
            entry = dict(run_id=self.run_id, trace_id=self.trace_id, span_id=format_span_id(span_context.span_id),
                parent_span_id=format_span_id(parent.span_id) if parent.is_valid else None,
                operation=operation, kind=kind, started_at=_timestamp(started_ns),
                arguments=safe_value(arguments, redact_free_text=not self.free_text),
                result=None, error_code=None, status="running")
            entry.update(self.replay_metadata)
            try:
                yield entry
                if entry["status"] == "running":
                    entry["status"] = "ok"
            except BaseException:
                entry.update(status="error", error_code="unhandled_exception")
                raise
            finally:
                finish_ns = ended_ns if ended_ns is not None else time_ns()
                entry["ended_at"] = _timestamp(finish_ns)
                entry["duration_seconds"] = (max(0, finish_ns - started_ns) / 1e9 if observed_ns is not None
                                             else perf_counter() - started)
                try:
                    _annotate_span(observed, entry, telemetry_input, self.central_links)
                    with self._lock:
                        local = {key: value for key, value in entry.items() if key != "telemetry_output"}
                        local["diagnostic_input"] = _central_payload(telemetry_input)
                        local["diagnostic_output"] = _central_payload(entry.get("telemetry_output"))
                        self.spans.append(safe_value(dict(local, **self.links), redact_free_text=not self.free_text))
                finally:
                    observed.end(end_time=max(started_ns, finish_ns))

    def record_llm(self, *, model, model_version, prompt_version, input_tokens, output_tokens,
                   cost: Decimal | None, duration_seconds, error_code=None, observation=None,
                   cached_input_tokens=None, replayed=False):
        if any(n is not None and (type(n) is not int or n < 0)
               for n in (input_tokens, output_tokens, cached_input_tokens)):
            raise ValueError("Token counts must be nonnegative integers or None")
    
        if not math.isfinite(duration_seconds) or duration_seconds < 0 or cost is not None and (not cost.is_finite() or cost < 0):
            raise ValueError("Invalid duration or cost")
    
        report = observation or {}
        source_usage = (input_tokens, output_tokens, cost) if replayed else (None, None, None)
        with self.span("llm.replay" if replayed else "llm.call",
                       kind="replay_llm" if replayed else "llm",
                       observed_ns=report.get("timestamps_ns"),
                       telemetry_input=report.get("input"), parent_context=report.get("parent_context")) as entry:
            entry.update(model=model, model_version=model_version, prompt_version=prompt_version,
                         input_tokens=0 if replayed else input_tokens,
                         output_tokens=0 if replayed else output_tokens,
                         cached_input_tokens=None if replayed else cached_input_tokens,
                         cost=Decimal(0) if replayed else cost,
                         source_input_tokens=source_usage[0], source_output_tokens=source_usage[1],
                         source_cost=source_usage[2], replay_is_replay=replayed,
                         ttft_seconds=report.get("ttft_seconds"), telemetry_output=report.get("output"),
                         usage_reported=(not replayed and input_tokens is not None and output_tokens is not None),
                         reported_duration_seconds=duration_seconds,
                         error_code=error_code, status="error" if error_code else "ok")
            if context_window := (report.get("input") or {}).get("context_window"):
                entry["context_window"] = _central_payload(context_window)
            if self.free_text and "synthetic_io" in report:
                entry["synthetic_io"] = report["synthetic_io"]

    def event(self, name, **data):
        blocked = name == "tool_call_blocked"
        tool_call_id = data.pop("tool_call_id", None) if blocked else None
        telemetry_input = ({"tool": data.get("tool"), "stage": data.get("stage")}
                           if blocked else None)
        with self.span(name, kind="tool" if blocked else "lifecycle", arguments=data,
                       telemetry_input=telemetry_input) as entry:
            entry["result"] = data
            entry["telemetry_output"] = {key: data[key] for key in (
                "duplicate", "replayed", "action", "process_status", "technical_status", "source",
                "ok", "available", "critical", "step_id", "stage", "ttft_seconds", "context_window",
                "tool", "raw_tool_result_tokens", "projected_tool_result_tokens") if key in data}
            if blocked:
                code = "missing_data" if data.get("stage") == "supplier_comparison_required" else "business_rule_violation"
                entry.update(status="error", error_code=code, tool_kind="blocked", executed=False,
                             deadline_exceeded=False, operation_outcome="not_started",
                             tool_call_id_hash=pseudonymize_identifier(tool_call_id))
                entry["telemetry_output"].update(ok=False, executed=False,
                    deadline_exceeded=False, operation_outcome="not_started",
                    error_code=code, error_category=error_category(code, "tool"))
                log_event("tool.blocked", severity=30, run_id=self.run_id,
                          component="orchestrator", operation=data.get("tool"),
                          error_code=code, error_category=error_category(code, "tool"),
                          tool_kind="blocked", executed=False, deadline_exceeded=False,
                          operation_outcome="not_started")
            elif name in ("recovery", "event_recovery", "local_submission_reconciled"):
                log_event("state.recovery", run_id=self.run_id, component="recovery",
                          operation=name, replayed=data.get("replayed"))

    def save(self, path):
        with self._lock:
            data = dict(format_version=1, run_id=self.run_id, trace_id=self.trace_id, spans=self.spans, **self.links)
            Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))


def _timestamp(value):
    return datetime.fromtimestamp(value / 1e9, timezone.utc).isoformat()


def _annotate_span(span, entry, telemetry_input, central_links=None):
    category = error_category(entry.get("error_code"), entry["kind"])
    observation_type = {"llm": "generation", "tool": "tool"}.get(entry["kind"], "span")
    fields = {
        "restoka.run_id": entry["run_id"], "restoka.span.kind": entry["kind"],
        "restoka.status": entry["status"], "restoka.error_code": entry["error_code"],
        "restoka.error_category": category,
        "langfuse.observation.type": observation_type,
        "gen_ai.request.model": entry.get("model"), "restoka.model_version": entry.get("model_version"),
        "restoka.prompt_version": entry.get("prompt_version"),
        "gen_ai.usage.input_tokens": entry.get("input_tokens"), "gen_ai.usage.output_tokens": entry.get("output_tokens"),
        "gen_ai.usage.cache_read.input_tokens": entry.get("cached_input_tokens"),
        "restoka.usage_reported": entry.get("usage_reported"),
        "restoka.cost_usd": float(entry["cost"]) if entry.get("cost") is not None else None,
        "gen_ai.usage.cost": float(entry["cost"]) if entry.get("cost") is not None else None,
        "restoka.ttft_seconds": entry.get("ttft_seconds"),
        "restoka.duration_seconds": entry.get("reported_duration_seconds", entry["duration_seconds"]),
        "restoka.tool.kind": entry.get("tool_kind"),
        "restoka.tool.outcome": entry.get("tool_outcome"),
        "restoka.tool.executed": entry.get("executed"),
        "restoka.tool.deadline_exceeded": entry.get("deadline_exceeded"),
        "restoka.tool.operation_outcome": entry.get("operation_outcome"),
        "restoka.tool.call_id_hash": entry.get("tool_call_id_hash"),
        "restoka.state.operation": entry.get("state_operation"),
        "restoka.state.entity": entry.get("state_entity"),
        "restoka.state.record_count": entry.get("record_count"),
        "restoka.state.affected_count": entry.get("affected_count"),
        "restoka.state.transaction_outcome": entry.get("transaction_outcome"),
        "restoka.replay.is_replay": entry.get("replay_is_replay"),
        "restoka.replay.mode": entry.get("replay_mode"),
        "restoka.replay.source_trace_id": entry.get("replay_source_trace_id"),
        "restoka.replay.bundle_sha256": entry.get("replay_bundle_sha256"),
        "restoka.replay.status": entry.get("replay_status"),
        "restoka.replay.divergence_kind": entry.get("replay_divergence_kind"),
        "restoka.replay.llm_source": entry.get("replay_llm_source"),
        "restoka.replay.source_input_tokens": entry.get("source_input_tokens"),
        "restoka.replay.source_output_tokens": entry.get("source_output_tokens"),
        "restoka.replay.source_cost_usd": (float(entry["source_cost"])
                                           if entry.get("source_cost") is not None else None),
    }
    fields.update(entry.get("telemetry_metrics") or {})
    fields.update(central_links or {})
    for keys, payload in ((("restoka.input", "langfuse.observation.input"), telemetry_input),
                          (("restoka.output", "langfuse.observation.output"), entry.get("telemetry_output"))):
        if payload is not None:
            encoded = json.dumps(_central_payload(payload), ensure_ascii=False, allow_nan=False)
            fields.update({key: encoded for key in keys})
    span.set_attributes({key: value for key, value in fields.items()
                         if value is not None and key in CENTRAL_ATTRIBUTE_ALLOWLIST})
    span.set_status(Status(StatusCode.OK if entry["status"] in ("ok", "completed") else StatusCode.ERROR))


def error_category(error_code, kind):
    if not error_code:
        return None
    if error_code == "unhandled_exception":
        return "exception"
    if kind == "tool":
        return {
            "invalid_arguments": "validation",
            "approval_required": "policy_block",
            "business_rule_violation": "policy_block",
            "duplicate_operation": "policy_block",
            "timeout": "timeout",
            "operation_outcome_unknown": "unknown_outcome",
            "missing_data": "data",
            "not_found": "data",
        }.get(error_code, "execution")
    return {"llm": "model", "state": "state"}.get(kind, "application")


_CENTRAL_KEYS = frozenset({
    "action", "argument_fields", "attempt", "available", "available_tools", "critical", "data_fields",
    "deadline_exceeded", "duplicate", "event_type", "executed", "finish_reason", "has_text",
    "affected_count", "argument_fields", "confirmed", "date_from", "date_to", "error_category",
    "error_code", "history_limited", "include_history", "item_count", "kind", "messages", "ok",
    "operation_outcome", "tool_outcome", "quantity", "record_count", "report_date", "required_by", "revision", "status",
    "phase", "process_status", "processing_state", "prompt_sha256", "replayed", "role", "runner",
    "source", "stage", "state_changes", "step_id", "steps", "table", "technical_status", "tool_calls",
    "state_entity", "state_operation", "state_table_counts", "state_table_deltas", "tool",
    "transaction_outcome", "ttft_seconds", "verification_retry",
    "provider_http_status", "raw_final_schema_valid", "injected_final_fault", "verification_reason",
    "context_window", "estimated_input_tokens", "raw_estimated_input_tokens", "input_token_reserve",
    "history_tokens", "business_state_tokens", "tool_result_tokens", "raw_tool_result_tokens",
    "projected_tool_result_tokens",
    "history_messages_evicted", "history_turns_evicted", "limit_section",
    "read_attempts", "duration_seconds",
    "organizations", "appointments", "consumption_rules", "inventory", "suppliers", "supplier_offers",
    "organization_policies", "purchase_orders", "business_events", "approval_requests", "conversations",
    "messages", "orders_created", "order_status_changes", "approvals_created", "decisions",
    "offers_changed", "external_observations", "external_completed",
    "external_operations_unfinished", "external_operations_unknown", "approvals_pending",
    "orders_pending_approval",
})


def _central_payload(value):
    """Keep only explicitly safe structured diagnostics, recursively."""
    value = json_value(value)
    if isinstance(value, dict):
        return {key: _central_payload(item) for key, item in value.items() if key in _CENTRAL_KEYS}
    if isinstance(value, list):
        return [_central_payload(item) for item in value]
    if value is None or type(value) in (bool, int, float):
        return value
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,100}", value):
        return value
    return "[redacted]"


def _synthetic_free_text_enabled():
    return (os.environ.get("RESTOKA_ENVIRONMENT", "").lower() in ("test", "synthetic")
            and os.environ.get("RESTOKA_SYNTHETIC_TRACE_FREE_TEXT", "").lower() in (
                "1", "true", "yes", "on"))
