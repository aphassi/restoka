"""Preview a background event in a disposable local PostgreSQL schema."""

import argparse
import json
import os
from contextlib import ExitStack
from datetime import datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from database.database import make_engine, make_session_factory, session_scope
from database.models import Appointment, ApprovalRequest, Base, BusinessEvent, ConsumptionRule, Inventory, Organization
from database.models import PurchaseOrder
from database.stock import closing_time, seed_stock_state
from harness.contracts import ScenarioEvent
from harness.gateway import MockServices
from llm.tokens import tokenizer_for_model
from runtime.agent import AgentRuntime
from runtime.model import configured_runner
from tools.review_display import review_display


class BackgroundModel:
    """A small scripted transport. The runner and tools own the business logic."""

    def complete(self, *, model, messages, tools, temperature):
        last = messages[-1]
        if last["role"] != "tool":
            event = json.loads(last["content"])
            if event["kind"] == "time_tick":
                day = event["data"]["report_date"]
                return self.tool("get_daily_activity", report_date=day)
            if event["kind"] == "supplier_reply":
                return self.tool("get_supplier_reply", supplier_id=event["data"]["supplier_id"],
                                 message_id=event["data"]["message_id"])
            clock = json.loads(messages[1]["content"])
            day = datetime.fromisoformat(clock["now"]).astimezone(ZoneInfo(clock["timezone"])).date().isoformat()
            if event["kind"] == "salon_data_changed":
                return self.tool("get_inventory")
            return self.tool("calc_material_need", as_of=event["data"].get("stock_as_of") or day, date_from=day,
                             date_to=(datetime.fromisoformat(day).date() + timedelta(days=6)).isoformat())
        result = json.loads(last["content"])
        event = next((json.loads(message["content"]) for message in reversed(messages)
                      if message["role"] == "user"), {})
        if event.get("kind") == "salon_data_changed":
            if last["tool_call_id"] == "get_inventory" and result["ok"]:
                clock = json.loads(messages[1]["content"])
                day = datetime.fromisoformat(clock["now"]).astimezone(ZoneInfo(clock["timezone"])).date()
                return self.tool("calc_material_need", as_of=(event["data"].get("stock_as_of") or event["data"].get("stock_observed_on") or day.isoformat()),
                                 date_from=day.isoformat(),
                                 date_to=(day + timedelta(days=6)).isoformat())
        if (event.get("kind") in ("salon_data_changed", "scheduled_wakeup")
                and last["tool_call_id"] == "calc_material_need" and result["ok"]):
            need = result["data"]
            for material in need["materials"]:
                due = material["first_shortage_date"]
                if due:
                    quantity = material.get("first_shortage_deficit") or next(
                        point["shortage"] for point in material["timeline"] if point["date"] == due)
                    return self.tool("compare_suppliers", material=material["material"],
                                     quantity=quantity, as_of=need["date_from"], required_by=due)
        if last["tool_call_id"] == "get_supplier_reply" and result["ok"]:
            reply = result["data"]
            return self.tool("process_supplier_reply", supplier_id=reply["supplier_id"],
                             message_id=reply["message_id"], **json.loads(reply["text"]))
        if last["tool_call_id"] == "get_daily_activity" and result["ok"]:
            activity = result["data"]
            day = activity["report_date"]
            return self.tool("send_review", report_date=day, facts_digest=activity["facts_digest"],
                             operation_id=f"sandbox-review-{day}", text="Проведена проверка журнала салона.")
        note = None
        if event.get("kind") in ("salon_data_changed", "scheduled_wakeup") and result["ok"]:
            note = ("Выявлена нехватка материала, условия поставщиков проверены."
                    if last["tool_call_id"] == "compare_suppliers"
                    else "Потребность проверена. На ближайшую неделю дефицит не выявлен.")
        content = {"action": "act" if result["ok"] else "escalate",
                   "text": note or ("Результат проверки сохранён." if result["ok"] else "Требуется проверка данных."),
                   "facts": {}, "process_status": "completed" if result["ok"] else "waiting"}
        return {"choices": [{"message": {"role": "assistant", "content": json.dumps(content)}}]}

    @staticmethod
    def tool(name, **arguments):
        return {"choices": [{"message": {"role": "assistant", "tool_calls": [{
            "id": name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }]}}]}


