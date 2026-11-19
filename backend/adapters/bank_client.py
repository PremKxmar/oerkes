"""Bank adapter: the only code that talks to a bank's API.

Orkes worker  ->  BankClient  ->  HTTP  ->  bank API  ->  bank's SQL database

* ModernBankClient speaks the acquirer contract (camelCase, page tokens,
  ingest endpoints). LegacyBankClient speaks the acquired bank's contract
  (sys_catalog, offset/limit). Both return the same normalised shapes, so
  workers never see the difference.
* Errors come back as BankAPIError with `retryable`. Workers re-raise
  retryable errors so Conductor retries the task (task-def retry policy);
  non-retryable errors become workflow data that POC 5 can act on.
* Moving to a real bank (e.g. Kinective sandbox) means adding a client class
  here and setting schema_family / api_base_url in the merger YAML.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Iterator

import httpx

from backend.config import BankConfig

TIER_TO_CRIT = {1: "critical", 2: "high", 3: "medium", 4: "low"}
CLASS_TO_TYPE = {"APPL": "application", "INTE": "integration", "PLAT": "platform"}


class BankAPIError(Exception):
    def __init__(self, bank_id: str, status: int, code: str, message: str, retryable: bool, details: dict | None = None):
        super().__init__(f"{bank_id}: HTTP {status} {code}: {message}")
        self.bank_id, self.status, self.code, self.message = bank_id, status, code, message
        self.retryable, self.details = retryable, details or {}

    def as_dict(self) -> dict:
        return {"bank": self.bank_id, "httpStatus": self.status, "errorCode": self.code, "message": self.message,
                "retryable": self.retryable, "details": self.details}


def _default_factory(base_url: str, timeout: float) -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(timeout))


# Tests replace this to route requests to in-process apps (fastapi TestClient).
HTTP_FACTORY: Callable[[str, float], httpx.Client] = _default_factory
_CLIENTS: dict[str, httpx.Client] = {}


def set_http_factory(factory: Callable[[str, float], httpx.Client] | None) -> None:
    global HTTP_FACTORY
    HTTP_FACTORY = factory or _default_factory
    _CLIENTS.clear()


class BankClient:
    flavor = "base"

    def __init__(self, bank_id: str, cfg: BankConfig, timeout: float = 10.0):
        self.bank_id, self.cfg, self.timeout = bank_id, cfg, timeout
        self.base = cfg.api_base_url.rstrip("/")

    # ---------------------------------------------------------- transport
    def _http(self) -> httpx.Client:
        if self.base not in _CLIENTS:
            _CLIENTS[self.base] = HTTP_FACTORY(self.base, self.timeout)
        return _CLIENTS[self.base]

    def _request(self, method: str, path: str, *, params=None, json=None, headers=None, admin=False) -> Any:
        hdrs = dict(headers or {})
        if admin:
            hdrs["X-Admin-Key"] = os.getenv(f"{self.bank_id.upper()}_ADMIN_KEY", "")
        else:
            if not self.cfg.api_key:
                raise BankAPIError(self.bank_id, 0, "CONFIG_MISSING_API_KEY",
                                   f"no API key configured for {self.bank_id} (set {self.bank_id.upper()}_API_KEY)", False)
            hdrs["X-API-Key"] = self.cfg.api_key
        try:
            r = self._http().request(method, self.base + path, params=params, json=json, headers=hdrs)
        except httpx.TimeoutException as e:
            raise BankAPIError(self.bank_id, 0, "TIMEOUT", str(e) or "request timed out", True)
        except httpx.TransportError as e:
            raise BankAPIError(self.bank_id, 0, "CONNECTION_ERROR", str(e) or "connection failed", True)
        if r.status_code >= 400:
            try:
                body = r.json()
            except ValueError:
                body = {"error": f"HTTP_{r.status_code}", "message": r.text[:300]}
            retryable = body.get("retryable", r.status_code in (408, 429, 502, 503, 504))
            raise BankAPIError(self.bank_id, r.status_code, body.get("error", f"HTTP_{r.status_code}"),
                               body.get("message", ""), bool(retryable), body.get("details") or {})
        return r.json()

    # ---------------------------------------------------------- common operations
    def health(self) -> dict:
        try:
            return self._http().get(self.base + "/health").raise_for_status().json()
        except httpx.HTTPStatusError as e:
            raise BankAPIError(self.bank_id, e.response.status_code, "HEALTH_DOWN", e.response.text[:200], True)
        except httpx.TransportError as e:
            raise BankAPIError(self.bank_id, 0, "CONNECTION_ERROR", str(e) or "unreachable", True)

    def is_healthy(self) -> tuple[bool, str]:
        try:
            h = self.health()
            return h.get("status") == "UP", h.get("status", "?")
        except BankAPIError as e:
            return False, f"{e.code}: {e.message}"

    def get_route(self, integration_id: str) -> dict:
        return self._request("GET", f"/integrations/{integration_id}/route")

    def set_route(self, integration_id: str, endpoint: str, updated_by: str, reason: str = "") -> dict:
        return self._request("PUT", f"/integrations/{integration_id}/route",
                             json={"endpoint": endpoint, "updated_by": updated_by, "reason": reason})

    def restore_route(self, integration_id: str, updated_by: str, reason: str = "") -> dict:
        return self._request("POST", f"/integrations/{integration_id}/route/restore",
                             json={"updated_by": updated_by, "reason": reason})

    def set_lifecycle(self, app_id: str, status: str, replaced_by: str | None = None, updated_by: str = "merger") -> dict:
        return self._request("POST", f"/applications/{app_id}/lifecycle",
                             json={"status": status, "replaced_by": replaced_by, "updated_by": updated_by})

    def logs(self, integration_id: str | None = None, limit: int = 20) -> list[dict]:
        params = {"limit": limit, **({"integration_id": integration_id} if integration_id else {})}
        return self._request("GET", "/logs", params=params)["logs"]

    def add_fault(self, kind: str, target: str, remaining: int | None = None, params: dict | None = None) -> dict:
        return self._request("POST", "/admin/faults", json={"kind": kind, "target": target, "remaining": remaining,
                                                            "params": params or {}}, admin=True)

    def clear_faults(self) -> dict:
        return self._request("DELETE", "/admin/faults", admin=True)

    def stats(self) -> dict:
        return self._request("GET", "/admin/stats", admin=True)

    def inventory(self, entity_codes: dict | None = None) -> dict:
        raise NotImplementedError


class ModernBankClient(BankClient):
    flavor = "modern"

    def inventory(self, entity_codes: dict | None = None) -> dict:
        raw = self._request("GET", "/inventory")
        systems = []
        for a in raw["applications"]:
            systems.append({
                "system_id": a["appId"], "bank_id": self.bank_id, "name": a["name"], "capability": a.get("capability"),
                "type": a["type"], "vendor": a.get("vendor"), "version": a.get("version"), "criticality": a["criticality"],
                "is_core": bool(a.get("isCore")), "owner": a.get("owner"), "hosting": a.get("hosting"),
                "interfaces": a.get("interfaces") or [], "data_entities": a.get("dataEntities") or [],
                "regulatory_tags": a.get("regulatoryTags") or [], "regulatory_hold": bool(a.get("regulatoryHold")),
                "lifecycle_status": a.get("lifecycleStatus", "ACTIVE"),
                "technology": [{"layer": t["layer"], "product": t["product"], "version": t["version"],
                                "end_of_support": t.get("endOfSupport")} for t in a.get("technology", [])],
                "depends_on": [{"system_id": d["appId"], "type": d["type"], "critical": d["critical"]} for d in a.get("dependsOn", [])],
                "integrations": [{"integration_id": i["integrationId"], "protocol": i["protocol"], "counterparty": i["counterparty"],
                                  "endpoint": i.get("endpoint")} for i in a.get("integrations", []) if not i.get("sourceBank")],
            })
        return {"bank_id": self.bank_id, "flavor": self.flavor, "systems": systems, "raw": raw}

    def iter_records(self, entity: str, *, source_system=None, source_ref_from=None, source_ref_to=None,
                     migration_batch_id=None, page_size: int = 200) -> Iterator[dict]:
        params = {"page_size": page_size}
        for k, v in (("source_system", source_system), ("source_ref_from", source_ref_from),
                     ("source_ref_to", source_ref_to), ("migration_batch_id", migration_batch_id)):
            if v:
                params[k] = v
        token = None
        while True:
            page = self._request("GET", f"/{entity}", params={**params, **({"page_token": token} if token else {})})
            yield from page["data"]
            token = page.get("next_page_token")
            if not token:
                return

    def ingest(self, entity: str, records: list[dict], *, migration_batch_id: str, source_system: str,
               idempotency_key: str, mode: str = "insert") -> dict:
        return self._request("POST", f"/migrate/{entity}", headers={"Idempotency-Key": idempotency_key},
                             json={"migration_batch_id": migration_batch_id, "source_system": source_system,
                                   "mode": mode, "records": records})

    def rollback_batches(self, batch_ids: list[str], entities: list[str], idempotency_key: str, requested_by: str) -> dict:
        return self._request("POST", "/migrate/rollback", headers={"Idempotency-Key": idempotency_key},
                             json={"migration_batch_ids": batch_ids, "entities": entities, "requested_by": requested_by})

    def lineage(self, migration_batch_id: str | None = None, source_system: str | None = None) -> dict:
        params = {k: v for k, v in (("migration_batch_id", migration_batch_id), ("source_system", source_system)) if v}
        return self._request("GET", "/migrate/lineage", params=params)["counts"]

    def onboard_integration(self, *, integration_id: str, source_bank: str, name: str, protocol: str, counterparty: str,
                            endpoint: str, idempotency_key: str, requested_by: str) -> dict:
        return self._request("POST", "/integrations/onboard", headers={"Idempotency-Key": idempotency_key},
                             json={"integration_id": integration_id, "source_bank": source_bank, "name": name,
                                   "protocol": protocol, "counterparty": counterparty, "endpoint": endpoint,
                                   "requested_by": requested_by})

    def offboard_integration(self, integration_id: str) -> dict:
        return self._request("DELETE", f"/integrations/{integration_id}/onboard")

    def rotate_credential(self, integration_id: str, client_secret: str) -> dict:
        return self._request("POST", f"/integrations/{integration_id}/credentials/rotate",
                             headers={"X-Client-Secret": client_secret})

    def integrations(self) -> list[dict]:
        return self._request("GET", "/integrations")["integrations"]


class LegacyBankClient(BankClient):
    flavor = "legacy"

    def inventory(self, entity_codes: dict | None = None) -> dict:
        raw = self._request("GET", "/inventory")
        codes = entity_codes or {}
        tech, deps, links = raw.get("tech_stack", []), raw.get("sys_deps", []), raw.get("links", [])
        systems = []
        for s in raw["sys_catalog"]:
            sid = s["sys_cd"]
            split = lambda v: [x for x in (v or "").split("|") if x]  # noqa: E731
            systems.append({
                "system_id": sid, "bank_id": self.bank_id, "name": s["sys_nm"], "capability": s.get("fn_area"),
                "type": CLASS_TO_TYPE.get(s.get("sys_class"), "application"), "vendor": s.get("vendor_nm"),
                "version": s.get("ver"), "criticality": TIER_TO_CRIT.get(s.get("tier"), "low"),
                "is_core": s.get("core_ind") == "Y", "owner": s.get("owner_dept"), "hosting": s.get("host_loc"),
                "interfaces": split(s.get("ifaces")),
                "data_entities": [codes.get(c, c.lower()) for c in split(s.get("data_objs"))],
                "regulatory_tags": split(s.get("reg_tags")), "regulatory_hold": s.get("reg_hold") == "Y",
                "lifecycle_status": {"ACT": "ACTIVE", "REP": "REPLACED", "RET": "RETIRING", "MIG": "MIGRATED"}.get(s.get("stat_cd"), s.get("stat_cd")),
                "technology": [{"layer": t["comp_type"].lower(), "product": t["prod_nm"], "version": t["ver"],
                                "end_of_support": (f"{t['eos_dt'][:4]}-{t['eos_dt'][4:6]}-{t['eos_dt'][6:]}" if t.get("eos_dt") else None)}
                               for t in tech if t["sys_cd"] == sid],
                "depends_on": [{"system_id": d["dep_sys_cd"], "type": d["dep_type"].lower(), "critical": d["crit_ind"] == "Y"}
                               for d in deps if d["sys_cd"] == sid],
                "integrations": [{"integration_id": li["link_id"], "protocol": li["proto"], "counterparty": li["partner"],
                                  "endpoint": li.get("endpoint")} for li in links if li["sys_cd"] == sid],
            })
        return {"bank_id": self.bank_id, "flavor": self.flavor, "systems": systems, "raw": raw}

    def iter_rows(self, resource: str, *, from_key=None, to_key=None, page_size: int = 200) -> Iterator[dict]:
        offset = 0
        while True:
            params = {"offset": offset, "limit": page_size}
            if from_key:
                params["from_key"] = from_key
            if to_key:
                params["to_key"] = to_key
            page = self._request("GET", f"/{resource}", params=params)
            yield from page["rows"]
            offset += len(page["rows"])
            if not page["rows"] or offset >= page["total"]:
                return

    def keys(self, resource: str, page_size: int = 500) -> list[str]:
        out, offset = [], 0
        while True:
            page = self._request("GET", f"/{resource}", params={"offset": offset, "limit": page_size, "keys_only": "true"})
            out += page["rows"]
            offset += len(page["rows"])
            if not page["rows"] or offset >= page["total"]:
                return out

    def integrations(self) -> list[dict]:
        return self._request("GET", "/integrations")["links"]


def client_for(cfg_root, bank_id: str) -> BankClient:
    """cfg_root is a MergerConfig."""
    bank_cfg = cfg_root.bank(bank_id)
    timeout = float(cfg_root.retry_policies.bank_api.get("timeout_seconds", 10))
    cls = ModernBankClient if bank_cfg.schema_family == "modern" else LegacyBankClient
    return cls(bank_id, bank_cfg, timeout=timeout)
