import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select

from database.database import make_session_factory, session_scope
from database.models import (
    APPLICATION_EVENT_TYPE, ApprovalRequest, BusinessEvent, OrganizationPolicy, PurchaseOrder, SupplierOffer,
)
from harness.contracts import ManagerDecision
from harness.gateway import MockServices
from llm.runner import LLMRunner
from runtime.agent import AgentRuntime, ApprovalUnavailable, ExecutionUnresolved, RequestConflict, RuntimeIdentity
from tests.approval_sandbox import seed_request
from tests.test_agent_runtime import NOW, ORG, OTHER, OWNER, runtime_db
from tests.test_web_chat import _app, integrated_chat
from tests.test_web_backend import backend_mode
from tools.external import MockOrderSender
from web import backend
from web.local_model import InventoryModel, stub_token_counter


class CountedModel(InventoryModel):
    def __init__(self):
        self.calls = 0
        self.offered_tools = []

    def complete(self, **kwargs):
        self.calls += 1
        self.offered_tools.append({
            tool["function"]["name"] for tool in kwargs["tools"]
        })
        return super().complete(**kwargs)


def _runtime(engine, client, sender, **kwargs):
    runner = LLMRunner(client, model="local-approvals", model_version="test", token_counter=stub_token_counter())
    return AgentRuntime(engine, runner=runner, services=MockServices(order_sender=sender), **kwargs)


@pytest.mark.parametrize(("scenario", "expected", "sends"), [
    ("approved", "Отправлено · тестовый канал", 1),
    ("rejected", "Обработка закупки остановлена.", 0),
    ("price", "Закупка не прошла повторную проверку.", 0),
    ("price_after_staging", "Закупка не прошла повторную проверку.", 0),
    ("budget", "Закупка не прошла повторную проверку.", 0),
    ("unknown", "Исход отправки не подтверждён.", 1),
])
def test_decision_ui_and_durable_purchasing(integrated_chat, monkeypatch, scenario, expected, sends):
    engine = integrated_chat
    factory = make_session_factory(engine)
    order_id, offer_id = seed_request(factory, ORG, now=NOW)
    class PurchaseModel(CountedModel):
        def complete(self, **kwargs):
            last = kwargs["messages"][-1]
            if scenario == "price_after_staging" and last.get("tool_call_id") == "local-create_order":
                with session_scope(factory) as session:
                    session.get(SupplierOffer, (ORG, offer_id)).unit_price_rub += 10
            return super().complete(**kwargs)

    client = PurchaseModel()
    sender = MockOrderSender("unknown" if scenario == "unknown" else "sent")
    runtime = _runtime(engine, client, sender)
    monkeypatch.setattr(backend, "_create_runtime", lambda *_: runtime)
    identity = "try-approval"
    app = _app()
    nav = "restoka_nav_approvals"
    assert app.sidebar.button(key=nav).label == "Согласования · 1"
    app.sidebar.button(key=nav).click().run()
    assert not app.button(key=f"approve_{identity}").disabled
    assert any("Требуется решение управляющего" in node.value for node in app.markdown)

    if scenario in ("price", "budget"):
        with session_scope(factory) as session:
            if scenario == "price":
                session.get(SupplierOffer, (ORG, offer_id)).unit_price_rub += 10
            else:
                session.get(OrganizationPolicy, ORG).monthly_budget_remaining_rub = 1
    rejected = scenario == "rejected"
    action = "rejected" if rejected else "approved"
    app.button(key=f"{'reject' if rejected else 'approve'}_{identity}").click().run()
    assert not app.exception and not app.error
    assert app.sidebar.button(key=nav).label == "Согласования"
    assert any(expected in item.value for item in app.markdown)
    assert sender.send_calls == sender.send_attempts == sends
    if scenario == "approved":
        assert any("create_order" in tools for tools in client.offered_tools)
        assert any("dispatch_order" in tools for tools in client.offered_tools)
        assert sender.send_attempts == 1
    service = backend.PostgresService(factory, runtime=runtime, now=NOW)
    count = client.calls
    if rejected:
        assert count == 0
    else:
        assert count > 0
    assert service.apply_approval(identity, action).status == action
    assert client.calls == count and sender.send_calls == sends
    with pytest.raises(RequestConflict):
        runtime.handle_manager_decision(ManagerDecision(
            approval_id=identity, decision="approved" if rejected else "rejected", decided_by=OWNER), now=NOW)

    # Use a new runtime and new sender to check durable results independently of both.
    restarted_client = CountedModel()
    restarted_sender = MockOrderSender()
    restarted = _runtime(engine, restarted_client, restarted_sender)
    result = restarted.handle_manager_decision(ManagerDecision(
        approval_id=identity, decision=action, decided_by=OWNER), now=NOW)
    assert result.replayed and result.conversation_id is None
    assert (result.operation_outcome == "unknown") == (scenario == "unknown")
    assert restarted_client.calls == restarted_sender.send_calls == 0
    restarted_service = backend.PostgresService(factory, runtime=restarted)
    assert expected in restarted_service.list_approvals()[0].purchase_status
    restored = _app()
    restored.sidebar.button(key=nav).click().run()
    assert any(expected in node.value for node in restored.markdown)
    types = {event.type for event in restarted_service.list_activity()}
    assert "approval_decided" in types
    assert ("order_submission_result" in types) == bool(sends)
    with session_scope(factory) as session:
        events = session.scalars(select(BusinessEvent).where(BusinessEvent.organization_id == ORG)).all()
        assert sum(event.type == APPLICATION_EVENT_TYPE for event in events) == 1
        assert session.get(PurchaseOrder, (ORG, order_id)).status == (
            "submitted" if scenario == "approved" else "pending_approval")
        if scenario != "budget":
            assert session.get(OrganizationPolicy, ORG).monthly_budget_remaining_rub == (960 if sends else 1000)


