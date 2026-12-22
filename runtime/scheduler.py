"""Poll PostgreSQL for daily Restoka slots and hand them to AgentRuntime."""

import argparse
from contextlib import ExitStack
import logging
import os
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from time import monotonic, sleep
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema

from database.database import make_engine, make_session_factory, session_scope
from database.models import APPLICATION_EVENT_TYPE, Base, BusinessEvent, Organization
from database.neon import neon_tls, neon_url
from database.stand import check_stand, is_clean_database, is_local_database
from harness.contracts import ScenarioEvent
from runtime.agent import AgentRuntime, EventResult, ExecutionUnresolved, RequestConflict, RuntimeIdentity, clock_event_id
from runtime.background_sandbox import BackgroundModel
from runtime.mail import configured_mail
from runtime.mail_extraction import configured_extraction_client
from runtime.model import DEFAULT_MODE, configured_runner


LOG = logging.getLogger(__name__)
SLOT_KIND = "scheduler_slot"


def _now():
    return datetime.now(UTC)


def _status(result):
    if result.operation_outcome == "unknown":
        return "uncertain"
    return "finished" if result.result.technical_status == "completed" else "failed"


class Scheduler:
    def __init__(self, factory, runtime, *, organization_id, review_at=time(0), wakeup_at=time(8), clock=_now):
        self.factory = factory
        self.runtime = runtime
        self.org = organization_id
        self.clock = clock
        self.schedule = {"time_tick": review_at, "scheduled_wakeup": wakeup_at}

    def _slots(self):
        return select(BusinessEvent).where(
            BusinessEvent.organization_id == self.org, BusinessEvent.type == APPLICATION_EVENT_TYPE,
            BusinessEvent.details["kind"].as_string() == SLOT_KIND,
        )

    def _lock_org(self, session):
        zone = session.scalar(select(Organization.timezone).where(Organization.id == self.org).with_for_update())
        if zone is None:
            raise ValueError("Scheduler organization does not exist")
        return ZoneInfo(zone)

    def poll(self):
        now = self.clock()
        with session_scope(self.factory) as session:
            zone = self._lock_org(session)
            today = now.astimezone(zone).date()
            last = session.scalar(self._slots().with_only_columns(func.max(BusinessEvent.date)))
            day = last + timedelta(days=1) if last else today
            # Bound a transaction after a long downtime. Subsequent polls continue the backlog.
            through = min(today, day + timedelta(days=30))
            while day <= through:
                for kind, at in self.schedule.items():
                    target = day - timedelta(days=1) if kind == "time_tick" else day
                    key = "schedule:" + sha256(f"{self.org}\0{kind}\0{target}".encode()).hexdigest()
                    scheduled = datetime.combine(day, at, zone).astimezone(UTC)
                    session.add(BusinessEvent(
                        organization_id=self.org, id=key, type=APPLICATION_EVENT_TYPE, date=day,
                        details={"kind": SLOT_KIND, "event_kind": kind, "state": "planned",
                                 "planned_at": scheduled.isoformat(), "timezone": zone.key,
                                 "report_date": target.isoformat() if kind == "time_tick" else None,
                                 "runtime_event_id": clock_event_id(kind, target)},
                    ))
                day += timedelta(days=1)
            session.flush()
            ids = [row.id for row in session.scalars(self._slots().where(
                BusinessEvent.details["state"].as_string().in_(("planned", "started")),
            ).order_by(BusinessEvent.details["planned_at"].as_string()))]
        for key in ids:
            self._dispatch(key)

    def _dispatch(self, key):
        now = self.clock()
        with session_scope(self.factory) as session:
            self._lock_org(session)
            row = session.get(BusinessEvent, (self.org, key))
            details = row.details
            if details["state"] not in ("planned", "started"):
                return
            planned = datetime.fromisoformat(details["planned_at"])
            if now < planned:
                return
            recorded = session.get(BusinessEvent, (self.org, details["runtime_event_id"]))
            if recorded is not None:
                execution = recorded.details.get("execution")
                if execution is not None:
                    result = EventResult.model_validate(execution)
                    row.details = self._outcome(details, result, observed_at=now,
                                                started_at=recorded.details["occurred_at"],
                                                finished_at=recorded.details.get("finished_at"))
                elif details["state"] == "planned":
                    row.details = dict(details, state="started", started_at=recorded.details["occurred_at"])
                return
            if details["state"] == "started":
                # A crash can happen between the slot claim and the runtime claim.
                # Preserve the claim until an operator can reconcile it.
                return
            kind = details["event_kind"]
            same_day = now.astimezone(ZoneInfo(details["timezone"])).date() == row.date
            eligible = now - planned < timedelta(hours=24 if kind == "time_tick" else 2)
            if not eligible or (kind == "scheduled_wakeup" and not same_day):
                row.details = dict(details, state="missed", observed_at=now.isoformat())
                return
            row.details = dict(details, state="started", started_at=now.isoformat())

        event = ScenarioEvent(event_id=key, kind=kind, at=now, occurred_at=planned,
                              input={"report_date": details["report_date"]} if kind == "time_tick" else {})
        try:
            result = self.runtime.handle_trusted_event(event)
        except (ExecutionUnresolved, RequestConflict) as exc:
            LOG.warning("Slot %s requires reconciliation", key)
            self._note_unresolved(key, "runtime_conflict" if isinstance(exc, RequestConflict) else "runtime_unresolved")
            return
        except Exception:
            # Even a connection failure may have happened after a durable commit.
            LOG.exception("Slot %s ended without confirmed execution", key)
            self._note_unresolved(key, "dispatch_failed")
            return

        with session_scope(self.factory) as session:
            self._lock_org(session)
            row = session.get(BusinessEvent, (self.org, key))
            if row.details["state"] == "started":
                recorded = session.get(BusinessEvent, (self.org, result.event_id))
                row.details = self._outcome(
                    row.details, result, observed_at=self.clock(),
                    started_at=recorded.details["occurred_at"],
                    finished_at=recorded.details.get("finished_at"),
                )

    def _note_unresolved(self, key, reason):
        with session_scope(self.factory) as session:
            self._lock_org(session)
            row = session.get(BusinessEvent, (self.org, key))
            if row.details["state"] == "started":
                row.details = dict(row.details, dispatch_error=reason, observed_at=self.clock().isoformat())

    @staticmethod
    def _outcome(details, result, *, observed_at, started_at, finished_at):
        return dict(details, state=_status(result), observed_at=observed_at.isoformat(),
                    started_at=started_at, finished_at=finished_at,
                    run_id=result.run_id, technical_status=result.result.technical_status,
                    operation_outcome=result.operation_outcome)


