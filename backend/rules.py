"""Deterministic rule engine. Every function here is pure and traceable:
results carry the IDs of the rules that fired and the facts they used.

    python -m backend.rules export-csv out_dir     # rule tables as CSV (for Orkes BUSINESS_RULE sheets)
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

from backend.config import RISK_LEVELS, MergerConfig
from backend.transform import mapping_coverage

DATA_DEP_TYPES = {"data_reference", "data_feed", "api_call"}


def max_risk(*levels: str) -> str:
    known = [lv for lv in levels if lv in RISK_LEVELS]
    return max(known, key=RISK_LEVELS.index) if known else "LOW"


# ------------------------------------------------------------------ facts

def system_facts(system: dict, ctx: dict) -> dict:
    """Facts about one system. ctx = {systems: {id: sys}, edges: [...], cfg: MergerConfig, active_mappings: {entity: set}}."""
    cfg: MergerConfig = ctx["cfg"]
    systems = ctx["systems"]
    taxonomy = cfg.inventory.capabilities
    side = system["side"]
    cap = system.get("capability")
    counterparts = [s for s in systems.values() if s["side"] != side and cap and s.get("capability") == cap] \
        if side == "acquired" else []
    deps = [d for d in system.get("depends_on", [])]
    dependents = [e for e in ctx["edges"] if e["to"] == system["system_id"]]

    def tech_product(s, layer):
        return next((t["product"] for t in s.get("technology", []) if t["layer"] == layer), None)

    interface_ok = bool(counterparts) and any(set(system.get("interfaces", [])) & set(c.get("interfaces", [])) for c in counterparts)
    db_change = False
    if counterparts:
        mine, theirs = tech_product(system, "database"), tech_product(counterparts[0], "database")
        db_change = bool(mine and theirs and mine != theirs)
    today = dt.date.today().isoformat()
    eos = [t for t in system.get("technology", []) if t.get("end_of_support") and t["end_of_support"] < today]

    unmapped, coverages = [], []
    for entity in system.get("data_entities", []):
        if entity in cfg.mappings.get("entities", {}):
            cov = mapping_coverage(cfg.mappings, entity, ctx.get("active_mappings", {}).get(entity, set()))
            unmapped += [f"{entity}.{f}" for f in cov["unmapped_required"]]
            coverages.append(cov["coverage"])

    core_ids = {s["system_id"] for s in systems.values() if s["side"] == side and s.get("is_core")}
    core_linked = any(d["system_id"] in core_ids and d["type"] in DATA_DEP_TYPES for d in deps)

    unresolved = []
    for d in deps:
        target = systems.get(d["system_id"])
        if target is None:
            unresolved.append({"system_id": d["system_id"], "why": "not in the inventory"})
        elif d.get("critical") and not (target.get("capability") and target["capability"] in taxonomy):
            unresolved.append({"system_id": d["system_id"], "why": "dependency has no known business capability"})
        elif d.get("critical") and target.get("capability_source") == "llm":
            # An LLM-inferred tag is provisional until a person confirms it (found by the agent evaluation).
            unresolved.append({"system_id": d["system_id"], "why": "dependency's capability was only inferred by the LLM"})

    missing_meta = [f for f in cfg.inventory.required_metadata if not system.get(f)]
    stateless = bool(cap and taxonomy.get(cap) and taxonomy[cap].stateless)
    return {
        "system_id": system["system_id"],
        "side": side,
        "name": system["name"],
        "type": system.get("type"),
        "capability": cap,
        "capability_known": bool(cap and cap in taxonomy),
        "capability_source": system.get("capability_source", "inventory"),
        "capability_inferred": system.get("capability_source") == "llm",
        "criticality": system.get("criticality", "low"),
        "is_core": bool(system.get("is_core")),
        "stateless": stateless,
        "has_equivalent": bool(counterparts),
        "equivalent_ids": [c["system_id"] for c in counterparts],
        "equivalent_names": [c["name"] for c in counterparts],
        "interfaces": system.get("interfaces", []),
        "equivalent_interfaces": sorted({i for c in counterparts for i in c.get("interfaces", [])}),
        "interface_compatible": interface_ok,
        "database_platform_change": db_change,
        "end_of_support_components": [f"{t['product']} {t['version']} (EOS {t['end_of_support']})" for t in eos],
        "data_entities": system.get("data_entities", []),
        "has_data": bool(system.get("data_entities")),
        "record_count": int(system.get("record_count") or 0),
        "dependencies": deps,
        "dependency_count": len(deps),
        "dependents_count": len(dependents),
        "core_linked": core_linked,
        "unresolved_dependencies": unresolved,
        "regulatory_tags": system.get("regulatory_tags", []),
        "regulatory_hold": bool(system.get("regulatory_hold")),
        "unmapped_required_fields": unmapped,
        "mapping_coverage": round(sum(coverages) / len(coverages), 3) if coverages else 1.0,
        "missing_metadata": missing_meta,
    }


# ------------------------------------------------------------------ conditions

def _leaf(cond: dict, facts: dict) -> bool:
    v = facts.get(cond["fact"])
    for op, expected in cond.items():
        if op == "fact":
            continue
        ok = {
            "eq": lambda: v == expected, "ne": lambda: v != expected, "in": lambda: v in expected,
            "gt": lambda: v is not None and v > expected, "gte": lambda: v is not None and v >= expected,
            "lt": lambda: v is not None and v < expected, "lte": lambda: v is not None and v <= expected,
            "truthy": lambda: bool(v) == bool(expected), "falsy": lambda: (not v) == bool(expected),
            "nonempty": lambda: bool(v) == bool(expected), "empty": lambda: (not v) == bool(expected),
        }.get(op)
        if ok is None:
            raise ValueError(f"unknown operator {op}")
        if not ok():
            return False
    return True


def evaluate(cond: dict, facts: dict) -> bool:
    if "all" in cond:
        return all(evaluate(c, facts) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, facts) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], facts)
    return _leaf(cond, facts)


def _facts_used(cond: dict) -> list[str]:
    if "all" in cond or "any" in cond:
        return [f for c in cond.get("all", cond.get("any", [])) for f in _facts_used(c)]
    if "not" in cond:
        return _facts_used(cond["not"])
    return [cond["fact"]]


def evaluate_assessment_rules(rules: list[dict], facts: dict) -> dict:
    """Apply every rule. The first mandatory decision wins, then the first
    conclusive one. Approvals and flags accumulate; risk floor is the max."""
    fired = []
    decision = mandatory_rule = conclusive_rule = None
    mandatory = conclusive = block_auto = False
    approvals: list[str] = []
    flags: list[str] = []
    floor = "LOW"
    for r in rules:
        if not evaluate(r["when"], facts):
            continue
        used = sorted(set(_facts_used(r["when"])))
        fired.append({"rule_id": r["id"], "name": r["name"], "decision": r.get("decision"),
                      "mandatory": bool(r.get("mandatory")),
                      "facts": {f: facts.get(f) for f in used},
                      "explanation": f"{r['id']} {r['name']} (" + ", ".join(f"{f}={json.dumps(facts.get(f), default=str)}" for f in used) + ")"})
        if r.get("decision"):
            if r.get("mandatory") and not mandatory:
                decision, mandatory, mandatory_rule = r["decision"], True, r["id"]
                conclusive, conclusive_rule = bool(r.get("conclusive")), r["id"]
            elif not mandatory and not conclusive and r.get("conclusive"):
                decision, conclusive, conclusive_rule = r["decision"], True, r["id"]
        approvals += [a for a in r.get("approvals", []) if a not in approvals]
        flags += [f for f in r.get("flags", []) if f not in flags]
        block_auto = block_auto or bool(r.get("block_auto_migration"))
        floor = max_risk(floor, r.get("risk_floor", "LOW"))
    return {"decision": decision, "mandatory": mandatory, "mandatory_rule_id": mandatory_rule,
            "conclusive": conclusive, "decided_by_rule_id": conclusive_rule, "block_auto_migration": block_auto,
            "required_approvals": approvals, "flags": flags, "risk_floor": floor, "fired": fired}


# ------------------------------------------------------------------ risk

def risk_score(facts: dict, cfg: MergerConfig) -> dict:
    w = cfg.assessment.risk_weights
    parts: dict[str, float] = {}
    parts["criticality"] = w["criticality"].get(facts["criticality"], 0)
    if facts["core_linked"]:
        parts["core_linked"] = w["core_linked"]
    if facts["dependency_count"]:
        parts["dependencies"] = min(facts["dependency_count"] * w["per_dependency"], w["max_dependency_points"])
    if facts["has_equivalent"] and not facts["interface_compatible"]:
        parts["interface_mismatch"] = w["interface_mismatch"]
    if facts["database_platform_change"]:
        parts["database_platform_change"] = w["database_platform_change"]
    if facts["mapping_coverage"] < 1:
        parts["mapping_gap"] = round(w["mapping_gap"] * (1 - facts["mapping_coverage"]), 1)
    if facts["unresolved_dependencies"]:
        parts["unresolved_dependency"] = w["unresolved_dependency"]
    if facts["regulatory_tags"]:
        parts["regulatory"] = w["regulatory"]
    if facts["record_count"]:
        parts["data_volume"] = min(round(facts["record_count"] / 1000 * w["data_volume_per_1000_records"], 1),
                                   w["max_data_volume_points"])
    score = int(round(min(100, sum(parts.values()))))
    t = cfg.assessment.risk_thresholds
    level = "HIGH" if score >= t.high else "MEDIUM" if score >= t.medium else "LOW"
    return {"score": score, "level": level, "breakdown": parts}


# ------------------------------------------------------------------ POC 5 / POC 6 / POC 1 tables

def classify_error(rules: dict, incident: dict) -> dict | None:
    code, status = incident.get("errorCode"), incident.get("httpStatus")
    for r in rules["error_classes"]:
        match = r["match"]
        if code and code in match.get("error_code", []):
            return {"rule_id": r["id"], "error_class": r["class"], "action": r["action"], "matched_on": f"error_code={code}"}
        if status and status in match.get("http_status", []):
            return {"rule_id": r["id"], "error_class": r["class"], "action": r["action"], "matched_on": f"http_status={status}"}
    return None


def classify_discrepancy(rules: dict, d: dict, auto_correctable: list[str]) -> dict | None:
    for r in rules["discrepancy_classes"]:
        w = r["when"]
        if w.get("type") and w["type"] != d["discrepancy_type"]:
            continue
        if "source_issue" in w and w["source_issue"] != d.get("source_issue"):
            continue
        if w.get("field_in_auto_correctable") and d.get("field") not in auto_correctable:
            continue
        return {"rule_id": r["id"], "classification": r["class"], "resolution": r["resolution"]}
    return None


def match_playbook(rules: dict, event_type: str) -> dict | None:
    for p in rules["playbooks"]:
        if event_type in p["event_types"]:
            return {"rule_id": p["id"], "playbook": p["playbook"]}
    return None


def governance_evaluate(plan: dict, cfg: MergerConfig) -> dict:
    """AUTO, APPROVE (with groups) or REJECT, with the policy ids behind it."""
    findings, groups, verdict = [], [], "AUTO"
    mig = cfg.migration
    for w in plan["waves"]:
        high = [i["system_id"] for i in w["items"] if i["risk_level"] == "HIGH"]
        if len(high) > mig.max_high_risk_per_wave:
            verdict = "REJECT"
            findings.append(f"G-002: wave {w['wave_number']} has {len(high)} HIGH-risk items (limit {mig.max_high_risk_per_wave})")
    for i in [i for w in plan["waves"] for i in w["items"]]:
        mand = i.get("mandatory_decision")
        if mand and mand != i["action"]:
            verdict = "REJECT"
            findings.append(f"G-004: {i['system_id']} is planned as {i['action']} but rule {i.get('mandatory_rule_id')} requires {mand}")
    review = plan.get("architecture_review") or {}
    needs_arch = [i["system_id"] for w in plan["waves"] for i in w["items"] if "architecture-review" in i.get("required_approvals", [])]
    if needs_arch and review.get("status") != "APPROVED":
        verdict = "REJECT"
        findings.append(f"G-003: {len(needs_arch)} items need architecture review, which has not approved the plan")
    elif needs_arch:
        findings.append(f"G-003: architecture review approved {len(needs_arch)} items (by {review.get('by')})")
    if verdict != "REJECT" and RISK_LEVELS.index(plan["risk_level"]) >= RISK_LEVELS.index(mig.plan_sign_off_at_or_above):
        verdict = "APPROVE"
        groups.append("program-owner")
        findings.append(f"G-001: plan risk {plan['risk_level']} is at or above {mig.plan_sign_off_at_or_above}; program-owner sign-off needed")
    if verdict == "AUTO":
        findings.append("No policy requires a person: plan can run automatically")
    return {"verdict": verdict, "groups": groups, "findings": findings}


# ------------------------------------------------------------------ export

def export_csv(rules: dict, out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    tables = {
        "assessment_rules.csv": [{"id": r["id"], "name": r["name"], "when": json.dumps(r["when"]), "decision": r.get("decision", ""),
                                  "mandatory": r.get("mandatory", False), "approvals": "|".join(r.get("approvals", [])),
                                  "risk_floor": r.get("risk_floor", "")} for r in rules["assessment_rules"]],
        "error_classes.csv": [{"id": r["id"], "error_codes": "|".join(r["match"].get("error_code", [])),
                               "http_status": "|".join(map(str, r["match"].get("http_status", []))), "class": r["class"],
                               "action": r["action"]} for r in rules["error_classes"]],
        "discrepancy_classes.csv": [{"id": r["id"], **{k: v for k, v in r["when"].items()}, "class": r["class"],
                                     "resolution": r["resolution"]} for r in rules["discrepancy_classes"]],
        "playbooks.csv": [{"id": p["id"], "event_types": "|".join(p["event_types"]), "playbook": p["playbook"]} for p in rules["playbooks"]],
    }
    for name, rows in tables.items():
        p = out_dir / name
        keys = sorted({k for r in rows for k in r})
        with open(p, "w", newline="", encoding="utf-8") as f:
            wr = csv.DictWriter(f, fieldnames=keys)
            wr.writeheader()
            wr.writerows(rows)
        paths.append(p)
    return paths


if __name__ == "__main__":
    import yaml
    if len(sys.argv) == 3 and sys.argv[1] == "export-csv":
        root = Path(__file__).resolve().parent.parent
        rules: Any = yaml.safe_load(open(root / "config" / "rules.yaml", encoding="utf-8"))
        for p in export_csv(rules, Path(sys.argv[2])):
            print("wrote", p)
    else:
        print(__doc__)
