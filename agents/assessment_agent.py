"""POC 2 assessment agent (LangGraph), run inside the Orkes worker
`poc2_assessment_agent` ("bring your own agent").

Graph:

    gather_context --> score_risk --> reason --> validate --+--> policy_guard --> END
                                        ^                   |
                                        +---- retry --------+   (at most agent.max_reasoning_iterations)

gather_context  calls read-only tools over the normalised inventory
                (dependencies, equivalents, interface compatibility, mapping coverage)
score_risk      deterministic risk score + the rule results (backend/rules.py)
reason          the LLM (llm.provider) proposes KEEP / REPLACE / MIGRATE with evidence;
                with no LLM configured a deterministic heuristic analyst answers instead
validate        schema, allowed values, evidence must cite real facts, must agree with
                any mandatory rule; on failure loops back to `reason` with the errors
policy_guard    the last word belongs to policy: mandatory decisions win, risk never
                drops below the rule floor or the deterministic level, approvals are
                added for low confidence and blocked auto-migration

The agent recommends; it never executes anything.
"""
from __future__ import annotations

import time
from typing import Any, TypedDict

from langgraph.errors import GraphRecursionError
from langgraph.graph import END, StateGraph

from agents.llm import AssessmentAnswer, LLMClient
from backend.config import DECISIONS, RISK_LEVELS, MergerConfig
from backend.rules import evaluate_assessment_rules, max_risk, risk_score, system_facts

SEQUENCE_HINTS = ["FOUNDATION", "CORE_DATA", "INTEGRATION", "BUSINESS_APP", "CORE_LINKED"]


class AgentState(TypedDict, total=False):
    system_id: str
    facts: dict
    rules: dict
    risk: dict
    tool_calls: list
    candidate: dict | None
    candidate_source: str
    errors: list
    feedback: str
    iterations: int
    llm_calls: list
    trace: list
    result: dict


# ------------------------------------------------------------------ deterministic analyst (no LLM)

def heuristic_answer(facts: dict, rules: dict, risk: dict) -> dict:
    """Rule-of-thumb analyst used when no LLM is configured, and as the fallback
    when the LLM's answer stays invalid. Deterministic for the same input."""
    reasoning, evidence = [], []
    conf = 0.9

    def ev(fact, claim):
        evidence.append({"fact": fact, "value": facts.get(fact), "claim": claim})

    if rules.get("decision"):
        rec = rules["decision"]
        reasoning.append(f"Rule {rules.get('mandatory_rule_id') or rules.get('decided_by_rule_id')} decides {rec}.")
        conf = 0.95
    elif facts["side"] == "acquirer":
        rec = "KEEP"
        reasoning.append("The acquirer's systems are the target stack.")
    elif not facts["has_equivalent"]:
        rec, conf = "KEEP", 0.75
        reasoning.append("The acquirer has no equivalent capability, so the system is retained and integrated.")
        ev("has_equivalent", "No acquirer system offers this capability")
    elif facts["has_data"]:
        rec, conf = "MIGRATE", 0.85
        reasoning.append(f"Its data ({', '.join(facts['data_entities'])}) must move into "
                         f"{', '.join(facts['equivalent_names'])} before the system can be retired.")
        ev("has_data", "System owns business data that must be converted")
        ev("equivalent_ids", "Acquirer equivalent exists")
    elif facts["type"] == "integration":
        rec, conf = "MIGRATE", 0.85
        reasoning.append(f"The integration is cut over onto the acquirer's {', '.join(facts['equivalent_names'])}.")
        ev("equivalent_ids", "Acquirer runs the same integration capability")
    else:
        rec, conf = "REPLACE", 0.8
        reasoning.append(f"Users move to the acquirer's {', '.join(facts['equivalent_names'])}; no data conversion is needed.")
        ev("equivalent_ids", "Acquirer equivalent exists")

    if facts.get("has_equivalent") and not facts["interface_compatible"] and rec != "KEEP":
        conf -= 0.2
        reasoning.append(f"Interfaces differ ({'/'.join(facts['interfaces'])} vs {'/'.join(facts['equivalent_interfaces'])}); "
                         "a conversion layer is needed.")
        ev("interface_compatible", "Protocol conversion required")
    if facts["unresolved_dependencies"]:
        conf -= 0.1
        reasoning.append("It depends on systems that are not understood well enough: "
                         + ", ".join(d["system_id"] for d in facts["unresolved_dependencies"]) + ".")
        ev("unresolved_dependencies", "Dependency cannot be resolved automatically")
    if facts["database_platform_change"]:
        reasoning.append("Its database platform differs from the acquirer's, so data types must be converted.")
        ev("database_platform_change", "Database platform change")
    if facts["end_of_support_components"]:
        reasoning.append("Components are past end of support: " + "; ".join(facts["end_of_support_components"]) + ".")
        ev("end_of_support_components", "Staying on these components carries operational risk")
    if facts["core_linked"]:
        ev("core_linked", "System references or feeds the core")
    if facts["unmapped_required_fields"]:
        reasoning.append("Required fields lack an approved mapping: " + ", ".join(facts["unmapped_required_fields"]) + ".")
        ev("unmapped_required_fields", "Mapping must be approved before data can load")
    conf -= 0.05 * len(facts.get("missing_metadata", []))

    if facts.get("stateless") and rec == "REPLACE":
        hint = "FOUNDATION"
    elif facts["is_core"]:
        hint = "CORE_DATA"
    elif facts["type"] == "integration":
        hint = "INTEGRATION"
    elif facts["core_linked"] and any(d["type"] == "data_reference" for d in facts["dependencies"]):
        hint = "CORE_LINKED"
    else:
        hint = "BUSINESS_APP"
    if not evidence:
        ev("capability", "Capability classification")
    return {"recommendation": rec, "risk_level": max_risk(risk["level"], rules.get("risk_floor", "LOW")),
            "confidence": round(max(0.05, min(conf, 0.99)), 2), "reasoning": reasoning, "evidence": evidence,
            "sequence_hint": hint, "additional_approvals": [], "missing_information": facts.get("missing_metadata", [])}


