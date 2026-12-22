"""Explicit, single-organization supplier mail CLI. See docs/mail.md."""
import argparse
import imaplib
import json
import os
import re
import smtplib
import ssl
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser, BytesParser
from email.utils import format_datetime, parsedate_to_datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter
from sqlalchemy import and_, or_, select

from baseline.parsing import NormalizedRequest, ParsedCommand, parse_supplier_message
from baseline.workflows import BaselineWorkflows
from database.database import make_engine, make_session_factory, session_scope
from database.models import BusinessEvent, Inventory, Organization, OrganizationPolicy, Supplier, SupplierOffer
from common.schemas import Quantity, SupplierOffer as Offer
from runtime.mail_extraction import explicitly_divisible, queue_extraction, requires_extraction, save_options, simple_terms
from tools import planning, queries
from tools.actions import _event_id
from tools.external import MessageReceipt, send_supplier_message
from tools.review_display import review_display


class SMTPChannel:
    def __init__(self, account, password, contacts, *, manager=None, sent_folder=None, timeout=30):
        self.account = account
        self.password = password
        self.contacts = contacts
        self.host = os.getenv("SMTP_HOST")
        self.manager = manager
        self.sent_folder = sent_folder
        self.timeout = timeout
        config = [account, self.host, os.getenv("IMAP_HOST"), contacts, manager]
        self.transport_id = "smtp:" + sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()

    def recipient(self, request):
        if request.get("purpose") == "daily_review":
            if not self.manager or request["destination"] != "manager":
                raise ValueError("Manager recipient is not configured")
            return self.manager
        return self.contacts[request["destination"]]

    def validate_request(self, request):
        recipient = self.recipient(request).casefold()
        body = request["body"].casefold()
        secrets = [self.password, *(os.getenv(name) for name in (
            "RESTOKA_LLM_API_KEY", "DIGITALOCEAN_TOKEN", "DIGITAL_OCEAN_API_KEY",
            "LANGFUSE_SECRET_KEY", "RESTOKA_TELEMETRY_HASH_KEY", "POSTGRES_PASSWORD",
        ))]
        if any(value.casefold() in body for value in secrets if value and len(value) >= 8):
            raise ValueError("Restricted credential in message")
        if request.get("purpose") == "supplier_message":
            parent = request.get("in_reply_to")
            if parent is not None and not re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", parent):
                raise ValueError("Invalid reference for supplier message")
            unrelated = [*self.contacts.values(), self.manager]
            if any(address.casefold() in body for address in unrelated
                   if address and address.casefold() != recipient):
                raise ValueError("Unrelated recipient address in supplier message")

    def reference(self, org, key, request):
        identity = [org, key, self.account, self.recipient(request), request["body"]]
        digest = sha256(json.dumps(identity).encode()).hexdigest()
        return f"<restoka.{digest}@{self.account.split('@')[1]}>"

    def send(self, org, key, request, now):
        self.validate_request(request)
        if not self.host:
            raise ValueError("SMTP_HOST is missing")
        msg = EmailMessage()
        msg["From"] = self.account
        msg["To"] = self.recipient(request)
        msg["Subject"] = {
            "daily_review": "Restoka — ежедневное ревью",
            "order_submission": "Restoka — заказ поставщику",
        }.get(request.get("purpose"), "Restoka — запрос условий поставки")
        msg["Message-ID"] = self.reference(org, key, request)
        if parent := request.get("in_reply_to"):
            msg["In-Reply-To"] = parent
        msg["Date"] = format_datetime(now)
        body = request["body"]
        if request.get("purpose") == "daily_review" and isinstance(request.get("report_date"), str):
            display = review_display(body, date.fromisoformat(request["report_date"]))
            if display.analysis.startswith("Ежедневное ревью за ") and display.technical is not None:
                body = display.analysis.replace("**", "")
                if display.completeness:
                    body += f"\n\n{display.completeness}."
        msg.set_content(body)
        with smtplib.SMTP_SSL(self.host, 465, timeout=self.timeout, context=ssl.create_default_context()) as client:
            client.login(self.account, self.password)
            client.send_message(msg)
        return MessageReceipt(operation_id=key, status="sent", sent_at=now,
                              reference=msg["Message-ID"])

    def lookup(self, org, key, request, now):
        if self.sent_folder:
            reference = self.reference(org, key, request)
            candidates = sent_candidates(self, self.sent_folder, reference)
            if len(candidates) == 1:
                headers = candidates[0]
                if all(len(headers.get_all(name, [])) == 1 for name in ("Message-ID", "From", "To", "Date")):
                    try:
                        stamp = parsedate_to_datetime(str(headers["Date"]))
                    except (ValueError, TypeError, OverflowError):
                        stamp = None
                    if (str(headers["Message-ID"]) == reference
                            and str(headers["From"]).lower() == self.account.lower()
                            and str(headers["To"]).lower() == self.recipient(request).lower()
                            and stamp is not None and stamp.utcoffset() is not None and stamp <= now):
                        return MessageReceipt(operation_id=key, status="sent", sent_at=stamp, reference=reference)
        return MessageReceipt(operation_id=key, status="unknown")


