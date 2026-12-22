"""Opt-in timing for the web application. Only fixed labels and numeric metrics are emitted."""

import json
import re
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from os import getenv
from threading import Lock
from time import perf_counter
from uuid import uuid4


@dataclass
class Profile:
    request_id: str
    measurements: dict = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)

    def emit(self, event, elapsed, **fields):
        line = {"request_id": self.request_id, "event": event,
                "ms": round(elapsed * 1000, 3), **fields}
        try:
            print("RESTOKA_PROFILE " + json.dumps(line, separators=(",", ":")), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            # A closed log stream must not change the result of a database operation.
            pass

    def record(self, event, elapsed, **fields):
        with self.lock:
            count, total = self.measurements.get(event, (0, 0.0))
            self.measurements[event] = count + 1, total + elapsed
        self.emit(event, elapsed, **fields)

    def summary(self, label, elapsed):
        with self.lock:
            measurements = {name: (0, 0.0) for name in
                            ("db.sql", "db.transaction", "db.physical_connect", "pool.acquire")}
            measurements.update(self.measurements)
        metrics = {name: {"count": count, "ms": round(total * 1000, 3)}
                   for name, (count, total) in measurements.items()}
        self.emit(label, elapsed, totals=metrics)


_active = ContextVar("restoka_profile", default=None)


def enabled():
    return getenv("RESTOKA_PROFILE") == "1"


@contextmanager
def profile_scope(label, request_id=None):
    if not enabled():
        yield
        return
    parent = _active.get()
    # The UI generates request IDs as UUID hex. Never log arbitrary caller input.
    safe_id = request_id if isinstance(request_id, str) and re.fullmatch(r"[a-f0-9]{32}", request_id) else None
    profile = Profile(safe_id or (parent.request_id if parent else uuid4().hex))
    token = _active.set(profile)
    start = perf_counter()
    try:
        yield
    finally:
        _active.reset(token)
        profile.summary(label, perf_counter() - start)


@contextmanager
def measure(label):
    profile = _active.get()
    if profile is None:
        yield
        return
    start = perf_counter()
    outcome = "error"
    try:
        yield
        outcome = "ok"
    finally:
        profile.record(label, perf_counter() - start, outcome=outcome)


def timed(label):
    def decorate(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if _active.get() is None:
                return fn(*args, **kwargs)
            with measure(label):
                return fn(*args, **kwargs)
        return wrapper
    return decorate


def instrument_engine(engine):
    """Observe this engine without changing its checkout or transaction options."""
    if not enabled():
        return
    from sqlalchemy import event

    # checkout includes pre-ping, and on a miss includes creating a connection.
    engine.pool.connect = timed("pool.acquire")(engine.pool.connect)
    engine.dialect.connect = timed("db.physical_connect")(engine.dialect.connect)

    def before_sql(conn, cursor, statement, params, context, executemany):
        if (profile := _active.get()) is not None:
            started = perf_counter()
            words = statement.split(None, 1)
            command = words[0].upper() if words else ""
            if command not in {"SELECT", "INSERT", "UPDATE", "DELETE", "SET", "WITH"}:
                command = "OTHER"
            context._restoka_profile_sql = profile, started, command

    def finish_sql(context, outcome):
        if (sample := getattr(context, "_restoka_profile_sql", None)) is not None:
            context._restoka_profile_sql = None
            profile, started, command = sample
            profile.record("db.sql", perf_counter() - started, command=command, outcome=outcome)

    def after_sql(conn, cursor, statement, params, context, executemany):
        finish_sql(context, "ok")

    def sql_error(context):
        finish_sql(context.execution_context, "error")

    def begin(conn):
        if (profile := _active.get()) is not None:
            conn.info["restoka_profile_transaction"] = profile, perf_counter()

    def instrument_end(fn, operation):
        @wraps(fn)
        def end(connection):
            try:
                info = connection.info
            except (AttributeError, NotImplementedError):
                # Dialect bootstrap and pool reset may pass a raw DBAPI connection.
                info = None
            sample = info.pop("restoka_profile_transaction", None) if isinstance(info, dict) else None
            if sample is None:
                return fn(connection)
            profile, started = sample
            end_started = perf_counter()
            outcome = "error"
            try:
                result = fn(connection)
                outcome = "ok"
                return result
            finally:
                now = perf_counter()
                profile.record(f"db.{operation}", now - end_started, outcome=outcome)
                profile.record("db.transaction", now - started, end=operation, outcome=outcome)
        return end

    engine.dialect.do_commit = instrument_end(engine.dialect.do_commit, "commit")
    engine.dialect.do_rollback = instrument_end(engine.dialect.do_rollback, "rollback")
    event.listen(engine, "before_cursor_execute", before_sql)
    event.listen(engine, "after_cursor_execute", after_sql)
    event.listen(engine, "handle_error", sql_error)
    event.listen(engine, "begin", begin)
