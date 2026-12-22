"""Validate Beauty Studio source files and seed its dedicated test database once."""

import argparse
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
from typing import Any
from zipfile import BadZipFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import inspect, text as sql_text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database.database import make_engine, make_session_factory, session_scope
from database.load_fixture import decimal_value, load_fixture
from database.models import APPLICATION_EVENT_TYPE, Base, BusinessEvent, Organization
from database.stand import STAND_ID, is_clean_database, is_local_database
from database.stock import seed_stock_state
from common.schemas import Money, Quantity, SupplierOffer


ORGANIZATION = "beauty-studio-test"
DATABASE = "restoka_web_test"
SOURCE = Path(__file__).resolve().parents[1] / "data" / "beauty_studio"
MONEY = TypeAdapter(Money)
QUANTITY = TypeAdapter(Quantity)


class ImportError(ValueError):
    """Source validation or import precondition failed."""


@dataclass(frozen=True)
class Row:
    location: str
    data: dict[str, Any]

    def fail(self, field, reason):
        raise ImportError(f"{self.location}, {field}: {reason}")

    def read(self, field, parse, *, optional=False):
        value = self.data.get(field)
        if value is None:
            if optional:
                return None
            self.fail(field, "required value is missing")
        try:
            return parse(value)
        except ValidationError as exc:
            self.fail(field, exc.errors(include_url=False, include_input=False)[0]["msg"])
        except (ValueError, TypeError, ArithmeticError, ZoneInfoNotFoundError) as exc:
            self.fail(field, str(exc))


def text(value, limit=None):
    if not isinstance(value, str) or not value.strip() or (limit and len(value.strip()) > limit):
        raise ValueError(f"expected nonblank text{f' of at most {limit} characters' if limit else ''}")
    return value.strip()


def identifier(value):
    return text(value, 100)


def positive_int(value):
    if type(value) is not int or not 1 <= value <= 2_147_483_647:
        raise ValueError("expected a positive integer in PostgreSQL integer range")
    return value


def boolean(value):
    if type(value) is not bool:
        raise ValueError("expected a boolean")
    return value


def number(value, adapter):
    if type(value) not in (int, float, Decimal):
        raise ValueError("expected a numeric value")
    return adapter.validate_python(decimal_value(value))


def day(value):
    if type(value) is date:
        return value
    if isinstance(value, datetime) and value.tzinfo is None and value.time() == time.min:
        return value.date()
    if not isinstance(value, str):
        raise ValueError("expected an ISO date (YYYY-MM-DD)")
    parsed = date.fromisoformat(value)
    if value != parsed.isoformat():
        raise ValueError("expected an ISO date (YYYY-MM-DD)")
    return parsed


def timestamp(value, zone, *, excel_epoch=None):
    if excel_epoch is not None and type(value) in (int, float):
        value = from_excel(value, excel_epoch)
    if excel_epoch is not None and isinstance(value, datetime) and value.utcoffset() is None:
        # The supplied sheet serializes the UTC instant without an offset.
        # Cross-check the result against the explicit booking export timestamp.
        value = value.replace(tzinfo=timezone.utc).astimezone(zone)
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("expected an ISO timestamp or an Excel datetime in snapshot_at")
    if value.utcoffset() is None or value.utcoffset() != value.astimezone(zone).utcoffset():
        raise ValueError("timestamp needs an offset matching the declared timezone")
    return value


def sheets(path, spec, *, optional=()):
    try:
        book = load_workbook(path, read_only=True)
    except (OSError, InvalidFileException, BadZipFile, ValueError) as exc:
        raise ImportError(f"{path}: cannot read workbook: {exc}") from exc
    try:
        result = {}
        for name, required in spec.items():
            location = f"{path}, sheet {name}"
            if name not in book.sheetnames:
                if name in optional:
                    continue
                raise ImportError(f"{location}: required sheet is missing")
            sheet = book[name]
            sheet.reset_dimensions()
            rows = sheet.iter_rows()
            header = tuple(cell.value for cell in next(rows, ()))
            if not header or any(not isinstance(key, str) or not key.strip() for key in header):
                raise ImportError(f"{location}, row 1: column names must be nonblank text")
            if len(set(header)) != len(header):
                raise ImportError(f"{location}, row 1: duplicate column name")
            if missing := set(required) - set(header):
                raise ImportError(f"{location}, row 1: missing columns {', '.join(sorted(missing))}")
            result[name] = []
            for index, cells in enumerate(rows, 2):
                values = tuple(cell.value for cell in cells)
                if all(value is None for value in values):
                    continue
                label = f"{location}, row {index}"
                for cell in cells:
                    if cell.data_type in ("e", "f"):
                        raise ImportError(f"{label}, {cell.coordinate}: expected a literal cell value")
                if any(value is not None for value in values[len(header):]):
                    raise ImportError(f"{label}: value under a column with no header")
                result[name].append(Row(label, dict(zip(header, values))))
            if not result[name] and name not in optional:
                raise ImportError(f"{location}: no data rows")
        return result, book.epoch
    finally:
        book.close()


