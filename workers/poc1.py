"""POC 1: event routing and governance (poc1_orchestrator) and the wave runner
(poc1_execute_plan)."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from conductor.client.worker.worker_task import worker_task

from agents.llm import PlaybookSuggestion
from backend.rules import match_playbook
from workers.common import I, contract, digest, env, llm, wf_id

DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
OK_ITEM = ("MIGRATED", "RECOVERED")


# ------------------------------------------------------------------ poc1_orchestrator

@worker_task(task_definition_name="poc1_receive_event")
def receive_event(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    created = store.ensure_merger()
    ctx = inp.get("context") or {}
    event_type = inp.get("eventType") or "UNKNOWN"
    event_id = ctx.get("eventId") or f"evt-{digest({'t': event_type, 'p': inp.get('payload')})}"
    seen = [a for a in store.audit_trail() if a["event_type"] == "EVENT_PROCESSED" and a["subject"] == event_id]
    duplicate = bool(seen) and not ctx.get("rerun")
    store.audit("EVENT_RECEIVED", ctx.get("requestedBy") or "event-source", subject=event_id, workflow_id=wf_id(task),
                details={"eventType": event_type, "duplicate": duplicate})
    if event_type in ("MERGER_ASSESSMENT", "MERGER_START") and not duplicate:
        store.set_merger_status("ASSESSING")
    return {"eventId": event_id, "eventType": event_type, "duplicate": duplicate, "mergerRegistered": created,
            "correlationId": cfg.id, "payload": inp.get("payload") or {}}


@worker_task(task_definition_name="poc1_match_playbook")
def match(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    hit = match_playbook(cfg.rules, inp["eventType"])
    policy = {"plan_sign_off_at_or_above": cfg.migration.plan_sign_off_at_or_above,
              "require_change_board": cfg.migration.require_change_board, "allow_fallback": cfg.migration.allow_fallback,
              "max_repair_rounds": cfg.reconciliation.max_repair_rounds}
    if not hit:
        return {"matched": False, "playbook": None, "ruleId": None, "policy": policy}
    return {"matched": True, "playbook": hit["playbook"], "ruleId": hit["rule_id"], "policy": policy}


@worker_task(task_definition_name="poc1_suggest_playbook")
def suggest(task) -> dict:
    """Only for event types the routing rules do not know. A person always reviews it."""
    inp = I(task)
    cfg, store = env(task)
    client = llm(cfg, store)
    allowed = cfg.rules.get("allowed_playbooks", ["MANUAL"])
    if not client.enabled("event_routing"):
        return {"playbook": "MANUAL", "confidence": 0.0, "rationale": "No LLM configured; unknown events go to a person.",
                "generatedBy": "none"}
    res = client.complete_json("event_routing", "event_routing", {"allowed": allowed, "event": inp.get("event") or {}}, PlaybookSuggestion)
    if not res.ok or res.data["playbook"] not in allowed:
        return {"playbook": "MANUAL", "confidence": 0.0, "rationale": res.error or "suggestion outside the allowed playbooks",
                "generatedBy": f"llm:{res.provider}"}
    return {**res.data, "generatedBy": f"llm:{res.provider}", "llm": res.meta()}


def merger_final_status(results: dict, store) -> tuple[str, list[str]]:
    assess, govern, execute = results.get("assess") or {}, results.get("govern") or {}, results.get("execute") or {}
    notes = []
    if assess.get("status") == "BLOCKED":
        return "BLOCKED", ["Architecture review did not approve the plan"]
    if not assess.get("status"):
        return "FAILED", ["Stack assessment did not complete"]
    if govern.get("status") == "REJECTED":
        return "BLOCKED", ["Governance rejected the plan"]
    status = execute.get("status")
    if status is None:
        return "FAILED", [f"Plan execution did not complete: {results.get('executeError') or 'no result'}"]
    if status == "ROLLED_BACK":
        return "ROLLED_BACK", execute.get("evidence", [])[:3]
    if status in ("BLOCKED", "STOPPED"):
        return "BLOCKED", execute.get("evidence", [])[:3]
    open_ex = store.discrepancies("EXCEPTION") + store.discrepancies("NEEDS_REPAIR")
    accepted = store.discrepancies("ACCEPTED")
    bad_items = [i for i in store.items() if i["status"] not in OK_ITEM + ("PLANNED",)]
    if status == "COMPLETED_WITH_EXCEPTIONS" or open_ex or accepted or bad_items:
        if open_ex:
            notes.append(f"{len(open_ex)} reconciliation discrepancies still open")
        if accepted:
            notes.append(f"{len(accepted)} reconciliation exceptions accepted by the recon team")
        if bad_items:
            notes.append("Items not fully migrated: " + ", ".join(f"{i['system_id']} {i['status']}" for i in bad_items))
        return "COMPLETED_WITH_EXCEPTIONS", notes
    return "COMPLETED", ["All waves closed and reconciled"]


@worker_task(task_definition_name="poc1_finalize")
def finalize(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    playbook = inp.get("playbook")
    results = inp.get("results") or {}
    if playbook == "MERGER_MIGRATION":
        final, notes = merger_final_status(results, store)
        plan_id = (results.get("assess") or {}).get("recommendedAction", {}).get("planId")
        if plan_id:
            store.set_plan_status(plan_id, {"COMPLETED": "COMPLETED", "COMPLETED_WITH_EXCEPTIONS": "COMPLETED_WITH_EXCEPTIONS",
                                            "ROLLED_BACK": "ROLLED_BACK", "BLOCKED": "BLOCKED", "FAILED": "FAILED"}[final])
        store.set_merger_status(final, final=True)
        from backend.reporting import build_report
        report = build_report(store)
        store.save_report(final, report["summary"])
        evidence = notes + report["summary"]["headline"]
        risk = {"COMPLETED": "LOW", "COMPLETED_WITH_EXCEPTIONS": "MEDIUM"}.get(final, "HIGH")
        out = contract(cfg.id, final, risk, evidence, "FOLLOW_UP" if final != "COMPLETED" else "NONE",
                       playbook=playbook, mergerStatus=final, followUps=report["summary"]["follow_ups"])
    else:
        sub = next((v for k, v in results.items() if isinstance(v, dict) and v.get("status")), {}) or {}
        status = sub.get("status") or ("MANUAL_REVIEW" if playbook == "MANUAL" else "NO_RESULT")
        out = contract(cfg.id, status, sub.get("risk", "MEDIUM"), sub.get("evidence", []) or [f"Playbook {playbook} finished"],
                       sub.get("recommendedAction", {}).get("type", "NONE"), playbook=playbook)
    store.audit("EVENT_PROCESSED", "poc1_orchestrator", subject=inp.get("eventId"), workflow_id=wf_id(task),
                details={"playbook": playbook, "status": out["status"]})
    return out


# ------------------------------------------------------------------ poc1_execute_plan

def _in_window(cfg) -> tuple[bool, str]:
    if not cfg.migration.enforce_cutover_window:
        return True, "cutover window not enforced (migration.enforce_cutover_window=false)"
    for w in cfg.migration.cutover_windows:
        now = dt.datetime.now(ZoneInfo(w.timezone))
        if DAYS[now.weekday()] in w.days and w.start <= now.strftime("%H:%M") < w.end:
            return True, f"inside window {w.days} {w.start}-{w.end} {w.timezone}"
    return False, "outside every configured cutover window"


@worker_task(task_definition_name="poc1_prepare_wave")
def prepare_wave(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    plan = store.plan(inp["planId"])
    n = int(inp["iteration"])
    if n == 1:
        store.set_plan_status(plan["plan_id"], "EXECUTING")
        store.set_merger_status("EXECUTING")
    wave = plan["waves"][n - 1]
    ok, why = _in_window(cfg)
    store.update_wave(wave["wave_id"], status="AWAITING_APPROVAL")
    items = [{"item_id": i["item_id"], "system_id": i["system_id"], "action": i["action"], "item_kind": i["item_kind"],
              "risk_level": i["risk_level"]} for i in wave["items"]]
    return {"wave": {"wave_id": wave["wave_id"], "wave_number": wave["wave_number"], "name": wave["name"],
                     "risk_level": wave["risk_level"], "reconcile_entities": wave["reconcile_entities"],
                     "required_approvals": wave["required_approvals"], "items": items},
            "waveCount": len(plan["waves"]), "windowOk": ok, "window": why, "acquirer": plan["acquirer"], "acquired": plan["acquired"],
            "approvalDetails": {"wave": wave["wave_number"], "name": wave["name"], "risk": wave["risk_level"],
                                "items": [f"{i['system_id']} {i['action']} ({i['item_kind']}, risk {i['risk_level']})" for i in wave["items"]],
                                "reconcile": wave["reconcile_entities"], "cutoverWindow": why}}


@worker_task(task_definition_name="poc1_start_wave")
def start_wave(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    wave, approval = inp["wave"], inp.get("approval") or {}
    if not inp.get("windowOk"):
        store.update_wave(wave["wave_id"], status="WAITING_FOR_WINDOW", outcome=inp.get("window"))
        return {"go": False, "reason": f"Wave {wave['wave_number']}: {inp.get('window')}"}
    if not approval.get("approved"):
        store.update_wave(wave["wave_id"], status="REJECTED", outcome=approval.get("comment"))
        store.set_plan_status(inp["planId"], "BLOCKED")
        return {"go": False, "reason": f"Change board ({approval.get('by')}) did not approve wave {wave['wave_number']}: "
                                       f"{approval.get('comment') or approval.get('decision')}"}
    store.update_wave(wave["wave_id"], status="IN_PROGRESS", started_at=dt.datetime.now(dt.timezone.utc))
    store.audit("WAVE_STARTED", approval.get("by"), subject=wave["wave_id"], workflow_id=wf_id(task))
    return {"go": True, "reason": f"Approved by {approval.get('by')}"}


@worker_task(task_definition_name="poc1_collect_failures")
def collect_failures(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    wave = inp["wave"]
    by_item = {}
    for v in (inp.get("results") or {}).values():
        if isinstance(v, dict) and (v.get("recommendedAction") or {}).get("itemId"):
            by_item[v["recommendedAction"]["itemId"]] = v
    failures = []
    for it in wave["items"]:
        item = store.item(it["item_id"])
        if item["status"] in OK_ITEM:
            continue
        a = (by_item.get(it["item_id"]) or {}).get("recommendedAction") or {}
        failures.append({"itemId": item["item_id"], "systemId": item["system_id"],
                         "integrationId": (a.get("details") or {}).get("integration_id")
                         or (item["integrations"][0]["integration_id"] if item["integrations"] else None),
                         "errorCode": a.get("errorCode") or item["last_error_code"] or "UNKNOWN",
                         "httpStatus": a.get("httpStatus"), "message": a.get("message") or item["last_error"] or "did not finish",
                         "details": a.get("details") or {}, "sourceBank": inp["sourceBank"], "targetBank": inp["targetBank"],
                         "waveId": wave["wave_id"], "cutover": True})
    return {"failures": failures, "count": len(failures)}


@worker_task(task_definition_name="poc1_wave_health")
def wave_health(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    wave = inp["wave"]
    statuses = {it["item_id"]: store.item(it["item_id"])["status"] for it in wave["items"]}
    unresolved = [store.item(i)["system_id"] + f" ({s})" for i, s in statuses.items() if s not in OK_ITEM]
    healthy = not unresolved
    return {"healthy": healthy, "unresolved": unresolved, "statuses": statuses,
            "needsVerify": healthy and bool(wave.get("reconcile_entities")), "entities": wave.get("reconcile_entities") or []}


@worker_task(task_definition_name="poc1_wave_verdict")
def wave_verdict(task) -> dict:
    inp = I(task)
    wave, health, verify = inp["wave"], inp.get("health") or {}, inp.get("verify") or {}
    if not health.get("healthy"):
        return {"pass": False, "reason": "Could not heal: " + ", ".join(health.get("unresolved", []))}
    if wave.get("reconcile_entities") and verify.get("status") != "MATCHED":
        return {"pass": False, "reason": f"Reconciliation ended {verify.get('status')} after repairs: "
                                         + "; ".join((verify.get("evidence") or [])[-3:])}
    return {"pass": True, "reason": "All items migrated" + (" and reconciled" if wave.get("reconcile_entities") else "")}


@worker_task(task_definition_name="poc1_close_wave")
def close_wave(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    wave = inp["wave"]
    accepted = bool(inp.get("acceptedWithExceptions"))
    status = "CLOSED_WITH_EXCEPTIONS" if accepted else "CLOSED"
    decision = inp.get("decision") or {}
    outcome = inp.get("reason") or ""
    if accepted:
        outcome = f"Accepted with exceptions by {decision.get('by')}: {decision.get('comment') or ''} ({outcome})"
    store.update_wave(wave["wave_id"], status=status, closed_at=dt.datetime.now(dt.timezone.utc), outcome=outcome)
    store.audit(f"WAVE_{status}", decision.get("by") or "poc1_execute_plan", subject=wave["wave_id"], workflow_id=wf_id(task))
    w = store.wave(wave["wave_id"])
    ev = [f"Wave {wave['wave_number']} ({wave['name']}) {status.lower().replace('_', ' ')}: "
          + ", ".join(f"{i['system_id']} {i['status']}" for i in w["items"])]
    if (inp.get("verify") or {}).get("status"):
        ev.append(f"Reconciliation: {inp['verify']['status']}")
    return contract(cfg.id, "WAVE_" + status, wave["risk_level"], ev, "NONE", waveId=wave["wave_id"])


@worker_task(task_definition_name="poc1_summarise_execution")
def summarise_execution(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    plan = store.plan(inp["planId"])
    waves = plan["waves"]
    statuses = [w["status"] for w in waves]
    if all(s == "CLOSED" for s in statuses):
        status = "PLAN_EXECUTED"
    elif all(s in ("CLOSED", "CLOSED_WITH_EXCEPTIONS") for s in statuses):
        status = "COMPLETED_WITH_EXCEPTIONS"
    else:
        status = "INCOMPLETE"
    ev = [f"Wave {w['wave_number']} ({w['name']}): {w['status']}" for w in waves]
    return {**contract(cfg.id, status, plan["risk_level"], ev, "NONE" if status == "PLAN_EXECUTED" else "FOLLOW_UP",
                       planId=plan["plan_id"]),
            "waves": [{"wave": w["wave_number"], "status": w["status"], "items": len(w["items"])} for w in waves]}