def test_manager_decision_isolated_and_claimed_once(runtime_db):
    factory = make_session_factory(runtime_db)
    seed_request(factory, ORG, now=NOW)
    with session_scope(factory) as session:
        session.get(PurchaseOrder, (OTHER, "foreign-order-secret")).material = "Другой материал"
    seed_request(factory, OTHER, identity="their-approval", now=NOW)
    sender = MockOrderSender()
    entered, finish = threading.Event(), threading.Event()

    class BlockingModel(CountedModel):
        def complete(self, **kwargs):
            entered.set()
            assert finish.wait(10)
            return super().complete(**kwargs)

    client = BlockingModel()
    runtime = _runtime(runtime_db, client, sender)
    staff = _runtime(runtime_db, client, sender, identity=RuntimeIdentity(role="staff"))
    local = ManagerDecision(approval_id="try-approval", decision="approved", decided_by=OWNER)
    with pytest.raises(ApprovalUnavailable):
        staff.handle_manager_decision(local, now=NOW)
    with pytest.raises(ApprovalUnavailable):
        runtime.handle_manager_decision(local.model_copy(update={"decided_by": "forged"}), now=NOW)
    with pytest.raises(ApprovalUnavailable):
        runtime.handle_manager_decision(local.model_copy(update={"approval_id": "their-approval"}), now=NOW)
    assert client.calls == sender.send_calls == 0

    with ThreadPoolExecutor() as pool:
        running = pool.submit(runtime.handle_manager_decision, local, now=NOW)
        try:
            assert entered.wait(10)
            with pytest.raises(ExecutionUnresolved):
                runtime.handle_manager_decision(local, now=NOW)
            with pytest.raises(RequestConflict):
                runtime.handle_manager_decision(local.model_copy(update={"decision": "rejected"}), now=NOW)
        finally:
            finish.set()
        assert not running.result().replayed
    assert sender.send_calls == 1
    with session_scope(factory) as session:
        assert session.get(ApprovalRequest, (OTHER, "their-approval")).status == "pending"