MAILRU_SENT_FOLDER = "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-"


def authenticated_sender(msg, address, authserv_id, *, smtp_auth_ids=()):
    """Evaluate results only from the explicitly trusted ingress identifiers."""
    domain = address.rsplit("@", 1)[-1].lower()
    dmarc_id = authserv_id.lower()
    smtp_auth_ids = {item.lower() for item in smtp_auth_ids}
    trusted = []
    for header in msg.get_all("Authentication-Results", []):
        service, _, results = str(header).partition(";")
        service = re.sub(r"\([^()]*\)", " ", service).strip().lower()
        if service == dmarc_id or service in smtp_auth_ids:
            trusted.append((service, results))
    if len(trusted) != 1:
        return False
    service, results = trusted[0]
    if len(results) > 8192 or chr(92) in results:
        return False
    previous = None
    while results != previous:
        previous = results
        results = re.sub(r"\([^()]*\)", " ", results)
    if any(ch in results for ch in '()"'):
        return False
    methods = [part.strip().lower() for part in results.split(";")]
    auth = [part for part in methods if re.match(r"auth\s*(?:=|/)", part)]
    if domain == "mail.ru" and service in smtp_auth_ids and auth:
        if len(auth) != 1 or not (match := re.fullmatch(r"auth\s*=\s*pass\s+(.+)", auth[0])):
            return False
        fields = re.findall(r"(smtp\.(?:auth|mailfrom))\s*=\s*([^\s]+)", match[1])
        return (len(fields) == 2 and dict(fields) == {"smtp.auth": address.lower(), "smtp.mailfrom": address.lower()}
                and re.fullmatch(r"(?:smtp\.(?:auth|mailfrom)\s*=\s*[^\s]+\s*){2}", match[1]) is not None)
    if service != dmarc_id:
        return False
    # DMARC aligns domains. On Mail.ru it does not identify a particular mailbox.
    if domain == "mail.ru":
        return False
    dmarc = [part for part in methods if re.match(r"dmarc\s*=", part)]
    return len(dmarc) == 1 and re.fullmatch(
        r"dmarc\s*=\s*pass\s+header\.from\s*=\s*" + re.escape(domain), dmarc[0],
    ) is not None


def _conflicting_authentication(msg, address, trusted_ids):
    seen = set()
    for header in msg.get_all("Authentication-Results", []):
        service, _, results = str(header).lower().partition(";")
        service = service.strip()
        if service in trusted_ids:
            if service in seen or re.search(r"\b(?:auth|dmarc)\s*=\s*(?:fail|permerror)\b", results):
                return True
            seen.add(service)
        if re.search(r"(?:^|;)\s*auth\s*=\s*pass\b", results):
            identities = re.findall(r"\bsmtp\.(?:auth|mailfrom)\s*=\s*([^\s;]+)", results)
            if any(identity != address for identity in identities):
                return True
    return len(seen) > 1


