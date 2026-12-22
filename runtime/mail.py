"""Wire the existing SMTP/IMAP channel into the application agent."""

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from database.database import session_scope
from database.models import APPLICATION_EVENT_TYPE, BusinessEvent, Organization, Supplier, SupplierOffer
from database.runtime import current_event_time, event_time
from harness.contracts import ScenarioEvent, SupplierReplyEvent
from harness.gateway import ExternalServices
from llm.clients import ModelClient
from runtime.agent import ExecutionUnresolved, RequestConflict
from runtime.mail_extraction import process_one
from common.schemas import SupplierOffer as Offer
from runtime.supplier_mail import MAILRU_SENT_FOLDER, SMTPChannel, mail_settings, parsed_offer, poll, required
from tools.actions import SubmissionReceipt, SupplierOfferPatch, _event_id, dispatch_order
from tools.external import reconcile_message, send_supplier_message


_CLARIFICATION_WINDOW = timedelta(hours=24)
_INCOMPLETE_QUOTES = ("unverified_options", "missing_terms")
_CLARIFICATION_TEXT = (
    "Здравствуйте! Уточните, пожалуйста, условия по исходному запросу Restoka. "
    "Для каждого доступного варианта укажите материал, количество и единицу измерения, "
    "цену за единицу или за всю партию, стоимость доставки и ближайшую дату поставки. "
    "Если материал недоступен, сообщите об этом, пожалуйста."
)


class MailOrderSender:
    """Adapt committed purchase submissions to the same SMTP message channel."""

    def __init__(self, channel):
        self.channel = channel
        self.transport_id = channel.transport_id

    @staticmethod
    def _request(order):
        body = (
            f"Заказ Restoka {order.id}\nМатериал: {order.material}\nКоличество: {order.quantity}\n"
            f"Итого: {order.total_rub} руб.\nСрок поставки: {order.eta}\n"
        )
        return {"purpose": "order_submission", "destination": order.supplier_id, "body": body}

    def send(self, org, key, order):
        return self._receipt(key, self.channel.send(org, key, self._request(order), current_event_time()))

    def lookup(self, org, key, order):
        return self._receipt(key, self.channel.lookup(org, key, self._request(order), current_event_time()))

    @staticmethod
    def _receipt(key, receipt):
        if receipt.operation_id != key:
            raise ValueError("Mail receipt belongs to a different submission")
        outcome = "sent" if receipt.status == "delivered" else receipt.status
        return SubmissionReceipt(submission_id=key, outcome=outcome, reference=receipt.reference)


