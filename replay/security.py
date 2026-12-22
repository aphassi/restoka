"""Database-side authorization for replay on the local test PostgreSQL only."""
from __future__ import annotations

import hmac
from urllib.parse import urlparse

from sqlalchemy import text

from database.database import make_engine


_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_CREATE = """
CREATE TABLE IF NOT EXISTS public.restoka_replay_safety_marker (
    id integer PRIMARY KEY CHECK (id = 1), marker text NOT NULL
)
"""


def _validate_settings(database_url: str | None, token: str | None) -> tuple[str, str]:
    if not database_url or not token or len(token) < 32:
        raise RuntimeError("Set an explicit replay database URL and a marker token of at least 32 characters")
    parsed = urlparse(database_url.replace("postgresql+psycopg://", "postgresql://", 1))
    if parsed.hostname not in _LOOPBACK:
        raise RuntimeError("Replay is restricted to an explicitly authorized loopback PostgreSQL instance")
    return database_url, token


def authorize_replay_database(database_url: str | None, token: str | None) -> None:
    database_url, token = _validate_settings(database_url, token)
    engine = make_engine(database_url, connect_args={"connect_timeout": 5})
    try:
        with engine.begin() as connection:
            connection.execute(text(_CREATE))
            connection.execute(text("""
                INSERT INTO public.restoka_replay_safety_marker (id, marker) VALUES (1, :marker)
                ON CONFLICT (id) DO UPDATE SET marker = EXCLUDED.marker
            """), {"marker": token})
    finally:
        engine.dispose()


def validate_replay_database(database_url: str | None, token: str | None) -> str:
    database_url, token = _validate_settings(database_url, token)
    engine = make_engine(database_url, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            marker = connection.scalar(text(
                "SELECT marker FROM public.restoka_replay_safety_marker WHERE id = 1"))
    except Exception as error:
        raise RuntimeError("Replay database is not explicitly authorized") from error
    finally:
        engine.dispose()
    if not isinstance(marker, str) or not hmac.compare_digest(marker, token):
        raise RuntimeError("Replay database authorization marker does not match")
    return database_url
