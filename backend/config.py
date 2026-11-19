"""Merger configuration: loading, ${ENV} substitution and schema validation.

    python -m backend.config validate mrg-042      # exit 1 with errors if invalid
    python -m backend.config show mrg-042          # print the resolved config (secrets masked)

A merger is described by config/mergers/<merger-id>.yaml, which points at a
shared rules file and a per-pair mappings file. The merger id is also the
Orkes correlationId, so every worker can load the config from its task input.
"""
from __future__ import annotations

import json
import os
import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from scripts.env import load_env

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.getenv("MERGER_CONFIG_DIR", ROOT / "config" / "mergers"))

RISK_LEVELS = ["LOW", "MEDIUM", "HIGH"]
DECISIONS = ["KEEP", "REPLACE", "MIGRATE"]
_ENV_REF = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MergerIdentity(Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,40}$")
    name: str
    acquirer: str
    target: str


class BankConfig(Strict):
    display_name: str
    role: Literal["acquirer", "acquired"]
    schema_family: Literal["modern", "legacy"]
    api_base_url: str
    api_key: str = ""
    database_url: str = ""
    seed_profile: str


class ControlPlane(Strict):
    database_url: str = ""


class CapabilityDef(Strict):
    keywords: list[str]
    stateless: bool = False


class InventoryConfig(Strict):
    sources: dict[str, Literal["api"]]
    required_metadata: list[str]
    capabilities: dict[str, CapabilityDef]


class RiskThresholds(Strict):
    medium: int = Field(ge=0, le=100)
    high: int = Field(ge=0, le=100)

    @model_validator(mode="after")
    def ordered(self):
        if self.medium >= self.high:
            raise ValueError("risk_thresholds.medium must be below risk_thresholds.high")
        return self


class AssessmentConfig(Strict):
    review_below_confidence: float = Field(ge=0, le=1)
    risk_weights: dict[str, Any]
    risk_thresholds: RiskThresholds
    effort_days: dict[str, int]