# ------------------------------------------------------------------ the graph

def _build(cfg: MergerConfig, ctx: dict, llm: LLMClient | None):
    max_iter = cfg.agent.max_reasoning_iterations
    groups = set(cfg.approvals.groups)

    # --- tools (read-only; recorded for evaluation of tool-call correctness)
    def tool(state, name, args, fn):
        t0 = time.perf_counter()
        out = fn()
        state["tool_calls"].append({"tool": name, "args": args, "ms": round((time.perf_counter() - t0) * 1000, 2)})
        return out

    def gather_context(state: AgentState) -> AgentState:
        st: AgentState = {"tool_calls": [], "trace": ["gather_context"], "iterations": 0, "errors": [], "llm_calls": []}
        sid = state["system_id"]
        system = ctx["systems"][sid]
        full = system_facts(system, ctx)
        facts = {k: full[k] for k in ("system_id", "side", "name", "type", "capability", "capability_known", "capability_source",
                                      "capability_inferred", "criticality", "is_core", "stateless", "regulatory_tags", "regulatory_hold",
                                      "missing_metadata", "record_count", "end_of_support_components")}
        facts.update(tool(st, "get_dependencies", {"system_id": sid}, lambda: {
            k: full[k] for k in ("dependencies", "dependency_count", "dependents_count", "core_linked", "unresolved_dependencies")}))
        if system["side"] == "acquired":
            facts.update(tool(st, "find_acquirer_equivalents", {"capability": system.get("capability")}, lambda: {
                k: full[k] for k in ("has_equivalent", "equivalent_ids", "equivalent_names")}))
            facts.update(tool(st, "check_interface_compatibility", {"system_id": sid}, lambda: {
                k: full[k] for k in ("interfaces", "equivalent_interfaces", "interface_compatible", "database_platform_change")}))
        else:
            facts.update({k: full[k] for k in ("has_equivalent", "equivalent_ids", "equivalent_names", "interfaces",
                                               "equivalent_interfaces", "interface_compatible", "database_platform_change")})
        if system.get("data_entities"):
            facts.update(tool(st, "check_mapping_coverage", {"entities": system["data_entities"]}, lambda: {
                k: full[k] for k in ("data_entities", "has_data", "unmapped_required_fields", "mapping_coverage")}))
        else:
            facts.update({"data_entities": [], "has_data": False, "unmapped_required_fields": [], "mapping_coverage": 1.0})
        st["facts"] = facts
        return st

    def score_risk(state: AgentState) -> AgentState:
        facts = state["facts"]
        rules = state.get("rules") or evaluate_assessment_rules(cfg.rules["assessment_rules"], facts)
        return {"rules": rules, "risk": risk_score(facts, cfg), "trace": state["trace"] + ["score_risk"]}

    def reason(state: AgentState) -> AgentState:
        it = state.get("iterations", 0) + 1
        out: AgentState = {"iterations": it, "trace": state["trace"] + [f"reason#{it}"]}
        if llm is not None and llm.enabled("capability_assessment"):
            res = llm.complete_json("capability_assessment", "capability_assessment", {
                "acquirer": cfg.acquirer, "target": cfg.target, "facts": state["facts"],
                "rules": {k: state["rules"][k] for k in ("decision", "mandatory", "mandatory_rule_id", "required_approvals",
                                                         "risk_floor", "block_auto_migration", "flags")}
                | {"fired": [f["explanation"] for f in state["rules"]["fired"]]},
                "risk": state["risk"], "feedback": state.get("feedback", "")}, AssessmentAnswer)
            out["llm_calls"] = state.get("llm_calls", []) + [res.meta()]
            if res.ok:
                out["candidate"], out["candidate_source"] = res.data, f"AGENT_LLM:{res.provider}"
            else:
                out["candidate"], out["candidate_source"] = None, f"AGENT_LLM:{res.provider}"
                out["errors"] = [f"LLM call failed: {res.error}"]
            return out
        out["candidate"] = heuristic_answer(state["facts"], state["rules"], state["risk"])
        out["candidate_source"] = "AGENT_HEURISTIC"
        return out

    def validate(state: AgentState) -> AgentState:
        c, errors = state.get("candidate"), []
        if c is None:
            errors = state.get("errors") or ["no answer"]
        else:
            if c.get("recommendation") not in DECISIONS:
                errors.append(f"recommendation must be one of {DECISIONS}")
            if c.get("risk_level") not in RISK_LEVELS:
                errors.append(f"risk_level must be one of {RISK_LEVELS}")
            if not isinstance(c.get("confidence"), (int, float)) or not 0 <= c["confidence"] <= 1:
                errors.append("confidence must be a number between 0 and 1")
            if c.get("sequence_hint") not in SEQUENCE_HINTS:
                errors.append(f"sequence_hint must be one of {SEQUENCE_HINTS}")
            unknown = [e.get("fact") for e in c.get("evidence", []) if e.get("fact") not in state["facts"]]
            if unknown:
                errors.append(f"evidence cites facts that do not exist: {unknown}")
            if not c.get("evidence"):
                errors.append("at least one evidence item is required")
            if state["rules"].get("mandatory") and c.get("recommendation") != state["rules"]["decision"]:
                errors.append(f"mandatory rule {state['rules']['mandatory_rule_id']} requires {state['rules']['decision']}")
        fb = ("Your previous answer was rejected: " + "; ".join(errors) + ". Fix these and answer again.") if errors else ""
        return {"errors": errors, "feedback": fb, "trace": state["trace"] + ["validate" + ("!" if errors else "")]}

    def after_validate(state: AgentState) -> str:
        if state["errors"] and state["iterations"] < max_iter:
            return "retry"
        return "guard"

    def policy_guard(state: AgentState) -> AgentState:
        facts, rules, risk = state["facts"], state["rules"], state["risk"]
        notes = []
        c = state.get("candidate")
        source = state.get("candidate_source", "AGENT_HEURISTIC")
        if state["errors"]:      # never valid within the budget: fall back to the deterministic analyst
            notes.append(f"Agent answer invalid after {state['iterations']} attempt(s) ({'; '.join(state['errors'])[:300]}); "
                         "deterministic analyst used instead.")
            c = heuristic_answer(facts, rules, risk)
            source = "AGENT_HEURISTIC_FALLBACK"
        rec = c["recommendation"]
        if rules.get("mandatory") and rec != rules["decision"]:
            notes.append(f"Policy guard: {rec} overridden by mandatory rule {rules['mandatory_rule_id']} ({rules['decision']}).")
            rec = rules["decision"]
        level = max_risk(c["risk_level"], risk["level"], rules.get("risk_floor", "LOW"))
        if level != c["risk_level"]:
            notes.append(f"Policy guard: risk raised from {c['risk_level']} to {level} (rule floor / deterministic score).")
        approvals = list(rules.get("required_approvals", []))
        for g in c.get("additional_approvals", []):
            if g in groups and g not in approvals:
                approvals.append(g)
        conf = float(c["confidence"])
        if conf < cfg.assessment.review_below_confidence and "architecture-review" not in approvals:
            approvals.append("architecture-review")
            notes.append(f"Confidence {conf:.2f} is below {cfg.assessment.review_below_confidence}: architecture review required.")
        if rules.get("block_auto_migration") and rec in ("MIGRATE", "REPLACE") and "architecture-review" not in approvals:
            approvals.append("architecture-review")
        sid = facts["system_id"]
        result = {
            "system_id": sid, "bank_id": ctx["systems"][sid]["bank_id"], "capability": facts.get("capability"),
            "counterpart_ids": facts.get("equivalent_ids", []), "recommendation": rec, "risk_level": level,
            "risk_score": risk["score"], "risk_breakdown": risk["breakdown"], "confidence": round(conf, 2),
            "decided_by": source.split(":")[0] if not rules.get("mandatory") else "RULE",
            "decided_by_detail": source, "mandatory_rule_id": rules.get("mandatory_rule_id"),
            "rule_results": rules["fired"], "dependencies": facts.get("dependencies", []),
            "reasoning": list(c.get("reasoning", [])) + notes, "evidence": c.get("evidence", []),
            "required_approvals": approvals, "sequence_hint": c.get("sequence_hint"), "recommended_wave": None,
            "missing_information": c.get("missing_information", []), "agent_iterations": state["iterations"],
            "agent_trace": state["trace"] + ["policy_guard"], "tool_calls": state["tool_calls"],
            "llm_calls": state.get("llm_calls", []), "block_auto_migration": rules.get("block_auto_migration", False),
        }
        return {"result": result, "trace": state["trace"] + ["policy_guard"]}

    g = StateGraph(AgentState)
    for name, fn in [("gather_context", gather_context), ("score_risk", score_risk), ("reason", reason),
                     ("validate", validate), ("policy_guard", policy_guard)]:
        g.add_node(name, fn)
    g.set_entry_point("gather_context")
    g.add_edge("gather_context", "score_risk")
    g.add_edge("score_risk", "reason")
    g.add_edge("reason", "validate")
    g.add_conditional_edges("validate", after_validate, {"retry": "reason", "guard": "policy_guard"})
    g.add_edge("policy_guard", END)
    return g.compile()


