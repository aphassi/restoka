"""Trusted synthetic event adapters, never exposed as LLM tool arguments."""

from datetime import datetime
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from sqlalchemy import select

from database.database import session_scope
from database.history import add_message, get_recent_messages
from database.models import ApprovalRequest, BusinessEvent, Conversation, Organization, PurchaseOrder, SupplierOffer
from database.runtime import event_time
from common.schemas import SupplierOffer as Offer
from tools.actions import (SubmissionReceipt, SupplierMessageSource, SupplierOfferPatch, _event, _record,
                           _terms, record_approval_decision)
from tools.external import MessageReceipt, MockMessageChannel
from tools.offer_terms import active_quote
from common.structured_logging import log_event
from .contracts import RunResult
from .trace import json_value


def _identity(event):
    return "harness-event:" + sha256(event.event_id.encode()).hexdigest()


def _digest(event):
    payload = event.model_dump(mode="json", exclude={"at"})
    return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _mock_state(mocks):
    return (mocks.order_sender._snapshot_state(), mocks.message_channel._snapshot_state(),
            mocks.supplier_inbox._snapshot_state())


def _restore_mocks(mocks, state):
    mocks.order_sender._restore_state(state[0])
    mocks.message_channel._restore_state(state[1])
    mocks.supplier_inbox._restore_state(state[2])


def apply_manager_decision(session, org, decision, at, *, require_pending=False, supplier_terms_verified=False):
    """Apply a trusted, resolved decision within the caller's transaction."""
    row = session.get(ApprovalRequest, (org, decision.approval_id), with_for_update=True)
    if row is None or row.created_at > at:
        raise ValueError("Manager decision needs an existing, earlier approval request")
    if require_pending and (row.status != "pending" or row.decision is not None
                            or row.decided_by is not None or row.decided_at is not None):
        raise ValueError("Approval must be pending without a previous decision")
    request = _event(session, org, "approval_requested", row.id)
    requires_verification = request is not None and request.details.get("supplier_terms_verification_required") is True
    if decision.decision == "approved" and requires_verification:
        order = session.get(PurchaseOrder, (org, row.order_id), with_for_update=True)
        terms = request.details["terms"]
        source = session.get(BusinessEvent, (org, terms["offer"]["id"]))
        quote = terms.get("quoted_option")
        source_ok = (active_quote(session, org, quote) if quote else
                     source is not None and source.type == "supplier_email_received"
                     and source.details.get("state") in ("queued", "processed"))
        if (supplier_terms_verified is not True or not require_pending or order is None or _terms(session, org, order) != terms
                or not source_ok):
            raise ValueError("Supplier terms require explicit verification of the currently proposed purchase")
        _record(session, org, "supplier_terms_verified", row.id,
                {"approval_id": row.id, "order_id": order.id, "terms": terms, "decided_by": decision.decided_by})
    elif supplier_terms_verified:
        raise ValueError("This decision does not require supplier terms verification")
    if row.status == "pending":
        row.status = row.decision = decision.decision
        row.decided_by, row.decided_at = decision.decided_by, at
        if requires_verification and decision.decision == "rejected":
            order = session.get(PurchaseOrder, (org, row.order_id), with_for_update=True)
            if order is not None and order.status == "pending_approval":
                order.status = "cancelled"
        session.flush()
    elif (row.status != decision.decision or row.decision != decision.decision
          or row.decided_by != decision.decided_by):
        raise ValueError("Cannot overwrite an existing manager decision")

    result = record_approval_decision(session, org, approval_id=row.id)
    if not result.ok:
        raise ValueError("Manager decision could not be journaled")


def register_supplier_reply(session, org, reply, inbox):
    offer = session.get(SupplierOffer, (org, reply.offer_id))
    if offer is None or offer.supplier_id != reply.supplier_id:
        raise ValueError("Supplier message does not belong to this offer and organization")
    source = SupplierMessageSource(org, reply.supplier_id, reply.offer_id, reply.message_id, reply.revision)
    patch = SupplierOfferPatch.model_validate_json(json.dumps(reply.changes))
    terms = Offer.model_validate_json(json.dumps(reply.confirmed_terms)) if reply.confirmed_terms else None
    inbox.add(source, reply.text, patch, confirmed_terms=terms)