def _reply_identity(msg, contacts):
    if any(len(msg.get_all(h, [])) != 1 for h in ("From", "Message-ID", "In-Reply-To")):
        return None
    sender = msg["From"]
    if msg["Message-ID"].defects or not re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", str(msg["Message-ID"])):
        return None
    if sender.defects or len(sender.addresses) != 1:
        return None
    address = sender.addresses[0].addr_spec.lower()
    supplier = contacts.get(address)
    if not supplier or msg.get("Auto-Submitted", "no").lower() != "no":
        return None
    parent = str(msg["In-Reply-To"]).strip()
    if not re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", parent):
        return None
    return address, supplier, parent


def ingest(session, org, contacts, raw, now, *, authserv_id=None, transport_id=None, smtp_auth_ids=(),
           trust_headers=True, extract_complex=False, reprocess_id=None, retry_id=None):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    if (identity := _reply_identity(msg, contacts)) is None:
        return
    address, supplier, parent = identity
    organization = session.get(Organization, org, with_for_update=True)
    if organization is None:
        return
    linked = and_(BusinessEvent.type == "supplier_message",
                  BusinessEvent.details["request"]["destination"].as_string() == supplier)
    if transport_id:
        linked = or_(linked, and_(BusinessEvent.type == "order_submission",
                                 BusinessEvent.details["payload"]["supplier_id"].as_string() == supplier))
    query = select(BusinessEvent).where(
        BusinessEvent.organization_id == org, linked,
        BusinessEvent.details["receipt"]["reference"].as_string() == parent,
        BusinessEvent.details["state"].as_string().in_(["sent", "delivered"]),
    )
    if transport_id:
        query = query.where(BusinessEvent.details["transport_id"].as_string() == transport_id)
    parents = session.scalars(query.limit(2).with_for_update()).all()
    if len(parents) != 1:
        return
    event = parents[0]
    identity_hash = sha256(json.dumps([supplier, str(msg["Message-ID"])]).encode()).hexdigest()
    key, preview_key = "mail-" + identity_hash, "mail-preview-" + identity_hash
    authenticated = bool(authserv_id and trust_headers and authenticated_sender(
        msg, address, authserv_id, smtp_auth_ids=smtp_auth_ids))
    if authserv_id and _conflicting_authentication(msg, address, {authserv_id.lower(), *smtp_auth_ids}):
        review_key = "mail-rejected-" + identity_hash
        if not session.get(BusinessEvent, (org, review_key)):
            session.add(BusinessEvent(
                organization_id=org, id=review_key, type="supplier_email_review_required",
                date=now.astimezone(ZoneInfo(organization.timezone)).date(),
                details={"state": "rejected", "reason": "conflicting_identity", "supplier_id": supplier,
                         "message_id": str(msg["Message-ID"]), "request_event": event.id,
                         "occurred_at": now.isoformat(), "transport_id": transport_id},
            ))
        return
    verified_copy = session.get(BusinessEvent, (org, key))
    if verified_copy is not None and not authenticated:
        return
    if authserv_id and not authenticated:
        key = preview_key
    previous = session.get(BusinessEvent, (org, key))
    retry_failed = key == retry_id
    restore = (previous is not None and extract_complex and (key == reprocess_id or retry_failed)
               and previous.type == "supplier_email_received"
               and previous.details.get("state") == "review"
               and previous.details.get("reason") == "incomplete_or_ambiguous_terms"
               and previous.details.get("request_event") == event.id
               and previous.details.get("transport_id") == transport_id
               and previous.details.get("sender") == address
               and previous.details.get("sender_verified") is authenticated
               and session.get(SupplierOffer, (org, key)) is None)
    if previous is not None and not restore:
        return
    part = msg.get_body(preferencelist=("plain",))
    body = part.get_content().replace("\x00", "") if part and part.get_content_type() == "text/plain" else ""
    fresh = re.split(r"(?m)^\s*(?:>|On .*wrote:|.*писал\(а\):|-----Original Message)", body)[0]
    zone = organization.timezone
    materials = list(session.scalars(select(Inventory.material).where(Inventory.organization_id == org)))
    stamp = datetime.fromisoformat(previous.details["occurred_at"]) if restore else now
    try:
        sent = parsedate_to_datetime(msg["Date"])
        if sent.tzinfo and (not authserv_id or sent <= stamp):
            stamp = sent
    except (TypeError, ValueError, OverflowError):
        pass
    parsed = parse_supplier_message(fresh, materials, stamp, zone)
    complex_reply = bool(authserv_id and requires_extraction(parsed, fresh))
    terms = simple_terms(parsed, fresh) if authserv_id and event.type == "supplier_message" and not complex_reply else None
    if authserv_id and event.type == "supplier_message" and terms is None and parsed.available is not False:
        complex_reply = True
    if restore:
        parsed_fields = json.loads(json.dumps(asdict(parsed), default=str))
        if (complex_reply and previous.details.get("parsed") == parsed_fields
                and queue_extraction(session, org, key, event, fresh, now,
                                     received_at=previous.details["occurred_at"], retry_failed=retry_failed)):
            previous.details = dict(previous.details, state="extract_pending")
            return key
        return
    if authenticated and (preview := session.get(BusinessEvent, (org, preview_key))):
        if not complex_reply or preview.details.get("state") not in ("extracted", "extract_pending"):
            preview.details = dict(preview.details, state="superseded")
    details = dict(supplier_id=supplier, sender=address, message_id=str(msg["Message-ID"]),
                   request_event=event.id, occurred_at=now.isoformat(),
                   parsed=json.loads(json.dumps(asdict(parsed), default=str)), state="review")
    if authserv_id:
        first_line = next((line.strip() for line in fresh.splitlines() if line.strip()), "")
        explicit = bool(re.match(r"^(?:подтверждаем\b|we confirm\b)", first_line, re.I))
        details.update(state="authenticated" if authenticated else "preliminary", transport_id=transport_id,
                       sender_verified=authenticated,
                       divisibility_verified=explicitly_divisible(fresh) and not complex_reply,
                       full_confirmation=authenticated and explicit
                       and parse_supplier_message(first_line, materials, stamp, zone) == parsed)
        details["initial_snapshot"] = {field: details[field] for field in (
            "supplier_id", "message_id", "request_event", "occurred_at", "sender_verified", "state",
        )}
    else:
        details["text"] = body
    source = BusinessEvent(organization_id=org, id=key, type="supplier_email_received",
                           date=now.astimezone(ZoneInfo(zone)).date(), details=details)
    session.add(source)
    if complex_reply:
        queued = extract_complex and queue_extraction(session, org, key, event, fresh, now)
        source.details = dict(details, state="extract_pending" if queued else "review",
                              reason="incomplete_or_ambiguous_terms")
    elif terms and terms["fixed"]:
        save_options(session, org, source, source.id, [terms])
    return key


