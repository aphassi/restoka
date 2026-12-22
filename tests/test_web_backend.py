import json
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

pytest.importorskip("streamlit")
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateSchema, DropSchema
from streamlit import config
from streamlit.testing.v1 import AppTest

from database.database import make_engine, make_session_factory, session_scope
from database.models import ApprovalRequest, Base, BusinessEvent, Conversation, Message, Organization, PurchaseOrder
from web import backend
from web.services import ApprovalError, ChatSubmission, DataUnavailable, MessageError


APP = Path(__file__).resolve().parents[1] / "web" / "app.py"
NOW = datetime.fromisoformat("2026-12-19T10:00:00+00:00")
ORG = backend.ORGANIZATION_ID
OTHER = "other-organization"


@pytest.fixture
def backend_mode(monkeypatch):
    previous = config.get_option("server.address")
    config.set_option("server.address", "127.0.0.1")
    monkeypatch.setenv("RESTOKA_WEB_DATA_MODE", "backend")
    monkeypatch.delenv("RESTOKA_WEB_MODEL_MODE", raising=False)
    monkeypatch.delenv("RESTOKA_WEB_SNAPSHOT_AT", raising=False)
    try:
        yield
    finally:
        config.set_option("server.address", previous)


@pytest.fixture
def isolated_db():
    url = os.getenv("RESTOKA_WEB_DATABASE_URL")
    if not url:
        pytest.skip("Set RESTOKA_WEB_DATABASE_URL to use the local PostgreSQL stand")
    parsed = make_url(url)
    if parsed.host not in backend.LOCAL_HOSTS or parsed.database != backend.DATABASE_NAME or parsed.query:
        pytest.fail("The web integration tests require the local restoka_web_test database")
    engine = make_engine(url)
    schema = f"test_web_{uuid4().hex}"
    try:
        with engine.begin() as conn:
            conn.execute(CreateSchema(schema))
            Base.metadata.create_all(conn.execution_options(schema_translate_map={None: schema}))
        yield make_session_factory(engine.execution_options(schema_translate_map={None: schema}))
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        engine.dispose()


def _event(org, identity, kind, **details):
    return BusinessEvent(organization_id=org, id=identity, type=kind, date=NOW.date(), details=details)


def _populate(factory):
    with session_scope(factory) as session:
        session.add_all(Organization(id=org, timezone="Europe/Moscow") for org in (ORG, OTHER))
        session.flush()
        for org, chat, user in ((ORG, "shared", backend.USER_ID), (ORG, "private", "other-user"),
                                (OTHER, "shared", backend.USER_ID), (OTHER, "foreign", backend.USER_ID)):
            session.add(Conversation(organization_id=org, id=chat, user_id=user, created_at=NOW))
        session.add(PurchaseOrder(organization_id=ORG, id="order", status="pending_approval",
                                  material="Текущее значение заказа", total_rub=999))
        session.flush()
        messages = [
            ("user", json.dumps({"kind": "user_message", "data": {"text": "Первая\nреплика"}}), None, None),
            ("assistant", "Скрытый текст запроса", [{"id": "tool-id"}], None),
            ("tool", "Скрытые данные инструмента", None, "tool-id"),
            ("assistant", "**Проверенный ответ**", None, None),
            ("user", {"kind": "scheduled_wakeup", "data": {}}, None, None),
            ("assistant", "Служебное сообщение", None, None),
        ]
        for org, chat, items in (
            (ORG, "shared", messages),
            (ORG, "private", [("user", "Чужой пользователь", None, None)]),
            (OTHER, "shared", [("user", "Чужая организация", None, None)]),
        ):
            for sequence, (role, body, calls, tool_id) in enumerate(items, start=1):
                session.add(Message(organization_id=org, id=f"{chat}-{sequence}", conversation_id=chat,
                                    sequence=sequence, group_start=sequence, role=role, content=body,
                                    tool_calls=calls, tool_call_id=tool_id, created_at=NOW))
        for org, identity, state in ((ORG, "pending", "pending"), (ORG, "done", "rejected"),
                                     (OTHER, "pending", "approved")):
            session.add(ApprovalRequest(organization_id=org, id=identity,
                                        order_id="order" if org == ORG and state == "pending" else None,
                                        reason="Лимит закупки" if org == ORG else "Чужая причина",
                                        created_at=NOW, status=state,
                                        decided_at=NOW if state != "pending" else None))
        stamp = NOW.isoformat()
        session.add_all([
            _event(ORG, "approval", "approval_requested", occurred_at=stamp, approval_id="pending", order_id="order",
                   terms={"order": {"supplier_id": "supplier", "material": "Перчатки", "quantity": "2.5",
                                    "total_rub": "275"}, "offer": {"unit_price_rub": "100"}}),
            _event(OTHER, "approval", "approval_requested", approval_id="pending", order_id="order",
                   terms={"order": {"material": "Чужой материал"}}),
            _event(ORG, "review", "daily_review", occurred_at=stamp, prepared_at=stamp, observed_at=stamp,
                   request={"report_date": "2026-12-18", "body": "**Сохранённое ревью**"}, state="delivered",
                   receipt={"operation_id": "review", "status": "delivered", "reference": "mock-message:review",
                            "sent_at": stamp, "delivered_at": stamp}),
            _event(ORG, "legacy", "daily_review", prepared_at=stamp,
                   request={"report_date": "2026-12-17", "body": "Без квитанции"}, state="sent"),
            _event(ORG, "failure", "daily_review", prepared_at=stamp,
                   request={"report_date": "2026-12-16", "body": "Ошибка"}, state="failed",
                   receipt={"operation_id": "failure", "status": "failed"}),
            _event(ORG, "without-body", "daily_review", prepared_at=stamp, state="prepared"),
            _event(OTHER, "review", "daily_review", prepared_at=stamp,
                   request={"report_date": "2026-12-20", "body": "Чужое ревью"}, state="prepared"),
            _event(ORG, "telemetry", "harness_event_received", occurred_at=stamp, prompt="Секретный промпт"),
            _event(OTHER, "activity", "order_draft_prepared", occurred_at=stamp),
        ])


