"""Application entry point for one trusted PostgreSQL-backed agent event."""

import json
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from time import perf_counter
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.engine import Engine

from common.performance_profile import measure, timed
from database.database import make_engine, make_session_factory, session_scope
from database.history import create_conversation, get_conversation
from database.models import APPLICATION_EVENT_TYPE, BusinessEvent, Message, Organization
from database.stock import purchase_stock
from database.runtime import event_time
from harness.contracts import EventRequest, ExecutionLimits, ManagerDecision, RunContext, RunResult, ScenarioEvent
from harness.events import HistoryAccess, apply_external_result, apply_manager_decision, register_supplier_reply
from harness.evidence import StateAccess
from harness.gateway import ExternalServices, MockServices, ToolGateway
from harness.trace import TraceCollector
from llm.runner import LLMRunner
from tools.contracts import ToolErrorCode
from tools.external import MockMessageChannel, MockOrderSender, MockSupplierInbox, reconcile_message


class UserMessage(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    request_id: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("request_id", "text", "conversation_id")
    @classmethod
    def valid_text(cls, value: str | None) -> str | None:
        if value is not None:
            if not value.strip() or "\0" in value:
                raise ValueError("Provide nonblank text without a NUL character")
            value.encode("utf-8")
        return value


class RuntimeIdentity(BaseModel):
    """Set by the server, independently of the incoming message."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    organization_id: str = Field(default="beauty-studio-test", min_length=1, max_length=100)
    user_id: str = Field(default="beauty-studio-manager", min_length=1, max_length=255)
    role: Literal["manager", "staff"] = "manager"


class EventResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    request_id: str
    event_id: str
    conversation_id: str | None
    run_id: str
    trace_id: str
    result: RunResult
    operation_outcome: Literal["unknown"] | None = None
    external_mode: Literal["simulated", "mail"] = "simulated"
    replayed: bool = False


class RequestConflict(ValueError):
    """The request ID already names a different payload."""


class ConversationUnavailable(ValueError):
    """The conversation is missing or belongs to a different owner."""


class ApprovalUnavailable(ValueError):
    """The trusted decision is unauthorized or the request is no longer pending."""


class ExecutionUnresolved(RuntimeError):
    """A claimed turn is running or ended without a durable result."""

    def __init__(self, event_id: str, conversation_id: str | None):
        super().__init__("Event has no durable execution result. Do not start it again.")
        self.event_id = event_id
        self.conversation_id = conversation_id


@dataclass(frozen=True)
class _Turn:
    event_id: str
    run_id: str
    conversation_id: str | None
    user_id: str
    at: datetime
    timezone: str


def _technical_reason(result: RunResult, trace: TraceCollector) -> str | None:
    """Keep the terminal cause in the journal, separate from the assistant's reply."""
    recovery = result.metadata.get("recovery")
    if result.technical_status in ("error", "timeout") or recovery in (
        "verified_submission", "verified_review", "verified_approval", "verified_supplier_update",
    ):
        model_call = next((span for span in reversed(trace.spans) if span["kind"] == "llm"), {})
        reason = {
            "provider_timeout": "timeout",
            "provider_connection_error": "provider_unavailable",
            "provider_payment_required": "provider_payment_required",
            "provider_daily_token_quota": "provider_daily_token_quota",
            "provider_error": "provider_error",
        }.get(model_call.get("error_code"))
        if reason:
            return reason
    if result.facts.get("reason") in ("inventory_unavailable", "supplier_message_unavailable", "order_creation_timeout"):
        if any(span.get("executed") and span.get("error_code") in (
            "timeout", "external_service_error", "database_error",
        ) for span in trace.spans if span["kind"] == "tool"):
            return "tool_error"
    return None


def _digest(value) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(data.encode("utf-8")).hexdigest()


def clock_event_id(kind: str, day: date) -> str:
    """Application journal key for a review day or a local wakeup day."""
    return "application:" + _digest([kind, [day.isoformat()]])


class AgentRuntime:
    """Synchronous application runtime. The caller supplies and owns the LLM client."""

    def __init__(
        self, engine: Engine, *, runner: LLMRunner, identity: RuntimeIdentity = RuntimeIdentity(),
        limits: ExecutionLimits = ExecutionLimits(request_timeout_seconds=60, external_timeout_seconds=10),
        services: ExternalServices | None = None,
    ):
        if engine.dialect.name != "postgresql":
            raise ValueError("AgentRuntime requires PostgreSQL")
        services = services or MockServices()
        if services.organization_id is not None and services.organization_id != identity.organization_id:
            raise ValueError("External services belong to a different organization")
        if services.organization_id is None and (
            type(services.order_sender) is not MockOrderSender or type(services.message_channel) is not MockMessageChannel
        ):
            raise ValueError("Non-simulated services require an explicit organization")
        self._external_mode = "mail" if services.organization_id is not None else "simulated"
        self._engine = engine
        self._factory = make_session_factory(engine)
        self._runner = runner
        self._identity = identity
        self._limits = limits
        self._services = services
        self._owns_engine = False
        self._closed = False

    @classmethod
    def connect(cls, database_url: str, **kwargs) -> "AgentRuntime":
        if not database_url or not database_url.strip():
            raise ValueError("Provide a server-configured PostgreSQL URL")
        engine = make_engine(database_url, connect_args={
            "connect_timeout": 5, "options": "-c statement_timeout=5000 -c lock_timeout=3000",
        })
        try:
            runtime = cls(engine, **kwargs)
        except BaseException:
            engine.dispose()
            raise
        runtime._owns_engine = True
        return runtime

    def __enter__(self) -> "AgentRuntime":
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        """Close the engine owned by connect(), after callers finish their requests."""
        if not self._closed and self._owns_engine:
            self._engine.dispose()
        self._closed = True

    @timed("agent.execute")
    def handle_user_message(self, message: UserMessage, *, now: datetime | None = None) -> EventResult:
        claimed = self._claim(message, self._event_time(now))
        if isinstance(claimed, EventResult):
            return claimed
        request = EventRequest(kind="user_message", event_id=claimed.event_id, data={"text": message.text})
        return self._execute(claimed, request, message.request_id)

    def handle_manager_decision(self, decision: ManagerDecision, *, now: datetime | None = None,
                                supplier_terms_verified: bool = False) -> EventResult:
        if (self._identity.role != "manager" or decision.decided_by != self._identity.user_id
                or decision.approval_id is None):
            raise ApprovalUnavailable("Manager authorization and a concrete approval ID are required")
        claimed = self._claim_decision(decision, self._event_time(now), supplier_terms_verified)
        if isinstance(claimed, EventResult):
            return claimed
        request = EventRequest(kind="manager_decision", event_id=claimed.event_id,
                               data={"approval_id": decision.approval_id, "decision": decision.decision})
        return self._execute(claimed, request, claimed.event_id)

    def handle_trusted_event(self, event: ScenarioEvent) -> EventResult:
        """Accept events from server-owned sources, never from chat or model input."""
        if (self._identity.role != "manager" or event.kind not in
                ("time_tick", "scheduled_wakeup", "supplier_reply", "external_result", "salon_data_changed")
                or event.conversation_id is not None or event.user_id is not None or event.mocks is not None):
            raise ValueError("Unauthorized or unsupported background event")
        now = self._event_time(event.at)
        org, user = self._identity.organization_id, self._identity.user_id
        message = None
        services = self._services
        with event_time(now), session_scope(self._factory) as session:
            session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            zone = session.scalar(select(Organization.timezone).where(Organization.id == org).with_for_update())
            if zone is None:
                raise ValueError("Organization is unavailable")
            local_day = now.astimezone(ZoneInfo(zone)).date()
            slot_day = (event.occurred_at or now).astimezone(ZoneInfo(zone)).date()
            clock_delivery = None
            if event.kind in ("time_tick", "scheduled_wakeup"):
                clock_delivery = session.scalar(select(BusinessEvent).where(
                    BusinessEvent.organization_id == org, BusinessEvent.type == APPLICATION_EVENT_TYPE,
                    BusinessEvent.details["kind"].as_string() == event.kind,
                    BusinessEvent.details["source_event_id"].as_string() == event.event_id,
                ))
            data = {}
            evidence = {}
            if event.supplier:
                reply = event.supplier
                data = reply.model_dump(include={"supplier_id", "offer_id", "message_id", "revision"})
                key = [reply.supplier_id, reply.message_id]
                evidence = reply.model_dump(mode="json")
            elif event.external:
                external = event.external
                if external.operation_id is None:
                    raise ValueError("Background callbacks require a concrete operation ID")
                data = external.model_dump(include={"service", "operation_id"})
                key = [external.service, external.operation_id, external.outcome]
                evidence = {"outcome": external.outcome}
            elif event.kind == "salon_data_changed":
                change = session.get(BusinessEvent, (org, event.event_id))
                if (change is None or change.type != "salon_data_changed" or
                        not change.details.get("needs_analysis") or event.occurred_at is None or
                        change.details["occurred_at"] != event.occurred_at.isoformat()):
                    raise ValueError("Salon analysis requires a persisted change from this organization")
                data = {key: change.details.get(key) for key in ("changes", "conflicts", "stock_as_of", "stock_observed_on")}
                key = [change.id]
            elif event.kind == "time_tick":
                supplied = event.input
                if not isinstance(supplied, dict) or supplied.keys() - {"report_date"}:
                    raise ValueError("A daily tick accepts only report_date")
                if "report_date" in supplied:
                    day = date.fromisoformat(supplied["report_date"])
                elif clock_delivery is not None:
                    day = date.fromisoformat(clock_delivery.details["event_data"]["report_date"])
                else:
                    day = slot_day - timedelta(days=1)
                if day >= local_day:
                    raise ValueError("Daily review needs a completed local day")
                data = {"report_date": day.isoformat()}
                key = [day.isoformat()]
            else:
                key = [slot_day.isoformat()]
            if event.kind != "time_tick" and event.input != {}:
                raise ValueError("Use the structured trusted payload for this event")
            event_id = (clock_event_id(event.kind, date.fromisoformat(key[0]))
                        if event.kind in ("time_tick", "scheduled_wakeup")
                        else "application:" + _digest([event.kind, key]))
            digest = _digest([data, evidence, event.occurred_at.isoformat() if event.occurred_at else None])
            previous = clock_delivery or session.get(BusinessEvent, (org, event_id))
            if previous is not None:
                details = previous.details or {}
                if previous.type != APPLICATION_EVENT_TYPE or details.get("digest") != digest:
                    raise RequestConflict("Background event conflicts with recorded evidence")
                if details.get("state") == "finished":
                    return EventResult.model_validate(details["execution"]).model_copy(update={"replayed": True})
                raise ExecutionUnresolved(previous.id, None)

            if event.supplier:
                if event.supplier.message_id.startswith("mail-preview-"):
                    source = session.get(BusinessEvent, (org, event.supplier.message_id))
                    if (source is None or source.type != "supplier_email_received"
                            or source.details.get("sender_verified") is not False
                            or source.details.get("state") != "queued"
                            or source.details.get("callback") != evidence):
                        raise RequestConflict("Preliminary reply requires a matching persisted intake record")
                    data["preliminary"] = True
                revision_exists = session.scalar(select(BusinessEvent.id).where(
                    BusinessEvent.organization_id == org, BusinessEvent.type == APPLICATION_EVENT_TYPE,
                    BusinessEvent.details["kind"].as_string() == "supplier_reply",
                    BusinessEvent.details["event_data"]["offer_id"].as_string() == event.supplier.offer_id,
                    BusinessEvent.details["event_data"]["revision"].as_integer() == event.supplier.revision,
                ).limit(1))
                if revision_exists is not None:
                    raise RequestConflict("Offer revision already belongs to another message")
                # The model can verify only the callback bound to this run.
                services = replace(services, supplier_inbox=MockSupplierInbox())
                register_supplier_reply(session, org, event.supplier, services.supplier_inbox)
            elif event.external:
                # Restore evidence into private adapters, so a new runtime can
                # reconcile and a rollback cannot mutate a shared mock channel.
                services = MockServices()
                row = apply_external_result(session, org, event.external, event.occurred_at or now,
                                            services, restore=True)
                if event.external.service == "message":
                    message = dict(row.details["request"])

            run_id = uuid4().hex
            session.add(BusinessEvent(
                organization_id=org, id=event_id, type=APPLICATION_EVENT_TYPE, date=local_day,
                details={"state": "running", "kind": event.kind, "request_id": event_id,
                         "user_id": user, "digest": digest, "occurred_at": now.isoformat(),
                         "event_data": data, "source_event_id": event.event_id, "run_id": run_id, "external_mode": self._external_mode},
            ))
        request = EventRequest(kind=event.kind, event_id=event_id, data=data)
        return self._execute(_Turn(event_id, run_id, None, user, now, zone), request, event_id,
                             services=services, message=message)

    def _event_time(self, now: datetime | None) -> datetime:
        if self._closed:
            raise RuntimeError("AgentRuntime is closed")
        if now is None:
            now = datetime.now(UTC)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("The server timestamp must be timezone aware")
        return now

    def _execute(self, claimed: _Turn, request: EventRequest, request_id: str, *,
                 services: ExternalServices | None = None, message: dict | None = None) -> EventResult:
        try:
            return self._run(claimed, request, request_id, services=services or self._services, message=message)
        except ExecutionUnresolved:
            raise
        except Exception as exc:
            # A tool may already have committed, or a failed commit acknowledgement
            # may hide a finished result. Only the durable journal can settle retry.
            raise ExecutionUnresolved(claimed.event_id, claimed.conversation_id) from exc

    def _claim_decision(self, decision: ManagerDecision, now: datetime, supplier_terms_verified: bool = False) -> _Turn | EventResult:
        org, user = self._identity.organization_id, self._identity.user_id
        event_id = "application:" + _digest(["manager_decision", decision.approval_id])
        payload = decision.model_dump(mode="json")
        if supplier_terms_verified is True:
            payload["supplier_terms_verified"] = True
        digest = _digest(payload)
        with event_time(now), session_scope(self._factory) as session:
            session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            zone = session.scalar(select(Organization.timezone).where(Organization.id == org).with_for_update())
            if zone is None:
                raise ApprovalUnavailable("Organization is unavailable")
            previous = session.get(BusinessEvent, (org, event_id))
            if previous is not None:
                details = previous.details or {}
                if previous.type != APPLICATION_EVENT_TYPE or details.get("digest") != digest:
                    raise RequestConflict("A different decision has already been recorded")
                if details.get("state") == "finished":
                    return EventResult.model_validate(details["execution"]).model_copy(update={"replayed": True})
                raise ExecutionUnresolved(event_id, None)

            run_id = uuid4().hex
            try:
                apply_manager_decision(session, org, decision, now, require_pending=True,
                                       supplier_terms_verified=supplier_terms_verified)
            except ValueError as exc:
                raise ApprovalUnavailable("Approval is unavailable or has already been decided") from exc
            session.add(BusinessEvent(
                organization_id=org, id=event_id, type=APPLICATION_EVENT_TYPE,
                date=now.astimezone(ZoneInfo(zone)).date(),
                details={"state": "running", "kind": "manager_decision", "request_id": event_id,
                         "approval_id": decision.approval_id, "decision": decision.decision,
                         "user_id": user, "digest": digest, "occurred_at": now.isoformat(),
                         "run_id": run_id, "external_mode": self._external_mode},
            ))
            return _Turn(event_id, run_id, None, user, now, zone)

    def _owned_conversation(self, session, conversation_id: str):
        loaded = get_conversation(session, self._identity.organization_id, self._identity.user_id, conversation_id)
        if not loaded.ok:
            if loaded.error.code == ToolErrorCode.NOT_FOUND:
                raise ConversationUnavailable("Conversation is unavailable")
            raise RuntimeError("Could not read conversation")
        return loaded.data

    @timed("agent.claim")
    def _claim(self, message: UserMessage, now: datetime) -> _Turn | EventResult:
        org, user = self._identity.organization_id, self._identity.user_id
        event_id = "application:" + _digest([user, message.request_id])
        digest = _digest(["user_message", message.text, message.conversation_id])
        with session_scope(self._factory) as session:
            session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            # Serialize claim transactions for one organization. Release the row
            # lock before model calls; the committed running record gates the chat.
            zone = session.scalar(select(Organization.timezone).where(
                Organization.id == org,
            ).with_for_update())
            if zone is None:
                raise ValueError("Configured organization is unavailable")
            previous = session.get(BusinessEvent, (org, event_id))
            if previous is not None:
                details = previous.details or {}
                if (previous.type != APPLICATION_EVENT_TYPE or details.get("digest") != digest
                        or details.get("user_id") != user or details.get("request_id") != message.request_id):
                    raise RequestConflict("Request ID was already used with a different payload")
                self._owned_conversation(session, details["conversation_id"])
                if details["state"] == "finished":
                    return EventResult.model_validate(details["execution"]).model_copy(update={"replayed": True})
                raise ExecutionUnresolved(event_id, details["conversation_id"])

            if message.conversation_id is None:
                created = create_conversation(session, org, user, now=now)
                if not created.ok:
                    raise RuntimeError("Could not create conversation")
                conversation = created.data
            else:
                conversation = self._owned_conversation(session, message.conversation_id)
                unresolved = session.scalar(select(BusinessEvent.id).where(
                    BusinessEvent.organization_id == org, BusinessEvent.type == APPLICATION_EVENT_TYPE,
                    BusinessEvent.details["user_id"].as_string() == user,
                    BusinessEvent.details["conversation_id"].as_string() == conversation.id,
                    BusinessEvent.details["state"].as_string() == "running",
                ).limit(1))
                if unresolved is not None:
                    raise ExecutionUnresolved(unresolved, conversation.id)
                latest = session.scalar(select(Message.created_at).where(
                    Message.organization_id == org, Message.conversation_id == conversation.id,
                ).order_by(Message.sequence.desc()).limit(1))
                if now < (latest or conversation.created_at):
                    raise ValueError("The new turn cannot precede saved conversation history")

            run_id = uuid4().hex
            session.add(BusinessEvent(
                organization_id=org, id=event_id, type=APPLICATION_EVENT_TYPE,
                date=now.astimezone(ZoneInfo(zone)).date(),
                details={"state": "running", "kind": "user_message", "request_id": message.request_id,
                         "conversation_id": conversation.id, "user_id": user, "digest": digest,
                         "occurred_at": now.isoformat(), "received_at": datetime.now(UTC).isoformat(),
                         "run_id": run_id, "external_mode": self._external_mode},
            ))
            return _Turn(event_id, run_id, conversation.id, user, now, zone)

    def _run(self, turn: _Turn, request: EventRequest, request_id: str, *,
             services: ExternalServices, message: dict | None) -> EventResult:
        org = self._identity.organization_id
        trace = TraceCollector(run_id=turn.run_id, event_id=turn.event_id, organization_id=org,
                               user_id=turn.user_id, conversation_id=turn.conversation_id)
        purchase_as_of = turn.at.astimezone(ZoneInfo(turn.timezone)).date() if request.kind in ("manager_decision", "external_result") else None
        gateway = ToolGateway(self._factory, _ToolContext(org, turn.at), services, trace, self._limits,
                              purchase_as_of=purchase_as_of,
                              report_date=date.fromisoformat(request.data["report_date"])
                              if request.kind == "time_tick" else None,
                              allow_live_actions=self._identity.role == "manager")
        try:
            stock_managed, stock_day = False, None
            if request.kind in ("scheduled_wakeup", "salon_data_changed") or (
                    request.kind == "supplier_reply" and request.data.get("preliminary")):
                with session_scope(self._factory) as session:
                    stock_managed, stock_day = purchase_stock(session, org, turn.at)
            with trace.span("runner.run", kind="run", telemetry_input={"event_type": request.kind}) as root:
                context = RunContext(
                    organization_id=org, now=turn.at, timezone=turn.timezone, tools=gateway, trace=trace,
                    conversation_id=turn.conversation_id, event_id=turn.event_id, user_id=turn.user_id,
                    role=self._identity.role, state=StateAccess(self._engine, trace, organization_id=org),
                    scenario_settings={"live_mail": self._external_mode == "mail", "stock_managed": stock_managed,
                                       "stock_as_of": stock_day.isoformat() if stock_day else None},
                    history=HistoryAccess(self._factory, org, turn, trace, create_if_missing=False)
                    if turn.conversation_id else None,
                )
                message_unknown = False
                if message is not None:
                    with trace.span("message.reconcile", kind="state") as span:
                        observed = reconcile_message(self._factory, org, message, now=turn.at,
                                                     channel=services.message_channel)
                        message_unknown = bool(not observed.ok and observed.error.operation_outcome == "unknown")
                        span.update(status="ok" if observed.ok else "error",
                                    operation_outcome="unknown" if message_unknown else None)
                if request.kind == "manager_decision" and request.data["decision"] == "rejected":
                    result = RunResult(action="act", text="Управляющий отклонил закупку.")
                elif request.kind == "scheduled_wakeup" and stock_managed and stock_day is None:
                    result = RunResult(action="escalate", process_status="waiting",
                        text="Подтвердите актуальность складского учёта. Автономная закупка не начата.",
                        facts={"reason": "stock_confirmation_required"})
                else:
                    with measure("agent.llm_runner"):
                        result = self._runner.run(request.model_dump(), context)
                    if (request.kind == "salon_data_changed" and stock_managed and stock_day is None
                            and result.technical_status == "completed" and not gateway.timed_out
                            and not gateway.limit_exceeded):
                        result = result.model_copy(update={
                            "action": "escalate", "process_status": "waiting",
                            "text": "Подтвердите актуальность складского учёта. Новая закупка не начата. "
                                    "Расчёт по последним доступным данным предварительный. " + result.text,
                            "facts": {**result.facts, "reason": "stock_confirmation_required"},
                        })
                reason = _technical_reason(result, trace)
                limit = self._limits.request_timeout_seconds
                if gateway.limit_exceeded:
                    result = result.model_copy(update={"technical_status": "limit_exceeded"})
                    reason = "execution_limit"
                elif gateway.timed_out or (limit is not None and perf_counter() - gateway.started >= limit):
                    result = result.model_copy(update={"technical_status": "timeout"})
                    reason = "timeout"
                metadata = dict(result.metadata)
                if reason:
                    metadata["technical_reason"] = reason
                if request.kind == "manager_decision" and any(
                    span["kind"] == "tool" and span["operation"] in ("create_order", "dispatch_order")
                    and span.get("executed") and span.get("operation_outcome") == "not_started"
                    and span.get("error_code") in (
                        ToolErrorCode.BUSINESS_RULE_VIOLATION, ToolErrorCode.APPROVAL_REQUIRED,
                        ToolErrorCode.MISSING_DATA, ToolErrorCode.DUPLICATE_OPERATION,
                    ) for span in trace.spans
                ):
                    metadata["purchase_recheck_failed"] = True
                if metadata != result.metadata:
                    result = result.model_copy(update={"metadata": metadata})
                unknown = message_unknown or any(span.get("operation_outcome") == "unknown" for span in trace.spans)
                if result.metadata.get("recovery") == "reconciled_local_submission":
                    unknown = False
                execution = EventResult(
                    request_id=request_id, event_id=turn.event_id, conversation_id=turn.conversation_id,
                    run_id=trace.run_id, trace_id=trace.trace_id, result=result,
                    operation_outcome="unknown" if unknown else None,
                    external_mode=self._external_mode,
                )
                with trace.span("state.mark_event_processed", kind="state") as recorded:
                    self._finish(execution)
                    recorded.update(state_operation="update", state_entity="business_events",
                                    affected_count=1, transaction_outcome="committed")
                root.update(status=result.technical_status, operation_outcome=execution.operation_outcome,
                            telemetry_output={"action": result.action, "process_status": result.process_status,
                                              "steps": gateway.steps, "tool_calls": gateway.calls})
                return execution
        finally:
            gateway.close()

    @timed("agent.finish")
    def _finish(self, execution: EventResult) -> None:
        with session_scope(self._factory) as session:
            row = session.get(BusinessEvent, (self._identity.organization_id, execution.event_id), with_for_update=True)
            details = row.details if row is not None else {}
            if (row is None or row.type != APPLICATION_EVENT_TYPE or details.get("state") != "running"
                    or details.get("run_id") != execution.run_id):
                raise ExecutionUnresolved(execution.event_id, execution.conversation_id)
            row.details = dict(details, state="finished", finished_at=datetime.now(UTC).isoformat(),
                               execution=execution.model_dump(mode="json"))


@dataclass(frozen=True)
class _ToolContext:
    organization_id: str
    now: datetime

    @property
    def tool_responses(self) -> dict:
        return {}
