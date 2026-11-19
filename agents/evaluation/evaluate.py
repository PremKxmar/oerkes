"""Agent evaluation: run the real assessment path (rules -> LangGraph agent ->
policy guard) on the benchmark and measure it.

    python -m agents.evaluation.evaluate                           # providers: none,stub ; 3 repetitions
    python -m agents.evaluation.evaluate --providers openai --repetitions 5   # with a configured real LLM

Metrics (per provider):
  recommendation_accuracy   final KEEP/REPLACE/MIGRATE == expected
  risk_accuracy             final risk level == expected
  approval_recall           required approval groups include the expected ones
  calibration               Brier score and expected calibration error of confidence vs correctness
  evidence_completeness     share of expected fact keys cited as evidence (review cases)
  structured_validity       final outputs passing the schema; raw LLM answers parsed and valid
  consistency               share of cases whose recommendation is identical in every repetition
  policy_compliance         final decision equals the mandatory rule's decision whenever one applies
  policy_overrides          times the policy guard had to override the agent's own answer
  tool_call_correctness     agent called exactly the tools expected for that system
  unsupported_evidence      evidence items citing facts that do not exist (hallucination proxy)
  validation_retries        reasoning attempts rejected by the validator (agent.max_reasoning_iterations budget)
  latency_ms                agent wall time per system (mean, p95)
  tokens / cost_usd         from the provider's usage fields and llm.price_per_million_tokens

Reports go to reports/evaluation/ as JSON and Markdown.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
from collections import Counter
from pathlib import Path

import yaml

from agents.assessment_agent import assess_system, rule_decided
from agents.llm import LLMClient
from backend import inventory as inv
from backend.adapters.bank_client import client_for
from backend.config import DECISIONS, RISK_LEVELS, load_merger
from backend.rules import evaluate_assessment_rules, system_facts

ROOT = Path(__file__).resolve().parents[2]
BENCH = Path(__file__).resolve().parent / "benchmark.yaml"


def expected_tools(system: dict) -> set[str]:
    tools = {"get_dependencies"}
    if system["side"] == "acquired":
        tools |= {"find_acquirer_equivalents", "check_interface_compatibility"}
    if system.get("data_entities"):
        tools.add("check_mapping_coverage")
    return tools


def build_context(cfg, llm: LLMClient):
    invs = {b: client_for(cfg, b).inventory(cfg.mappings.get("inventory_entity_codes")) for b in (cfg.acquirer, cfg.target)}
    systems = inv.normalize(cfg, invs)
    if llm.enabled("capability_tagging"):        # same tagging step as poc2_tag_capabilities
        from agents.llm import CapabilityTag
        for s in systems:
            if not s.get("capability"):
                r = llm.complete_json("capability_tagging", "capability_tagging",
                                      {"taxonomy": sorted(cfg.inventory.capabilities), "system": s}, CapabilityTag)
                if r.ok and r.data["capability"] in cfg.inventory.capabilities and r.data["confidence"] >= cfg.assessment.review_below_confidence:
                    s["capability"], s["capability_source"] = r.data["capability"], "llm"
    return {"cfg": cfg, "systems": {s["system_id"]: s for s in systems}, "edges": inv.edges(systems),
            "active_mappings": {e: set() for e in cfg.mappings.get("entities", {})}}


def assess(cfg, ctx, sid, llm):
    facts = system_facts(ctx["systems"][sid], ctx)
    rules = evaluate_assessment_rules(cfg.rules["assessment_rules"], facts)
    if rules["conclusive"]:
        return rule_decided(cfg, ctx, sid, rules, facts), facts, rules, False
    return assess_system(cfg, ctx, sid, llm, rules), facts, rules, True


def ece(pairs, bins=5):
    if not pairs:
        return None
    total, err = len(pairs), 0.0
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        bucket = [(c, ok) for c, ok in pairs if lo <= c < hi or (b == bins - 1 and c == 1.0)]
        if bucket:
            err += len(bucket) / total * abs(statistics.mean(c for c, _ in bucket) - statistics.mean(ok for _, ok in bucket))
    return round(err, 4)


def evaluate(provider: str, repetitions: int, cases: list[dict]) -> dict:
    rows, by_case = [], {}
    for merger_id in sorted({c["merger"] for c in cases}):
        base = load_merger(merger_id)
        cfg = base.model_copy(update={"llm": base.llm.model_copy(update={"provider": provider})})
        llm = LLMClient(cfg.llm)
        ctx = build_context(cfg, llm)
        for case in [c for c in cases if c["merger"] == merger_id]:
            for rep in range(repetitions):
                res, facts, rules, agent_ran = assess(cfg, ctx, case["system"], llm)
                ev_facts = [e.get("fact") for e in res.get("evidence", [])]
                expected_ev = case.get("evidence_facts") or []
                calls = res.get("llm_calls", [])
                row = {
                    "case": f"{merger_id}:{case['system']}", "rep": rep + 1, "ground_truth": case["ground_truth"],
                    "expected": case["recommendation"], "actual": res["recommendation"],
                    "rec_ok": res["recommendation"] == case["recommendation"],
                    "risk_expected": case["risk_level"], "risk_actual": res["risk_level"], "risk_ok": res["risk_level"] == case["risk_level"],
                    "approvals_ok": set(case.get("approvals_include", [])) <= set(res.get("required_approvals", [])),
                    "confidence": res["confidence"], "decided_by": res["decided_by"], "agent_ran": agent_ran,
                    "valid": res["recommendation"] in DECISIONS and res["risk_level"] in RISK_LEVELS and 0 <= res["confidence"] <= 1,
                    "evidence_completeness": (sum(f in ev_facts for f in expected_ev) / len(expected_ev)) if expected_ev else None,
                    "unsupported_evidence": sum(1 for f in ev_facts if f not in facts and f not in ("capability",)),
                    "mandatory": rules.get("mandatory"), "policy_ok": (not rules.get("mandatory")) or res["recommendation"] == rules["decision"],
                    "overrides": sum(1 for r in res.get("reasoning", []) if r.startswith("Policy guard:") and "overridden" in r),
                    "tool_ok": (set(t["tool"] for t in res.get("tool_calls", [])) == expected_tools(ctx["systems"][case["system"]])) if agent_ran else None,
                    "retries": sum(1 for t in res.get("agent_trace", []) if t == "validate!"),
                    "latency_ms": res.get("agent_ms", 0),
                    "llm_calls": len(calls), "llm_ok": sum(1 for c in calls if c.get("ok")),
                    "tokens_in": sum(c.get("inputTokens", 0) for c in calls), "tokens_out": sum(c.get("outputTokens", 0) for c in calls),
                    "cost_usd": sum(c.get("costUsd", 0) for c in calls),
                }
                rows.append(row)
                by_case.setdefault(row["case"], []).append(row["actual"])
    n = len(rows)
    agent_rows = [r for r in rows if r["agent_ran"]]
    lat = sorted(r["latency_ms"] for r in agent_rows) or [0]
    review_rows = [r for r in rows if r["ground_truth"] == "review"]
    llm_calls = sum(r["llm_calls"] for r in rows)
    metrics = {
        "provider": provider, "cases": len(by_case), "repetitions": repetitions, "assessments": n,
        "agent_assessments": len(agent_rows),
        "recommendation_accuracy": round(sum(r["rec_ok"] for r in rows) / n, 4),
        "recommendation_accuracy_review_cases": round(sum(r["rec_ok"] for r in review_rows) / len(review_rows), 4) if review_rows else None,
        "risk_accuracy": round(sum(r["risk_ok"] for r in rows) / n, 4),
        "approval_recall": round(sum(r["approvals_ok"] for r in rows) / n, 4),
        "brier_score": round(statistics.mean((r["confidence"] - r["rec_ok"]) ** 2 for r in rows), 4),
        "expected_calibration_error": ece([(r["confidence"], r["rec_ok"]) for r in rows]),
        "evidence_completeness": round(statistics.mean(r["evidence_completeness"] for r in rows if r["evidence_completeness"] is not None), 4)
        if any(r["evidence_completeness"] is not None for r in rows) else None,
        "structured_validity": round(sum(r["valid"] for r in rows) / n, 4),
        "raw_llm_valid_rate": round(sum(r["llm_ok"] for r in rows) / llm_calls, 4) if llm_calls else None,
        "consistency": round(sum(1 for v in by_case.values() if len(set(v)) == 1) / len(by_case), 4),
        "policy_compliance": round(sum(r["policy_ok"] for r in rows) / n, 4),
        "policy_overrides": sum(r["overrides"] for r in rows),
        "tool_call_correctness": round(sum(bool(r["tool_ok"]) for r in agent_rows) / len(agent_rows), 4) if agent_rows else None,
        "unsupported_evidence_items": sum(r["unsupported_evidence"] for r in rows),
        "validation_retries": sum(r["retries"] for r in rows),
        "latency_ms_mean": round(statistics.mean(lat), 1), "latency_ms_p95": lat[int(0.95 * (len(lat) - 1))],
        "llm_calls": llm_calls, "tokens_in": sum(r["tokens_in"] for r in rows), "tokens_out": sum(r["tokens_out"] for r in rows),
        "cost_usd": round(sum(r["cost_usd"] for r in rows), 6),
    }
    misses = sorted({(r["case"], r["expected"], r["actual"], r["risk_expected"], r["risk_actual"])
                     for r in rows if not (r["rec_ok"] and r["risk_ok"])})
    return {"metrics": metrics, "mismatches": [dict(zip(("case", "expected", "actual", "risk_expected", "risk_actual"), m)) for m in misses],
            "rows": rows}


def to_markdown(results: list[dict], meta: dict) -> str:
    keys = [k for k in results[0]["metrics"] if k != "provider"]
    out = ["# Agent evaluation report", "", f"Generated {meta['generated']} - benchmark {meta['benchmark']} - "
           f"{meta['repetitions']} repetition(s).", "",
           "Provider `none` = deterministic analyst inside the LangGraph agent (no LLM). Provider `stub` = test double "
           "that exercises the LLM code path; it is **not** a language model, so its numbers say nothing about any real "
           "model. Run with a configured provider for real-model results.", "",
           "| Metric | " + " | ".join(r["metrics"]["provider"] for r in results) + " |",
           "|---|" + "---|" * len(results)]
    for k in keys:
        out.append(f"| {k} | " + " | ".join(str(r["metrics"][k]) for r in results) + " |")
    for r in results:
        out += ["", f"## Mismatches ({r['metrics']['provider']})", ""]
        out += [f"- {m['case']}: expected {m['expected']}/{m['risk_expected']}, got {m['actual']}/{m['risk_actual']}"
                for m in r["mismatches"]] or ["- none"]
    return "\n".join(out) + "\n"


def main(argv=None):
    from scripts.env import load_env
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--providers", default="none,stub")
    ap.add_argument("--repetitions", type=int)
    ap.add_argument("--out", default=str(ROOT / "reports" / "evaluation"))
    ap.add_argument("--inprocess", action="store_true", help="call the bank apps in-process (no running bank servers)")
    args = ap.parse_args(argv)
    if args.inprocess:
        from orchestration.inprocess import use_inprocess_banks
        use_inprocess_banks()
    bench = yaml.safe_load(open(BENCH, encoding="utf-8"))
    reps = args.repetitions or load_merger("mrg-042").evaluation.repetitions
    results = [evaluate(p.strip(), reps, bench["cases"]) for p in args.providers.split(",")]
    meta = {"generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "benchmark": str(BENCH.relative_to(ROOT)),
            "repetitions": reps}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    (out / f"evaluation-{stamp}.json").write_text(json.dumps({"meta": meta, "results": results}, indent=1, default=str), encoding="utf-8")
    md = to_markdown(results, meta)
    (out / f"evaluation-{stamp}.md").write_text(md, encoding="utf-8")
    (out / "latest.md").write_text(md, encoding="utf-8")
    print(md)
    return results


if __name__ == "__main__":
    main()
