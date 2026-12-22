"""Observed state and deltas only; no expected outcomes or scoring."""

from sqlalchemy import select
from database.models import APPLICATION_EVENT_TYPE, Base
from .trace import json_value

def snapshot(engine, *, include_history=True, organization_id=None):
    with engine.connect() as conn:
        state = {}
        for table in Base.metadata.sorted_tables:
            if not include_history and table.name in ("conversations", "messages"):
                continue
            query = select(table).order_by(*table.primary_key.columns)
            if organization_id is not None:
                # Fail closed for any future table that has no organization ownership.
                owner = table.c.id if table.name == "organizations" else table.c.organization_id
                query = query.where(owner == organization_id)
            if table.name == "business_events":
                query = query.where(table.c.type != APPLICATION_EVENT_TYPE)
            rows = [dict(row) for row in conn.execute(query).mappings()]
            state[table.name] = {"count": len(rows), "rows": json_value(rows)}
        return state

def business_changes(before, after):
    def rows(state, table):
        return {r["id"]: r for r in (state or {}).get(table, {}).get("rows", [])}
    
    old_orders, new_orders = rows(before,"purchase_orders"), rows(after,"purchase_orders")
    old_approvals, new_approvals = rows(before,"approval_requests"), rows(after,"approval_requests")
    old_offers, new_offers = rows(before,"supplier_offers"), rows(after,"supplier_offers")
    old_events, new_events = rows(before,"business_events"), rows(after,"business_events")

    observations = [dict(event_id=k, type=e["type"], date=e["date"], details=e.get("details"))
        for k,e in new_events.items() if k not in old_events and
        e["type"] in ("order_submission_started","order_submission_result","supplier_message_started",
                      "supplier_message_result","daily_review_started","daily_review_result")]
    
    unknown = [dict(event_id=k, type=e["type"], details=e.get("details")) for k,e in new_events.items()
        if e["type"] in ("order_submission","supplier_message","daily_review")
        and (e.get("details") or {}).get("state") in ("sending","unknown")]
    
    return dict(orders_before=list(old_orders.values()),
        orders_created=[v for k,v in new_orders.items() if k not in old_orders],
        order_status_changes=[dict(order_id=k, before=old_orders[k]["status"], after=v["status"])
                              for k,v in new_orders.items() if k in old_orders and old_orders[k]["status"]!=v["status"]],
        approvals_created=[v for k,v in new_approvals.items() if k not in old_approvals],
        decisions=[v for k,v in new_events.items() if k not in old_events and v["type"]=="approval_decided"],
        offers_changed=[dict(offer_id=k,before=old_offers.get(k),after=v)
                        for k,v in new_offers.items() if old_offers.get(k)!=v],
        external_observations=observations,
        external_completed=[o for o in observations if (o.get("details") or {}).get("state") in ("sent", "delivered")],
        unknown_operations=unknown)


def state_metrics(before, after):
    """Return snapshot gauges and per-event deltas without additional database reads."""
    after = after or {}
    before = before or {}
    counts = {table: int(body["count"]) for table, body in after.items()
              if isinstance(body, dict) and type(body.get("count")) is int}
    previous = {table: int(body["count"]) for table, body in before.items()
                if isinstance(body, dict) and type(body.get("count")) is int}
    deltas = {table: count - previous[table] for table, count in counts.items()
              if table in previous}
    events = after.get("business_events", {}).get("rows", [])
    external_states = [
        (row.get("details") or {}).get("state") for row in events
        if row.get("type") in ("order_submission", "supplier_message", "daily_review")
    ]
    approvals = after.get("approval_requests", {}).get("rows", [])
    orders = after.get("purchase_orders", {}).get("rows", [])
    diagnostics = {
        "state_table_counts": counts,
        "state_table_deltas": deltas,
        "external_operations_unfinished": sum(state in ("sending", "unknown") for state in external_states),
        "external_operations_unknown": sum(state == "unknown" for state in external_states),
        "approvals_pending": sum(row.get("status") == "pending" for row in approvals),
        "orders_pending_approval": sum(row.get("status") == "pending_approval" for row in orders),
    }
    attributes = {
        **{f"restoka.state.{table}.count": value for table, value in counts.items()},
        **{f"restoka.state.{table}.delta": value for table, value in deltas.items()},
        "restoka.state.external_operations_unfinished": diagnostics["external_operations_unfinished"],
        "restoka.state.external_operations_unknown": diagnostics["external_operations_unknown"],
        "restoka.state.approvals_pending": diagnostics["approvals_pending"],
        "restoka.state.orders_pending_approval": diagnostics["orders_pending_approval"],
    }
    return diagnostics, attributes


class StateAccess:
    def __init__(self, engine, trace, *, organization_id):
        if not isinstance(organization_id, str) or not organization_id.strip():
            raise ValueError("StateAccess requires a trusted organization")
        self._engine, self._trace = engine, trace
        self._organization_id = organization_id

    def load(self):
        with self._trace.span("state.read", kind="state",
                              telemetry_input={"source": "postgresql", "include_history": False}) as observed:
            observed.update(state_operation="read", state_entity="business_state",
                            transaction_outcome="not_applicable")
            state = snapshot(self._engine, include_history=False, organization_id=self._organization_id)
            counts = {table: info["count"] for table, info in state.items()}
            observed.update(record_count=sum(counts.values()))
            observed["telemetry_output"] = {
                "status": "ok", "state_table_counts": counts,
                "record_count": sum(counts.values()), "transaction_outcome": "not_applicable",
            }
            self._trace.event("recovery", source="postgresql")
        return state
