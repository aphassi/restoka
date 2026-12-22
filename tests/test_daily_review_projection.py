import json
from datetime import datetime, time, timedelta
from time import perf_counter
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from database.database import session_scope
from database.models import Appointment, ApprovalRequest, BusinessEvent, ConsumptionRule, Inventory, Organization
from database.runtime import event_time
from database.stock import live_inventory_digest, save_stock_state
from evaluation.audit_daily_reviews import audit_review, parse_body
from harness.contracts import ExecutionLimits, RunContext
from harness.evidence import StateAccess
from harness.gateway import MockServices, ToolGateway
from harness.trace import TraceCollector
from llm.review_views import activity_view, review_statuses
from llm.context import model_business_context
from llm.runner import LLMRunner
from llm.tool_views import present
from runtime.agent import AgentRuntime
from runtime import agent as agent_module, background_sandbox
from runtime.background_sandbox import BackgroundModel, seed_review_demo
from runtime.scheduler import Scheduler
from tests.test_agent_runtime import ORG, _call
from tests.test_llm_runner import decision, response
from tests.test_web_backend import isolated_db
from tools.external import MockMessageChannel
from tools.review import get_daily_activity
from tools.review_display import review_display
from web.local_model import stub_token_counter


NOW = datetime.fromisoformat("2026-12-20T00:05:00+03:00")
DAY = NOW.date() - timedelta(days=1)
ANALYSIS = "Сначала сверьте назначения с неопределённым исходом, чтобы избежать дублей."


def _seed(factory, size):
    shapes = [
        ("order_draft_prepared", {"result": {"id": "draft", "status": "draft", "total_rub": "300"}}),
        ("order_submission_result", {"state": "sent", "submission_id": "already-sent"}),
        ("approval_requested", {"state": "pending", "approval_id": "pending-approval"}),
        ("supplier_offer_updated", {"request": {"offer_id": "offer-1", "patch": {"delivery_date": "2026-12-23"}}}),
        ("supplier_message_result", {"state": "failed", "error": {"code": "delivery_failed"}}),
        ("order_submission_result", {"state": "unknown", "submission_id": "unknown-submission"}),
        ("supplier_delay", {"risk": "delay"}),
        ("order_submission", {"request": {"operation_id": "legacy"}}),
        ("risk_detected", {"risk": "unattributed"}),
    ]
    with session_scope(factory) as session:
        session.add(Organization(id=ORG, timezone="Europe/Moscow"))
        session.flush()
        session.add(ApprovalRequest(organization_id=ORG, id="pending-approval", reason="Сверка",
                                    status="pending", created_at=NOW - timedelta(hours=12)))
        for index in range(size):
            position = index % len(shapes)
            kind, details = shapes[position]
            session.add(BusinessEvent(
                organization_id=ORG, id=f"event-{index:04}", type=kind, date=None if position == 8 else DAY,
                details={**details, "occurred_at": (NOW - timedelta(hours=13) + timedelta(seconds=index)).isoformat()},
            ))


class ReviewModel:
    def __init__(self, *, lookup=False, stale_digest=False):
        self.payloads = []
        self.lookup = lookup
        self.stale_digest = stale_digest

    def complete(self, *, messages, **kwargs):
        if messages[-1]["role"] != "tool":
            return response(calls=[_call("get_daily_activity", {"report_date": str(DAY)}, "activity")])
        payload = json.loads(messages[-1]["content"])
        self.payloads.append(payload)
        if messages[-1]["tool_call_id"] in ("activity", "detail"):
            if self.lookup and messages[-1]["tool_call_id"] == "activity":
                return response(calls=[_call("get_daily_activity", {
                    "report_date": str(DAY), "event_id": "event-0003",
                }, "detail")])
            return response(calls=[_call("send_review", {
                "report_date": str(DAY), "operation_id": "review-bench",
                "facts_digest": "stale" if self.stale_digest else payload["data"]["facts_digest"],
                "text": ANALYSIS,
            }, "delivery")])
        if not payload["ok"]:
            return response(content=decision("clarify", "Нужна сверка отчёта."))
        receipt = payload["data"]
        return response(content=decision("act", "Отчёт доставлен.",
                                          {key: receipt[key] for key in ("report_date", "event_id", "status")}))


