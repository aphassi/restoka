from datetime import date
from email.message import EmailMessage
from unittest.mock import patch

from sqlalchemy import create_engine, select

import supplier_mail as mail
from database.models import Base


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
    with patch("supplier_mail.smtplib.SMTP_SSL") as smtp:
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
    with patch("supplier_mail.imaplib.IMAP4_SSL") as imap:
        box = imap.return_value.__enter__.return_value
        box.select.return_value = ("OK", [])
        box.uid.side_effect = [("OK", [b"1"]), ("OK", [(b"", reply.as_bytes())])] * 2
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
        with patch("supplier_mail.smtplib.SMTP_SSL") as smtp:
            with patch("supplier_mail.imaplib.IMAP4_SSL") as imap:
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
        with patch("supplier_mail.imaplib.IMAP4_SSL") as imap:
            box = imap.return_value.__enter__.return_value
            box.select.return_value = ("OK", [])
            box.uid.return_value = ("OK", [b"1"])
            assert mail.json.loads(cli("check-sent", "timeout"))["state"] == "unknown"
            box.uid.side_effect = [("OK", [b"1"]), ("OK", [(b"", reply.as_bytes())])] * 2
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
            box.uid.side_effect = [("OK", [b"2"]), ("OK", [(b"", reply.as_bytes())])]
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
