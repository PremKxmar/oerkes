"""End-to-end scenarios: the twelve workflow JSON definitions executed by the
local executor, real workers, bank APIs over PostgreSQL, control-plane DB.

Scenario numbers follow the review brief (1-8); extra tests cover
failure_to_event, duplicate events, LLM routing/diagnosis, edit-and-approve,
approval timeout/escalation and genuine pausing on a pending approval.
"""
import os
import threading
import time
from collections import Counter

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from backend import config as config_mod
from backend.config import load_merger
from backend.db import session_scope
from backend.store import Store
from banks import models as bm
from orchestration.runtime import DatabaseApprover, Decision, ScriptedApprover, make_conductor, merger_event
from scripts.scenarios import prepare, row_counts

pytestmark = pytest.mark.e2e
TWELVE = {"poc1_orchestrator", "poc1_execute_plan", "shared_governance", "verify_and_repair", "poc2_stack_assessment",
          "poc2_assess_capability", "poc5_self_heal", "poc6_reconcile", "poc6_compare_batch", "migrate_integration",
          "rollback_wave", "failure_to_event"}


def run_merger(merger="mrg-042", scenario="demo", policy=None, event=None):
    prepare(merger, scenario)
    approver = ScriptedApprover(policy or {})
    c = make_conductor(approver)
    run = c.run("poc1_orchestrator", event or merger_event(merger), merger)
    return c, run, Store(load_merger(merger)), approver


def tagged_rows(cfg, source="bank_b"):
    with session_scope(cfg.bank(cfg.acquirer).database_url) as s:
        return {name: s.scalar(select(func.count()).select_from(m).where(m.source_system == source))
                for name, m in bm.MODERN_ENTITIES.items()}


@pytest.fixture
def llm_stub(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "stub")
    config_mod.reload()
    yield
    monkeypatch.setenv("LLM_PROVIDER", "none")
    config_mod.reload()


# ------------------------------------------------------------------ Scenario 1: assessment

def test_scenario_1_assessment_and_plan_as_independent_workflows():
    prepare("mrg-042", "happy")
    c = make_conductor(ScriptedApprover())
    assess = c.run("poc2_stack_assessment", {"eventType": "STACK_ASSESSMENT_REQUEST", "correlationId": "mrg-042", "context": {},
                                             "payload": {"acquirer": "bank_a", "acquired": "bank_b"}})
    assert assess.status == "COMPLETED" and assess.output["status"] == "PLAN_READY"
    store = Store(load_merger("mrg-042"))
    rec = {a["system_id"]: a for a in store.assessments()}
    assert len(rec) == 26 and rec["A-CORE"]["recommendation"] == "KEEP" and rec["A-CORE"]["mandatory_rule_id"] == "R-001"
    assert rec["B-CORE"]["recommendation"] == "MIGRATE" and rec["B-CORE"]["risk_level"] == "HIGH"
    assert rec["B-LOS"]["decided_by"].startswith("AGENT") and rec["B-LOS"]["agent_trace"][-1] == "policy_guard"
    assert rec["B-OLB"]["capability"] == "online_banking"            # tagged by keyword; inventory had none
    plan = store.plan()
    wave_of = {i["system_id"]: w["wave_number"] for w in plan["waves"] for i in w["items"]}
    assert wave_of["B-LOS"] > wave_of["B-CORE"] and plan["architecture_review"]["status"] == "APPROVED"
    assert {r["system_id"] for r in plan["retained"]} == {"B-AML", "B-FEDLINE", "B-WIRE"}
    gov = c.run("shared_governance", {"eventType": "GOVERNANCE_REVIEW", "correlationId": "mrg-042", "context": {},
                                      "payload": {"planId": plan["plan_id"]}})
    assert gov.output["status"] == "APPROVED" and gov.output["recommendedAction"]["approvedBy"] == "prem.owner"
    approvals = {a["subject_type"]: a for a in store.approvals()}
    assert approvals["ARCHITECTURE_REVIEW"]["decided_by"] == "alice.architect" and approvals["PLAN"]["channel"] == "LOCAL_SIMULATED"
    assert all(e["engine"] == "LOCAL_EXECUTOR" for e in store.executions())


# ------------------------------------------------------------------ Scenario 2: successful migration

