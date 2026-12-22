import socket
from uuid import uuid4

import pytest

st = pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest

from database.database import make_session_factory, session_scope
from database.models import APPLICATION_EVENT_TYPE, BusinessEvent
from harness.contracts import ExecutionLimits
from harness.gateway import MockServices
from llm.clients import ModelTimeoutError
from llm.runner import LLMRunner
from runtime.agent import AgentRuntime
from sqlalchemy import select
from tests.test_agent_runtime import NOW, ORG, _call, _messages, runtime_db
from tests.test_llm_runner import ScriptedClient, decision, response
from tests.test_web_backend import APP, backend_mode, isolated_db
from tools.external import MockMessageChannel
from web import backend
from web.local_model import InventoryModel, stub_token_counter
from web.services import DataUnavailable


@pytest.fixture
def integrated_chat(runtime_db, backend_mode, monkeypatch):
    _configure_stub(runtime_db, monkeypatch)
    yield runtime_db
    st.cache_resource.clear()


def _configure_stub(engine, monkeypatch):
    def deny_network(*args, **kwargs):
        pytest.fail("The stub chat tried to open a Python network connection")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setenv("RESTOKA_WEB_DATABASE_URL", f"postgresql+psycopg://test-{uuid4().hex}@localhost/restoka_web_test")
    monkeypatch.setenv("RESTOKA_WEB_MODEL_MODE", "stub")
    monkeypatch.setenv("RESTOKA_LANGFUSE_ENABLED", "0")
    monkeypatch.setenv("RESTOKA_WEB_SNAPSHOT_AT", NOW.isoformat())
    # Keep routing tests on the same production entry point and configuration,
    # while only accessing the fixture schema via PostgreSQL's native driver.
    monkeypatch.setattr(backend, "make_engine", lambda *args, **kwargs: engine)


def _app():
    app = AppTest.from_file(str(APP)).run()
    assert not app.exception and not app.error
    return app


def _send(app, message):
    app.chat_input[0].set_value(message).run()
    assert not app.exception


def _notices(app):
    return [node.value for node in app.get("html") if 'class="restoka-turn-notice ' in node.value]


def test_sidebar_uses_wall_time_for_activity_at_fixed_snapshot(integrated_chat):
    def order(app):
        return [item.key for item in app.sidebar.button if (item.key or "").startswith("restoka_open_")]

    app = _app()
    _send(app, "Первый диалог")
    first = app.session_state.restoka_chat
    app.sidebar.button(key="restoka_new").click().run()
    _send(app, "Второй диалог")
    second = app.session_state.restoka_chat
    assert order(app) == [f"restoka_open_{second}", f"restoka_open_{first}"]
    app.sidebar.button(key=f"restoka_open_{first}").click().run()
    assert order(app) == [f"restoka_open_{second}", f"restoka_open_{first}"]
    _send(app, "Продолжи первый диалог")
    assert order(app) == [f"restoka_open_{first}", f"restoka_open_{second}"]
    assert all(row.created_at == NOW for row in _messages(integrated_chat, first))
    restored = _app()
    assert order(restored) == order(app)


def _script(monkeypatch, engine, client, **kwargs):
    runtime = AgentRuntime(engine, runner=LLMRunner(client, model="test", model_version="stub",
                                                    token_counter=stub_token_counter()), **kwargs)
    monkeypatch.setattr(backend, "_create_runtime", lambda *args: runtime)
    return runtime


