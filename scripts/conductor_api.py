"""Minimal Orkes / Conductor REST client used by the scripts and the control API.

Orkes needs an application access key (Applications > create key) in
CONDUCTOR_AUTH_KEY / CONDUCTOR_AUTH_SECRET; a UI login does not work for the
API. A local open-source Conductor needs no key.

NOTE: written against the public Conductor/Orkes REST API. It has not been run
against an Orkes cluster from this repository's build machine (no credentials
were available); see docs/ORKES_INTEGRATION.md for what to verify first.
"""
from __future__ import annotations

import os

import httpx

from scripts.env import load_env

load_env()


class Conductor:
    def __init__(self):
        self.base = os.getenv("CONDUCTOR_SERVER_URL", "http://localhost:8080/api").rstrip("/")
        self.http = httpx.Client(timeout=30)
        key, secret = os.getenv("CONDUCTOR_AUTH_KEY"), os.getenv("CONDUCTOR_AUTH_SECRET")
        if key and secret:
            r = self.http.post(f"{self.base}/token", json={"keyId": key, "keySecret": secret})
            r.raise_for_status()
            self.http.headers["X-Authorization"] = r.json()["token"]

    def call(self, method, path, **kwargs):
        r = self.http.request(method, f"{self.base}{path}", **kwargs)
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:500]}")
        return r.json() if r.content and "json" in r.headers.get("content-type", "") else r.text

    # ---- metadata
    def register_task_defs(self, defs):
        return self.call("POST", "/metadata/taskdefs", json=defs)

    def update_task_def(self, d):
        return self.call("PUT", "/metadata/taskdefs", json=d)

    def put_workflows(self, defs):
        return self.call("PUT", "/metadata/workflow", json=defs)

    def put_human_template(self, template):
        """Orkes only: user form used by the HUMAN approval tasks."""
        return self.call("POST", "/human/template", params={"newVersion": "false"}, json=template)

    # ---- executions
    def start(self, name, body, correlation_id):
        return self.call("POST", f"/workflow/{name}", params={"correlationId": correlation_id}, json=body)

    def workflow(self, workflow_id):
        return self.call("GET", f"/workflow/{workflow_id}", params={"includeTasks": "true"})

    def by_correlation(self, name, correlation_id):
        return self.call("GET", f"/workflow/{name}/correlated/{correlation_id}",
                         params={"includeClosed": "true", "includeTasks": "false"})

    def complete_task(self, workflow_id, task_id, output):
        return self.call("POST", "/tasks", json={"workflowInstanceId": workflow_id, "taskId": task_id,
                                                  "status": "COMPLETED", "outputData": output})

    def complete_approval(self, workflow_id: str, task_ref: str, output: dict):
        """Complete the pending HUMAN (Orkes) or WAIT (OSS) approval task `task_ref` of a workflow."""
        wf = self.workflow(workflow_id)
        task = next((t for t in reversed(wf.get("tasks", [])) if t["referenceTaskName"].split("__")[0] == task_ref
                     and t["status"] in ("IN_PROGRESS", "SCHEDULED")), None)
        if task is None:
            raise RuntimeError(f"no pending task {task_ref} in workflow {workflow_id}")
        if task.get("taskType") == "HUMAN":
            # Orkes human-task API: claim (unless already claimed), then complete with the form output.
            ht = self.call("GET", f"/human/tasks/{task['taskId']}")
            if ht.get("state") != "IN_PROGRESS":
                self.call("POST", f"/human/tasks/{task['taskId']}/claim", params={"overrideAssignment": "true"})
            return self.call("POST", f"/human/tasks/{task['taskId']}/update", params={"complete": "true"}, json=output)
        return self.complete_task(workflow_id, task["taskId"], output)

    def tree(self, workflow_id, depth=0):
        """Yield (depth, workflow) for a workflow and all its sub-workflows."""
        wf = self.workflow(workflow_id)
        yield depth, wf
        for t in wf.get("tasks", []):
            child = t.get("subWorkflowId") or (t.get("outputData") or {}).get("subWorkflowId")
            if t.get("taskType") == "SUB_WORKFLOW" and child:
                yield from self.tree(child, depth + 1)