def test_scenario_2_successful_migration_moves_every_record(cfg):
    c, run, store, _ = run_merger(scenario="happy")
    assert run.output["status"] == "COMPLETED"
    src = row_counts(cfg.bank("bank_b").database_url, "legacy")
    assert tagged_rows(cfg) == {"customers": src["clients"], "accounts": src["deposit_accounts"], "loans": src["loan_book"],
                                "transactions": src["txn_journal"]}
    assert {i["status"] for i in store.items()} == {"MIGRATED"} and [r["status"] for r in store.recon_runs()] == ["MATCHED", "MATCHED"]
    assert all(w["status"] == "CLOSED" for w in store.plan()["waves"])
    names = Counter(r.workflowName for r in c.executions)
    assert names["migrate_integration"] == 11 and len(c.executions) == 40


# ------------------------------------------------------------------ Scenarios 3 + 4: 401 and missing transactions (deck demo)

def test_scenarios_3_and_4_self_healing_and_reconciliation(cfg):
    c, run, store, _ = run_merger(scenario="demo")
    assert run.output["status"] == "COMPLETED"
    heals = {h["error_code"]: h for h in store.heals()}
    assert heals["CREDENTIAL_EXPIRED"]["action"] == "REFRESH_CREDENTIAL" and heals["CREDENTIAL_EXPIRED"]["outcome"] == "RECOVERED"
    assert heals["FIELD_FORMAT"]["outcome"] == "RECOVERED" and heals["MISSING_RECORDS"]["outcome"] == "RECOVERED"
    with session_scope(cfg.bank("bank_a").database_url) as s:
        assert s.scalar(select(func.count()).select_from(bm.ApiCredential).where(bm.ApiCredential.integration_id == "INT-B-BILLPAY")) == 1
    runs = store.recon_runs()
    assert [r["status"] for r in runs][:2] == ["NEEDS_REPAIR", "MATCHED"]
    gaps = [d for d in store.discrepancies() if d["classification"] == "SYNC_GAP"]
    assert len(gaps) == 12 and all(d["status"] == "FIXED" for d in gaps)
    assert "channel=BILL_PAY" in gaps[0]["explanation"] and "B-BILLPAY CREDENTIAL_EXPIRED" in gaps[0]["explanation"]
    mapping = next(m for m in store.mappings() if m["target_field"] == "date_of_birth")
    assert mapping["status"] == "ACTIVE" and mapping["approved_by"] == "dana.data"
    src = row_counts(cfg.bank("bank_b").database_url, "legacy")
    assert tagged_rows(cfg)["transactions"] == src["txn_journal"]
    assert len(store.executions()) == len(c.executions) == 50 and {r.workflowName for r in c.executions} <= TWELVE


def test_scenario_4b_nightly_reconciliation_event_after_go_live(cfg):
    run_merger(scenario="happy")
    with session_scope(cfg.bank("bank_a").database_url) as s:     # a sync after go-live silently lost 5 rows
        ids = s.scalars(select(bm.Transaction.transaction_id).where(bm.Transaction.source_system == "bank_b").limit(5)).all()
        s.execute(bm.Transaction.__table__.delete().where(bm.Transaction.transaction_id.in_(ids)))
    c = make_conductor(ScriptedApprover())
    run = c.run("poc1_orchestrator", merger_event("mrg-042", "RECON_SCHEDULE", {"entities": ["transactions"], "sourceBank": "bank_b",
                                                                                 "targetBank": "bank_a", "waveNumber": 2}), "mrg-042")
    assert run.output["status"] == "MATCHED" and "Repair 1: RECOVERED" in " ".join(run.output["evidence"])
    assert tagged_rows(cfg)["transactions"] == 600


# ------------------------------------------------------------------ Scenario 5: unsafe migration stays blocked

def test_scenario_5_core_linked_change_without_architecture_approval_is_blocked(cfg):
    c, run, store, _ = run_merger(scenario="unsafe", policy={"ARCHITECTURE_REVIEW": Decision(False, comment="not understood")})
    assert run.output["status"] == "BLOCKED"
    syslog = next(a for a in store.assessments() if a["system_id"] == "B-SYSLOG")
    assert syslog["recommendation"] == "REPLACE" and "architecture-review" in syslog["required_approvals"]   # was automatic before
    assert sum(tagged_rows(cfg).values()) == 0 and {i["status"] for i in store.items()} == {"PLANNED"}
    assert "migrate_integration" not in {r.workflowName for r in c.executions}
    assert store.plan()["status"] == "BLOCKED" and store.merger()["final_status"] == "BLOCKED"


