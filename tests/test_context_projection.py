"""Measure input budgets with the real runner and isolated PostgreSQL fixtures."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select

from database.database import session_scope
from database.models import Inventory, SupplierOffer
from harness.contracts import ExecutionLimits, RunContext
from harness.evidence import StateAccess
from harness.gateway import MockServices, ToolGateway
from harness.trace import TraceCollector
from llm.runner import LLMRunner
from tests.test_agent_runtime import NOW, ORG
from tests.test_web_backend import isolated_db
from web.local_model import InventoryModel, stub_token_counter


def _scale(factory, materials, offers):
    with session_scope(factory) as session:
        inventory = session.execute(select(Inventory.__table__)).mappings().all()
        prices = session.execute(select(SupplierOffer.__table__)).mappings().all()
        session.execute(delete(Inventory))
        session.execute(delete(SupplierOffer))
        names = [f"{inventory[i % len(inventory)]['material']} {i:03d}" for i in range(materials)]
        session.execute(insert(Inventory.__table__), [
            dict(inventory[i % len(inventory)], material=name) for i, name in enumerate(names)
        ])
        session.execute(insert(SupplierOffer.__table__), [
            dict(prices[i % len(prices)], id=f"synthetic-{i:04d}", material=names[i % materials])
            for i in range(offers)
        ])


def _measure(factory, mode, counter):
    trace = TraceCollector()
    gateway = ToolGateway(factory, SimpleNamespace(organization_id=ORG, now=NOW, tool_responses={}),
                          MockServices(), trace, ExecutionLimits())
    context = RunContext(ORG, NOW, "Europe/Moscow", gateway, trace, event_id="application:" + "a" * 64,
                         state=StateAccess(factory.kw["bind"], trace, organization_id=ORG))
    runner = LLMRunner(InventoryModel(), model="local-inventory", model_version="stub",
                       token_counter=counter, context_projection=mode, tool_projection="full")
    try:
        result = runner.run({"kind": "user_message", "event_id": context.event_id,
                             "data": {"text": "какие материалы сейчас есть в салоне?"}}, context)
    finally:
        gateway.close()
    calls = [span["diagnostic_input"]["context_window"] for span in trace.spans if span["kind"] == "llm"]
    limit = next((span["result"]["context_window"] for span in trace.spans
                  if span["operation"] == "context.limit"), {})
    first = calls[0] if calls else limit
    return {
        "state": first["business_state_tokens"], "first": first["estimated_input_tokens"],
        "sum": sum(call["estimated_input_tokens"] for call in calls),
        "model_calls": len(calls), "tool_calls": gateway.calls, "status": result.technical_status,
        "limit": limit.get("limit_section"), "blocked_tool_tokens": limit.get("tool_result_tokens"),
    }


@pytest.mark.parametrize("materials,offers", [(20, 60), (200, 1000), (500, 2500)])
def test_inventory_projection_benchmark(isolated_db, materials, offers):
    pytest.importorskip("openpyxl")
    from database.import_salon import import_salon

    import_salon(isolated_db)
    if materials != 20:
        _scale(isolated_db, materials, offers)
    counter = stub_token_counter()
    before = _measure(isolated_db, "legacy", counter)
    after = _measure(isolated_db, "compact", counter)
    print("PROJECTION", materials, offers, json.dumps({"legacy": before, "compact": after}))
    assert after["state"] < 200 and after["first"] < 4500
    assert after["tool_calls"] == 1
    if materials == 20:
        assert before["status"] == after["status"] == "completed"
        assert before["model_calls"] == after["model_calls"] == 2
        assert after["sum"] < before["sum"] * .5
    else:
        assert before["limit"] == "business_state"
        assert before["tool_calls"] == before["model_calls"] == 0
        assert after["limit"] == ("tool_results" if materials == 500 else None)
        assert after["status"] == ("limit_exceeded" if materials == 500 else "completed")
