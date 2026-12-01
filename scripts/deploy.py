"""Register the task definitions, the approval form and the twelve workflows with Orkes.

    python -m scripts.deploy                          # HUMAN approval tasks (Orkes)
    python -m scripts.deploy --approval-task WAIT     # open-source Conductor
    python -m scripts.deploy --dry-run                # build and validate only

Task retry policy comes from retry_policies.orkes_task in the merger YAML
(--merger, default mrg-042).
"""
import argparse
import json

from backend.config import load_merger
from workflows import build


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--approval-task", choices=["HUMAN", "WAIT"], default="HUMAN")
    ap.add_argument("--merger", default="mrg-042")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    build.main(["--approval-task", args.approval_task])
    pol = load_merger(args.merger).retry_policies.orkes_task
    task_defs = build.task_defs(pol.retry_count, pol.retry_logic, pol.retry_delay_seconds)
    workflows = list(build.build_all().values())
    print(f"{len(workflows)} workflows, {len(task_defs)} task definitions (retry {pol.retry_count}x {pol.retry_logic})")
    if args.dry_run:
        return
    from scripts.conductor_api import Conductor
    api = Conductor()
    try:
        api.register_task_defs(task_defs)
    except RuntimeError:
        for d in task_defs:        # Orkes refuses to create a task def that already exists; update instead
            api.update_task_def(d)
    if args.approval_task == "HUMAN":
        try:
            api.put_human_template(build.human_form_template())
        except RuntimeError as e:
            print(f"WARNING: could not register the HUMAN form template ({e}). Create 'merger_approval' in the Orkes UI "
                  f"from workflows/defs/_human_form.json, or deploy with --approval-task WAIT.")
    api.put_workflows(workflows)
    print(f"Registered on {api.base}: {json.dumps([w['name'] for w in workflows])}")


if __name__ == "__main__":
    main()
