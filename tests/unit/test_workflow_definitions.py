"""Static checks on the twelve generated workflow definitions, plus the local
executor's Conductor semantics on small synthetic workflows."""
import json

import jsonschema
import pytest
from conductor.client.worker.exception import NonRetryableException

from orchestration.local_conductor import LocalConductor, load_defs
from orchestration.runtime import worker_registry
from workers.common import contract
from workflows import build

EXPECTED = {"poc1_orchestrator", "poc1_execute_plan", "shared_governance", "verify_and_repair", "poc2_stack_assessment",
            "poc2_assess_capability", "poc5_self_heal", "poc6_reconcile", "poc6_compare_batch", "migrate_integration",
            "rollback_wave", "failure_to_event"}
WORKFLOWS = build.build_all()
TASK_DEFS = {d["name"] for d in build.task_defs()}


def all_tasks(tasks):
    for t in tasks:
        yield t
        for case in t.get("decisionCases", {}).values():
            yield from all_tasks(case)
        yield from all_tasks(t.get("defaultCase", []))
        yield from all_tasks(t.get("loopOver", []))
        for b in t.get("forkTasks", []):
            yield from all_tasks(b)


def test_exactly_the_twelve_named_workflows():
    assert set(WORKFLOWS) == EXPECTED


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_refs_unique_tasks_registered_subworkflows_exist(name):
    tasks = list(all_tasks(WORKFLOWS[name]["tasks"]))
    refs = [t["taskReferenceName"] for t in tasks]
    assert len(refs) == len(set(refs)), f"duplicate refs in {name}"
    for t in tasks:
        if t["type"] == "SIMPLE":
            assert t["name"] in TASK_DEFS, f"{t['name']} has no task definition"
        if t["type"] == "SUB_WORKFLOW":
            assert t["subWorkflowParam"]["name"] in EXPECTED
        if t["type"] == "HUMAN":
            assert t["inputParameters"]["__humanTaskDefinition"]["userFormTemplate"]["name"] == "merger_approval"
    if name != "failure_to_event":
        assert WORKFLOWS[name]["failureWorkflow"] == "failure_to_event"
        assert WORKFLOWS[name]["inputParameters"] == ["eventType", "correlationId", "context", "payload"]


def test_every_task_definition_has_a_worker_and_every_worker_a_definition():
    assert TASK_DEFS == set(worker_registry())


def test_features_used():
    types = {t["type"] for wf in WORKFLOWS.values() for t in all_tasks(wf["tasks"])}
    assert {"SIMPLE", "SUB_WORKFLOW", "FORK_JOIN", "FORK_JOIN_DYNAMIC", "JOIN", "SWITCH", "DO_WHILE", "INLINE", "HUMAN",
            "HTTP", "TERMINATE"} <= types


def test_wait_variant_for_open_source_conductor(tmp_path):
    build.main(["--approval-task", "WAIT", "--out", str(tmp_path)])
    wf = json.loads((tmp_path / "shared_governance.json").read_text())
    types = {t["type"] for t in all_tasks(wf["tasks"])}
    assert "WAIT" in types and "HUMAN" not in types
    build.APPROVAL_TASK = "HUMAN"


def test_generated_json_is_up_to_date():
    for name, wf in WORKFLOWS.items():
        assert json.loads((build.OUT / f"{name}.json").read_text()) == wf, f"{name}.json is stale; run python -m workflows.build"


def test_contract_matches_schema():
    schema = json.load(open(build.OUT.parent.parent / "contract" / "response.schema.json"))
    jsonschema.validate(contract("mrg-042", "RECOVERED", "LOW", ["ok"], "NONE"), schema)


# ------------------------------------------------------------------ executor semantics

class _Approver:
    def decide(self, conductor, run, task):
        return {"approved": True}


def _wf(name, tasks, output=None, failure=None):
    d = {"name": name, "tasks": tasks, "outputParameters": output or {}}
    if failure:
        d["failureWorkflow"] = failure
    return d