def test_stub_chat_reloads_postgres_history_and_never_resends_on_rerun(integrated_chat, monkeypatch):
    calls = []
    complete = InventoryModel.complete

    def observe(self, **kwargs):
        calls.append(kwargs)
        return complete(self, **kwargs)

    monkeypatch.setattr(InventoryModel, "complete", observe)
    app = _app()
    assert len(app.chat_message) == 0
    assert not any("подставная модель" in item.value for item in app.caption)
    _send(app, "Покажи остатки.")
    first = app.session_state.restoka_chat
    assert app.sidebar.button(key=f"restoka_open_{first}").label == "Покажи остатки."
    assert len(app.chat_message) == 2 and len(calls) == 2
    reply = app.chat_message[1].markdown[0].value
    assert "| Свой материал |" in reply and "Чужой запас" not in reply
    rows = _messages(integrated_chat, first)
    assert [row.role for row in rows] == ["user", "assistant", "tool", "assistant"]
    assert all(row.created_at == NOW for row in rows)
    phase, original = app.session_state.restoka_submission
    assert phase == "handled" and original.conversation_id is None
    app.run()
    assert len(calls) == 2 and app.session_state.restoka_submission[1] == original
    # Re-delivery of the stored envelope must use the original None, not the now-open chat.
    app.session_state.restoka_submission = ("queued", original)
    app.run()
    assert len(calls) == 2 and len(_messages(integrated_chat, first)) == 4
    with session_scope(make_session_factory(integrated_chat)) as session:
        journal = session.scalars(select(BusinessEvent).where(
            BusinessEvent.organization_id == ORG, BusinessEvent.type == APPLICATION_EVENT_TYPE,
        )).all()
    assert len(journal) == 1 and journal[0].details["request_id"] == original.request_id

    _send(app, "Проверь ещё раз.")
    assert app.session_state.restoka_chat == first and len(app.chat_message) == 4 and len(calls) == 4
    assert app.session_state.restoka_submission[1].conversation_id == first
    assert any(reply in (item.get("content") or "") for item in calls[2]["messages"])

    app.sidebar.button(key="restoka_new").click().run()
    _send(app, "Другой диалог")
    second = app.session_state.restoka_chat
    assert second != first and len(app.chat_message) == 2 and len(calls) == 6
    st.cache_resource.clear()
    reopened = _app()
    assert not any(button.key in ("restoka_open_foreign-chat", "restoka_open_other-user-chat")
                   for button in reopened.sidebar.button)
    reopened.sidebar.button(key=f"restoka_open_{first}").click().run()
    assert len(reopened.chat_message) == 4
    reopened.sidebar.button(key=f"restoka_open_{second}").click().run()
    assert len(reopened.chat_message) == 2 and len(calls) == 6


def test_stub_inventory_chat_with_full_beauty_studio_snapshot(isolated_db, backend_mode, monkeypatch):
    pytest.importorskip("openpyxl")
    from database.import_salon import counts, import_salon

    fixture = import_salon(isolated_db)
    assert counts(fixture) == {"appointments": 104, "inventory": 20, "consumption_rules": 44,
                               "suppliers": 3, "offers": 60}
    engine = isolated_db.kw["bind"]
    _configure_stub(engine, monkeypatch)
    try:
        app = _app()
        _send(app, "какие материалы сейчас есть в салоне?")
        assert not app.warning and not app.error
        assert len(app.chat_message) == 2
        assert "| Материал | Остаток | Дата учёта |" in app.chat_message[1].markdown[0].value
        messages = _messages(engine, app.session_state.restoka_chat)
        assert [row.role for row in messages] == ["user", "assistant", "tool", "assistant"]
        with session_scope(isolated_db) as session:
            details = session.scalar(select(BusinessEvent.details).where(
                BusinessEvent.organization_id == ORG, BusinessEvent.type == APPLICATION_EVENT_TYPE,
            ))
        assert details["execution"]["result"]["technical_status"] == "completed"
    finally:
        st.cache_resource.clear()


def test_stub_rejects_missing_tokenizer_cache_without_fetching(tmp_path, monkeypatch):
    import tiktoken

    def deny_download(*args):
        pytest.fail("The stub should reject a missing local cache before attempting to load the encoding")

    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(tiktoken, "get_encoding", deny_download)
    with pytest.raises(DataUnavailable, match="локальный кэш"):
        stub_token_counter()


