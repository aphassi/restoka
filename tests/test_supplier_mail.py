from datetime import date
from email.message import EmailMessage
from unittest.mock import patch

from sqlalchemy import create_engine, select

from runtime import supplier_mail as mail
from database.models import Base
from llm.review_views import compose_review


def test_mail_roundtrip(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = mail.make_session_factory(engine)
    now = mail.datetime.now(mail.timezone.utc)
    with mail.session_scope(factory) as s:
        s.add(mail.Organization(id="org", timezone="UTC"))
        s.flush()
        s.add(mail.Supplier(organization_id="org", id="sup", approved=True))
        s.add(mail.Inventory(organization_id="org", material="масло", quantity=1, as_of=date.today()))
    monkeypatch.setenv("SMTP_HOST", "smtp.test")
    monkeypatch.setenv("IMAP_HOST", "imap.test")
    channel = mail.SMTPChannel("me@test.org", "secret", {"sup": "sup@test.org"})
    with patch("runtime.supplier_mail.smtplib.SMTP_SSL") as smtp:
        send = smtp.return_value.__enter__.return_value.send_message
        for _ in range(2):
            result = mail.send_supplier_message(factory, "org", supplier_id="sup", text="Цена?",
                operation_id="request", now=now, channel=channel)
            assert result.ok, result
        send.assert_called_once()
        message = send.call_args.args[0]
        assert message["To"] == "sup@test.org"
    reply = EmailMessage()
    reply["From"] = "sup@test.org"
    reply["Message-ID"] = "<one@test.org>"
    reply["In-Reply-To"] = message["Message-ID"]
    reply.set_content("масло 10 шт по 250 руб\n> 50 шт")
    with mail.session_scope(factory) as s:
        assert not mail.ingest(s, "org", {"sup@test.org": "other"}, reply.as_bytes(), now)
    with patch("runtime.supplier_mail.imaplib.IMAP4_SSL") as imap:
        box = imap.return_value.__enter__.return_value
        box.select.return_value = ("OK", [])
        box.uid.side_effect = [("OK", [b"1"]), ("OK", [(b"", reply.as_bytes())]),
                               ("OK", [(b"", reply.as_bytes())])] * 2
        for _ in range(2):
            mail.poll(factory, "org", "me@test.org", "secret", {"sup@test.org": "sup"})
    with mail.session_scope(factory) as s:
        event = s.scalars(select(mail.BusinessEvent).filter_by(type="supplier_email_received")).one()
        assert not s.scalar(select(mail.SupplierOffer))
        mail.accept(s, "org", event.id)
        mail.accept(s, "org", event.id)
    with mail.session_scope(factory) as s:
        offer = s.scalars(select(mail.SupplierOffer)).one()
        assert offer.quantity == 10 and offer.unit_price_rub == 250 and not offer.confirmed


def test_daily_review_email_keeps_manager_summary_and_omits_audit_appendix(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.test")
    channel = mail.SMTPChannel("me@test.org", "secret", {}, manager="manager@test.org")
    activity = {"report_date": "2026-12-19", "events": [], "pending_approvals_current": [],
                "errors": [], "risks": [], "completeness": "unknown", "limitations": ["technical"],
                "inventory_plan": {"status": "no_stock", "stocks": [], "shortages": []}}
    body = compose_review(activity, "Модель прислала технический текст.", structured=False)
    request = {"purpose": "daily_review", "destination": "manager", "body": body, "report_date": "2026-12-19"}
    with patch("runtime.supplier_mail.smtplib.SMTP_SSL") as smtp:
        receipt = channel.send("org", "review", request, mail.datetime(2026, 12, 20, tzinfo=mail.timezone.utc))
        message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
    assert receipt.reference == channel.reference("org", "review", request)
    text = message.get_content()
    assert "Остатки и дефицит" in text and "Полнота отчёта не подтверждена" in text
    assert "technical" not in text and "Журнал за" not in text and "```" not in text


def test_mail_cli(monkeypatch, capsys):
    import os
    from datetime import timedelta
    from uuid import uuid4
    import pytest
    from sqlalchemy.schema import CreateSchema, DropSchema

    url = os.getenv("RESTOKA_MAIL_TEST_DATABASE_URL")
    engine = mail.make_engine(url) if url else create_engine("sqlite://")
    schema = "mail_test_" + uuid4().hex
    if url:
        with engine.begin() as conn:
            conn.execute(CreateSchema(schema))
        db = engine.execution_options(schema_translate_map={None: schema})
    else:
        db = engine
    try:
        Base.metadata.create_all(db)
        monkeypatch.setattr(mail, "make_engine", lambda: db)
        for k, v in dict(MAIL_ORG="mail-demo", MAIL_ACCOUNT="me@test.org",
                         MAIL_SUPPLIERS='{"sup":"sup@test.org"}', SMTP_HOST="smtp.test",
                         IMAP_HOST="imap.test", MAIL_SENT_FOLDER="Sent", MAIL_PASSWORD="secret").items():
            monkeypatch.setenv(k, v)

        def cli(*args):
            capsys.readouterr()
            monkeypatch.setattr("sys.argv", ["supplier_mail", *args])
            mail.main()
            return capsys.readouterr().out

        cli("init-demo")
        deadline = (date.today() + timedelta(days=14)).isoformat()
        cmd = ("request", "sup", "req-1", "масло", "10", deadline)
        with patch("runtime.supplier_mail.smtplib.SMTP_SSL") as smtp:
            with patch("runtime.supplier_mail.imaplib.IMAP4_SSL") as imap:
                box = imap.return_value.__enter__.return_value
                box.select.return_value = ("OK", [])
                assert "SMTP, IMAP OK" in cli("check")
                smtp.return_value.__enter__.return_value.send_message.assert_not_called()
            smtp.reset_mock()
            assert "draft" in cli(*cmd)
            smtp.assert_not_called()
            for _ in range(2):
                assert "delivery" in cli(*cmd, "--send")
            send = smtp.return_value.__enter__.return_value.send_message
            send.assert_called_once()
            msg = send.call_args.args[0]
            assert "масло" in msg.get_content()
            send.side_effect = TimeoutError()
            for _ in range(2):
                with pytest.raises(SystemExit):
                    cli("send", "sup", "timeout", "Цена?")
            assert send.call_count == 2

        reply = EmailMessage()
        reply["From"] = "sup@test.org"
        reply["Message-ID"] = "<one@test.org>"
        reply["In-Reply-To"] = msg["Message-ID"]
        reply.set_content("масло 10 шт по 250 руб")
        with patch("runtime.supplier_mail.imaplib.IMAP4_SSL") as imap:
            box = imap.return_value.__enter__.return_value
            box.select.return_value = ("OK", [])
            box.uid.return_value = ("OK", [b""])
            assert mail.json.loads(cli("check-sent", "timeout"))["state"] == "unknown"
            box.uid.side_effect = [("OK", [b"1"]), ("OK", [(b"", reply.as_bytes())]),
                               ("OK", [(b"", reply.as_bytes())])] * 2
            key = cli("poll").strip()
            assert key.startswith("mail-") and cli("poll") == ""
            assert key in cli("review")
            cli("accept", key)
            assert not cli("review")
            report = mail.json.loads(cli("compare", "масло", "10", deadline))
            assert report["facts"]["recommended_offer_id"] is None
            assert key in str(report["facts"]["comparison"])
            reply.replace_header("Message-ID", "<two@test.org>")
            reply.set_content("Уточним позднее")
            box.uid.side_effect = [("OK", [b"2"]), ("OK", [(b"", reply.as_bytes())]),
                                   ("OK", [(b"", reply.as_bytes())])]
            pending = cli("poll").strip()
            with pytest.raises(ValueError):
                cli("accept", pending)
            cli("reject", pending)
            assert not cli("review")
            with pytest.raises(ValueError):
                cli("accept", pending)
    finally:
        if url:
            with engine.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True))
        engine.dispose()