@dataclass
class MailIntegration:
    organization_id: str
    channel: SMTPChannel
    contacts: dict[str, str]
    authserv_id: str
    smtp_auth_ids: tuple[str, ...] = ()
    trust_headers: bool = True
    extraction_client: ModelClient | None = None
    extraction_model: str = ""
    reprocess_id: str | None = None
    retry_id: str | None = None

    def services(self):
        return ExternalServices(MailOrderSender(self.channel), self.channel, organization_id=self.organization_id)

    def poll_once(self, factory, runtime):
        self.reconcile(factory, datetime.now(UTC))
        # Drain the persisted queue even if IMAP is temporarily unavailable.
        try:
            poll(factory, self.organization_id, self.channel.account, self.channel.password, self.contacts,
                 authserv_id=self.authserv_id, transport_id=self.channel.transport_id, timeout=self.channel.timeout,
                 smtp_auth_ids=self.smtp_auth_ids, trust_headers=self.trust_headers,
                 extract_complex=self.extraction_client is not None, reprocess_id=self.reprocess_id,
                 retry_id=self.retry_id)
        finally:
            self.process_inbox(factory, runtime, now=datetime.now(UTC))
            if self.extraction_client is not None:
                process_one(factory, self.organization_id, self.extraction_client, self.extraction_model, datetime.now(UTC))
            self.process_clarifications(factory, datetime.now(UTC))

    def reconcile(self, factory, now):
        org = self.organization_id
        with session_scope(factory) as session:
            zone = ZoneInfo(session.get(Organization, org).timezone)
            pending = session.scalars(select(BusinessEvent).where(
                BusinessEvent.organization_id == org,
                BusinessEvent.type.in_(("supplier_message", "daily_review", "order_submission")),
                BusinessEvent.details["transport_id"].as_string() == self.channel.transport_id,
                BusinessEvent.details["state"].as_string().in_(("sending", "unknown")),
            )).all()
        for row in pending:
            if row.type == "order_submission":
                with event_time(now):
                    dispatch_order(factory, org, row.id, sender=MailOrderSender(self.channel),
                                   as_of=now.astimezone(zone).date())
            else:
                reconcile_message(factory, org, row.details["request"], now=now, channel=self.channel)

    def process_inbox(self, factory, runtime, *, now):
        org = self.organization_id
        with session_scope(factory) as session:
            keys = session.scalars(select(BusinessEvent.id).where(
                BusinessEvent.organization_id == org, BusinessEvent.type == "supplier_email_received",
                BusinessEvent.details["transport_id"].as_string() == self.channel.transport_id,
                BusinessEvent.details["state"].as_string().in_(("authenticated", "preliminary", "queued")),
            ).order_by(BusinessEvent.details["occurred_at"].as_string(), BusinessEvent.id)).all()
        for key in keys:
            reply = self._prepare(factory, key)
            if reply is None:
                continue
            try:
                result = runtime.handle_trusted_event(ScenarioEvent(
                    kind="supplier_reply", event_id=key, at=now, supplier=reply,
                ))
            except ExecutionUnresolved:
                # A later poll can read a finished runtime result without re-execution.
                continue
            except RequestConflict:
                self._mark(factory, key, "review", reason="conflicting_event")
                continue
            with session_scope(factory) as session:
                applied = session.get(BusinessEvent, (org, _event_id(
                    "supplier_reply_applied", json.dumps([reply.supplier_id, reply.message_id]),
                )))
            self._mark(factory, key, "processed" if applied and applied.details["result"]["ok"] else "review",
                       application_event_id=result.event_id)

    def process_clarifications(self, factory, now):
        org = self.organization_id
        meta = BusinessEvent.details
        with session_scope(factory) as session:
            keys = session.scalars(select(BusinessEvent.id).where(
                BusinessEvent.organization_id == org, BusinessEvent.type == "supplier_email_received",
                meta["transport_id"].as_string() == self.channel.transport_id,
                meta["state"].as_string() == "review",
                meta["extraction_reason"].as_string().in_(_INCOMPLETE_QUOTES),
                (meta["clarification"].as_string().is_(None)
                 | meta["clarification"].as_string().in_(("waiting", "verify_send"))),
            )).all()
        for key in keys:
            self._clarify(factory, key, now)

    def _clarify(self, factory, key, now):
        org = self.organization_id
        with session_scope(factory) as session:
            source = session.get(BusinessEvent, (org, key))
            details = source.details
            if details["state"] != "review" or details.get("extraction_reason") not in _INCOMPLETE_QUOTES:
                return
            parent = session.get(BusinessEvent, (org, details["request_event"]))
            supplier = details["supplier_id"]
            if (parent is None or parent.type != "supplier_message"
                    or parent.details.get("transport_id") != self.channel.transport_id
                    or parent.details.get("state") not in ("sent", "delivered")
                    or parent.details["request"]["destination"] != supplier
                    or self.channel.contacts.get(supplier, "").lower() != details["sender"]):
                return
            reference = parent.details["receipt"]["reference"]
            operation = _event_id("mail-clarify", parent.id)
            outgoing_id = _event_id("supplier_message", operation)
            outgoing = session.get(BusinessEvent, (org, outgoing_id))
            responses = select(BusinessEvent.id).where(
                BusinessEvent.organization_id == org, BusinessEvent.type == "supplier_email_received",
                BusinessEvent.details["transport_id"].as_string() == self.channel.transport_id,
            )
            complete = session.scalar(responses.where(
                BusinessEvent.details["request_event"].as_string().in_((parent.id, outgoing_id)),
                BusinessEvent.details["state"].as_string().in_(("processed", "extracted")),
            ).limit(1))
            if complete:
                status = "resolved"
            elif parent.details["request"].get("in_reply_to"):
                status = "needs_manager"
            elif outgoing and outgoing.details["state"] != "prepared":
                status = self._clarification_status(outgoing, now)
                if status == "waiting" and session.scalar(responses.where(
                    BusinessEvent.details["request_event"].as_string() == outgoing_id,
                    BusinessEvent.details["state"].as_string() == "review",
                    (BusinessEvent.details["extraction_reason"].as_string().in_(_INCOMPLETE_QUOTES)
                     | BusinessEvent.details["parsed"]["available"].as_boolean().is_(False)),
                ).limit(1)):
                    status = "needs_manager"
            elif not timedelta(0) <= now - datetime.fromisoformat(parent.details["receipt"]["sent_at"]) < _CLARIFICATION_WINDOW:
                status = "needs_manager"
            else:
                status = None

        if status is None:
            # The trusted worker chooses the recipient and text. The message tool
            # commits its sending claim before SMTP and reconciles ambiguous outcomes.
            result = send_supplier_message(factory, org, supplier_id=supplier, text=_CLARIFICATION_TEXT,
                                           operation_id=operation, in_reply_to=reference,
                                           now=now, channel=self.channel)
            with session_scope(factory) as session:
                outgoing = session.get(BusinessEvent, (org, outgoing_id))
                if outgoing and outgoing.details["state"] != "prepared":
                    status = self._clarification_status(outgoing, now)
                elif not result.ok and result.error.operation_outcome == "unknown":
                    status = "verify_send"
                else:
                    status = "needs_manager"
        with session_scope(factory) as session:
            source = session.get(BusinessEvent, (org, key), with_for_update=True)
            if (source.details["state"] == "review"
                    and source.details.get("clarification") not in ("needs_manager", "resolved")
                    and source.details.get("clarification") != status):
                source.details = dict(source.details, clarification=status)

    @staticmethod
    def _clarification_status(message, now):
        state = message.details["state"]
        if state in ("sending", "unknown"):
            return "verify_send"
        if state in ("sent", "delivered"):
            sent_at = datetime.fromisoformat(message.details["receipt"]["sent_at"])
            return "waiting" if now - sent_at < _CLARIFICATION_WINDOW else "needs_manager"
        return "needs_manager"

    def _prepare(self, factory, key):
        org = self.organization_id
        with session_scope(factory) as session:
            session.get(Organization, org, with_for_update=True)
            row = session.get(BusinessEvent, (org, key), with_for_update=True)
            details = row.details
            if details["state"] == "queued":
                return SupplierReplyEvent.model_validate(details["callback"])
            if details["state"] not in ("authenticated", "preliminary"):
                return None
            try:
                reply = self._reply(session, key, details)
            except ValueError:
                row.details = dict(details, state="review", reason="incomplete_or_ambiguous_terms")
                return None
            row.details = dict(details, state="queued", callback=reply.model_dump(mode="json"))
            return reply

    def _reply(self, session, key, details):
        org = self.organization_id
        quoted = parsed_offer(session, org, key, details)
        parent = session.get(BusinessEvent, (org, details["request_event"]))
        preliminary = details.get("sender_verified") is False
        if parent.type == "order_submission":
            offer = session.get(SupplierOffer, (org, parent.details["request"]["offer_id"]))
            if offer is None or offer.material != quoted.material or offer.supplier_id != quoted.supplier_id:
                raise ValueError("Reply does not match the ordered offer")
            expected = Offer.model_validate({name: getattr(offer, name) for name in Offer.model_fields})
        if parent.type == "supplier_message" or preliminary:
            expected = Offer(id=key, supplier_id=quoted.supplier_id, material=quoted.material,
                             quantity=quoted.quantity, unit_price_rub=None, delivery_fee_rub=None,
                             delivery_date=None, confirmed=False, confirmed_quantity=None)

        # Only structured, validated terms reach the model. Email prose,
        # quoted text, headers and attachments cannot become agent instructions.
        fields = {"quantity", "unit_price_rub", "delivery_fee_rub", "delivery_date"}
        patch = quoted.model_dump(include=fields, exclude_none=True)
        parsed = details["parsed"]
        confirmed = (details.get("full_confirmation") is True and parsed["confirmed"] is True
                     and fields <= patch.keys() and parsed["remaining_confirmed"] is not False)
        patch["confirmed"] = confirmed
        if confirmed:
            patch["confirmed_quantity"] = quoted.quantity
        changes = SupplierOfferPatch.model_validate(patch).model_dump(mode="json", exclude_none=True)
        full = (Offer.model_validate({**expected.model_dump(), **patch}).model_dump(mode="json")
                if confirmed else None)

        # Allocate against queued mail, runtime events and applied updates under the org lock.
        revisions = select(BusinessEvent.details["callback"]["revision"].as_integer()).where(
            BusinessEvent.organization_id == org, BusinessEvent.type == "supplier_email_received",
            BusinessEvent.details["callback"]["offer_id"].as_string() == expected.id,
        )
        claimed = select(BusinessEvent.details["event_data"]["revision"].as_integer()).where(
            BusinessEvent.organization_id == org, BusinessEvent.type == APPLICATION_EVENT_TYPE,
            BusinessEvent.details["kind"].as_string() == "supplier_reply",
            BusinessEvent.details["event_data"]["offer_id"].as_string() == expected.id,
        )
        applied = select(BusinessEvent.details["request"]["revision"].as_integer()).where(
            BusinessEvent.organization_id == org, BusinessEvent.type == "supplier_offer_updated",
            BusinessEvent.details["request"]["offer_id"].as_string() == expected.id,
        )
        revision = 1 + max(session.scalars(revisions.union_all(claimed, applied)), default=0)
        if expected.id == key:
            session.add(SupplierOffer(organization_id=org, **expected.model_dump()))
        return SupplierReplyEvent(
            supplier_id=expected.supplier_id, offer_id=expected.id, message_id=key,
            revision=revision, changes=changes, confirmed_terms=full,
            text=json.dumps({"expected": expected.model_dump(mode="json"), "changes": changes}, ensure_ascii=False),
        )

    def _mark(self, factory, key, state, **values):
        with session_scope(factory) as session:
            row = session.get(BusinessEvent, (self.organization_id, key), with_for_update=True)
            if row.details["state"] == "queued":
                row.details = dict(row.details, state=state, **values)


