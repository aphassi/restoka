import json
from datetime import timedelta

from sqlalchemy import select

from database.database import make_session_factory, session_scope
from database.models import Appointment, BusinessEvent, ConsumptionRule, Conversation, OrganizationPolicy, PurchaseOrder
from database.models import Supplier, SupplierOffer
from harness.contracts import ExternalResultEvent, ScenarioEvent, SupplierReplyEvent
from harness.gateway import MockServices
from llm.runner import LLMRunner
from runtime.agent import AgentRuntime, RequestConflict, RuntimeIdentity
from runtime.background_sandbox import BackgroundModel
from tests.test_agent_runtime import NOW, ORG, _call, runtime_db
from tests.test_llm_runner import decision, response
from tests.test_web_backend import backend_mode
from tests.test_web_chat import _app, integrated_chat
from tools.external import MockMessageChannel, MockOrderSender
from web.backend import PostgresService

import pytest


class Model:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.calls = 0

    def complete(self, **kwargs):
        self.calls += 1
        return next(self.steps)(kwargs["messages"][-1])


def call(name, **args):
    return lambda _: response(calls=[_call(name, args, identity=name)])


def final(_):
    return response(content=decision())


def run(engine, model, services=None, **kwargs):
    return AgentRuntime(engine, runner=LLMRunner(model, model="background-stub", model_version="test",
                                                 token_counter=len), services=services, **kwargs)


def test_review_and_message_observation_in_web(integrated_chat):
    engine = integrated_chat
    factory = make_session_factory(engine)
    channel = MockMessageChannel("unknown")
    runtime = run(engine, BackgroundModel(), MockServices(message_channel=channel))
    tick = ScenarioEvent(kind="time_tick", event_id="clock-a", at=NOW)
    first = runtime.handle_trusted_event(tick)
    assert first.operation_outcome == "unknown"
    replay = run(engine, Model()).handle_trusted_event(tick.model_copy(update={"event_id": "clock-b"}))
    assert replay.replayed and replay.event_id == first.event_id and channel.send_calls == 1
    assert runtime.handle_trusted_event(tick.model_copy(update={"at": NOW + timedelta(days=1)})).replayed
    with session_scope(factory) as session:
        review = session.scalar(select(BusinessEvent).where(BusinessEvent.type == "daily_review"))
        operation_id = review.details["request"]["operation_id"]
    callback = ScenarioEvent(kind="external_result", event_id="receipt", at=NOW + timedelta(minutes=1),
                             external=ExternalResultEvent(service="message", operation_id=operation_id,
                                                          outcome="delivered"))
    resolver = Model(final, final)
    runtime = run(engine, resolver)
    assert runtime.handle_trusted_event(callback).conversation_id is None
    calls = resolver.calls
    assert runtime.handle_trusted_event(callback).replayed
    assert resolver.calls == calls and channel.send_calls == 1
    service = PostgresService(factory)
    assert len(service.list_reviews()) == 1
    assert service.list_reviews()[0].delivery_status == "delivered"
    assert not service.list_conversations()
    app = _app()
    app.sidebar.button(key="restoka_nav_reviews").click().run()
    assert not app.exception
    assert any("Остатки и дефицит" in item.value for item in app.markdown)
    app.sidebar.button(key="restoka_nav_activity").click().run()
    assert not app.exception
    assert "Результат отправки ревью" in str(app)


def test_supplier_event_verified_and_replayed(runtime_db):
    factory = make_session_factory(runtime_db)
    day = NOW.date().isoformat()
    offer = dict(id="offer", supplier_id="local-supplier", material="Свой материал",
                 quantity="10", unit_price_rub="20", delivery_fee_rub="0", delivery_date=day,
                 confirmed=True, confirmed_quantity=None)
    with session_scope(factory) as session:
        session.add(SupplierOffer(organization_id=ORG, **offer))
    reply = SupplierReplyEvent(supplier_id="local-supplier", offer_id="offer", message_id="supplier-ref",
                               revision=1, text="Цена теперь 25", changes={"unit_price_rub": "25"})
    event = ScenarioEvent(kind="supplier_reply", event_id="relay-1", at=NOW, supplier=reply)
    valid = Model(call("get_supplier_reply", supplier_id=reply.supplier_id, message_id=reply.message_id),
                  call("process_supplier_reply", supplier_id=reply.supplier_id, message_id=reply.message_id,
                       expected=offer, changes=reply.changes), final)
    runtime = run(runtime_db, valid)
    with pytest.raises(ValueError):
        run(runtime_db, Model(), identity=RuntimeIdentity(role="staff")).handle_trusted_event(event)
    with pytest.raises(ValueError):
        run(runtime_db, Model(), identity=RuntimeIdentity(organization_id="other-tenant")).handle_trusted_event(event)
    assert runtime.handle_trusted_event(event).conversation_id is None
    assert runtime.handle_trusted_event(event.model_copy(update={"event_id": "relay-2"})).replayed
    with pytest.raises(RequestConflict):
        runtime.handle_trusted_event(event.model_copy(update={"supplier": reply.model_copy(update={"text": "Подмена"})}))
    with session_scope(factory) as session:
        assert session.get(SupplierOffer, (ORG, "offer")).unit_price_rub == 25
        assert session.scalar(select(Conversation).where(Conversation.organization_id == ORG, Conversation.user_id == "beauty-studio-manager")) is None
    assert "supplier_offer_updated" in {item.type for item in PostgresService(factory).list_activity()}


