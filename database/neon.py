"""Connection policy for Restoka databases on the Neon Oregon endpoint."""

import re

import certifi
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


# Use direct Neon connections with the existing SQLAlchemy pool.
_HOST = re.compile(r"ep-[a-z0-9-]+(?:\.c-[a-z0-9-]+)?\.us-west-2\.aws\.neon\.tech")


def neon_url(value, *, admin=False):
    from database.stand import is_clean_database

    try:
        url = make_url(value)
    except ArgumentError:
        raise ValueError("Invalid Neon connection URL") from None
    host = url.host or ""
    if admin:
        host = host.replace("-pooler.", ".", 1)
    if (url.drivername not in ("postgresql", "postgresql+psycopg", "postgres")
            or not _HOST.fullmatch(host) or host.split(".")[0].endswith("-pooler")
            or url.port not in (None, 5432) or not url.username or not url.password
            or not url.database or (not admin and (url.query or not is_clean_database(url.database)))):
        raise ValueError("Expected a direct Neon Oregon connection and a dedicated Restoka database")
    return url.set(drivername="postgresql+psycopg", host=host, port=5432, query={})


def neon_tls():
    return dict(sslmode="verify-full", sslrootcert=certifi.where(),
                channel_binding="require", gssencmode="disable")
