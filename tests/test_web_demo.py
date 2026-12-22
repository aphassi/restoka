from pathlib import Path
import socket
import subprocess
import sys

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest

from web.services import ApprovalError, DemoService, MessageError


APP = Path(__file__).resolve().parents[1] / "web" / "app.py"


def test_entrypoint_imports_without_repository_on_sys_path():
    subprocess.run(
        [sys.executable, "-I", "-c", "import runpy, sys; runpy.run_path(sys.argv[1])", str(APP)],
        cwd=APP.parents[1],
        capture_output=True,
        check=True,
        timeout=20,
    )


def click(app, key):
    app.button(key=key).click().run()
    assert not app.exception


def send(app, text):
    app.chat_input[0].set_value(text).run()
    assert not app.exception


def test_chat_navigation_history_and_rerun(monkeypatch):
    def deny_network(*args, **kwargs):
        pytest.fail("The demo attempted to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    app = AppTest.from_file(str(APP)).run()
    assert not app.exception
    assert len(app.chat_message) == 0
    assert app.session_state.restoka_conversations == {}
    assert not any((button.key or "").startswith("restoka_open_") for button in app.sidebar.button)
    click(app, "restoka_prompt_0")
    new_id = app.session_state.restoka_chat
    assert app.button(key=f"restoka_open_{new_id}").label == "Готовы ли мы к Новому году?"
    send(app, "Что дальше?")
    assert len(app.chat_message) == 4
    app.run()
    assert len(app.chat_message) == 4

    click(app, "restoka_nav_reviews")
    assert app.selectbox[0].value.day == 17
    app.selectbox[0].select_index(1).run()
    assert any("Отправлен запрос" in item.value for item in app.markdown)
    click(app, "restoka_nav_activity")
    assert any("Получен ответ поставщика" in item.value for item in app.markdown)
    click(app, "restoka_nav_reviews")
    assert app.selectbox[0].value.day == 16

    click(app, f"restoka_open_{new_id}")
    assert len(app.chat_message) == 4
    click(app, "restoka_new")
    send(app, "Что с последней закупкой?")
    order_id = app.session_state.restoka_chat
    assert order_id != new_id
    click(app, f"restoka_open_{new_id}")
    assert next(item.key for item in app.sidebar.button if (item.key or "").startswith("restoka_open_")) == (
        f"restoka_open_{order_id}"
    )
    send(app, "Продолжим первый разговор")
    assert next(item.key for item in app.sidebar.button if (item.key or "").startswith("restoka_open_")) == (
        f"restoka_open_{new_id}"
    )
    click(app, f"restoka_open_{order_id}")
    send(app, "Подробнее")
    assert len(app.chat_message) == 4
    click(app, "restoka_new")
    assert len(app.chat_message) == 0
    send(app, "   ")
    assert any("Введите сообщение длиной" in item.value for item in app.get("html"))
    assert app.session_state.restoka_chat is None


def test_demo_sessions_are_isolated_and_invalid_writes_are_atomic():
    first, second = DemoService({}), DemoService({})
    with pytest.raises(MessageError):
        first.send_message("unknown", "Статус?")
    message = first.send_message(None, "  Готовы ли мы к Новому году? ")
    assert first.list_conversations()[0] == message
    assert second.get_conversation(message.id) is None
    assert len(first.list_conversations()) == len(second.list_conversations()) + 1


def test_open_thread_preserves_plain_text_and_rich_markdown():
    app = AppTest.from_file(str(APP)).run()
    click(app, "restoka_prompt_0")
    first_id = app.session_state.restoka_chat
    table_reply = app.chat_message[1].markdown[0].value
    assert "| Материал | Что известно |" in table_reply
    assert "**Beauty Studio**" in table_reply

    long_message = "Хватит ли материалов на завтра?\n" + "Уточнение " * 90 + "\nВторая строка."
    send(app, long_message)
    assert app.chat_message[2].text[0].value == long_message
    assert "\n- Уточните остаток" in app.chat_message[3].markdown[0].value

    click(app, "restoka_new")
    send(app, "Статус заказа?")
    assert app.chat_message[0].text[0].value == "Статус заказа?"
    assert "\n1. Подготовлен черновик" in app.chat_message[1].markdown[0].value
    click(app, f"restoka_open_{first_id}")
    assert len(app.chat_message) == 4
    assert app.chat_message[1].markdown[0].value == table_reply


def test_approval_workflow_and_sidebar_count_survive_navigation():
    app = AppTest.from_file(str(APP)).run()
    nav_key = "restoka_nav_approvals"
    assert app.sidebar.button(key=nav_key).label == "Согласования · 2"
    click(app, nav_key)
    assert [item.value for item in app.subheader] == ["Ожидают решения", "История согласований"]
    assert any("Нитриловые перчатки" in item.value for item in app.markdown)

    assert not app.text_area
    assert not any(item.label == "Запросить уточнение" for item in app.button)
    click(app, "approve_approval-17")
    assert app.sidebar.button(key=nav_key).label == "Согласования · 1"
    click(app, "restoka_nav_activity")
    click(app, nav_key)
    assert app.sidebar.button(key=nav_key).label == "Согласования · 1"
    click(app, "reject_approval-towels")
    assert app.sidebar.button(key=nav_key).label == "Согласования"
    assert any("Все заявки рассмотрены" in item.value for item in app.markdown)
    assert not app.text_area
    app.run()
    assert app.session_state.restoka_approvals["approval-17"].status == "approved"
    assert app.session_state.restoka_approvals["approval-towels"].status == "rejected"


def test_approval_actions_do_not_repeat_or_change_other_demo_data():
    state = {}
    service = DemoService(state)
    original_activity = service.list_activity()
    request_id = "approval-17"
    with pytest.raises(ApprovalError, match="что нужно уточнить"):
        service.apply_approval(request_id, "request_clarification", "   ")
    clarification = service.apply_approval(request_id, "request_clarification", "Проверить количество")
    assert clarification.awaiting_decision and clarification.decided_at is None
    with pytest.raises(ApprovalError, match="уже запрошено"):
        service.apply_approval(request_id, "request_clarification", "Новое уточнение")
    approved = service.apply_approval(request_id, "approved")
    assert approved.decided_at and approved.clarification == clarification.clarification
    with pytest.raises(ApprovalError, match="уже принято"):
        DemoService(state).apply_approval(request_id, "rejected", "Повтор")
    assert next(item for item in service.list_approvals() if item.id == request_id) == approved
    assert service.list_activity() == original_activity
    assert all(item.status == "pending" for item in DemoService({}).list_approvals() if item.awaiting_decision)
