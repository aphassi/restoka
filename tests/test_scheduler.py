import os
import subprocess
import sys
from datetime import datetime, time, timedelta
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.schema import DropSchema
from streamlit.testing.v1 import AppTest

from database.database import make_engine, make_session_factory, session_scope
from database.models import APPLICATION_EVENT_TYPE, BusinessEvent
from harness.gateway import MockServices
from llm.runner import LLMRunner
from runtime.agent import AgentRuntime
from runtime.background_sandbox import BackgroundModel
from runtime.scheduler import SLOT_KIND, Scheduler
from tests.test_agent_runtime import ORG, runtime_db
from tests.test_web_backend import backend_mode
from tools.external import MockMessageChannel


def rows(factory):
    with session_scope(factory) as session:
        return session.scalars(select(BusinessEvent).where(BusinessEvent.organization_id == ORG)).all()


def slots(factory):
    return {(row.date.isoformat(), row.details["event_kind"]): row.details
            for row in rows(factory) if row.details.get("kind") == SLOT_KIND}


def cli_env():
    if not os.environ.get("RESTOKA_WEB_DATABASE_URL"):
        pytest.skip("Set RESTOKA_WEB_DATABASE_URL for the local web test DB")
    return dict(os.environ, RESTOKA_LANGFUSE_ENABLED="0")


def test_scheduler_process_runs_without_streamlit_and_restarts(backend_mode, monkeypatch):
    env = cli_env()
    # Use an already-due local slot even when this test runs close to midnight.
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    wakeup = now.replace(second=0, microsecond=0).time()
    command = [sys.executable, "-B", "-m", "runtime.scheduler", "--poll-seconds", "1",
               "--wakeup-at", wakeup.isoformat()]
    # Exercise the documented automatic schema allocation before starting the daemon.
    initialized_at = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(seconds=1)
    init = subprocess.run([*command, "--init-demo", "--at", initialized_at.isoformat()],
                          env=env, capture_output=True, text=True, timeout=20)
    assert init.returncode == 0, init.stderr
    schema = next(line.split("=", 1)[1] for line in init.stdout.splitlines()
                  if line.startswith("RESTOKA_SCHEDULER_SCHEMA="))
    command += ["--schema", schema]
    engine = make_engine(env["RESTOKA_WEB_DATABASE_URL"])
    factory = make_session_factory(engine.execution_options(schema_translate_map={None: schema}))
    try:
        with subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as daemon:
            try:
                deadline = monotonic() + 15
                while monotonic() < deadline:
                    current = slots(factory)
                    daily = [current.get((now.date().isoformat(), kind), {}).get("state")
                             for kind in ("time_tick", "scheduled_wakeup")]
                    if daily == ["finished", "finished"]:
                        break
                    sleep(.1)
                assert daily == ["finished", "finished"], current
            finally:
                daemon.terminate()
                daemon.wait(timeout=10)
        before = slots(factory)
        subprocess.run([*command, "--at", now.isoformat()], env=env, check=True, capture_output=True, timeout=20)
        assert slots(factory) == before
        review = [row for row in rows(factory) if row.type == "daily_review"
                  and row.details["request"]["report_date"] == (now.date() - timedelta(days=1)).isoformat()]
        assert len(review) == 1

        # Open the same schema with the documented viewer after stopping the daemon.
        monkeypatch.setenv("RESTOKA_SCHEDULER_SCHEMA", schema)
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "runtime/scheduler_web.py")).run()
        assert not app.exception and not app.error
        app.sidebar.button(key="restoka_nav_reviews").click().run()
        assert not app.exception and not app.error
        assert any("Остатки и дефицит" in item.value for item in app.markdown)
        app.sidebar.button(key="restoka_nav_activity").click().run()
        assert not app.exception and not app.error
        assert "Результат отправки ревью" in str(app)
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        engine.dispose()


