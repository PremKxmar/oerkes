"""migrate_integration: move one plan item from the acquired bank to the acquirer.

Item kinds (from the planner):
  DATA         read the acquired bank's records page by page, map them to the
               acquirer's format, write them through POST /migrate/{entity}
               (idempotent, tagged with the item's migration_batch_id), then
               repoint the system's integrations
  INTEGRATION  onboard the integration at the acquirer's gateway, then repoint
               the acquired bank's route to it (previous endpoint kept)
  PLATFORM     repoint consumers to the acquirer's equivalent and mark the
               acquired system REPLACED

Bank business errors (401, 422, 404) come back as data so POC 5 can repair
them; transient errors raise so Conductor retries the task.
"""
from __future__ import annotations

from conductor.client.worker.worker_task import worker_task

from backend.adapters.bank_client import BankAPIError
from backend.transform import entity_config, transform_record
from workers.common import I, NonRetryableException, bank, contract, digest, env, raise_if_retryable, wf_id

DONE = ("MIGRATED", "RECOVERED")


def _failure(e: BankAPIError, **extra) -> dict:
    return {"ok": False, "errorCode": e.code, "httpStatus": e.status, "message": e.message,
            "details": {**e.details, **extra}, "retryable": e.retryable}


# ------------------------------------------------------------------ operations (also used by POC 5 retries)

def run_data_migration(cfg, store, item: dict, source_bank: str, target_bank: str, *,
                       only_keys: dict[str, list[str]] | None = None, actor: str = "migrate_integration") -> dict:
    src, tgt = bank(cfg, source_bank), bank(cfg, target_bank)
    tag = cfg.mappings["source_system_tag"]
    batch_id = item["item_id"]
    migrated, rejected = {}, []
    entities = list(only_keys) if only_keys else item["entities"]
    for entity in entities:
        ecfg = entity_config(cfg.mappings, entity)
        active = store.active_mapping_fields(entity)
        wanted = set(only_keys[entity]) if only_keys else None
        rows_iter = src.iter_rows(ecfg["source_resource"], page_size=cfg.migration.page_size,
                                  **({"from_key": min(wanted), "to_key": max(wanted)} if wanted else {}))
        written = dup = 0
        page: list[dict] = []

        def flush(records):
            nonlocal written, dup
            if not records:
                return None
            key = f"{batch_id}:{entity}:{'replay' if only_keys else 'load'}:{digest(records)}"
            try:
                resp = tgt.ingest(entity, records, migration_batch_id=batch_id, source_system=tag, idempotency_key=key)
            except BankAPIError as e:
                raise_if_retryable(e)
                return _failure(e, entity=entity, migrated_so_far=dict(migrated, **{entity: written}))
            written += resp.get("written", 0)
            dup += resp.get("duplicates", 0)
            rejected.extend({"entity": entity, **r} for r in resp.get("rejected", []))
            return None

        for row in rows_iter:
            if wanted is not None and row[ecfg["source_key"]] not in wanted:
                continue
            rec, issues = transform_record(cfg.mappings, entity, row, active)
            if issues:      # e.g. a code with no mapping: the record cannot be loaded safely
                rejected.extend({"entity": entity, "key": rec[ecfg["target_key"]], "reason": f"{i['type']}:{i['field']}={i['value']}",
                                 "source_issue": i["type"]} for i in issues)
                continue
            page.append(rec)
            if len(page) >= cfg.migration.page_size:
                fail = flush(page)
                if fail:
                    return fail
                page = []
        fail = flush(page)
        if fail:
            return fail
        migrated[entity] = {"written": written, "duplicates": dup}
    changes = [] if only_keys else _repoint(cfg, item, source_bank, target_bank, actor)
    if not only_keys:
        src.set_lifecycle(item["system_id"], "MIGRATED", item.get("target_system_id"), actor)
    seen = {(r["entity"], r.get("key")) for r in (store.item(item["item_id"]) or {}).get("records_rejected", [])}
    store.update_item(item["item_id"], migration_batch_id=batch_id,
                      records_migrated_merge={e: v["written"] for e, v in migrated.items()},
                      records_rejected_add=[r for r in rejected if (r["entity"], r.get("key")) not in seen],
                      route_changes_add=changes)
    return {"ok": True, "migrated": migrated, "rejected": rejected, "batchId": batch_id, "routeChanges": changes}


def _repoint(cfg, item, source_bank, target_bank, actor) -> list[dict]:
    src = bank(cfg, source_bank)
    changes = []
    for integ in item.get("integrations", []):
        endpoint = (item.get("endpoint_overrides") or {}).get(integ["integration_id"]) or integ.get("target_endpoint")
        if not endpoint:
            continue
        before = src.get_route(integ["integration_id"])
        r = src.set_route(integ["integration_id"], endpoint, f"merger:{cfg.id}", f"{actor} {item['item_id']}")
        if before["activeEndpoint"] != r["activeEndpoint"]:
            changes.append({"bank": source_bank, "integration_id": integ["integration_id"],
                            "from": before["activeEndpoint"], "to": r["activeEndpoint"]})
    return changes


