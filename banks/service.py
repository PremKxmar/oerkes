"""Mock bank REST API backed by the bank's own SQL database.

    python -m banks.run bank_a --port 8101       # Bank A at http://127.0.0.1:8101/bank-a
    python -m banks.run bank_b --port 8102       # Bank B at http://127.0.0.1:8102/bank-b

Two API flavours, because the acquired bank does not speak the acquirer's
contract:

  modern (acquirers)  camelCase inventory, page_size/page_token cursors,
                      ingest endpoints  POST /migrate/{entity}, integration onboarding
  legacy (acquired)   COBOL-style field names, offset/limit pages,
                      read-only data resources (clients, deposit-accounts, ...)

Every write is one database transaction. Writes that a workflow may retry
(migrate, rollback, onboard) require an Idempotency-Key header; a repeat with
the same key and body returns the stored response instead of writing twice.

Errors always look like {"error": CODE, "message": ..., "retryable": bool,
"details": {...}} so the adapter can tell transient failures (retry) from
business failures (hand to POC 5).
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError

from backend.db import session_scope
from banks import models as m
from banks.seed import fingerprint

TIER = {"critical": 1, "high": 2, "medium": 3, "low": 4}
MAX_PAGE = 500


class BankError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False, details: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.retryable, self.details = status, code, message, retryable, details or {}


def _env_name(bank_id: str, suffix: str) -> str:
    return f"{bank_id.upper()}_{suffix}"


def _json_default(v):
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    raise TypeError(type(v))


def _row(obj, cols) -> dict:
    return {c: getattr(obj, c) for c in cols}


def _clean(d: dict) -> dict:
    return json.loads(json.dumps(d, default=_json_default))


def _req_hash(body: Any) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=_json_default).encode()).hexdigest()


# ------------------------------------------------------------------ request models

class RouteUpdate(BaseModel):
    endpoint: str = Field(min_length=3, max_length=300)
    updated_by: str = Field(min_length=1, max_length=120)
    reason: str = ""


class RouteRestore(BaseModel):
    updated_by: str = Field(min_length=1, max_length=120)
    reason: str = ""


class LifecycleUpdate(BaseModel):
    status: str = Field(pattern="^(ACTIVE|REPLACED|RETIRING|MIGRATED)$")
    replaced_by: str | None = None
    updated_by: str = "api"


class FaultRequest(BaseModel):
    kind: str = Field(pattern="^(credential_expired|token_service_down|drop_records|unavailable|endpoint_not_found|corrupt_field)$")
    target: str
    remaining: int | None = None
    params: dict = Field(default_factory=dict)


class IngestRequest(BaseModel):
    migration_batch_id: str = Field(min_length=3, max_length=120)
    source_system: str = Field(min_length=1, max_length=32)
    mode: str = Field(default="insert", pattern="^(insert|correct)$")
    records: list[dict] = Field(max_length=MAX_PAGE)


class RollbackRequest(BaseModel):
    migration_batch_ids: list[str] = Field(min_length=1)
    entities: list[str] = Field(default_factory=lambda: ["transactions", "loans", "accounts", "customers"])
    requested_by: str = "api"


class OnboardRequest(BaseModel):
    integration_id: str
    source_bank: str
    name: str
    protocol: str
    counterparty: str
    endpoint: str
    requested_by: str = "api"


# ------------------------------------------------------------------ validation of canonical records

ALLOWED = {
    "segment": {"RETAIL", "SMALL_BUSINESS", "PRIVATE", "COMMERCIAL"},
    "kyc_status": {"VERIFIED", "PENDING"},
    "product_type": {"CHECKING", "SAVINGS", "MONEY_MARKET", "CERTIFICATE"},
    "currency": {"USD", "CAD", "EUR"},
    "status_accounts": {"ACTIVE", "DORMANT", "CLOSED"},
    "status_loans": {"CURRENT", "DELINQUENT", "PAID_OFF"},
    "txn_type": {"DEBIT", "CREDIT"},
    "channel": {"ATM", "ONLINE", "BRANCH", "ACH", "BILL_PAY", "CARD"},
    "product_code": {"MORTGAGE", "AUTO", "PERSONAL", "HOME_EQUITY", "CONSUMER"},
}
REQUIRED = {
    "customers": ["customer_id", "first_name", "last_name", "date_of_birth", "segment", "kyc_status"],
    "accounts": ["account_id", "customer_id", "product_type", "currency", "balance", "status", "opened_on"],
    "loans": ["loan_id", "customer_id", "product_code", "principal", "outstanding", "interest_rate", "status", "originated_on"],
    "transactions": ["transaction_id", "account_id", "posted_at", "amount", "currency", "txn_type", "channel"],
}
DATE_FIELDS = {"customers": ["date_of_birth"], "accounts": ["opened_on"], "loans": ["originated_on"], "transactions": []}
DECIMAL_FIELDS = {"accounts": ["balance"], "loans": ["principal", "outstanding", "interest_rate"], "transactions": ["amount"]}
CODE_FIELDS = {"customers": ["segment", "kyc_status"], "accounts": ["product_type", "currency", "status_accounts"],
               "loans": ["product_code", "status_loans"], "transactions": ["currency", "txn_type", "channel"]}
PARENT = {"accounts": ("customer_id", m.Customer), "loans": ("customer_id", m.Customer), "transactions": ("account_id", m.Account)}


def _parse_record(entity: str, rec: dict) -> tuple[dict | None, str | None]:
    """Validate one canonical record. Systemic format errors raise (whole batch
    rejected, 422); per-record business errors return a reason."""
    for f in REQUIRED[entity]:
        if rec.get(f) in (None, ""):
            return None, f"MISSING_FIELD:{f}"
    out = dict(rec)
    for f in DATE_FIELDS[entity]:
        try:
            out[f] = dt.date.fromisoformat(str(rec[f]))
        except ValueError:
            raise BankError(422, "FIELD_FORMAT", f"{f} '{rec[f]}' does not match target format YYYY-MM-DD",
                            details={"field": f, "entity": entity, "sample_value": str(rec[f]), "expected_format": "YYYY-MM-DD",
                                     "record_key": rec.get(m.MODERN_KEYS[entity])})
    if entity == "transactions":
        try:
            out["posted_at"] = dt.datetime.fromisoformat(str(rec["posted_at"]))
        except ValueError:
            raise BankError(422, "FIELD_FORMAT", f"posted_at '{rec['posted_at']}' is not ISO-8601",
                            details={"field": "posted_at", "entity": entity, "sample_value": str(rec["posted_at"]),
                                     "expected_format": "YYYY-MM-DDTHH:MM:SS"})
    for f in DECIMAL_FIELDS.get(entity, []):
        try:
            out[f] = Decimal(str(rec[f]))
        except InvalidOperation:
            raise BankError(422, "FIELD_FORMAT", f"{f} '{rec[f]}' is not a decimal number",
                            details={"field": f, "entity": entity, "sample_value": str(rec[f])})
    for code in CODE_FIELDS[entity]:
        field = code.split("_")[0] if code.startswith("status_") else code
        if out.get(field) not in ALLOWED[code]:
            return None, f"INVALID_CODE:{field}={out.get(field)}"
    return out, None


# ------------------------------------------------------------------ app factory

def create_app(bank_id: str, family: str, database_url: str | None = None, api_key: str | None = None,
               admin_key: str | None = None) -> FastAPI:
    database_url = database_url or os.getenv(_env_name(bank_id, "DATABASE_URL"), "")
    api_key = api_key if api_key is not None else os.getenv(_env_name(bank_id, "API_KEY"), "")
    admin_key = admin_key if admin_key is not None else os.getenv(_env_name(bank_id, "ADMIN_KEY"), "")
    if not database_url or not api_key:
        raise RuntimeError(f"{bank_id}: set {_env_name(bank_id, 'DATABASE_URL')} and {_env_name(bank_id, 'API_KEY')}")
    slug = "/" + bank_id.replace("_", "-")
    app = FastAPI(title=f"Mock {bank_id} ({family} API)", version="2.0")
    app.state.bank_id, app.state.family, app.state.db = bank_id, family, database_url

    def db():
        return session_scope(database_url)

    def log(status: int, method: str, path: str, integration_id=None, error_code=None, message=None):
        try:
            with db() as s:
                s.add(m.ApiRequestLog(method=method, path=path[:300], status_code=status, integration_id=integration_id,
                                      error_code=error_code, message=(message or "")[:2000]))
        except Exception:  # logging must never break the API
            pass

    @app.exception_handler(BankError)
    async def bank_error(request: Request, e: BankError):
        log(e.status, request.method, request.url.path, e.details.get("integration_id"), e.code, e.message)
        return JSONResponse(status_code=e.status, content={"error": e.code, "message": e.message,
                                                           "retryable": e.retryable, "details": e.details})

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, e: RequestValidationError):
        return JSONResponse(status_code=400, content={"error": "VALIDATION_ERROR", "message": "request body is invalid",
                                                      "retryable": False, "details": {"errors": _clean({"e": e.errors()})["e"]}})

    def require_key(x_api_key: str | None = Header(default=None)):
        if not x_api_key or not hmac.compare_digest(x_api_key, api_key):
            raise BankError(401, "AUTH_INVALID", "missing or invalid X-API-Key")

    def require_admin(x_admin_key: str | None = Header(default=None)):
        if not admin_key or not x_admin_key or not hmac.compare_digest(x_admin_key, admin_key):
            raise BankError(403, "ADMIN_FORBIDDEN", "missing or invalid X-Admin-Key")

    def faults(s, kind: str, target: str) -> list[m.FaultInjection]:
        rows = s.scalars(select(m.FaultInjection).where(m.FaultInjection.kind == kind, m.FaultInjection.active.is_(True),
                                                        m.FaultInjection.target.in_([target, "*"]))).all()
        return list(rows)

    def consume(f: m.FaultInjection):
        if f.remaining is not None:
            f.remaining -= 1
            if f.remaining <= 0:
                f.active = False

    def check_unavailable(group: str):
        hit = False
        with db() as s:            # commit the consumed fault before raising
            for f in faults(s, "unavailable", group):
                consume(f)
                hit = True
                break
        if hit:
            raise BankError(503, "SERVICE_UNAVAILABLE", f"{bank_id} {group} endpoint temporarily unavailable", retryable=True)

    public = APIRouter(prefix=slug)
    api = APIRouter(prefix=slug, dependencies=[Depends(require_key)])
    admin = APIRouter(prefix=slug + "/admin", dependencies=[Depends(require_admin)])

    # ---------------------------------------------------------- health
    @public.get("/health")
    def health():
        check_unavailable("health")
        with db() as s:
            s.execute(text("SELECT 1"))
            profile = s.get(m.BankProfile, bank_id)
        return {"status": "UP", "bank": bank_id, "schema_family": family, "database": "UP",
                "core_platform": profile.core_platform if profile else None}

    # ---------------------------------------------------------- inventory
    def load_inventory(s):
        apps = s.scalars(select(m.Application).order_by(m.Application.app_id)).all()
        tech = s.scalars(select(m.TechnologySystem).order_by(m.TechnologySystem.system_id)).all()
        deps = s.scalars(select(m.SystemDependency).order_by(m.SystemDependency.id)).all()
        ints = s.scalars(select(m.Integration).order_by(m.Integration.integration_id)).all()
        routes = {r.integration_id: r for r in s.scalars(select(m.IntegrationRoute)).all()}
        profile = s.get(m.BankProfile, bank_id)
        return profile, apps, tech, deps, ints, routes

    @api.get("/inventory")
    def inventory():
        with db() as s:
            profile, apps, tech, deps, ints, routes = load_inventory(s)
            if family == "modern":
                return _clean({
                    "bank": {"bankId": profile.bank_id, "legalName": profile.legal_name, "corePlatform": profile.core_platform},
                    "applications": [{
                        "appId": a.app_id, "name": a.name, "capability": a.capability, "type": a.app_type, "vendor": a.vendor,
                        "version": a.product_version, "criticality": a.criticality, "isCore": a.is_core, "owner": a.owner,
                        "hosting": a.hosting, "interfaces": a.interfaces, "dataEntities": a.data_entities,
                        "regulatoryTags": a.regulatory_tags, "regulatoryHold": a.regulatory_hold,
                        "lifecycleStatus": a.lifecycle_status, "replacedBy": a.replaced_by,
                        "technology": [{"layer": t.layer, "product": t.product, "version": t.version, "endOfSupport": t.end_of_support}
                                       for t in tech if t.app_id == a.app_id],
                        "dependsOn": [{"appId": d.depends_on_app_id, "type": d.dependency_type, "critical": d.is_critical}
                                      for d in deps if d.app_id == a.app_id],
                        "integrations": [{"integrationId": i.integration_id, "protocol": i.protocol, "counterparty": i.counterparty,
                                          "endpoint": routes[i.integration_id].active_endpoint if i.integration_id in routes else None,
                                          "sourceBank": i.source_bank}
                                         for i in ints if i.app_id == a.app_id],
                    } for a in apps]})
            return _clean({
                "inst": {"inst_id": profile.bank_id, "inst_nm": profile.legal_name, "core_sys": profile.core_platform},
                "sys_catalog": [{
                    "sys_cd": a.app_id, "sys_nm": a.name, "fn_area": a.capability, "sys_class": a.app_type.upper()[:4],
                    "tier": TIER.get(a.criticality, 4), "vendor_nm": a.vendor, "ver": a.product_version,
                    "core_ind": "Y" if a.is_core else "N", "owner_dept": a.owner, "host_loc": a.hosting,
                    "ifaces": "|".join(a.interfaces), "data_objs": "|".join(a.data_entities),
                    "reg_tags": "|".join(a.regulatory_tags), "reg_hold": "Y" if a.regulatory_hold else "N",
                    "stat_cd": a.lifecycle_status[:3]} for a in apps],
                "tech_stack": [{"sys_cd": t.app_id, "comp_type": t.layer.upper(), "prod_nm": t.product, "ver": t.version,
                                "eos_dt": t.end_of_support.strftime("%Y%m%d") if t.end_of_support else None} for t in tech],
                "sys_deps": [{"sys_cd": d.app_id, "dep_sys_cd": d.depends_on_app_id, "dep_type": d.dependency_type.upper(),
                              "crit_ind": "Y" if d.is_critical else "N"} for d in deps],
                "links": [{"link_id": i.integration_id, "sys_cd": i.app_id, "link_nm": i.name, "proto": i.protocol,
                           "partner": i.counterparty, "auth_mthd": i.auth_type,
                           "endpoint": routes[i.integration_id].active_endpoint if i.integration_id in routes else None}
                          for i in ints],
            })

    @api.get("/integrations")
    def integrations():
        with db() as s:
            ints = s.scalars(select(m.Integration).order_by(m.Integration.integration_id)).all()
            routes = {r.integration_id: r for r in s.scalars(select(m.IntegrationRoute)).all()}
            out = []
            for i in ints:
                r = routes.get(i.integration_id)
                out.append({"integrationId": i.integration_id, "appId": i.app_id, "name": i.name, "protocol": i.protocol,
                            "counterparty": i.counterparty, "status": i.status, "sourceBank": i.source_bank,
                            "activeEndpoint": r.active_endpoint if r else None,
                            "previousEndpoint": r.previous_endpoint if r else None, "routeVersion": r.route_version if r else None})
            return {"integrations": out} if family == "modern" else {"links": out}

    def get_route(s, integration_id) -> m.IntegrationRoute:
        r = s.scalar(select(m.IntegrationRoute).where(m.IntegrationRoute.integration_id == integration_id))
        if not r:
            raise BankError(404, "ROUTE_NOT_FOUND", f"no route for {integration_id}", details={"integration_id": integration_id})
        return r

    def route_json(r: m.IntegrationRoute) -> dict:
        return _clean({"integrationId": r.integration_id, "activeEndpoint": r.active_endpoint,
                       "previousEndpoint": r.previous_endpoint, "routeVersion": r.route_version,
                       "updatedBy": r.updated_by, "updatedAt": r.updated_at})

    @api.get("/integrations/{integration_id}/route")
    def read_route(integration_id: str):
        with db() as s:
            return route_json(get_route(s, integration_id))

    @api.put("/integrations/{integration_id}/route")
    def repoint(integration_id: str, req: RouteUpdate):
        with db() as s:
            r = get_route(s, integration_id)
            if r.active_endpoint != req.endpoint:       # idempotent: same endpoint is a no-op
                r.previous_endpoint, r.active_endpoint = r.active_endpoint, req.endpoint
                r.route_version += 1
                r.updated_by, r.updated_at = req.updated_by, dt.datetime.now(dt.timezone.utc)
            out = route_json(r)
        log(200, "PUT", f"{slug}/integrations/{integration_id}/route", integration_id, None, f"route -> {req.endpoint} ({req.reason})")
        return out

    @api.post("/integrations/{integration_id}/route/restore")
    def restore_route(integration_id: str, req: RouteRestore):
        with db() as s:
            r = get_route(s, integration_id)
            restored = False
            if r.previous_endpoint:
                r.active_endpoint, r.previous_endpoint = r.previous_endpoint, None
                r.route_version += 1
                r.updated_by, r.updated_at = req.updated_by, dt.datetime.now(dt.timezone.utc)
                restored = True
            out = {**route_json(r), "restored": restored}
        log(200, "POST", f"{slug}/integrations/{integration_id}/route/restore", integration_id, None, req.reason)
        return out

    @api.post("/applications/{app_id}/lifecycle")
    def lifecycle(app_id: str, req: LifecycleUpdate):
        with db() as s:
            a = s.get(m.Application, app_id)
            if not a:
                raise BankError(404, "NOT_FOUND", f"unknown application {app_id}")
            a.lifecycle_status, a.replaced_by = req.status, req.replaced_by
            return {"appId": a.app_id, "lifecycleStatus": a.lifecycle_status, "replacedBy": a.replaced_by}

    @api.get("/logs")
    def logs(integration_id: str | None = None, limit: int = Query(50, ge=1, le=500)):
        with db() as s:
            q = select(m.ApiRequestLog).order_by(m.ApiRequestLog.id.desc()).limit(limit)
            if integration_id:
                q = q.where(m.ApiRequestLog.integration_id == integration_id)
            rows = s.scalars(q).all()
            return {"logs": [_clean({"at": r.created_at, "method": r.method, "path": r.path, "status": r.status_code,
                                     "integrationId": r.integration_id, "errorCode": r.error_code, "message": r.message})
                             for r in rows]}

    # ---------------------------------------------------------- data (read)
    if family == "modern":
        cols = {name: [c.name for c in model.__table__.columns] for name, model in m.MODERN_ENTITIES.items()}

        def make_list(entity):
            model, key = m.MODERN_ENTITIES[entity], m.MODERN_KEYS[entity]

            def list_records(page_size: int = Query(100, ge=1, le=MAX_PAGE), page_token: str | None = None,
                             source_system: str | None = None, source_ref_from: str | None = None,
                             source_ref_to: str | None = None, migration_batch_id: str | None = None):
                keycol = getattr(model, key)
                with db() as s:
                    q = select(model)
                    if source_system:
                        q = q.where(model.source_system == source_system)
                    if source_ref_from:
                        q = q.where(model.source_ref >= source_ref_from)
                    if source_ref_to:
                        q = q.where(model.source_ref <= source_ref_to)
                    if migration_batch_id:
                        q = q.where(model.migration_batch_id == migration_batch_id)
                    if page_token:
                        try:
                            after = json.loads(base64.urlsafe_b64decode(page_token.encode()))["after"]
                        except Exception:
                            raise BankError(400, "BAD_PAGE_TOKEN", "page_token is not valid")
                        q = q.where(keycol > after)
                    rows = s.scalars(q.order_by(keycol).limit(page_size + 1)).all()
                    more = len(rows) > page_size
                    rows = rows[:page_size]
                    nxt = base64.urlsafe_b64encode(json.dumps({"after": getattr(rows[-1], key)}).encode()).decode() if more else None
                    return _clean({"data": [_row(r, cols[entity]) for r in rows], "next_page_token": nxt})
            list_records.__name__ = f"list_{entity}"
            return list_records

        for entity in m.MODERN_ENTITIES:
            api.add_api_route(f"/{entity}", make_list(entity), methods=["GET"])

        @api.get("/migrate/lineage")
        def lineage(migration_batch_id: str | None = None, source_system: str | None = None):
            with db() as s:
                out = {}
                for entity, model in m.MODERN_ENTITIES.items():
                    q = select(func.count()).select_from(model)
                    if migration_batch_id:
                        q = q.where(model.migration_batch_id == migration_batch_id)
                    if source_system:
                        q = q.where(model.source_system == source_system)
                    out[entity] = s.scalar(q)
                return {"counts": out}
    else:
        lcols = {name: [c.name for c in model.__table__.columns] for name, model in m.LEGACY_RESOURCES.items()}

        def make_legacy(resource):
            model, key = m.LEGACY_RESOURCES[resource], m.LEGACY_KEYS[resource]

            def list_rows(offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=MAX_PAGE),
                          from_key: str | None = None, to_key: str | None = None, keys_only: bool = False):
                keycol = getattr(model, key)
                with db() as s:
                    q = select(model)
                    cq = select(func.count()).select_from(model)
                    if from_key:
                        q, cq = q.where(keycol >= from_key), cq.where(keycol >= from_key)
                    if to_key:
                        q, cq = q.where(keycol <= to_key), cq.where(keycol <= to_key)
                    total = s.scalar(cq)
                    rows = s.scalars(q.order_by(keycol).offset(offset).limit(limit)).all()
                    data = [getattr(r, key) for r in rows] if keys_only else [_row(r, lcols[resource]) for r in rows]
                    return {"rows": data, "total": total, "offset": offset, "limit": limit}
            list_rows.__name__ = f"list_{resource.replace('-', '_')}"
            return list_rows

        for resource in m.LEGACY_RESOURCES:
            api.add_api_route(f"/{resource}", make_legacy(resource), methods=["GET"])

    # ---------------------------------------------------------- idempotent writes (modern only)
    def run_idempotent(key: str | None, endpoint: str, body: dict, work):
        if not key:
            raise BankError(400, "IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key header is required for this endpoint")
        h = _req_hash(body)
        try:
            with db() as s:
                stored = s.get(m.IdempotencyKey, key)
                if stored:
                    if stored.request_hash != h:
                        raise BankError(409, "IDEMPOTENCY_CONFLICT", "Idempotency-Key reused with a different request")
                    return JSONResponse(status_code=stored.status_code, content=stored.response,
                                        headers={"Idempotent-Replay": "true"})
                response = work(s)
                s.add(m.IdempotencyKey(key=key, endpoint=endpoint, request_hash=h, status_code=200, response=_clean(response)))
            return response
        except IntegrityError:
            # A concurrent request with the same key committed first: replay its answer.
            with db() as s:
                stored = s.get(m.IdempotencyKey, key)
                if stored and stored.request_hash == h:
                    return JSONResponse(status_code=stored.status_code, content=stored.response,
                                        headers={"Idempotent-Replay": "true"})
            raise BankError(409, "CONCURRENT_WRITE", "a conflicting write is in progress; retry", retryable=True)

    if family == "modern":
        # Registered before /migrate/{entity}: FastAPI matches routes in order.
        @api.post("/migrate/rollback")
        def rollback(req: RollbackRequest, idempotency_key: str | None = Header(default=None)):
            def work(s):
                removed = {}
                for entity in ["transactions", "loans", "accounts", "customers"]:   # children first (FKs)
                    if entity not in req.entities:
                        continue
                    model, key = m.MODERN_ENTITIES[entity], m.MODERN_KEYS[entity]
                    rows = s.scalars(select(model).where(model.migration_batch_id.in_(req.migration_batch_ids))).all()
                    for r in rows:   # archive before removing; native rows have no batch id and are never selected
                        s.add(m.RollbackArchive(entity=entity, record_key=getattr(r, key), migration_batch_id=r.migration_batch_id,
                                                payload=_clean({c.name: getattr(r, c.name) for c in model.__table__.columns})))
                    s.execute(delete(model).where(model.migration_batch_id.in_(req.migration_batch_ids)))
                    removed[entity] = len(rows)
                return {"removed": removed, "archived": sum(removed.values()), "migration_batch_ids": req.migration_batch_ids}
            return run_idempotent(idempotency_key, "migrate/rollback", req.model_dump(), work)

        @api.post("/migrate/{entity}")
        def ingest(entity: str, req: IngestRequest, idempotency_key: str | None = Header(default=None)):
            if entity not in m.MODERN_ENTITIES:
                raise BankError(404, "UNKNOWN_ENTITY", f"cannot migrate {entity}")
            check_unavailable("migrate")
            model, key = m.MODERN_ENTITIES[entity], m.MODERN_KEYS[entity]

            def work(s):
                parsed, rejected = [], []
                for rec in req.records:
                    row, reason = _parse_record(entity, rec)          # may raise 422 for the whole batch
                    if reason:
                        rejected.append({"key": rec.get(key), "reason": reason})
                    else:
                        parsed.append(row)
                if PARENT.get(entity) and parsed:
                    fk, parent = PARENT[entity]
                    pkey = m.MODERN_KEYS["customers" if parent is m.Customer else "accounts"]
                    wanted = {r[fk] for r in parsed}
                    have = set(s.scalars(select(getattr(parent, pkey)).where(getattr(parent, pkey).in_(wanted))).all())
                    for r in [r for r in parsed if r[fk] not in have]:
                        rejected.append({"key": r[key], "reason": f"MISSING_PARENT:{fk}={r[fk]}"})
                    parsed = [r for r in parsed if r[fk] in have]
                existing = set(s.scalars(select(getattr(model, key)).where(getattr(model, key).in_([r[key] for r in parsed]))).all())
                written, duplicates, corrected, dropped = 0, 0, 0, 0
                drop_faults = faults(s, "drop_records", entity) if req.mode == "insert" else []
                corrupt = faults(s, "corrupt_field", entity) if req.mode == "insert" else []
                for r in parsed:
                    r.update(source_system=req.source_system, migration_batch_id=req.migration_batch_id)
                    r.setdefault("source_ref", r.get("source_ref"))
                    if req.mode == "correct":
                        if r[key] in existing:
                            obj = s.get(model, r[key])
                            if obj.source_system != req.source_system:
                                rejected.append({"key": r[key], "reason": "NOT_MIGRATED_ROW"})   # never touch native rows
                                continue
                            for f, v in r.items():
                                if f not in (key, "migration_batch_id") and hasattr(obj, f):
                                    setattr(obj, f, v)
                            corrected += 1
                        else:
                            rejected.append({"key": r[key], "reason": "NOT_FOUND"})
                        continue
                    if r[key] in existing:
                        duplicates += 1
                        continue
                    lossy = next((f for f in drop_faults if r.get(f.params.get("field", "channel")) == f.params.get("value")), None)
                    if lossy is not None:          # simulated lossy pipeline: accepted but never persisted
                        f_params = dict(lossy.params)
                        f_params["dropped"] = f_params.get("dropped", 0) + 1
                        lossy.params = f_params
                        if f_params["dropped"] >= f_params.get("count", 1):
                            lossy.active = False
                            drop_faults.remove(lossy)
                        dropped += 1
                        continue
                    for f in list(corrupt):
                        fld = f.params["field"]
                        if r.get(fld):
                            r[fld] = f"{r[fld]}.stale"
                            f_params = dict(f.params)
                            f_params["corrupted"] = f_params.get("corrupted", 0) + 1
                            f.params = f_params
                            if f_params["corrupted"] >= f_params.get("count", 1):
                                f.active = False
                                corrupt.remove(f)
                    s.add(model(**{k: v for k, v in r.items() if hasattr(model, k)}))
                    written += 1
                s.flush()
                return {"entity": entity, "migration_batch_id": req.migration_batch_id, "received": len(req.records),
                        "accepted": written + dropped, "written": written, "duplicates": duplicates, "corrected": corrected,
                        "rejected": rejected}
            body = req.model_dump()
            return run_idempotent(idempotency_key, f"migrate/{entity}", {"entity": entity, **body}, work)

        @api.post("/integrations/onboard")
        def onboard(req: OnboardRequest, idempotency_key: str | None = Header(default=None)):
            check_unavailable("onboard")
            with db() as s:
                if faults(s, "credential_expired", req.integration_id):
                    raise BankError(401, "CREDENTIAL_EXPIRED", f"partner credential for {req.integration_id} has expired",
                                    details={"integration_id": req.integration_id})
                for f in faults(s, "endpoint_not_found", req.integration_id):
                    if req.endpoint != f.params.get("valid_endpoint"):
                        raise BankError(404, "ENDPOINT_NOT_FOUND", f"{req.endpoint} is not reachable from {bank_id}",
                                        details={"integration_id": req.integration_id, "endpoint": req.endpoint})

            def work(s):
                integ = s.get(m.Integration, req.integration_id)
                host_app = s.scalar(select(m.Application.app_id).order_by(m.Application.app_id).limit(1))
                if not integ:
                    s.add(m.Integration(integration_id=req.integration_id, app_id=host_app, name=req.name,
                                        protocol=req.protocol, direction="both", counterparty=req.counterparty,
                                        auth_type="managed", data_format="JSON", status="ACTIVE", source_bank=req.source_bank))
                    s.flush()
                    s.add(m.IntegrationRoute(route_id=f"RT-{req.integration_id}", integration_id=req.integration_id,
                                             active_endpoint=req.endpoint, updated_by=req.requested_by))
                return {"onboarded": True, "integration_id": req.integration_id, "endpoint": req.endpoint, "bank": bank_id}
            out = run_idempotent(idempotency_key, "integrations/onboard", req.model_dump(), work)
            log(200, "POST", f"{slug}/integrations/onboard", req.integration_id, None, f"onboarded from {req.source_bank}")
            return out

        @api.delete("/integrations/{integration_id}/onboard")
        def offboard(integration_id: str):
            with db() as s:
                integ = s.get(m.Integration, integration_id)
                if not integ or not integ.source_bank:      # only integrations onboarded from another bank
                    return {"offboarded": False, "integration_id": integration_id}
                s.execute(delete(m.IntegrationRoute).where(m.IntegrationRoute.integration_id == integration_id))
                s.delete(integ)
            log(200, "DELETE", f"{slug}/integrations/{integration_id}/onboard", integration_id, None, "offboarded (rollback)")
            return {"offboarded": True, "integration_id": integration_id}

        @api.post("/integrations/{integration_id}/credentials/rotate")
        def rotate(integration_id: str, x_client_secret: str | None = Header(default=None)):
            expected = os.getenv(integration_id.replace("-", "_").upper() + "_CLIENT_SECRET", "")
            with db() as s:
                if faults(s, "token_service_down", integration_id):
                    raise BankError(503, "TOKEN_SERVICE_UNAVAILABLE", "partner token service did not respond",
                                    retryable=True, details={"integration_id": integration_id})
            if not expected or not x_client_secret or not hmac.compare_digest(expected, x_client_secret):
                raise BankError(401, "CLIENT_SECRET_INVALID", "client secret rejected by token service",
                                details={"integration_id": integration_id})
            token = secrets.token_urlsafe(24)
            with db() as s:
                s.execute(update(m.FaultInjection).where(m.FaultInjection.kind == "credential_expired",
                                                         m.FaultInjection.target == integration_id).values(active=False))
                s.add(m.ApiCredential(credential_id=f"{integration_id}-{secrets.token_hex(4)}", integration_id=integration_id,
                                      token_fingerprint=fingerprint(token),
                                      expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)))
            log(200, "POST", f"{slug}/integrations/{integration_id}/credentials/rotate", integration_id, None, "credential rotated")
            return {"rotated": True, "integration_id": integration_id, "expires_in_seconds": 3600}

    # ---------------------------------------------------------- admin (fault injection for scenarios)
    @admin.post("/faults")
    def add_fault(req: FaultRequest):
        with db() as s:
            f = m.FaultInjection(kind=req.kind, target=req.target, remaining=req.remaining, params=req.params)
            s.add(f)
            s.flush()
            return {"fault_id": f.fault_id, **req.model_dump()}

    @admin.get("/faults")
    def list_faults():
        with db() as s:
            return {"faults": [_clean({"fault_id": f.fault_id, "kind": f.kind, "target": f.target, "remaining": f.remaining,
                                       "params": f.params, "active": f.active}) for f in s.scalars(select(m.FaultInjection)).all()]}

    @admin.delete("/faults")
    def clear_faults():
        with db() as s:
            n = s.execute(delete(m.FaultInjection)).rowcount
        return {"cleared": n}

    @admin.get("/stats")
    def stats():
        with db() as s:
            models = list(m.MODERN_ENTITIES.values()) if family == "modern" else list(m.LEGACY_RESOURCES.values())
            return {"bank": bank_id, "counts": {mdl.__tablename__: s.scalar(select(func.count()).select_from(mdl)) for mdl in models}}

    app.include_router(public)
    app.include_router(api)
    app.include_router(admin)
    return app