def test_chat_approval_updates_existing_pages(integrated_chat, monkeypatch):
    client = ScriptedClient([
        response(calls=[_call("request_approval", {"request_id": "chat-approval", "order_id": None,
                                                  "reason": "Проверка условий закупки"})]),
        response(content=decision("escalate", "Ожидается решение управляющего.\n\n- Проверьте условия закупки.",
                                  {"approval_id": "chat-approval"}, status="waiting")),
    ])
    _script(monkeypatch, integrated_chat, client)
    app = _app()
    _send(app, "Запроси согласование.")
    assert any("Ожидается решение управляющего" in item for item in _notices(app))
    assert "- Проверьте условия закупки." in app.chat_message[1].markdown[0].value
    assert app.sidebar.button(key="restoka_nav_approvals").label == "Согласования · 1"
    app.sidebar.button(key="restoka_nav_activity").click().run()
    assert any("Запрошено согласование" in item.value for item in app.markdown)
    app.sidebar.button(key="restoka_nav_approvals").click().run()
    assert any("Проверка условий закупки" in item.value for item in app.markdown)
    assert not app.button(key="approve_chat-approval").disabled
    assert len(client.calls) == 2


@pytest.mark.parametrize("error,label", [
    (ModelTimeoutError, "Истекло время ожидания"),
    (RuntimeError, "Модель не смогла обработать запрос"),
])
def test_backend_displays_model_failure_without_retry(integrated_chat, monkeypatch, error, label):
    class FailedModel:
        calls = 0

        def complete(self, **kwargs):
            self.calls += 1
            raise error("private diagnostic")

    client = FailedModel()
    _script(monkeypatch, integrated_chat, client)
    app = _app()
    _send(app, "Что с остатками?")
    assert len(app.chat_message) == 1
    assert label in _notices(app)[0]
    assert "private diagnostic" not in str(app)
    app.run()
    assert client.calls == 1


def test_unresolved_request_is_never_sent_again(integrated_chat, monkeypatch):
    client = ScriptedClient([response(content=decision("clarify", "Уточните материал.", status="waiting"))])
    runtime = _script(monkeypatch, integrated_chat, client)

    def lose_commit(_):
        raise RuntimeError("internal information")

    monkeypatch.setattr(runtime, "_finish", lose_commit)
    app = _app()
    _send(app, "Уточни остатки.")
    assert any("Выполнение ещё не подтверждено" in item for item in _notices(app))
    assert len(app.chat_message) == 2 and len(client.calls) == 1
    _, submission = app.session_state.restoka_submission
    app.session_state.restoka_submission = ("running", submission)
    app.run()
    assert len(client.calls) == 1 and app.session_state.restoka_submission == ("handled", submission)


@pytest.mark.parametrize("delivery", ["unknown", "sent"])
def test_external_actions_are_labeled_in_saved_chat(integrated_chat, monkeypatch, delivery):
    client = ScriptedClient([
        response(calls=[_call("send_supplier_message", {"supplier_id": "local-supplier",
                        "operation_id": "external-test", "text": "Уточните поставку."})]),
        response(content=decision("clarify", "Ждём сведения.", status="waiting")),
    ])
    _script(monkeypatch, integrated_chat, client, services=MockServices(message_channel=MockMessageChannel(delivery)))
    app = _app()
    _send(app, "Уточни поставку.")
    assert any("Исход бизнес-операции неизвестен" in item for item in _notices(app)) == (delivery == "unknown")
    assert not app.error
    assert "Внешнее действие · тестовый канал" in [item.value for item in app.chat_message[1].caption]
    if delivery == "sent":
        app.sidebar.button(key="restoka_nav_activity").click().run()
        assert any("Отправлено · тестовый канал" in node.value for node in app.get("html"))
    app.run()
    assert len(client.calls) == 2


def test_chat_shows_runtime_limit(integrated_chat, monkeypatch):
    client = ScriptedClient([response(calls=[_call("get_inventory")])])
    _script(monkeypatch, integrated_chat, client, limits=ExecutionLimits(max_steps=1))
    app = _app()
    _send(app, "Покажи остатки.")
    assert any("лимита обработки" in item for item in _notices(app))
    assert not app.error