def _open(app, key):
    app.button(key=key).click().run()
    assert not app.exception
    assert not app.error


def test_backend_empty_and_populated_pages(isolated_db, backend_mode, monkeypatch):
    service = backend.PostgresService(isolated_db)
    monkeypatch.setenv("RESTOKA_WEB_DATABASE_URL", f"isolated-{uuid4().hex}")
    monkeypatch.setattr(backend, "create_backend", lambda _, **kwargs: service)
    app = AppTest.from_file(str(APP)).run()
    assert not app.exception and not app.error
    assert not app.chat_input
    assert not any("Сохранённых диалогов пока нет" in item.value for item in app.sidebar.caption)
    assert not any((item.key or "").startswith("restoka_open_") for item in app.sidebar.button)
    _open(app, "restoka_nav_reviews")
    assert app.info[0].value == "Ежедневных ревью пока нет."
    _open(app, "restoka_nav_activity")
    assert app.info[0].value == "В журнале пока нет событий."
    _open(app, "restoka_nav_approvals")
    assert any("Нет заявок на согласование" in item.value for item in app.markdown)

    _populate(isolated_db)
    app.run()
    assert app.sidebar.button(key="restoka_nav_approvals").label == "Согласования · 1"
    assert app.button(key="restoka_open_shared").label == "Первая реплика"
    assert not any(button.key in ("restoka_open_private", "restoka_open_foreign") for button in app.sidebar.button)
    _open(app, "restoka_open_shared")
    assert len(app.chat_message) == 2 and not app.chat_input
    assert app.chat_message[0].text[0].value == "Первая\nреплика"
    assert app.chat_message[1].markdown[0].value == "**Проверенный ответ**"
    _open(app, "restoka_nav_reviews")
    assert [item.delivery_status for item in service.list_reviews()] == ["delivered", "unknown", "failed"]
    assert service.list_reviews()[0].simulated_delivery
    assert any("Сохранённое ревью" in item.value for item in app.markdown)
    _open(app, "restoka_nav_activity")
    assert {item.type for item in service.list_activity()} == {"approval_requested", "daily_review"}
    assert any("Запрошено согласование" in item.value for item in app.markdown)
    _open(app, "restoka_nav_approvals")
    approvals = service.list_approvals()
    pending = next(item for item in approvals if item.id == "pending")
    assert (pending.status, pending.material, str(pending.quantity), str(pending.stored_total_rub)) == (
        "pending", "Перчатки", "2.5", "275",
    )
    assert pending.explanation is None and not pending.comment
    assert {item.status for item in approvals} == {"pending", "rejected"}
    assert all(app.button(key=f"{action}_pending").disabled for action in ("approve", "reject"))
    assert not app.text_area
    assert not any(item.label == "Запросить уточнение" for item in app.button)
    assert any("275,00" in item.value for item in app.markdown)
    assert service.get_conversation("private") is None
    assert service.get_conversation("foreign") is None
    with pytest.raises(MessageError):
        service.submit_chat(ChatSubmission("request", None, "Вопрос"))
    with pytest.raises(ApprovalError):
        service.apply_approval("pending", "approved")
    with service._read() as session:
        assert session.scalar(text("SHOW transaction_read_only")) == "on"
    with pytest.raises(DataUnavailable), service._read() as session:
        session.execute(text("CREATE TABLE must_not_be_created (id int)"))
    with session_scope(isolated_db) as session:
        assert session.scalar(select(ApprovalRequest.status).where(
            ApprovalRequest.organization_id == ORG, ApprovalRequest.id == "pending",
        )) == "pending"


