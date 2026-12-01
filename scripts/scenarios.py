"""Demo / test scenarios. Each one reseeds both banks' databases, clears this
merger's control-plane rows, and injects controlled faults through the banks'
admin APIs (the same faults a real cutover hits).

    python -m scripts.scenarios mrg-042 demo

Scenarios
  happy       everything works first time (the date-of-birth mapping is pre-approved)
  demo        the deck's wave-2 story: bill-pay onboarding returns 401 (credential
              expired), customer load fails on DD/MM/YYYY dates (mapping needs
              approval), and the acquirer silently drops 12 bill-pay transactions
  exceptions  demo + 3 corrupted e-mails (safe auto-fix) + one Bank B account with an
              unmapped currency code (cannot migrate -> exception queue)
  rollback    demo, but the partner token service is down: self-healing cannot
              recover bill-pay, traffic falls back, and the wave is rolled back
  transient   the acquirer's ingest endpoint returns 503 several times (Conductor
              task retries, then POC 5 TRANSIENT retry)
  unsafe      adds a dependency from Bank B's syslog collector onto the core, making a
              normally automatic platform replacement core-linked (architecture review)
"""
from __future__ import annotations

import sys

from sqlalchemy import func, select, update

from backend.adapters.bank_client import client_for
from backend.config import load_merger
from backend.db import session_scope
from backend.store import Store, ensure_schema
from banks import models as bm
from banks.seed import PROFILES, seed_bank

SCENARIOS = ["happy", "demo", "exceptions", "rollback", "transient", "unsafe"]


def _billpay_integration(cfg) -> str:
    return next(k for k in cfg.self_heal.secret_refs if "BILLPAY" in k)


def prepare(merger_id: str, scenario: str = "demo") -> list[str]:
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario}; choose from {SCENARIOS}")
    cfg = load_merger(merger_id)
    notes = []
    for bank_id in (cfg.acquirer, cfg.target):
        url = cfg.bank(bank_id).database_url
        counts = seed_bank(url, cfg.bank(bank_id).seed_profile)
        notes.append(f"seeded {bank_id}: {counts}")
    ensure_schema(cfg.control_plane.database_url)
    store = Store(cfg)
    store.reset()
    store.ensure_merger()
    acq = client_for(cfg, cfg.acquirer)
    billpay = _billpay_integration(cfg)

    if scenario in ("happy", "transient", "unsafe"):
        for entity, field in [(e, f["target"]) for e, c in cfg.mappings["entities"].items() for f in c.get("fields", [])
                              if f.get("activation") == "requires_approval"]:
            store.set_mapping_status(entity, field, "ACTIVE", approved_by=cfg.group_members("data-governance")[0],
                                     approval_id="pre-approved-in-scenario-setup")
            notes.append(f"mapping {entity}.{field} pre-approved (scenario setup)")
    if scenario in ("demo", "exceptions", "rollback"):
        acq.add_fault("credential_expired", billpay)
        acq.add_fault("drop_records", "transactions", params={"field": "channel", "value": "BILL_PAY", "count": 12})
        notes.append(f"{billpay} credential expired; 12 BILL_PAY transactions will be dropped by {cfg.acquirer}")
    if scenario == "rollback":
        acq.add_fault("token_service_down", billpay)
        notes.append("partner token service down")
    if scenario == "exceptions":
        acq.add_fault("corrupt_field", "customers", params={"field": "email", "count": 3})
        url = cfg.bank(cfg.target).database_url
        with session_scope(url) as s:      # a loan has no child records, so the defect stays contained
            loan = s.scalar(select(bm.LoanBook.loan_no).order_by(bm.LoanBook.loan_no.desc()).limit(1))
            s.execute(update(bm.LoanBook).where(bm.LoanBook.loan_no == loan).values(prod_cd="BAL"))
        notes.append(f"3 customer e-mails will be corrupted on load; {cfg.target} loan {loan} has product code BAL, "
                     "which has no mapping (cannot be migrated)")
    if scenario == "transient":
        acq.add_fault("unavailable", "migrate", remaining=4)
        notes.append(f"{cfg.acquirer} ingest returns 503 four times")
    if scenario == "unsafe":
        url = cfg.bank(cfg.target).database_url
        prefix = PROFILES[cfg.bank(cfg.target).seed_profile]["prefix"]
        with session_scope(url) as s:
            s.add(bm.SystemDependency(app_id=f"{prefix}-SYSLOG", depends_on_app_id=f"{prefix}-CORE",
                                      dependency_type="data_feed", is_critical=True))
        notes.append(f"{prefix}-SYSLOG now receives the core's audit feed (core-linked)")
    return notes


def row_counts(url: str, family: str) -> dict:
    models = list(bm.MODERN_ENTITIES.values()) if family == "modern" else list(bm.LEGACY_RESOURCES.values())
    with session_scope(url) as s:
        return {m.__tablename__: s.scalar(select(func.count()).select_from(m)) for m in models}


if __name__ == "__main__":
    from scripts.env import load_env
    load_env()
    for line in prepare(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "demo"):
        print(line)
