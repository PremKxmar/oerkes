"""Create / upgrade every database with Alembic and load the synthetic seed data.

    python -m scripts.setup_database              # migrate + seed all four banks, migrate control plane
    python -m scripts.setup_database --no-seed    # migrations only

Databases come from BANK_A..D_DATABASE_URL and MERGER_DATABASE_URL (.env).
"""
from __future__ import annotations

import argparse
import os

from alembic import command
from alembic.config import Config

from banks.seed import PROFILES, seed_bank
from scripts.env import ROOT, load_env


def upgrade(section: str, url: str) -> None:
    cfg = Config(str(ROOT / "alembic.ini"), ini_section=section)
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.cmd_opts = argparse.Namespace(x=[f"url={url}"])
    command.upgrade(cfg, "head")


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-seed", action="store_true")
    args = ap.parse_args()
    for bank_id, p in PROFILES.items():
        url = os.getenv(f"{bank_id.upper()}_DATABASE_URL")
        if not url:
            print(f"skip {bank_id}: {bank_id.upper()}_DATABASE_URL not set")
            continue
        upgrade(f"bank_{p['family']}", url)
        msg = "migrated"
        if not args.no_seed:
            counts = seed_bank(url, bank_id)
            msg += f", seeded {counts}"
        print(f"{bank_id}: {msg}")
    url = os.getenv("MERGER_DATABASE_URL")
    if url:
        upgrade("control", url)
        print("merger_control: migrated")


if __name__ == "__main__":
    main()
