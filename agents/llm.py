"""LLM provider abstraction used by every LLM step in the twelve workflows.

Providers (llm.provider in the merger YAML, usually from LLM_PROVIDER):
  none       LLM disabled. Callers fall back to deterministic logic or a person.
  openai     Any OpenAI-compatible /chat/completions endpoint (OpenAI, Azure
             OpenAI-compatible gateways, Ollama, vLLM, LM Studio). LLM_BASE_URL,
             LLM_API_KEY, LLM_MODEL.
  anthropic  Anthropic Messages API. LLM_API_KEY, LLM_MODEL.
  stub       Deterministic test double used by the test-suite and offline demos.
             It is NOT a language model; results are labelled provider=stub.

Every call asks for a JSON object, validates it against a Pydantic schema,
retries transport failures (llm.max_retries), honours llm.timeout_seconds,
and records provider, model, latency, tokens and cost (never the API key; the
prompt text only when audit.log_llm_prompts is true).
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml
from pydantic import BaseModel, ValidationError

from backend.config import LLMConfig

log = logging.getLogger("merger.llm")
PROMPT_DIR = Path(__file__).resolve().parent / "prompts"


@dataclass
class LLMResult:
    ok: bool
    data: dict | None = None
    error: str | None = None
    provider: str = "none"
    model: str | None = None
    prompt_name: str = ""
    latency_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    attempts: int = 0
    raw_text: str = field(default="", repr=False)

    def meta(self) -> dict:
        return {"provider": self.provider, "model": self.model, "prompt": self.prompt_name, "ok": self.ok,
                "latencyMs": self.latency_ms, "inputTokens": self.input_tokens, "outputTokens": self.output_tokens,
                "costUsd": round(self.cost_usd, 6), "error": self.error}


def load_prompt(name: str) -> dict:
    with open(PROMPT_DIR / f"{name}.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def render(name: str, variables: dict) -> tuple[str, str]:
    p = load_prompt(name)
    blob = {k: (v if isinstance(v, str) else json.dumps(v, indent=1, default=str)) for k, v in variables.items()}
    return p["system"].strip(), p["user"].format(**blob).strip()


def _extract_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(json)?", "", text).rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("no JSON object in the reply")
    return json.loads(text[start:end + 1])


# ------------------------------------------------------------------ stub provider (tests / offline demo)

STUB_HANDLERS: dict[str, Callable[[dict], dict]] = {}


def stub_handler(prompt_name: str):
    def deco(fn):
        STUB_HANDLERS[prompt_name] = fn
        return fn
    return deco


class LLMClient:
    def __init__(self, cfg: LLMConfig, recorder: Callable[..., None] | None = None, log_prompts: bool = False):
        self.cfg, self.recorder, self.log_prompts = cfg, recorder, log_prompts

    @property
    def provider(self) -> str:
        return self.cfg.provider

    def enabled(self, purpose: str) -> bool:
        return self.cfg.provider != "none" and self.cfg.use_for.get(purpose, False)

    def complete_json(self, purpose: str, prompt_name: str, variables: dict, schema: type[BaseModel]) -> LLMResult:
        if not self.enabled(purpose):
            return LLMResult(ok=False, error=f"LLM disabled for {purpose} (provider={self.cfg.provider})",
                             provider=self.cfg.provider, prompt_name=prompt_name)
        system, user = render(prompt_name, variables)
        res = LLMResult(ok=False, provider=self.cfg.provider, model=self.cfg.model or None, prompt_name=prompt_name)
        t0 = time.perf_counter()
        last_err = None
        for attempt in range(1, self.cfg.max_retries + 2):
            res.attempts = attempt
            try:
                text, usage = self._call(prompt_name, variables, system, user)
                res.raw_text = text
                res.input_tokens += usage.get("input", 0)
                res.output_tokens += usage.get("output", 0)
                try:
                    res.data = schema.model_validate(_extract_json(text)).model_dump()
                    res.ok = True
                except (ValueError, ValidationError) as e:
                    res.error = f"invalid structured output: {str(e)[:300]}"
                break                                   # a bad answer is not a transport error; do not retry here
            except _Retryable as e:
                last_err = str(e)
                time.sleep(min(2 ** attempt * 0.25, 4))
            except Exception as e:  # non-retryable provider error
                last_err = f"{type(e).__name__}: {e}"
                break
        if not res.ok and res.error is None:
            res.error = last_err
        res.latency_ms = int((time.perf_counter() - t0) * 1000)
        price = self.cfg.price_per_million_tokens
        res.cost_usd = (res.input_tokens * price.get("input", 0) + res.output_tokens * price.get("output", 0)) / 1_000_000
        log.info("llm purpose=%s provider=%s model=%s ok=%s ms=%s in=%s out=%s err=%s", purpose, res.provider, res.model,
                 res.ok, res.latency_ms, res.input_tokens, res.output_tokens, (res.error or "")[:120])
        if self.log_prompts:
            log.info("llm prompt %s: %s", prompt_name, user[:4000])
        if self.recorder:
            try:
                self.recorder(purpose=purpose, provider=res.provider, model=res.model, prompt_name=prompt_name,
                              success=res.ok, error=res.error, latency_ms=res.latency_ms, input_tokens=res.input_tokens,
                              output_tokens=res.output_tokens, cost_usd=res.cost_usd)
            except Exception:
                log.exception("could not record LLM call")
        return res

    # -------------------------------------------------------------- providers
    def _call(self, prompt_name: str, variables: dict, system: str, user: str) -> tuple[str, dict]:
        p = self.cfg.provider
        if p == "stub":
            handler = STUB_HANDLERS.get(prompt_name)
            if handler is None:
                raise RuntimeError(f"no stub handler for {prompt_name}")
            out = handler(variables)
            text = out if isinstance(out, str) else json.dumps(out)
            return text, {"input": len(user) // 4, "output": len(text) // 4}
        if not self.cfg.api_key and p == "anthropic":
            raise RuntimeError("LLM_API_KEY is not set")
        if not self.cfg.model:
            raise RuntimeError("LLM_MODEL is not set")
        timeout = httpx.Timeout(self.cfg.timeout_seconds)
        try:
            if p == "openai":
                base = (self.cfg.base_url or "https://api.openai.com/v1").rstrip("/")
                headers = {"Authorization": f"Bearer {self.cfg.api_key}"} if self.cfg.api_key else {}
                body = {"model": self.cfg.model, "temperature": self.cfg.temperature, "max_tokens": self.cfg.max_output_tokens,
                        "response_format": {"type": "json_object"},
                        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
                r = httpx.post(f"{base}/chat/completions", json=body, headers=headers, timeout=timeout)
                self._raise(r)
                j = r.json()
                u = j.get("usage") or {}
                return j["choices"][0]["message"]["content"], {"input": u.get("prompt_tokens", 0), "output": u.get("completion_tokens", 0)}
            if p == "anthropic":
                base = (self.cfg.base_url or "https://api.anthropic.com").rstrip("/")
                body = {"model": self.cfg.model, "max_tokens": self.cfg.max_output_tokens, "temperature": self.cfg.temperature,
                        "system": system + "\nReply with a single JSON object and nothing else.",
                        "messages": [{"role": "user", "content": user}]}
                r = httpx.post(f"{base}/v1/messages", json=body, timeout=timeout,
                               headers={"x-api-key": self.cfg.api_key, "anthropic-version": "2023-06-01"})
                self._raise(r)
                j = r.json()
                text = "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")
                u = j.get("usage") or {}
                return text, {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0)}
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise _Retryable(f"{type(e).__name__}: {e}")
        raise RuntimeError(f"unsupported provider {p}")

    @staticmethod
    def _raise(r: httpx.Response):
        if r.status_code in (408, 429, 500, 502, 503, 504, 529):
            raise _Retryable(f"HTTP {r.status_code}")
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")


class _Retryable(Exception):
    pass


def client_for(cfg, store=None) -> LLMClient:
    """cfg is a MergerConfig; store (optional) records each call in llm_calls."""
    recorder = store.record_llm_call if store is not None else None
    return LLMClient(cfg.llm, recorder=recorder, log_prompts=cfg.audit.log_llm_prompts)


# ------------------------------------------------------------------ structured output schemas

class CapabilityTag(BaseModel):
    capability: str
    confidence: float
    rationale: str
    missing_metadata: list[str] = []


class EvidenceItem(BaseModel):
    fact: str
    value: Any = None
    claim: str


class AssessmentAnswer(BaseModel):
    recommendation: str
    risk_level: str
    confidence: float
    reasoning: list[str]
    evidence: list[EvidenceItem]
    sequence_hint: str
    additional_approvals: list[str] = []
    missing_information: list[str] = []


class PlaybookSuggestion(BaseModel):
    playbook: str
    confidence: float
    rationale: str


class Diagnosis(BaseModel):
    error_class: str
    action: str
    confidence: float
    diagnosis: str


class MappingProposal(BaseModel):
    transform: str
    params: dict = {}
    confidence: float
    rationale: str


class DiscrepancyExplanation(BaseModel):
    group_id: str
    likely_cause: str
    suggested_class: str
    confidence: float


class DiscrepancyExplanations(BaseModel):
    explanations: list[DiscrepancyExplanation]


class GovernanceSummary(BaseModel):
    summary: str
    key_risks: list[str] = []


# Load the stub handlers so provider=stub works wherever this module is imported.
from agents import stub_responses  # noqa: E402,F401