def accept(session, org, key):
    event = session.get(BusinessEvent, (org, key), with_for_update=True)
    if not event or event.type != "supplier_email_received":
        raise ValueError("Unknown reply")
    data = event.details
    if data["state"] == "accepted":
        return
    if data.get("transport_id"):
        raise ValueError("Integrated replies must be reconciled with the application event")
    if data["state"] != "review":
        raise ValueError("Reply is not awaiting review")
    offer = parsed_offer(session, org, key, data)
    session.add(SupplierOffer(organization_id=org, **offer.model_dump()))
    event.details = dict(data, state="accepted")


def parsed_offer(session, org, key, data):
    p = data["parsed"]
    if (p["uncertain"] or p["ambiguities"] or p["available"] is False
            or not p["material"] or not p["quantity"]):
        raise ValueError("Incomplete, negative or ambiguous reply")
    if not session.get(Inventory, (org, p["material"])):
        raise ValueError("Material is no longer in inventory")
    fields = {k: p[k] for k in ("material", "quantity", "unit_price_rub",
                                "delivery_fee_rub", "delivery_date")}
    offer = Offer.model_validate_json(json.dumps(dict(fields, id=key, supplier_id=data["supplier_id"],
                                                      confirmed=False, confirmed_quantity=None)))
    if offer.quantity <= 0:
        raise ValueError("Expected positive quantity")
    return offer


MAX_INBOX_MESSAGE_BYTES = 2 * 1024 * 1024
_INBOX_HEADERS = "(BODY.PEEK[HEADER.FIELDS (FROM MESSAGE-ID IN-REPLY-TO AUTO-SUBMITTED)])"
_SENT_HEADERS = "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM TO DATE)])"