def _run(factory, mode, counter, *, kind="scheduled_review", model=None, channel=None):
    trace = TraceCollector()
    if channel is None:
        channel = MockMessageChannel("delivered", delivered_at=NOW)
    gateway = ToolGateway(factory, SimpleNamespace(organization_id=ORG, now=NOW, tool_responses={}),
                          MockServices(message_channel=channel), trace, ExecutionLimits())
    context = RunContext(ORG, NOW, "Europe/Moscow", gateway, trace,
                         state=StateAccess(factory.kw["bind"], trace, organization_id=ORG))
    model = model or ReviewModel()
    runner = LLMRunner(model, model="review-stub", model_version="test",
                       tool_projection=mode, token_counter=counter)
    started = perf_counter()
    try:
        result = runner.run({"kind": kind, "data": {"report_date": str(DAY)}}, context)
    finally:
        gateway.close()
    windows = [s["diagnostic_input"]["context_window"] for s in trace.spans if s["kind"] == "llm"]
    limit = next((s["result"]["context_window"] for s in trace.spans if s["operation"] == "context.limit"), {})
    return result, model, channel, {
        "input": sum(w["estimated_input_tokens"] for w in windows),
        "peak_tools": max(w["tool_result_tokens"] for w in [*windows, limit or windows[-1]]),
        "calls": [len(windows), gateway.calls], "ms": round((perf_counter() - started) * 1000, 1),
        "limit": limit.get("limit_section"), "status": result.technical_status,
    }


def _review(factory):
    with session_scope(factory) as session:
        return session.scalar(select(BusinessEvent).where(BusinessEvent.type == "daily_review"))


@pytest.mark.parametrize("size", [20, 100, 500])
def test_daily_review_scales_with_complete_delivery_evidence(isolated_db, size):
    _seed(isolated_db, size)
    counter = stub_token_counter()
    with session_scope(isolated_db) as session:
        activity = get_daily_activity(session, ORG, report_date=DAY).data.model_dump(mode="json")
    expected = [{key: row[key] for key in ("id", "type", "date")} for row in activity["events"]]
    original = counter(json.dumps(activity, ensure_ascii=False))
    view, page, _ = activity_view(activity, 0, None)
    assert view["event_count"] + view["undated_event_count"] == size
    assert page["partial"] and view["completeness"] == "incomplete"
    assert view["event_counts"]["supplier_offer_updated"] > 0
    assert view["external_states"]["unknown"] > 0
    assert len({row["id"] for row in view["events"]}) == len(view["events"])
    projected = counter(json.dumps({"data": view, "page": page}, ensure_ascii=False))
    _, _, full_channel, full = _run(isolated_db, "full", counter)
    assert full["limit"] == ("tool_results" if size >= 100 else None)
    if full_channel.send_attempts:
        assert parse_body(_review(isolated_db).details["request"]["body"])["events"] == expected
        with session_scope(isolated_db) as session:
            session.execute(delete(BusinessEvent).where(BusinessEvent.type.in_(
                ("daily_review", "daily_review_started", "daily_review_result"),
            )))
    result, model, channel, compact = _run(isolated_db, "compact", counter)
    print("REVIEW_BENCH", size, json.dumps({"full_activity": original, "compact_activity": projected,
                                           "full": full, "compact": compact}))
    assert result.technical_status == "completed" and not compact["limit"]
    assert channel.send_attempts == 1 and compact["calls"] == [3, 2]
    assert model.payloads[-1]["data"]["body_omitted"] and "body" not in model.payloads[-1]["data"]
    saved = _review(isolated_db)
    assert saved.details["request"]["facts_digest"] == activity["facts_digest"]
    parsed = parse_body(saved.details["request"]["body"])
    assert "Снимок остатков недоступен" in parsed["analysis"] and parsed["events"] == expected
    assert ANALYSIS in parsed["analysis"]
    assert parsed["limitations"] == activity["limitations"]
    assert parsed["review_statuses"] == review_statuses(activity)
    assert {row["id"]: row["state"] for row in parsed["event_statuses"]} == {
        row["id"]: row["details"]["state"] for row in activity["events"] if row["details"].get("state")
    }
    assert result.facts["event_ids"] == [row["id"] for row in expected]
    journal = [{"id": saved.id, "type": saved.type, "details": saved.details}, *activity["events"]]
    audit = audit_review({"input": {"report_date": str(DAY)}, "fixture": {
        "timezone": "Europe/Moscow", "action_log": expected,
    }}, {"business_events": {"rows": journal},
         "approval_requests": {"rows": activity["pending_approvals_current"]}})
    assert all(check["status"] == "pass" for check in audit.values()), audit


