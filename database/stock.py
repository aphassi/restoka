"""Explicit attestation of the inventory ledger, stored in the application journal."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from os import getenv
from zoneinfo import ZoneInfo
import json

from sqlalchemy import select

from database.models import APPLICATION_EVENT_TYPE, STOCK_ID, BusinessEvent, Inventory, Organization
from database.stand import STAND_ID
from database.runtime import current_event_time


def inventory_digest(rows):
    records = sorted((row["material"], format(Decimal(row["quantity"]).normalize(), "f"),
                      str(row["as_of"])) for row in rows)
    return sha256(json.dumps(records, ensure_ascii=False).encode()).hexdigest()


def live_inventory_digest(session, org):
    rows = session.execute(select(Inventory.material, Inventory.quantity, Inventory.as_of)
                           .where(Inventory.organization_id == org)).mappings()
    return inventory_digest(rows)


def save_stock_state(session, org, details):
    row = session.get(BusinessEvent, (org, STOCK_ID))
    if row is None:
        session.add(BusinessEvent(organization_id=org, id=STOCK_ID, type=APPLICATION_EVENT_TYPE,
                                  details=details))
    else:
        row.details = details


def confirmation_digest(confirmation, rows):
    if confirmation and rows and all(str(row["as_of"]) <= confirmation["stock_as_of"] for row in rows):
        return inventory_digest(rows)
    return None


def seed_stock_state(session, fixture, *, track_unconfirmed=True):
    confirmation = fixture.get("stock_confirmation")
    if not confirmation and not track_unconfirmed:
        return
    save_stock_state(session, fixture["organization_id"], {
        "confirmation": confirmation,
        "inventory_digest": confirmation_digest(confirmation, fixture["inventory"]),
    })


def stock_state(session, org):
    states = dict(session.execute(select(BusinessEvent.id, BusinessEvent.details).where(
        BusinessEvent.organization_id == org, BusinessEvent.id.in_((STOCK_ID, STAND_ID)),
    )).all())
    return states.get(STOCK_ID, {} if STAND_ID in states else None)


def closing_time():
    value = time.fromisoformat(getenv("RESTOKA_STOCK_CLOSE_AT", "20:00"))
    if value.tzinfo is not None:
        raise ValueError("RESTOKA_STOCK_CLOSE_AT must be a local time")
    return value


def confirmed_stock(session, org, state):
    if not state or not state.get("confirmation") or not state.get("inventory_digest"):
        return None
    if live_inventory_digest(session, org) != state["inventory_digest"]:
        return None
    return state["confirmation"]


def purchase_stock(session, org, now=None):
    """Return whether this ledger is managed and its usable stock date, if any."""
    state = stock_state(session, org)
    if state is None:
        return False, None
    confirmation = confirmed_stock(session, org, state)
    if confirmation is None:
        return True, None
    now = now or current_event_time()
    zone = ZoneInfo(session.get(Organization, org).timezone)
    local = now.astimezone(zone)
    confirmed_at = datetime.fromisoformat(confirmation["confirmed_at"]).astimezone(zone)
    stock_day = date.fromisoformat(confirmation["stock_as_of"])
    confirm_by = time.fromisoformat(getenv("RESTOKA_STOCK_CONFIRM_BY", "10:00"))
    if confirm_by.tzinfo is not None:
        raise ValueError("RESTOKA_STOCK_CONFIRM_BY must be a local time")
    yesterday_closed = (local.time() < confirm_by and stock_day == local.date() - timedelta(days=1)
                        and confirmed_at.time() >= closing_time())
    usable = confirmed_at <= now and (stock_day == local.date() or yesterday_closed)
    return True, stock_day if usable else None
