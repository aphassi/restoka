"""Initialize an isolated synthetic Restoka database and generate local role credentials."""

import argparse
import json
import os
import re
import secrets
import shlex
import subprocess
from pathlib import Path

from psycopg import sql

from database.database import make_engine
from database.import_salon import counts, initialize_empty_schema, normalize, SOURCE
from database.neon import neon_tls, neon_url


STATE = Path.home() / ".local/share/restoka-neon"


def admin_connection(path):
    parts = shlex.split(path.read_text().strip())
    if len(parts) == 1:
        return neon_url(parts[0], admin=True)
    if len(parts) == 2 and parts[0] == "psql":
        return neon_url(parts[1], admin=True)
    raise ValueError("Expected a PostgreSQL URL or psql followed by a URL")


def save_private(path, value):
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(value + "\n")


def provision(admin, name, directory):
    db = "restoka_web_clean_" + name
    users = {kind: f"restoka_{name}_{kind}" for kind in ("web", "scheduler")}
    passwords = {kind: secrets.token_urlsafe(36) for kind in users}
    fixture = normalize(SOURCE)
    directory.mkdir(mode=0o700)
    connect_args = dict(neon_tls(), connect_timeout=10)
    admin_engine = make_engine(admin, isolation_level="AUTOCOMMIT", hide_parameters=True, connect_args=connect_args)
    try:
        with admin_engine.connect() as conn:
            conn.exec_driver_sql(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)).as_string())
    finally:
        admin_engine.dispose()
    engine = make_engine(admin.set(database=db), hide_parameters=True, connect_args=connect_args)
    try:
        with engine.begin() as conn:
            def execute(template, *args):
                conn.exec_driver_sql(sql.SQL(template).format(*args).as_string())

            db_id = sql.Identifier(db)
            execute("REVOKE ALL ON DATABASE {} FROM PUBLIC", db_id)
            execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
            initialize_empty_schema(conn, fixture)
            for kind, user in users.items():
                role = sql.Identifier(user)
                execute("CREATE ROLE {} LOGIN PASSWORD {} CONNECTION LIMIT 6",
                        role, sql.Literal(passwords[kind]))
                execute("GRANT CONNECT ON DATABASE {} TO {}", db_id, role)
                execute("GRANT USAGE ON SCHEMA public TO {}", role)
                execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}", role)
                execute("GRANT UPDATE (id) ON organizations, suppliers TO {}", role)
                execute("GRANT UPDATE ON organization_policies, supplier_offers TO {}", role)
                execute("GRANT INSERT, UPDATE ON purchase_orders, business_events, approval_requests, conversations TO {}", role)
                execute("GRANT INSERT ON messages TO {}", role)
                if kind == "scheduler":
                    execute("GRANT INSERT ON supplier_offers TO {}", role)
                    execute("GRANT INSERT, UPDATE ON appointments, suppliers TO {}", role)
                    execute("GRANT INSERT, UPDATE, DELETE ON inventory, consumption_rules TO {}", role)
                    execute("GRANT USAGE ON SEQUENCE consumption_rules_id_seq TO {}", role)
    finally:
        engine.dispose()
    for kind, user in users.items():
        url = admin.set(database=db, username=user, password=passwords[kind])
        save_private(directory / f"{kind}-url", url.render_as_string(hide_password=False))
    return counts(fixture)


def copy_secrets(directory):
    url = neon_url((directory / "web-url").read_text().strip())
    settings = {
        "RESTOKA_POSTGRES_PROVIDER": "neon",
        "RESTOKA_WEB_DATA_MODE": "backend",
        "RESTOKA_WEB_MODEL_MODE": "stub",
        "RESTOKA_WEB_DATABASE_URL": url.render_as_string(hide_password=False),
        "RESTOKA_MAIL_MODE": "simulated",
        "RESTOKA_LANGFUSE_ENABLED": "0",
        "RESTOKA_WEB_FETCH_TOKENIZER": "1",
        "RESTOKA_PROFILE": "1",
    }
    lines = "\n".join(f"{key} = {json.dumps(value)}" for key, value in settings.items()) + "\n"
    subprocess.run(["pbcopy"], input=lines, text=True, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "copy-secrets"))
    parser.add_argument("--name", default="neon_01")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9_]{1,30}", args.name):
        parser.error("Use a lowercase stand name containing only letters, digits and underscores")
    directory = STATE / args.name
    try:
        if args.action == "init":
            totals = provision(admin_connection(STATE / "admin-url"), args.name, directory)
            print("Synthetic dataset:", json.dumps(totals))
        else:
            copy_secrets(directory)
            print("Streamlit Secrets copied to clipboard.")
    except Exception as exc:
        # Driver exceptions may include SQL, endpoints or credentials.
        code = getattr(getattr(exc, "orig", exc), "sqlstate", None)
        code = code if isinstance(code, str) and re.fullmatch(r"[A-Z0-9]{5}", code) else "none"
        parser.exit(1, f"Neon operation failed ({type(exc).__name__}, SQLSTATE {code}).\n")


if __name__ == "__main__":
    main()
