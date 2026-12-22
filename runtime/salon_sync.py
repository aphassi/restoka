"""Reconcile source changes and hand durable analysis jobs to AgentRuntime."""

import hashlib
import json
import re
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import Date, DateTime, Numeric, select
from sqlalchemy.dialects.postgresql import insert

from database.database import session_scope
from database.models import (
    APPLICATION_EVENT_TYPE, Appointment, BusinessEvent, ConsumptionRule, Inventory, Organization, Supplier, SupplierOffer,
)
from database.stock import confirmation_digest, live_inventory_digest, save_stock_state, stock_state
from harness.contracts import ScenarioEvent
from runtime.agent import ExecutionUnresolved, RequestConflict


ORG = "beauty-studio-test"
CURSOR = "sync:beauty-studio"
CHANGE = "salon_data_changed"
RESULT = "salon_data_analyzed"
ENTITIES = (
    ("appointments", Appointment, ("id",)),
    ("inventory", Inventory, ("material",)),
    ("consumption_rules", ConsumptionRule, ("material", "service")),
    ("suppliers", Supplier, ("id",)),
    ("offers", SupplierOffer, ("id",)),
)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _rows(rows, keys):
    return {tuple(row[key] for key in keys): row for row in rows}


def _typed(model, row):
    values = {}
    for key, value in row.items():
        kind = model.__table__.c[key].type
        if value is not None:
            if isinstance(kind, DateTime):
                value = datetime.fromisoformat(value)
            elif isinstance(kind, Date):
                value = date.fromisoformat(value)
            elif isinstance(kind, Numeric):
                value = Decimal(str(value))
        values[key] = value
    return values


def _snapshot(fixture):
    snapshot = {key: fixture[key] for key in ("timezone", "now")}
    snapshot["stock_confirmation"] = fixture.get("stock_confirmation")
    for entity, model, _ in ENTITIES:
        snapshot[entity] = [
            {key: format(value.normalize(), "f") if isinstance(value, Decimal) else
             value.isoformat() if isinstance(value, (date, datetime)) else value
             for key, value in _typed(model, row).items()}
            for row in fixture[entity]
        ]
    return snapshot


def _reconcile(session, before, after):
    changes, conflicts = Counter(), Counter()
    significant = False
    for entity, model, keys in ENTITIES:
        old, new = _rows(before[entity], keys), _rows(after[entity], keys)
        for key in sorted(old.keys() | new.keys()):
            prior, incoming = old.get(key), new.get(key)
            if prior == incoming:
                continue
            row = session.scalar(select(model).where(model.organization_id == ORG, *(
                getattr(model, name) == value for name, value in zip(keys, key)
            )).with_for_update())
            expected = _typed(model, prior) if prior else None
            desired = _typed(model, incoming) if incoming else None
            if entity == "suppliers":
                # GitHub can take a supplier out of service but cannot grant trust.
                if row is not None and (desired is None or desired["approved"] is False):
                    if row.approved:
                        row.approved = False
                        changes[entity] += 1
                        significant = True
                    continue
                if desired and desired["approved"] and (row is None or not row.approved):
                    conflicts[entity] += 1
                    desired["approved"] = False
            if row is None and desired is None:
                continue
            if row is not None and desired is not None and all(getattr(row, k) == v for k, v in desired.items()):
                continue
            if ((row is None) != (expected is None) or
                    (row is not None and any(getattr(row, k) != v for k, v in expected.items()))):
                conflicts[entity] += 1
                continue
            if row is None:
                session.add(model(organization_id=ORG, **desired))
            elif desired is not None:
                for field, value in desired.items():
                    setattr(row, field, value)
            elif entity == "appointments":
                if row.status in ("cancelled", "completed"):
                    continue
                row.status = "cancelled"
            elif entity == "offers":
                row.confirmed = False
                row.confirmed_quantity = None
            else:
                session.delete(row)
            changes[entity] += 1
            if (entity != "appointments" or prior is None or incoming is None or
                    any(prior.get(field) != incoming.get(field)
                        for field in ("date", "service", "count", "status"))):
                significant = True
        # Suppliers must exist before their offers are inserted.
        session.flush()
    return dict(changes), dict(conflicts), significant


def _sync_confirmation(session, snapshot, now):
    previous = stock_state(session, ORG) or {}
    incoming = snapshot.get("stock_confirmation")
    recorded = previous.get("confirmation")
    digest = None
    if incoming is not None:
        confirmed_at = datetime.fromisoformat(incoming["confirmed_at"])
        if confirmed_at > now:
            raise ValueError("Future stock confirmation")
        if recorded is None or confirmed_at > datetime.fromisoformat(recorded["confirmed_at"]):
            recorded = incoming
            digest = confirmation_digest(incoming, snapshot["inventory"])
        elif incoming == recorded:
            digest = previous.get("inventory_digest")
    if digest and digest != live_inventory_digest(session, ORG):
        digest = None
    if digest and digest != confirmation_digest(recorded, snapshot["inventory"]):
        digest = None
    details = {"confirmation": recorded, "inventory_digest": digest}
    changed = digest != previous.get("inventory_digest") or recorded != previous.get("confirmation")
    if details != previous:
        save_stock_state(session, ORG, details)
    return changed, recorded["stock_as_of"] if digest is not None else None