def _search_uids(box, *criteria):
    status, rows = box.uid("search", None, *criteria)
    if status != "OK" or not rows or not isinstance(rows[0], bytes):
        raise RuntimeError("IMAP search failed")
    uids = rows[0].split()
    if any(not uid.isdigit() or uid == b"0" for uid in uids):
        raise RuntimeError("Invalid IMAP UID search response")
    return dict.fromkeys(uids)


def _fetch_literal(box, uid, fields):
    status, rows = box.uid("fetch", uid, fields)
    literals = [row[1] for row in (rows or ()) if isinstance(row, tuple) and len(row) == 2]
    if status != "OK" or len(literals) != 1 or not isinstance(literals[0], bytes):
        raise RuntimeError("IMAP fetch failed")
    return literals[0]


def poll(factory, org, account, password, contacts, *, authserv_id=None, transport_id=None, timeout=30,
         smtp_auth_ids=(), trust_headers=True, extract_complex=False, reprocess_id=None, retry_id=None):
    with imaplib.IMAP4_SSL(os.environ["IMAP_HOST"], timeout=timeout,
                           ssl_context=ssl.create_default_context()) as box:
        box.login(account, password)
        if box.select("INBOX", readonly=True)[0] != "OK":
            raise RuntimeError("Cannot select INBOX")
        limit = MAX_INBOX_MESSAGE_BYTES + 1
        for uid in _search_uids(box, "SMALLER", str(limit)):
            try:
                raw_headers = _fetch_literal(box, uid, _INBOX_HEADERS)
                if len(raw_headers) > MAX_INBOX_MESSAGE_BYTES:
                    continue
                headers = BytesHeaderParser(policy=policy.default).parsebytes(raw_headers)
                if _reply_identity(headers, contacts) is None:
                    continue
                raw = _fetch_literal(box, uid, f"(BODY.PEEK[]<0.{limit}>)")
                if len(raw) > MAX_INBOX_MESSAGE_BYTES:
                    continue
                with session_scope(factory) as session:
                    key = ingest(session, org, contacts, raw, datetime.now(timezone.utc),
                                 authserv_id=authserv_id, transport_id=transport_id,
                                 smtp_auth_ids=smtp_auth_ids, trust_headers=trust_headers,
                                 extract_complex=extract_complex, reprocess_id=reprocess_id, retry_id=retry_id)
                if key and not authserv_id:
                    print(key)
            except (ValueError, LookupError, OverflowError, TypeError, IndexError) as exc:
                print(f"Skipped UID {uid!r}: {type(exc).__name__}")


class MailTools:
    """Narrow live gateway. No order, review or approval operations."""

    def __init__(self, factory, org, now, channel):
        self.factory, self.org, self.now, self.channel = factory, org, now, channel

    def call(self, name, args=None):
        params = dict(args or {})
        if name == "send_supplier_message" and self.channel is not None:
            return send_supplier_message(self.factory, self.org, now=self.now,
                                         channel=self.channel, **params)
        readers = {"get_inventory": queries.get_inventory,
                   "get_supplier_offers": queries.get_supplier_offers,
                   "compare_suppliers": planning.compare_suppliers}
        if name not in readers:
            raise ValueError("Unsupported mail tool")
        if name == "compare_suppliers":
            params["quantity"] = Decimal(params["quantity"])
            for field in ("as_of", "required_by"):
                params[field] = date.fromisoformat(params[field])
        with session_scope(self.factory) as session:
            return readers[name](session, self.org, **params)


def workflow(factory, org, material, operation, channel=None):
    now = datetime.now(timezone.utc)
    with session_scope(factory) as session:
        record = session.get(Organization, org)
        if not record:
            raise ValueError("Unknown MAIL_ORG")
        zone = record.timezone
    ctx = SimpleNamespace(organization_id=org, now=now, timezone=zone,
                          tools=MailTools(factory, org, now, channel))
    request = NormalizedRequest("user_message", operation, {"material": material}, "")
    return BaselineWorkflows(ctx, request)


