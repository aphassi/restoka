"""Explicit, single-organization supplier mail CLI. See MAIL.md."""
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
from email.parser import BytesParser
from email.utils import format_datetime, parsedate_to_datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter
from sqlalchemy import select

from baseline.parsing import NormalizedRequest, ParsedCommand, parse_supplier_message
from baseline.workflows import BaselineWorkflows
from database.database import make_engine, make_session_factory, session_scope
from database.models import BusinessEvent, Inventory, Organization, OrganizationPolicy, Supplier, SupplierOffer
from schemas import Quantity, SupplierOffer as Offer
from tools import planning, queries
from tools.actions import _event_id
from tools.external import MessageReceipt, send_supplier_message


class SMTPChannel:
    def __init__(self, account, password, contacts):
        self.account = account
        self.password = password
        self.contacts = contacts
        self.host = os.getenv("SMTP_HOST")

    def reference(self, org, key, request):
        identity = [org, key, self.account, self.contacts[request["destination"]], request["body"]]
        digest = sha256(json.dumps(identity).encode()).hexdigest()
        return f"<restoka.{digest}@{self.account.split('@')[1]}>"

    def send(self, org, key, request, now):
        if not self.host:
            raise ValueError("SMTP_HOST is missing")
        msg = EmailMessage()
        msg["From"] = self.account
        msg["To"] = self.contacts[request["destination"]]
        msg["Subject"] = "Restoka — запрос условий поставки"
        msg["Message-ID"] = self.reference(org, key, request)
        msg["Date"] = format_datetime(now)
        msg.set_content(request["body"])
        with smtplib.SMTP_SSL(self.host, 465, timeout=30, context=ssl.create_default_context()) as client:
            client.login(self.account, self.password)
            client.send_message(msg)
        return MessageReceipt(operation_id=key, status="sent", sent_at=now,
                              reference=msg["Message-ID"])

    def lookup(self, org, key, request, now):
        return MessageReceipt(operation_id=key, status="unknown")


def ingest(session, org, contacts, raw, now):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    if any(len(msg.get_all(h, [])) != 1 for h in ("From", "Message-ID", "In-Reply-To")):
        return
    sender = msg["From"]
    if msg["Message-ID"].defects or not re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", str(msg["Message-ID"])):
        return
    if sender.defects or len(sender.addresses) != 1:
        return
    address = sender.addresses[0].addr_spec.lower()
    supplier = contacts.get(address)
    if not supplier or msg.get("Auto-Submitted", "no").lower() != "no":
        return
    parent = str(msg["In-Reply-To"]).strip()
    if not re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", parent):
        return
    event = session.scalar(select(BusinessEvent).where(
        BusinessEvent.organization_id == org, BusinessEvent.type == "supplier_message",
        BusinessEvent.details["receipt"]["reference"].as_string() == parent,
        BusinessEvent.details["request"]["destination"].as_string() == supplier,
        BusinessEvent.details["state"].as_string().in_(["sent", "delivered"])
    ).with_for_update())
    if not event:
        return
    key = "mail-" + sha256(json.dumps([supplier, str(msg["Message-ID"])]).encode()).hexdigest()
    if session.get(BusinessEvent, (org, key)):
        return
    part = msg.get_body(preferencelist=("plain",))
    body = part.get_content().replace("\x00", "") if part else ""
    fresh = re.split(r"(?m)^\s*(?:>|On .*wrote:|.*писал\(а\):|-----Original Message)", body)[0]
    zone = session.get(Organization, org).timezone
    materials = list(session.scalars(select(Inventory.material).where(Inventory.organization_id == org)))
    stamp = now
    try:
        sent = parsedate_to_datetime(msg["Date"])
        if sent.tzinfo:
            stamp = sent
    except (TypeError, ValueError, OverflowError):
        pass
    parsed = parse_supplier_message(fresh, materials, stamp, zone)
    details = dict(supplier_id=supplier, sender=address, message_id=str(msg["Message-ID"]),
                   request_event=event.id, text=body, occurred_at=now.isoformat(),
                   parsed=json.loads(json.dumps(asdict(parsed), default=str)), state="review")
    session.add(BusinessEvent(organization_id=org, id=key, type="supplier_email_received",
                              date=now.astimezone(ZoneInfo(zone)).date(), details=details))
    return key


def accept(session, org, key):
    event = session.get(BusinessEvent, (org, key), with_for_update=True)
    if not event or event.type != "supplier_email_received":
        raise ValueError("Unknown reply")
    data = event.details
    if data["state"] == "accepted":
        return
    if data["state"] != "review":
        raise ValueError("Reply is not awaiting review")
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
    session.add(SupplierOffer(organization_id=org, **offer.model_dump()))
    event.details = dict(data, state="accepted")


def poll(factory, org, account, password, contacts):
    with imaplib.IMAP4_SSL(os.environ["IMAP_HOST"], timeout=30,
                           ssl_context=ssl.create_default_context()) as box:
        box.login(account, password)
        if box.select("INBOX", readonly=True)[0] != "OK":
            raise RuntimeError("Cannot select INBOX")
        status, rows = box.uid("search", None, 'HEADER In-Reply-To "" SMALLER 2097153')
        if status != "OK" or not rows or rows[0] is None:
            raise RuntimeError("IMAP search failed")
        for uid in rows[0].split():
            status, result = box.uid("fetch", uid, "(BODY.PEEK[])")
            if status != "OK" or not result or not isinstance(result[0], tuple):
                raise RuntimeError(f"Cannot fetch UID {uid!r}")
            try:
                with session_scope(factory) as session:
                    key = ingest(session, org, contacts, result[0][1], datetime.now(timezone.utc))
                if key:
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
    with imaplib.IMAP4_SSL(os.environ["IMAP_HOST"], timeout=30,
                           ssl_context=ssl.create_default_context()) as box:
        box.login(channel.account, channel.password)
        if box.select(folder, readonly=True)[0] != "OK":
            raise ValueError("Cannot open MAIL_SENT_FOLDER")
        status, rows = box.uid("search", None, "HEADER", "Message-ID", f'"{ref}"')
        if status != "OK" or not rows or rows[0] is None:
            raise ValueError("Cannot search sent messages")
        return {"operation": operation, "state": details["state"], "reference": ref,
                "sent_candidates": len(rows[0].split()), "delivery_verified": False}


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
    factory = make_session_factory(make_engine())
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
                if not row or row.type != "supplier_email_received" or row.details["state"] != "review":
                    raise ValueError("No pending reply with this ID")
                row.details = dict(row.details, state="rejected")
            else:
                for row in session.scalars(select(BusinessEvent).filter_by(
                        organization_id=org, type="supplier_email_received")):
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
        required("SMTP_HOST")
        channel = SMTPChannel(account, required("MAIL_PASSWORD"), contacts)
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