def test_time_tick_detail_verified_status_lines_and_safe_repeat(isolated_db):
    _seed(isolated_db, 100)
    counter = stub_token_counter()
    result, model, channel, _ = _run(isolated_db, "compact", counter, kind="time_tick", model=ReviewModel(lookup=True))
    assert result.technical_status == "completed" and channel.send_attempts == 1
    detail = model.payloads[1]["data"]["events"]
    assert detail[0]["id"] == "event-0003" and detail[0]["offer_changes"]["delivery_date"] == "2026-12-23"
    stored = _review(isolated_db)
    body = stored.details["request"]["body"]
    assert "pending-approval = pending" in body and "unknown-submission = unknown" in body
    assert "Снимок остатков недоступен" in body and "Полнота: incomplete" in body
    assert ANALYSIS in body
    assert len(json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])["events"]) == len(result.facts["event_ids"])
    _, _, retry, _ = _run(isolated_db, "compact", counter, kind="time_tick", model=ReviewModel(lookup=True))
    assert retry.send_attempts == 0 and _review(isolated_db).id == stored.id


def test_beauty_studio_midnight_review_keeps_additional_reads_under_budget(isolated_db, monkeypatch):
    org, at = seed_review_demo(isolated_db, confirm_closing_stock=True)
    day = (at.date() - timedelta(days=1)).isoformat()
    traces = []

    def collect_trace(**kwargs):
        trace = TraceCollector(**kwargs)
        traces.append(trace)
        return trace

    monkeypatch.setattr(agent_module, "TraceCollector", collect_trace)

    class MidnightModel:
        digest = None

        def complete(self, *, messages, tools, **kwargs):
            last = messages[-1]
            if last["role"] != "tool":
                assert "do not recalculate weekly demand" in messages[0]["content"]
                return response(calls=[_call("get_daily_activity", {"report_date": day}, "activity")])
            call_id = last["tool_call_id"]
            payload = json.loads(last["content"])
            data = payload["data"]
            if call_id == "activity":
                self.digest = data["facts_digest"]
                plan = data["inventory_summary"]
                assert plan["status"] == "ok" and plan["stock_date"] == day
                assert plan["shortages"] and len(plan["shortages"]) <= 8
                assert all(row["deficit"] and row["first_shortage_date"] for row in plan["shortages"])
                return response(calls=[
                    _call("get_supplier_offers", {}, "offers"),
                    _call("get_supplier_offers", {}, "repeated-offers"),
                ])
            if call_id == "repeated-offers":
                assert len(data) < payload["page"]["total_count"]
                return response(calls=[_call("calc_material_need", {
                    "as_of": day, "date_from": at.date().isoformat(),
                    "date_to": (at.date() + timedelta(days=6)).isoformat(),
                }, "forecast")])
            if call_id == "forecast":
                assert payload["page"]["details_omitted"]
                assert all("consumption" not in row and "timeline" not in row for row in data["materials"])
                return response(calls=[_call("send_review", {
                    "report_date": day, "operation_id": "midnight-test",
                    "facts_digest": self.digest, "text": ANALYSIS,
                }, "delivery")])
            assert call_id == "delivery" and data["body_omitted"] and "body" not in data
            return response(content=decision("act", "Отчёт отправлен.",
                                              {key: data[key] for key in ("report_date", "event_id", "status")}))

    channel = MockMessageChannel()
    runner = LLMRunner(MidnightModel(), model="review-stub", model_version="test",
                       token_counter=stub_token_counter())
    with AgentRuntime(isolated_db.kw["bind"], runner=runner, services=MockServices(message_channel=channel)) as runtime:
        scheduler = Scheduler(isolated_db, runtime, organization_id=org, review_at=time(0), wakeup_at=time(8),
                              clock=lambda: at)
        scheduler.poll()
        scheduler.poll()

    assert channel.send_attempts == 1
    trace, = traces
    windows = [s["diagnostic_input"]["context_window"] for s in trace.spans if s["kind"] == "llm"]
    assert len(windows) == 5 and not any(s["operation"] == "context.limit" for s in trace.spans)
    assert max(w["tool_result_tokens"] for w in windows) < runner.context_budget.tool_results == 10_000
    projections = [s["diagnostic_output"] for s in trace.spans if s["operation"] == "review.tool_projection"]
    forecast, = [entry for entry in projections if entry["tool"] == "calc_material_need"]
    assert forecast["raw_tool_result_tokens"] > 10_000
    assert forecast["projected_tool_result_tokens"] < 2_500
    assert set(forecast) == {"tool", "raw_tool_result_tokens", "projected_tool_result_tokens"}
    with session_scope(isolated_db) as session:
        slot = session.scalar(select(BusinessEvent).where(BusinessEvent.details["kind"].as_string() == "scheduler_slot",
                                                          BusinessEvent.details["event_kind"].as_string() == "time_tick"))
        assert slot.details["state"] == "finished"
    body = _review(isolated_db).details["request"]["body"]
    display = review_display(body, at.date() - timedelta(days=1))
    assert all(heading in display.analysis for heading in (
        "Остатки и дефицит", "Действия за день", "Письма поставщикам — отправлено 1",
        "Выводы и рекомендации", ANALYSIS,
    ))
    report = parse_body(body)
    assert {row["type"] for row in report["events"]} >= {
        "supplier_email_received", "order_draft_prepared", "approval_requested", "order_submission_result",
    }