def init_demo(factory, org):
    if org != "mail-demo":
        raise ValueError("init-demo requires MAIL_ORG=mail-demo")
    with session_scope(factory) as session:
        if session.get(Organization, org):
            raise ValueError("Demo organization already exists, nothing changed")
        session.add(Organization(id=org, timezone="Europe/Moscow"))
        session.flush()
        session.add(Supplier(organization_id=org, id="sup", approved=False))
        session.add(Inventory(organization_id=org, material="масло", quantity=1,
                              as_of=datetime.now(ZoneInfo("Europe/Moscow")).date()))
        session.add(OrganizationPolicy(organization_id=org, automatic_ordering_enabled=False,
                                       mandatory_human_approval=True))


def sent_candidates(channel, folder, reference):
    with imaplib.IMAP4_SSL(os.environ["IMAP_HOST"], timeout=channel.timeout,
                           ssl_context=ssl.create_default_context()) as box:
        box.login(channel.account, channel.password)
        if box.select(folder, readonly=True)[0] != "OK":
            raise ValueError("Cannot open MAIL_SENT_FOLDER")
        candidates = []
        for uid in _search_uids(box, "ALL"):
            raw_headers = _fetch_literal(box, uid, _SENT_HEADERS)
            headers = BytesHeaderParser(policy=policy.default).parsebytes(raw_headers)
            if reference in map(str, headers.get_all("Message-ID", [])):
                candidates.append(headers)
        return candidates


def check_sent(factory, org, operation, channel, folder):
    """Report evidence to the operator. A Sent copy alone cannot prove delivery."""
    key = _event_id("supplier_message", operation)
    with session_scope(factory) as session:
        row = session.get(BusinessEvent, (org, key))
        if not row or row.type != "supplier_message":
            raise ValueError("Unknown message operation")
        details = row.details
    request = details["request"]
    ref = (details.get("receipt") or {}).get("reference") or channel.reference(org, key, request)
    candidates = sent_candidates(channel, folder, ref)
    return {"operation": operation, "state": details["state"], "reference": ref,
            "sent_candidates": len(candidates), "delivery_verified": False}


def required(name):
    value = os.getenv(name)
    if not value:
        raise ValueError(f"Set {name}")
    return value


def mail_settings():
    account = required("MAIL_ACCOUNT")
    try:
        contacts = json.loads(required("MAIL_SUPPLIERS"))
    except json.JSONDecodeError:
        raise ValueError("Invalid MAIL_SUPPLIERS JSON") from None
    if not isinstance(contacts, dict) or not contacts or not all(
            isinstance(a, str) and re.fullmatch(r"[\w.+-]+@[\w.-]+", a, re.ASCII)
            for a in [account, *contacts.values()]):
        raise ValueError("Use plain email addresses")
    reverse = {addr.lower(): sid for sid, addr in contacts.items()}
    if len(reverse) != len(contacts) or account.lower() in reverse:
        raise ValueError("Use distinct buyer and supplier addresses")
    return account, contacts, reverse