def test_mailru_authentication_requires_exact_trusted_header_and_both_mailboxes():
    address = "vendor@mail.ru"
    trusted = "exim-f-known"
    valid = f"{trusted}; auth=pass smtp.auth={address} smtp.mailfrom={address}"
    cases = [
        ([valid], True),
        ([valid.replace("known", "similar")], False),
        ([valid.replace("auth=pass", "auth=fail")], False),
        ([valid.replace("smtp.auth=vendor", "smtp.auth=another")], False),
        ([valid.replace("smtp.mailfrom=vendor", "smtp.mailfrom=another")], False),
        ([valid.replace(" smtp.mailfrom=vendor@mail.ru", "")], False),
        ([valid + "; auth=fail"], False),
        ([valid, valid], False),
        ([valid, "mxs.mail.ru; dmarc=pass header.from=mail.ru"], False),
        (["mxs.mail.ru; dmarc=pass header.from=mail.ru"], False),
    ]
    for headers, expected in cases:
        msg = EmailMessage()
        for header in headers:
            msg["Authentication-Results"] = header
        assert mail.authenticated_sender(msg, address, "mxs.mail.ru", smtp_auth_ids=(trusted,)) is expected
    assert not mail.authenticated_sender(msg, "someone@outside.test", "mxs.mail.ru", smtp_auth_ids=(trusted,))


