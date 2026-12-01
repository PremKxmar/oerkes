"""Run one mock bank as its own process.

    python -m banks.run bank_a --port 8101
    python -m banks.run bank_b --port 8102

Reads <BANK>_DATABASE_URL, <BANK>_API_KEY and <BANK>_ADMIN_KEY from the
environment or .env. Each bank is independently reachable on its own port,
backed by its own database.
"""
import argparse

import uvicorn

from banks.seed import PROFILES
from banks.service import create_app
from scripts.env import load_env

DEFAULT_PORTS = {"bank_a": 8101, "bank_b": 8102, "bank_c": 8103, "bank_d": 8104}


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("bank", choices=sorted(PROFILES))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int)
    args = ap.parse_args()
    app = create_app(args.bank, PROFILES[args.bank]["family"])
    uvicorn.run(app, host=args.host, port=args.port or DEFAULT_PORTS[args.bank], log_level="warning")


if __name__ == "__main__":
    main()
