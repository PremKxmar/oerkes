"""Local executor for the Orkes workflow JSON (testing and offline demos).

This is NOT Orkes and does not claim to be. It interprets the same
workflows/defs/*.json that scripts/deploy.py registers with Orkes and calls the
same worker functions the Orkes task pollers call, so the definitions, the
expression wiring (${ref.output.x}) and the workers are exercised end to end
on a machine without a Conductor server. Every execution it records is
labelled engine=LOCAL_EXECUTOR.

Supported task types: SIMPLE, INLINE, SWITCH, DO_WHILE, FORK_JOIN,
FORK_JOIN_DYNAMIC, JOIN, SUB_WORKFLOW, TERMINATE, WAIT, HUMAN, HTTP.
Semantics mirrored from Conductor: task retries from the task definition
(NonRetryableException = terminal), `optional` tasks, DO_WHILE output keyed by
iteration with the latest output visible by ref, JOIN output keyed by forked
ref, TERMINATE output replacing the workflow output, failureWorkflow on FAILED,
sub-workflows inheriting the correlationId.
Differences: fork branches run one after another (Orkes runs them in parallel);
WAIT with a duration completes immediately; HUMAN/WAIT approvals are answered
by an Approver (scripted for tests, database-polling for the dashboard).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
from conductor.client.worker.exception import NonRetryableException
from py_mini_racer import MiniRacer

log = logging.getLogger("merger.local_conductor")
_EXPR = re.compile(r"\$\{([^}]+)\}")
_FULL = re.compile(r"^\$\{([^}]+)\}$")


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _jsonable(v):
    return json.loads(json.dumps(v, default=str))


@dataclass
class TaskRecord:
    taskId: str
    referenceTaskName: str
    taskType: str
    taskDefName: str
    status: str = "SCHEDULED"
    inputData: dict = field(default_factory=dict)
    outputData: dict = field(default_factory=dict)
    reasonForIncompletion: str | None = None
    retryCount: int = 0
    iteration: int = 0
    subWorkflowId: str | None = None
    startTime: str | None = None
    endTime: str | None = None

    def view(self) -> dict:
        return {"input": self.inputData, "output": self.outputData, "status": self.status,
                "reasonForIncompletion": self.reasonForIncompletion, "taskId": self.taskId,
                "referenceTaskName": self.referenceTaskName, "retryCount": self.retryCount}


@dataclass
class WorkflowRun:
    workflowId: str
    workflowName: str
    correlationId: str | None
    input: dict
    parentWorkflowId: str | None = None
    status: str = "RUNNING"
    output: dict = field(default_factory=dict)
    reasonForIncompletion: str | None = None
    failedTaskId: str | None = None
    tasks: list[TaskRecord] = field(default_factory=list)
    refs: dict[str, TaskRecord] = field(default_factory=dict)
    variables: dict = field(default_factory=dict)
    startTime: dt.datetime = field(default_factory=_now)
    endTime: dt.datetime | None = None
    terminated: bool = False
    loop_refs: list[set] = field(default_factory=list)

    def summary(self) -> dict:
        return {"workflowId": self.workflowId, "workflowName": self.workflowName, "status": self.status,
                "correlationId": self.correlationId, "parentWorkflowId": self.parentWorkflowId,
                "reasonForIncompletion": self.reasonForIncompletion, "output": self.output, "input": self.input,
                "tasks": [{"referenceTaskName": t.referenceTaskName, "taskType": t.taskType, "status": t.status,
                           "reasonForIncompletion": t.reasonForIncompletion} for t in self.tasks]}


class WorkflowFailed(Exception):
    pass


class JS:
    """graaljs-compatible evaluation of INLINE / SWITCH / DO_WHILE expressions (V8)."""

    def __init__(self):
        self._ctx = MiniRacer()
        self._lock = threading.Lock()

    def eval(self, expression: str, dollar: dict) -> Any:
        code = f"(function(){{ var $ = {json.dumps(dollar, default=str)}; var __r = ({expression}); " \
               f"return __r === undefined ? null : JSON.stringify(__r); }})()"
        with self._lock:
            out = self._ctx.eval(code)
        return None if out is None else json.loads(out)


class LocalConductor:
    def __init__(self, defs: dict[str, dict], workers: dict[str, Callable], task_defs: dict[str, dict], approver,
                 recorder: Callable[[WorkflowRun], None] | None = None, fast_retries: bool = True, max_loop: int = 100):
        self.defs, self.workers, self.task_defs = defs, workers, task_defs
        self.approver, self.recorder = approver, recorder
        self.fast_retries, self.max_loop = fast_retries, max_loop
        self.js = JS()
        self.executions: list[WorkflowRun] = []
        self.listeners: list[Callable[[str, WorkflowRun, TaskRecord | None], None]] = []

    # ------------------------------------------------------------------ public
    def run(self, name: str, wf_input: dict, correlation_id: str | None = None, parent: WorkflowRun | None = None) -> WorkflowRun:
        wdef = self.defs[name]
        run = WorkflowRun(workflowId=str(uuid.uuid4()), workflowName=name,
                          correlationId=correlation_id or (parent.correlationId if parent else None) or wf_input.get("correlationId"),
                          input=_jsonable(wf_input), parentWorkflowId=parent.workflowId if parent else None)
        self.executions.append(run)
        self._emit("WORKFLOW_STARTED", run)
        try:
            self._exec_list(run, wdef["tasks"])
            if not run.terminated:
                run.status = "COMPLETED"
                run.output = _jsonable(self._resolve(run, wdef.get("outputParameters", {})))
        except WorkflowFailed as e:
            run.status = "FAILED"
            run.reasonForIncompletion = str(e)
        run.endTime = _now()
        self._emit("WORKFLOW_ENDED", run)
        if self.recorder:
            try:
                self.recorder(run)
            except Exception:
                log.exception("could not record execution %s", run.workflowId)
        if run.status == "FAILED" and wdef.get("failureWorkflow"):
            self.run(wdef["failureWorkflow"], {
                "workflowId": run.workflowId, "reason": run.reasonForIncompletion, "failureStatus": "FAILED",
                "failureTaskId": run.failedTaskId,
                "failedWorkflow": {**run.summary(), "workflowType": run.workflowName}}, correlation_id=run.correlationId)
        return run

    def tree(self, root: WorkflowRun) -> list[WorkflowRun]:
        out, ids = [], {root.workflowId}
        for r in self.executions:
            if r.workflowId in ids or r.parentWorkflowId in ids:
                ids.add(r.workflowId)
                out.append(r)
        return out

    # ------------------------------------------------------------------ expressions
    def _lookup(self, run: WorkflowRun, path: str) -> Any:
        parts = path.strip().split(".")
        if parts[0] == "workflow":
            if len(parts) == 1:
                return None
            head = parts[1]
            base = {"input": run.input, "correlationId": run.correlationId, "workflowId": run.workflowId,
                    "variables": run.variables, "parentWorkflowId": run.parentWorkflowId}.get(head)
            rest = parts[2:]
        else:
            rec = run.refs.get(parts[0])
            if rec is None:
                return None
            base = rec.view()
            rest = parts[1:]
            if rest and rest[0] in ("output", "input"):
                base = base[rest[0]]
                rest = rest[1:]
            elif rest:
                return base.get(rest[0])
        for p in rest:
            if isinstance(base, dict):
                base = base.get(p)
            elif isinstance(base, list) and p.isdigit():
                base = base[int(p)] if int(p) < len(base) else None
            else:
                return None
        return base

    def _resolve(self, run: WorkflowRun, value: Any) -> Any:
        if isinstance(value, str):
            m = _FULL.match(value)
            if m:
                return self._lookup(run, m.group(1))
            if "${" in value:
                def repl(mm):
                    v = self._lookup(run, mm.group(1))
                    return "" if v is None else (v if isinstance(v, str) else json.dumps(v, default=str))
                return _EXPR.sub(repl, value)
            return value
        if isinstance(value, dict):
            return {k: (v if k == "expression" else self._resolve(run, v)) for k, v in value.items()}
        if isinstance(value, list):
            return [self._resolve(run, v) for v in value]
        return value

    # ------------------------------------------------------------------ execution
    def _emit(self, kind, run, task=None):
        for fn in self.listeners:
            try:
                fn(kind, run, task)
            except Exception:
                log.exception("listener failed")

    def _exec_list(self, run: WorkflowRun, tasks: list[dict]):
        for t in tasks:
            if run.terminated:
                return
            self._exec_task(run, t)

    def _new_record(self, run: WorkflowRun, t: dict, inputs: dict) -> TaskRecord:
        rec = TaskRecord(taskId=str(uuid.uuid4()), referenceTaskName=t["taskReferenceName"], taskType=t["type"],
                         taskDefName=t.get("name", t["taskReferenceName"]), inputData=_jsonable(inputs), status="IN_PROGRESS",
                         startTime=_now().isoformat())
        run.tasks.append(rec)
        run.refs[t["taskReferenceName"]] = rec
        for s in run.loop_refs:
            s.add(t["taskReferenceName"])
        self._emit("TASK_STARTED", run, rec)
        return rec

    def _finish(self, run, rec, status, output=None, reason=None):
        rec.status, rec.endTime = status, _now().isoformat()
        if output is not None:
            rec.outputData = _jsonable(output)
        rec.reasonForIncompletion = reason
        self._emit("TASK_ENDED", run, rec)

    def _fail_or_continue(self, run, rec, t, reason):
        if t.get("optional"):
            self._finish(run, rec, "COMPLETED_WITH_ERRORS", rec.outputData, reason)
            return
        self._finish(run, rec, "FAILED", rec.outputData, reason)
        run.failedTaskId = rec.taskId
        raise WorkflowFailed(f"{rec.referenceTaskName}: {reason}")

    def _exec_task(self, run: WorkflowRun, t: dict, direct_input: dict | None = None):
        kind = t["type"]
        handler = getattr(self, f"_t_{kind.lower()}", None)
        if handler is None:
            raise WorkflowFailed(f"task type {kind} is not supported by the local executor")
        handler(run, t, direct_input)

    def _inputs(self, run, t, direct_input):
        return direct_input if direct_input is not None else self._resolve(run, t.get("inputParameters", {}))

    def _t_simple(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        rec = self._new_record(run, t, inputs)
        fn = self.workers.get(t["name"])
        if fn is None:
            return self._fail_or_continue(run, rec, t, f"no worker registered for {t['name']}")
        td = self.task_defs.get(t["name"], {})
        attempts = int(td.get("retryCount", 0)) + 1
        last = None
        for attempt in range(attempts):
            rec.retryCount = attempt
            task = _TaskView(rec.inputData, run, rec)
            try:
                out = fn(task)
                self._finish(run, rec, "COMPLETED", out or {})
                return
            except NonRetryableException as e:
                last = f"FAILED_WITH_TERMINAL_ERROR: {e}"
                break
            except Exception as e:  # retryable, as Conductor would
                last = f"{type(e).__name__}: {e}"
                log.info("task %s attempt %s failed: %s", t["taskReferenceName"], attempt + 1, last)
                if not self.fast_retries and attempt + 1 < attempts:
                    time.sleep(float(td.get("retryDelaySeconds", 1)) * (2 ** attempt if td.get("retryLogic") == "EXPONENTIAL_BACKOFF" else 1))
        self._fail_or_continue(run, rec, t, last)

    def _t_inline(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        rec = self._new_record(run, t, inputs)
        dollar = {k: v for k, v in inputs.items() if k not in ("evaluatorType", "expression")}
        try:
            result = self.js.eval(t["inputParameters"]["expression"], dollar)
        except Exception as e:
            return self._fail_or_continue(run, rec, t, f"INLINE evaluation failed: {e}")
        self._finish(run, rec, "COMPLETED", {"result": result})

    def _t_switch(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        rec = self._new_record(run, t, inputs)
        if t.get("evaluatorType") in ("graaljs", "javascript"):
            try:
                case = self.js.eval(t["expression"], inputs)
            except Exception as e:
                return self._fail_or_continue(run, rec, t, f"SWITCH evaluation failed: {e}")
        else:
            case = inputs.get(t["expression"])
        case = str(case) if case is not None else "null"
        self._finish(run, rec, "COMPLETED", {"evaluationResult": [case]})
        self._exec_list(run, t.get("decisionCases", {}).get(case, t.get("defaultCase", [])))

    def _t_do_while(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        rec = self._new_record(run, t, inputs)
        rec.outputData = {"iteration": 0}
        iteration = 0
        while True:
            iteration += 1
            if iteration > self.max_loop:
                return self._fail_or_continue(run, rec, t, f"DO_WHILE exceeded {self.max_loop} iterations")
            rec.outputData = {**rec.outputData, "iteration": iteration}
            seen: set = set()
            run.loop_refs.append(seen)
            try:
                self._exec_list(run, t["loopOver"])
            finally:
                run.loop_refs.pop()
            rec.outputData[str(iteration)] = {r: run.refs[r].outputData for r in seen if r in run.refs}
            if run.terminated:
                self._finish(run, rec, "COMPLETED", rec.outputData)
                return
            dollar = {**self._resolve(run, t.get("inputParameters", {})),
                      **{lt["taskReferenceName"]: run.refs[lt["taskReferenceName"]].outputData
                         for lt in _flatten(t["loopOver"]) if lt["taskReferenceName"] in run.refs},
                      t["taskReferenceName"]: rec.outputData}
            if not self.js.eval(t["loopCondition"], dollar):
                break
        self._finish(run, rec, "COMPLETED", rec.outputData)

    def _t_fork_join_dynamic(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        rec = self._new_record(run, t, {})
        tasks = inputs.get(t["dynamicForkTasksParam"]) or []
        task_inputs = inputs.get(t["dynamicForkTasksInputParamName"]) or {}
        self._finish(run, rec, "COMPLETED", {"forkedTasks": [x["taskReferenceName"] for x in tasks]})
        for dt_ in tasks:
            self._exec_task(run, dt_, direct_input=task_inputs.get(dt_["taskReferenceName"], {}))
        rec.outputData["forkedTasks"] = [x["taskReferenceName"] for x in tasks]

    def _t_fork_join(self, run, t, direct_input):
        rec = self._new_record(run, t, {})
        self._finish(run, rec, "COMPLETED", {"forkedTasks": [b[0]["taskReferenceName"] for b in t["forkTasks"] if b]})
        for branch in t["forkTasks"]:
            self._exec_list(run, branch)

    def _t_join(self, run, t, direct_input):
        rec = self._new_record(run, t, {})
        refs = t.get("joinOn") or []
        if not refs:      # dynamic fork: join on whatever the preceding fork created
            fork = run.refs.get(t["taskReferenceName"].removesuffix("_join"))
            refs = (fork.outputData.get("forkedTasks") if fork else []) or []
        self._finish(run, rec, "COMPLETED", {r: run.refs[r].outputData for r in refs if r in run.refs})

    def _t_sub_workflow(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        rec = self._new_record(run, t, inputs)
        child = self.run(t["subWorkflowParam"]["name"], inputs, correlation_id=run.correlationId, parent=run)
        rec.subWorkflowId = child.workflowId
        rec.outputData = {**(child.output or {}), "subWorkflowId": child.workflowId}
        if child.status == "COMPLETED":
            self._finish(run, rec, "COMPLETED", rec.outputData)
        else:
            self._fail_or_continue(run, rec, t, f"sub-workflow {child.workflowName} {child.status}: {child.reasonForIncompletion}")

    def _t_terminate(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        rec = self._new_record(run, t, inputs)
        self._finish(run, rec, "COMPLETED", inputs)
        run.terminated = True
        run.status = inputs.get("terminationStatus", "TERMINATED")
        run.output = _jsonable(inputs.get("workflowOutput") or {})
        run.reasonForIncompletion = inputs.get("terminationReason")
        if run.status == "FAILED":
            run.failedTaskId = rec.taskId
            raise WorkflowFailed(run.reasonForIncompletion or "terminated as FAILED")

    def _t_wait(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        if "duration" in inputs or "until" in inputs:
            rec = self._new_record(run, t, inputs)
            self._finish(run, rec, "COMPLETED", {})
            return
        self._t_human(run, t, direct_input)

    def _t_human(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        rec = self._new_record(run, t, inputs)
        out = self.approver.decide(self, run, rec)
        self._finish(run, rec, "COMPLETED", out)

    def _t_http(self, run, t, direct_input):
        inputs = self._inputs(run, t, direct_input)
        rec = self._new_record(run, t, inputs)
        req = inputs.get("http_request") or inputs
        try:
            r = httpx.request(req.get("method", "GET"), req["uri"], headers=req.get("headers"), json=req.get("body"),
                              timeout=(req.get("readTimeOut") or 5000) / 1000)
            body = r.json() if "json" in r.headers.get("content-type", "") else r.text
            rec.outputData = {"response": {"statusCode": r.status_code, "body": body, "headers": dict(r.headers)}}
            if r.status_code >= 400:
                return self._fail_or_continue(run, rec, t, f"HTTP {r.status_code}")
            self._finish(run, rec, "COMPLETED", rec.outputData)
        except httpx.HTTPError as e:
            self._fail_or_continue(run, rec, t, f"HTTP error: {e}")


class _TaskView:
    """What a worker sees: the same attributes as conductor.client.http.models.Task."""

    def __init__(self, input_data, run: WorkflowRun, rec: TaskRecord):
        self.input_data = input_data
        self.workflow_instance_id = run.workflowId
        self.task_id = rec.taskId
        self.reference_task_name = rec.referenceTaskName
        self.task_def_name = rec.taskDefName
        self.correlation_id = run.correlationId
        self.retry_count = rec.retryCount


def _flatten(tasks):
    for t in tasks:
        yield t
        for case in t.get("decisionCases", {}).values():
            yield from _flatten(case)
        yield from _flatten(t.get("defaultCase", []))
        yield from _flatten(t.get("loopOver", []))
        for b in t.get("forkTasks", []):
            yield from _flatten(b)


def load_defs(directory: Path) -> tuple[dict, dict]:
    defs = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in directory.glob("*.json") if not p.name.startswith("_")}
    tds = {d["name"]: d for d in json.loads((directory / "_taskdefs.json").read_text(encoding="utf-8"))}
    return defs, tds