def _stub_counter(*, mail):
    if mail:
        from web.local_model import stub_token_counter
        return stub_token_counter()
    return _utf8_size


def _utf8_size(value):
    return len(value.encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--organization", default="beauty-studio-test")
    parser.add_argument("--review-at", type=time.fromisoformat, default=time(0))
    parser.add_argument("--wakeup-at", type=time.fromisoformat, default=time(8))
    parser.add_argument("--poll-seconds", type=int, default=30)
    parser.add_argument("--mail-poll-seconds", type=int, default=60)
    parser.add_argument("--at", type=datetime.fromisoformat, help="Poll once at an explicit time with offset")
    parser.add_argument("--schema", help="Isolated scheduler_demo_<hex> schema for the local web test DB")
    parser.add_argument("--init-demo", action="store_true", help="Initialize a new isolated schema with synthetic data")
    args = parser.parse_args()
    if min(args.poll_seconds, args.mail_poll_seconds) < 1 or any(at.tzinfo for at in (args.review_at, args.wakeup_at)):
        parser.error("Use positive polling intervals and local schedule times without offsets")
    schema = args.schema
    if args.init_demo and not schema:
        schema = "scheduler_demo_" + uuid4().hex
    if args.at is not None and (args.at.tzinfo is None or not schema):
        parser.error("--at requires an offset and an isolated --schema")
    database_url = os.environ.get("RESTOKA_WEB_DATABASE_URL")
    if not database_url:
        parser.error("Set RESTOKA_WEB_DATABASE_URL")
    provider = os.getenv("RESTOKA_POSTGRES_PROVIDER", "default")
    if provider not in ("default", "neon"):
        parser.error("Set RESTOKA_POSTGRES_PROVIDER to default or neon")
    neon = provider == "neon"
    if neon and (schema or os.getenv("RESTOKA_WEB_REMOTE_POSTGRES") == "1"):
        parser.error("Neon cannot be combined with a local sandbox or ngrok")
    try:
        url = neon_url(database_url) if neon else make_url(database_url)
    except ValueError:
        parser.error("Invalid PostgreSQL connection configuration")
    model_mode = os.getenv("RESTOKA_WEB_MODEL_MODE", DEFAULT_MODE)
    if schema and model_mode != "stub":
        parser.error("Isolated scheduler demos require the stub model")
    clean = (neon or is_local_database(url)) and is_clean_database(url.database)
    if schema:
        from runtime.scheduler_web import validate_demo
        try:
            validate_demo(url, schema)
        except ValueError as exc:
            parser.error(str(exc))
    if args.init_demo and args.organization != "beauty-studio-test":
        parser.error("The web demo reads beauty-studio-test")

    sync_interval = None
    if os.getenv("RESTOKA_SALON_SYNC") == "1":
        if args.organization != "beauty-studio-test" or args.at:
            parser.error("Salon synchronization requires the Beauty Studio scheduler loop")
        try:
            sync_interval = int(os.getenv("RESTOKA_SALON_SYNC_SECONDS", "60"))
            if sync_interval < 1:
                raise ValueError
        except ValueError:
            parser.error("RESTOKA_SALON_SYNC_SECONDS must be a positive integer")
    logging.basicConfig(level=logging.INFO)
    if schema:
        os.environ["RESTOKA_LANGFUSE_ENABLED"] = "0"
    connect_args = {"connect_timeout": 5, "options": "-c statement_timeout=5000 -c lock_timeout=3000"}
    if neon:
        connect_args.update(neon_tls())
    engine = make_engine(url, connect_args=connect_args, hide_parameters=neon)
    scoped = engine.execution_options(schema_translate_map={None: schema}) if schema else engine
    factory = make_session_factory(scoped)
    try:
        if args.init_demo:
            with scoped.begin() as conn:
                conn.execute(CreateSchema(schema))
                Base.metadata.create_all(conn)
                conn.execute(Organization.__table__.insert().values(id=args.organization, timezone="Europe/Moscow"))
            print(f"RESTOKA_SCHEDULER_SCHEMA={schema}", flush=True)
        mail = configured_mail(factory, args.organization, allow_live=clean and not schema)
        with ExitStack() as resources:
            runner = configured_runner(model_mode, resources, stub_client=BackgroundModel,
                                       stub_token_counter=lambda: _stub_counter(mail=mail is not None),
                                       stub_name="local-background")
            if mail is not None and model_mode == "deepseek" and os.getenv("RESTOKA_MAIL_LLM_EXTRACT") == "1":
                mail.extraction_client = configured_extraction_client(runner.client)
                mail.extraction_model = os.getenv("RESTOKA_MAIL_LLM_MODEL") or runner.model
                mail.reprocess_id = os.getenv("RESTOKA_MAIL_REPROCESS_ID")
                mail.retry_id = os.getenv("RESTOKA_MAIL_RETRY_ID")
                resources.callback(mail.extraction_client.sdk.close)
            check_stand(factory, args.organization, "smtp" if mail else "simulated", clean=clean)
            runtime = resources.enter_context(AgentRuntime(
                scoped, runner=runner, services=mail.services() if mail else None,
                identity=RuntimeIdentity(organization_id=args.organization),
            ))
            scheduler = Scheduler(factory, runtime, organization_id=args.organization,
                                  review_at=args.review_at, wakeup_at=args.wakeup_at,
                                  clock=(lambda: args.at) if args.at else _now)
            if args.at:
                scheduler.poll()
                return
            sync = None
            if sync_interval is not None:
                from runtime.salon_source import GitHubSource
                from runtime.salon_sync import SalonSync

                sync = SalonSync(factory, runtime, GitHubSource(os.getenv("RESTOKA_SALON_GITHUB_TOKEN")),
                                 os.getenv("RESTOKA_SALON_BASE_COMMIT", ""))
            run_loop(scheduler, args.poll_seconds, mail, args.mail_poll_seconds, sync, sync_interval)
    except KeyboardInterrupt:
        pass
    finally:
        engine.dispose()


def run_loop(scheduler, poll_seconds, mail, mail_poll_seconds, sync=None, sync_interval=None):
    next_schedule = next_mail = next_sync = monotonic()
    while True:
        if monotonic() >= next_schedule:
            try:
                scheduler.poll()
            except Exception:
                LOG.exception("Scheduler poll failed")
            next_schedule = monotonic() + poll_seconds
        if mail and monotonic() >= next_mail:
            try:
                mail.poll_once(scheduler.factory, scheduler.runtime)
            except Exception:
                LOG.exception("Mail poll failed")
            next_mail = monotonic() + mail_poll_seconds
        if sync and monotonic() >= next_sync:
            try:
                sync.poll()
            except Exception as exc:
                LOG.warning("Salon sync poll failed (%s)", type(exc).__name__)
            next_sync = monotonic() + sync_interval
        next_poll = min(next_schedule, next_mail if mail else next_schedule,
                        next_sync if sync else next_schedule)
        sleep(max(0, next_poll - monotonic()))


if __name__ == "__main__":
    main()
