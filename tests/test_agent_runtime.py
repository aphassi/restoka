import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from threading import Event
from uuid import uuid4

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from database.database import make_engine, make_session_factory, session_scope
from database.models import (
    APPLICATION_EVENT_TYPE, Base, BusinessEvent, Conversation, Inventory, Message, Organization, PurchaseOrder, Supplier,
)
from harness.contracts import ExecutionLimits, RunResult
from harness.gateway import MockServices
from llm.clients import ModelTimeoutError
from llm.runner import LLMRunner
from runtime.agent import AgentRuntime, ConversationUnavailable, ExecutionUnresolved, RequestConflict, UserMessage
from tests.test_llm_runner import ScriptedClient, decision, response
from tools.external import MockMessageChannel


ORG = "beauty-studio-test"
OTHER = "other-tenant"
OWNER = "beauty-studio-manager"
NOW = datetime.fromisoformat("2026-12-19T20:00:00+03:00")


@pytest.fixture
def runtime_db(monkeypatch):
    url = os.getenv("RESTOKA_RUNTIME_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RESTOKA_RUNTIME_TEST_DATABASE_URL for PostgreSQL runtime integration")
    parsed = make_url(url)
    if parsed.host not in ("localhost", "127.0.0.1", "::1") or parsed.query:
        pytest.fail("The runtime tests require a local PostgreSQL URL")
    monkeypatch.setenv("RESTOKA_LANGFUSE_ENABLED", "0")
    engine = make_engine(url)
    schema = f"test_agent_runtime_{uuid4().hex}"
    scoped = engine.execution_options(schema_translate_map={None: schema})
    try:
        with scoped.begin() as conn:
            conn.execute(CreateSchema(schema))
            Base.metadata.create_all(conn)
        with session_scope(make_session_factory(scoped)) as session:
            session.add_all(Organization(id=org, timezone="Europe/Moscow") for org in (ORG, OTHER))
            session.flush()
            session.add_all([
                Inventory(organization_id=ORG, material="Свой материал", quantity=5, as_of=NOW.date()),
                Inventory(organization_id=OTHER, material="Чужой запас", quantity=99, as_of=NOW.date()),
                PurchaseOrder(organization_id=OTHER, id="foreign-order-secret", status="draft"),
                Conversation(organization_id=OTHER, id="foreign-chat", user_id=OWNER, created_at=NOW),
                Conversation(organization_id=ORG, id="other-user-chat", user_id="other-user", created_at=NOW),
                Supplier(organization_id=ORG, id="local-supplier", approved=True),
            ])
        yield scoped
        assert scoped.pool.checkedout() == 0
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        engine.dispose()


def _runtime(engine, client, **kwargs):
    return AgentRuntime(engine, runner=LLMRunner(client, model="scripted-local", model_version="test"), **kwargs)


def _message(request_id, text="Покажи остатки.", conversation_id=None):
    return UserMessage(request_id=request_id, text=text, conversation_id=conversation_id)


def _call(name, arguments=None, identity="call-test"):
    return {"id": identity, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments or {})}}


def _messages(engine, conversation_id):
    with session_scope(make_session_factory(engine)) as session:
        return session.scalars(select(Message).where(
            Message.organization_id == ORG, Message.conversation_id == conversation_id,
        ).order_by(Message.sequence)).all()


