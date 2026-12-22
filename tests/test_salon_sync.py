import base64
import hashlib
import json
import os
import shutil
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.schema import CreateSchema, DropSchema

from database.database import make_engine, make_session_factory, session_scope
from database.import_salon import SOURCE, initialize_empty_schema, normalize
from database.models import Appointment, BusinessEvent, ConsumptionRule, Inventory, PurchaseOrder, SupplierOffer
from llm.runner import LLMRunner
from runtime.agent import AgentRuntime, RuntimeIdentity
from runtime.background_sandbox import BackgroundModel
from runtime.salon_source import DATA, FILES, GitHubSource
from runtime.salon_sync import CHANGE, CURSOR, ORG, RESULT, SalonSync
from tools.review import get_daily_activity


BASE = "a" * 40
NOW = datetime.fromisoformat("2026-12-20T13:00:00+03:00")


class MemoryGitHub(GitHubSource):
    def __init__(self, base, current):
        super().__init__()
        self.base, self.current = base, current
        self.blobs, self.trees = {}, {}
        self.reads = 0
        self.offline = False

    def _json(self, path):
        if self.offline:
            raise OSError("GitHub offline")
        if path.startswith(DATA):
            directory = self.base if path.endswith(BASE) else self.current
            offers = []
            listing = []
            for name in sorted(FILES):
                listing.append({"type": "file", "name": name, "sha": self._store(directory / name)})
            for offer in sorted((directory / "supplier_offers").glob("*.xlsx")):
                offers.append({"type": "blob", "mode": "100644", "path": offer.name, "sha": self._store(offer)})
            sha = hashlib.sha1(json.dumps(offers).encode()).hexdigest()
            self.trees[sha] = {"truncated": False, "tree": offers}
            return [*listing, {"type": "dir", "name": "supplier_offers", "sha": sha}]
        sha = path.rsplit("/", 1)[-1]
        if path.startswith("/git/trees"):
            return self.trees[sha]
        self.reads += 1
        raw = self.blobs[sha]
        return {"encoding": "base64", "size": len(raw), "content": base64.b64encode(raw).decode()}

    def _store(self, path):
        raw = path.read_bytes()
        sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        self.blobs[sha] = raw
        return sha


@pytest.fixture
def isolated_factory(historical_beauty_studio):
    url = os.getenv("RESTOKA_WEB_DATABASE_URL")
    if not url:
        pytest.skip("Set RESTOKA_WEB_DATABASE_URL to an isolated local PostgreSQL")
    from sqlalchemy.engine import make_url
    from database.stand import is_local_database

    if not is_local_database(make_url(url)):
        pytest.fail("Tests require local PostgreSQL")
    engine = make_engine(url)
    schema = "salon_sync_" + uuid4().hex
    with engine.begin() as conn:
        conn.execute(CreateSchema(schema))
    # Set search_path so the existing importer's introspection sees the test schema.
    scoped = make_engine(url, connect_args={"options": f"-c search_path={schema}"})
    try:
        with scoped.begin() as conn:
            initialize_empty_schema(conn, normalize(historical_beauty_studio))
        yield scoped, make_session_factory(scoped)
    finally:
        scoped.dispose()
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))
        engine.dispose()


def _events(factory, kind):
    with session_scope(factory) as session:
        return list(session.scalars(select(BusinessEvent).where(BusinessEvent.type == kind)))


