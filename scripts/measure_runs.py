"""Measure every scenario of the final implementation on the local executor:
workflow executions (the figure the first review called "42 runs"), approvals,
self-heal attempts, reconciliation passes and wall time.

    python -m scripts.measure_runs            # writes docs/evidence/final_run_counts.json
"""
import json
import time
from collections import Counter

from backend.config import load_merger
from backend.store import Store
from orchestration.inprocess import use_inprocess_banks
from orchestration.runtime import Decision, ScriptedApprover, make_conductor, merger_event
from scripts.env import ROOT, load_env
from scripts.scenarios import prepare

RUNS = [("mrg-042", "happy", {}), ("mrg-042", "demo", {}), ("mrg-042", "transient", {}),
        ("mrg-042", "exceptions", {"ROLLBACK": Decision(False, comment="accept")}), ("mrg-042", "rollback", {}),
        ("mrg-042", "unsafe", {"ARCHITECTURE_REVIEW": Decision(False, comment="re-plan")}), ("mrg-077", "demo", {})]


def main():
    load_env()
    use_inprocess_banks()
    out = {}
    for merger, scenario, policy in RUNS:
        prepare(merger, scenario)
        c = make_conductor(ScriptedApprover(policy))
        t0 = time.time()
        run = c.run("poc1_orchestrator", merger_event(merger), merger)
        st = Store(load_merger(merger))
        loops = [t.outputData.get("iteration") for r in c.executions if r.workflowName == "verify_and_repair"
                 for t in r.tasks if t.referenceTaskName == "repair_loop"]
        out[f"{merger}:{scenario}"] = {
            "final_status": run.output.get("status"), "seconds": round(time.time() - t0, 1),
            "total_workflow_executions": len(c.executions), "by_workflow": dict(Counter(r.workflowName for r in c.executions)),
            "tasks_executed": sum(len(r.tasks) for r in c.executions), "approvals": len(st.approvals()),
            "self_heal_attempts": len(st.heals()), "reconciliation_runs": len(st.recon_runs()),
            "verify_and_repair_loop_iterations": loops, "llm_calls": len(st.llm_calls()),
        }
        print(f"{merger}:{scenario:11} {out[f'{merger}:{scenario}']['final_status']:26} "
              f"executions={len(c.executions):3} tasks={out[f'{merger}:{scenario}']['tasks_executed']:4} "
              f"approvals={len(st.approvals())} heals={len(st.heals())} {out[f'{merger}:{scenario}']['seconds']}s")
    (ROOT / "docs" / "evidence" / "final_run_counts.json").write_text(json.dumps(out, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