def as_dict(value):
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def as_list(value):
    if not isinstance(value, list):
        raise ValueError("expected an array")
    return value


def json_row(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal)
        return Row(str(path), as_dict(data))
    except (OSError, ValueError) as exc:
        raise ImportError(f"{path}: {exc}") from exc


def unique(row, field, value, seen):
    if value in seen:
        row.fail(field, f"duplicate value {value!r} (first seen at {seen[value]})")
    seen[value] = row.location


def require_match(row, field, value, expected):
    if value != expected:
        row.fail(field, f"expected {expected!r}, got {value!r}")


def material_reference(row, materials):
    item = row.read("material_id", identifier)
    if item not in materials:
        row.fail("material_id", f"unknown material {item!r}")
    name, unit = materials[item]
    require_match(row, "material", row.read("material", text), name)
    require_match(row, "unit", row.read("unit", text), unit)
    return name


def normalize(source: Path = SOURCE) -> dict[str, Any]:
    salon, epoch = sheets(source / "salon.xlsx", {
        "organization": ("organization_id", "name", "timezone", "snapshot_at", "currency"),
        "services": ("service_id", "service", "duration_min", "price_rub", "category"),
    })
    if len(salon["organization"]) != 1:
        salon["organization"][1].fail("organization_id", "expected exactly one organization")
    org = salon["organization"][0]
    require_match(org, "organization_id", org.read("organization_id", identifier), ORGANIZATION)
    org.read("name", text)
    require_match(org, "currency", org.read("currency", text), "RUB")
    zone = org.read("timezone", lambda value: ZoneInfo(text(value, 100)))
    now = org.read("snapshot_at", lambda value: timestamp(value, zone, excel_epoch=epoch))

    services, service_ids, service_names = {}, {}, {}
    for row in salon["services"]:
        item = row.read("service_id", identifier)
        name = row.read("service", text)
        unique(row, "service_id", item, service_ids)
        unique(row, "service", name, service_names)
        row.read("duration_min", positive_int)
        row.read("price_rub", lambda value: number(value, MONEY))
        row.read("category", text)
        services[item] = name

    inventory, materials, material_ids, material_names = [], {}, {}, {}
    inventory_sheets, inventory_epoch = sheets(source / "inventory.xlsx", {
        "inventory": ("material_id", "material", "unit", "quantity", "as_of"),
        "stock_confirmation": ("stock_as_of", "confirmed_at"),
    }, optional=("stock_confirmation",))
    confirmation = None
    if confirmation_rows := inventory_sheets.get("stock_confirmation"):
        if len(confirmation_rows) != 1:
            confirmation_rows[1].fail("stock_as_of", "expected exactly one confirmation")
        row = confirmation_rows[0]
        stock_day = row.read("stock_as_of", day)
        confirmed_at = row.read("confirmed_at", lambda value: timestamp(value, zone, excel_epoch=inventory_epoch))
        require_match(row, "stock_as_of", stock_day, confirmed_at.date())
        confirmation = dict(stock_as_of=stock_day.isoformat(), confirmed_at=confirmed_at.isoformat())
    for row in inventory_sheets["inventory"]:
        item = row.read("material_id", identifier)
        name, unit = row.read("material", text), row.read("unit", text)
        unique(row, "material_id", item, material_ids)
        unique(row, "material", name, material_names)
        if not name.endswith(f" ({unit})"):
            row.fail("unit", "unit does not match the suffix in the material name")
        changed_on = row.read("as_of", day)
        quantity = row.read("quantity", lambda value: number(value, QUANTITY))
        materials[item] = (name, unit)
        inventory.append(dict(material=name, quantity=quantity, as_of=changed_on.isoformat()))

    rules, pairs, covered = [], {}, set()
    rows, _ = sheets(source / "consumption_rules.xlsx", {
        "consumption_rules": ("service_id", "service", "material_id", "material", "unit", "units_per_appointment"),
    })
    for row in rows["consumption_rules"]:
        item = row.read("service_id", identifier)
        if item not in services:
            row.fail("service_id", f"unknown service {item!r}")
        service = row.read("service", text)
        require_match(row, "service", service, services[item])
        material = material_reference(row, materials)
        unique(row, "service/material", (service, material), pairs)
        units = row.read("units_per_appointment", lambda value: number(value, QUANTITY))
        covered.add(service)
        rules.append(dict(service=service, material=material, units_per_appointment=units))

    appointments = normalize_appointments(source / "appointments.json", zone, now, service_names, covered)
    suppliers, offers, policy = normalize_supply(source, now, materials)
    return dict(
        organization_id=ORGANIZATION, timezone=zone.key, now=now.isoformat(), stock_confirmation=confirmation,
        appointments=appointments, inventory=inventory, consumption_rules=rules,
        suppliers=suppliers, offers=offers, policy=policy,
        orders=[], pending_orders=[], action_log=[], tool_responses={},
    )