def seed_review_demo(factory, *, confirm_closing_stock=False):
    """Import Beauty Studio and add a small synthetic day to the isolated schema."""
    from database.import_salon import import_salon

    fixture = import_salon(factory)
    org = fixture["organization_id"]
    zone = ZoneInfo(fixture["timezone"])
    day = datetime.fromisoformat(fixture["now"]).astimezone(zone).date()
    recorded_at = datetime.combine(day, time(16), zone)
    review_at = datetime.combine(day + timedelta(days=1), time(0), zone)
    material = "Краситель 7.0 (г)"
    order = {"id": "preview-draft", "supplier_id": "velvet-pro", "material": material,
             "quantity": "600", "total_rub": "5000", "status": "pending_approval"}
    with session_scope(factory) as session:
        if confirm_closing_stock:
            seed_stock_state(session, {**fixture, "stock_confirmation": {
                "stock_as_of": day.isoformat(),
                "confirmed_at": datetime.combine(day, closing_time(), zone).isoformat(),
            }})
        session.add(PurchaseOrder(organization_id=org, **order))
        session.flush()
        session.add(ApprovalRequest(organization_id=org, id="preview-approval", order_id=order["id"],
                                    status="pending", reason="Сверка условий поставщика", created_at=recorded_at))
        records = (
            ("supplier_message_result", {"message_event_id": "preview-quote", "state": "sent"}),
            ("supplier_email_received", {"supplier_id": "velvet-pro", "sender_verified": False, "state": "preliminary"}),
            ("order_draft_prepared", {"result": order}),
            ("approval_requested", {"approval_id": "preview-approval", "order_id": order["id"], "state": "pending"}),
            ("order_submission_result", {"submission_id": "preview-unresolved", "state": "unknown"}),
        )
        session.add_all(BusinessEvent(
            id=f"preview-{kind}", organization_id=org, date=day, type=kind,
            details={"occurred_at": recorded_at.isoformat(), **details},
        ) for kind, details in records)
    return org, review_at


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("time_tick", "scheduled_wakeup"))
    parser.add_argument("--model", choices=("stub", "deepseek"), default="stub")
    parser.add_argument("--confirm-closing-stock", action="store_true",
                        help="simulate an end-of-day stock confirmation for the review forecast")
    args = parser.parse_args()
    if args.kind != "time_tick" and (args.model != "stub" or args.confirm_closing_stock):
        parser.error("--model deepseek and --confirm-closing-stock require time_tick")
    url = make_url(os.environ.get("RESTOKA_WEB_DATABASE_URL", "postgresql+psycopg://localhost/restoka_web_test"))
    if (url.drivername != "postgresql+psycopg" or url.host not in ("localhost", "127.0.0.1", "::1")
            or url.database != "restoka_web_test" or url.query):
        parser.error("Use local PostgreSQL restoka_web_test without URL options")
    os.environ["RESTOKA_LANGFUSE_ENABLED"] = "0"
    engine = make_engine(url)
    schema = f"manual_background_{uuid4().hex}"
    scoped = engine.execution_options(schema_translate_map={None: schema})
    try:
        with engine.begin() as conn:
            conn.execute(CreateSchema(schema))
        Base.metadata.create_all(scoped)
        factory = make_session_factory(scoped)
        if args.kind == "time_tick":
            org, at = seed_review_demo(factory, confirm_closing_stock=args.confirm_closing_stock)
        else:
            org = "beauty-studio-test"
            at = datetime.fromisoformat("2026-12-19T20:00:00+03:00")
            with session_scope(factory) as session:
                session.add(Organization(id=org, timezone="Europe/Moscow"))
                session.flush()
                session.add_all([
                    Appointment(organization_id=org, id="sandbox-visit", date=at.date(), service="Стрижка", count=3),
                    ConsumptionRule(organization_id=org, material="Шампунь", service="Стрижка", units_per_appointment=1),
                    Inventory(organization_id=org, material="Шампунь", quantity=1, as_of=at.date()),
                ])
        with ExitStack() as resources:
            runner = configured_runner(args.model, resources, stub_client=BackgroundModel,
                                       stub_token_counter=lambda: tokenizer_for_model("local-background"),
                                       stub_name="local-background")
            runtime = resources.enter_context(AgentRuntime(scoped, runner=runner, services=MockServices()))
            execution = runtime.handle_trusted_event(ScenarioEvent(event_id="manual", kind=args.kind, at=at))
        if args.kind != "time_tick":
            print(execution.model_dump_json(indent=2))
            return
        with session_scope(factory) as session:
            saved = session.scalar(select(BusinessEvent).where(
                BusinessEvent.organization_id == org, BusinessEvent.type == "daily_review"))
        if saved is None:
            parser.exit(1, f"Ревью не сформировано. Статус: {execution.result.technical_status}\n")
        body = saved.details["request"]["body"]
        report_date = datetime.fromisoformat(saved.details["request"]["report_date"]).date()
        display = review_display(body, report_date)
        print("Предпросмотр на синтетических данных. Почтовый канал симулирован.\n")
        print(display.analysis)
        if display.completeness:
            print(f"\n{display.completeness}")
    finally:
        try:
            with engine.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