def test_persistent_history_and_org_isolation(runtime_db):
    client = ScriptedClient([
        response(calls=[_call("get_inventory"), _call("get_daily_activity", {"report_date": "2026-12-19"}, "daily")]),
        response(content=decision(text="Остатки проверены.")),
    ])
    with _runtime(runtime_db, client) as runtime:
        first = runtime.handle_user_message(_message("first"), now=NOW)
        assert isinstance(first.result, RunResult)
        assert first.result.technical_status == "completed" and first.result.action == "act"
        assert first.result.text == "Остатки проверены." and first.trace_id
        for chat in ("foreign-chat", "other-user-chat"):
            with pytest.raises(ConversationUnavailable):
                runtime.handle_user_message(_message("unauthorized", conversation_id=chat), now=NOW)
    first_exchange = client.calls[1]["messages"]
    tool_results = {entry["tool_call_id"]: json.loads(entry["content"]) for entry in first_exchange if entry["role"] == "tool"}
    assert "Свой материал" in str(tool_results["call-test"])
    assert "Чужой запас" not in str(tool_results["call-test"])
    assert first.event_id not in str(tool_results["daily"]) and APPLICATION_EVENT_TYPE not in str(tool_results["daily"])
    assert "foreign-order-secret" not in str(first_exchange)
    assert [row.role for row in _messages(runtime_db, first.conversation_id)] == [
        "user", "assistant", "tool", "tool", "assistant",
    ]

    next_client = ScriptedClient([response(content=decision("clarify", "Что уточнить?", status="waiting"))])
    with _runtime(runtime_db, next_client) as restarted:
        replay = restarted.handle_user_message(_message("first"), now=NOW + timedelta(seconds=1))
        assert replay == first.model_copy(update={"replayed": True})
        assert not next_client.calls
        followup = _message("followup", "Продолжай.", first.conversation_id)
        second = restarted.handle_user_message(followup, now=NOW + timedelta(seconds=2))
        assert second.conversation_id == first.conversation_id and second.event_id != first.event_id
        assert second.result.technical_status == "completed" and second.result.process_status == "waiting"
        assert "Остатки проверены." in str(next_client.calls[0]["messages"])
        assert len(_messages(runtime_db, first.conversation_id)) == 7
        with pytest.raises(RequestConflict):
            restarted.handle_user_message(_message("first", "Другой текст"), now=NOW)
        with pytest.raises(RequestConflict):
            restarted.handle_user_message(_message("first", conversation_id=first.conversation_id), now=NOW)
    with session_scope(make_session_factory(runtime_db)) as session:
        assert session.scalar(select(func.count()).select_from(Conversation).where(
            Conversation.organization_id == ORG, Conversation.user_id == OWNER,
        )) == 1


def test_concurrent_claim_and_serialization_without_long_transaction(runtime_db):
    started, release = Event(), Event()

    class BlockingModel:
        def complete(self, **kwargs):
            started.set()
            assert release.wait(5)
            return response(content=decision("clarify", "Какой материал уточнить?", status="waiting"))

    concurrent = ScriptedClient([])
    with _runtime(runtime_db, BlockingModel()) as first, _runtime(runtime_db, concurrent) as second:
        with ThreadPoolExecutor(max_workers=1) as threads:
            future = threads.submit(first.handle_user_message, _message("concurrent"), now=NOW)
            try:
                assert started.wait(5)
                assert runtime_db.pool.checkedout() == 0
                with pytest.raises(ExecutionUnresolved) as duplicate:
                    second.handle_user_message(_message("concurrent"), now=NOW)
                with pytest.raises(ExecutionUnresolved) as later:
                    second.handle_user_message(_message("later", conversation_id=duplicate.value.conversation_id), now=NOW)
                assert later.value.event_id == duplicate.value.event_id
                with pytest.raises(RequestConflict):
                    second.handle_user_message(_message("concurrent", "Конфликт"), now=NOW)
            finally:
                release.set()
            result = future.result(timeout=5)
        assert second.handle_user_message(_message("concurrent"), now=NOW).replayed
        assert duplicate.value.conversation_id == result.conversation_id
        assert len(_messages(runtime_db, result.conversation_id)) == 2 and not concurrent.calls


@pytest.mark.parametrize("error,expected", [(RuntimeError, "error"), (ModelTimeoutError, "timeout")])
def test_provider_failure_has_stable_result(runtime_db, error, expected):
    class FailedModel:
        calls = 0

        def complete(self, **kwargs):
            self.calls += 1
            raise error("private provider details")

    model = FailedModel()
    with _runtime(runtime_db, model) as runtime:
        result = runtime.handle_user_message(_message("failed"), now=NOW)
        assert result.result.technical_status == expected and result.result.process_status == "error"
        assert result.operation_outcome is None and "private provider details" not in result.result.text
        assert runtime.handle_user_message(_message("failed"), now=NOW).replayed and model.calls == 1
        assert [row.role for row in _messages(runtime_db, result.conversation_id)] == ["user"]
    with pytest.raises(RuntimeError, match="closed"):
        runtime.handle_user_message(_message("closed"), now=NOW)


