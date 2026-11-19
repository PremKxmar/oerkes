"""Control-plane repository: every read/write of the merger_control database.

Workers, the approval service, the reporting API and the local executor all
go through this module, so the SQL lives in one place.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any, Iterable

from sqlalchemy import delete, func, select

from backend import models as cm
from backend.config import MergerConfig
from backend.db import engine_for, session_scope
from backend.transform import gated_fields

UTC = dt.timezone.utc


def now() -> dt.datetime:
    return dt.datetime.now(UTC)


def _iso(v):
    return v.isoformat() if isinstance(v, (dt.datetime, dt.date)) else v


ITEM_DETAIL_KEYS = ("name", "required_approvals", "mandatory_decision", "mandatory_rule_id", "sequence_class",
                    "confidence", "risk_score", "decided_by")


def to_dict(obj) -> dict:
    d = {c.name: _iso(getattr(obj, c.name)) for c in obj.__table__.columns}
    if isinstance(obj, cm.MigrationItem):
        d = {**(d.get("details") or {}), **d}     # planner metadata at top level, columns win
    return d


def ensure_schema(url: str) -> None:
    cm.create_schema(engine_for(url))


class Store:
    def __init__(self, cfg: MergerConfig):
        self.cfg = cfg
        self.mid = cfg.id
        self.url = cfg.control_plane.database_url

    def session(self):
        return session_scope(self.url)

    # ------------------------------------------------------------ merger lifecycle
    def ensure_merger(self) -> bool:
        """Create the merger row, its banks and the mapping registry if missing. Returns True when created."""
        cfg = self.cfg
        digest = hashlib.sha256(json.dumps(cfg.model_dump(mode="json", exclude={"banks", "llm", "control_plane"}),
                                           sort_keys=True).encode()).hexdigest()
        with self.session() as s:
            if s.get(cm.Merger, self.mid):
                return False
            s.add(cm.Merger(merger_id=self.mid, name=cfg.merger.name, acquirer_bank_id=cfg.acquirer,
                            acquired_bank_id=cfg.target, config_hash=digest, status="STARTED"))
            s.flush()
            for bank_id, b in cfg.banks.items():
                s.add(cm.MergerBank(merger_id=self.mid, bank_id=bank_id, role=b.role, display_name=b.display_name,
                                    api_base_url=b.api_base_url, schema_family=b.schema_family))
            for entity, f in gated_fields(cfg.mappings):
                s.add(cm.FieldMappingRegistry(merger_id=self.mid, entity=entity, target_field=f["target"],
                                              transform=f.get("transform", "copy"), params=f.get("params", {}),
                                              status="INACTIVE", origin="CONFIG"))
        self.audit("MERGER_REGISTERED", "system", subject=self.mid, details={"config_hash": digest})
        return True

    def reset(self) -> None:
        """Remove every control-plane row of this merger (demo resets)."""
        with self.session() as s:
            for model in (cm.ReconciliationDiscrepancy, cm.ReconciliationBatch, cm.ReconciliationRun, cm.MigrationItem,
                          cm.MigrationPlan, cm.Assessment,           # waves go with their plan (ON DELETE CASCADE) cm.DependencyEdge, cm.NormalizedSystem,
                          cm.InventorySnapshot, cm.ApprovalRecord, cm.HealAttempt, cm.FailureEvent, cm.RollbackRecord,
                          cm.FieldMappingRegistry, cm.WorkflowExecution, cm.AuditEvent, cm.LLMCall, cm.MergerReport,
                          cm.MergerBank):
                s.execute(delete(model).where(model.merger_id == self.mid))
            s.execute(delete(cm.Merger).where(cm.Merger.merger_id == self.mid))

    def set_merger_status(self, status: str, final: bool = False) -> None:
        with self.session() as s:
            m = s.get(cm.Merger, self.mid)
            if m:
                m.status = status
                if final:
                    m.final_status, m.completed_at = status, now()

    def merger(self) -> dict | None:
        with self.session() as s:
            m = s.get(cm.Merger, self.mid)
            return to_dict(m) if m else None

    # ------------------------------------------------------------ audit
    def audit(self, event_type: str, actor: str, *, subject: str | None = None, details: dict | None = None,
              workflow_id: str | None = None) -> None:
        if not self.cfg.audit.enabled:
            return
        with self.session() as s:
            s.add(cm.AuditEvent(merger_id=self.mid, event_type=event_type, actor=actor, subject=subject,
                                details=json.loads(json.dumps(details or {}, default=str)), workflow_id=workflow_id))

    # ------------------------------------------------------------ mapping registry
    def active_mapping_fields(self, entity: str) -> set[str]:
        base = self.cfg.mappings["entities"].get(entity, {}).get("alias_of", entity)
        with self.session() as s:
            rows = s.scalars(select(cm.FieldMappingRegistry.target_field).where(
                cm.FieldMappingRegistry.merger_id == self.mid, cm.FieldMappingRegistry.entity == base,
                cm.FieldMappingRegistry.status == "ACTIVE")).all()
        return set(rows)

    def mappings(self) -> list[dict]:
        with self.session() as s:
            return [to_dict(r) for r in s.scalars(select(cm.FieldMappingRegistry).where(
                cm.FieldMappingRegistry.merger_id == self.mid)).all()]

    def set_mapping_status(self, entity: str, field: str, status: str, *, approved_by: str | None = None,
                           approval_id: str | None = None, origin: str | None = None, params: dict | None = None) -> dict:
        with self.session() as s:
            row = s.scalar(select(cm.FieldMappingRegistry).where(
                cm.FieldMappingRegistry.merger_id == self.mid, cm.FieldMappingRegistry.entity == entity,
                cm.FieldMappingRegistry.target_field == field))
            if not row:
                row = cm.FieldMappingRegistry(merger_id=self.mid, entity=entity, target_field=field, transform="copy",
                                              params=params or {}, status=status, origin=origin or "HEAL_PROPOSAL")
                s.add(row)
            row.status = status
            if approved_by:
                row.approved_by = approved_by
            if approval_id:
                row.approval_id = approval_id
            if origin:
                row.origin = origin
            if params is not None:
                row.params = params
            s.flush()
            return to_dict(row)

    # ------------------------------------------------------------ inventory
    def save_inventory(self, bank_id: str, raw: dict) -> None:
        with self.session() as s:
            s.add(cm.InventorySnapshot(merger_id=self.mid, bank_id=bank_id, raw=raw))

    def save_normalized(self, systems: list[dict], edges: list[dict]) -> None:
        with self.session() as s:
            s.execute(delete(cm.NormalizedSystem).where(cm.NormalizedSystem.merger_id == self.mid))
            s.execute(delete(cm.DependencyEdge).where(cm.DependencyEdge.merger_id == self.mid))
            for x in systems:
                s.add(cm.NormalizedSystem(
                    merger_id=self.mid, bank_id=x["bank_id"], side=x["side"], system_id=x["system_id"], name=x["name"],
                    capability=x.get("capability"), capability_source=x.get("capability_source", "inventory"),
                    system_type=x["type"], criticality=x["criticality"], is_core=x["is_core"],
                    attributes={k: v for k, v in x.items() if k not in ("system_id", "name", "capability", "type",
                                                                         "criticality", "is_core", "bank_id", "side")}))
            for e in edges:
                s.add(cm.DependencyEdge(merger_id=self.mid, from_system=e["from"], to_system=e["to"],
                                        dependency_type=e["type"], is_critical=e["critical"]))

    def normalized_systems(self) -> list[dict]:
        with self.session() as s:
            rows = s.scalars(select(cm.NormalizedSystem).where(cm.NormalizedSystem.merger_id == self.mid)
                             .order_by(cm.NormalizedSystem.system_id)).all()
            return [{**r.attributes, "system_id": r.system_id, "name": r.name, "capability": r.capability,
                     "capability_source": r.capability_source, "type": r.system_type, "criticality": r.criticality,
                     "is_core": r.is_core, "bank_id": r.bank_id, "side": r.side} for r in rows]

    def dependency_edges(self) -> list[dict]:
        with self.session() as s:
            return [{"from": e.from_system, "to": e.to_system, "type": e.dependency_type, "critical": e.is_critical}
                    for e in s.scalars(select(cm.DependencyEdge).where(cm.DependencyEdge.merger_id == self.mid)).all()]

    # ------------------------------------------------------------ assessments
    def save_assessment(self, a: dict) -> None:
        cols = {c.name for c in cm.Assessment.__table__.columns} - {"id", "merger_id", "created_at"}
        with self.session() as s:
            row = s.scalar(select(cm.Assessment).where(cm.Assessment.merger_id == self.mid,
                                                       cm.Assessment.system_id == a["system_id"]))
            if not row:
                row = cm.Assessment(merger_id=self.mid, system_id=a["system_id"])
                s.add(row)
            for k in cols:
                if k in a:
                    setattr(row, k, json.loads(json.dumps(a[k], default=str)) if isinstance(a[k], (list, dict)) else a[k])

    def assessments(self) -> list[dict]:
        with self.session() as s:
            return [to_dict(r) for r in s.scalars(select(cm.Assessment).where(cm.Assessment.merger_id == self.mid)
                                                  .order_by(cm.Assessment.system_id)).all()]

    # ------------------------------------------------------------ plans, waves, items
    def save_plan(self, plan: dict) -> None:
        with self.session() as s:
            old = s.get(cm.MigrationPlan, plan["plan_id"])
            if old:
                s.delete(old)
                s.flush()
            p = cm.MigrationPlan(plan_id=plan["plan_id"], merger_id=self.mid, version=plan.get("version", 1),
                                 status=plan["status"], risk_level=plan["risk_level"], retained=plan.get("retained", []),
                                 review_items=plan.get("review_items", []),
                                 payload={k: v for k, v in plan.items() if k not in ("waves",)})
            s.add(p)
            s.flush()
            for w in plan["waves"]:
                wave = cm.MigrationWave(wave_id=w["wave_id"], plan_id=p.plan_id, wave_number=w["wave_number"], name=w["name"],
                                        status=w.get("status", "PLANNED"), risk_level=w["risk_level"],
                                        reconcile_entities=w.get("reconcile_entities", []),
                                        required_approvals=w.get("required_approvals", []))
                s.add(wave)
                s.flush()
                for i in w["items"]:
                    extra = {k: i[k] for k in ITEM_DETAIL_KEYS if k in i}
                    s.add(cm.MigrationItem(item_id=i["item_id"], wave_id=wave.wave_id, plan_id=p.plan_id, merger_id=self.mid,
                                           system_id=i["system_id"], target_system_id=i.get("target_system_id"),
                                           action=i["action"], item_kind=i["item_kind"], entities=i.get("entities", []),
                                           integrations=i.get("integrations", []), depends_on=i.get("depends_on", []),
                                           risk_level=i["risk_level"], status=i.get("status", "PLANNED"),
                                           details={**(i.get("details") or {}), **extra}))

    def plan(self, plan_id: str | None = None) -> dict | None:
        with self.session() as s:
            q = select(cm.MigrationPlan).where(cm.MigrationPlan.merger_id == self.mid)
            q = q.where(cm.MigrationPlan.plan_id == plan_id) if plan_id else q.order_by(cm.MigrationPlan.created_at.desc())
            p = s.scalars(q).first()
            if not p:
                return None
            out = {**p.payload, **{k: _iso(getattr(p, k)) for k in ("plan_id", "status", "risk_level", "version",
                                                                     "retained", "review_items", "created_at")}}
            out["waves"] = []
            for w in p.waves:
                wd = to_dict(w)
                wd["items"] = [to_dict(i) for i in sorted(w.items, key=lambda i: i.item_id)]
                out["waves"].append(wd)
            return out

    def set_plan_status(self, plan_id: str, status: str) -> None:
        with self.session() as s:
            p = s.get(cm.MigrationPlan, plan_id)
            if p:
                p.status = status

    def wave(self, wave_id: str) -> dict | None:
        with self.session() as s:
            w = s.get(cm.MigrationWave, wave_id)
            if not w:
                return None
            return {**to_dict(w), "items": [to_dict(i) for i in sorted(w.items, key=lambda i: i.item_id)]}

    def update_wave(self, wave_id: str, **fields) -> None:
        with self.session() as s:
            w = s.get(cm.MigrationWave, wave_id)
            for k, v in fields.items():
                setattr(w, k, v)

    def item(self, item_id: str) -> dict | None:
        with self.session() as s:
            i = s.get(cm.MigrationItem, item_id)
            return to_dict(i) if i else None

    def update_item(self, item_id: str, **fields) -> dict:
        with self.session() as s:
            i = s.get(cm.MigrationItem, item_id)
            if i is None:
                raise KeyError(f"unknown migration item {item_id}")
            for k, v in fields.items():
                if k == "attempts_inc":
                    i.attempts = (i.attempts or 0) + v
                elif k == "records_migrated_merge":
                    i.records_migrated = {**(i.records_migrated or {}), **v}
                elif k == "records_rejected_add":
                    i.records_rejected = (i.records_rejected or []) + v
                elif k == "route_changes_add":
                    i.route_changes = (i.route_changes or []) + v
                else:
                    setattr(i, k, v)
            s.flush()
            return to_dict(i)

    def items(self, **filters) -> list[dict]:
        with self.session() as s:
            q = select(cm.MigrationItem).where(cm.MigrationItem.merger_id == self.mid)
            for k, v in filters.items():
                q = q.where(getattr(cm.MigrationItem, k) == v)
            return [to_dict(i) for i in s.scalars(q.order_by(cm.MigrationItem.item_id)).all()]

    # ------------------------------------------------------------ approvals
    def open_approval(self, *, approval_id: str, workflow_id: str, workflow_name: str | None, task_ref: str,
                      subject_type: str, subject_id: str | None, group: str, title: str, details: dict) -> dict:
        due = now() + dt.timedelta(minutes=self.cfg.approvals.timeout_minutes)
        with self.session() as s:
            row = s.get(cm.ApprovalRecord, approval_id)
            if row is None:       # idempotent: a retried task reopens the same record
                row = cm.ApprovalRecord(approval_id=approval_id, merger_id=self.mid, workflow_id=workflow_id,
                                        workflow_name=workflow_name, task_ref=task_ref, subject_type=subject_type,
                                        subject_id=subject_id, approval_group=group, title=title,
                                        details=json.loads(json.dumps(details, default=str)), due_at=due)
                s.add(row)
            s.flush()
            out = to_dict(row)
        self.audit("APPROVAL_REQUESTED", "system", subject=approval_id, workflow_id=workflow_id,
                   details={"group": group, "title": title, "subject_type": subject_type})
        return out

    def approval(self, approval_id: str) -> dict | None:
        with self.session() as s:
            r = s.get(cm.ApprovalRecord, approval_id)
            return to_dict(r) if r else None

    def approvals(self, status: str | None = None) -> list[dict]:
        with self.session() as s:
            q = select(cm.ApprovalRecord).where(cm.ApprovalRecord.merger_id == self.mid)
            if status:
                q = q.where(cm.ApprovalRecord.status == status)
            return [to_dict(r) for r in s.scalars(q.order_by(cm.ApprovalRecord.requested_at)).all()]

    def eligible_approvers(self, group: str, escalation_level: int = 0) -> list[str]:
        """Members of the group and of every group above it in the escalation chain up to the current level."""
        members, g, level = [], group, 0
        while g and level <= escalation_level:
            members += self.cfg.group_members(g)
            g = self.cfg.approvals.groups[g].escalate_to if g in self.cfg.approvals.groups else None
            level += 1
        return members

    def decide_approval(self, approval_id: str, *, approved: bool, by: str, comment: str = "", edits: list | None = None,
                        channel: str, decision: str | None = None) -> dict:
        with self.session() as s:
            r = s.get(cm.ApprovalRecord, approval_id)
            if r is None:
                raise KeyError(f"unknown approval {approval_id}")
            if r.status != "PENDING":
                return to_dict(r)        # first decision wins; repeats are ignored
            allowed = self.eligible_approvers(r.approval_group, r.escalation_level)
            if by not in allowed and not by.startswith("system:"):
                raise PermissionError(f"{by} is not an approver for {r.approval_group} (allowed: {', '.join(allowed)})")
            r.status = decision or ("APPROVED" if approved else "REJECTED")
            r.decided_by, r.decision_comment, r.edits = by, comment, edits or []
            r.channel, r.decided_at = channel, now()
            out = to_dict(r)
        self.audit("APPROVAL_DECIDED", by, subject=approval_id, workflow_id=out["workflow_id"],
                   details={"status": out["status"], "comment": comment, "edits": edits or [], "channel": channel})
        return out

    def escalate(self, approval_id: str, reason: str = "timeout") -> dict:
        with self.session() as s:
            r = s.get(cm.ApprovalRecord, approval_id)
            group = r.approval_group
            chain = [group]
            g = group
            for _ in range(r.escalation_level + 1):
                g = self.cfg.approvals.groups[g].escalate_to if g in self.cfg.approvals.groups else None
                if not g:
                    break
                chain.append(g)
            if len(chain) <= r.escalation_level + 1:      # nobody left to escalate to
                r.status, r.decided_by, r.decided_at = "TIMED_OUT", "system:timeout", now()
                r.decision_comment = "No decision before the deadline at any escalation level; treated as rejected (fail-safe)."
            else:
                r.escalation_level += 1
                r.escalation_history = (r.escalation_history or []) + [{"at": now().isoformat(), "to": chain[-1], "reason": reason}]
                r.due_at = now() + dt.timedelta(minutes=self.cfg.approvals.timeout_minutes)
            out = to_dict(r)
        self.audit("APPROVAL_ESCALATED" if out["status"] == "PENDING" else "APPROVAL_TIMED_OUT", "system",
                   subject=approval_id, details={"level": out["escalation_level"], "reason": reason})
        return out

    # ------------------------------------------------------------ heal, failures, rollback
    def save_heal(self, **fields) -> int:
        with self.session() as s:
            h = cm.HealAttempt(merger_id=self.mid, **fields)
            s.add(h)
            s.flush()
            return h.id

    def heals(self) -> list[dict]:
        with self.session() as s:
            return [to_dict(h) for h in s.scalars(select(cm.HealAttempt).where(cm.HealAttempt.merger_id == self.mid)
                                                   .order_by(cm.HealAttempt.id)).all()]

    def record_failure_event(self, event_key: str, **fields) -> tuple[dict, bool]:
        """Insert unless already seen. Returns (event, is_new)."""
        with self.session() as s:
            existing = s.scalar(select(cm.FailureEvent).where(cm.FailureEvent.event_key == event_key))
            if existing:
                return to_dict(existing), False
            e = cm.FailureEvent(event_key=event_key, merger_id=self.mid, **fields)
            s.add(e)
            s.flush()
            return to_dict(e), True

    def save_rollback(self, **fields) -> dict:
        with self.session() as s:
            r = cm.RollbackRecord(merger_id=self.mid, **fields)
            s.add(r)
            s.flush()
            return to_dict(r)

    # ------------------------------------------------------------ reconciliation
    def start_recon_run(self, run_id: str, wave_number: int | None, entities: list[str]) -> None:
        with self.session() as s:
            if not s.get(cm.ReconciliationRun, run_id):
                s.add(cm.ReconciliationRun(run_id=run_id, merger_id=self.mid, wave_number=wave_number, entities=entities))

    def save_recon_batch(self, batch: dict, discrepancies: list[dict]) -> None:
        with self.session() as s:
            old = s.get(cm.ReconciliationBatch, batch["batch_id"])
            if old:     # a retried compare replaces its own batch, never duplicates it
                s.delete(old)
                s.flush()
            s.add(cm.ReconciliationBatch(merger_id=self.mid, **batch))
            s.flush()
            for d in discrepancies:
                s.add(cm.ReconciliationDiscrepancy(merger_id=self.mid, batch_id=batch["batch_id"], run_id=batch["run_id"], **d))

    def recon_run(self, run_id: str) -> dict:
        with self.session() as s:
            r = s.get(cm.ReconciliationRun, run_id)
            batches = s.scalars(select(cm.ReconciliationBatch).where(cm.ReconciliationBatch.run_id == run_id)
                                .order_by(cm.ReconciliationBatch.batch_id)).all()
            discs = s.scalars(select(cm.ReconciliationDiscrepancy).where(cm.ReconciliationDiscrepancy.run_id == run_id)
                              .order_by(cm.ReconciliationDiscrepancy.id)).all()
            return {**(to_dict(r) if r else {}), "batches": [to_dict(b) for b in batches],
                    "discrepancies": [to_dict(d) for d in discs]}

    def update_discrepancies(self, updates: Iterable[dict]) -> None:
        with self.session() as s:
            for u in updates:
                d = s.get(cm.ReconciliationDiscrepancy, u["id"])
                for k, v in u.items():
                    if k != "id":
                        setattr(d, k, v)

    def finish_recon_run(self, run_id: str, status: str, totals: dict) -> None:
        with self.session() as s:
            r = s.get(cm.ReconciliationRun, run_id)
            r.status, r.control_totals = status, json.loads(json.dumps(totals, default=str))

    def recon_runs(self) -> list[dict]:
        with self.session() as s:
            return [to_dict(r) for r in s.scalars(select(cm.ReconciliationRun).where(cm.ReconciliationRun.merger_id == self.mid)
                                                  .order_by(cm.ReconciliationRun.created_at)).all()]

    def discrepancies(self, status: str | None = None) -> list[dict]:
        with self.session() as s:
            q = select(cm.ReconciliationDiscrepancy).where(cm.ReconciliationDiscrepancy.merger_id == self.mid)
            if status:
                q = q.where(cm.ReconciliationDiscrepancy.status == status)
            return [to_dict(d) for d in s.scalars(q.order_by(cm.ReconciliationDiscrepancy.id)).all()]

    # ------------------------------------------------------------ executions, LLM, report
    def record_execution(self, **fields) -> None:
        with self.session() as s:
            row = s.get(cm.WorkflowExecution, fields["execution_id"])
            clean = json.loads(json.dumps(fields, default=str))
            for k in ("started_at", "ended_at"):
                if fields.get(k):
                    clean[k] = fields[k]
            if row is None:
                s.add(cm.WorkflowExecution(merger_id=self.mid, **clean))
            else:
                for k, v in clean.items():
                    setattr(row, k, v)

    def executions(self) -> list[dict]:
        with self.session() as s:
            return [to_dict(e) for e in s.scalars(select(cm.WorkflowExecution).where(cm.WorkflowExecution.merger_id == self.mid)
                                                  .order_by(cm.WorkflowExecution.started_at)).all()]

    def record_llm_call(self, **fields) -> None:
        with self.session() as s:
            s.add(cm.LLMCall(merger_id=self.mid, **fields))

    def llm_calls(self) -> list[dict]:
        with self.session() as s:
            return [to_dict(c) for c in s.scalars(select(cm.LLMCall).where(cm.LLMCall.merger_id == self.mid)
                                                  .order_by(cm.LLMCall.id)).all()]

    def save_report(self, final_status: str, summary: dict) -> None:
        with self.session() as s:
            s.add(cm.MergerReport(merger_id=self.mid, final_status=final_status,
                                  summary=json.loads(json.dumps(summary, default=str))))

    def latest_report(self) -> dict | None:
        with self.session() as s:
            r = s.scalars(select(cm.MergerReport).where(cm.MergerReport.merger_id == self.mid)
                          .order_by(cm.MergerReport.id.desc())).first()
            return to_dict(r) if r else None

    def audit_trail(self, limit: int = 2000) -> list[dict]:
        with self.session() as s:
            return [to_dict(a) for a in s.scalars(select(cm.AuditEvent).where(cm.AuditEvent.merger_id == self.mid)
                                                  .order_by(cm.AuditEvent.id).limit(limit)).all()]

    def counts(self) -> dict[str, int]:
        out = {}
        with self.session() as s:
            for model in (cm.Assessment, cm.MigrationItem, cm.ApprovalRecord, cm.HealAttempt, cm.ReconciliationDiscrepancy,
                          cm.RollbackRecord, cm.AuditEvent, cm.WorkflowExecution, cm.LLMCall):
                out[model.__tablename__] = s.scalar(select(func.count()).select_from(model).where(model.merger_id == self.mid))
        return out


def store_for(cfg: MergerConfig) -> Store:
    return Store(cfg)


def all_mergers(url: str) -> list[dict]:
    with session_scope(url) as s:
        return [to_dict(m) for m in s.scalars(select(cm.Merger).order_by(cm.Merger.started_at.desc())).all()]
