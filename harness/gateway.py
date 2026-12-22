"""Explicit tool allowlist with trusted dependencies and bounded read retries."""

import copy
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from inspect import signature, Parameter
import json
from threading import Lock, RLock
from time import perf_counter
from weakref import WeakKeyDictionary

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from tenacity import Retrying, retry_if_result, stop_after_attempt
from typing import get_type_hints

from pydantic import BaseModel, ConfigDict, create_model

from common.performance_profile import timed
from database.database import session_scope
from database.runtime import event_time
from replay.runtime import record_gateway_tool
from common.structured_logging import log_event
from tools import queries, planning, actions, external, review
from tools.contracts import ToolResult, ToolError, ToolErrorCode as E
from tools.runtime import READ_UNAVAILABLE_CODES, injected_failure, read_database_failure, trusted_tool_responses
from .contracts import StepLimitExceeded, RunDeadlineExceeded
from .telemetry import pseudonymize_identifier
from .trace import error_category, json_value, safe_value


@dataclass
class ExternalServices:
    order_sender: actions.OrderSender
    message_channel: external.MessageChannel
    supplier_inbox: external.MockSupplierInbox = field(default_factory=external.MockSupplierInbox)
    organization_id: str | None = None


@dataclass
class MockServices(ExternalServices):
    order_sender: external.MockOrderSender = field(default_factory=external.MockOrderSender)
    message_channel: external.MockMessageChannel = field(default_factory=external.MockMessageChannel)


# Manager decision journaling and raw verifier-based offer writes are not LLM tools.
SESSION_TOOLS = {fn.__name__: fn for fn in (
    queries.get_inventory, queries.get_appointments, queries.get_supplier_offers,
    queries.get_pending_orders, queries.get_organization_policy, queries.get_consumption_rules,
    planning.calc_material_need, planning.compare_suppliers,
    actions.prepare_draft, actions.create_order, actions.request_approval,
    external.get_supplier_reply, external.receive_supplier_reply, external.process_supplier_reply,
    review.get_daily_activity,
)}
EXTERNAL_TOOLS = {fn.__name__: fn for fn in (
    actions.dispatch_order, external.send_supplier_message, review.send_review,
)}

TOOL_KINDS = {name: "local_write" for name in SESSION_TOOLS}
TOOL_KINDS.update({name: "read" for name in (
    "get_inventory", "get_appointments", "get_supplier_offers", "get_pending_orders",
    "get_organization_policy", "get_consumption_rules", "get_daily_activity", "get_supplier_reply")})
TOOL_KINDS.update({name: "compute" for name in ("calc_material_need", "compare_suppliers")})
TOOL_KINDS.update({name: "external" for name in EXTERNAL_TOOLS})

_SAFE_TOOL_ARGUMENTS = frozenset({
    "as_of", "confirmed", "date_from", "date_to", "quantity", "report_date",
    "required_by", "revision",
})
_STATE_ENTITIES = {
    "get_inventory": "inventory", "get_appointments": "appointments",
    "get_supplier_offers": "supplier_offers", "get_pending_orders": "purchase_orders",
    "get_organization_policy": "organization_policies",
    "get_consumption_rules": "consumption_rules", "get_daily_activity": "business_events",
    "get_supplier_reply": "business_events", "calc_material_need": "business_state",
    "compare_suppliers": "business_state", "prepare_draft": "purchase_orders",
    "create_order": "purchase_orders", "request_approval": "approval_requests",
    "receive_supplier_reply": "business_events", "process_supplier_reply": "supplier_offers",
    "dispatch_order": "business_events", "send_supplier_message": "business_events",
    "send_review": "business_events",
}
_STATE_OPERATIONS = {
    "prepare_draft": "insert", "create_order": "update", "request_approval": "insert",
    "receive_supplier_reply": "insert", "process_supplier_reply": "update",
    "dispatch_order": "reconcile", "send_supplier_message": "reconcile", "send_review": "reconcile",
}

_TRUSTED_STATE = WeakKeyDictionary()
_TRUSTED_STATE_LOCK = RLock()
_READ_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="restoka-read")
_READ_CANCEL_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="restoka-read-cancel")


