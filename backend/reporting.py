"""Merger report assembled from the control-plane database.

Sections (also exposed one by one by the API and as CSV):
 inventory, comparison, overlaps, dependency_graph, recommendations, risk,
 plan, waves, approvals, execution, failed_integrations, self_healing,
 reconciliation, unresolved_discrepancies, rollbacks, audit_trail,
 workflow_executions, llm_usage, final_status
"""
from __future__ import annotations

import csv
import io
import json
from collections import Counter

from backend import inventory as inv
from backend.store import Store

SECTIONS = ["inventory", "comparison", "overlaps", "dependency_graph", "recommendations", "risk", "plan", "waves", "approvals",
            "execution", "failed_integrations", "self_healing", "reconciliation", "unresolved_discrepancies", "rollbacks",
            "audit_trail", "workflow_executions", "llm_usage", "final_status"]


def build_report(store: Store) -> dict:
    merger = store.merger() or {}
    systems = store.normalized_systems()
    edges = store.dependency_edges()
    assessments = store.assessments()
    plan = store.plan()
    items = store.items()
    approvals = store.approvals()
    heals = store.heals()
    runs = store.recon_runs()
    open_disc = store.discrepancies("EXCEPTION") + store.discrepancies("NEEDS_REPAIR")
    accepted = store.discrepancies("ACCEPTED")
    executions = store.executions()
    llm_calls = store.llm_calls()
    with store.session() as s:
        from sqlalchemy import select

        from backend import models as cm
        rollbacks = [{c.name: getattr(r, c.name) for c in r.__table__.columns}
                     for r in s.scalars(select(cm.RollbackRecord).where(cm.RollbackRecord.merger_id == store.mid)).all()]
    acquired = [a for a in assessments if a["bank_id"] == store.cfg.target]
    risk_dist = Counter(a["risk_level"] for a in acquired)
    rec_dist = Counter(a["recommendation"] for a in acquired)
    by_decider = Counter(a["decided_by"] for a in acquired)
    waves = (plan or {}).get("waves", [])
    failed = [i for i in items if i["last_error_code"] or i["status"] not in ("MIGRATED", "RECOVERED", "PLANNED")]
    heals_by_outcome = Counter(h["outcome"] for h in heals)

    follow_ups = []
    for r in (plan or {}).get("retained", []):
        follow_ups.append(f"{r['system_id']} retained: {r['reason']}")
    for d in open_disc[:20]:
        follow_ups.append(f"Open discrepancy {d['entity']} {d['business_key']} ({d['classification']})")
    for h in heals:
        if h["outcome"] == "RECOVERED":
            follow_ups.append(f"Fix the root cause of {h['error_code']} on {h['item_id']} before the next merger")
    for i in items:
        if i["status"] in ("MIGRATED", "RECOVERED") and i["action"] == "MIGRATE":
            follow_ups.append(f"Decommission {i['system_id']} after the parallel run")

    totals_line = []
    for r in runs[-3:]:
        for e, t in (r.get("control_totals") or {}).items():
            totals_line.append(f"{e}: {t.get('sourceCount')} vs {t.get('targetCount')}")
    headline = [
        f"{merger.get('name', store.mid)}: final status {merger.get('final_status') or merger.get('status')}",
        f"{len(systems)} systems assessed ({sum(1 for s in systems if s['side'] == 'acquirer')} acquirer, "
        f"{sum(1 for s in systems if s['side'] == 'acquired')} acquired); recommendations {dict(rec_dist)}",
        f"Plan {plan['plan_id'] if plan else '-'}: {len(waves)} waves, risk {plan['risk_level'] if plan else '-'}; "
        + ", ".join(f"w{w['wave_number']} {w['status']}" for w in waves),
        f"Approvals: {len(approvals)} requested, {sum(1 for a in approvals if a['status'] == 'APPROVED')} approved, "
        f"{sum(1 for a in approvals if a['status'] in ('REJECTED', 'TIMED_OUT'))} rejected/timed out",
        f"Self-healing: {dict(heals_by_outcome) or 'none needed'}",
        f"Reconciliation runs: {len(runs)} ({', '.join(r['status'] for r in runs)}); open discrepancies {len(open_disc)}, "
        f"accepted exceptions {len(accepted)}",
    ]
    if rollbacks:
        headline.append(f"Rollbacks: {len(rollbacks)} ({', '.join(r['status'] for r in rollbacks)})")

    report = {
        "merger": merger,
        "inventory": systems,
        "comparison": inv.comparison(systems),
        "overlaps": [g for g in inv.overlap_groups(systems) if g["acquired"] and g["acquirer"]],
        "dependency_graph": {"nodes": [{"id": s["system_id"], "bank": s["bank_id"], "core": s["is_core"]} for s in systems],
                             "edges": edges,
                             "mermaid": "graph LR\n" + "\n".join(f"  {e['from'].replace('-', '_')} -->|{e['type']}| "
                                                                  f"{e['to'].replace('-', '_')}" for e in edges)},
        "recommendations": [{k: a[k] for k in ("system_id", "bank_id", "capability", "recommendation", "risk_level", "risk_score",
                                               "confidence", "decided_by", "mandatory_rule_id", "required_approvals",
                                               "recommended_wave", "item_kind", "effort_days")} | {"reasoning": a["reasoning"]}
                            for a in assessments],
        "risk": {"distribution": dict(risk_dist), "by_decider": dict(by_decider),
                 "details": [{k: a[k] for k in ("system_id", "risk_level", "risk_score", "confidence", "rule_results", "evidence",
                                                 "agent_iterations", "agent_trace")} for a in acquired]},
        "plan": {k: v for k, v in (plan or {}).items() if k != "waves"},
        "waves": waves,
        "approvals": approvals,
        "execution": items,
        "failed_integrations": failed,
        "self_healing": heals,
        "reconciliation": runs,
        "unresolved_discrepancies": open_disc,
        "accepted_exceptions": accepted,
        "rollbacks": rollbacks,
        "audit_trail": store.audit_trail(),
        "workflow_executions": executions,
        "llm_usage": {"calls": len(llm_calls), "by_provider": dict(Counter(c["provider"] for c in llm_calls)),
                      "input_tokens": sum(c["input_tokens"] for c in llm_calls),
                      "output_tokens": sum(c["output_tokens"] for c in llm_calls),
                      "cost_usd": round(sum(c["cost_usd"] for c in llm_calls), 6), "calls_detail": llm_calls[-50:]},
        "final_status": merger.get("final_status") or merger.get("status"),
    }
    report["summary"] = {"final_status": report["final_status"], "headline": headline, "follow_ups": follow_ups[:40],
                         "metrics": {"systems": len(systems), "items": len(items), "waves": len(waves),
                                     "approvals": len(approvals), "heals": len(heals), "recon_runs": len(runs),
                                     "open_discrepancies": len(open_disc), "rollbacks": len(rollbacks),
                                     "workflow_executions": len(executions), "llm_calls": len(llm_calls),
                                     "risk_distribution": dict(risk_dist), "recommendations": dict(rec_dist),
                                     "reconciliation_totals": totals_line}}
    return json.loads(json.dumps(report, default=str))


