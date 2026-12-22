"""Minimal safe JSON logging correlated with the active OpenTelemetry span."""

from datetime import datetime, timezone
from enum import Enum
import json
import logging
import os
from pathlib import Path
import re
from threading import Lock

from opentelemetry.trace import format_span_id, format_trace_id, get_current_span


_LOGGER = logging.getLogger("restoka.structured")
_LOGGER.setLevel(logging.INFO)
_LOGGER.addHandler(logging.NullHandler())
_LOGGER.propagate = False
_LOCK = Lock()
_FILE_HANDLER: logging.Handler | None = None
_FILE_PATH: str | None = None
_SAFE_FIELDS = frozenset({
    "tool_kind", "executed", "deadline_exceeded", "operation_outcome",
    "state_operation", "state_entity", "record_count", "affected_count",
    "transaction_outcome", "duplicate", "replayed", "process_status",
    "technical_status", "item_count", "step_id",
})
_SAFE_TEXT = re.compile(r"[A-Za-z0-9_.:/-]{1,100}")


def log_event(event, *, severity=logging.INFO, run_id=None, component=None, operation=None,
              error_code=None, error_category=None, **fields):
    """Emit one JSON object; arbitrary messages, exceptions and payloads are rejected."""
    _configure_file_handler()
    context = get_current_span().get_span_context()
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "severity": logging.getLevelName(severity),
        "event": _safe_text(event),
        "trace_id": format_trace_id(context.trace_id) if context.is_valid else None,
        "span_id": format_span_id(context.span_id) if context.is_valid else None,
        "run_id": _safe_text(run_id),
        "component": _safe_text(component),
        "operation": _safe_text(operation),
        "error_code": _safe_text(_enum_value(error_code)),
        "error_category": _safe_text(error_category),
    }
    for key, value in fields.items():
        if key in _SAFE_FIELDS:
            safe = _safe_scalar(value)
            if safe is not None:
                record[key] = safe
    _LOGGER.log(severity, json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def _configure_file_handler():
    global _FILE_HANDLER, _FILE_PATH
    output = os.environ.get("RESTOKA_LOG_OUTPUT")
    path = str(Path(output).resolve()) if output else None
    with _LOCK:
        if path == _FILE_PATH:
            return
        if _FILE_HANDLER is not None:
            _LOGGER.removeHandler(_FILE_HANDLER)
            _FILE_HANDLER.close()
            _FILE_HANDLER = None
            _FILE_PATH = None
        if path is None:
            return
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        handler = logging.StreamHandler(os.fdopen(fd, "a", encoding="utf-8"))
        handler.setFormatter(logging.Formatter("%(message)s"))
        _LOGGER.addHandler(handler)
        _FILE_HANDLER = handler
        _FILE_PATH = path


def _safe_text(value):
    value = _enum_value(value)
    return value if isinstance(value, str) and _SAFE_TEXT.fullmatch(value) else None


def _safe_scalar(value):
    value = _enum_value(value)
    if type(value) in (bool, int, float):
        return value
    return _safe_text(value)


def _enum_value(value):
    return value.value if isinstance(value, Enum) else value
