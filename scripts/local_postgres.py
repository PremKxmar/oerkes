"""Start a local PostgreSQL 16 without Docker (pgserver wheel) and create the
POC databases. With Docker, use docker-compose.yml instead.

    python -m scripts.local_postgres start      # start (or reuse) and print the URLs
    python -m scripts.local_postgres stop

Databases: bank_a, bank_b, bank_c, bank_d (one per mock bank) and
merger_control (orchestration, migration, approvals, reconciliation, audit).
`start` also writes the *_DATABASE_URL entries into .env.
"""
from __future__ import annotations

import sys
from pathlib import Path

from scripts.env import ROOT, set_env_values

DATABASES = ["bank_a", "bank_b", "bank_c", "bank_d", "merger_control"]
ENV_KEYS = {"bank_a": "BANK_A_DATABASE_URL", "bank_b": "BANK_B_DATABASE_URL", "bank_c": "BANK_C_DATABASE_URL",
            "bank_d": "BANK_D_DATABASE_URL", "merger_control": "MERGER_DATABASE_URL"}


def start(data_dir: Path = ROOT / ".pgdata", databases=DATABASES) -> dict[str, str]:
    import pgserver
    import psycopg

    srv = pgserver.get_server(str(data_dir), cleanup_mode=None)
    base = srv.get_uri()
    with psycopg.connect(base, autocommit=True) as conn:
        existing = {r[0] for r in conn.execute("SELECT datname FROM pg_database")}
        for db in databases:
            if db not in existing:
                conn.execute(f'CREATE DATABASE "{db}"')
    root = base.rsplit("/", 1)[0]
    return {db: f"{root}/{db}" for db in databases}


def stop(data_dir: Path = ROOT / ".pgdata"):
    import pgserver
    srv = pgserver.get_server(str(data_dir), cleanup_mode=None)
    srv.cleanup()


def main(argv):
    cmd = argv[0] if argv else "start"
    if cmd == "stop":
        stop()
        print("stopped")
        return
    urls = start()
    set_env_values({ENV_KEYS[db]: url for db, url in urls.items()})
    for db, url in urls.items():
        print(f"{ENV_KEYS[db]}={url}")
    print("Written to .env")


if __name__ == "__main__":
    main(sys.argv[1:])