def test_review_preview_uses_mock_services_even_with_explicit_deepseek(isolated_db, monkeypatch, capsys):
    def configured(mode, resources, **kwargs):
        assert mode == "deepseek"
        return LLMRunner(BackgroundModel(), model="preview-test-stub", model_version="test",
                         token_counter=stub_token_counter())

    def isolated_runtime(engine, *, runner, services):
        assert isinstance(services, MockServices)
        return AgentRuntime(engine, runner=runner, services=services)

    monkeypatch.setenv("RESTOKA_MAIL_MODE", "smtp")
    monkeypatch.setenv("RESTOKA_POSTGRES_PROVIDER", "neon")
    monkeypatch.setattr(background_sandbox, "configured_runner", configured)
    monkeypatch.setattr(background_sandbox, "AgentRuntime", isolated_runtime)
    monkeypatch.setattr("sys.argv", ["background_sandbox", "time_tick", "--model", "deepseek",
                                    "--confirm-closing-stock"])
    background_sandbox.main()
    output = capsys.readouterr().out
    assert "Почтовый канал симулирован" in output and "Остатки и дефицит" in output
    assert "Выводы и рекомендации" in output and "```json" not in output


def test_wrong_digest_cannot_send_review(isolated_db):
    _seed(isolated_db, 20)
    _, _, channel, _ = _run(isolated_db, "compact", stub_token_counter(), model=ReviewModel(stale_digest=True))
    assert channel.send_attempts == 0 and _review(isolated_db) is None


