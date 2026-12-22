import json
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from time import perf_counter
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select

from database.database import session_scope
from database.models import Appointment, BusinessEvent, ConsumptionRule, Inventory, PurchaseOrder, SupplierOffer
from database.stock import live_inventory_digest, save_stock_state
from harness.contracts import ExecutionLimits, RunContext
from harness.evidence import StateAccess
from harness.gateway import MockServices, ToolGateway
from harness.trace import TraceCollector
from llm.runner import LLMRunner
from llm.tokens import ContextBudget
from llm.tool_views import present, project_history, retire_pages
from llm.verification import _unverified_fact_fields
from tests.test_agent_runtime import NOW, ORG, _call
from tests.test_llm_runner import ScriptedClient, decision, response
from tests.test_web_backend import isolated_db
from tools.planning import compare_suppliers
from web.local_model import stub_token_counter


DAY = NOW.date() + timedelta(days=1)
MATERIAL = "Оксидант 6% (мл)"


def _scale(factory, materials, appointments, offers):
    with session_scope(factory) as session:
        def originals(model):
            return session.execute(select(model.__table__).order_by(*model.__table__.primary_key)).mappings().all()

        stock, bookings, terms = originals(Inventory), originals(Appointment), originals(SupplierOffer)
        names = [f"Материал {i:03d} (мл)" for i in range(materials - len(stock))]
        session.execute(insert(Inventory.__table__), [
            dict(stock[i % len(stock)], material=name) for i, name in enumerate(names)
        ])
        session.execute(insert(ConsumptionRule.__table__), [
            dict(organization_id=ORG, service=f"Услуга {i % 40:02d}", material=name, units_per_appointment=2)
            for i, name in enumerate(names)
        ])
        session.execute(insert(Appointment.__table__), [
            dict(bookings[i % len(bookings)], id=f"test-booking-{i:04d}", service=f"Услуга {i % 40:02d}",
                 date=DAY + timedelta(days=i % 28), starts_at=None, external_id=None, status="confirmed")
            for i in range(appointments - len(bookings))
        ])
        # A dense comparison scope plus unrelated offers. Only the original offers
        # compete for the draft, since these alternatives remain unconfirmed.
        session.execute(insert(SupplierOffer.__table__), [
            dict(terms[i % len(terms)], id=f"test-offer-{i:04d}",
                 material=MATERIAL if i < 160 else names[i % len(names)],
                 confirmed=False, confirmed_quantity=None)
            for i in range(offers - len(terms))
        ])


class _ObservedGateway(ToolGateway):
    def __init__(self, factory, trace):
        super().__init__(factory, SimpleNamespace(organization_id=ORG, now=NOW, tool_responses={}),
                         MockServices(), trace, ExecutionLimits())
        self.results = []

    def call(self, name, args, **kwargs):
        result = super().call(name, args, **kwargs)
        self.results.append((name, result.model_dump(mode="json")))
        return result


def _measure(factory, case, calls, mode, counter, facts=None):
    trace = TraceCollector()
    gateway = _ObservedGateway(factory, trace)
    context = RunContext(ORG, NOW, "Europe/Moscow", gateway, trace, event_id="benchmark-tool-result",
                         state=StateAccess(factory.kw["bind"], trace, organization_id=ORG))
    class BenchmarkClient(ScriptedClient):
        def complete(self, **kwargs):
            reply = super().complete(**kwargs)
            if label := reply["choices"][0]["message"].get("tool_calls"):
                call = label[0]["function"]
                if call["name"] == "prepare_draft":
                    args = json.loads(call["arguments"])
                    visible = json.loads(kwargs["messages"][-1]["content"])
                    args["offer_id"] = visible["data"]["recommended_offer_id"]
                    call["arguments"] = json.dumps(args)
            return reply

    client = BenchmarkClient([response(calls=[call]) for call in deepcopy(calls)] + [
        response(content=decision("act", "Проверка завершена.", facts=facts)),
    ])
    runner = LLMRunner(client, model="benchmark-stub", model_version="test",
                       token_counter=counter, tool_projection=mode)
    started = perf_counter()
    try:
        result = runner.run({"kind": "user_message", "data": {"text": case}}, context)
    finally:
        gateway.close()
    elapsed = (perf_counter() - started) * 1000
    windows = [s["diagnostic_input"]["context_window"] for s in trace.spans if s["kind"] == "llm"]
    limit = next((s["result"]["context_window"] for s in trace.spans if s["operation"] == "context.limit"), {})
    return {
        "first": windows[0]["estimated_input_tokens"], "state": windows[0]["business_state_tokens"],
        "tool": max(w["tool_result_tokens"] for w in [*windows, limit or windows[-1]]),
        "sum": sum(w["estimated_input_tokens"] for w in windows),
        "model": len(windows), "calls": gateway.calls, "ms": round(elapsed, 1),
        "status": result.technical_status, "limit": limit.get("limit_section"),
    }, gateway.results