@pytest.mark.parametrize("delivery", ["unknown", "sent"])
def test_external_operation_is_simulated_and_not_repeated(runtime_db, delivery):
    mocks = MockServices(message_channel=MockMessageChannel(delivery))
    client = ScriptedClient([
        response(calls=[_call("send_supplier_message", {
            "supplier_id": "local-supplier", "text": "Уточните статус.", "operation_id": "supplier-operation",
        })]),
        response(content=decision("clarify", "Ждём сведения.", status="waiting")),
    ])
    with _runtime(runtime_db, client, services=mocks) as runtime:
        result = runtime.handle_user_message(_message("supplier", "Уточни статус у поставщика."), now=NOW)
        assert result.external_mode == "simulated"
        assert result.result.technical_status == "completed" and result.result.process_status == "waiting"
        assert result.operation_outcome == ("unknown" if delivery == "unknown" else None)
        assert runtime.handle_user_message(_message("supplier", "Уточни статус у поставщика."), now=NOW).replayed
        assert len(client.calls) == 2 and mocks.message_channel.send_attempts == 1
    with session_scope(make_session_factory(runtime_db)) as session:
        saved = session.scalar(select(BusinessEvent).where(BusinessEvent.organization_id == ORG,
                                  BusinessEvent.type == "supplier_message"))
        assert saved.details["state"] == delivery
        assert (saved.details["receipt"]["reference"] or "").startswith("mock-message:") == (delivery == "sent")


def test_interrupted_finalization_blocks_unsafe_retries(runtime_db, monkeypatch):
    def fail_finish(_):
        raise RuntimeError("completion was not persisted")

    client = ScriptedClient([response(content=decision("clarify", "Какой материал уточнить?", status="waiting"))])
    with _runtime(runtime_db, client) as first:
        monkeypatch.setattr(first, "_finish", fail_finish)
        with pytest.raises(ExecutionUnresolved) as interrupted:
            first.handle_user_message(_message("interrupted"), now=NOW)
    conversation_id = interrupted.value.conversation_id
    assert len(_messages(runtime_db, conversation_id)) == 2
    with session_scope(make_session_factory(runtime_db)) as session:
        claimed = session.get(BusinessEvent, (ORG, interrupted.value.event_id))
        assert claimed.details["state"] == "running" and claimed.details["run_id"]
    no_model = ScriptedClient([])
    with _runtime(runtime_db, no_model) as restarted:
        with pytest.raises(ExecutionUnresolved):
            restarted.handle_user_message(_message("interrupted"), now=NOW)
        with pytest.raises(ExecutionUnresolved):
            restarted.handle_user_message(_message("next", conversation_id=conversation_id), now=NOW)
        assert not no_model.calls


def test_gateway_respects_runtime_step_limits(runtime_db):
    client = ScriptedClient([response(calls=[_call("get_inventory")])])
    with _runtime(runtime_db, client, limits=ExecutionLimits(max_steps=1)) as runtime:
        result = runtime.handle_user_message(_message("limited"), now=NOW)
        assert result.result.technical_status == "limit_exceeded" and len(client.calls) == 1
        assert runtime.handle_user_message(_message("limited"), now=NOW).replayed


def test_runtime_records_existing_usage_and_cost_telemetry(runtime_db, monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("harness.trace.restoka_tracer", lambda: provider.get_tracer("runtime-test"))
    client = ScriptedClient([response(content=decision("clarify", "Какой материал уточнить?", status="waiting"))])
    runner = LLMRunner(client, model="scripted-local", model_version="test",
                       input_price_per_million=Decimal("1"), output_price_per_million=Decimal("2"))
    try:
        with AgentRuntime(runtime_db, runner=runner) as runtime:
            result = runtime.handle_user_message(_message("trace", "Текст только для модели."), now=NOW)
        spans = exporter.get_finished_spans()
        model_span = next(span for span in spans if span.name == "llm.call")
        assert model_span.attributes["restoka.run_id"] == result.run_id
        assert model_span.attributes["gen_ai.usage.input_tokens"] == 18
        assert model_span.attributes["restoka.cost_usd"] == pytest.approx(0.000042)
        assert "Текст только для модели" not in str([span.attributes for span in spans])
        assert any(span.name == "state.mark_event_processed" for span in spans)
    finally:
        provider.shutdown()