def assess_system(cfg: MergerConfig, ctx: dict, system_id: str, llm: LLMClient | None = None,
                  rules: dict | None = None) -> dict:
    """Run the agent for one system. ctx = {systems, edges, cfg, active_mappings}."""
    graph = _build(cfg, ctx, llm)
    t0 = time.perf_counter()
    state: dict[str, Any] = {"system_id": system_id}
    if rules is not None:
        state["rules"] = rules
    try:
        out = graph.invoke(state, config={"recursion_limit": cfg.agent.langgraph_recursion_limit})
        result = out["result"]
    except GraphRecursionError:
        facts = system_facts(ctx["systems"][system_id], ctx)
        r = rules or evaluate_assessment_rules(cfg.rules["assessment_rules"], facts)
        h = heuristic_answer(facts, r, risk_score(facts, cfg))
        result = {"system_id": system_id, "bank_id": ctx["systems"][system_id]["bank_id"], "capability": facts["capability"],
                  "counterpart_ids": facts["equivalent_ids"], "recommendation": r.get("decision") or h["recommendation"],
                  "risk_level": h["risk_level"], "risk_score": risk_score(facts, cfg)["score"], "confidence": 0.0,
                  "decided_by": "AGENT_HEURISTIC_FALLBACK", "mandatory_rule_id": r.get("mandatory_rule_id"),
                  "rule_results": r["fired"], "dependencies": facts["dependencies"],
                  "reasoning": h["reasoning"] + [f"LangGraph recursion limit {cfg.agent.langgraph_recursion_limit} reached."],
                  "evidence": h["evidence"], "required_approvals": sorted(set(r["required_approvals"]) | {"architecture-review"}),
                  "sequence_hint": h["sequence_hint"], "agent_iterations": -1, "agent_trace": ["recursion_limit"],
                  "tool_calls": [], "llm_calls": []}
    result["agent_ms"] = int((time.perf_counter() - t0) * 1000)
    return result