@pytest.mark.parametrize("scale", [(20, 103, 60), (200, 1000, 1000), (500, 3000, 2500)])
def test_tool_projection_benchmark(isolated_db, scale, historical_beauty_studio):
    pytest.importorskip("openpyxl")
    from database.import_salon import import_salon

    import_salon(isolated_db, historical_beauty_studio)
    if scale[0] != 20:
        _scale(isolated_db, *scale)
    with session_scope(isolated_db) as session:
        save_stock_state(session, ORG, {
            "confirmation": {"stock_as_of": NOW.date().isoformat(), "confirmed_at": NOW.isoformat()},
            "inventory_digest": live_inventory_digest(session, ORG),
        })
        comparison = compare_suppliers(session, ORG, material=MATERIAL, quantity=Decimal("50"),
                                       as_of=NOW.date(), required_by=DAY)
        chosen = comparison.data.recommended_offer_id
        assert chosen is not None
    day = {"date_from": str(DAY), "date_to": str(DAY)}
    week = {**day, "date_to": str(DAY + timedelta(days=6))}
    need = {**week, "as_of": str(NOW.date())}
    buy = dict(material=MATERIAL, quantity="50", as_of=str(NOW.date()), required_by=str(DAY))
    scenarios = [
        ("inventory", [_call("get_inventory")]),
        ("material", [_call("get_inventory", {"material": MATERIAL})]),
        ("tomorrow", [_call("get_appointments", day)]),
        ("week", [_call("get_appointments", week)]),
        ("count", [_call("get_appointments", week)]),
        ("need", [_call("calc_material_need", need)]),
        ("deficits", [_call("calc_material_need", {**need, "material": MATERIAL, "date_to": str(DAY)})]),
        ("compare", [_call("compare_suppliers", buy)]),
        ("draft", [_call("compare_suppliers", buy, "compare"),
                   _call("prepare_draft", {**buy, "offer_id": chosen, "need_from": str(DAY),
                                          "operation_id": "benchmark-draft", "idempotency_key": "benchmark-draft"},
                         "draft")]),
    ]
    counter = stub_token_counter()
    for label, calls in scenarios:
        samples = {}
        full = []
        for mode in ("full", "compact"):
            model_calls, facts = calls, None
            if label == "count" and mode == "compact":
                model_calls = [_call("get_appointments", {**week, "count_only": True})]
                facts = {"appointment_count": sum(row["count"] for row in full[0][0][1]["data"])}
            metrics, evidence = _measure(isolated_db, label, model_calls, mode, counter, facts=facts)
            samples[mode] = metrics
            assert all(payload["ok"] for _, payload in evidence), evidence
            if label == "draft":
                # Each run gets the same preconditions and must independently create the same terms.
                for name, payload in evidence:
                    if name == "prepare_draft":
                        payload["data"].pop("id")
                with session_scope(isolated_db) as session:
                    session.execute(delete(BusinessEvent).where(BusinessEvent.type == "order_draft_prepared"))
                    session.execute(delete(PurchaseOrder).where(PurchaseOrder.operation_id == "benchmark-draft"))
            full.append(evidence)
        print("TOOL_BENCH", *scale, label, json.dumps(samples, ensure_ascii=False))
        assert samples["compact"]["status"] == "completed", (label, samples)
        assert samples["compact"]["calls"] == len(calls)
        assert full[0] == full[1][:len(full[0])]
        if label == "need":
            rows = full[1][0][1]["data"]["materials"]
            view, _ = present("calc_material_need", full[1][0][1], 0)
            assert view["data"]["deficit_count"] == sum(row["first_shortage_date"] is not None for row in rows)
        if label == "compare":
            view, _ = present("compare_suppliers", full[1][0][1], 0)
            assert view["data"]["recommended_offer_id"] == chosen
            assert view["data"]["offers_compared"] == len(full[1][0][1]["data"]["offers"])
        if label == "draft":
            assert full[1][-1][1]["data"]["status"] == "draft"
    if scale[0] == 500:
        _check_page_window(isolated_db, counter)


