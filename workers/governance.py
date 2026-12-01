"""shared_governance and the approval plumbing used by every HUMAN gate.

Every human gate in every workflow is three tasks:
  governance_open_approval   records a PENDING approval (who, what, until when)
  <prefix>_human             Orkes HUMAN task (or WAIT on OSS Conductor); the workflow pauses here
  governance_record_decision records the decision (approver, comment, edits, time) and returns it

Decisions are made by people. Deterministic policies (backend/rules.py:
governance_evaluate) decide whether a person is needed at all.
"""
from __future__ import annotations

from conductor.client.worker.worker_task import worker_task

from agents.llm import GovernanceSummary
from backend.rules import governance_evaluate
from workers.common import I, contract, env, llm, wf_id


@worker_task(task_definition_name="governance_open_approval")
def open_approval(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    group = inp["group"]
    if group not in cfg.approvals.groups:
        group = cfg.exception_handling.escalation_group
    subject_id = str(inp.get("subjectId") or "")
    approval_id = f"{wf_id(task)}:{inp['taskRef']}:{subject_id}"[:160]
    rec = store.open_approval(approval_id=approval_id, workflow_id=wf_id(task), workflow_name=inp.get("workflowName"),
                              task_ref=inp["taskRef"], subject_type=inp["subjectType"], subject_id=subject_id or None,
                              group=group, title=inp["title"], details=inp.get("details") or {})
    chain, g = [group], group
    while cfg.approvals.groups.get(g) and cfg.approvals.groups[g].escalate_to:
        g = cfg.approvals.groups[g].escalate_to
        chain.append(g)
    return {"approvalId": approval_id, "group": group, "assignees": cfg.group_members(group), "escalationChain": chain,
            "dueAt": rec["due_at"], "status": rec["status"], "title": inp["title"]}


@worker_task(task_definition_name="governance_record_decision")
def record_decision(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    approval_id = inp["approvalId"]
    rec = store.approval(approval_id)
    human = inp.get("human") or {}
    if rec and rec["status"] == "PENDING":
        # Completed directly in the Orkes UI / API rather than through the approval service.
        by = human.get("by") or human.get("approver") or "unknown"
        approved = human.get("approved") is True or str(human.get("decision", "")).upper() == "APPROVED"
        try:
            rec = store.decide_approval(approval_id, approved=approved, by=by, comment=human.get("comment", ""),
                                        edits=human.get("edits") or [], channel="ORKES_HUMAN_TASK")
        except PermissionError as e:
            rec = store.decide_approval(approval_id, approved=False, by="system:policy",
                                        comment=f"Decision ignored: {e}", channel="ORKES_HUMAN_TASK")
    approved = rec["status"] == "APPROVED"
    return {"approvalId": approval_id, "approved": approved, "decision": rec["status"], "by": rec["decided_by"],
            "comment": rec["decision_comment"] or "", "edits": rec["edits"] or [], "decidedAt": rec["decided_at"],
            "escalationLevel": rec["escalation_level"], "group": rec["approval_group"]}


@worker_task(task_definition_name="governance_evaluate")
def evaluate(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    plan = store.plan(inp["planId"])
    if plan is None:
        return {"verdict": "REJECT", "groups": [], "findings": [f"plan {inp['planId']} not found"], "risk": "HIGH"}
    out = governance_evaluate(plan, cfg)
    store.audit("GOVERNANCE_EVALUATED", "policy-engine", subject=plan["plan_id"], workflow_id=wf_id(task), details=out)
    return {**out, "risk": plan["risk_level"], "group": (out["groups"] or ["program-owner"])[0],
            "planSummary": {"waves": len(plan["waves"]), "items": sum(len(w["items"]) for w in plan["waves"]),
                            "risk": plan["risk_level"], "retained": len(plan.get("retained", [])),
                            "effortDays": plan.get("effort_days")}}


@worker_task(task_definition_name="governance_summarize_evidence")
def summarize(task) -> dict:
    """Optional LLM briefing for the approver. Never changes the verdict."""
    inp = I(task)
    cfg, store = env(task)
    client = llm(cfg, store)
    if not client.enabled("governance_summary"):
        return {"summary": " ".join(inp.get("findings") or []), "keyRisks": [], "generatedBy": "deterministic"}
    res = client.complete_json("governance_summary", "governance_summary",
                               {"findings": inp.get("findings") or [], "plan": inp.get("planSummary") or {}}, GovernanceSummary)
    if not res.ok:
        return {"summary": " ".join(inp.get("findings") or []), "keyRisks": [], "generatedBy": "deterministic",
                "llmError": res.error}
    return {"summary": res.data["summary"], "keyRisks": res.data["key_risks"], "generatedBy": f"llm:{res.provider}",
            "llm": res.meta()}


@worker_task(task_definition_name="governance_decide")
def decide(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    ev = inp["evaluation"]
    approval = inp.get("approval") or {}
    plan_id = inp["planId"]
    if ev["verdict"] == "REJECT":
        status = "REJECTED"
    elif ev["verdict"] == "AUTO":
        status = "AUTO"
    else:
        status = "APPROVED" if approval.get("approved") else "REJECTED"
    store.set_plan_status(plan_id, "APPROVED" if status in ("AUTO", "APPROVED") else "REJECTED")
    evidence = list(ev["findings"])
    if ev["verdict"] == "APPROVE":
        evidence.append(f"Sign-off by {approval.get('by')}: {approval.get('decision')}"
                        + (f" ({approval['comment']})" if approval.get("comment") else ""))
    store.audit("PLAN_GOVERNANCE_DECISION", approval.get("by") or "policy-engine", subject=plan_id, workflow_id=wf_id(task),
                details={"status": status, "verdict": ev["verdict"]})
    return contract(cfg.id, status, ev.get("risk", "LOW"), evidence,
                    "EXECUTE_PLAN" if status in ("AUTO", "APPROVED") else "REPLAN", planId=plan_id,
                    approvedBy=approval.get("by"), verdict=ev["verdict"])