def test_missed_slots_and_uncertain_review_are_durable(runtime_db):
    factory = make_session_factory(runtime_db)
    now = datetime.fromisoformat("2026-12-19T07:59:00+03:00")
    runner = LLMRunner(BackgroundModel(), model="scheduler-stub", model_version="test", token_counter=len)
    channel = MockMessageChannel("unknown")
    with AgentRuntime(runtime_db, runner=runner, services=MockServices(message_channel=channel)) as runtime:
        scheduler = Scheduler(factory, runtime, organization_id=ORG, clock=lambda: now)
        scheduler.poll()
        first = slots(factory)
        assert first["2026-12-19", "scheduled_wakeup"]["planned_at"] == "2026-12-19T05:00:00+00:00"
        assert first["2026-12-19", "scheduled_wakeup"]["state"] == "planned"
        assert first["2026-12-19", "time_tick"]["state"] == "uncertain"
        now = datetime.fromisoformat("2026-12-21T11:00:00+03:00")
        scheduler.poll()
        after = slots(factory)
        assert after["2026-12-19", "scheduled_wakeup"]["state"] == "missed"
        assert after["2026-12-20", "time_tick"]["state"] == "missed"
        assert after["2026-12-21", "scheduled_wakeup"]["state"] == "missed"
        caught_up = after["2026-12-21", "time_tick"]
        assert caught_up["state"] == "uncertain" and caught_up["report_date"] == "2026-12-20"
        assert caught_up["planned_at"] == "2026-12-20T21:00:00+00:00"
        assert caught_up["started_at"] == now.isoformat()
        assert caught_up["finished_at"] and caught_up["run_id"]
        scheduler.poll()
        assert slots(factory) == after
        assert channel.send_attempts == 2


def test_stranded_slot_is_never_submitted_again(runtime_db, monkeypatch):
    factory = make_session_factory(runtime_db)
    now = datetime.fromisoformat("2026-12-19T08:00:00+03:00")
    runner = LLMRunner(BackgroundModel(), model="scheduler-stub", model_version="test", token_counter=len)
    with AgentRuntime(runtime_db, runner=runner) as runtime:
        original = runtime.handle_trusted_event

        def interrupt(event):
            if event.kind == "scheduled_wakeup":
                raise RuntimeError("interrupted between claims")
            return original(event)

        monkeypatch.setattr(runtime, "handle_trusted_event", interrupt)
        Scheduler(factory, runtime, organization_id=ORG, clock=lambda: now).poll()
    with AgentRuntime(runtime_db, runner=runner) as restarted:
        Scheduler(factory, restarted, organization_id=ORG, clock=lambda: now).poll()
    assert slots(factory)["2026-12-19", "scheduled_wakeup"]["state"] == "started"
    assert not any(row.details.get("kind") == "scheduled_wakeup" for row in rows(factory))


def test_restart_recovers_finished_runtime_error_without_retry(runtime_db, monkeypatch):
    from llm.clients import ModelTimeoutError

    class TimedOutModel:
        calls = 0

        def complete(self, **kwargs):
            self.calls += 1
            raise ModelTimeoutError("simulated timeout")

    now = datetime.fromisoformat("2026-12-19T00:01:00+03:00")
    factory = make_session_factory(runtime_db)
    model = TimedOutModel()
    runner = LLMRunner(model, model="scheduler-stub", model_version="test", token_counter=len)

    def interrupted(*args, **kwargs):
        raise RuntimeError("interrupted after runtime recorded the outcome")

    with AgentRuntime(runtime_db, runner=runner) as runtime:
        scheduler = Scheduler(factory, runtime, organization_id=ORG, clock=lambda: now)
        monkeypatch.setattr(scheduler, "_outcome", interrupted)
        with pytest.raises(RuntimeError, match="after runtime"):
            scheduler.poll()
    assert slots(factory)["2026-12-19", "time_tick"]["state"] == "started"
    before = model.calls
    with AgentRuntime(runtime_db, runner=runner) as restarted:
        Scheduler(factory, restarted, organization_id=ORG, clock=lambda: now).poll()
    outcome = slots(factory)["2026-12-19", "time_tick"]
    assert outcome["state"] == "failed"
    assert outcome["technical_status"] == "timeout"
    assert model.calls == before > 0