@pytest.mark.parametrize("event_kind", ["scheduled_wakeup", "salon_data_changed"])
def test_wakeup_order_and_lookup_without_resend(runtime_db, event_kind):
    factory = make_session_factory(runtime_db)
    day = NOW.date().isoformat()
    material = "Свой материал"
    with session_scope(factory) as session:
        session.add_all([
            Appointment(organization_id=ORG, id="visit", date=NOW.date(), service="Стрижка", count=10),
            ConsumptionRule(organization_id=ORG, material=material, service="Стрижка", units_per_appointment=1),
            OrganizationPolicy(organization_id=ORG, auto_order_limit_rub=100, monthly_budget_remaining_rub=100,
                               automatic_ordering_enabled=True, mandatory_human_approval=False,
                               approval_required_for_new_supplier=False),
            SupplierOffer(organization_id=ORG, id="offer", supplier_id="local-supplier", material=material,
                          quantity=10, unit_price_rub=2, delivery_fee_rub=0, delivery_date=NOW.date(), confirmed=True),
        ])
    terms = dict(as_of=day, required_by=day, offer_id="offer")
    def create(last):
        return call("create_order", **terms, order_id=json.loads(last["content"])["data"]["id"],
                    operation_id="buy", idempotency_key="buy-key")(last)
    def dispatch(last):
        return call("dispatch_order", as_of=day, submission_id=json.loads(last["content"])["data"]["submission_id"])(last)
    model = Model(call("calc_material_need", date_from=day, date_to=day, as_of=day),
                  call("compare_suppliers", material=material, quantity="5", as_of=day, required_by=day),
                  call("prepare_draft", **terms, need_from=day, material=material, quantity="5",
                       operation_id="draft", idempotency_key="draft-key"), create, dispatch, final)
    sender = MockOrderSender("unknown")
    event_id = "wake"
    occurred_at = None
    if event_kind == "salon_data_changed":
        occurred_at = NOW
        with session_scope(factory) as session:
            session.add(BusinessEvent(organization_id=ORG, id=event_id, type=event_kind, date=NOW.date(),
                                      details={"occurred_at": NOW.isoformat(), "needs_analysis": True,
                                               "changes": {"inventory": 1}, "conflicts": {}, "stock_as_of": day}))
    event = ScenarioEvent(kind=event_kind, event_id=event_id, at=NOW, occurred_at=occurred_at)
    runtime = run(runtime_db, model, MockServices(order_sender=sender))
    result = runtime.handle_trusted_event(event)
    assert result.operation_outcome == "unknown"
    redelivery = event.model_copy(update={"event_id": "new-wake"}) if occurred_at is None else event
    assert runtime.handle_trusted_event(redelivery).replayed
    with session_scope(factory) as session:
        row = session.scalar(select(BusinessEvent).where(BusinessEvent.type == "order_submission"))
        assert row.details["state"] == "unknown"
        submission_id = row.id
    callback = ScenarioEvent(kind="external_result", event_id="observation", at=NOW + timedelta(minutes=1),
                             external=ExternalResultEvent(service="order", operation_id="buy", outcome="sent"))
    restarted = run(runtime_db, Model(call("dispatch_order", as_of=day, submission_id=submission_id), final))
    assert restarted.handle_trusted_event(callback).operation_outcome is None
    assert restarted.handle_trusted_event(callback).replayed
    assert sender.send_calls == 1
    with session_scope(factory) as session:
        assert [row.status for row in session.scalars(select(PurchaseOrder).where(
            PurchaseOrder.organization_id == ORG))] == ["submitted"]
        assert session.get(OrganizationPolicy, ORG).monthly_budget_remaining_rub == 90
        assert session.scalar(select(Conversation).where(Conversation.organization_id == ORG, Conversation.user_id == "beauty-studio-manager")) is None
    assert any(item.status == "Отправлено · тестовый канал"
               for item in PostgresService(factory).list_activity())