def test_december_21_snapshot_sync_and_simulated_purchase(isolated_factory, historical_beauty_studio):
    from database.models import ApprovalRequest, OrganizationPolicy
    from database.stock import purchase_stock
    from harness.contracts import ManagerDecision, ScenarioEvent
    from harness.gateway import MockServices
    from tools.planning import calc_material_need, compare_suppliers
    from web.backend import PostgresService
    from web.local_model import InventoryModel

    engine, factory = isolated_factory
    fixture = normalize()
    closed_at = datetime.fromisoformat(fixture["now"])
    now = (closed_at + timedelta(days=1)).replace(hour=8, minute=0)
    stock_day = closed_at.date()
    today, due = now.date(), now.date() + timedelta(days=1)
    confirmed = fixture["stock_confirmation"]
    assert confirmed["stock_as_of"] == stock_day.isoformat()
    source = MemoryGitHub(historical_beauty_studio, historical_beauty_studio)
    services = MockServices()

    def runtime(model):
        runner = LLMRunner(model, model="dataset-test", model_version="stub", token_counter=lambda s: len(s) // 3 + 1)
        return AgentRuntime(engine, runner=runner, identity=RuntimeIdentity(organization_id=ORG), services=services)

    with runtime(BackgroundModel()) as background:
        sync = SalonSync(factory, background, source, BASE, clock=lambda: now)
        sync.poll()
        assert not _events(factory, CHANGE)
        source.current = SOURCE
        sync.poll()
        reads = source.reads
        sync.poll()
        assert source.reads == reads
        change, = _events(factory, CHANGE)
        assessment, = _events(factory, RESULT)
        assert not change.details["conflicts"] and change.details["stock_as_of"] == stock_day.isoformat()
        assert change.details["changes"]["inventory"] == 19
        assert assessment.details["state"] == "awaiting_approval"
        assert next(row.status for row in PostgresService(factory).list_activity() if row.type == RESULT) == "Ожидает согласования"
        assert services.order_sender.send_calls == services.message_channel.send_attempts == 0
        wakeup = ScenarioEvent(kind="scheduled_wakeup", event_id="synthetic-stock-22", at=now)
        assert background.handle_trusted_event(wakeup).result.technical_status == "completed"
        assert background.handle_trusted_event(wakeup).replayed

    dye = "Краситель 7.0 (г)"
    oxidant = "Оксидант 6% (мл)"
    with session_scope(factory) as session:
        assert purchase_stock(session, ORG, now) == (True, stock_day)
        assert session.get(Inventory, (ORG, "Краситель 6.0 (г)")).as_of.isoformat() == "2026-12-19"
        need = calc_material_need(session, ORG, as_of=stock_day, date_from=today, date_to=today + timedelta(days=6))
        assert need.ok
        shortages = {row.material: (row.deficit, row.first_shortage_date) for row in need.data.materials if row.deficit}
        assert shortages == {dye: (Decimal(290), due), oxidant: (Decimal(920), due + timedelta(days=1))}
        first_day = calc_material_need(session, ORG, as_of=stock_day, date_from=today, date_to=today)
        assert first_day.ok
        assert all(not row.deficit for row in first_day.data.materials)
        through_due = calc_material_need(session, ORG, as_of=stock_day, date_from=today, date_to=due)
        assert through_due.ok
        assert {row.material: row.deficit for row in through_due.data.materials if row.deficit} == {dye: 50}
        comparison = compare_suppliers(session, ORG, material=dye, quantity=Decimal(50), as_of=today, required_by=due)
        assert comparison.ok and comparison.data.recommended_offer_id == "beauty-line-m01"
        offers = {item.offer["supplier_id"]: item for item in comparison.data.offers}
        assert offers["beauty-line"].approval_reasons == ["new_supplier"]
        assert offers["beauty-line"].total_rub == 816
        assert "offer_not_confirmed" in offers["velvet-pro"].reasons
        assert "late_delivery" in offers["salon-market"].reasons

    assert services.message_channel.send_attempts == 0 and services.order_sender.send_calls == 0
    with session_scope(factory) as session:
        approval, = session.scalars(select(ApprovalRequest).where(ApprovalRequest.organization_id == ORG))
        assert approval.status == "pending"
        assert session.get(OrganizationPolicy, ORG).monthly_budget_remaining_rub == 45000
        order_id = approval.order_id
        order = session.get(PurchaseOrder, (ORG, order_id))
        assert (order.quantity, order.total_rub, order.supplier_id) == (50, 816, "beauty-line")
        assert order.status == "pending_approval"
    with runtime(InventoryModel()) as manager:
        identity = RuntimeIdentity(organization_id=ORG)
        decision = ManagerDecision(approval_id=approval.id, decided_by=identity.user_id, decision="approved")
        result = manager.handle_manager_decision(decision, now=now)
        assert result.result.technical_status == "completed" and manager.handle_manager_decision(decision, now=now).replayed
    with session_scope(factory) as session:
        assert session.get(PurchaseOrder, (ORG, order_id)).status == "submitted"
        assert session.get(OrganizationPolicy, ORG).monthly_budget_remaining_rub == 44184
    assert services.order_sender.send_calls == 1


@pytest.mark.parametrize("case", ["explicit_approval", "unrelated_draft", "weekly_quantity", "over_budget", "late_offer",
                                  "inquiry", "no_channel", "unknown_send"])
def test_scheduled_wakeup_scopes_approvals_and_inquiries(isolated_factory, historical_beauty_studio, monkeypatch, case):
    from database.models import ApprovalRequest, OrganizationPolicy
    from harness.contracts import ScenarioEvent
    from harness.gateway import MockServices
    from tests.test_background_runtime import Model, call, final
    from tests.test_llm_runner import decision, response
    from tools.external import MockMessageChannel
    from web.backend import PostgresService
    from web.local_model import stub_token_counter

    engine, factory = isolated_factory
    organization = RuntimeIdentity(organization_id=ORG)
    now = datetime.fromisoformat("2026-12-22T08:00:00+03:00")
    channel = MockMessageChannel("unknown" if case == "unknown_send" else "sent")
    services = MockServices(message_channel=channel)

    def runtime(model):
        return AgentRuntime(engine, runner=LLMRunner(model, model="stock-test", model_version="stub",
                                                     token_counter=stub_token_counter()),
                            identity=organization, services=services)

    # Import the real dataset through the synchronization path without taking a purchasing action.
    with runtime(Model(lambda _: response(content=decision("clarify")))) as agent:
        SalonSync(factory, agent, MemoryGitHub(historical_beauty_studio, SOURCE), BASE, clock=lambda: now).poll()
    if case == "no_channel":
        def unavailable(*_):
            raise KeyError("Supplier has no configured recipient")
        monkeypatch.setattr(MockMessageChannel, "validate_request", unavailable, raising=False)
    with session_scope(factory) as session:
        if case == "over_budget":
            session.get(OrganizationPolicy, ORG).monthly_budget_remaining_rub = 800
        if case == "late_offer":
            # Move every candidate past the first shortage without changing the source workbook.
            for offer in session.scalars(select(SupplierOffer).where(
                    SupplierOffer.organization_id == ORG, SupplierOffer.material == "Краситель 7.0 (г)")):
                offer.delivery_date = now.date() + timedelta(days=2)
        if case == "unrelated_draft":
            session.add(PurchaseOrder(organization_id=ORG, id="older-draft", material="Другой материал", status="draft"))

    inquiry = case in ("inquiry", "no_channel", "unknown_send")
    material = "Оксидант 6% (мл)" if inquiry else "Краситель 7.0 (г)"
    quantity = "200" if inquiry else "290" if case in ("weekly_quantity", "unrelated_draft") else "50"
    due = "2026-12-24" if inquiry else "2026-12-23"
    steps = [
        call("calc_material_need", material=material, as_of="2026-12-21",
             date_from="2026-12-22", date_to="2026-12-28"),
        call("compare_suppliers", material=material, quantity=quantity, as_of="2026-12-22", required_by=due),
    ]
    if case == "explicit_approval":
        steps.append(call("prepare_draft", offer_id="beauty-line-m01", material=material, quantity="50",
                          as_of="2026-12-22", need_from="2026-12-22", required_by=due,
                          operation_id="model-draft", idempotency_key="model-draft"))

        def approve_draft(last):
            order = json.loads(last["content"])["data"]
            pending_order["id"] = order["id"]
            return call("request_approval", order_id=order["id"], request_id="model-approval", reason="Новый поставщик")(last)

        def premature_create(last):
            assert json.loads(last["content"])["ok"]
            return call("create_order", order_id=pending_order["id"], offer_id="beauty-line-m01",
                        as_of="2026-12-22", required_by=due, operation_id="premature",
                        idempotency_key="premature")(last)

        def check_not_sent(last):
            payload = json.loads(last["content"])
            assert not payload["ok"] and payload["error"]["code"] == "approval_required"
            return final(last)

        pending_order = {}
        steps.extend([approve_draft, premature_create, check_not_sent])
    if case == "unrelated_draft":
        steps.append(call("request_approval", order_id="older-draft", request_id="cross-run", reason="Согласуйте"))

        def confirm_blocked(last):
            payload = json.loads(last["content"])
            assert not payload["ok"] and payload["error"]["code"] == "business_rule_violation"
            return final(last)

        steps.append(confirm_blocked)
    else:
        steps.append(final)
    event = ScenarioEvent(kind="scheduled_wakeup", event_id="dataset-wakeup", at=now)
    with runtime(Model(*steps)) as agent:
        result = agent.handle_trusted_event(event)
        assert agent.handle_trusted_event(event).replayed
    assert result.result.technical_status == "completed" and result.result.process_status == "waiting"
    assert services.order_sender.send_calls == 0
    service = PostgresService(factory)
    card, = (row for row in service.list_activity() if row.type == "scheduled_wakeup")
    if case == "explicit_approval":
        approval, = service.list_approvals()
        assert approval.stored_total_rub == 816
        assert card.status == "Ожидает согласования"
        with session_scope(factory) as session:
            order, = session.scalars(select(PurchaseOrder).where(PurchaseOrder.organization_id == ORG))
            assert order.quantity == 50 and order.status == "pending_approval"
    else:
        assert not service.list_approvals()
        with session_scope(factory) as session:
            assert not session.scalars(select(ApprovalRequest).where(ApprovalRequest.organization_id == ORG)).all()
            orders = list(session.scalars(select(PurchaseOrder).where(PurchaseOrder.organization_id == ORG)))
            assert [order.id for order in orders] == (["older-draft"] if case == "unrelated_draft" else [])
        assert card.status == {"inquiry": "Ожидает ответа поставщика", "unknown_send": "Требуется сверка"}.get(
            case, "Требуется проверка")
    assert channel.send_attempts == (1 if case in ("inquiry", "unknown_send") else 0)
    if channel.send_attempts:
        with session_scope(factory) as session:
            message, = session.scalars(select(BusinessEvent).where(BusinessEvent.type == "supplier_message"))
            assert message.details["request"]["destination"] == "salon-market"
            assert "200" in message.details["request"]["body"] and due in message.details["request"]["body"]


def test_git_sync_conflicts_outbox_and_deficit(isolated_factory, historical_beauty_studio, tmp_path, monkeypatch):
    engine, factory = isolated_factory
    working = tmp_path / "source"
    shutil.copytree(historical_beauty_studio, working)
    source = MemoryGitHub(historical_beauty_studio, working)
    model = BackgroundModel()
    observed = []
    original = model.tool

    def observe(name, **args):
        observed.append(name)
        return original(name, **args)

    monkeypatch.setattr(model, "tool", observe)
    runner = LLMRunner(model, model="test", model_version="stub", token_counter=lambda s: len(s) // 3 + 1)
    with AgentRuntime(engine, runner=runner, identity=RuntimeIdentity(organization_id=ORG)) as runtime:
        sync = SalonSync(factory, runtime, source, BASE, clock=lambda: NOW)
        sync.poll()
        first_reads = source.reads
        sync.poll()
        assert source.reads == first_reads and not observed and not _events(factory, CHANGE)

        appointments = working / "appointments.json"
        payload = json.loads(appointments.read_text())
        record = next(row for row in payload["appointments"] if row["date"] == "2026-12-20")
        record["status"] = "cancelled"
        payload["appointments"].append({**record, "id": "sync-new", "external_id": None,
                                         "status": "confirmed", "count": 500})
        appointments.write_text(json.dumps(payload))
        book_path = working / "inventory.xlsx"
        book = load_workbook(book_path)
        sheet = book["inventory"]
        columns = {cell.value: cell.column for cell in sheet[1]}
        first_material = sheet.cell(2, columns["material"]).value
        conflict_material = sheet.cell(3, columns["material"]).value
        sheet.cell(2, columns["quantity"], 0)
        sheet.cell(3, columns["quantity"], 0)
        book.save(book_path)
        rules_path = working / "consumption_rules.xlsx"
        workbook = load_workbook(rules_path)
        rules = workbook["consumption_rules"]
        header = {cell.value: cell.column for cell in rules[1]}
        service = rules.cell(2, header["service"]).value
        material = rules.cell(2, header["material"]).value
        rules.cell(2, header["units_per_appointment"], 25)
        workbook.save(rules_path)
        offers_path = working / "supplier_offers" / "beauty-line.xlsx"
        workbook = load_workbook(offers_path)
        offers = workbook["offers"]
        header = {cell.value: cell.column for cell in offers[1]}
        changed_offer = offers.cell(2, header["id"]).value
        conflict_offer = offers.cell(3, header["id"]).value
        offers.cell(2, header["unit_price_rub"], 555)
        offers.cell(3, header["unit_price_rub"], 777)
        workbook.save(offers_path)
        with session_scope(factory) as session:
            session.get(Inventory, (ORG, conflict_material)).quantity = 987
            session.get(SupplierOffer, (ORG, conflict_offer)).unit_price_rub = 999

        # A crash after committing data but before claiming analysis leaves durable work.
        drain = sync._drain
        drains = iter((False, True))

        def crash_after_import():
            if next(drains):
                raise RuntimeError("interrupted")
            drain()

        monkeypatch.setattr(sync, "_drain", crash_after_import)
        with pytest.raises(RuntimeError, match="interrupted"):
            sync.poll()
        assert len(_events(factory, CHANGE)) == 1 and not _events(factory, RESULT)
        restarted = SalonSync(factory, runtime, source, BASE, clock=lambda: NOW)
        restarted.poll()
        restarted.poll()
        assert len(_events(factory, RESULT)) == 1
        assessment = _events(factory, RESULT)[0].details
        assert assessment["state"] == "needs_review"
        assert "Подтвердите актуальность" in assessment["summary"]
        assert observed == ["get_inventory", "calc_material_need", "compare_suppliers"]
        assert _events(factory, CHANGE)[0].details["conflicts"] == {"inventory": 1, "offers": 1}
        with session_scope(factory) as session:
            assert session.get(Appointment, (ORG, record["id"])).status == "cancelled"
            assert session.get(Appointment, (ORG, "sync-new")).count == 500
            assert session.get(Inventory, (ORG, first_material)).quantity == 0
            assert session.get(Inventory, (ORG, conflict_material)).quantity == 987
            assert session.get(SupplierOffer, (ORG, changed_offer)).unit_price_rub == 555
            assert session.get(SupplierOffer, (ORG, conflict_offer)).unit_price_rub == 999
            rule = session.scalar(select(ConsumptionRule).where(
                ConsumptionRule.organization_id == ORG, ConsumptionRule.service == service,
                ConsumptionRule.material == material,
            ))
            assert rule.units_per_appointment == 25
            assert not session.scalars(select(PurchaseOrder)).all()
            review = get_daily_activity(session, ORG, report_date=NOW.date()).data
            assert {CHANGE, RESULT} <= {item["type"] for item in review.events}

        appointments.write_text(json.dumps(payload, indent=2))
        restarted.poll()
        assert len(_events(factory, CHANGE)) == len(_events(factory, RESULT)) == 1
        record["source_updated_at"] = None
        appointments.write_text(json.dumps(payload))
        restarted.poll()
        assert len(_events(factory, CHANGE)) == 2 and len(_events(factory, RESULT)) == 1
        assert observed == ["get_inventory", "calc_material_need", "compare_suppliers"]
        with session_scope(factory) as session:
            version = session.get(BusinessEvent, (ORG, CURSOR)).details["version"]
        book_path.write_bytes(b"not an Excel workbook")
        with pytest.raises(ValueError):
            restarted.poll()
        source.offline = True
        with pytest.raises(OSError):
            restarted.poll()
        with session_scope(factory) as session:
            assert session.get(BusinessEvent, (ORG, CURSOR)).details["version"] == version
        assert len(_events(factory, CHANGE)) == 2 and len(_events(factory, RESULT)) == 1


def test_explicit_stock_confirmation_carries_unchanged_rows_and_gates_purchases(
        isolated_factory, historical_beauty_studio, tmp_path, monkeypatch):
    from datetime import date
    from decimal import Decimal
    from database.runtime import event_time
    from database.stock import purchase_stock
    from harness.contracts import ScenarioEvent
    from tools.actions import prepare_draft, create_order, dispatch_order
    from tools.external import MockOrderSender
    from tools.planning import calc_material_need
    from web.backend import PostgresService

    engine, factory = isolated_factory
    working = tmp_path / "source"
    shutil.copytree(historical_beauty_studio, working)
    source = MemoryGitHub(historical_beauty_studio, working)
    model = BackgroundModel()
    calls = []
    original = model.complete

    def counted(**kwargs):
        calls.append(1)
        return original(**kwargs)

    monkeypatch.setattr(model, "complete", counted)
    runner = LLMRunner(model, model="test", model_version="stub", token_counter=lambda s: len(s) // 3 + 1)
    morning = datetime.fromisoformat("2026-12-21T08:00:00+03:00")
    deadline = morning.date()
    late = morning.replace(hour=10)
    path = working / "inventory.xlsx"
    material = "Краситель 7.0 (г)"

    def edit_inventory(*, confirmation=None, quantity=None):
        book = load_workbook(path)
        if quantity is not None:
            sheet = book["inventory"]
            for cells in sheet.iter_rows(min_row=2):
                if cells[1].value == material:
                    cells[3].value = quantity
                    cells[4].value = "2026-12-20"
                    break
        if confirmation:
            sheet = book["stock_confirmation"] if "stock_confirmation" in book.sheetnames else book.create_sheet("stock_confirmation")
            sheet["A1"], sheet["B1"] = "stock_as_of", "confirmed_at"
            sheet["A2"], sheet["B2"] = confirmation[:10], confirmation
        book.save(path)

    with AgentRuntime(engine, runner=runner, identity=RuntimeIdentity(organization_id=ORG)) as runtime:
        sync = SalonSync(factory, runtime, source, BASE, clock=lambda: morning)
        sync.poll()
        edit_inventory(quantity=0)
        sync.poll()
        with session_scope(factory) as session:
            assert purchase_stock(session, ORG, morning) == (True, None)
        wakeup = ScenarioEvent(kind="scheduled_wakeup", event_id="stock-await", at=morning)
        baseline_calls = len(calls)
        result = runtime.handle_trusted_event(wakeup)
        assert result.result.facts["reason"] == "stock_confirmation_required"
        assert len(calls) == baseline_calls and runtime.handle_trusted_event(wakeup).replayed
        assert any(item.status == "Ожидает данных" for item in PostgresService(factory).list_activity())

        edit_inventory(confirmation="2026-12-20T19:00:00+03:00")
        sync.poll()
        with session_scope(factory) as session:
            assert purchase_stock(session, ORG, morning) == (True, None)

        edit_inventory(confirmation="2026-12-20T20:30:00+03:00")
        sync.poll()
        stock_day = date(2026, 12, 20)
        with session_scope(factory) as session:
            assert purchase_stock(session, ORG, morning) == (True, stock_day)
            assert purchase_stock(session, ORG, late) == (True, None)
            assert session.get(Inventory, (ORG, "Оксидант 6% (мл)")).as_of == date(2026, 12, 19)
            assert session.get(Inventory, (ORG, material)).quantity == 0
            forecast = calc_material_need(session, ORG, material=material, as_of=stock_day,
                                          date_from=deadline, date_to=deadline)
            assert forecast.ok and forecast.data.materials[0].deficit == 60
            closing_day = calc_material_need(session, ORG, material=material, as_of=stock_day,
                                             date_from=stock_day, date_to=stock_day)
            assert closing_day.ok and not closing_day.data.materials
            offer = session.scalar(select(SupplierOffer).where(SupplierOffer.organization_id == ORG,
                                                                SupplierOffer.material == material,
                                                                SupplierOffer.supplier_id == "velvet-pro"))
            offer.delivery_date = deadline
            offer_id = offer.id

        with event_time(morning):
            with session_scope(factory) as session:
                draft = prepare_draft(session, ORG, material=material, quantity=Decimal(60), as_of=deadline,
                                      need_from=deadline, required_by=deadline, offer_id=offer_id,
                                      operation_id="stock-draft", idempotency_key="stock-draft")
                assert draft.ok, draft.error
            with session_scope(factory) as session:
                staged = create_order(session, ORG, order_id=draft.data.id, as_of=deadline,
                                      required_by=deadline, offer_id=offer_id,
                                      operation_id="stock-submit", idempotency_key="stock-submit")
                assert staged.ok, staged.error

        sender = MockOrderSender()
        with event_time(late):
            denied = dispatch_order(factory, ORG, staged.data.submission_id, sender=sender, as_of=deadline)
            assert not denied.ok and denied.error.code.value == "missing_data"
        assert sender.send_calls == 0

        edit_inventory(quantity=1)
        sync.poll()
        with session_scope(factory) as session:
            assert purchase_stock(session, ORG, morning) == (True, None)
            assert session.get(Inventory, (ORG, material)).quantity == 1
        edit_inventory(confirmation="2026-12-21T07:55:00+03:00")
        sync.poll()
        with session_scope(factory) as session:
            assert purchase_stock(session, ORG, late) == (True, deadline)
        with event_time(late):
            reduced_need = dispatch_order(factory, ORG, staged.data.submission_id, sender=sender, as_of=deadline)
            assert not reduced_need.ok and reduced_need.error.code.value == "business_rule_violation"
        assert sender.send_calls == 0

        edit_inventory(quantity=0, confirmation="2026-12-21T07:58:00+03:00")
        sync.poll()
        with event_time(late):
            assert dispatch_order(factory, ORG, staged.data.submission_id, sender=sender, as_of=deadline).ok
            assert dispatch_order(factory, ORG, staged.data.submission_id, sender=sender, as_of=deadline).ok
        assert sender.send_calls == 1