def check_connections(factory, org, account, password, contacts):
    """Validate all three connections without sending mail or modifying the inbox."""
    with session_scope(factory) as session:
        if not session.get(Organization, org) or not session.get(OrganizationPolicy, org):
            raise ValueError("Missing organization or purchasing policy")
        if any(not session.get(Supplier, (org, sid)) for sid in contacts):
            raise ValueError("Unknown supplier in MAIL_SUPPLIERS")
    with smtplib.SMTP_SSL(required("SMTP_HOST"), 465, timeout=30,
                          context=ssl.create_default_context()) as client:
        client.login(account, password)
    with imaplib.IMAP4_SSL(required("IMAP_HOST"), timeout=30,
                           ssl_context=ssl.create_default_context()) as box:
        box.login(account, password)
        if box.select("INBOX", readonly=True)[0] != "OK":
            raise ValueError("Cannot open INBOX")
    print("PostgreSQL, SMTP, IMAP OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    send = commands.add_parser("send")
    for field in ("supplier", "operation", "text"):
        send.add_argument(field)
    quote = commands.add_parser("request", help="Prepare a baseline quote request")
    quote.add_argument("supplier")
    quote.add_argument("operation")
    quote.add_argument("--send", action="store_true", help="Send via SMTP instead of preview")
    for cmd in (quote, commands.add_parser("compare")):
        cmd.add_argument("material")
        cmd.add_argument("quantity")
        cmd.add_argument("deadline", type=date.fromisoformat)
    commands.add_parser("check-sent").add_argument("operation")
    for name in ("init-demo", "check", "poll", "review"):
        commands.add_parser(name)
    for name in ("accept", "reject"):
        commands.add_parser(name).add_argument("key")
    args = parser.parse_args()
    org = required("MAIL_ORG")
    engine = make_engine()
    factory = make_session_factory(engine)
    if args.action == "init-demo":
        init_demo(factory, org)
        print("mail-demo / sup / масло")
        return
    if args.action in ("review", "accept", "reject"):
        with session_scope(factory) as session:
            if args.action == "accept":
                accept(session, org, args.key)
            elif args.action == "reject":
                row = session.get(BusinessEvent, (org, args.key), with_for_update=True)
                if (not row or row.type not in ("supplier_email_received", "supplier_email_review_required")
                        or row.details["state"] != "review"):
                    raise ValueError("No pending reply with this ID")
                row.details = dict(row.details, state="rejected")
            else:
                for row in session.scalars(select(BusinessEvent).filter_by(
                        organization_id=org).where(BusinessEvent.type.in_(
                            ("supplier_email_received", "supplier_email_review_required")))):
                    if row.details["state"] == "review":
                        print(row.id, json.dumps(row.details, ensure_ascii=False))
        if args.action != "review":
            print(args.key, args.action)
        return
    if args.action in ("request", "compare"):
        quantity = TypeAdapter(Quantity).validate_python(args.quantity)
        if quantity <= 0:
            raise ValueError("Expected positive quantity")
        if args.action == "compare":
            result = workflow(factory, org, args.material, "compare").compare_suppliers(
                ParsedCommand("compare_suppliers", quantity=quantity, date_to=args.deadline))
            print(result.model_dump_json())
            if "comparison" not in result.facts:
                raise SystemExit(1)
            return
    account, contacts, reverse = mail_settings()
    if args.action == "check":
        check_connections(factory, org, account, required("MAIL_PASSWORD"), contacts)
        return
    if args.action == "poll":
        if (os.getenv("RESTOKA_MAIL_MODE") == "smtp" or account.rsplit("@", 1)[-1].lower() == "mail.ru"
                or os.getenv("IMAP_HOST", "").lower().rstrip(".") == "imap.mail.ru"):
            parser.error("Use the configured scheduler to poll integrated inboxes")
        required("IMAP_HOST")
        poll(factory, org, account, required("MAIL_PASSWORD"), reverse)
        return
    if args.action == "check-sent":
        required("IMAP_HOST")
        channel = SMTPChannel(account, required("MAIL_PASSWORD"), contacts)
        print(json.dumps(check_sent(factory, org, args.operation, channel, required("MAIL_SENT_FOLDER"))))
        return
    if args.supplier not in contacts:
        parser.error("Unknown supplier address")
    channel = None
    if args.action == "send" or args.send:
        from database.stand import check_stand, is_clean_database

        required("SMTP_HOST")
        channel = SMTPChannel(account, required("MAIL_PASSWORD"), contacts)
        if is_clean_database(engine.url.database):
            check_stand(factory, org, "smtp", clean=True)
    if args.action == "request":
        result = workflow(factory, org, args.material, args.operation, channel).request_quote(
            args.supplier, args.material, quantity, args.deadline, preview=not args.send)
        print(json.dumps({"to": contacts[args.supplier], "result": result.model_dump(mode="json")}, ensure_ascii=False))
        if ("delivery" if args.send else "draft") not in result.facts:
            raise SystemExit(1)
        return
    result = send_supplier_message(factory, org, supplier_id=args.supplier, text=args.text,
        operation_id=args.operation, now=datetime.now(timezone.utc), channel=channel)
    print(result.model_dump_json())
    if not result.ok:
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, LookupError) as exc:
        raise SystemExit(str(exc)) from None
    except (imaplib.IMAP4.error, OSError, RuntimeError) as exc:
        raise SystemExit(f"Mail connection failed ({type(exc).__name__})") from None