def section_csv(report: dict, section: str) -> str:
    data = report.get(section)
    if isinstance(data, dict):
        data = data.get("details") or data.get("edges") or [data]
    rows = data if isinstance(data, list) else [{"value": data}]
    keys = sorted({k for r in rows if isinstance(r, dict) for k in r})
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=keys or ["value"], extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in (r if isinstance(r, dict) else {"value": r}).items()})
    return buf.getvalue()


def markdown(report: dict) -> str:
    s = report["summary"]
    out = [f"# Merger report: {report['merger'].get('name', '')}", "", f"**Final status: {s['final_status']}**", ""]
    out += [f"- {h}" for h in s["headline"]]
    out += ["", "## Recommendations", "", "| System | Bank | Recommendation | Risk | Score | Confidence | Decided by | Wave |",
            "|---|---|---|---|---|---|---|---|"]
    for r in report["recommendations"]:
        out.append(f"| {r['system_id']} | {r['bank_id']} | {r['recommendation']} | {r['risk_level']} | {r['risk_score']} | "
                   f"{r['confidence']} | {r['decided_by']} | {r['recommended_wave'] or ''} |")
    out += ["", "## Waves", ""]
    for w in report["waves"]:
        out.append(f"- Wave {w['wave_number']} ({w['name']}): {w['status']}; " + ", ".join(f"{i['system_id']} {i['status']}" for i in w["items"]))
    out += ["", "## Approvals", "", "| Title | Group | Status | By | When |", "|---|---|---|---|---|"]
    for a in report["approvals"]:
        out.append(f"| {a['title']} | {a['approval_group']} | {a['status']} | {a['decided_by'] or ''} | {a['decided_at'] or ''} |")
    out += ["", "## Self-healing", ""] + [f"- {h['item_id']}: {h['error_code']} -> {h['error_class']} -> {h['action']} -> **{h['outcome']}**"
                                          for h in report["self_healing"]]
    out += ["", "## Reconciliation", ""] + [f"- {r['run_id']}: {r['status']}" for r in report["reconciliation"]]
    out += ["", "## Follow-ups", ""] + [f"- {f}" for f in s["follow_ups"]]
    return "\n".join(out) + "\n"