class CutoverWindow(Strict):
    days: list[Literal["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]]
    start: str = Field(pattern=r"^\d\d:\d\d$")
    end: str = Field(pattern=r"^\d\d:\d\d$")
    timezone: str


class MigrationConfig(Strict):
    strategy: Literal["dependency_ordered"]
    wave_size: int = Field(ge=1, le=50)
    require_change_board: bool
    allow_fallback: bool
    enforce_cutover_window: bool
    cutover_windows: list[CutoverWindow]
    page_size: int = Field(ge=1, le=500)
    plan_sign_off_at_or_above: Literal["LOW", "MEDIUM", "HIGH"]
    max_high_risk_per_wave: int = Field(ge=1)


class ApprovalGroup(Strict):
    members: list[str]
    escalate_to: str | None = None


class ApprovalsConfig(Strict):
    timeout_minutes: int = Field(ge=1)
    groups: dict[str, ApprovalGroup]

    @model_validator(mode="after")
    def escalation_targets_exist(self):
        for name, g in self.groups.items():
            if g.escalate_to and g.escalate_to not in self.groups:
                raise ValueError(f"approval group {name} escalates to unknown group {g.escalate_to}")
        return self


class OrkesTaskRetry(Strict):
    retry_count: int = Field(ge=0, le=10)
    retry_logic: Literal["FIXED", "EXPONENTIAL_BACKOFF", "LINEAR_BACKOFF"]
    retry_delay_seconds: int = Field(ge=0)


class RetryPolicies(Strict):
    orkes_task: OrkesTaskRetry
    bank_api: dict[str, float]
    self_heal: dict[str, float]


class SelfHealConfig(Strict):
    allow_llm_diagnosis: bool
    llm_min_confidence: float = Field(ge=0, le=1)
    safe_actions: list[str]
    approval_required_actions: list[str]
    secret_refs: dict[str, str]
    on_call_group: str


class ReconciliationConfig(Strict):
    entities: list[str]
    batch_size: int = Field(ge=1, le=5000)
    amount_tolerance: float = Field(ge=0)
    auto_fix_limit: int = Field(ge=0)
    max_repair_rounds: int = Field(ge=0, le=10)
    exceptions_to: str
    auto_correctable_fields: list[str]


class RollbackConfig(Strict):
    strategy: Literal["tagged_batch_removal_with_archive"]
    require_human_decision: bool
    restore_routes: bool
    verify_after_rollback: bool


class ExceptionHandling(Strict):
    failure_webhook_url: str = ""
    escalation_group: str
    never_retrigger: list[str]


class LLMConfig(Strict):
    provider: Literal["none", "openai", "anthropic", "stub"]
    model: str = ""
    base_url: str = ""
    api_key: str = ""
    timeout_seconds: float = Field(gt=0, le=600)
    max_retries: int = Field(ge=0, le=5)
    temperature: float = Field(ge=0, le=2)
    max_output_tokens: int = Field(ge=64, le=16000)
    price_per_million_tokens: dict[str, float]
    use_for: dict[str, bool]


class AgentConfig(Strict):
    framework: Literal["langgraph"]
    max_reasoning_iterations: int = Field(ge=1, le=10)
    langgraph_recursion_limit: int = Field(ge=5, le=200)


class EvaluationConfig(Strict):
    benchmark: str
    repetitions: int = Field(ge=1, le=20)


class AuditConfig(Strict):
    enabled: bool
    log_llm_prompts: bool
    retention_days: int


class MergerConfig(Strict):
    merger: MergerIdentity
    banks: dict[str, BankConfig]
    control_plane: ControlPlane
    rules_file: str
    mappings_file: str
    inventory: InventoryConfig
    assessment: AssessmentConfig
    migration: MigrationConfig
    approvals: ApprovalsConfig
    retry_policies: RetryPolicies
    self_heal: SelfHealConfig
    reconciliation: ReconciliationConfig
    rollback: RollbackConfig
    exception_handling: ExceptionHandling
    llm: LLMConfig
    agent: AgentConfig
    evaluation: EvaluationConfig
    audit: AuditConfig

    # Loaded from rules_file / mappings_file, not written in the merger YAML.
    rules: dict[str, Any] = Field(default_factory=dict)
    mappings: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def cross_checks(self):
        m = self.merger
        for bank_id in (m.acquirer, m.target):
            if bank_id not in self.banks:
                raise ValueError(f"merger references bank {bank_id} that is not under banks:")
        if self.banks[m.acquirer].role != "acquirer" or self.banks[m.target].role != "acquired":
            raise ValueError("merger.acquirer must have role acquirer and merger.target role acquired")
        if self.banks[m.acquirer].schema_family != "modern":
            raise ValueError("the acquirer must expose the modern ingest API (schema_family: modern)")
        groups = self.approvals.groups
        for g in [self.self_heal.on_call_group, self.reconciliation.exceptions_to, self.exception_handling.escalation_group]:
            if g not in groups:
                raise ValueError(f"approval group {g} is used but not defined under approvals.groups")
        for e in self.reconciliation.entities:
            if self.mappings and e not in self.mappings.get("entities", {}):
                raise ValueError(f"reconciliation entity {e} has no mapping in {self.mappings_file}")
        return self

    @field_validator("rules")
    @classmethod
    def rules_shape(cls, v):
        if v:
            for key in ("assessment_rules", "error_classes", "discrepancy_classes", "playbooks"):
                if key not in v:
                    raise ValueError(f"rules file is missing {key}")
            ids = [r["id"] for k in ("assessment_rules", "error_classes", "discrepancy_classes", "playbooks") for r in v[k]]
            if len(ids) != len(set(ids)):
                raise ValueError("rule ids must be unique")
            for r in v["assessment_rules"]:
                if r.get("decision") and r["decision"] not in DECISIONS:
                    raise ValueError(f"{r['id']}: decision must be one of {DECISIONS}")
        return v

    # ---- convenience accessors ----
    @property
    def id(self) -> str:
        return self.merger.id

    @property
    def acquirer(self) -> str:
        return self.merger.acquirer

    @property
    def target(self) -> str:
        return self.merger.target

    def bank(self, bank_id: str) -> BankConfig:
        return self.banks[bank_id]

    def group_members(self, group: str) -> list[str]:
        return self.approvals.groups[group].members if group in self.approvals.groups else []


def _substitute(value: Any, missing: set[str]) -> Any:
    if isinstance(value, str):
        def repl(m):
            name, default = m.group(1), m.group(2)
            v = os.environ.get(name)
            if v is None or v == "":
                if default is None:
                    missing.add(name)
                    return ""
                return default
            return v
        out = _ENV_REF.sub(repl, value)
        # keep numbers numeric after substitution (e.g. prices)
        if _ENV_REF.fullmatch(value) and re.fullmatch(r"-?\d+(\.\d+)?", out or "x"):
            return float(out) if "." in out else int(out)
        return out
    if isinstance(value, dict):
        return {k: _substitute(v, missing) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v, missing) for v in value]
    return value


def _read_yaml(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def config_path(merger_id: str) -> Path:
    return CONFIG_DIR / f"{merger_id}.yaml"


def load_raw(merger_id: str) -> tuple[dict, set[str]]:
    load_env()
    path = config_path(merger_id)
    if not path.exists():
        raise FileNotFoundError(f"No merger config at {path}. The correlationId must match a file in {CONFIG_DIR}.")
    missing: set[str] = set()
    raw = _substitute(_read_yaml(path), missing)
    base = path.parent
    raw["rules"] = _read_yaml((base / raw["rules_file"]).resolve())
    raw["mappings"] = _read_yaml((base / raw["mappings_file"]).resolve())
    return raw, missing


@lru_cache(maxsize=None)
def load_merger(merger_id: str) -> MergerConfig:
    raw, _ = load_raw(merger_id)
    return MergerConfig.model_validate(raw)


def reload() -> None:
    load_merger.cache_clear()


def list_mergers() -> list[str]:
    return sorted(p.stem for p in CONFIG_DIR.glob("*.yaml"))


def validate(merger_id: str) -> list[str]:
    """Return a list of problems (empty when the config is valid)."""
    try:
        raw, missing = load_raw(merger_id)
    except (FileNotFoundError, yaml.YAMLError) as e:
        return [str(e)]
    problems = []
    try:
        MergerConfig.model_validate(raw)
    except ValidationError as e:
        problems += [f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()]
    problems += [f"environment variable {name} is not set" for name in sorted(missing)]
    return problems


def _mask(d: Any) -> Any:
    if isinstance(d, dict):
        return {k: ("***" if any(s in k for s in ("key", "secret", "password")) and v else
                    (re.sub(r"//[^@/]*@", "//***@", v) if k == "database_url" and isinstance(v, str) else _mask(v)))
                for k, v in d.items()}
    if isinstance(d, list):
        return [_mask(x) for x in d]
    return d


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("validate", "show"):
        print(__doc__)
        return 2
    cmd, merger_id = argv
    if cmd == "validate":
        problems = validate(merger_id)
        for p in problems:
            print("INVALID:", p)
        if not problems:
            print(f"{merger_id}: valid")
        return 1 if problems else 0
    cfg = load_merger(merger_id).model_dump(exclude={"rules", "mappings"})
    print(json.dumps(_mask(cfg), indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
