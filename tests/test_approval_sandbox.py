import os
import socket
import subprocess
import sys

import pytest
from sqlalchemy.orm import sessionmaker

from web.backend import PostgresService
from web.services import DemoService, RestokaService


def test_both_services_declare_their_mode():
    assert DemoService({}).is_demo is True
    assert PostgresService(sessionmaker()).is_demo is False

    class ServiceWithoutMode(RestokaService):
        pass

    with pytest.raises(TypeError, match="is_demo"):
        ServiceWithoutMode()


def test_sandbox_rejects_an_occupied_port_before_opening_postgres():
    # A valid-looking URL points at an unused database port. Port preflight
    # must report the HTTP collision before any PostgreSQL access.
    env = dict(os.environ, RESTOKA_WEB_DATABASE_URL="postgresql+psycopg://localhost:1/restoka_web_test")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        result = subprocess.run(
            [sys.executable, "-m", "tests.approval_sandbox", "--port", str(port)],
            capture_output=True, text=True, env=env, timeout=15,
        )

    assert result.returncode == 2, result.stderr
    assert f"Port {port} is unavailable on 127.0.0.1" in result.stderr
    assert "Temporary PostgreSQL schema" not in result.stdout