def normalize_appointments(path, zone, now, services, covered):
    root = json_row(path)
    require_match(root, "organization_id", root.read("organization_id", identifier), ORGANIZATION)
    require_match(root, "timezone", root.read("timezone", text), zone.key)
    require_match(root, "exported_at", root.read("exported_at", lambda value: timestamp(value, zone)), now)
    seen_ids, seen_external, appointments = {}, {}, []
    for index, raw in enumerate(root.read("appointments", as_list), 1):
        row = Row(f"{path}, appointments item {index}", {})
        if not isinstance(raw, dict):
            row.fail("record", "expected an object")
        row = Row(row.location, raw)
        item = row.read("id", identifier)
        unique(row, "id", item, seen_ids)
        external_id = row.read("external_id", lambda value: text(value, 255), optional=True)
        if external_id is not None:
            unique(row, "external_id", external_id, seen_external)
        service = row.read("service", text)
        if service not in services:
            row.fail("service", f"unknown service {service!r}")
        if service not in covered:
            row.fail("service", f"no consumption rules for {service!r}")
        status = row.read("status", text)
        if status not in {"confirmed", "scheduled", "cancelled", "completed"}:
            row.fail("status", f"unsupported appointment status {status!r}")
        scheduled_day = row.read("date", day)
        starts = row.read("starts_at", lambda value: timestamp(value, zone), optional=True)
        updated = row.read("source_updated_at", lambda value: timestamp(value, zone), optional=True)
        if starts is not None:
            require_match(row, "starts_at local date", starts.astimezone(zone).date(), scheduled_day)
        if updated is not None and updated > now:
            row.fail("source_updated_at", "timestamp is later than the source snapshot")
        appointments.append(dict(
            id=item, external_id=external_id, date=scheduled_day.isoformat(), service=service,
            count=row.read("count", positive_int), status=status,
            starts_at=starts.isoformat() if starts is not None else None,
            source_updated_at=updated.isoformat() if updated is not None else None,
        ))
    return appointments


def normalize_supply(source, now, materials):
    rows, _ = sheets(source / "suppliers.xlsx", {"suppliers": ("id", "name", "approved")})
    supplier_ids, suppliers = {}, []
    for row in rows["suppliers"]:
        item = row.read("id", identifier)
        unique(row, "id", item, supplier_ids)
        row.read("name", text)
        suppliers.append(dict(id=item, approved=row.read("approved", boolean)))

    offers, seen_offers, offered_by = [], {}, set()
    directory = source / "supplier_offers"
    for path in sorted(directory.glob("*.xlsx")):
        rows, _ = sheets(path, {"offers": (
            "id", "supplier_id", "material_id", "material", "unit", "quantity", "confirmed",
        )})
        for row in rows["offers"]:
            item = row.read("id", identifier)
            unique(row, "id", item, seen_offers)
            supplier = row.read("supplier_id", identifier)
            if supplier not in supplier_ids:
                row.fail("supplier_id", f"unknown supplier {supplier!r}")
            require_match(row, "supplier_id for price list", supplier, path.stem)
            offer = normalize_offer(row, item, supplier, material_reference(row, materials))
            offers.append(offer)
            offered_by.add(supplier)
    if missing := supplier_ids.keys() - offered_by:
        raise ImportError(f"{directory}: missing offers workbook for {', '.join(sorted(missing))}")

    root = json_row(source / "purchase_policy.json")
    require_match(root, "organization_id", root.read("organization_id", identifier), ORGANIZATION)
    require_match(root, "as_of", root.read("as_of", day), now.date())
    row = Row(f"{root.location}, policy", root.read("policy", as_dict))
    listed = row.read("approved_supplier_ids", lambda values: [identifier(value) for value in as_list(values)])
    approved = {supplier["id"] for supplier in suppliers if supplier["approved"]}
    if len(set(listed)) != len(listed) or set(listed) != approved:
        row.fail("approved_supplier_ids", f"expected unique approved suppliers {sorted(approved)!r}, got {listed!r}")
    policy = {"approved_supplier_ids": listed}
    for field in ("auto_order_limit_rub", "monthly_budget_remaining_rub"):
        policy[field] = row.read(field, lambda value: number(value, MONEY), optional=True)
    for field in ("approval_required_for_new_supplier", "automatic_ordering_enabled", "mandatory_human_approval"):
        policy[field] = row.read(field, boolean, optional=True)
    return suppliers, offers, policy


