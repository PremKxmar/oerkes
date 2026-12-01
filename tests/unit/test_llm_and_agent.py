import json
import logging

import httpx
import pytest

from agents import llm as llm_mod
from agents.assessment_agent import assess_system, heuristic_answer
from agents.llm import STUB_HANDLERS, AssessmentAnswer, LLMClient


def llm_cfg(cfg, **over):
    return cfg.llm.model_copy(update=over)


# ------------------------------------------------------------------ provider layer

def test_disabled_provider_never_calls_out(cfg, monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("network call with provider=none"))
    res = LLMClient(llm_cfg(cfg, provider="none")).complete_json("capability_assessment", "event_routing",
                                                                  {"allowed": [], "event": {}}, llm_mod.PlaybookSuggestion)
    assert not res.ok and "disabled" in res.error


def test_openai_compatible_provider_retries_parses_and_costs(cfg, monkeypatch, caplog):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append((url, headers, json))
        req = httpx.Request("POST", url)
        if len(calls) == 1:
            return httpx.Response(429, request=req, text="slow down")
        body = {"choices": [{"message": {"content": '```json\n{"playbook": "RECONCILIATION", "confidence": 0.9, "rationale": "r"}\n```'}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 200}}
        return httpx.Response(200, request=req, json=body)

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(llm_mod.time, "sleep", lambda s: None)
    recorded = []
    c = LLMClient(llm_cfg(cfg, provider="openai", model="m-1", api_key="sk-secret-123", base_url="http://llm.local/v1",
                          price_per_million_tokens={"input": 2.0, "output": 10.0}), recorder=lambda **kw: recorded.append(kw))
    with caplog.at_level(logging.INFO):
        res = c.complete_json("event_routing", "event_routing", {"allowed": ["RECONCILIATION"], "event": {"eventType": "X"}},
                              llm_mod.PlaybookSuggestion)
    assert res.ok and res.data["playbook"] == "RECONCILIATION" and res.attempts == 2
    assert (res.input_tokens, res.output_tokens) == (1000, 200) and res.cost_usd == pytest.approx(0.004)
    assert calls[-1][0] == "http://llm.local/v1/chat/completions" and calls[-1][2]["response_format"] == {"type": "json_object"}
    assert recorded and recorded[0]["success"] and "sk-secret-123" not in caplog.text


def test_anthropic_provider_shape(cfg, monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        assert url.endswith("/v1/messages") and headers["x-api-key"] == "k" and json["model"] == "claude-x"
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "content": [{"type": "text", "text": '{"playbook": "MANUAL", "confidence": 0.4, "rationale": "unsure"}'}],
            "usage": {"input_tokens": 50, "output_tokens": 9}})
    monkeypatch.setattr(httpx, "post", fake_post)
    res = LLMClient(llm_cfg(cfg, provider="anthropic", model="claude-x", api_key="k")).complete_json(
        "event_routing", "event_routing", {"allowed": ["MANUAL"], "event": {}}, llm_mod.PlaybookSuggestion)
    assert res.ok and res.data["playbook"] == "MANUAL" and res.output_tokens == 9


def test_invalid_structured_output_is_reported_not_used(cfg, monkeypatch):
    monkeypatch.setitem(STUB_HANDLERS, "event_routing", lambda v: {"playbook": "X"})          # missing fields
    res = LLMClient(llm_cfg(cfg, provider="stub")).complete_json("event_routing", "event_routing", {"allowed": [], "event": {}},
                                                                  llm_mod.PlaybookSuggestion)
    assert not res.ok and "invalid structured output" in res.error


# ------------------------------------------------------------------ LangGraph agent

def ctx_for(cfg):
    def s(sid, side, cap, **kw):
        return {"system_id": sid, "bank_id": "bank_a" if side == "acquirer" else "bank_b", "side": side, "name": sid,
                "capability": cap, "capability_source": "inventory", "type": kw.get("type", "application"),
                "criticality": kw.get("crit", "high"), "is_core": kw.get("core", False), "interfaces": kw.get("ifaces", ["REST"]),
                "data_entities": kw.get("data", []), "regulatory_tags": [], "regulatory_hold": False, "technology": [],
                "depends_on": kw.get("deps", []), "integrations": [], "owner": "o", "hosting": "h"}
    systems = [s("A-CORE", "acquirer", "core_banking", core=True, crit="critical"), s("A-LOS", "acquirer", "loan_origination"),
               s("B-CORE", "acquired", "core_banking", core=True, crit="critical", data=["customers"]),
               s("B-LOS", "acquired", "loan_origination", ifaces=["SOAP"], data=["loans"],
                 deps=[{"system_id": "B-CORE", "type": "data_reference", "critical": True}])]
    return {"cfg": cfg, "systems": {x["system_id"]: x for x in systems},
            "edges": [{"from": "B-LOS", "to": "B-CORE", "type": "data_reference", "critical": True}],
            "active_mappings": {"customers": set(), "loans": set()}}