def run_integration_cutover(cfg, store, item: dict, source_bank: str, target_bank: str, actor: str = "migrate_integration") -> dict:
    tgt = bank(cfg, target_bank)
    onboarded = []
    overrides = item.get("endpoint_overrides") or {}
    for integ in item.get("integrations", []):
        endpoint = overrides.get(integ["integration_id"]) or integ["endpoint"]
        try:
            tgt.onboard_integration(integration_id=integ["integration_id"], source_bank=source_bank, name=item.get("name") or item["system_id"],
                                    protocol=integ["protocol"], counterparty=integ.get("counterparty") or "unknown",
                                    endpoint=endpoint, requested_by=actor,
                                    idempotency_key=f"{item['item_id']}:{integ['integration_id']}:onboard:{digest(endpoint)}")
        except BankAPIError as e:
            raise_if_retryable(e)
            return _failure(e, integration_id=integ["integration_id"], endpoint=endpoint)
        onboarded.append({"bank": target_bank, "integration_id": integ["integration_id"], "onboarded": True, "endpoint": endpoint})
    changes = _repoint(cfg, item, source_bank, target_bank, actor)
    bank(cfg, source_bank).set_lifecycle(item["system_id"], "MIGRATED", item.get("target_system_id"), actor)
    store.update_item(item["item_id"], route_changes_add=onboarded + changes)
    return {"ok": True, "onboarded": onboarded, "routeChanges": changes}


def run_platform_replace(cfg, store, item: dict, source_bank: str, target_bank: str, actor: str = "migrate_integration") -> dict:
    changes = _repoint(cfg, item, source_bank, target_bank, actor)
    bank(cfg, source_bank).set_lifecycle(item["system_id"], "REPLACED", item.get("target_system_id"), actor)
    store.update_item(item["item_id"], route_changes_add=changes)
    return {"ok": True, "routeChanges": changes}


OPERATIONS = {"DATA": run_data_migration, "INTEGRATION": run_integration_cutover, "PLATFORM": run_platform_replace}


def run_operation(cfg, store, item, source_bank, target_bank, actor="migrate_integration") -> dict:
    try:
        return OPERATIONS[item["item_kind"]](cfg, store, item, source_bank, target_bank, actor=actor)
    except BankAPIError as e:      # errors outside the per-call handling (routes, lifecycle)
        raise_if_retryable(e)
        return _failure(e)


# ------------------------------------------------------------------ workers