def test_scenario_5b_execution_pauses_until_a_person_decides_via_the_api(cfg):
    prepare("mrg-042", "unsafe")
    from backend.api.app import app
    api = TestClient(app)
    result = {}
    t = threading.Thread(target=lambda: result.update(run=make_conductor(DatabaseApprover(poll_seconds=0.2)).run(
        "poc1_orchestrator", merger_event("mrg-042"), "mrg-042")))
    t.start()
    pending = []
    for _ in range(150):
        pending = api.get("/api/mergers/mrg-042/approvals", params={"status": "PENDING"}).json()["approvals"]
        if pending:
            break
        time.sleep(0.2)
    assert pending and pending[0]["subject_type"] == "ARCHITECTURE_REVIEW"
    time.sleep(1.0)
    assert sum(tagged_rows(cfg).values()) == 0 and t.is_alive()           # nothing runs while the gate is open
    r = api.post(f"/api/mergers/mrg-042/approvals/{pending[0]['approval_id']}/decision",
                 json={"approved": True, "by": "carol.cab", "comment": "not my group"})
    assert r.status_code == 403                                             # identity is checked
    r = api.post(f"/api/mergers/mrg-042/approvals/{pending[0]['approval_id']}/decision",
                 json={"approved": False, "by": "raj.architect", "comment": "syslog core feed needs design"})
    assert r.status_code == 200
    t.join(timeout=120)
    assert result["run"].output["status"] == "BLOCKED"
    rec = Store(load_merger("mrg-042")).approvals()[0]
    assert (rec["status"], rec["decided_by"], rec["channel"]) == ("REJECTED", "raj.architect", "DASHBOARD")
    report = api.get("/api/mergers/mrg-042/report").json()
    assert report["final_status"] == "BLOCKED" and api.get("/api/mergers/mrg-042/report/approvals.csv").status_code == 200


def test_approval_timeout_escalates_then_fails_safe():
    c, run, store, _ = run_merger(scenario="happy", policy={"ARCHITECTURE_REVIEW": Decision(False, timeout=True)})
    rec = store.approvals()[0]
    assert rec["status"] == "TIMED_OUT" and rec["escalation_level"] == 1 and rec["escalation_history"][0]["to"] == "cto-office"
    assert run.output["status"] == "BLOCKED"


def test_architecture_edit_and_approve(cfg):
    edits = [{"system_id": "B-ACH", "action": "KEEP"}, {"system_id": "B-CORE", "action": "KEEP"}]
    c, run, store, _ = run_merger(scenario="happy", policy={"ARCHITECTURE_REVIEW": Decision(True, comment="keep SFTP for now", edits=edits)})
    plan = store.plan()
    assert plan["plan_id"].endswith("v2") and "B-ACH" in {r["system_id"] for r in plan["retained"]}
    assert "B-CORE" in {i["system_id"] for w in plan["waves"] for i in w["items"]}     # mandatory R-011: edit refused
    assert run.output["status"] == "COMPLETED"


# ------------------------------------------------------------------ Scenario 6: failed migration and rollback

def test_scenario_6_unrecoverable_failure_fallback_and_rollback(cfg):
    from banks.seed import INVENTORY
    original = {r["integration_id"]: r["_endpoint"] for r in INVENTORY["bank_b"]["integrations"]}
    c, run, store, _ = run_merger(scenario="rollback")
    assert run.output["status"] == "ROLLED_BACK"
    heal = next(h for h in store.heals() if h["error_code"] == "CREDENTIAL_EXPIRED")
    assert heal["outcome"] == "FALLBACK"
    rb = c.executions[[r.workflowName for r in c.executions].index("rollback_wave")]
    assert rb.output["status"] == "ROLLED_BACK"
    with session_scope(cfg.bank("bank_a").database_url) as s:
        archived = s.scalar(select(func.count()).select_from(bm.RollbackArchive))
    assert sum(tagged_rows(cfg).values()) == 0 and archived == 60 + 90 + 588       # removed rows were archived first
    with session_scope(cfg.bank("bank_b").database_url) as s:
        routes = {r.integration_id: r.active_endpoint for r in s.scalars(select(bm.IntegrationRoute))}
        ad = s.get(bm.Application, "B-AD").lifecycle_status
    wave2 = {i["system_id"] for w in store.plan()["waves"] if w["wave_number"] == 2 for i in w["items"]}
    assert all(routes[f"INT-{sid}"] == original[f"INT-{sid}"] for sid in wave2)    # old routes restored
    assert ad == "REPLACED" and store.plan()["waves"][0]["status"] == "CLOSED"     # wave 1 stays
    roll = next(a for a in store.approvals() if a["subject_type"] == "ROLLBACK")
    assert roll["decided_by"] == "carol.cab" and store.merger()["final_status"] == "ROLLED_BACK"


