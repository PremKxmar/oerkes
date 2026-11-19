"""List and answer pending approvals of a merger (works for Orkes and local runs).

    python -m scripts.approve                                   # list what is waiting (mrg-042)
    python -m scripts.approve --yes --by carol.cab              # approve everything waiting that carol may approve
    python -m scripts.approve --no --id <approval_id> --by alice.architect --comment "re-plan"

The decision is recorded in approval_records (approver identity checked against
the merger YAML). With ORCHESTRATOR=orkes the Orkes HUMAN/WAIT task is completed
too, which resumes the workflow; the local executor resumes by itself.
"""
import argparse
import json
import os

from backend.config import load_merger
from backend.store import Store
from scripts.env import load_env


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--merger", default="mrg-042")
    ap.add_argument("--id", help="only this approval id")
    answer = ap.add_mutually_exclusive_group()
    answer.add_argument("--yes", action="store_true")
    answer.add_argument("--no", action="store_true")
    ap.add_argument("--by", help="approver user id (must be in the approval group)")
    ap.add_argument("--comment", default="")
    ap.add_argument("--edits", default="[]", help="JSON edits for an architecture review")
    args = ap.parse_args()

    store = Store(load_merger(args.merger))
    pending = [a for a in store.approvals("PENDING") if not args.id or a["approval_id"] == args.id]
    if not pending:
        print("Nothing is waiting for approval.")
        return
    for a in pending:
        allowed = store.eligible_approvers(a["approval_group"], a["escalation_level"])
        print(f"- {a['title']}\n  id {a['approval_id']}\n  group {a['approval_group']} (approvers: {', '.join(allowed)})")
        print("  details:", json.dumps(a["details"])[:400])
        if not (args.yes or args.no):
            continue
        if args.by not in allowed:
            print(f"  skipped: {args.by} cannot approve for {a['approval_group']}")
            continue
        rec = store.decide_approval(a["approval_id"], approved=args.yes, by=args.by, comment=args.comment,
                                    edits=json.loads(args.edits), channel="CLI")
        if os.getenv("ORCHESTRATOR", "local") == "orkes":
            from scripts.conductor_api import Conductor
            Conductor().complete_approval(rec["workflow_id"], rec["task_ref"],
                                          {"approved": args.yes, "by": args.by, "comment": args.comment,
                                           "edits": json.loads(args.edits)})
        print(f"  -> {rec['status']} by {rec['decided_by']}")


if __name__ == "__main__":
    main()