def apply_external_result(session, org, result, observed_at, mocks, *, restore=False):
    kinds = ("order_submission",) if result.service == "order" else ("supplier_message", "daily_review")
    rows = list(session.scalars(select(BusinessEvent).where(BusinessEvent.organization_id == org,
        BusinessEvent.type.in_(kinds),
        BusinessEvent.details["request"]["operation_id"].as_string() == result.operation_id)))
    if len(rows) != 1:
        raise ValueError("External result needs one existing business operation")
    row = rows[0]
    if restore:
        details = row.details
        if details.get("transport_id"):
            raise ValueError("Mail operations require evidence from their original transport")
        state = details["state"]
        recorded = details.get("observed_at") or details.get("attempted_at")
        if state == "prepared" or not recorded or observed_at < datetime.fromisoformat(recorded):
            raise ValueError("External result needs an earlier attempted operation")
        receipt = details.get("receipt")
        if receipt and receipt.get("reference") and not receipt["reference"].startswith(
            "mock-order:" if result.service == "order" else "mock-message:"
        ):
            raise ValueError("Only simulated operations can be reconciled here")
        if result.service == "order":
            mocks.order_sender.records[org, row.id] = (SubmissionReceipt.model_validate(receipt) if receipt
                else SubmissionReceipt(submission_id=row.id, outcome="unknown"))
        else:
            mocks.message_channel.records[org, row.id] = (MessageReceipt.model_validate_json(json.dumps(receipt))
                if receipt else MessageReceipt(operation_id=row.id, status="unknown"))
    if result.service == "order":
        if result.outcome == "delivered":
            raise ValueError("Order sender only confirms submission, not delivery")
        mocks.order_sender.resolve(org, row.id, result.outcome)
    else:
        mocks.message_channel.resolve(org, row.id, result.outcome, observed_at=observed_at)
    return row


def apply_event(factory, org, event, mocks):
    identity = _identity(event)

    # Delivery time can change on a redelivery, but trusted payload cannot.
    digest = _digest(event)
    checked_channel = None
    if event.mocks and event.mocks.message_status:
        checked_channel = MockMessageChannel(event.mocks.message_status, delivered_at=event.mocks.delivered_at)

    state = _mock_state(mocks)
    try:
        with event_time(event.at), session_scope(factory) as session:
            organization = session.scalar(select(Organization).where(Organization.id == org).with_for_update())

            previous = session.get(BusinessEvent, (org, identity))
            if previous:
                if previous.details["digest"] != digest:
                    raise ValueError("Event identity conflicts with the recorded payload")

                return True

            if event.manager:
                apply_manager_decision(session, org, event.manager, event.occurred_at or event.at)

            if event.supplier:
                register_supplier_reply(session, org, event.supplier, mocks.supplier_inbox)
            if event.external:
                apply_external_result(session, org, event.external, event.occurred_at or event.at, mocks)

            if event.mocks:
                if event.mocks.order_outcome:
                    with mocks.order_sender.lock:
                        mocks.order_sender.outcome = event.mocks.order_outcome
                if checked_channel:
                    with mocks.message_channel.lock:
                        mocks.message_channel.status = checked_channel.status
                        mocks.message_channel.delivered_at = checked_channel.delivered_at

            session.add(BusinessEvent(organization_id=org, id=identity, type="harness_event_received",
                date=event.at.astimezone(ZoneInfo(organization.timezone)).date(),
                details={"event_id": event.event_id, "kind": event.kind, "digest": digest,
                         "occurred_at": event.at.isoformat(), "process_id": event.process_id,
                         "processing_state": "applied"}))
    except Exception:
        _restore_mocks(mocks, state)
        raise
    
    return False


def processed_event_result(factory, org, event):
    with session_scope(factory) as session:
        row = session.get(BusinessEvent, (org, _identity(event)))
        if row is None or row.details.get("digest") != _digest(event):
            raise ValueError("Event processing evidence does not match the delivered event")
        if row.details.get("processing_state") != "processed":
            return None
        return RunResult.model_validate(row.details["result"])