def test_exceptions_scenario_completes_with_accepted_exceptions(cfg):
    c, run, store, _ = run_merger(scenario="exceptions", policy={"ROLLBACK": Decision(False, comment="accept, fix loan manually")})
    assert run.output["status"] == "COMPLETED_WITH_EXCEPTIONS"
    fixed = [d for d in store.discrepancies("FIXED") if d["classification"] == "SAFE_FIELD_DRIFT"]
    assert len(fixed) == 3
    accepted = store.discrepancies("ACCEPTED")
    assert {d["classification"] for d in accepted} == {"UNMAPPED_SOURCE_DATA"} and accepted[0]["entity"] == "loans"
    assert store.plan()["waves"][-1]["status"] == "CLOSED_WITH_EXCEPTIONS"


def test_transient_failures_are_retried(cfg):
    c, run, store, _ = run_merger(scenario="transient")
    assert run.output["status"] == "COMPLETED"
    h = store.heals()[0]
    assert (h["error_class"], h["outcome"]) == ("TRANSIENT", "RECOVERED")
    step = next(t for r in c.executions for t in r.tasks if t.referenceTaskName == "step_data" and t.status == "COMPLETED_WITH_ERRORS")
    assert step.retryCount == 2                                           # Conductor task retries happened first


# ------------------------------------------------------------------ Scenario 7: second merger

def test_scenario_7_second_merger_by_configuration_only():
    c, run, store, _ = run_merger("mrg-077", "demo")
    assert run.output["status"] == "COMPLETED" and store.cfg.target == "bank_d"
    assert {r.workflowName for r in c.executions} <= TWELVE
    cfg = load_merger("mrg-077")
    assert sum(tagged_rows(cfg, "bank_d").values()) == sum(row_counts(cfg.bank("bank_d").database_url, "legacy").values())
    assert max(len(w["items"]) for w in store.plan()["waves"]) <= 3
    sdb = next(a for a in store.assessments() if a["system_id"] == "D-SDB")
    assert sdb["recommendation"] == "KEEP"
    with session_scope(cfg.bank("bank_c").database_url) as s:
        dob = s.scalar(select(bm.Customer.date_of_birth).where(bm.Customer.source_system == "bank_d").limit(1))
    assert dob is not None                                                 # MM/DD/YYYY mapped to a real date


# ------------------------------------------------------------------ Scenario 8: agent evaluation

def test_scenario_8_agent_evaluation_benchmark():
    from agents.evaluation.evaluate import evaluate
    import yaml
    from agents.evaluation.evaluate import BENCH
    for b in ("bank_a", "bank_b", "bank_c", "bank_d"):
        from banks.seed import seed_bank
        seed_bank(os.environ[f"{b.upper()}_DATABASE_URL"], b)
    res = evaluate("none", 1, yaml.safe_load(open(BENCH))["cases"])
    m = res["metrics"]
    assert m["cases"] == 20 and m["policy_compliance"] == 1.0 and m["structured_validity"] == 1.0
    assert m["recommendation_accuracy"] >= 0.9 and m["unsupported_evidence_items"] == 0 and m["tool_call_correctness"] == 1.0


# ------------------------------------------------------------------ failure_to_event, duplicates, LLM paths

