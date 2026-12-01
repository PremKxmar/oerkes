"""End-to-end scenario runs on a real Orkes cluster.

Needs: CONDUCTOR_* in .env, `python -m scripts.deploy`, the banks running
(`python -m scripts.run_stack`) and the workers polling (`python -m workers.main`).

    python -m scripts.orkes_e2e demo happy rollback          # mrg-042 scenarios
    python -m scripts.orkes_e2e --merger mrg-077 demo

For each scenario: reset banks + control plane, start poc1_orchestrator on
Orkes, answer every approval that appears as a named approver (decision
recorded in approval_records, then the Orkes HUMAN task is completed through
the Orkes API), wait for the end, copy the execution tree into SQL, and check
the outcome against the expected merger status.
"""
from __future__ import annotations

import argparse
import json
import time
from collections import Counter

from backend.config import load_merger
from backend.store import Store
from scripts.conductor_api import Conductor
from scripts.env import ROOT, load_env

EXPECTED = {"happy": "COMPLETED", "demo": "COMPLETED", "transient": "COMPLETED", "exceptions": "COMPLETED_WITH_EXCEPTIONS",
            "rollback": "ROLLED_BACK", "unsafe": "BLOCKED"}
REJECT = {"exceptions": {"ROLLBACK": "accept the wave with exceptions"}, "unsafe": {"ARCHITECTURE_REVIEW": "core-linked syslog feed needs design"}}
DONE = {"COMPLETED", "FAILED", "TERMINATED", "TIMED_OUT"}


def pending_human_tasks(api, root):
    out = {}
    for _, wf in api.tree(root):
        for t in wf.get("tasks", []):
            if t.get("taskType") in ("HUMAN", "WAIT") and t.get("status") in ("IN_PROGRESS", "SCHEDULED"):
                out[(wf["workflowId"], t["referenceTaskName"].split("__")[0])] = t
    return out


def run_scenario(api, merger: str, scenario: str, timeout: int) -> dict:
    from scripts.scenarios import prepare
    prepare(merger, scenario)
    store = Store(load_merger(merger))
    cfg = store.cfg
    body = {"eventType": "MERGER_ASSESSMENT", "correlationId": merger, "context": {},
            "payload": {"acquirer": cfg.acquirer, "acquired": cfg.target}}
    t0 = time.time()
    root = api.start("poc1_orchestrator", body, merger)
    (ROOT / ".last_run").write_text(root)
    print(f"  started {root}")
    decisions = []
    while time.time() - t0 < timeout:
        wf = api.call("GET", f"/workflow/{root}", params={"includeTasks": "false"})
        if wf["status"] in DONE:
            break
        humans = pending_human_tasks(api, root)
        for rec in store.approvals("PENDING"):
            key = (rec["workflow_id"], rec["task_ref"])
            if key not in humans:
                continue                      # the HUMAN task is not scheduled yet
            reject = REJECT.get(scenario, {}).get(rec["subject_type"])
            who = store.eligible_approvers(rec["approval_group"])[0]
            out = store.decide_approval(rec["approval_id"], approved=reject is None, by=who,
                                        comment=reject or "approved in Orkes e2e run", channel="ORKES_HUMAN_TASK")
            api.complete_approval(rec["workflow_id"], rec["task_ref"],
                                  {"approved": reject is None, "by": who, "comment": out["decision_comment"], "edits": []})
            decisions.append(f"{rec['subject_type']}:{out['status']}:{who}")
            print(f"  {time.time() - t0:6.1f}s  {rec['subject_type']:20} {out['status']:8} by {who}")
        time.sleep(2)
    wf = api.workflow(root)
    tree = list(api.tree(root))
    from scripts.show import sync
    sync(api, root)
    failed = [(w["workflowName"], t["referenceTaskName"], (t.get("reasonForIncompletion") or "")[:160])
              for _, w in tree for t in w.get("tasks", []) if t.get("status") in ("FAILED", "FAILED_WITH_TERMINAL_ERROR", "TIMED_OUT")]
    out_status = (wf.get("output") or {}).get("status")
    return {"scenario": f"{merger}:{scenario}", "workflowId": root, "orkes_status": wf["status"], "merger_status": out_status,
            "expected": EXPECTED[scenario], "ok": wf["status"] == "COMPLETED" and out_status == EXPECTED[scenario],
            "seconds": round(time.time() - t0, 1), "executions": len(tree),
            "by_workflow": dict(Counter(w["workflowName"] for _, w in tree)), "approvals": decisions,
            "heals": [(h["error_code"], h["outcome"]) for h in store.heals()],
            "recon": [r["status"] for r in store.recon_runs()], "failed_tasks": failed[:10],
            "evidence": ((wf.get("output") or {}).get("evidence") or [])[:8]}


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("scenarios", nargs="*", default=["demo"])
    ap.add_argument("--merger", default="mrg-042")
    ap.add_argument("--timeout", type=int, default=900)
    args = ap.parse_args()
    api = Conductor()
    results = []
    for s in args.scenarios:
        print(f"== {args.merger} {s}")
        r = run_scenario(api, args.merger, s, args.timeout)
        print(f"  -> Orkes {r['orkes_status']}, merger {r['merger_status']} (expected {r['expected']}) "
              f"{'PASS' if r['ok'] else 'FAIL'} in {r['seconds']}s, {r['executions']} executions")
        results.append(r)
    path = ROOT / "docs" / "evidence" / f"orkes_e2e_{args.merger}.json"
    old = json.loads(path.read_text()) if path.exists() else {}
    old.update({r["scenario"]: r for r in results})
    path.write_text(json.dumps(old, indent=1, default=str), encoding="utf-8")
    print(f"saved {path}")


if __name__ == "__main__":
    main()
