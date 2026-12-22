"""Serve synthetic approval requests in a disposable local PostgreSQL schema."""

import argparse
import os
import socket
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from shutil import copytree
from subprocess import Popen, TimeoutExpired
from sys import executable
from tempfile import TemporaryDirectory
from uuid import uuid4

from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from database.database import make_engine, make_session_factory, session_scope
from database.models import Base, Organization, OrganizationPolicy, Supplier, SupplierOffer
from database.runtime import event_time
from tools.actions import prepare_draft, request_approval
from web.backend import DATABASE_NAME, LOCAL_HOSTS, ORGANIZATION_ID


def seed_request(factory, organization, *, identity="try-approval", now):
    """Create the draft and approval through the actual purchasing tools."""
    supplier_id = f"supplier-{identity}"
    offer_id = f"offer-{identity}"
    material = f"Материал {identity}"
    deadline = now.date() + timedelta(days=3)
    with event_time(now), session_scope(factory) as session:
        if session.get(OrganizationPolicy, organization) is None:
            session.add(OrganizationPolicy(
                organization_id=organization, auto_order_limit_rub=500,
                monthly_budget_remaining_rub=1000, approval_required_for_new_supplier=False,
                automatic_ordering_enabled=False, mandatory_human_approval=True,
            ))
        session.add(Supplier(organization_id=organization, id=supplier_id, approved=True))
        session.flush()
        session.add(SupplierOffer(organization_id=organization, id=offer_id, supplier_id=supplier_id,
                                  material=material, quantity=10, unit_price_rub=20, delivery_date=deadline,
                                  delivery_fee_rub=0, confirmed=True))
        session.flush()
        draft = prepare_draft(session, organization, offer_id=offer_id, material=material, quantity=Decimal(2),
                              as_of=now.date(), required_by=deadline, operation_id=f"{identity}-draft",
                              idempotency_key=f"{identity}-draft-key")
        assert draft.ok, draft.error
        approval = request_approval(session, organization, request_id=identity, order_id=draft.data.id,
                                    reason="Требуется решение управляющего")
        assert approval.ok, approval.error
        return draft.data.id, offer_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="Local port (default: choose a free port)")
    parser.add_argument("--unknown", action="store_true", help="Simulate an uncertain dispatch outcome")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Choose a port between 0 and 65535")
    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", args.port))
            port = listener.getsockname()[1]
    except OSError:
        parser.error(f"Port {args.port} is unavailable on 127.0.0.1. Omit --port to choose a free port.")

    database_url = os.environ.get("RESTOKA_WEB_DATABASE_URL")
    if not database_url:
        parser.error("Set RESTOKA_WEB_DATABASE_URL for the local restoka_web_test")
    url = make_url(database_url)
    if (url.drivername != "postgresql+psycopg" or url.host not in LOCAL_HOSTS
            or url.database != DATABASE_NAME or url.query):
        parser.error("Use local PostgreSQL restoka_web_test without URL options")

    root = Path(__file__).resolve().parents[1]
    now = datetime.fromisoformat("2026-12-19T20:00:00+03:00")
    schema = f"manual_approvals_{uuid4().hex}"
    engine = make_engine(database_url)
    scoped = engine.execution_options(schema_translate_map={None: schema})
    try:
        with engine.begin() as conn:
            conn.execute(CreateSchema(schema))
        Base.metadata.create_all(scoped)
        factory = make_session_factory(scoped)
        with session_scope(factory) as session:
            session.add(Organization(id=ORGANIZATION_ID, timezone="Europe/Moscow"))
        for identity in ("approve-sample", "reject-sample"):
            seed_request(factory, ORGANIZATION_ID, now=now, identity=identity)

        with TemporaryDirectory(prefix="restoka-approvals-") as directory:
            app_path = Path(directory) / "stand.py"
            copytree(root / "web/.streamlit", app_path.parent / ".streamlit")
            (app_path.parent / "restoka_sandbox_setup.py").write_text(f'''from functools import wraps
from web import backend

make_engine = backend.make_engine

@wraps(make_engine)
def scoped_engine(*args, **kwargs):
    return make_engine(*args, **kwargs).execution_options(schema_translate_map={{None: {schema!r}}})

backend.make_engine = scoped_engine
create_runtime = backend._create_runtime

@wraps(create_runtime)
def stand_runtime(*args, **kwargs):
    runtime = create_runtime(*args, **kwargs)
    if {args.unknown!r}:
        runtime._services.order_sender.outcome = "unknown"
    return runtime

backend._create_runtime = stand_runtime
''', encoding="utf-8")
            app_path.write_text(f'''import runpy
import sys

sys.path.insert(0, {str(root)!r})
import restoka_sandbox_setup

runpy.run_path({str(root / "web/app.py")!r}, run_name="__main__")
''', encoding="utf-8")
            env = dict(os.environ, RESTOKA_WEB_DATA_MODE="backend", RESTOKA_WEB_MODEL_MODE="stub",
                       RESTOKA_WEB_SNAPSHOT_AT=now.isoformat(), RESTOKA_LANGFUSE_ENABLED="0")
            print(f"Temporary PostgreSQL schema: {schema}", flush=True)
            print(f"Approval sandbox: http://127.0.0.1:{port}", flush=True)
            server = Popen([executable, "-m", "streamlit", "run", str(app_path),
                            "--server.address", "127.0.0.1", "--server.port", str(port),
                            "--server.headless", "true", "--browser.gatherUsageStats", "false"], env=env)
            try:
                return server.wait()
            except KeyboardInterrupt:
                return 0
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(5)
                    except TimeoutExpired:
                        server.kill()
                        server.wait()
    finally:
        try:
            with engine.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        finally:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