def test_failure_workflow_turns_a_crash_into_an_event_for_poc1(monkeypatch):
    c, run, store, _ = run_merger(scenario="happy", policy={"ARCHITECTURE_REVIEW": Decision(False)})   # plan exists, blocked
    plan = store.plan()
    store.set_plan_status(plan["plan_id"], "APPROVED")
    store.update_wave(plan["waves"][0]["wave_id"], status="IN_PROGRESS")
    item = plan["waves"][0]["items"][0]
    monkeypatch.setenv("BANK_B_API_KEY", "")                               # misconfigured adapter
    config_mod.reload()
    try:
        c = make_conductor(ScriptedApprover())
        body = {"eventType": "COMPONENT_MIGRATE", "correlationId": "mrg-042", "context": {},
                "payload": {"itemId": item["item_id"], "sourceBank": "bank_b", "targetBank": "bank_a", "waveId": item["wave_id"]}}
        failed = c.run("migrate_integration", body, "mrg-042")
        assert failed.status == "FAILED" and "misconfigured" in failed.reasonForIncompletion
        names = [r.workflowName for r in c.executions]
        assert names[:4] == ["migrate_integration", "failure_to_event", "poc1_orchestrator", "poc5_self_heal"]
        handler = c.executions[1]
        assert handler.output["recommendedAction"]["route"] == "TRIGGER_POC1"
        heal = c.executions[3]
        assert heal.output["status"] == "ESCALATED"                        # unknown error, no LLM: a person handles it
        dup = c.run("failure_to_event", handler.input, "mrg-042")         # the same failure delivered twice
        assert dup.output["status"] == "DUPLICATE_IGNORED"
    finally:
        monkeypatch.undo()
        config_mod.reload()


def test_duplicate_event_is_ignored():
    prepare("mrg-042", "happy")
    c = make_conductor(ScriptedApprover())
    ev = merger_event("mrg-042", "RECON_REQUEST", {"entities": ["accounts"], "sourceBank": "bank_b", "targetBank": "bank_a"},
                      {"eventId": "evt-fixed-1"})
    first = c.run("poc1_orchestrator", ev, "mrg-042")
    second = c.run("poc1_orchestrator", ev, "mrg-042")
    assert first.output["status"] in ("MATCHED", "EXCEPTIONS") and second.output["status"] == "DUPLICATE_IGNORED"


def test_unknown_event_is_routed_by_llm_suggestion_only_after_review(llm_stub):
    prepare("mrg-042", "happy")
    ev = merger_event("mrg-042", "BALANCE_DRIFT_ALERT", {"entities": ["accounts"], "sourceBank": "bank_b", "targetBank": "bank_a"})
    c = make_conductor(ScriptedApprover({"PLAYBOOK": Decision(False, comment="route to ops instead")}))
    rejected = c.run("poc1_orchestrator", ev, "mrg-042")
    assert rejected.refs["resolved_playbook"].outputData["result"] == "MANUAL"
    c = make_conductor(ScriptedApprover())
    ev["context"] = {"eventId": "evt-2"}
    approved = c.run("poc1_orchestrator", ev, "mrg-042")
    assert approved.refs["suggest"].outputData["generatedBy"] == "llm:stub"
    assert approved.refs["resolved_playbook"].outputData["result"] == "RECONCILIATION"
    assert "verify_and_repair" in {r.workflowName for r in c.executions}


def test_llm_diagnosis_of_unknown_error_is_restricted_to_safe_actions(llm_stub):
    prepare("mrg-042", "happy")
    c = make_conductor(ScriptedApprover())
    inc = {"itemId": None, "systemId": "B-CARD", "integrationId": "INT-B-CARD", "errorCode": "UPSTREAM_GLITCH", "httpStatus": None,
           "message": "upstream timed out after 30s", "details": {}, "sourceBank": "bank_b", "targetBank": "bank_a", "cutover": False}
    run = c.run("poc5_self_heal", {"eventType": "INCIDENT", "correlationId": "mrg-042", "context": {}, "payload": {"incident": inc}})
    assert run.refs["llm_diagnose"].outputData["accepted"] is True
    assert run.refs["resolved_class"].outputData["result"]["errorClass"] == "TRANSIENT"
    assert run.output["status"] == "ESCALATED"          # nothing to retry without an item: an LLM guess never "succeeds" alone
    calls = Store(load_merger("mrg-042")).llm_calls()
    assert calls and calls[-1]["provider"] == "stub" and calls[-1]["input_tokens"] > 0


def test_rerunning_a_migrated_item_is_idempotent(cfg):
    c, run, store, _ = run_merger(scenario="happy")
    before = tagged_rows(cfg)
    item = next(i for i in store.items() if i["system_id"] == "B-CORE")
    store.update_wave(item["wave_id"], status="IN_PROGRESS")
    again = make_conductor(ScriptedApprover()).run("migrate_integration", {
        "eventType": "COMPONENT_MIGRATE", "correlationId": "mrg-042", "context": {},
        "payload": {"itemId": item["item_id"], "sourceBank": "bank_b", "targetBank": "bank_a", "waveId": item["wave_id"]}})
    assert again.output["recommendedAction"].get("skipped") is True and tagged_rows(cfg) == before