def _check_page_window(factory, counter):
    """Make enough real page requests in one turn to force compact-view retirement."""
    trace = TraceCollector()
    gateway = _ObservedGateway(factory, trace)
    calls = [_call("get_inventory", {"offset": i * 8}, f"page-{i}") for i in range(27)]
    client = ScriptedClient([response(calls=calls), response(content=decision("act", "Проверка завершена."))])
    runner = LLMRunner(client, model="benchmark-stub", model_version="test", token_counter=counter)
    context = RunContext(ORG, NOW, "Europe/Moscow", gateway, trace,
                         state=StateAccess(factory.kw["bind"], trace, organization_id=ORG))
    try:
        result = runner.run({"kind": "user_message", "data": {"text": "Материалы"}}, context)
    finally:
        gateway.close()
    assert result.technical_status == "completed" and gateway.calls == len(calls)
    views = [json.loads(msg["content"]) for msg in client.calls[1]["messages"] if msg["role"] == "tool"]
    assert views[0]["page"]["details_evicted"]
    assert views[-1]["page"]["offset"] == 208
    assert len(views[-1]["data"]) == 8
    assert all(len(payload["data"]) == 500 for _, payload in gateway.results)


def test_count_paging_and_pressure_preserve_full_evidence():
    rows = [{"id": f"a{i}", "count": 2, "status": "confirmed", "service": "Стрижка"} for i in range(33)]
    raw = {"ok": True, "data": rows}
    first, summary = present("get_appointments", raw, 0)
    second, _ = present("get_appointments", raw, first["page"]["next_offset"])
    assert first["page"]["appointment_count"] == 66
    assert first["page"]["partial"] and second["data"][0]["id"] == "a12"
    count_view, _ = present("get_appointments", raw, count_only=True)
    assert count_view["data"] == {"total_count": 33, "appointment_count": 66,
                                  "appointment_count_by_status": {"confirmed": 66}}
    assert not _unverified_fact_fields({"appointment_count": 66}, {}, [("get_appointments", rows)],
                                       verify_tool_counts=True)
    assert _unverified_fact_fields({"appointment_count": 24}, {}, [("get_appointments", rows)],
                                   verify_tool_counts=True) == ["appointment_count"]
    history = [
        {"role": "assistant", "tool_calls": [_call("get_appointments", {"offset": 12})]},
        {"role": "tool", "tool_call_id": "call-test", "content": json.dumps(raw)},
    ]
    project_history(history)
    assert json.loads(history[-1]["content"])["data"][0]["id"] == "a12"
    oldest = {"role": "tool", "content": json.dumps(first)}
    newest = {"role": "tool", "content": json.dumps(second)}
    receipt = {"role": "tool", "content": "receipt"}
    messages = [{"role": "system", "content": ""}] * 3 + [{"role": "user", "content": ""}, oldest, receipt, newest]
    summaries = {id(oldest): json.dumps(summary), id(newest): json.dumps(summary)}
    retire_pages(messages, 3, summaries, [], None, ContextBudget(tool_results=2200), len)
    assert json.loads(oldest["content"])["page"]["details_evicted"]
    assert json.loads(newest["content"])["data"][0]["id"] == "a12"
    assert receipt["content"] == "receipt" and len(raw["data"]) == 33
