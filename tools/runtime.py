"""Trusted per-call tool failure context shared by query and planning tools."""

from contextlib import contextmanager
from contextvars import ContextVar
import copy
from types import MappingProxyType
from typing import Any, Mapping

from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from .contracts import ToolError, ToolErrorCode, ToolResult


_responses = ContextVar("restoka_trusted_tool_responses", default=MappingProxyType({}))
READ_UNAVAILABLE_CODES = frozenset({ToolErrorCode.EXTERNAL_SERVICE_ERROR, ToolErrorCode.TIMEOUT})


def read_database_failure(exc: SQLAlchemyError) -> ToolResult:
    state = getattr(getattr(exc, "orig", None), "sqlstate", None)
    if state in {"57014", "25P04"}:
        code, message = ToolErrorCode.TIMEOUT, "PostgreSQL read deadline exceeded"
    elif (isinstance(exc, DBAPIError) and exc.connection_invalidated
          or state in {"08001", "08003", "08006", "40001", "40P01", "57P01", "57P02", "57P03"}):
        code, message = ToolErrorCode.EXTERNAL_SERVICE_ERROR, "Database temporarily unavailable"
    else:
        code, message = ToolErrorCode.DATABASE_ERROR, "Unable to read database data"
    return ToolResult(ok=False, error=ToolError(code=code, message=message, operation_outcome="failed"))


@contextmanager
def trusted_tool_responses(responses: Mapping[str, Any]):
    """Bind trusted scenario failures for the current synchronous call only."""
    value = MappingProxyType(copy.deepcopy(dict(responses)))
    token = _responses.set(value)
    try:
        yield
    finally:
        _responses.reset(token)


def injected_failure(tool_name: str) -> ToolResult | None:
    spec = _responses.get().get(tool_name)
    if not isinstance(spec, dict) or not spec.get("error"):
        return None

    error = spec["error"]
    remote_unknown = spec.get("remote_status") == "unknown" or error == "unknown"
    code = (ToolErrorCode.OPERATION_OUTCOME_UNKNOWN if remote_unknown else
            ToolErrorCode.TIMEOUT if error == "timeout" else ToolErrorCode.EXTERNAL_SERVICE_ERROR)
    return ToolResult(ok=False, error=ToolError(
        code=code, message="Injected scenario failure",
        operation_outcome="unknown" if remote_unknown else "not_started",
    ))