def test_backend_outage_and_missing_url_are_safe(backend_mode, monkeypatch):
    monkeypatch.delenv("RESTOKA_WEB_DATABASE_URL", raising=False)
    monkeypatch.setenv("RESTOKA_DATABASE_URL", "do-not-use")
    app = AppTest.from_file(str(APP)).run()
    assert "RESTOKA_WEB_DATABASE_URL" in app.error[0].value
    assert not app.exception and not app.chat_input

    def offline():
        raise OperationalError("SELECT ...", {}, RuntimeError("sensitive diagnostic"))

    monkeypatch.setenv("RESTOKA_WEB_DATABASE_URL", f"offline-{uuid4().hex}")
    monkeypatch.setattr(backend, "create_backend", lambda _, **kwargs: backend.PostgresService(offline))
    app.run()
    assert "Не удалось прочитать данные PostgreSQL" in app.error[0].value
    assert "sensitive diagnostic" not in app.error[0].value
    assert not app.exception and not app.chat_input
    assert not app.sidebar.button


@pytest.mark.parametrize("url", [
    "postgresql+psycopg://user@192.0.2.1/restoka_web_test",
    "postgresql+psycopg://user@localhost/another_db",
    "postgresql+psycopg://user@localhost/restoka_web_test?host=192.0.2.1",
])
def test_backend_rejects_urls_outside_local_stand(url):
    with pytest.raises(DataUnavailable):
        backend.create_backend(url)


@pytest.mark.parametrize("target", [
    "postgresql+psycopg://role:password@db.example.org:1234/restoka_web_test",
    "postgresql+psycopg://role:password@db.example.org:1234/restoka_web_clean_trial?sslmode=disable",
    "postgresql+psycopg://role:password@db.example.org:1234/restoka_web_clean_trial?hostaddr=127.0.0.1",
])
def test_remote_rejects_legacy_database_and_url_overrides(target):
    from web.backend import create_backend

    with pytest.raises(DataUnavailable, match="чистой PostgreSQL"):
        create_backend(target, remote=True)


def test_remote_requires_tls_material_and_cleans_up(monkeypatch):
    from contextlib import ExitStack
    from pathlib import Path
    from sqlalchemy.engine import make_url
    from web.backend import _remote_tls

    url = make_url("postgresql+psycopg://role:password@db.example.org:1234/restoka_web_clean_trial")
    for item in ("CA", "CERT", "KEY"):
        monkeypatch.delenv(f"RESTOKA_WEB_PG_{item}_PEM", raising=False)
    with ExitStack() as stack, pytest.raises(DataUnavailable, match="сертификат"):
        _remote_tls(url, stack)
    for name, kind in (("CA", "CERTIFICATE"), ("CERT", "CERTIFICATE"), ("KEY", "PRIVATE KEY")):
        monkeypatch.setenv(f"RESTOKA_WEB_PG_{name}_PEM", f"-----BEGIN {kind}-----")

    with ExitStack() as stack:
        options = _remote_tls(url, stack)
        assert options["sslmode"] == "verify-full" and options["gssencmode"] == "disable"
        paths = [Path(options[key]) for key in ("sslrootcert", "sslcert", "sslkey")]
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in paths)
    assert all(not path.exists() for path in paths)
