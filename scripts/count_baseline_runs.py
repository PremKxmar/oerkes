"""Reproduce the first-round "42 runs" figure from repository evidence.

Runs the BASELINE commit's own workflow definitions and workers (checked out
with `git worktree add <dir> 80df01c`) on the local executor, with the
baseline's in-memory mock banks, and counts workflow executions per scenario.

    git worktree add ../baseline 80df01c
    python scripts/count_baseline_runs.py ../baseline
"""
import importlib.util
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
baseline = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(baseline))          # baseline packages (workers, workflows, mock_banks) win

spec = importlib.util.spec_from_file_location("local_conductor", HERE / "orchestration" / "local_conductor.py")
lc = importlib.util.module_from_spec(spec)
sys.modules["local_conductor"] = lc
spec.loader.exec_module(lc)

from fastapi.testclient import TestClient  # noqa: E402

from mock_banks import server  # noqa: E402  (baseline)
from workers import banks  # noqa: E402  (baseline)
from workflows import build  # noqa: E402  (baseline)

client = TestClient(server.app)
banks.httpx.request = lambda method, url, json=None, timeout=None: client.request(method, url.removeprefix("http://localhost:8099"), json=json)
build.main()
from conductor.client.automator.task_handler import _decorated_functions  # noqa: E402

for m in ["workers.poc1", "workers.poc2", "workers.poc5", "workers.poc6", "workers.migrate", "workers.governance"]:
    importlib.import_module(m)
workers = {name: rec["func"] for (name, _), rec in _decorated_functions.items()}
defs, tds = lc.load_defs(build.OUT)


class NoHuman:      # with autoApprove every WAIT is skipped by the baseline's own SWITCH; reaching one is an error
    def decide(self, *a):
        raise RuntimeError("baseline reached a WAIT task")


result = {}
for scenario in ["happy", "demo", "rollback"]:
    server.reset(scenario)
    c = lc.LocalConductor(defs, workers, tds, NoHuman())
    run = c.run("poc1_merger_orchestrator", {"eventType": "MERGER_START", "correlationId": "mrg-042",
                                             "context": {"mergerId": "mrg-042", "autoApprove": True, "maxRepairRounds": 3},
                                             "payload": {"acquirer": "bank_a", "acquired": "bank_b"}}, "mrg-042")
    result[scenario] = {"root_status": run.status, "output_status": (run.output or {}).get("status"),
                        "total_workflow_executions": len(c.executions),
                        "by_workflow": dict(Counter(r.workflowName for r in c.executions)),
                        "repair_loop_iterations": [t.outputData.get("iteration") for r in c.executions
                                                   if r.workflowName == "verify_and_repair" for t in r.tasks
                                                   if t.referenceTaskName == "repair_loop"]}
print(json.dumps(result, indent=1))