def stub_cfg(cfg, **agent):
    return cfg.model_copy(update={"llm": llm_cfg(cfg, provider="stub"), "agent": cfg.agent.model_copy(update=agent)})


def test_agent_recovers_from_invalid_answers_within_the_budget(cfg, monkeypatch):
    c = stub_cfg(cfg)
    answers = iter([{"recommendation": "MIGRATE", "risk_level": "MEDIUM", "confidence": 0.8, "reasoning": ["x"],
                     "evidence": [{"fact": "made_up_fact", "value": 1, "claim": "hallucinated"}], "sequence_hint": "CORE_LINKED"},
                    "not json at all"])

    def handler(v):
        try:
            return next(answers)
        except StopIteration:
            return {"recommendation": "MIGRATE", "risk_level": "MEDIUM", "confidence": 0.8, "reasoning": ["ok"],
                    "evidence": [{"fact": "has_data", "value": True, "claim": "loans"}], "sequence_hint": "CORE_LINKED"}
    monkeypatch.setitem(STUB_HANDLERS, "capability_assessment", handler)
    out = assess_system(c, ctx_for(c), "B-LOS", LLMClient(c.llm))
    assert out["decided_by"] == "AGENT_LLM" and out["agent_iterations"] == 3
    assert out["agent_trace"].count("validate!") == 2 and len(out["llm_calls"]) == 3
    assert out["recommendation"] == "MIGRATE" and "architecture-review" in out["required_approvals"]   # R-015 core-linked


def test_agent_falls_back_after_max_reasoning_iterations(cfg, monkeypatch):
    c = stub_cfg(cfg, max_reasoning_iterations=2)
    monkeypatch.setitem(STUB_HANDLERS, "capability_assessment", lambda v: {"recommendation": "DELETE_IT"})
    out = assess_system(c, ctx_for(c), "B-LOS", LLMClient(c.llm))
    assert out["decided_by"] == "AGENT_HEURISTIC_FALLBACK" and out["agent_iterations"] == 2 and len(out["llm_calls"]) == 2
    assert any("invalid after 2 attempt" in r for r in out["reasoning"])


def test_policy_guard_never_lets_the_llm_override_a_mandatory_rule(cfg, monkeypatch):
    c = stub_cfg(cfg, max_reasoning_iterations=1)
    monkeypatch.setitem(STUB_HANDLERS, "capability_assessment", lambda v: {
        "recommendation": "KEEP", "risk_level": "LOW", "confidence": 0.99, "reasoning": ["keep the old core"],
        "evidence": [{"fact": "is_core", "value": True, "claim": "core"}], "sequence_hint": "CORE_DATA"})
    out = assess_system(c, ctx_for(c), "B-CORE", LLMClient(c.llm))     # forced through the agent path
    assert out["recommendation"] == "MIGRATE" and out["mandatory_rule_id"] == "R-011" and out["risk_level"] == "HIGH"
    assert "architecture-review" in out["required_approvals"]


def test_low_confidence_requires_architecture_review(cfg, monkeypatch):
    c = stub_cfg(cfg)
    ctx = ctx_for(c)
    ctx["systems"]["B-LOS"]["depends_on"] = []
    ctx["edges"] = []
    monkeypatch.setitem(STUB_HANDLERS, "capability_assessment", lambda v: {
        "recommendation": "MIGRATE", "risk_level": "LOW", "confidence": 0.5, "reasoning": ["unsure"],
        "evidence": [{"fact": "has_data", "value": True, "claim": "loans"}], "sequence_hint": "BUSINESS_APP"})
    out = assess_system(c, ctx, "B-LOS", LLMClient(c.llm))
    assert "architecture-review" in out["required_approvals"] and out["risk_level"] == "LOW"     # score 30: high 20 + SOAP/REST 10
    assert any("below 0.7" in r for r in out["reasoning"])
    assert out["risk_breakdown"] == {"criticality": 20, "interface_mismatch": 10}


def test_langgraph_recursion_limit_is_a_safety_net(cfg, monkeypatch):
    c = stub_cfg(cfg, max_reasoning_iterations=3, langgraph_recursion_limit=5)
    monkeypatch.setitem(STUB_HANDLERS, "capability_assessment", lambda v: "garbage")
    out = assess_system(c, ctx_for(c), "B-LOS", LLMClient(c.llm))
    assert out["agent_trace"] == ["recursion_limit"] and "architecture-review" in out["required_approvals"]


def test_heuristic_answer_is_schema_valid(cfg):
    ctx = ctx_for(cfg)
    from backend.rules import evaluate_assessment_rules, risk_score, system_facts
    f = system_facts(ctx["systems"]["B-LOS"], ctx)
    h = heuristic_answer(f, evaluate_assessment_rules(cfg.rules["assessment_rules"], f), risk_score(f, cfg))
    AssessmentAnswer.model_validate(h)
    assert h["recommendation"] == "MIGRATE" and h["sequence_hint"] == "CORE_LINKED" and h["confidence"] < 0.7
    assert json.dumps(h)
