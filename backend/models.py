"""Control-plane schema (database `merger_control`).

Holds everything the merger produces: what was assessed, what was planned,
who approved what, what ran, what broke, how it was healed, what still
disagrees, and the audit trail. Workers write here; the reporting API and
dashboard read from here.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import (JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, MetaData, Numeric, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from banks.models import NAMING


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class ControlBase(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class Merger(ControlBase):
    __tablename__ = "mergers"
    merger_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    acquirer_bank_id: Mapped[str] = mapped_column(String(32))
    acquired_bank_id: Mapped[str] = mapped_column(String(32))
    config_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(40), default="CREATED")
    final_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    completed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MergerBank(ControlBase):
    """The 'banks' table of the control plane: which banks take part and how to reach them."""
    __tablename__ = "merger_banks"
    __table_args__ = (UniqueConstraint("merger_id", "bank_id", name="uq_merger_bank"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(ForeignKey("mergers.merger_id", ondelete="CASCADE"))
    bank_id: Mapped[str] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(20))
    display_name: Mapped[str] = mapped_column(String(120))
    api_base_url: Mapped[str] = mapped_column(String(300))
    schema_family: Mapped[str] = mapped_column(String(20))


class InventorySnapshot(ControlBase):
    __tablename__ = "inventory_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(ForeignKey("mergers.merger_id", ondelete="CASCADE"), index=True)
    bank_id: Mapped[str] = mapped_column(String(32))
    captured_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    raw: Mapped[dict] = mapped_column(JSON)


class NormalizedSystem(ControlBase):
    """Applications / technology systems of both banks in one schema."""
    __tablename__ = "normalized_systems"
    __table_args__ = (UniqueConstraint("merger_id", "system_id", name="uq_norm_system"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(ForeignKey("mergers.merger_id", ondelete="CASCADE"), index=True)
    bank_id: Mapped[str] = mapped_column(String(32))
    side: Mapped[str] = mapped_column(String(10))
    system_id: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(200))
    capability: Mapped[str | None] = mapped_column(String(60), nullable=True)
    capability_source: Mapped[str] = mapped_column(String(20), default="inventory")   # inventory | keyword | llm | unknown
    system_type: Mapped[str] = mapped_column(String(30))
    criticality: Mapped[str] = mapped_column(String(10))
    is_core: Mapped[bool] = mapped_column(Boolean, default=False)
    attributes: Mapped[dict] = mapped_column(JSON, default=dict)


class DependencyEdge(ControlBase):
    __tablename__ = "dependency_edges"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(ForeignKey("mergers.merger_id", ondelete="CASCADE"), index=True)
    from_system: Mapped[str] = mapped_column(String(40))
    to_system: Mapped[str] = mapped_column(String(40))
    dependency_type: Mapped[str] = mapped_column(String(30))
    is_critical: Mapped[bool] = mapped_column(Boolean, default=False)


class Assessment(ControlBase):
    __tablename__ = "assessments"
    __table_args__ = (UniqueConstraint("merger_id", "system_id", name="uq_assessment_system"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(ForeignKey("mergers.merger_id", ondelete="CASCADE"), index=True)
    system_id: Mapped[str] = mapped_column(String(40))
    bank_id: Mapped[str] = mapped_column(String(32))
    capability: Mapped[str | None] = mapped_column(String(60), nullable=True)
    counterpart_ids: Mapped[list] = mapped_column(JSON, default=list)
    recommendation: Mapped[str] = mapped_column(String(10))
    item_kind: Mapped[str | None] = mapped_column(String(20), nullable=True)
    risk_level: Mapped[str] = mapped_column(String(10))
    risk_score: Mapped[int] = mapped_column(Integer)
    confidence: Mapped[float] = mapped_column(Float)
    decided_by: Mapped[str] = mapped_column(String(30))       # RULE | AGENT_LLM | AGENT_HEURISTIC
    mandatory_rule_id: Mapped[str | None] = mapped_column(String(20), nullable=True)
    rule_results: Mapped[list] = mapped_column(JSON, default=list)
    dependencies: Mapped[list] = mapped_column(JSON, default=list)
    reasoning: Mapped[list] = mapped_column(JSON, default=list)
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    required_approvals: Mapped[list] = mapped_column(JSON, default=list)
    sequence_hint: Mapped[str | None] = mapped_column(String(30), nullable=True)
    recommended_wave: Mapped[int | None] = mapped_column(Integer, nullable=True)
    effort_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    agent_iterations: Mapped[int] = mapped_column(Integer, default=0)
    agent_trace: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class MigrationPlan(ControlBase):
    __tablename__ = "migration_plans"
    plan_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    merger_id: Mapped[str] = mapped_column(ForeignKey("mergers.merger_id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(30))   # DRAFT | IN_REVIEW | PLAN_READY | APPROVED | REJECTED | BLOCKED | EXECUTING | COMPLETED | ...
    risk_level: Mapped[str] = mapped_column(String(10))
    retained: Mapped[list] = mapped_column(JSON, default=list)
    review_items: Mapped[list] = mapped_column(JSON, default=list)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
    waves: Mapped[list["MigrationWave"]] = relationship(back_populates="plan", cascade="all, delete-orphan",
                                                        order_by="MigrationWave.wave_number")


class MigrationWave(ControlBase):
    __tablename__ = "migration_waves"
    __table_args__ = (UniqueConstraint("plan_id", "wave_number", name="uq_wave_number"),)
    wave_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("migration_plans.plan_id", ondelete="CASCADE"), index=True)
    wave_number: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(30), default="PLANNED")
    risk_level: Mapped[str] = mapped_column(String(10))
    reconcile_entities: Mapped[list] = mapped_column(JSON, default=list)
    required_approvals: Mapped[list] = mapped_column(JSON, default=list)
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    plan: Mapped[MigrationPlan] = relationship(back_populates="waves")
    items: Mapped[list["MigrationItem"]] = relationship(back_populates="wave", cascade="all, delete-orphan")


class MigrationItem(ControlBase):
    __tablename__ = "migration_items"
    item_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    wave_id: Mapped[str] = mapped_column(ForeignKey("migration_waves.wave_id", ondelete="CASCADE"), index=True)
    plan_id: Mapped[str] = mapped_column(String(80), index=True)
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    system_id: Mapped[str] = mapped_column(String(40))
    target_system_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    action: Mapped[str] = mapped_column(String(10))
    item_kind: Mapped[str] = mapped_column(String(20))       # DATA | INTEGRATION | PLATFORM
    entities: Mapped[list] = mapped_column(JSON, default=list)
    integrations: Mapped[list] = mapped_column(JSON, default=list)
    depends_on: Mapped[list] = mapped_column(JSON, default=list)
    risk_level: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(30), default="PLANNED")   # PLANNED | IN_PROGRESS | MIGRATED | FAILED | RECOVERED | FALLBACK | ROLLED_BACK
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    migration_batch_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    records_migrated: Mapped[dict] = mapped_column(JSON, default=dict)
    records_rejected: Mapped[list] = mapped_column(JSON, default=list)
    route_changes: Mapped[list] = mapped_column(JSON, default=list)
    details: Mapped[dict] = mapped_column(JSON, default=dict)   # planner metadata: approvals, mandatory rule, sequence class
    last_error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
    wave: Mapped[MigrationWave] = relationship(back_populates="items")


class ApprovalRecord(ControlBase):
    __tablename__ = "approval_records"
    approval_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    workflow_id: Mapped[str] = mapped_column(String(80), index=True)
    workflow_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    task_ref: Mapped[str] = mapped_column(String(120))
    subject_type: Mapped[str] = mapped_column(String(40))    # PLAN | ARCHITECTURE_REVIEW | WAVE | ROLLBACK | MAPPING | FALLBACK | ESCALATION | EXCEPTIONS | PLAYBOOK
    subject_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    approval_group: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(300))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="PENDING")   # PENDING | APPROVED | REJECTED | TIMED_OUT
    decided_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    decision_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    edits: Mapped[list] = mapped_column(JSON, default=list)
    escalation_level: Mapped[int] = mapped_column(Integer, default=0)
    escalation_history: Mapped[list] = mapped_column(JSON, default=list)
    channel: Mapped[str | None] = mapped_column(String(40), nullable=True)   # ORKES_HUMAN_TASK | LOCAL_SIMULATED | DASHBOARD
    requested_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    due_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class HealAttempt(ControlBase):
    __tablename__ = "heal_attempts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    workflow_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    item_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    integration_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_class: Mapped[str] = mapped_column(String(30))
    classified_by: Mapped[str] = mapped_column(String(30))
    action: Mapped[str] = mapped_column(String(40))
    outcome: Mapped[str] = mapped_column(String(20))       # RECOVERED | FALLBACK | ESCALATED
    approval_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class FailureEvent(ControlBase):
    __tablename__ = "failure_events"
    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(200), unique=True)     # de-duplication
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    source_workflow: Mapped[str | None] = mapped_column(String(80), nullable=True)
    workflow_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    parent_workflow_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    failed_task: Mapped[str | None] = mapped_column(String(120), nullable=True)
    integration_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    routed_to: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ReconciliationRun(ControlBase):
    __tablename__ = "reconciliation_runs"
    run_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    wave_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    entities: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="RUNNING")   # MATCHED | FIXED | NEEDS_REPAIR | EXCEPTIONS
    control_totals: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    batches: Mapped[list["ReconciliationBatch"]] = relationship(cascade="all, delete-orphan")


class ReconciliationBatch(ControlBase):
    __tablename__ = "reconciliation_batches"
    batch_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("reconciliation_runs.run_id", ondelete="CASCADE"), index=True)
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    entity: Mapped[str] = mapped_column(String(40))
    key_from: Mapped[str] = mapped_column(String(80))
    key_to: Mapped[str] = mapped_column(String(80))
    source_count: Mapped[int] = mapped_column(Integer, default=0)
    target_count: Mapped[int] = mapped_column(Integer, default=0)
    source_total: Mapped[Decimal | None] = mapped_column(Numeric(20, 2), nullable=True)
    target_total: Mapped[Decimal | None] = mapped_column(Numeric(20, 2), nullable=True)
    mismatches: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ReconciliationDiscrepancy(ControlBase):
    __tablename__ = "reconciliation_discrepancies"
    __table_args__ = (Index("ix_discrepancy_merger_status", "merger_id", "status"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(ForeignKey("reconciliation_batches.batch_id", ondelete="CASCADE"), index=True)
    run_id: Mapped[str] = mapped_column(String(120), index=True)
    merger_id: Mapped[str] = mapped_column(String(40))
    entity: Mapped[str] = mapped_column(String(40))
    business_key: Mapped[str] = mapped_column(String(80))
    discrepancy_type: Mapped[str] = mapped_column(String(30))
    field: Mapped[str | None] = mapped_column(String(60), nullable=True)
    source_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_issue: Mapped[str | None] = mapped_column(String(60), nullable=True)
    classification: Mapped[str | None] = mapped_column(String(40), nullable=True)
    classified_by: Mapped[str | None] = mapped_column(String(30), nullable=True)
    resolution: Mapped[str | None] = mapped_column(String(20), nullable=True)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="OPEN")   # OPEN | FIXED | NEEDS_REPAIR | EXCEPTION | ACCEPTED


class RollbackRecord(ControlBase):
    __tablename__ = "rollback_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    wave_id: Mapped[str] = mapped_column(String(100))
    decided_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    items: Mapped[list] = mapped_column(JSON, default=list)
    routes_restored: Mapped[list] = mapped_column(JSON, default=list)
    records_removed: Mapped[dict] = mapped_column(JSON, default=dict)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    verification: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(30))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class FieldMappingRegistry(ControlBase):
    __tablename__ = "field_mapping_registry"
    __table_args__ = (UniqueConstraint("merger_id", "entity", "target_field", name="uq_mapping_field"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    entity: Mapped[str] = mapped_column(String(40))
    target_field: Mapped[str] = mapped_column(String(60))
    transform: Mapped[str] = mapped_column(String(40))
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20))   # ACTIVE | INACTIVE | PROPOSED | REJECTED
    origin: Mapped[str] = mapped_column(String(20))   # CONFIG | HEAL_PROPOSAL | LLM_PROPOSAL
    approved_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    approval_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class WorkflowExecution(ControlBase):
    __tablename__ = "workflow_executions"
    execution_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    workflow_name: Mapped[str] = mapped_column(String(80))
    parent_execution_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    engine: Mapped[str] = mapped_column(String(20))   # ORKES | CONDUCTOR_OSS | LOCAL_EXECUTOR
    status: Mapped[str] = mapped_column(String(30))
    output_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    task_count: Mapped[int] = mapped_column(Integer, default=0)
    input: Mapped[dict] = mapped_column(JSON, default=dict)
    output: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditEvent(ControlBase):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(String(40), index=True)
    event_type: Mapped[str] = mapped_column(String(60))
    actor: Mapped[str] = mapped_column(String(120))
    workflow_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(160), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)


class LLMCall(ControlBase):
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    purpose: Mapped[str] = mapped_column(String(60))
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str | None] = mapped_column(String(80), nullable=True)
    prompt_name: Mapped[str] = mapped_column(String(80))
    success: Mapped[bool] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class MergerReport(ControlBase):
    __tablename__ = "merger_reports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    merger_id: Mapped[str] = mapped_column(ForeignKey("mergers.merger_id", ondelete="CASCADE"), index=True)
    final_status: Mapped[str] = mapped_column(String(40))
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


def create_schema(engine) -> None:
    ControlBase.metadata.create_all(engine)


def drop_schema(engine) -> None:
    ControlBase.metadata.drop_all(engine)