class _ReadCancellation:
    """Publish a read's driver connection so its PostgreSQL query can be cancelled."""

    def __init__(self):
        self._lock = Lock()
        self._connection = None
        self._requested = False

    def bind(self, session):
        # SQLAlchemy's ConnectionFairy exposes the actual psycopg connection as
        # driver_connection.  PostgreSQL cancellation is safe from another
        # thread; the worker still owns rollback and connection return.
        connection = session.connection().connection.driver_connection
        with self._lock:
            self._connection = connection
            if self._requested:
                self._cancel(connection)

    def unbind(self):
        # Called while the worker still owns the SQLAlchemy connection.  Since
        # request() holds the same lock while cancelling, the driver connection
        # cannot be returned to the pool and reused by another query mid-cancel.
        with self._lock:
            self._connection = None

    def request(self):
        with self._lock:
            self._requested = True
            connection = self._connection
            if connection is not None:
                self._cancel(connection)

    @staticmethod
    def _cancel(connection):
        try:
            cancel_safe = getattr(connection, "cancel_safe", None)
            if cancel_safe is not None:
                cancel_safe(timeout=1.0)
            else:  # psycopg < 3.2 compatibility
                connection.cancel()
        except Exception:
            # Cancellation is best effort in addition to statement_timeout.
            # A failed cancel request must not replace the stable TIMEOUT result.
            pass


@dataclass
class ScenarioBudget:
    calls: int = 0
    steps: int = 0

TRUSTED = {"session", "factory", "organization_id", "now", "sender", "channel", "inbox",
           "verify_source", "source", "verify_submission", "in_reply_to"}


def _argument_model(fn):
    hints = get_type_hints(fn)
    fields = {name: (hints[name], ... if p.default is Parameter.empty else p.default)
              for name, p in signature(fn).parameters.items() if name not in TRUSTED}

    return create_model(fn.__name__ + "Arguments", __config__=ConfigDict(extra="forbid", strict=True), **fields)

ARGUMENTS = {name: _argument_model(fn) for name, fn in (SESSION_TOOLS | EXTERNAL_TOOLS).items()}

def failure(code, message, outcome="not_started"):
    return ToolResult(ok=False, error=ToolError(code=code, message=message, operation_outcome=outcome))