def normalize_offer(row, item, supplier, material):
    # The DB requires confirmed to be known, but prices, ETA and confirmed
    # quantity are nullable. Explicit None bypasses load_fixture defaults.
    quantity = row.read("quantity", lambda value: number(value, QUANTITY))
    confirmed_quantity = row.read("confirmed_quantity", lambda value: number(value, QUANTITY), optional=True)
    confirmed = row.read("confirmed", boolean)
    if confirmed_quantity is not None and confirmed_quantity > quantity:
        row.fail("confirmed_quantity", "confirmed quantity exceeds the offered quantity")
    if not confirmed and confirmed_quantity not in (None, Decimal(0)):
        row.fail("confirmed_quantity", "an unconfirmed offer cannot confirm a positive quantity")
    offer = SupplierOffer(
        id=item, supplier_id=supplier, material=material, quantity=quantity,
        unit_price_rub=row.read("unit_price_rub", lambda value: number(value, MONEY), optional=True),
        delivery_fee_rub=row.read("delivery_fee_rub", lambda value: number(value, MONEY), optional=True),
        delivery_date=row.read("delivery_date", day, optional=True), confirmed=confirmed,
        confirmed_quantity=confirmed_quantity,
    )
    return offer.model_dump(mode="json")


def import_salon(factory, source: Path = SOURCE) -> dict[str, Any] | None:
    """Return the imported fixture, or None if the organization already exists."""
    fixture = normalize(source)
    with session_scope(factory) as session:
        if session.get(Organization, ORGANIZATION) is not None:
            return None
        load_fixture(session, fixture, replace=False)
        seed_stock_state(session, fixture)
    return fixture


def initialize_clean_stand(engine, source: Path = SOURCE):
    if not is_local_database(engine.url) or not is_clean_database(engine.url.database):
        raise ImportError("use a new local restoka_web_clean_<name> database")
    fixture = normalize(source)
    with engine.begin() as conn:
        initialize_empty_schema(conn, fixture)
    return fixture


def initialize_empty_schema(conn, fixture):
    """Initialize an empty schema within the caller’s transaction."""
    conn.execute(sql_text("SELECT pg_advisory_xact_lock(832731207)"))
    schema = inspect(conn)
    if schema.get_table_names() or schema.get_view_names():
        raise ImportError("clean stand initialization requires an empty database")
    Base.metadata.create_all(conn)
    with Session(bind=conn) as session:
        load_fixture(session, fixture, replace=False)
        seed_stock_state(session, fixture, track_unconfirmed=False)
        session.add(BusinessEvent(organization_id=ORGANIZATION, id=STAND_ID,
                                  type=APPLICATION_EVENT_TYPE, details={"mail_mode": None}))
        session.commit()


def counts(fixture):
    return {key: len(fixture[key]) for key in
            ("appointments", "inventory", "consumption_rules", "suppliers", "offers")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--init-clean", action="store_true", help="Initialize a new empty local stand")
    args = parser.parse_args(argv)
    try:
        if args.validate_only:
            print(json.dumps(counts(normalize(args.source)), ensure_ascii=False))
            return 0
        database_url = os.environ.get("RESTOKA_WEB_DATABASE_URL")
        if not database_url:
            raise ImportError(f"set RESTOKA_WEB_DATABASE_URL explicitly to the dedicated {DATABASE} database")
        engine = make_engine(database_url)
        try:
            if args.init_clean:
                fixture = initialize_clean_stand(engine, args.source)
            elif engine.url.database != DATABASE:
                raise ImportError(f"import is only allowed into the dedicated {DATABASE} database")
            else:
                fixture = import_salon(make_session_factory(engine), args.source)
        finally:
            engine.dispose()
        if fixture is None:
            print(f"{ORGANIZATION} already exists; no changes made.")
        else:
            print(json.dumps({"organization": 1, "policy": 1, **counts(fixture)}, ensure_ascii=False))
        return 0
    except (ImportError, SQLAlchemyError, ValueError) as exc:
        if isinstance(exc, SQLAlchemyError):
            constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None) if hasattr(exc, "orig") else None
            error = f"PostgreSQL import failed and was rolled back ({constraint or type(exc).__name__})"
        else:
            error = str(exc)
        parser.exit(1, f"Import error: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
