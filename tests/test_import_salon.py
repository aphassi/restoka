import json
import os
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
import shutil
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.schema import CreateSchema, DropSchema

pytest.importorskip("openpyxl")
from openpyxl import load_workbook

from database import import_salon as importer
from database.database import make_engine, make_session_factory, session_scope
from database.history import create_conversation
from database.models import Base, Conversation, Organization, OrganizationPolicy
from tools import planning, queries


ORG = importer.ORGANIZATION
SNAPSHOT = datetime.fromisoformat("2026-12-19T20:00:00+03:00")
DAY = SNAPSHOT.date() + timedelta(days=1)
DYE, OXIDANT = "Краситель 7.0 (г)", "Оксидант 6% (мл)"


@pytest.fixture
def source(tmp_path):
    return shutil.copytree(importer.SOURCE, tmp_path / "source")


def edit_sheet(path, sheet, cell, value):
    with path.open("rb") as stream:
        workbook = load_workbook(stream)
    workbook[sheet][cell] = value
    workbook.save(path)
    workbook.close()


def edit_bookings(path, change):
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_normalization():
    fixture = importer.normalize()
    assert fixture["now"] == "2026-12-21T20:00:00+03:00"
    assert fixture["stock_confirmation"] == {
        "stock_as_of": "2026-12-21", "confirmed_at": fixture["now"],
    }
    assert fixture["stock_confirmation"] == {"stock_as_of": "2026-12-21", "confirmed_at": fixture["now"]}
    assert fixture["timezone"] == "Europe/Moscow"
    assert fixture["organization_id"] == ORG
    assert importer.counts(fixture) == {
        "appointments": 104, "inventory": 20, "consumption_rules": 44, "suppliers": 3, "offers": 60,
    }
    assert fixture["orders"] == fixture["pending_orders"] == fixture["action_log"] == []
    assert fixture["tool_responses"] == {}
    offer = next(row for row in fixture["offers"] if row["id"] == "salon-market-m12")
    assert offer["confirmed"] is False and offer["confirmed_quantity"] is None


@pytest.mark.parametrize(("file", "sheet", "cell", "value", "message"), [
    ("inventory.xlsx", "inventory", "D1", "other", "missing columns quantity"),
    ("inventory.xlsx", "inventory", "D2", "80", "expected a numeric value"),
    ("inventory.xlsx", "inventory", "D2", -1, "nonnegative"),
    ("inventory.xlsx", "inventory", "A3", "M01", "duplicate value"),
    ("consumption_rules.xlsx", "consumption_rules", "E2", "мл", "expected 'г'"),
    ("consumption_rules.xlsx", "consumption_rules", "C2", "UNKNOWN", "unknown material"),
    ("supplier_offers/beauty-line.xlsx", "offers", "B2", "unknown", "unknown supplier"),
    ("supplier_offers/beauty-line.xlsx", "offers", "K2", 601, "exceeds the offered quantity"),
    ("supplier_offers/beauty-line.xlsx", "offers", "J2", None, "required value is missing"),
])
def test_invalid_spreadsheet(source, file, sheet, cell, value, message):
    edit_sheet(source / file, sheet, cell, value)
    with pytest.raises(importer.ImportError, match=message) as error:
        importer.normalize(source)
    assert file in str(error.value) and f"sheet {sheet}, row" in str(error.value)


@pytest.mark.parametrize(("field", "value", "message"), [
    ("id", "appt-0002", "duplicate value"),
    ("count", True, "positive integer"),
    ("service", "Несуществующая услуга", "unknown service"),
    ("starts_at", "2026-12-19T10:00:00+02:00", "offset matching"),
])
def test_invalid_booking(source, field, value, message):
    edit_bookings(source / "appointments.json", lambda data: data["appointments"][0].update({field: value}))
    with pytest.raises(importer.ImportError, match=f"appointments item [12].*{message}"):
        importer.normalize(source)


