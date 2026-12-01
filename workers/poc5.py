"""POC 5: diagnose a failed integration/migration item and recover it.

classify (rules) -> [unknown: LLM diagnosis, restricted to safe classes/actions]
-> recover by class -> health check -> RECOVERED
                                    -> FALLBACK  (traffic back to the old route, needs approval)
                                    -> ESCALATED (on-call person)

The LLM never executes anything. It can only choose from
self_heal.safe_actions, and an answer below self_heal.llm_min_confidence is
treated as unknown (escalated). Mapping changes and fallback always need a
person (self_heal.approval_required_actions).
"""
from __future__ import annotations

import time

from conductor.client.worker.worker_task import worker_task

from agents.llm import Diagnosis, MappingProposal
from backend.adapters.bank_client import BankAPIError
from backend.rules import classify_error
from backend.transform import entity_config
from workers.common import I, Transient, bank, contract, env, llm, raise_if_retryable, wf_id
from workers.migrate import run_data_migration, run_operation

LLM_CLASSES = ["AUTH", "MAPPING", "ROUTING", "DATA_SYNC", "TRANSIENT", "UNKNOWN"]
ACTION_FOR = {"AUTH": "REFRESH_CREDENTIAL", "MAPPING": "APPLY_MAPPING", "ROUTING": "REPOINT_ENDPOINT",
              "DATA_SYNC": "REPLAY_RECORDS", "TRANSIENT": "RETRY"}


def _incident(task) -> dict:
    return I(task).get("incident") or {}


@worker_task(task_definition_name="poc5_gather_context")
def gather_context(task) -> dict:
    cfg, store = env(task)
    inc = _incident(task)
    integration = inc.get("integrationId") or (inc.get("details") or {}).get("integration_id")
    item = store.item(inc["itemId"]) if inc.get("itemId") else None
    if not integration and item and item.get("integrations"):
        integration = item["integrations"][0]["integration_id"]
    logs, health = {}, {}
    for role in ("sourceBank", "targetBank"):
        b = inc.get(role)
        if not b:
            continue
        client = bank(cfg, b)
        ok, detail = client.is_healthy()
        health[b] = {"healthy": ok, "detail": detail}
        try:
            logs[b] = client.logs(integration_id=integration, limit=10) if ok else []
        except BankAPIError as e:
            logs[b] = [{"error": e.code}]
    previous = [h for h in store.heals() if inc.get("itemId") and h["item_id"] == inc["itemId"]]
    return {"integrationId": integration, "logs": logs, "health": health, "previousAttempts": len(previous),
            "itemStatus": item and item["status"], "itemKind": item and item["item_kind"]}


@worker_task(task_definition_name="poc5_classify")
def classify(task) -> dict:
    cfg, store = env(task)
    inc = _incident(task)
    hit = classify_error(cfg.rules, inc)
    if not hit:
        return {"known": False, "errorClass": "UNKNOWN", "action": "ESCALATE", "ruleId": None, "classifiedBy": "none",
                "needsApproval": True}
    return {"known": True, "errorClass": hit["error_class"], "action": hit["action"], "ruleId": hit["rule_id"],
            "matchedOn": hit["matched_on"], "classifiedBy": f"RULE:{hit['rule_id']}",
            "needsApproval": hit["action"] in cfg.self_heal.approval_required_actions}