def test_mailru_inbox_searches_size_and_skips_bodies_without_reply(monkeypatch):
    from unittest.mock import call

    monkeypatch.setenv("IMAP_HOST", "imap.mail.ru")
    valid_headers = (b"From: vendor@mail.ru\r\nMessage-ID: <a@mail.ru>\r\n"
                     b"In-Reply-To: <parent@mail.ru>\r\n\r\n")
    no_reply = valid_headers.replace(b"In-Reply-To: <parent@mail.ru>\r\n", b"")
    foreign = valid_headers.replace(b"vendor@mail.ru", b"outsider@mail.ru")
    good = valid_headers + b"body"
    oversize = valid_headers + b"x" * mail.MAX_INBOX_MESSAGE_BYTES
    fetch_calls = []

    def imap_command(command, *args):
        if command == "search":
            if args != (None, "SMALLER", "2097153"):
                return "NO", [b"Unsupported search criterion"]
            return "OK", [b"1 2 3 4"]
        assert command == "fetch"
        uid, fields = args
        fetch_calls.append((uid, fields))
        if fields == mail._INBOX_HEADERS:
            return "OK", [(b"IMAP literal", {b"1": no_reply, b"2": foreign, b"3": valid_headers,
                                             b"4": valid_headers}[uid])]
        assert fields == "(BODY.PEEK[]<0.2097153>)"
        return "OK", [(b"IMAP literal", {b"3": oversize, b"4": good}[uid])]

    with patch("runtime.supplier_mail.imaplib.IMAP4_SSL") as imap, patch("runtime.supplier_mail.ingest") as ingest:
        box = imap.return_value.__enter__.return_value
        box.select.return_value = ("OK", [])
        box.uid.side_effect = imap_command
        ingest.return_value = None
        engine = create_engine("sqlite://")
        try:
            mail.poll(mail.make_session_factory(engine), "org", "agent@mail.ru", "fake",
                      {"vendor@mail.ru": "supplier"}, authserv_id="mxs.mail.ru",
                      transport_id="transport", trust_headers=False)
        finally:
            engine.dispose()
        ingest.assert_called_once()
        assert ingest.call_args.args[3] == good
        assert ingest.call_args.kwargs["trust_headers"] is False
        assert ingest.call_args.kwargs["transport_id"] == "transport"
        assert box.select.call_args == call("INBOX", readonly=True)
    assert fetch_calls == [
        (b"1", mail._INBOX_HEADERS), (b"2", mail._INBOX_HEADERS),
        (b"3", mail._INBOX_HEADERS), (b"3", "(BODY.PEEK[]<0.2097153>)"),
        (b"4", mail._INBOX_HEADERS), (b"4", "(BODY.PEEK[]<0.2097153>)"),
    ]


def test_sent_uses_all_and_exact_headers_and_keeps_duplicates_unknown(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setenv("IMAP_HOST", "imap.mail.ru")
    monkeypatch.setenv("SMTP_HOST", "smtp.mail.ru")
    channel = mail.SMTPChannel("agent@mail.ru", "fake", {"sup": "vendor@mail.ru"},
                               sent_folder=mail.MAILRU_SENT_FOLDER)
    request = {"destination": "sup", "purpose": "supplier_message", "body": "Цена?"}
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    reference = channel.reference("org", "key", request)

    def headers(message_id):
        return (f"Message-ID: {message_id}\r\nFrom: agent@mail.ru\r\nTo: vendor@mail.ru\r\n"
                "Date: Sat, 19 Dec 2026 10:00:00 +0000\r\n\r\n").encode()

    def lookup(first, second):
        with patch("runtime.supplier_mail.imaplib.IMAP4_SSL") as imap:
            box = imap.return_value.__enter__.return_value
            box.select.return_value = ("OK", [])

            def search(command, *args):
                if command == "search":
                    assert args == (None, "ALL")
                    return "OK", [b"1 2"]
                assert command == "fetch" and args[1] == mail._SENT_HEADERS
                return "OK", [(b"IMAP literal", first if args[0] == b"1" else second)]

            box.uid.side_effect = search
            receipt = channel.lookup("org", "key", request, now)
            box.select.assert_called_once_with(mail.MAILRU_SENT_FOLDER, readonly=True)
            return receipt

    similar = headers(reference[:-1] + ".other>")
    receipt = lookup(similar, headers(reference))
    assert receipt.status == "sent" and receipt.delivered_at is None
    assert lookup(headers(reference), headers(reference)).status == "unknown"
    assert lookup(similar, headers(reference).replace(b"vendor@", b"other@")).status == "unknown"
