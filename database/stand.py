"""Shared configuration for a freshly imported Beauty Studio database."""

import re
from sqlalchemy import select

from database.database import session_scope
from database.models import APPLICATION_EVENT_TYPE, STOCK_ID, Base, BusinessEvent, Organization


LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
LEGACY_DATABASE = "restoka_web_test"
STAND_ID = "application:beauty-studio-stand"


def is_clean_database(name):
    return bool(re.fullmatch(r"restoka_web_clean_[a-z0-9_]{1,36}", name or ""))


def is_local_database(url):
    return url.drivername == "postgresql+psycopg" and url.host in LOCAL_HOSTS and not url.query


def check_stand(factory, organization_id, mode, *, clean):
    """Bind the initialized stand to its first writable external mode."""
    if not clean:
        if mode == "smtp":
            raise ValueError("SMTP requires a freshly initialized Beauty Studio database")
        return
    with session_scope(factory) as session:
        if mode is not None:
            session.execute(select(Organization.id).where(Organization.id == organization_id).with_for_update())
        marker = session.get(BusinessEvent, (organization_id, STAND_ID))
        if marker is None or marker.type != APPLICATION_EVENT_TYPE:
            raise ValueError("Initialize the clean Beauty Studio database first")
        if mode is None:
            return
        previous = marker.details.get("mail_mode")
        if previous is not None:
            if previous != mode:
                raise ValueError("Use a new clean database to change external mode")
            return
        if mode == "smtp":
            for name in ("conversations", "purchase_orders", "approval_requests", "business_events"):
                table = Base.metadata.tables[name]
                query = select(table.c.id).where(table.c.organization_id == organization_id)
                if name == "business_events":
                    query = query.where(table.c.id.not_in((STAND_ID, STOCK_ID)))
                if session.scalar(query.limit(1)) is not None:
                    raise ValueError("SMTP requires a stand without prior application activity")
        marker.details = dict(marker.details, mail_mode=mode)
