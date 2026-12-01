"""Deterministic stand-ins for the LLM, used when llm.provider = stub.

These are test doubles: they let the test-suite exercise every LLM code path
(prompt rendering, JSON parsing, schema validation, policy guards, token
accounting) without network access or a paid API. They are labelled
provider=stub everywhere they appear, and the evaluation report states it.
They are not an assessment of any real model.
"""
from __future__ import annotations

import json
import re

from agents.llm import stub_handler


def _obj(v):
    return json.loads(v) if isinstance(v, str) else v


@stub_handler("capability_tagging")
def _tag(v):
    system = _obj(v["system"])
    name = (system.get("name") or "").lower()
    if "fedline" in name or "fedwire" in name:
        return {"capability": "wire_transfers", "confidence": 0.82,
                "rationale": "The name refers to FedLine, the Federal Reserve wire access terminal.",
                "missing_metadata": [f for f in ("owner", "hosting") if not system.get(f)]}
    return {"capability": "unknown", "confidence": 0.3, "rationale": "Name and metadata do not identify the function.",
            "missing_metadata": [f for f in ("capability", "owner", "hosting") if not system.get(f)]}


@stub_handler("capability_assessment")
def _assess(v):
    from agents.assessment_agent import heuristic_answer
    facts, rules = _obj(v["facts"]), _obj(v["rules"])
    risk = _obj(v["risk"])
    ans = heuristic_answer(facts, rules, risk)
    ans["confidence"] = min(0.95, ans["confidence"] + 0.03)
    return ans


@stub_handler("event_routing")
def _route(v):
    event = _obj(v["event"])
    et = str(event.get("eventType", "")).upper()
    if "RECON" in et or "BALANCE" in et:
        return {"playbook": "RECONCILIATION", "confidence": 0.78, "rationale": "Event type mentions reconciliation/balances."}
    if "FAIL" in et or "ERROR" in et or "OUTAGE" in et:
        return {"playbook": "SELF_HEAL", "confidence": 0.74, "rationale": "Event type describes a failure."}
    return {"playbook": "MANUAL", "confidence": 0.4, "rationale": "Event type is not recognisable."}


@stub_handler("failure_diagnosis")
def _diagnose(v):
    text = json.dumps(_obj(v["incident"])).lower() + json.dumps(_obj(v["logs"])).lower()
    if "timed out" in text or "timeout" in text or "unavailable" in text:
        return {"error_class": "TRANSIENT", "action": "RETRY", "confidence": 0.81,
                "diagnosis": "The logs show timeouts / unavailability; a retry is safe."}
    if "token" in text or "credential" in text:
        return {"error_class": "AUTH", "action": "REFRESH_CREDENTIAL", "confidence": 0.8,
                "diagnosis": "The logs mention an expired credential."}
    return {"error_class": "UNKNOWN", "action": "ESCALATE", "confidence": 0.45,
            "diagnosis": "The evidence does not point to a safe automatic fix."}


@stub_handler("mapping_proposal")
def _mapping(v):
    err = _obj(v["error"])
    sample = str(err.get("sample_value", ""))
    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", sample):
        first = int(sample[:2])
        pattern = "%d/%m/%Y" if first > 12 else "%m/%d/%Y"
        return {"transform": "date_format", "params": {"from": pattern}, "confidence": 0.7,
                "rationale": f"Sample {sample} looks like a slash-separated date."}
    return {"transform": "strip", "params": {}, "confidence": 0.2, "rationale": "No recognisable pattern."}


@stub_handler("discrepancy_explanation")
def _explain(v):
    groups = _obj(v["groups"])
    ctx = json.dumps(_obj(v["context"])).lower()
    out = []
    for g in groups:
        if g.get("type") == "MISSING_IN_TARGET" and "incident" in ctx:
            out.append({"group_id": g["group_id"], "likely_cause": "Records lost while an integration was failing in this wave.",
                        "suggested_class": "SYNC_GAP", "confidence": 0.8})
        else:
            out.append({"group_id": g["group_id"], "likely_cause": "No supported explanation in the evidence.",
                        "suggested_class": "EXCEPTION", "confidence": 0.4})
    return {"explanations": out}


@stub_handler("governance_summary")
def _summary(v):
    findings = _obj(v["findings"])
    plan = _obj(v["plan"])
    return {"summary": f"Plan with {plan.get('waves')} waves and {plan.get('items')} items, overall risk {plan.get('risk')}. "
                       f"{len(findings)} policy findings are listed for review.",
            "key_risks": [f for f in findings][:3]}