@worker_task(task_definition_name="migrate_validate")
def validate(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    item = store.item(inp["itemId"])
    if item is None:
        return {"valid": False, "alreadyDone": False, "reason": f"unknown migration item {inp['itemId']}", "kind": None}
    wave = store.wave(item["wave_id"])
    plan = store.plan(item["plan_id"])
    problems = []
    if plan["status"] not in ("APPROVED", "EXECUTING"):
        problems.append(f"plan {plan['plan_id']} is {plan['status']}, not approved")
    if wave["status"] != "IN_PROGRESS":
        problems.append(f"wave {wave['wave_number']} is {wave['status']}; it has not been approved by the change board")
    if item["action"] not in ("MIGRATE", "REPLACE"):
        problems.append(f"action {item['action']} is not executable")
    if item.get("mandatory_decision") and item["mandatory_decision"] != item["action"]:
        problems.append(f"action {item['action']} contradicts mandatory rule {item.get('mandatory_rule_id')}")
    if item["item_kind"] == "DATA":
        missing = [e for e in item["entities"] if e not in cfg.mappings.get("entities", {})]
        if missing:
            problems.append(f"no mapping configured for {missing}")
    already = item["status"] in DONE
    if not problems and not already:
        store.update_item(item["item_id"], status="IN_PROGRESS", attempts_inc=1)
    return {"valid": not problems, "alreadyDone": already, "reason": "; ".join(problems), "kind": item["item_kind"],
            "systemId": item["system_id"]}


@worker_task(task_definition_name="migrate_check_target")
def check_target(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    out = {}
    for role in ("sourceBank", "targetBank"):
        client = bank(cfg, inp[role])
        ok, detail = client.is_healthy()
        if ok:
            try:
                client.logs(limit=1)        # authenticated probe: proves our credentials work too
            except BankAPIError as e:
                if e.code in ("CONFIG_MISSING_API_KEY", "AUTH_INVALID"):
                    raise NonRetryableException(f"{inp[role]} adapter is misconfigured: {e.code} {e.message}")
                ok, detail = False, f"{e.code}: {e.message}"
        out[role] = {"bank": inp[role], "healthy": ok, "detail": detail}
    available = all(v["healthy"] for v in out.values())
    return {"available": available, "banks": out,
            **({} if available else {"errorCode": "TARGET_UNAVAILABLE", "httpStatus": 503,
                                     "message": "; ".join(f"{v['bank']}: {v['detail']}" for v in out.values() if not v["healthy"])})}


def _adapter(task, kind: str) -> dict:
    inp = I(task)
    cfg, store = env(task)
    item = store.item(inp["itemId"])
    out = OPERATIONS[kind](cfg, store, item, inp["sourceBank"], inp["targetBank"])
    return {**out, "itemId": item["item_id"], "systemId": item["system_id"]}


@worker_task(task_definition_name="adapter_migrate_records")
def adapter_migrate_records(task) -> dict:
    try:
        return _adapter(task, "DATA")
    except BankAPIError as e:
        raise_if_retryable(e)
        return _failure(e)


@worker_task(task_definition_name="adapter_cutover_integration")
def adapter_cutover_integration(task) -> dict:
    try:
        return _adapter(task, "INTEGRATION")
    except BankAPIError as e:
        raise_if_retryable(e)
        return _failure(e)


@worker_task(task_definition_name="adapter_replace_system")
def adapter_replace_system(task) -> dict:
    try:
        return _adapter(task, "PLATFORM")
    except BankAPIError as e:
        raise_if_retryable(e)
        return _failure(e)


@worker_task(task_definition_name="migrate_record_status")
def record_status(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    item = store.item(inp["itemId"])
    v = inp.get("validation") or {}
    a = inp.get("availability") or {}
    steps = [s for s in (inp.get("steps") or {}).values() if isinstance(s, dict) and ("ok" in s)]
    statuses = [s for s in (inp.get("stepStatuses") or {}).values() if s]
    base = {"itemId": inp["itemId"], "systemId": item["system_id"] if item else None, "waveId": item and item["wave_id"]}
    if v.get("alreadyDone"):
        return contract(cfg.id, "MIGRATED", "LOW", [f"{base['systemId']}: already migrated earlier; nothing to do (idempotent)"],
                        "NONE", **base, skipped=True)
    if not v.get("valid"):
        if item:
            store.update_item(item["item_id"], status="FAILED", last_error_code="VALIDATION_FAILED", last_error=v.get("reason"))
        return contract(cfg.id, "FAILED", "HIGH", [f"{base['systemId']}: validation failed: {v.get('reason')}"], "MANUAL_REVIEW",
                        **base, errorCode="VALIDATION_FAILED", message=v.get("reason"))
    if a and not a.get("available"):
        store.update_item(item["item_id"], status="FAILED", last_error_code=a.get("errorCode"), last_error=a.get("message"))
        return contract(cfg.id, "FAILED", "MEDIUM", [f"{item['system_id']}: {a.get('message')}"], "SELF_HEAL", **base,
                        errorCode=a.get("errorCode"), httpStatus=a.get("httpStatus"), message=a.get("message"), details={})
    step = steps[0] if steps else None
    if step and step.get("ok"):
        store.update_item(item["item_id"], status="MIGRATED", last_error_code=None, last_error=None)
        store.audit("ITEM_MIGRATED", "migrate_integration", subject=item["item_id"], workflow_id=wf_id(task),
                    details={k: step.get(k) for k in ("migrated", "onboarded", "routeChanges")})
        ev = [f"{item['system_id']} ({item['item_kind']} {item['action']}) migrated"]
        if step.get("migrated"):
            ev.append("records: " + ", ".join(f"{e} {v['written']}" for e, v in step["migrated"].items()))
        if step.get("rejected"):
            ev.append(f"{len(step['rejected'])} records rejected by data-quality checks")
        return contract(cfg.id, "MIGRATED", item["risk_level"], ev, "NONE", **base)
    if step is None:      # the adapter task itself failed after Conductor's retries
        reason = "; ".join(str(s) for s in statuses) or "adapter task did not complete"
        store.update_item(item["item_id"], status="FAILED", last_error_code="TRANSIENT", last_error=reason)
        return contract(cfg.id, "FAILED", "MEDIUM", [f"{item['system_id']}: adapter failed after retries: {reason}"], "SELF_HEAL",
                        **base, errorCode="TRANSIENT", httpStatus=None, message=reason, details={})
    store.update_item(item["item_id"], status="FAILED", last_error_code=step["errorCode"], last_error=step["message"])
    store.audit("ITEM_FAILED", "migrate_integration", subject=item["item_id"], workflow_id=wf_id(task),
                details={k: step.get(k) for k in ("errorCode", "httpStatus", "message", "details")})
    return contract(cfg.id, "FAILED", "MEDIUM", [f"{item['system_id']}: HTTP {step.get('httpStatus')} {step['errorCode']}: {step['message']}"],
                    "SELF_HEAL", **base, errorCode=step["errorCode"], httpStatus=step.get("httpStatus"), message=step["message"],
                    details=step.get("details") or {})