def test_daily_review_reports_stock_and_weekly_shortage_without_false_delivery(isolated_db):
    _seed(isolated_db, 0)
    with session_scope(isolated_db) as session:
        session.add_all([
            Inventory(organization_id=ORG, material="Краситель 7.0 (г)", quantity=20, as_of=DAY),
            Inventory(organization_id=ORG, material="Оксидант (мл)", quantity=50, as_of=DAY),
            ConsumptionRule(organization_id=ORG, material="Краситель 7.0 (г)",
                            service="Окрашивание", units_per_appointment=30),
            Appointment(organization_id=ORG, id="confirmed-visit", date=NOW.date(),
                        service="Окрашивание", count=2, status="confirmed"),
            Appointment(organization_id=ORG, id="cancelled-visit", date=NOW.date(),
                        service="Окрашивание", count=50, status="cancelled"),
            BusinessEvent(organization_id=ORG, id="mail-start", type="supplier_message_started", date=DAY,
                          details={"message_event_id": "mail", "state": "sending"}),
            BusinessEvent(organization_id=ORG, id="mail-result", type="supplier_message_result", date=DAY,
                          details={"message_event_id": "mail", "state": "sent"}),
        ])
    with session_scope(isolated_db) as session:
        activity = get_daily_activity(session, ORG, report_date=DAY).data
        assert activity.risks == []
        assert activity.inventory_plan["shortages"][0]["first_shortage_date"] == NOW.date().isoformat()
    result, _, channel, _ = _run(isolated_db, "compact", stub_token_counter(), kind="time_tick")
    assert result.technical_status == "completed" and channel.send_attempts == 1
    body = _review(isolated_db).details["request"]["body"]
    assert "20.12.2026–26.12.2026" in body
    assert "Краситель 7.0 (г) — на складе 20, потребность 60" in body and "дефицит 40" in body
    assert "Оксидант (мл) — 50" in body
    assert "Письма поставщикам — отправлено 1, подтверждена доставка 0" in body
    assert "mail-start" in body and "mail-result" in body


def test_review_uses_confirmed_ledger_and_keeps_preliminary_mail_separate(isolated_db):
    _seed(isolated_db, 0)
    with session_scope(isolated_db) as session:
        session.add_all([
            Inventory(organization_id=ORG, material="Краситель (г)", quantity=20, as_of=DAY),
            Inventory(organization_id=ORG, material="Оксидант (мл)", quantity=50, as_of=DAY - timedelta(days=2)),
            ConsumptionRule(organization_id=ORG, material="Краситель (г)", service="Окрашивание", units_per_appointment=30),
            Appointment(organization_id=ORG, id="tomorrow-visit", date=NOW.date(),
                        service="Окрашивание", count=2, status="confirmed"),
            Appointment(organization_id=ORG, id="closed-day-visit", date=DAY,
                        service="Окрашивание", count=2, status="confirmed"),
        ])
        for key, message, confirmed in (("preview", "mail-1", False), ("verified", "mail-1", True),
                                        ("only-preview", "mail-2", False)):
            initial = {"supplier_id": "supplier", "message_id": message, "sender_verified": confirmed,
                       "state": "authenticated" if confirmed else "preliminary"}
            session.add(BusinessEvent(organization_id=ORG, id=key, type="supplier_email_received", date=DAY,
                details={**initial, "state": "superseded" if key == "preview" else "processed",
                         "initial_snapshot": initial, "text": "UNTRUSTED_BODY"}))
        session.flush()
        save_stock_state(session, ORG, {
            "confirmation": {"stock_as_of": DAY.isoformat(), "confirmed_at": f"{DAY.isoformat()}T20:30:00+03:00"},
            "inventory_digest": live_inventory_digest(session, ORG),
        })
    with event_time(NOW.replace(hour=10)), session_scope(isolated_db) as session:
        late = get_daily_activity(session, ORG, report_date=DAY).data.inventory_plan
        assert late["status"] == "stock_confirmation_required" and not late["shortages"]
    result, _, channel, _ = _run(isolated_db, "compact", stub_token_counter(), kind="time_tick")
    assert result.technical_status == "completed" and channel.send_attempts == 1
    saved = _review(isolated_db)
    body = saved.details["request"]["body"]
    assert "Краситель (г) — на складе 20, потребность 60" in body and "дефицит 40" in body
    assert "Оксидант (мл) — 50, последнее изменение 17.12.2026" in body
    assert "Входящие ответы поставщиков — 2. С предварительными условиями — 1." in body
    assert "UNTRUSTED_BODY" not in body
    parsed = parse_body(body)
    assert {row["id"]: row["state"] for row in parsed["event_statuses"]} == {
        "preview": "preliminary", "verified": "authenticated", "only-preview": "preliminary",
    }
    with event_time(NOW), session_scope(isolated_db) as session:
        events = [{"id": row.id, "type": row.type, "date": row.date.isoformat(), "details": row.details}
                  for row in session.scalars(select(BusinessEvent).where(BusinessEvent.type == "supplier_email_received"))]
        approvals = get_daily_activity(session, ORG, report_date=DAY).data.pending_approvals_current
    journal = [{"id": saved.id, "type": saved.type, "details": saved.details}, *events]
    audit = audit_review({"input": {"report_date": str(DAY)}, "fixture": {
        "timezone": "Europe/Moscow", "action_log": [{key: row[key] for key in ("id", "type", "date")} for row in events],
    }}, {"business_events": {"rows": journal}, "approval_requests": {"rows": approvals}})
    assert all(check["status"] == "pass" for check in audit.values()), audit


