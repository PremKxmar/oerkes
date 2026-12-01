"""failure_to_event: turn a failed workflow into a standard orchestration event.

Registered as the failureWorkflow of the integration-facing workflows. Conductor
starts it with {workflowId, reason, failureStatus, failureTaskId, failedWorkflow}.

Routing:
  DUPLICATE      the same failure (workflowId + failed task) was already handled
  PARENT_HANDLES the failed run is a child of poc1_execute_plan, which already
                 hands failed items to POC 5 (avoids healing the same item twice)
  HUMAN          the failure came from a workflow that must never re-trigger
                 itself (exception_handling.never_retrigger)
  TRIGGER_POC1   everything else: start poc1_orchestrator with INTEGRATION_FAILURE
"""
from __future__ import annotations

import httpx
from conductor.client.worker.worker_task import worker_task

from workers.common import I, contract, env, log


@worker_task(task_definition_name="failure_normalize")
def normalize(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    store.ensure_merger()
    failed = inp.get("failedWorkflow") or {}
    name = failed.get("workflowName") or failed.get("workflowType") or inp.get("workflowName") or "unknown"
    wid = inp.get("workflowId") or failed.get("workflowId")
    parent = failed.get("parentWorkflowId")
    payload = (failed.get("input") or {}).get("payload") or {}
    item_id = payload.get("itemId")
    item = store.item(item_id) if item_id else None
    integration = (item or {}).get("integrations", [{}])[0].get("integration_id") if item and item.get("integrations") else None
    event_key = f"{wid}:{inp.get('failureTaskId') or 'workflow'}"
    if name in cfg.exception_handling.never_retrigger:
        route = "HUMAN"
    elif parent:
        route = "PARENT_HANDLES"
    else:
        route = "TRIGGER_POC1"
    event, is_new = store.record_failure_event(event_key, source_workflow=name, workflow_id=wid, parent_workflow_id=parent,
                                               failed_task=inp.get("failureTaskId"), integration_id=integration,
                                               reason=(inp.get("reason") or "")[:2000], routed_to=route,
                                               payload={"failureStatus": inp.get("failureStatus"), "itemId": item_id})
    if not is_new:
        route = "DUPLICATE"
    store.audit("WORKFLOW_FAILED", "failure_to_event", subject=wid, details={"workflow": name, "reason": inp.get("reason"),
                                                                             "route": route})
    url = cfg.exception_handling.failure_webhook_url
    delivered = False
    if url and route != "DUPLICATE":
        try:
            httpx.post(url, json={"eventType": "WORKFLOW_FAILED", "correlationId": cfg.id, "workflowId": wid,
                                  "workflowName": name, "reason": inp.get("reason")}, timeout=10).raise_for_status()
            delivered = True
        except httpx.HTTPError as e:
            log.warning("failure webhook not delivered: %s", e)
    incident = {"itemId": item_id, "systemId": (item or {}).get("system_id"), "integrationId": integration,
                "errorCode": "WORKFLOW_FAILED", "httpStatus": None, "message": inp.get("reason"),
                "details": {"failedWorkflow": name, "failedTask": inp.get("failureTaskId")},
                "sourceBank": payload.get("sourceBank") or cfg.target, "targetBank": payload.get("targetBank") or cfg.acquirer,
                "cutover": False}
    return {"route": route, "eventId": event["event_id"], "eventKey": event_key, "workflowName": name, "workflowId": wid,
            "incident": incident, "webhookDelivered": delivered}


@worker_task(task_definition_name="failure_outcome")
def outcome(task) -> dict:
    inp = I(task)
    cfg, _ = env(task)
    ev = inp.get("event") or {}
    poc1 = inp.get("poc1") or {}
    person = inp.get("person") or {}
    route = ev.get("route")
    evidence = [f"{ev.get('workflowName')} ({ev.get('workflowId')}) failed: {(ev.get('incident') or {}).get('message')}",
                f"Event {ev.get('eventId')} routed to {route}"]
    if poc1:
        evidence.append(f"poc1_orchestrator returned {poc1.get('status')}")
    if person:
        evidence.append(f"Acknowledged by {person.get('by')}: {person.get('decision')}")
    return contract(cfg.id, "EVENT_PUBLISHED" if route != "DUPLICATE" else "DUPLICATE_IGNORED", "HIGH", evidence,
                    "NONE" if route in ("DUPLICATE", "PARENT_HANDLES") else "INVESTIGATE", eventId=ev.get("eventId"),
                    route=route, handledBy=poc1.get("status"))