@worker_task(task_definition_name="poc5_llm_diagnose")
def llm_diagnose(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    inc = _incident(task)
    client = llm(cfg, store)
    unknown = {"errorClass": "UNKNOWN", "action": "ESCALATE", "accepted": False}
    if not (cfg.self_heal.allow_llm_diagnosis and client.enabled("failure_diagnosis")):
        return {**unknown, "classifiedBy": "none", "diagnosis": "No LLM configured; unknown errors go to a person."}
    ctx = inp.get("context") or {}
    res = client.complete_json("failure_diagnosis", "failure_diagnosis",
                               {"classes": LLM_CLASSES, "actions": cfg.self_heal.safe_actions + ["ESCALATE"],
                                "incident": {k: inc.get(k) for k in ("systemId", "integrationId", "errorCode", "httpStatus", "message", "details")},
                                "logs": ctx.get("logs") or {}, "health": ctx.get("health") or {}}, Diagnosis)
    if not res.ok:
        return {**unknown, "classifiedBy": f"llm:{res.provider}", "diagnosis": f"LLM unusable: {res.error}", "llm": res.meta()}
    d = res.data
    allowed = (d["error_class"] in ACTION_FOR and d["action"] == ACTION_FOR[d["error_class"]]
               and d["action"] in cfg.self_heal.safe_actions and d["confidence"] >= cfg.self_heal.llm_min_confidence)
    store.audit("LLM_DIAGNOSIS", f"llm:{res.provider}", subject=inc.get("itemId"), workflow_id=wf_id(task),
                details={**d, "accepted": allowed})
    if not allowed:
        return {**unknown, "classifiedBy": f"llm:{res.provider}", "diagnosis": d["diagnosis"], "llmSuggestion": d,
                "llm": res.meta(), "why": "suggestion outside the safe action list or below the confidence threshold"}
    return {"errorClass": d["error_class"], "action": d["action"], "accepted": True, "confidence": d["confidence"],
            "classifiedBy": f"llm:{res.provider}", "diagnosis": d["diagnosis"], "llm": res.meta()}


@worker_task(task_definition_name="poc5_retry_backoff")
def retry_backoff(task) -> dict:
    """TRANSIENT: wait with exponential backoff; the health check then retries the operation."""
    cfg, store = env(task)
    attempts = int(cfg.retry_policies.self_heal.get("transient_max_attempts", 3))
    base = float(cfg.retry_policies.self_heal.get("backoff_seconds", 1))
    inc = _incident(task)
    for n in range(attempts):
        ok = all(bank(cfg, inc[r]).is_healthy()[0] for r in ("sourceBank", "targetBank") if inc.get(r))
        if ok:
            return {"applied": True, "message": f"Endpoints healthy after {n} backoff wait(s)", "waits": n}
        time.sleep(base * (2 ** n))
    return {"applied": True, "message": f"Endpoints still unhealthy after {attempts} waits; retrying anyway", "waits": attempts}


@worker_task(task_definition_name="poc5_refresh_credential")
def refresh_credential(task) -> dict:
    """AUTH: rotate the integration credential using the client secret held in
    the secret store (Orkes secret / environment; never in the workflow)."""
    inp = I(task)
    cfg, store = env(task)
    inc = _incident(task)
    integration = inp.get("integrationId") or inc.get("integrationId")
    secret = cfg.self_heal.secret_refs.get(integration or "", "")
    if not secret:
        return {"applied": False, "message": f"No secret reference configured for {integration}"}
    try:
        bank(cfg, inc["targetBank"]).rotate_credential(integration, secret)
    except BankAPIError as e:
        return {"applied": False, "message": f"Credential refresh failed: HTTP {e.status} {e.code} {e.message}",
                "errorCode": e.code}
    store.audit("CREDENTIAL_ROTATED", "poc5", subject=integration, workflow_id=wf_id(task))
    return {"applied": True, "message": f"Refreshed the credential for {integration} from the secret store"}


@worker_task(task_definition_name="poc5_repoint_endpoint")
def repoint_endpoint(task) -> dict:
    """ROUTING: use the endpoint planned for the target (from the plan), which needs no approval."""
    inp = I(task)
    cfg, store = env(task)
    inc = _incident(task)
    item = store.item(inc["itemId"])
    integration = inp.get("integrationId") or inc.get("integrationId")
    planned = next((i.get("target_endpoint") for i in item.get("integrations", []) if i["integration_id"] == integration), None)
    if not planned:
        return {"applied": False, "message": f"The plan has no planned endpoint for {integration}"}
    details = dict(item.get("details") or {})
    details["endpoint_overrides"] = {**details.get("endpoint_overrides", {}), integration: planned}
    store.update_item(item["item_id"], details=details)
    return {"applied": True, "message": f"Repointed {integration} to the planned endpoint {planned}"}


@worker_task(task_definition_name="poc5_propose_mapping")
def propose_mapping(task) -> dict:
    """MAPPING: find the candidate mapping in the merger's mapping file, else ask
    the LLM. Either way the proposal is only PROPOSED until a person approves."""
    cfg, store = env(task)
    inc = _incident(task)
    det = inc.get("details") or {}
    entity, field = det.get("entity"), det.get("field")
    candidate = None
    if entity and entity in cfg.mappings.get("entities", {}):
        candidate = next((f for f in entity_config(cfg.mappings, entity)["fields"] if f["target"] == field), None)
    if candidate and candidate.get("transform"):
        proposal = {"entity": entity, "field": field, "transform": candidate["transform"], "params": candidate.get("params", {}),
                    "origin": "CONFIG", "rationale": f"Mapping file defines {candidate['transform']} {candidate.get('params', {})} "
                                                     f"for {entity}.{field}; it was inactive pending approval."}
    else:
        client = llm(cfg, store)
        res = client.complete_json("failure_diagnosis", "mapping_proposal", {"error": det}, MappingProposal)
        if not res.ok or res.data["confidence"] < cfg.self_heal.llm_min_confidence * 0.8:
            return {"found": False, "proposal": None, "message": f"No mapping candidate for {entity}.{field}"}
        proposal = {"entity": entity, "field": field, "transform": res.data["transform"], "params": res.data["params"],
                    "origin": "LLM_PROPOSAL", "rationale": res.data["rationale"], "llm": res.meta()}
    store.set_mapping_status(entity, field, "PROPOSED", origin=proposal["origin"] if proposal["origin"] != "CONFIG" else None)
    sample = det.get("sample_value")
    return {"found": True, "proposal": proposal,
            "message": f"Proposed {proposal['transform']} {proposal['params']} for {entity}.{field} (sample value {sample!r})"}


@worker_task(task_definition_name="poc5_apply_mapping")
def apply_mapping(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    p = inp.get("proposal") or {}
    approval = inp.get("approval") or {}
    if not p:
        return {"applied": False, "message": "Nothing to apply"}
    if not approval.get("approved"):
        store.set_mapping_status(p["entity"], p["field"], "REJECTED", approved_by=approval.get("by"),
                                 approval_id=approval.get("approvalId"))
        return {"applied": False, "message": f"Mapping change rejected by {approval.get('by')}"}
    store.set_mapping_status(p["entity"], p["field"], "ACTIVE", approved_by=approval.get("by"), approval_id=approval.get("approvalId"),
                             params=p.get("params"))
    return {"applied": True, "message": f"Mapping {p['entity']}.{p['field']} activated (approved by {approval.get('by')})"}


@worker_task(task_definition_name="poc5_replay_records")
def replay_records(task) -> dict:
    """DATA_SYNC: replay specific records through the same idempotent ingest path."""
    cfg, store = env(task)
    inc = _incident(task)
    repairs = (inc.get("details") or {}).get("repairs") or []
    if not repairs:
        return {"applied": False, "message": "No records to replay"}
    by_item: dict[str, dict[str, list[str]]] = {}
    for r in repairs:
        by_item.setdefault(r["itemId"], {}).setdefault(r["entity"], []).extend(r["sourceKeys"])
    counts = []
    for item_id, keys in by_item.items():
        item = store.item(item_id)
        out = run_data_migration(cfg, store, item, inc["sourceBank"], inc["targetBank"], only_keys=keys, actor="poc5_replay")
        if not out["ok"]:
            return {"applied": False, "message": f"Replay failed: {out['errorCode']} {out['message']}"}
        counts += [f"{v['written']} {e}" for e, v in out["migrated"].items()]
    return {"applied": True, "message": "Replayed " + ", ".join(counts), "repairs": repairs}


@worker_task(task_definition_name="poc5_health_check")
def health_check(task) -> dict:
    """Re-run the failed operation (idempotent) and check both endpoints."""
    cfg, _ = env(task)
    out = _health(task)
    return {**out, "allowFallback": cfg.migration.allow_fallback, "onCallGroup": cfg.self_heal.on_call_group}


def _health(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    inc = _incident(task)
    cls = inp.get("errorClass")
    recovery = inp.get("recovery") or {}
    http = inp.get("httpCheck") or {}
    if http and isinstance(http.get("response"), dict) and http["response"].get("statusCode", 200) >= 400:
        return {"healthy": False, "message": f"HTTP health check returned {http['response'].get('statusCode')}"}
    if cls == "UNKNOWN":
        return {"healthy": False, "message": "No recovery was attempted for an unknown error"}
    if recovery and recovery.get("applied") is False:
        return {"healthy": False, "message": f"Recovery not applied: {recovery.get('message')}"}
    if cls == "DATA_SYNC":
        tgt = bank(cfg, inc["targetBank"])
        tag = cfg.mappings["source_system_tag"]
        missing = []
        for r in (inc.get("details") or {}).get("repairs") or []:
            ecfg = entity_config(cfg.mappings, r["entity"])
            base = ecfg["base_entity"]
            present = {x["source_ref"] for x in tgt.iter_records(base, source_system=tag, source_ref_from=min(r["sourceKeys"]),
                                                                 source_ref_to=max(r["sourceKeys"]))}
            missing += [k for k in r["sourceKeys"] if k not in present]
        return {"healthy": not missing, "message": "All replayed records present in the target" if not missing
                else f"{len(missing)} records still missing", "stillMissing": missing}
    item = store.item(inc["itemId"]) if inc.get("itemId") else None
    if item is None:
        return {"healthy": False, "message": "No migration item to retry"}
    # TRANSIENT failures get retry_policies.self_heal.transient_max_attempts tries with
    # exponential backoff; every other class gets one retry after its fix.
    attempts = int(cfg.retry_policies.self_heal.get("transient_max_attempts", 3)) if cls == "TRANSIENT" else 1
    backoff = float(cfg.retry_policies.self_heal.get("backoff_seconds", 1))
    out, last = None, None
    for n in range(attempts):
        try:
            out = run_operation(cfg, store, item, inc["sourceBank"], inc["targetBank"], actor="poc5_retry")
            break
        except Transient as e:
            last = str(e)
            time.sleep(backoff * (2 ** n))
    if out is None:
        return {"healthy": False, "message": f"Retry hit a transient error {attempts} time(s): {last}"}
    if not out.get("ok"):
        return {"healthy": False, "message": f"Retry still fails: HTTP {out.get('httpStatus')} {out.get('errorCode')}: {out.get('message')}",
                "errorCode": out.get("errorCode")}
    store.update_item(item["item_id"], status="RECOVERED", last_error_code=None, last_error=None)
    ok = all(bank(cfg, inc[r]).is_healthy()[0] for r in ("sourceBank", "targetBank"))
    return {"healthy": ok, "message": f"{item['system_id']} succeeded on retry; endpoints {'healthy' if ok else 'unhealthy'}"}


@worker_task(task_definition_name="poc5_fallback")
def fallback(task) -> dict:
    """Move traffic back to the old (acquired bank) route. Only after approval."""
    inp = I(task)
    cfg, store = env(task)
    inc = _incident(task)
    approval = inp.get("approval") or {}
    if not approval.get("approved"):
        return {"applied": False, "message": f"Fallback not approved ({approval.get('by')})"}
    item = store.item(inc["itemId"])
    src, tgt = bank(cfg, inc["sourceBank"]), bank(cfg, inc["targetBank"])
    restored = []
    try:
        for integ in item.get("integrations", []):
            r = src.restore_route(integ["integration_id"], f"poc5_fallback:{approval.get('by')}", "fallback during cutover")
            if item["item_kind"] == "INTEGRATION":
                tgt.offboard_integration(integ["integration_id"])
            restored.append({"integration_id": integ["integration_id"], "endpoint": r["activeEndpoint"], "restored": r["restored"]})
        src.set_lifecycle(item["system_id"], "ACTIVE", None, "poc5_fallback")
    except BankAPIError as e:
        raise_if_retryable(e)
        return {"applied": False, "message": f"Fallback failed: {e.code} {e.message}"}
    store.update_item(item["item_id"], status="FALLBACK")
    store.audit("FALLBACK_EXECUTED", approval.get("by") or "poc5", subject=item["item_id"], workflow_id=wf_id(task),
                details={"restored": restored})
    return {"applied": True, "message": f"Traffic for {item['system_id']} is back on {inc['sourceBank']}'s routes", "restored": restored}


@worker_task(task_definition_name="poc5_outcome")
def outcome(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    inc = _incident(task)
    cls = inp.get("resolved") or {}
    health = inp.get("health") or {}
    fb = inp.get("fallback") or {}
    esc = inp.get("escalation") or inp.get("escalationAfterFallback") or {}
    recovery = inp.get("recovery") or {}
    if health.get("healthy"):
        status, action, risk = "RECOVERED", "NONE", "LOW"
    elif fb.get("applied"):
        status, action, risk = "FALLBACK", "ROLLBACK_DECISION", "HIGH"
    else:
        status, action, risk = "ESCALATED", "MANUAL_REVIEW", "HIGH"
    evidence = [f"{inc.get('systemId') or inc.get('itemId')}: {inc.get('errorCode')} (HTTP {inc.get('httpStatus')}) "
                f"classified {cls.get('errorClass')} by {cls.get('classifiedBy')}"]
    for part in (recovery, health, fb):
        if part.get("message"):
            evidence.append(part["message"])
    if esc:
        evidence.append(f"Escalated to {esc.get('group')}: {esc.get('decision')} by {esc.get('by')}"
                        + (f" ({esc['comment']})" if esc.get("comment") else ""))
    repairs = (inc.get("details") or {}).get("repairs") or []
    item_ref = inc.get("itemId") or (repairs[0]["itemId"] if repairs else None)
    store.save_heal(workflow_id=wf_id(task), item_id=item_ref, integration_id=inp.get("integrationId"),
                    error_code=inc.get("errorCode"), error_class=cls.get("errorClass", "UNKNOWN"),
                    classified_by=cls.get("classifiedBy", "none"), action=cls.get("action", "ESCALATE"), outcome=status,
                    approval_id=(inp.get("approval") or {}).get("approvalId") or esc.get("approvalId"),
                    details={"evidence": evidence, "diagnosis": cls.get("diagnosis")})
    if status == "ESCALATED" and inc.get("itemId") and store.item(inc["itemId"]):
        store.update_item(inc["itemId"], status="ESCALATED")
    store.audit(f"SELF_HEAL_{status}", "poc5", subject=inc.get("itemId"), workflow_id=wf_id(task), details={"evidence": evidence})
    return contract(cfg.id, status, risk, evidence, action, itemId=inc.get("itemId"), systemId=inc.get("systemId"),
                    errorClass=cls.get("errorClass"), fix=cls.get("action"), resolvedByPerson=bool(esc.get("approved")))
