"""Start a merger (or any one workflow) on Orkes, or locally.

    python -m scripts.start --scenario demo                     # Orkes: reset banks, start poc1_orchestrator
    python -m scripts.start --local --scenario demo --auto      # local executor, scripted approvals
    python -m scripts.start --local --scenario demo             # local executor, approve in the dashboard
    python -m scripts.start poc6_reconcile --payload '{"entities": ["accounts"], "sourceBank": "bank_b", "targetBank": "bank_a"}'

The workflow id is saved to .last_run for scripts/approve.py and scripts/show.py.
"""
import argparse
import json

from backend.config import load_merger
from scripts.env import ROOT, load_env

EVENT_TYPES = {
    "poc1_orchestrator": "MERGER_ASSESSMENT", "poc1_execute_plan": "WAVE_PLAN_EXECUTE",
    "poc2_stack_assessment": "STACK_ASSESSMENT_REQUEST", "poc2_assess_capability": "CAPABILITY_ASSESSMENT",
    "shared_governance": "GOVERNANCE_REVIEW", "verify_and_repair": "VERIFY_WAVE", "poc5_self_heal": "INCIDENT",
    "poc6_reconcile": "RECON_REQUEST", "poc6_compare_batch": "RECON_BATCH", "migrate_integration": "COMPONENT_MIGRATE",
    "rollback_wave": "ROLLBACK_REQUEST",
}


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("workflow", nargs="?", default="poc1_orchestrator")
    ap.add_argument("--merger", default="mrg-042", help="correlationId = config/mergers/<id>.yaml")
    ap.add_argument("--payload", help="JSON payload; defaults to acquirer/acquired from the merger YAML")
    ap.add_argument("--event-type", help="override the event type (e.g. an unknown one to see LLM routing)")
    ap.add_argument("--scenario", help="reset banks and control plane and inject this scenario's faults first")
    ap.add_argument("--local", action="store_true", help="run on the local executor instead of Orkes")
    ap.add_argument("--auto", action="store_true", help="local only: scripted approvals (tests/demo)")
    ap.add_argument("--health-url", help="context.healthCheckUrl for the POC 5 HTTP task (must be reachable by Orkes)")
    args = ap.parse_args()

    cfg = load_merger(args.merger)
    if args.scenario:
        from scripts.scenarios import prepare
        for line in prepare(args.merger, args.scenario):
            print("setup:", line)
    payload = json.loads(args.payload) if args.payload else {"acquirer": cfg.acquirer, "acquired": cfg.target}
    context = {"healthCheckUrl": args.health_url} if args.health_url else {}
    body = {"eventType": args.event_type or EVENT_TYPES.get(args.workflow, "MANUAL"), "correlationId": args.merger,
            "context": context, "payload": payload}

    if args.local:
        from orchestration.inprocess import use_network_banks
        from orchestration.runtime import DatabaseApprover, ScriptedApprover, make_conductor
        use_network_banks()
        approver = ScriptedApprover() if args.auto else DatabaseApprover()
        if not args.auto:
            print("Waiting for approvals in the dashboard (python -m backend.api.app) ...")
        run = make_conductor(approver).run(args.workflow, body, args.merger)
        print(f"{args.workflow}: {run.status}")
        print(json.dumps(run.output, indent=2))
        return
    from scripts.conductor_api import Conductor
    workflow_id = Conductor().start(args.workflow, body, args.merger)
    (ROOT / ".last_run").write_text(workflow_id)
    print(f"Started {args.workflow} on Orkes: {workflow_id}")


if __name__ == "__main__":
    main()