def test_executor_semantics():
    calls = {"flaky": 0}

    def flaky(task):
        calls["flaky"] += 1
        if calls["flaky"] < 3:
            raise RuntimeError("transient")
        return {"n": calls["flaky"]}

    def terminal(task):
        raise NonRetryableException("bad config")

    workers = {"flaky": flaky, "terminal": terminal, "echo": lambda t: {"v": t.input_data.get("v")}}
    tds = {"flaky": {"retryCount": 2}, "terminal": {"retryCount": 5}, "echo": {"retryCount": 0}}
    defs = {
        "child": _wf("child", [{"name": "echo", "taskReferenceName": "e", "type": "SIMPLE", "inputParameters": {"v": "${workflow.input.v}"}}],
                     {"v": "${e.output.v}"}),
        "main": _wf("main", [
            {"name": "flaky", "taskReferenceName": "f", "type": "SIMPLE", "inputParameters": {}},
            {"name": "build", "taskReferenceName": "build", "type": "INLINE", "inputParameters": {
                "evaluatorType": "graaljs", "expression": "(function(){ return {tasks: [1,2].map(function(i){ return {name: 'child', "
                "taskReferenceName: 'c' + i, type: 'SUB_WORKFLOW', subWorkflowParam: {name: 'child', version: 1}}; }), "
                "inputs: {c1: {v: 'a'}, c2: {v: 'b'}}}; })()"}},
            {"name": "fork", "taskReferenceName": "fork", "type": "FORK_JOIN_DYNAMIC",
             "inputParameters": {"t": "${build.output.result.tasks}", "i": "${build.output.result.inputs}"},
             "dynamicForkTasksParam": "t", "dynamicForkTasksInputParamName": "i"},
            {"name": "fork_join", "taskReferenceName": "fork_join", "type": "JOIN", "joinOn": []},
            {"name": "loop", "taskReferenceName": "loop", "type": "DO_WHILE", "evaluatorType": "graaljs",
             "loopCondition": "(function(){ return $.loop.iteration < 3; })()", "inputParameters": {},
             "loopOver": [{"name": "echo", "taskReferenceName": "le", "type": "SIMPLE", "inputParameters": {"v": "${loop.output.iteration}"}}]},
            {"name": "sw", "taskReferenceName": "sw", "type": "SWITCH", "evaluatorType": "graaljs",
             "expression": "(function(){ return $.x > 2 ? 'big' : 'small'; })()", "inputParameters": {"x": "${le.output.v}"},
             "decisionCases": {"big": [{"name": "t", "taskReferenceName": "stop", "type": "TERMINATE", "inputParameters": {
                 "terminationStatus": "COMPLETED", "workflowOutput": {"status": "STOPPED", "join": "${fork_join.output}"}}}]}},
            {"name": "echo", "taskReferenceName": "never", "type": "SIMPLE", "inputParameters": {}},
        ]),
        "fails": _wf("fails", [{"name": "terminal", "taskReferenceName": "t", "type": "SIMPLE", "inputParameters": {}}],
                     failure="onfail"),
        "onfail": _wf("onfail", [], {"got": "${workflow.input.failureTaskId}", "wf": "${workflow.input.failedWorkflow.workflowName}"}),
    }
    c = LocalConductor(defs, workers, tds, _Approver())
    run = c.run("main", {}, "corr-1")
    assert run.status == "COMPLETED" and run.output["status"] == "STOPPED"
    assert calls["flaky"] == 3                                         # two retries, then success
    assert run.output["join"] == {"c1": {"v": "a", "subWorkflowId": run.output["join"]["c1"]["subWorkflowId"]},
                                  "c2": {"v": "b", "subWorkflowId": run.output["join"]["c2"]["subWorkflowId"]}}
    assert run.refs["loop"].outputData["iteration"] == 3 and "never" not in run.refs
    assert all(r.correlationId == "corr-1" for r in c.executions)     # children inherit the correlation id
    failed = c.run("fails", {}, "corr-2")
    assert failed.status == "FAILED" and "FAILED_WITH_TERMINAL_ERROR" in failed.reasonForIncompletion
    assert failed.tasks[0].retryCount == 0                             # NonRetryableException: no retries
    handler = c.executions[-1]
    assert handler.workflowName == "onfail" and handler.output["wf"] == "fails" and handler.correlationId == "corr-2"


def test_real_definitions_load_into_the_executor():
    defs, tds = load_defs(build.OUT)
    assert set(defs) == EXPECTED and set(tds) == TASK_DEFS