@pytest.fixture
def factory():
    url = os.environ.get("RESTOKA_WEB_DATABASE_URL")
    if not url:
        pytest.skip("set RESTOKA_WEB_DATABASE_URL for PostgreSQL integration checks")
    engine = make_engine(url)
    try:
        if engine.url.database != importer.DATABASE:
            pytest.fail(f"expected a dedicated {importer.DATABASE} database")
        schema = "salon_import_test_" + uuid4().hex
        with engine.begin() as connection:
            connection.execute(CreateSchema(schema))
        try:
            scoped = engine.execution_options(schema_translate_map={None: schema})
            Base.metadata.create_all(scoped)
            yield make_session_factory(scoped)
        finally:
            with engine.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True))
    finally:
        engine.dispose()


def ok(result):
    assert result.ok, result.error
    return result.data


def test_postgres_import_and_business_tools(factory, historical_beauty_studio):
    assert importer.import_salon(factory, historical_beauty_studio) is not None
    with session_scope(factory) as session:
        appointments = ok(queries.get_appointments(session, ORG, date_from=DAY, date_to=DAY))
        assert len(appointments) == 12
        assert sum(row["status"] in {"confirmed", "scheduled"} for row in appointments) == 11
        assert sum(row["status"] == "cancelled" for row in appointments) == 1
        assert len(ok(queries.get_inventory(session, ORG))) == 20
        assert len(ok(queries.get_consumption_rules(session, ORG))) == 44
        assert len(ok(queries.get_supplier_offers(session, ORG))) == 60
        assert ok(queries.get_organization_policy(session, ORG))["monthly_budget_remaining_rub"] == 45000
        results = ok(planning.calc_material_need(
            session, ORG, date_from=DAY, date_to=DAY, as_of=SNAPSHOT.date(),
        ))
        needs = {row.material: row for row in results.materials}
        assert {key: row.deficit for key, row in needs.items() if row.deficit} == {DYE: 280, OXIDANT: 50}
        assert (needs[DYE].required_quantity, needs[DYE].inventory["quantity"]) == (300, 20)
        assert (needs[OXIDANT].required_quantity, needs[OXIDANT].inventory["quantity"]) == (450, 400)

        def compare(material, quantity, deadline=DAY):
            comparison = ok(planning.compare_suppliers(
                session, ORG, material=material, quantity=Decimal(quantity),
                required_by=deadline, as_of=SNAPSHOT.date(),
            ))
            return {row.offer["supplier_id"]: row for row in comparison.offers}

        dye = compare(DYE, 220)
        assert dye["velvet-pro"].total_rub == 3254
        assert "auto_order_limit_exceeded" in dye["velvet-pro"].approval_reasons
        assert "late_delivery" in dye["salon-market"].reasons
        assert "new_supplier" in dye["beauty-line"].approval_reasons
        oxidant = compare(OXIDANT, 50)
        assert oxidant["velvet-pro"].total_rub == Decimal("440.50")
        assert oxidant["velvet-pro"].suitability == "eligible"
        partial = compare("Тонер бежевый (г)", 101)["beauty-line"]
        assert partial.confirmed_available == 100
        assert "insufficient_confirmed_quantity" in partial.reasons
        unconfirmed = compare("База для маникюра (мл)", 20, DAY + timedelta(days=2))["salon-market"]
        assert "offer_not_confirmed" in unconfirmed.reasons
        assert unconfirmed.confirmed_available is None

    with session_scope(factory) as session:
        ok(create_conversation(session, ORG, "integration-test-user", now=SNAPSHOT))
        session.get(OrganizationPolicy, ORG).monthly_budget_remaining_rub = Decimal("44000")
    assert importer.import_salon(factory) is None
    with session_scope(factory) as session:
        assert session.scalar(select(func.count()).select_from(Conversation)) == 1
        assert ok(queries.get_organization_policy(session, ORG))["monthly_budget_remaining_rub"] == 44000
        assert len(ok(queries.get_inventory(session, ORG))) == 20


def test_postgres_import_is_atomic(factory, source, monkeypatch):
    edit_sheet(source / "inventory.xlsx", "inventory", "D21", -1)
    with pytest.raises(importer.ImportError):
        importer.import_salon(factory, source)
    with session_scope(factory) as session:
        assert session.get(Organization, ORG) is None

    load = importer.load_fixture

    def fail_after_writes(session, fixture, **options):
        load(session, fixture, **options)
        session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(importer, "load_fixture", fail_after_writes)
    with pytest.raises(DBAPIError):
        importer.import_salon(factory)
    with session_scope(factory) as session:
        assert session.get(Organization, ORG) is None