def record_event_processed(factory, org, event, result):
    result = RunResult.model_validate(result)
    with session_scope(factory) as session:
        row = session.scalar(select(BusinessEvent).where(
            BusinessEvent.organization_id == org,
            BusinessEvent.id == _identity(event),
        ).with_for_update())
        if row is None or row.details.get("digest") != _digest(event):
            raise ValueError("Cannot complete an event without matching application evidence")
        
        stored = row.details.get("result")
        if row.details.get("processing_state") == "processed":
            if stored != result.model_dump(mode="json"):
                raise ValueError("Processed event result is immutable")
            details = row.details
        else:
            details = dict(row.details, processing_state="processed",
                           processed_at=event.at.isoformat(), result=result.model_dump(mode="json"))
            row.details = details
        
        processed_id = row.id
    
    return processed_id, json_value(details)


class HistoryAccess:
    def __init__(self, factory, org, event, trace, *, create_if_missing=True):
        self._factory, self._org, self._event, self._trace = factory, org, event, trace
        self._message_counts = {}
        with trace.span("history.conversation", kind="state",
                        telemetry_input={"state_operation": "upsert", "state_entity": "conversations"}) as observed:
            observed.update(state_operation="upsert", state_entity="conversations")
            with session_scope(factory) as session:
                row = session.get(Conversation, (org, event.conversation_id))
                created = row is None
                if created:
                    if not create_if_missing:
                        raise ValueError("Conversation is unavailable")
                    session.add(Conversation(organization_id=org, id=event.conversation_id,
                        user_id=event.user_id, created_at=event.at))
                elif row.user_id != event.user_id:
                    raise ValueError("Conversation belongs to another user")
            observed.update(status="ok", affected_count=1 if created else 0,
                            transaction_outcome="committed")
            observed["telemetry_output"] = {"status": "ok", "affected_count": 1 if created else 0,
                                             "transaction_outcome": "committed"}

    def recent(self):
        with self._trace.span("history.read", kind="state",
                              telemetry_input={"table": "messages"}) as observed:
            observed.update(state_operation="read", state_entity="messages",
                            transaction_outcome="not_applicable")
            with session_scope(self._factory) as session:
                result = get_recent_messages(session, self._org, self._event.user_id, self._event.conversation_id)
            count = len(result.data.messages) if result.ok else None
            observed.update(status="ok" if result.ok else "error",
                            error_code=None if result.ok else result.error.code.value,
                            record_count=count)
            observed["telemetry_output"] = {"ok": result.ok, "status": "ok" if result.ok else "error",
                "error_code": None if result.ok else result.error.code.value, "record_count": count,
                "transaction_outcome": "not_applicable"}
            self._trace.event("recovery", source="conversation", ok=result.ok)
        
        return result

    def add(self, message, *, message_id=None):
        role = getattr(message, "role", "unknown")
        ordinal = self._message_counts.get(role, 0)
        
        if message_id is None:
            value = json.dumps([self._event.conversation_id, self._event.event_id, role, ordinal])
            message_id = "harness-message:" + sha256(value.encode()).hexdigest()
        
        with self._trace.span("history.write", kind="state",
                              telemetry_input={"table": "messages", "role": role}) as observed:
            observed.update(state_operation="insert", state_entity="messages")
            with session_scope(self._factory) as session:
                result = add_message(session, self._org, self._event.user_id, self._event.conversation_id,
                    message=message, now=self._event.at, message_id=message_id)
            transaction = "committed" if result.ok else "rolled_back"
            observed.update(status="ok" if result.ok else "error",
                            error_code=None if result.ok else result.error.code.value,
                            affected_count=1 if result.ok else None,
                            transaction_outcome=transaction)
            observed["telemetry_output"] = {"ok": result.ok, "status": "ok" if result.ok else "error",
                "error_code": None if result.ok else result.error.code.value,
                "affected_count": 1 if result.ok else None, "transaction_outcome": transaction}
            log_event("state.operation_completed" if result.ok else "state.operation_failed",
                      severity=20 if result.ok else 30, run_id=self._trace.run_id,
                      component="history", operation="history.write",
                      error_code=None if result.ok else result.error.code.value,
                      state_operation="insert", state_entity="messages",
                      affected_count=1 if result.ok else None, transaction_outcome=transaction)
        
        if result.ok:
            self._message_counts[role] = ordinal + 1
        
        return result
