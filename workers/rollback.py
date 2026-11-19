"""rollback_wave: undo one wave safely.

Safe by construction:
* data: only rows carrying this wave's migration_batch_id are removed from the
  acquirer, and each removed row is first copied to rollback_archive in the
  same transaction. Native acquirer rows have no batch id and cannot match.
* routes: each repointed route is restored to the endpoint recorded before the
  cutover; integrations onboarded at the acquirer are offboarded.
* verification: counts of tagged rows must be zero and every route must be
  back on its recorded original endpoint, otherwise ROLLBACK_INCOMPLETE.
"""
from __future__ import annotations

from conductor.client.worker.worker_task import worker_task

from backend.adapters.bank_client import BankAPIError
from workers.common import I, Transient, bank, contract, env, wf_id

TOUCHED = ("MIGRATED", "RECOVERED", "FAILED", "FALLBACK", "ESCALATED", "IN_PROGRESS")


@worker_task(task_definition_name="rollback_identify_items")
def identify_items(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    wave = store.wave(inp["waveId"])
    items = [i for i in wave["items"] if i["status"] in TOUCHED]
    return {"items": [{"itemId": i["item_id"], "systemId": i["system_id"], "status": i["status"], "batchId": i["migration_batch_id"],
                       "routeChanges": i["route_changes"], "entities": i["entities"], "kind": i["item_kind"]} for i in items],
            "batchIds": sorted({i["migration_batch_id"] for i in items if i["migration_batch_id"]}),
            "waveNumber": wave["wave_number"]}


@worker_task(task_definition_name="rollback_restore_routes")
def restore_routes(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    restored, errors = [], []
    for it in reversed(inp.get("items") or []):           # newest first
        for ch in reversed(it.get("routeChanges") or []):
            try:
                if ch.get("onboarded"):
                    bank(cfg, ch["bank"]).offboard_integration(ch["integration_id"])
                    restored.append({"bank": ch["bank"], "integration_id": ch["integration_id"], "offboarded": True})
                elif "from" in ch:
                    client = bank(cfg, ch["bank"])
                    current = client.get_route(ch["integration_id"])
                    if current["activeEndpoint"] != ch["from"]:
                        client.set_route(ch["integration_id"], ch["from"], f"rollback:{inp.get('decidedBy')}", "wave rollback")
                    restored.append({"bank": ch["bank"], "integration_id": ch["integration_id"], "endpoint": ch["from"]})
            except BankAPIError as e:
                if e.retryable:
                    raise Transient(str(e))
                errors.append(f"{ch['integration_id']}: {e.code} {e.message}")
        try:
            bank(cfg, inp["sourceBank"]).set_lifecycle(it["systemId"], "ACTIVE", None, "rollback")
        except BankAPIError as e:
            errors.append(f"{it['systemId']} lifecycle: {e.code}")
    return {"restored": restored, "errors": errors}


@worker_task(task_definition_name="rollback_restore_data")
def restore_data(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    batch_ids = inp.get("batchIds") or []
    if not batch_ids:
        return {"removed": {}, "archived": 0, "message": "No data was migrated in this wave"}
    try:
        out = bank(cfg, inp["targetBank"]).rollback_batches(batch_ids, ["transactions", "loans", "accounts", "customers"],
                                                            idempotency_key=f"rollback:{inp['waveId']}:{','.join(batch_ids)}",
                                                            requested_by=inp.get("decidedBy") or "rollback_wave")
    except BankAPIError as e:
        if e.retryable:
            raise Transient(str(e))
        return {"removed": {}, "archived": 0, "error": f"{e.code} {e.message}"}
    return {"removed": out["removed"], "archived": out["archived"]}


@worker_task(task_definition_name="rollback_verify")
def verify(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    checks = []
    tgt = bank(cfg, inp["targetBank"])
    for bid in inp.get("batchIds") or []:
        counts = tgt.lineage(migration_batch_id=bid)
        checks.append({"check": f"rows tagged {bid}", "ok": sum(counts.values()) == 0, "value": counts})
    for it in inp.get("items") or []:
        for ch in it.get("routeChanges") or []:
            if "from" in ch:
                route = bank(cfg, ch["bank"]).get_route(ch["integration_id"])
                checks.append({"check": f"route {ch['integration_id']}", "ok": route["activeEndpoint"] == ch["from"],
                               "value": route["activeEndpoint"]})
    return {"verified": all(c["ok"] for c in checks), "checks": checks}


@worker_task(task_definition_name="rollback_record")
def record(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    routes, data, ver = inp.get("routes") or {}, inp.get("data") or {}, inp.get("verification") or {}
    ok = ver.get("verified") and not routes.get("errors") and not data.get("error")
    status = "ROLLED_BACK" if ok else "ROLLBACK_INCOMPLETE"
    for it in inp.get("items") or []:
        store.update_item(it["itemId"], status="ROLLED_BACK" if ok else it["status"])
    store.update_wave(inp["waveId"], status=status, outcome=inp.get("reason"))
    store.save_rollback(wave_id=inp["waveId"], decided_by=inp.get("decidedBy"), reason=inp.get("reason"),
                        items=[i["itemId"] for i in inp.get("items") or []], routes_restored=routes.get("restored", []),
                        records_removed=data.get("removed", {}), verified=bool(ver.get("verified")), verification=ver, status=status)
    store.audit(f"WAVE_{status}", inp.get("decidedBy") or "rollback_wave", subject=inp["waveId"], workflow_id=wf_id(task),
                details={"removed": data.get("removed"), "routes": len(routes.get("restored", []))})
    evidence = [f"Wave {inp.get('waveNumber')}: {len(inp.get('items') or [])} items rolled back (decided by {inp.get('decidedBy')})",
                f"Routes restored: {len([r for r in routes.get('restored', []) if 'endpoint' in r])}, "
                f"integrations offboarded: {len([r for r in routes.get('restored', []) if r.get('offboarded')])}",
                f"Rows removed from {inp['targetBank']} (archived first): {data.get('removed') or {}}",
                f"Verification: {'passed' if ver.get('verified') else 'FAILED'} ({len(ver.get('checks', []))} checks)"]
    evidence += routes.get("errors", [])
    return contract(cfg.id, status, "HIGH", evidence, "NONE" if ok else "MANUAL_REVIEW", waveId=inp["waveId"])
