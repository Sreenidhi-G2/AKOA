"""Integration fixtures: the REAL AKOA backend (auth on, MongoDB mocked, Prometheus faked) on a local port,
and the REAL akoa-mcp server (spawned over stdio). Only the language model is scripted.

Locations: $AKOA_BACKEND_DIR (default ../apis) and $AKOA_AGENT_MCP_DIR (default ../akoa-mcp).
Integration tests are skipped if either is missing; the unit tests still run.
"""
import os
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BACKEND = Path(os.environ.get("AKOA_BACKEND_DIR") or ROOT / "apis")
MCP_DIR = Path(os.environ.get("AKOA_AGENT_MCP_DIR") or ROOT / "akoa-mcp")
HAVE_BACKEND = (BACKEND / "app" / "main.py").exists()
HAVE_MCP = (MCP_DIR / "akoa_mcp" / "server.py").exists()

if HAVE_BACKEND:
    sys.path.insert(0, str(BACKEND))
    os.environ["AKOA_SERVICES"] = "backend,frontend,db-service"
    os.environ.pop("AKOA_EXECUTION_MODE", None)

ADMIN, ADMIN_PW = "admin@akoa.dev", "correct-horse-battery"
PW = "another-long-pass"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Running:
    def __init__(self, app, port):
        import uvicorn

        self.port = port
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 15
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture(scope="session")
def backend():
    if not (HAVE_BACKEND and HAVE_MCP):
        pytest.skip(f"needs the AKOA backend ({BACKEND}) and akoa-mcp ({MCP_DIR})")
    from mongomock_motor import AsyncMongoMockClient

    from app import passwords
    from app.accounts_config import AccountsConfig
    from app.config import load_settings
    from app.execution_config import ExecutionConfig
    from app.main import create_app
    from tests.test_recommendations_api import RecProm

    mp = pytest.MonkeyPatch()
    mp.setattr(passwords, "SCRYPT_N", 2**4)
    acc = AccountsConfig(mongo_url="mongodb://unused", mongo_db="t", jwt_secret="x" * 40, jwt_ttl_min=60,
                         admin_email=ADMIN, admin_password=ADMIN_PW, require_auth=True, secret_generated=False)
    ex = ExecutionConfig(mode="dry_run", verify_timeout_s=0.3, verify_poll_s=0.01, cooldown_min=0)
    app = create_app(load_settings(), RecProm(), accounts=acc, db=AsyncMongoMockClient()["t"], execution=ex)
    with Running(app, free_port()) as srv:
        yield srv
    mp.undo()


def _login(url, email, pw):
    r = httpx.post(f"{url}/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


@pytest.fixture(scope="session")
def tokens(backend):
    admin = _login(backend.url, ADMIN, ADMIN_PW)
    h = {"Authorization": f"Bearer {admin}"}
    for email, role in (("eng@akoa.dev", "engineer"), ("view@akoa.dev", "viewer")):
        r = httpx.post(f"{backend.url}/api/users", headers=h, json={"email": email, "name": role.title(), "role": role, "password": PW})
        assert r.status_code == 201, r.text
    return {"admin": admin, "eng": _login(backend.url, "eng@akoa.dev", PW), "view": _login(backend.url, "view@akoa.dev", PW)}