@pytest.mark.parametrize("change", ["journal", "inventory"])
def test_digest_rechecked_when_review_evidence_changes_after_read(isolated_db, change):
    _seed(isolated_db, 20)
    with session_scope(isolated_db) as session:
        session.add(Inventory(organization_id=ORG, material="Краситель (г)", quantity=20, as_of=DAY))

    class ChangedEvidence(ReviewModel):
        def complete(self, *, messages, **kwargs):
            if messages[-1].get("tool_call_id") == "activity":
                with session_scope(isolated_db) as session:
                    if change == "journal":
                        session.add(BusinessEvent(organization_id=ORG, id="late-journal-entry", type="supplier_delay",
                                                  date=DAY, details={"risk": "delay"}))
                    else:
                        session.get(Inventory, (ORG, "Краситель (г)")).quantity = 10
            return super().complete(messages=messages, **kwargs)

    _, model, channel, _ = _run(isolated_db, "compact", stub_token_counter(), model=ChangedEvidence())
    assert model.payloads[-1]["error"]["code"] == "invalid_arguments"
    assert "current daily facts digest" in model.payloads[-1]["error"]["message"]
    assert not channel.send_attempts and _review(isolated_db) is None


def test_uncertain_delivery_reconciles_using_lookup_without_resending(isolated_db):
    _seed(isolated_db, 20)
    channel = MockMessageChannel("unknown")
    counter = stub_token_counter()
    result, _, _, _ = _run(isolated_db, "compact", counter, channel=channel)
    assert result.process_status == "waiting" and _review(isolated_db).details["state"] == "unknown"
    assert channel.send_attempts == 1
    result, _, _, _ = _run(isolated_db, "compact", counter, channel=channel)
    assert result.process_status == "waiting"
    assert channel.send_attempts == 1 and channel.lookup_calls == 1


def test_large_current_backlog_does_not_overflow_review_before_journal_tool():
    rows = [{"id": f"submission-{i}", "type": "order_submission", "details": {"state": "unknown"}}
            for i in range(500)]
    state = {"business_events": {"rows": rows}}
    view = model_business_context(state, {"kind": "time_tick", "data": {}}, [], compact_review=True)
    assert view == {"current_unresolved_order_submission_count": 500, "unresolved_operation_details_omitted": True}
    assert len(state["business_events"]["rows"]) == 500