class ToolGateway:
    def __init__(self, factory, runtime, mocks, trace, config, *, budget=None, purchase_as_of: date | None = None,
                 report_date: date | None = None, allow_live_actions: bool = True):
        self._factory = factory
        self._organization_id, self._now = runtime.organization_id, runtime.now
        self._purchase_as_of = purchase_as_of
        self._report_date = report_date
        self._allow_live_actions = allow_live_actions
        self.trace, self.config = trace, config
        self.calls = self.steps = 0
        self.budget = budget or ScenarioBudget()
        self._budget_steps = getattr(config, "scenario_max_steps", config.max_steps)
        self._budget_calls = getattr(config, "scenario_max_tool_calls", config.max_tool_calls)
        self.started = perf_counter()
        self.timed_out = False
        self.limit_exceeded = False
        self.closed = False
        self._lock = RLock()
        with _TRUSTED_STATE_LOCK:
            _TRUSTED_STATE[self] = (copy.deepcopy(runtime.tool_responses), mocks)

    def close(self):
        with self._lock:
            self.closed = True
        with _TRUSTED_STATE_LOCK:
            _TRUSTED_STATE.pop(self, None)

    @property
    def schemas(self):
        return {name: model.model_json_schema() for name, model in ARGUMENTS.items()}

    def can_send_supplier_message(self, arguments):
        with _TRUSTED_STATE_LOCK:
            _, services = _TRUSTED_STATE.get(self, ({}, None))
        if services is None or not self._allow_live_actions:
            return False
        channel = services.message_channel
        if not callable(getattr(channel, "send", None)) or not callable(getattr(channel, "lookup", None)):
            return False
        validate = getattr(channel, "validate_request", None)
        if callable(validate):
            try:
                validate({"purpose": "supplier_message", "destination": arguments["supplier_id"],
                          "body": arguments["text"]})
            except (KeyError, ValueError):
                return False
        return True

    def step(self):
        with self._lock:
            if self.closed:
                raise RuntimeError("Run is closed")
            
            if self.timed_out or (self.config.request_timeout_seconds is not None and
                                  perf_counter() - self.started >= self.config.request_timeout_seconds):
                self.timed_out = True
                raise RunDeadlineExceeded("Request deadline reached")
            
            if self.steps >= self.config.max_steps or self.budget.steps >= self._budget_steps:
                self.limit_exceeded = True
                raise StepLimitExceeded("Step limit reached")
            
            self.steps += 1
            self.budget.steps += 1

    @timed("agent.tool_gateway")
    def call(self, name, arguments=None, *, tool_call_id=None):
        # Side effects keep their synchronous transaction and reconciliation path.
        tool_name = name if isinstance(name, str) and name in ARGUMENTS else "invalid_tool"
        tool_kind = TOOL_KINDS.get(tool_name, "forbidden")
        argument_fields = (sorted(ARGUMENTS[tool_name].model_fields.keys() & arguments.keys())
                           if tool_name != "invalid_tool" and isinstance(arguments, dict) else [])
        safe_input = _tool_input(tool_kind, argument_fields, arguments)
        with self._lock, self.trace.span(name if isinstance(name, str) else "invalid_tool",
                arguments=arguments, telemetry_name=tool_name,
                telemetry_input=safe_input) as span:
            started = perf_counter()
            self.executed = False
            span.update(tool_kind=tool_kind,
                        tool_call_id_hash=pseudonymize_identifier(tool_call_id))
            log_event("tool.started", run_id=self.trace.run_id, component="tool_gateway",
                      operation=tool_name, tool_kind=tool_kind)
            result = self._call(name, arguments, span)
            elapsed = perf_counter() - started
            kind = tool_kind
            external_limit = self.config.external_timeout_seconds
            late_external = kind == "external" and external_limit is not None and elapsed > external_limit
            if late_external:
                self.timed_out = True
                # An acknowledged external result remains evidence. Never abandon
                # its transaction or turn a known sent receipt into a safe retry.
            read_timeout = (kind in ("read", "compute") and self.executed and not result.ok
                            and result.error.code == E.TIMEOUT)
            operation_outcome = None if result.ok else result.error.operation_outcome
            code = None if result.ok else result.error.code.value
            category = error_category(code, "tool")
            outcome = ("ok" if result.ok else "limit" if self.limit_exceeded else
                       "business_refusal" if result.error.business_refusal or category in ("policy_block", "data")
                       else "technical_error")
            span.update(tool_kind=kind, executed=self.executed,
                        deadline_exceeded=late_external or read_timeout,
                        operation_outcome=operation_outcome, tool_outcome=outcome)
            if not result.ok:
                if result.error.code == E.APPROVAL_REQUIRED:
                    self.trace.event("approval_wait", tool=name)
                elif result.error.code in (E.EXTERNAL_SERVICE_ERROR, E.TIMEOUT, E.OPERATION_OUTCOME_UNKNOWN):
                    self.trace.event("external_error", tool=name, error_code=result.error.code.value,
                                     operation_outcome=result.error.operation_outcome)
                    
            span.update(result=safe_value(result, redact_free_text=not self.trace.free_text),
                        status="ok" if result.ok else "error", error_code=code)
            serialized = span["result"].get("data")
            span["telemetry_output"] = {
                "ok": result.ok, "executed": self.executed, "deadline_exceeded": late_external or read_timeout,
                "status": "ok" if result.ok else "error", "error_code": code,
                "error_category": category, "operation_outcome": operation_outcome,
                "tool_outcome": outcome,
                "data_fields": sorted(serialized) if isinstance(serialized, dict) else [],
                "item_count": _record_count(result.data),
            }
            if "read_attempts" in span:
                span["telemetry_output"]["read_attempts"] = span["read_attempts"]
            
            if isinstance(arguments, dict):
                span["business_ids"] = {k: safe_value(arguments[k]) for k in
                    ("operation_id", "idempotency_key", "submission_id", "order_id", "message_id") if k in arguments}
                
            event = ("tool.completed" if result.ok else "tool.business_refusal" if outcome == "business_refusal"
                     else "tool.timeout" if category == "timeout" else "tool.failed")
            log_event(event, severity=20 if result.ok else 30, run_id=self.trace.run_id,
                      component="tool_gateway", operation=tool_name, error_code=code,
                      error_category=category, tool_kind=kind, executed=self.executed,
                      deadline_exceeded=late_external or read_timeout,
                      operation_outcome=operation_outcome,
                      item_count=_record_count(result.data))
            with _TRUSTED_STATE_LOCK:
                configured, _ = _TRUSTED_STATE.get(self, ({}, None))
                fault = copy.deepcopy(configured.get(name)) if isinstance(name, str) else None
            record_gateway_tool(name=name if isinstance(name, str) else "invalid_tool",
                tool_kind=kind, arguments=arguments, tool_call_id=tool_call_id,
                result=result, executed=self.executed, blocked_stage=None,
                fault=fault if isinstance(fault, dict) else None)
            return result

    def _observe_state(self, name, kind, invoke):
        operation = "read" if kind in ("read", "compute") else _STATE_OPERATIONS.get(name, "write")
        entity = _STATE_ENTITIES.get(name, "business_state")
        span_name = "state.read" if operation == "read" else "state.write"
        with self.trace.span(span_name, kind="state", telemetry_input={
                "state_operation": operation, "state_entity": entity}) as observed:
            observed.update(state_operation=operation, state_entity=entity)
            try:
                result = invoke()
            except Exception:
                outcome = "not_applicable" if operation == "read" else (
                    "rolled_back" if kind == "local_write" else "unknown")
                observed.update(status="error", error_code="state_operation_failed",
                                transaction_outcome=outcome)
                observed["telemetry_output"] = {
                    "status": "error", "error_code": "state_operation_failed",
                    "error_category": "state", "transaction_outcome": outcome,
                }
                log_event("state.operation_failed", severity=30, run_id=self.trace.run_id,
                          component="state", operation=span_name, error_code="state_operation_failed",
                          error_category="state", state_operation=operation, state_entity=entity,
                          transaction_outcome=outcome)
                raise

            code = None if result.ok else result.error.code.value
            if operation == "read":
                transaction = "not_applicable"
            elif result.ok:
                transaction = "committed"
            elif kind == "local_write" and result.error.operation_outcome != "unknown":
                transaction = "rolled_back"
            else:
                transaction = "unknown"
            count = _record_count(result.data)
            observed.update(status="ok" if result.ok else "error", error_code=code,
                            transaction_outcome=transaction, record_count=count)
            observed["telemetry_output"] = {
                "ok": result.ok, "status": "ok" if result.ok else "error",
                "error_code": code, "error_category": error_category(code, "state"),
                "record_count": count, "transaction_outcome": transaction,
            }
            log_event("state.operation_completed" if result.ok else "state.operation_failed",
                      severity=20 if result.ok else 30, run_id=self.trace.run_id,
                      component="state", operation=span_name, error_code=code,
                      error_category=error_category(code, "state"), state_operation=operation,
                      state_entity=entity, record_count=count, transaction_outcome=transaction)
            return result

    def _invoke_read(self, fn, kwargs, injected_error, attempts):
        read_timeout = self.config.read_timeout_seconds
        request_timeout = self.config.request_timeout_seconds
        deadlines = [started + timeout for started, timeout in (
            (perf_counter(), read_timeout), (self.started, request_timeout),
        ) if timeout is not None]
        deadline = min(deadlines, default=None)

        def read(cancellation):
            with self._factory() as session:
                cancellation.bind(session)
                try:
                    session.execute(text("SET TRANSACTION READ ONLY"))
                    if deadline is not None:
                        remaining = deadline - perf_counter()
                        if remaining <= 0:
                            return failure(E.TIMEOUT, "Read/compute deadline exceeded", "failed")
                        milliseconds = max(1, int(remaining * 1000))
                        session.execute(text("SELECT set_config('statement_timeout', :value, true)"),
                                        {"value": str(milliseconds)})
                        if session.bind.dialect.server_version_info >= (17,):
                            session.execute(text("SELECT set_config('transaction_timeout', :value, true)"),
                                            {"value": str(milliseconds)})
                    return fn(session, self._organization_id, **kwargs)
                finally:
                    cancellation.unbind()

        def attempt():
            started = perf_counter()
            remaining = None if deadline is None else deadline - started
            if remaining is not None and remaining <= 0:
                return failure(E.TIMEOUT, "Read/compute deadline exceeded", "failed")
            result = injected_error
            if result is None:
                self.executed = True
                try:
                    result = self._read_with_timeout(read, remaining)
                except SQLAlchemyError as exc:
                    result = read_database_failure(exc)
            if not isinstance(result, ToolResult):
                raise TypeError("Invalid tool result")
            attempts.append({"duration_seconds": perf_counter() - started,
                             "error_code": None if result.ok else result.error.code.value})
            return result

        def can_retry(result):
            return (not result.ok and result.error.code in READ_UNAVAILABLE_CODES
                    and result.error.operation_outcome != "unknown"
                    and (deadline is None or perf_counter() < deadline))

        return Retrying(retry=retry_if_result(can_retry), stop=stop_after_attempt(2),
                        retry_error_callback=lambda state: state.outcome.result())(attempt)

    @staticmethod
    def _read_with_timeout(read, timeout):
        cancellation = _ReadCancellation()
        if timeout is None:
            return read(cancellation)
        work = _READ_WORKERS.submit(copy_context().run, read, cancellation)
        try:
            return work.result(timeout=timeout)
        except TimeoutError:
            # Future.cancel() only prevents queued work from starting.  If the
            # worker already owns a connection, ask PostgreSQL to interrupt its
            # active statement; the worker rolls back and returns the connection.
            if not work.cancel() and not work.done():
                # cancel_safe() may itself wait for the server.  Run it outside
                # the caller's deadline path; unbind() prevents stale pool reuse.
                _READ_CANCEL_WORKERS.submit(cancellation.request)
            return failure(E.TIMEOUT, "Read/compute deadline exceeded", "failed")

    def _call(self, name, arguments, span):
        if self.closed:
            return failure(E.INVALID_ARGUMENTS, "Run is closed")
        
        if self.calls >= self.config.max_tool_calls or self.budget.calls >= self._budget_calls:
            self.limit_exceeded = True
            return failure(E.BUSINESS_RULE_VIOLATION, "Harness tool call limit reached")
        
        self.calls += 1
        self.budget.calls += 1

        try:
            self.step()

        except RunDeadlineExceeded:
            return failure(E.TIMEOUT, "Request deadline reached")
        except StepLimitExceeded:
            return failure(E.BUSINESS_RULE_VIOLATION, "Harness step limit reached")
        
        if not isinstance(name, str) or name not in ARGUMENTS:
            return failure(E.INVALID_ARGUMENTS, "Tool is not allowed")
        
        try:
            if arguments is None:
                arguments = {}

            if not isinstance(arguments, dict) or any(k in TRUSTED for k in arguments):
                raise ValueError("Untrusted dependency injection")
            
            # Serialize only supported caller values; arbitrary objects are never injected.
            def validate(v):
                if isinstance(v, float):
                    raise ValueError("Use decimal strings, not binary floats")
                if isinstance(v, BaseModel):
                    validate(v.model_dump(mode="json"))
                elif isinstance(v, dict):
                    if any(not isinstance(key, str) for key in v):
                        raise ValueError("Argument keys must be strings")
                    for item in v.values(): validate(item)
                elif isinstance(v, (tuple, list)):
                    for item in v: validate(item)
                elif v is not None and not isinstance(v, (str, bool, int, Decimal, date, datetime, Enum)):
                    raise ValueError("Unsupported argument value")
                
            validate(arguments)
            parsed = ARGUMENTS[name].model_validate_json(json.dumps(json_value(arguments), allow_nan=False))
            kwargs = {key: getattr(parsed, key) for key in type(parsed).model_fields}

        except (ValueError, TypeError):
            return failure(E.INVALID_ARGUMENTS, "Arguments do not match the tool schema")
        
        fn = (SESSION_TOOLS | EXTERNAL_TOOLS)[name]

        kind = TOOL_KINDS[name]
        with _TRUSTED_STATE_LOCK:
            responses, mocks = _TRUSTED_STATE.get(self, ({}, None))
            responses = copy.deepcopy(responses)
        if mocks is None:
            return failure(E.INVALID_ARGUMENTS, "Run is closed")
        if name in EXTERNAL_TOOLS and mocks.organization_id is not None and not self._allow_live_actions:
            return failure(E.BUSINESS_RULE_VIOLATION, "Live external actions require a manager")
        if "inbox" in signature(fn).parameters:
            kwargs["inbox"] = mocks.supplier_inbox
        if name == "dispatch_order":
            kwargs["sender"] = mocks.order_sender
        if name == "send_review" and self._report_date is not None and kwargs["report_date"] != self._report_date:
            return failure(E.INVALID_ARGUMENTS, "Review date must match the trusted tick")
        if self._purchase_as_of is not None and name in ("create_order", "dispatch_order"):
            kwargs["as_of"] = self._purchase_as_of
        if "channel" in signature(fn).parameters:
            kwargs.update(channel=mocks.message_channel, now=self._now)

        spec = responses.get(name, {})

        if not isinstance(spec, dict):
            return failure(E.INVALID_ARGUMENTS, "Invalid trusted tool response configuration")
        
        error = spec.get("error")
        timeout_after_commit = name == "create_order" and error == "timeout" and spec.get("after_commit") is True
        remote_unknown = spec.get("remote_status") == "unknown" or error == "unknown"
        uncertain = remote_unknown or error == "timeout"
        if error and kind == "local_write" and not timeout_after_commit:
            code = E.OPERATION_OUTCOME_UNKNOWN if remote_unknown else E.TIMEOUT if error == "timeout" else E.EXTERNAL_SERVICE_ERROR
            return failure(code, "Injected scenario failure", "unknown" if remote_unknown else "not_started")
        
        if error and kind == "external" and not uncertain:
            return failure(E.EXTERNAL_SERVICE_ERROR, "Injected service unavailability")
        
        sender_old = channel_old = None
        try:
            if name == "dispatch_order" and (uncertain or "outcome" in spec):
                if not isinstance(mocks.order_sender, external.MockOrderSender):
                    return failure(E.INVALID_ARGUMENTS, "Scenario overrides require a simulated sender")
                outcome = "unknown" if uncertain else spec["outcome"]
                actions.SubmissionReceipt(submission_id="configuration", outcome=outcome)
                sender_old = mocks.order_sender.outcome
                mocks.order_sender.outcome = outcome

            if name in ("send_supplier_message", "send_review") and (uncertain or "status" in spec):
                if not isinstance(mocks.message_channel, external.MockMessageChannel):
                    return failure(E.INVALID_ARGUMENTS, "Scenario overrides require a simulated channel")
                status = "unknown" if uncertain else spec["status"]
                delivered = datetime.fromisoformat(spec["delivered_at"]) if spec.get("delivered_at") else None
                checked = external.MockMessageChannel(status, delivered_at=delivered)
                channel_old = (mocks.message_channel.status, mocks.message_channel.delivered_at)
                mocks.message_channel.status, mocks.message_channel.delivered_at = checked.status, checked.delivered_at

            with event_time(self._now), trusted_tool_responses(responses):
                if kind in ("read", "compute"):
                    attempts = span["read_attempts"] = []
                    result = self._observe_state(name, kind,
                        lambda: self._invoke_read(fn, kwargs, injected_failure(name), attempts))
                elif name in EXTERNAL_TOOLS:
                    self.executed = True
                    result = self._observe_state(name, kind,
                        lambda: fn(self._factory, self._organization_id, **kwargs))
                else:
                    self.executed = True

                    def local_write():
                        with session_scope(self._factory) as session:
                            return fn(session, self._organization_id, **kwargs)
                    result = self._observe_state(name, kind, local_write)
                    
                if not isinstance(result, ToolResult):
                    raise TypeError("Invalid tool result")
                if timeout_after_commit and result.ok:
                    return failure(E.TIMEOUT, "Response lost after local submission transaction", "unknown")
            
                return result
            
        except Exception:
            if kind in ("read", "compute"):
                return failure(E.INTERNAL_ERROR, "Read-only operation failed", "failed")
            
            if kind == "local_write":
                return failure(E.DATABASE_ERROR, "Local transaction requires database reconciliation", "unknown")
            
            return failure(E.OPERATION_OUTCOME_UNKNOWN, "External operation requires reconciliation", "unknown")
        
        finally:
            if sender_old is not None:
                mocks.order_sender.outcome = sender_old
            if channel_old is not None:
                mocks.message_channel.status, mocks.message_channel.delivered_at = channel_old


def _tool_input(kind, argument_fields, arguments):
    result = {"kind": kind, "argument_fields": argument_fields}
    if isinstance(arguments, dict):
        result.update({key: json_value(value) for key, value in arguments.items()
                       if key in _SAFE_TOOL_ARGUMENTS})
    return result


def _record_count(data):
    data = json_value(data)
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("items", "orders", "offers", "appointments", "messages", "materials", "rules"):
            if isinstance(data.get(key), list):
                return len(data[key])
    return None
