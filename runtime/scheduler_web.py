"""Read-only Streamlit viewer for an isolated scheduler demo schema."""

import os
from pathlib import Path
import re
import runpy

from sqlalchemy.engine import make_url

from database.database import make_engine


def validate_demo(url, schema):
    if (url.drivername != "postgresql+psycopg" or url.host not in ("localhost", "127.0.0.1", "::1")
            or url.database != "restoka_web_test" or url.query
            or not re.fullmatch(r"scheduler_demo_[0-9a-f]{32}", schema)):
        raise ValueError("Use local restoka_web_test with a scheduler_demo_<32 hex digits> schema")


def main():
    from web import backend

    schema = os.environ.get("RESTOKA_SCHEDULER_SCHEMA", "")
    url = make_url(os.environ.get("RESTOKA_WEB_DATABASE_URL", "postgresql+psycopg://localhost/restoka_web_test"))
    validate_demo(url, schema)

    def scoped_engine(*args, **kwargs):
        return make_engine(*args, **kwargs).execution_options(schema_translate_map={None: schema})

    backend.make_engine = scoped_engine
    os.environ.update(RESTOKA_WEB_DATA_MODE="backend", RESTOKA_WEB_MODEL_MODE="disabled")
    os.environ.pop("RESTOKA_WEB_SNAPSHOT_AT", None)
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "web/app.py"), run_name="__main__")


if __name__ == "__main__":
    main()
