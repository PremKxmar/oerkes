"""Show an Orkes run as a tree, and copy its executions into workflow_executions.

    python -m scripts.show                 # the run in .last_run
    python -m scripts.show --wait          # poll until it finishes or needs an approval
    python -m scripts.show --sync          # also record every (sub-)workflow in the control-plane DB
"""
import argparse
import datetime as dt
import json
import time

from backend.config import load_merger
from backend.store import Store
from scripts.conductor_api import Conductor
from scripts.env import ROOT

DONE = {"COMPLETED", "FAILED", "TERMINATED", "TIMED_OUT"}
APPROVAL_TYPES = {"HUMAN", "WAIT"}


def _ts(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc) if ms else None


def print_tree(api, root):
    for depth, wf in api.tree(root):
        pad = "  " * depth
        print(f"{pad}{wf['workflowName']}: {wf['status']}  ({wf['workflowId']})")
        for t in wf.get("tasks", []):
            if t.get("taskType") in APPROVAL_TYPES and t.get("status") == "IN_PROGRESS":
                print(f"{pad}  waiting for approval: {t['inputData'].get('title')}")
            if t.get("status") in ("FAILED", "FAILED_WITH_TERMINAL_ERROR", "TIMED_OUT"):
                print(f"{pad}  {t['referenceTaskName']} {t['status']}: {(t.get('reasonForIncompletion') or '')[:200]}")


def sync(api, root):
    n = 0
    for _, wf in api.tree(root):
        store = Store(load_merger(wf["correlationId"]))
        out = wf.get("output") or {}
        store.record_execution(execution_id=wf["workflowId"], workflow_name=wf["workflowName"],
                               parent_execution_id=wf.get("parentWorkflowId"), engine="ORKES", status=wf["status"],
                               output_status=out.get("status"), reason=wf.get("reasonForIncompletion"),
                               task_count=len(wf.get("tasks", [])), input=wf.get("input") or {}, output=out,
                               started_at=_ts(wf.get("startTime")), ended_at=_ts(wf.get("endTime")))
        n += 1
    print(f"recorded {n} executions")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workflow")
    ap.add_argument("--wait", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args()
    api = Conductor()
    root = args.workflow or (ROOT / ".last_run").read_text().strip()
    deadline = time.time() + args.timeout
    while args.wait and time.time() < deadline:
        tree = list(api.tree(root))
        if tree[0][1]["status"] in DONE or any(t.get("taskType") in APPROVAL_TYPES and t.get("status") == "IN_PROGRESS"
                                               for _, wf in tree for t in wf.get("tasks", [])):
            break
        time.sleep(3)
    print_tree(api, root)
    wf = api.workflow(root)
    if wf["status"] in DONE:
        print("\nOutput:")
        print(json.dumps(wf.get("output"), indent=2))
    if args.sync:
        sync(api, root)


if __name__ == "__main__":
    main()
