"""Focused PostgreSQL timeout checks for read/compute gateway calls."""

import os
from time import perf_counter
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from database.database import make_engine, make_session_factory
from harness.contracts import RunConfig
from harness import gateway as gateway_module
from harness.gateway import MockServices, SESSION_TOOLS, ToolGateway
from harness.trace import TraceCollector
from tools import queries
from tools.contracts import ToolErrorCode, ToolResult


def assert_connection_returned(engine, query_finished, timeout=1.5):
    # The tool signals inside its finally block. The worker still has to roll
    # back and close its session before SQLAlchemy returns the connection.
    deadline = perf_counter() + timeout
    assert query_finished.wait(timeout), "cancelled SQL query did not exit"
    while engine.pool.checkedout() and perf_counter() < deadline:
        Event().wait(min(0.01, max(0, deadline - perf_counter())))
    assert engine.pool.checkedout() == 0, "SQL worker did not return its connection"


@pytest.fixture
def postgres_gateway(tmp_path):
    if not os.environ.get("RESTOKA_DATABASE_URL"):
        pytest.skip("Requires the local PostgreSQL test database")
    engine = make_engine(pool_size=1, max_overflow=0, pool_timeout=2)
    with engine.connect():
        pass
    runtime = SimpleNamespace(organization_id="timeout-test", tool_responses={})

    def build(**timeouts):
        from datetime import UTC, datetime

        runtime.now = datetime.now(UTC)
        config = RunConfig(
            eval_version="timeout-test", runner_name="timeout-test", output_dir=tmp_path,
            **timeouts,
        )
        return ToolGateway(
            make_session_factory(engine), runtime, MockServices(), TraceCollector(), config,
        )

    yield engine, build
    engine.dispose()


def test_read_timeout_cancels_sql_releases_connection_and_recovers(postgres_gateway, monkeypatch):
    engine, build = postgres_gateway
    finished = Event()

    @queries._read_only
    def controlled_inventory(session, organization_id, *, material=None):
        if material == "slow":
            try:
                # Make the gateway's explicit psycopg cancellation, rather than
                # the configured server deadlines, end this particular query.
                session.execute(text("SELECT set_config('statement_timeout', '5000', true)"))
                session.execute(text("SELECT set_config('transaction_timeout', '5000', true)"))
                session.execute(text("SELECT pg_sleep(5)"))
            finally:
                finished.set()
        elif material == "broken":
            session.execute(text("SELECT * FROM restoka_missing_timeout_test_table"))
        else:
            session.execute(text("SELECT 1"))
        return ToolResult(ok=True, data=[])

    monkeypatch.setitem(SESSION_TOOLS, "get_inventory", controlled_inventory)
    gateway = build(read_timeout_seconds=0.25)
    try:
        assert gateway.call("get_inventory", {}).ok

        started = perf_counter()
        timed_out = gateway.call("get_inventory", {"material": "slow"})
        elapsed = perf_counter() - started
        assert not timed_out.ok
        assert timed_out.error.code == ToolErrorCode.TIMEOUT
        assert timed_out.error.operation_outcome == "failed"
        assert elapsed < 1.5

        assert_connection_returned(engine, finished)
        assert gateway.call("get_inventory", {}).ok

        database_error = gateway.call("get_inventory", {"material": "broken"})
        assert not database_error.ok
        assert database_error.error.code == ToolErrorCode.DATABASE_ERROR
        assert engine.pool.checkedout() == 0
    finally:
        gateway.close()


def test_remaining_request_deadline_limits_read(postgres_gateway, monkeypatch):
    engine, build = postgres_gateway
    finished = Event()

    @queries._read_only
    def slow_inventory(session, organization_id, *, material=None):
        try:
            session.execute(text("SELECT pg_sleep(5)"))
        finally:
            finished.set()
        return ToolResult(ok=True, data=[])

    monkeypatch.setitem(SESSION_TOOLS, "get_inventory", slow_inventory)
    gateway = build(read_timeout_seconds=2.0, request_timeout_seconds=0.2)
    try:
        started = perf_counter()
        result = gateway.call("get_inventory", {})
        elapsed = perf_counter() - started
        assert not result.ok
        assert result.error.code == ToolErrorCode.TIMEOUT
        assert elapsed < 1.5
        assert_connection_returned(engine, finished)
    finally:
        gateway.close()


def test_slow_cancel_safe_does_not_extend_caller_deadline(postgres_gateway, monkeypatch):
    _, build = postgres_gateway
    read_started, release_read = Event(), Event()
    cancel_started, release_cancel = Event(), Event()

    def python_wait(session, organization_id, *, material=None):
        read_started.set()
        release_read.wait(2)
        return ToolResult(ok=True, data=[])

    def blocking_cancel(connection):
        cancel_started.set()
        release_cancel.wait(2)

    monkeypatch.setitem(SESSION_TOOLS, "get_inventory", python_wait)
    monkeypatch.setattr(gateway_module._ReadCancellation, "_cancel", staticmethod(blocking_cancel))
    gateway = build(read_timeout_seconds=0.15)
    try:
        started = perf_counter()
        result = gateway.call("get_inventory", {})
        elapsed = perf_counter() - started
        assert read_started.is_set() and cancel_started.wait(0.5)
        assert not result.ok and result.error.code == ToolErrorCode.TIMEOUT
        assert elapsed < 0.3
    finally:
        release_cancel.set()
        release_read.set()
        gateway.close()


def test_stale_cancel_cannot_hit_reused_pool_connection(postgres_gateway, monkeypatch):
    engine, build = postgres_gateway
    allow_cancel, second_started = Event(), Event()
    original_request = gateway_module._ReadCancellation.request

    def delayed_request(self):
        assert allow_cancel.wait(2)
        original_request(self)

    @queries._read_only
    def controlled_inventory(session, organization_id, *, material=None):
        if material == "first":
            session.execute(text("SELECT pg_sleep(5)"))
        else:
            second_started.set()
            session.execute(text("SELECT pg_sleep(0.4)"))
        return ToolResult(ok=True, data=[])

    monkeypatch.setattr(gateway_module._ReadCancellation, "request", delayed_request)
    monkeypatch.setitem(SESSION_TOOLS, "get_inventory", controlled_inventory)
    first = build(read_timeout_seconds=0.2)
    second = build(read_timeout_seconds=1.5)
    outcome = {}
    try:
        result = first.call("get_inventory", {"material": "first"})
        assert not result.ok and result.error.code == ToolErrorCode.TIMEOUT
        deadline = perf_counter() + 1.5
        while engine.pool.checkedout() and perf_counter() < deadline:
            Event().wait(0.01)
        assert engine.pool.checkedout() == 0

        thread = Thread(target=lambda: outcome.setdefault(
            "result", second.call("get_inventory", {"material": "second"})))
        thread.start()
        assert second_started.wait(1)
        allow_cancel.set()
        thread.join(2)
        assert not thread.is_alive()
        assert outcome["result"].ok
    finally:
        allow_cancel.set()
        first.close()
        second.close()