def test_each_turn_restores_its_notice_without_adding_it_to_model_history(integrated_chat, monkeypatch):
    from llm.clients import ModelProviderError

    class MixedModel(ScriptedClient):
        def complete(self, **kwargs):
            item = super().complete(**kwargs)
            if isinstance(item, Exception):
                raise item
            return item

    client = MixedModel([
        ModelTimeoutError("secret-timeout"),
        response(content=decision("clarify", "Какой материал уточнить?", status="waiting")),
        ModelProviderError("provider_connection_error", "secret-network"),
        response(content=decision("clarify", "Какой порядок закупки?", status="waiting")),
    ])
    _script(monkeypatch, integrated_chat, client)
    app = _app()
    _send(app, "Первое сообщение")
    first = app.session_state.restoka_chat
    _send(app, "Второе сообщение")
    _send(app, "Третье сообщение")
    assert len(_notices(app)) == 2
    assert [(row.role, row.content) for row in _messages(integrated_chat, first) if row.role == "assistant"] == [
        ("assistant", "Какой материал уточнить?"),
    ]
    assert "Истекло время ожидания" not in repr(client.calls)
    assert "secret-timeout" not in repr(client.calls) and "secret-network" not in repr(app)
    app.sidebar.button(key="restoka_new").click().run()
    _send(app, "Другой диалог")
    assert not _notices(app)
    st.cache_resource.clear()
    reopened = _app()
    reopened.sidebar.button(key=f"restoka_open_{first}").click().run()
    assert len(reopened.chat_message) == 4
    assert [label in notice for label, notice in zip(
        ("Истекло время ожидания", "Сервис модели сейчас недоступен"), _notices(reopened), strict=True,
    )] == [True, True]
    reopened.run()
    assert len(_notices(reopened)) == 2 and len(client.calls) == 4


def test_confirmed_delivery_is_visible_after_terminal_provider_error(integrated_chat, monkeypatch):
    import json
    from datetime import timedelta
    from llm.clients import ModelProviderError

    day = str(NOW.date() - timedelta(days=1))

    class FailsAfterDelivery(ScriptedClient):
        def complete(self, **kwargs):
            last = kwargs["messages"][-1]
            if last.get("tool_call_id") == "activity":
                digest = json.loads(last["content"])["data"]["facts_digest"]
                return response(calls=[_call("send_review", {
                    "report_date": day, "facts_digest": digest, "text": "Ревью.",
                    "operation_id": "review-before-error",
                }, "delivery")])
            if last.get("tool_call_id") == "delivery":
                raise ModelProviderError("provider_connection_error", "internal provider details")
            return super().complete(**kwargs)

    client = FailsAfterDelivery([response(calls=[_call("get_daily_activity", {"report_date": day}, "activity")])])
    _script(monkeypatch, integrated_chat, client)
    app = _app()
    _send(app, "Отправь ревью")
    assert "Ежедневный отчёт отправлен" in app.chat_message[1].markdown[0].value
    assert any("Сервис модели сейчас недоступен" in item for item in _notices(app))


def test_confirmed_effect_shown_when_limit_prevents_assistant_reply(integrated_chat, monkeypatch):
    client = ScriptedClient([response(calls=[_call("send_supplier_message", {
        "supplier_id": "local-supplier", "operation_id": "before-limit", "text": "Уточните поставку.",
    })])])
    _script(monkeypatch, integrated_chat, client, limits=ExecutionLimits(max_steps=2))
    app = _app()
    _send(app, "Уточни поставку")
    assert len(app.chat_message) == 1
    notices = _notices(app)
    assert any("лимита обработки" in item for item in notices)
    assert any("Отправка сообщения подтверждена. Тестовый канал." in item for item in notices)


def test_live_mode_requires_explicit_server_configuration(backend_mode, monkeypatch):
    monkeypatch.setenv("RESTOKA_WEB_DATABASE_URL", "postgresql+psycopg://localhost/restoka_web_test")
    monkeypatch.setenv("RESTOKA_WEB_MODEL_MODE", "deepseek")
    for name in ("RESTOKA_LLM_API_KEY", "DIGITALOCEAN_TOKEN", "DIGITAL_OCEAN_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    app = AppTest.from_file(str(APP)).run()
    assert "настройки модели" in app.error[0].value
    assert not app.chat_input and not app.exception