class SalonSync:
    def __init__(self, factory, runtime, source, baseline_commit, *, clock=lambda: datetime.now(UTC)):
        if not re.fullmatch(r"[a-f0-9]{40}", baseline_commit):
            raise ValueError("RESTOKA_SALON_BASE_COMMIT must identify the original imported snapshot")
        self.factory, self.runtime, self.source = factory, runtime, source
        self.baseline_commit, self.clock = baseline_commit, clock

    def poll(self):
        self._drain()
        with session_scope(self.factory) as session:
            cursor = session.get(BusinessEvent, (ORG, CURSOR))
            initial = cursor.details if cursor else None
        manifest = self.source.manifest()
        version = _digest(manifest)
        if initial and initial["version"] == version:
            return
        if initial:
            baseline = initial["snapshot"]
        else:
            original = self.source.manifest(self.baseline_commit)
            baseline = _snapshot(self.source.load(original))
        snapshot = baseline if not initial and original == manifest else _snapshot(self.source.load(manifest))
        if snapshot["timezone"] != baseline["timezone"] or datetime.fromisoformat(snapshot["now"]) < datetime.fromisoformat(baseline["now"]):
            raise ValueError("Source timezone changed or snapshot went backwards")
        with session_scope(self.factory) as session:
            zone = session.scalar(select(Organization.timezone).where(Organization.id == ORG).with_for_update())
            if zone != snapshot["timezone"]:
                raise ValueError("Source does not match the configured organization timezone")
            cursor = session.get(BusinessEvent, (ORG, CURSOR))
            if (cursor.details if cursor else None) != initial:
                return
            changes, conflicts, significant = _reconcile(session, baseline, snapshot)
            now = self.clock()
            confirmation_changed, stock_as_of = _sync_confirmation(session, snapshot, now)
            if confirmation_changed:
                changes["stock_confirmation"] = 1
            sequence = (initial or {}).get("sequence", 0) + 1
            if changes or conflicts:
                session.add(BusinessEvent(organization_id=ORG, id="sync:" + _digest([sequence, version]),
                    type=CHANGE, date=now.astimezone(ZoneInfo(zone)).date(), details={
                        "occurred_at": now.isoformat(), "version": version, "changes": changes,
                        "conflicts": conflicts, "needs_analysis": significant or (confirmation_changed and stock_as_of is not None),
                        "stock_as_of": stock_as_of,
                        "stock_observed_on": datetime.fromisoformat(snapshot["now"]).date().isoformat(),
                    }))
            details = {"version": version, "sequence": sequence, "snapshot": snapshot}
            if cursor is None:
                session.add(BusinessEvent(organization_id=ORG, id=CURSOR, type=APPLICATION_EVENT_TYPE, details=details))
            else:
                cursor.details = details
        self._drain()

    def _drain(self):
        with session_scope(self.factory) as session:
            changes = BusinessEvent.__table__.alias("changes")
            results = BusinessEvent.__table__.alias("results")
            timezone = session.scalar(select(Organization.timezone).where(Organization.id == ORG))
            pending = session.execute(select(changes.c.id, changes.c.details).where(
                changes.c.organization_id == ORG, changes.c.type == CHANGE,
                changes.c.details["needs_analysis"].as_boolean().is_(True),
                ~select(results.c.id).where(results.c.organization_id == ORG, results.c.type == RESULT,
                    results.c.details["change_id"].as_string() == changes.c.id).exists(),
            ).order_by(changes.c.date, changes.c.details["occurred_at"].as_string())).all()
        for event_id, details in pending:
            now = self.clock()
            try:
                result = self.runtime.handle_trusted_event(ScenarioEvent(
                    kind="salon_data_changed", event_id=event_id, occurred_at=datetime.fromisoformat(details["occurred_at"]),
                    at=now,
                ))
            except (ExecutionUnresolved, RequestConflict):
                # Running may still be in another process. The runtime journal prevents a second execution.
                # Leave the outbox entry pending for read-only observation and eventual reconciliation.
                return
            status = "unknown" if result.operation_outcome == "unknown" else (
                "failed" if result.result.technical_status != "completed" else
                result.result.metadata.get("autonomous_status", "needs_review")
                if result.result.process_status == "waiting" else "completed")
            with session_scope(self.factory) as session:
                session.execute(insert(BusinessEvent).values(
                    organization_id=ORG, id="sync-result:" + _digest(event_id), type=RESULT, date=now.astimezone(ZoneInfo(timezone)).date(),
                    details={"occurred_at": now.isoformat(), "change_id": event_id, "state": status,
                             "summary": result.result.text},
                ).on_conflict_do_nothing())