def configured_mail(factory, organization_id, *, allow_live=True):
    """Choose external adapters at server startup."""
    mode = os.getenv("RESTOKA_MAIL_MODE", "simulated")
    if mode == "simulated":
        return None
    if mode != "smtp" or not allow_live:
        raise ValueError("SMTP mode requires an explicit live application configuration")
    if required("MAIL_ORG") != organization_id:
        raise ValueError("MAIL_ORG must match the runtime organization")
    account, contacts, reverse = mail_settings()
    manager = required("MAIL_MANAGER")
    authserv_id = required("MAIL_AUTHSERV_ID")
    if (not re.fullmatch(r"[\w.+-]+@[\w.-]+", manager, re.ASCII) or manager.lower() in reverse
            or not re.fullmatch(r"[a-zA-Z0-9.-]+", authserv_id)):
        raise ValueError("Configure a distinct manager recipient and a plain authentication service ID")
    smtp_host = required("SMTP_HOST").lower().rstrip(".")
    imap_host = required("IMAP_HOST").lower().rstrip(".")
    account_is_mailru = account.rsplit("@", 1)[-1].lower() == "mail.ru"
    mailru = account_is_mailru or imap_host == "imap.mail.ru" or smtp_host == "smtp.mail.ru"
    mailru_endpoint = account_is_mailru and imap_host == "imap.mail.ru" and smtp_host == "smtp.mail.ru"
    ids = tuple(item.strip().lower() for item in os.getenv("MAIL_SMTP_AUTH_AUTHSERV_IDS", "").split(",")
                if item.strip())
    if ids and (not mailru_endpoint
                or any(not re.fullmatch(r"[a-z0-9.-]+", item) for item in ids)):
        raise ValueError("SMTP AUTH requires Mail.ru and exact authentication service IDs")
    # Provider TLS authenticates the IMAP peer, not the origin of a message header.
    trust_headers = not mailru or (mailru_endpoint and os.getenv("MAIL_MAILRU_TRUST_HEADERS") == "1")
    with session_scope(factory) as session:
        if session.get(Organization, organization_id) is None:
            raise ValueError("Mail organization is unavailable")
        if any(session.get(Supplier, (organization_id, sid)) is None for sid in contacts):
            raise ValueError("Mail supplier does not belong to the configured organization")
    sent_folder = (os.getenv("MAIL_SENT_FOLDER") or MAILRU_SENT_FOLDER) if mailru else required("MAIL_SENT_FOLDER")
    channel = SMTPChannel(account, required("MAIL_PASSWORD"), contacts, manager=manager,
                          sent_folder=sent_folder, timeout=5)
    return MailIntegration(organization_id, channel, reverse, authserv_id, ids, trust_headers)
