"""Route the bank adapter's HTTP calls to in-process FastAPI apps (tests and the
offline demo). The requests still go through the full HTTP stack of the bank
service (routing, auth, validation, SQL), just without opening a socket.
Live runs use real uvicorn processes instead (scripts/run_stack.py)."""
from __future__ import annotations

from fastapi.testclient import TestClient

from backend.adapters import bank_client
from banks.seed import PROFILES
from banks.service import create_app

_APPS: dict[str, object] = {}


def _bank_for(base_url: str) -> str:
    for bank in PROFILES:
        if base_url.rstrip("/").endswith("/" + bank.replace("_", "-")):
            return bank
    raise ValueError(f"no in-process bank for {base_url}")


def factory(base_url: str, timeout: float):
    bank = _bank_for(base_url)
    if bank not in _APPS:
        _APPS[bank] = create_app(bank, PROFILES[bank]["family"])
    root = base_url.rstrip("/").rsplit("/", 1)[0]
    return TestClient(_APPS[bank], base_url=root, raise_server_exceptions=True)


def use_inprocess_banks():
    _APPS.clear()
    bank_client.set_http_factory(factory)


def use_network_banks():
    bank_client.set_http_factory(None)
