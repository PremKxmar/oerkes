"""Test fixtures.

Integration and end-to-end tests run against real PostgreSQL:
  * TEST_PG_URL (e.g. postgresql://postgres:pw@localhost:5432/postgres) if set (CI, docker-compose), else
  * a local PostgreSQL 16 started with the pgserver wheel in .pgdata-test/.
Separate test databases are created and built with the Alembic migrations
(the migrations are under test too), never the developer's databases.
Bank APIs are called through the full FastAPI stack in-process.
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEST_DBS = {"bank_a": "BANK_A_DATABASE_URL", "bank_b": "BANK_B_DATABASE_URL", "bank_c": "BANK_C_DATABASE_URL",
            "bank_d": "BANK_D_DATABASE_URL", "merger_control": "MERGER_DATABASE_URL"}

# Test-only credentials: generated per run, never read from .env.
os.environ["MERGER_IGNORE_DOTENV"] = "1"
for k in ["BANK_A_API_KEY", "BANK_B_API_KEY", "BANK_C_API_KEY", "BANK_D_API_KEY", "BANK_A_ADMIN_KEY", "BANK_B_ADMIN_KEY",
          "BANK_C_ADMIN_KEY", "BANK_D_ADMIN_KEY", "INT_B_BILLPAY_CLIENT_SECRET", "INT_B_CARD_CLIENT_SECRET",
          "INT_D_BILLPAY_CLIENT_SECRET"]:
    os.environ[k] = "test-" + secrets.token_hex(8)
os.environ["LLM_PROVIDER"] = "none"
os.environ["CONTROL_API_KEY"] = ""
os.environ["ORCHESTRATOR"] = "local"
for b in ("A", "B", "C", "D"):
    os.environ[f"BANK_{b}_API_URL"] = f"http://127.0.0.1:81{ord(b) - 64:02d}/bank-{b.lower()}"


def _server_root() -> str:
    url = os.getenv("TEST_PG_URL")
    if url:
        return url.rsplit("/", 1)[0]
    import pgserver
    srv = pgserver.get_server(str(ROOT / ".pgdata-test"), cleanup_mode=None)
    return srv.get_uri().rsplit("/", 1)[0]


@pytest.fixture(scope="session", autouse=True)
def databases():
    import psycopg

    root = _server_root()
    with psycopg.connect(root + "/postgres", autocommit=True) as c:
        for name in TEST_DBS:
            db = f"test_{name}"
            c.execute(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='{db}' AND pid<>pg_backend_pid()")
            c.execute(f'DROP DATABASE IF EXISTS "{db}"')
            c.execute(f'CREATE DATABASE "{db}"')
    for name, env in TEST_DBS.items():
        os.environ[env] = f"{root}/test_{name}"
    from backend import config
    from backend.db import dispose_all
    config.reload()
    dispose_all()
    from banks.seed import PROFILES, seed_bank
    from scripts.setup_database import upgrade
    for bank, p in PROFILES.items():
        upgrade(f"bank_{p['family']}", os.environ[TEST_DBS[bank]])
        seed_bank(os.environ[TEST_DBS[bank]], bank)
    upgrade("control", os.environ["MERGER_DATABASE_URL"])
    from workflows import build
    build.APPROVAL_TASK = "HUMAN"
    build.main([])
    yield root
    dispose_all()


@pytest.fixture(autouse=True)
def inprocess_banks():
    from orchestration.inprocess import use_inprocess_banks
    use_inprocess_banks()
    yield


@pytest.fixture
def cfg():
    from backend.config import load_merger
    return load_merger("mrg-042")


@pytest.fixture
def store(cfg):
    from backend.store import Store
    return Store(cfg)


@pytest.fixture
def bank_apps():
    """Direct TestClients for the bank APIs, with their keys."""
    from fastapi.testclient import TestClient

    from banks.service import create_app
    a, b = TestClient(create_app("bank_a", "modern")), TestClient(create_app("bank_b", "legacy"))
    return {"a": a, "b": b, "ka": {"X-API-Key": os.environ["BANK_A_API_KEY"]}, "kb": {"X-API-Key": os.environ["BANK_B_API_KEY"]},
            "admin_a": {"X-Admin-Key": os.environ["BANK_A_ADMIN_KEY"]}}


@pytest.fixture
def fresh_banks(cfg):
    from banks.seed import seed_bank
    for bank in ("bank_a", "bank_b"):
        seed_bank(cfg.bank(bank).database_url, bank)
    yield


class FakeTask:
    """Stand-in for a Conductor Task."""

    def __init__(self, workflow_id="wf-test", **inputs):
        self.input_data = {"correlationId": "mrg-042", **inputs}
        self.workflow_instance_id = workflow_id
        self.task_id = "task-test"


@pytest.fixture
def task():
    return FakeTask
