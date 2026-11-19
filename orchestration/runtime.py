"""Runtime glue for running the twelve workflows locally.

* worker_registry()      the same functions the Orkes pollers run (workers/*.py)
* ExecutionRecorder      writes every workflow execution to workflow_executions
* ScriptedApprover       tests: decides HUMAN tasks by policy, as a named approver,
                         through the same approval service the dashboard uses
* DatabaseApprover       dashboard/demo: the workflow genuinely pauses until a
                         person decides in the dashboard (or the API), with
                         escalation when the deadline passes
"""
from __future__ import annotations

import importlib
import time
from dataclasses import dataclass
from typing import Callable

from backend.config import load_merger
from backend.store import Store
from orchestration.local_conductor import LocalConductor, TaskRecord, WorkflowRun, load_defs
from workflows import build

WORKER_MODULES = ["workers.governance", "workers.poc1", "workers.poc2", "workers.poc5", "workers.poc6", "workers.migrate",
                  "workers.rollback", "workers.events"]


def worker_registry() -> dict[str, Callable]:
    from conductor.client.automator.task_handler import _decorated_functions
    for m in WORKER_MODULES:
        importlib.import_module(m)
    return {name: rec["func"] for (name, _domain), rec in _decorated_functions.items()}


class ExecutionRecorder:
    def __init__(self, engine: str = "LOCAL_EXECUTOR"):
        self.engine = engine

    def __call__(self, run: WorkflowRun):
        if not run.correlationId:
            return
        try:
            store = Store(load_merger(run.correlationId))
        except FileNotFoundError:
            return
        out = run.output or {}
        store.record_execution(execution_id=run.workflowId, workflow_name=run.workflowName,
                               parent_execution_id=run.parentWorkflowId, engine=self.engine, status=run.status,
                               output_status=out.get("status") if isinstance(out, dict) else None,
                               reason=run.reasonForIncompletion, task_count=len(run.tasks), input=run.input, output=out,
                               started_at=run.startTime, ended_at=run.endTime)


@dataclass
class Decision:
    approved: bool
    by: str | None = None          # None = first member of the approval group
    comment: str = ""
    edits: list | None = None
    timeout: bool = False          # simulate "nobody answered before the deadline"


def _human_output(rec: dict) -> dict:
    return {"approvalId": rec["approval_id"], "approved": rec["status"] == "APPROVED", "decision": rec["status"],
            "by": rec["decided_by"], "comment": rec["decision_comment"] or "", "edits": rec["edits"] or []}


class ScriptedApprover:
    """policy(approval_record) -> Decision. Every decision goes through
    Store.decide_approval, so approver membership is enforced and recorded."""

    def __init__(self, policy: Callable[[dict], Decision] | dict | None = None, default: Decision | None = None):
        self.policy = policy
        self.default = default or Decision(True, comment="approved in test")
        self.seen: list[dict] = []

    def _decision(self, rec: dict) -> Decision:
        if callable(self.policy):
            return self.policy(rec) or self.default
        if isinstance(self.policy, dict):
            return self.policy.get(rec["subject_type"]) or self.policy.get(rec["approval_group"]) or self.default
        return self.default

    def decide(self, conductor: LocalConductor, run: WorkflowRun, task: TaskRecord) -> dict:
        store = Store(load_merger(run.correlationId))
        approval_id = task.inputData["approvalId"]
        rec = store.approval(approval_id)
        while True:
            d = self._decision(rec)
            self.seen.append({**rec, "decision": d})
            if d.timeout:
                rec = store.escalate(approval_id, reason="no decision before the deadline (simulated)")
                if rec["status"] == "TIMED_OUT":
                    return _human_output(rec)
                continue
            members = store.eligible_approvers(rec["approval_group"], rec["escalation_level"])
            by = d.by or (members[-1] if rec["escalation_level"] else members[0])
            rec = store.decide_approval(approval_id, approved=d.approved, by=by, comment=d.comment, edits=d.edits,
                                        channel="LOCAL_SIMULATED")
            return _human_output(rec)


class DatabaseApprover:
    """Blocks the workflow until the approval record is decided by a person
    (dashboard / POST /api/approvals/{id}/decision). Escalates when the
    deadline passes; at the end of the chain the request times out (rejected)."""

    def __init__(self, poll_seconds: float = 1.0, deadline_seconds: float | None = None, stop: Callable[[], bool] | None = None):
        self.poll, self.deadline, self.stop = poll_seconds, deadline_seconds, stop or (lambda: False)

    def decide(self, conductor: LocalConductor, run: WorkflowRun, task: TaskRecord) -> dict:
        store = Store(load_merger(run.correlationId))
        approval_id = task.inputData["approvalId"]
        started = time.time()
        while True:
            rec = store.approval(approval_id)
            if rec["status"] != "PENDING":
                return _human_output(rec)
            if self.stop():
                rec = store.decide_approval(approval_id, approved=False, by="system:shutdown", comment="executor stopped",
                                            channel="LOCAL_SIMULATED")
                return _human_output(rec)
            if self.deadline and time.time() - started > self.deadline:
                rec = store.escalate(approval_id)
                started = time.time()
                if rec["status"] == "TIMED_OUT":
                    return _human_output(rec)
            time.sleep(self.poll)


def make_conductor(approver, defs_dir=build.OUT, recorder: Callable | None = None) -> LocalConductor:
    defs, tds = load_defs(defs_dir)
    return LocalConductor(defs, worker_registry(), tds, approver, recorder=recorder or ExecutionRecorder())


def merger_event(merger_id: str, event_type: str = "MERGER_ASSESSMENT", payload: dict | None = None, context: dict | None = None) -> dict:
    cfg = load_merger(merger_id)
    return {"eventType": event_type, "correlationId": merger_id, "context": context or {},
            "payload": payload if payload is not None else {"acquirer": cfg.acquirer, "acquired": cfg.target}}