def rule_decided(cfg: MergerConfig, ctx: dict, system_id: str, rules: dict, facts: dict) -> dict:
    """Assessment for a system the rules fully decided (the agent is skipped)."""
    risk = risk_score(facts, cfg)
    h = heuristic_answer(facts, rules, risk)
    return {"system_id": system_id, "bank_id": ctx["systems"][system_id]["bank_id"], "capability": facts["capability"],
            "counterpart_ids": facts["equivalent_ids"], "recommendation": rules["decision"],
            "risk_level": max_risk(risk["level"], rules["risk_floor"]), "risk_score": risk["score"],
            "risk_breakdown": risk["breakdown"], "confidence": 1.0, "decided_by": "RULE",
            "mandatory_rule_id": rules.get("mandatory_rule_id"), "rule_results": rules["fired"],
            "dependencies": facts["dependencies"],
            "reasoning": [f["explanation"] for f in rules["fired"] if f.get("decision")] + h["reasoning"][1:],
            "evidence": [{"fact": k, "value": v, "claim": f["rule_id"]} for f in rules["fired"] for k, v in f["facts"].items()],
            "required_approvals": list(rules["required_approvals"]), "sequence_hint": h["sequence_hint"],
            "recommended_wave": None, "missing_information": facts.get("missing_metadata", []), "agent_iterations": 0,
            "agent_trace": ["rules_only"], "tool_calls": [], "llm_calls": []}
