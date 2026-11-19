"""POC 6: reconcile the acquired bank's records against the acquirer's SQL data.

plan batches -> compare batches (dynamic fork of poc6_compare_batch) -> aggregate
-> classify (rules) -> explain the rest (LLM) -> resolve:
     AUTO_FIX   safe field drift under the auto-fix limit, corrected in place
     REPAIR     sync gaps -> NEEDS_REPAIR (POC 5 replays them)
     EXCEPTION  anything unsafe or unexplained -> exception queue (HUMAN)
-> report: MATCHED | FIXED | NEEDS_REPAIR | EXCEPTIONS, with control totals.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from decimal import Decimal

from conductor.client.worker.worker_task import worker_task

from agents.llm import DiscrepancyExplanations
from backend.adapters.bank_client import BankAPIError
from backend.rules import classify_discrepancy
from backend.transform import as_decimal, entity_config, normalize_value, transform_record
from workers.common import I, Transient, bank, contract, digest, env, llm, wf_id


def _ecfg(cfg, entity):
    return entity_config(cfg.mappings, entity)


@worker_task(task_definition_name="poc6_plan_batches")
def plan_batches(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    store.ensure_merger()
    entities = [e for e in (inp.get("entities") or cfg.reconciliation.entities) if e in cfg.mappings["entities"]]
    run_id = f"recon-{wf_id(task)}"[:120]
    store.start_recon_run(run_id, inp.get("waveNumber"), entities)
    src = bank(cfg, inp["sourceBank"])
    size = cfg.reconciliation.batch_size
    batches = []
    try:
        for entity in entities:
            keys = sorted(src.keys(_ecfg(cfg, entity)["source_resource"]))
            for n, start in enumerate(range(0, len(keys), size), start=1):
                chunk = keys[start:start + size]
                batches.append({"runId": run_id, "batchId": f"{run_id}:{entity}:{n}", "entity": entity, "batchNo": n,
                                "keyFrom": chunk[0], "keyTo": chunk[-1], "expected": len(chunk)})
    except BankAPIError as e:
        raise Transient(str(e))
    return {"runId": run_id, "batches": batches, "count": len(batches), "entities": entities,
            "exceptionsTo": cfg.reconciliation.exceptions_to}


@worker_task(task_definition_name="verify_load_policy")
def load_policy(task) -> dict:
    """verify_and_repair reads its loop limit from the merger YAML, not from the caller."""
    cfg, _ = env(task)
    return {"maxRepairRounds": cfg.reconciliation.max_repair_rounds}


@worker_task(task_definition_name="poc6_fetch_source")
def fetch_source(task) -> dict:
    """Old core: read the batch and map it into the acquirer's format (codes, dates, cents)."""
    inp = I(task)
    cfg, store = env(task)
    b = inp["batch"]
    ecfg = _ecfg(cfg, b["entity"])
    active = store.active_mapping_fields(ecfg["base_entity"])
    records, issues = {}, {}
    try:
        for row in bank(cfg, inp["sourceBank"]).iter_rows(ecfg["source_resource"], from_key=b["keyFrom"], to_key=b["keyTo"]):
            rec, problems = transform_record(cfg.mappings, ecfg["base_entity"], row, active)
            records[rec["source_ref"]] = rec
            if problems:
                issues[rec["source_ref"]] = problems[0]["type"]
    except BankAPIError as e:
        raise Transient(str(e))
    return {"records": records, "issues": issues, "count": len(records)}


@worker_task(task_definition_name="poc6_fetch_target")
def fetch_target(task) -> dict:
    """New core: the acquirer's rows that came from the acquired bank, same key range."""
    inp = I(task)
    cfg, store = env(task)
    b = inp["batch"]
    ecfg = _ecfg(cfg, b["entity"])
    out = {}
    try:
        for row in bank(cfg, inp["targetBank"]).iter_records(ecfg["base_entity"], source_system=cfg.mappings["source_system_tag"],
                                                             source_ref_from=b["keyFrom"], source_ref_to=b["keyTo"]):
            out[row["source_ref"]] = row
    except BankAPIError as e:
        raise Transient(str(e))
    return {"records": out, "count": len(out)}


@worker_task(task_definition_name="poc6_compare_records")
def compare_records(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    b = inp["batch"]
    ecfg = _ecfg(cfg, b["entity"])
    src = (inp.get("source") or {}).get("records") or {}
    issues = (inp.get("source") or {}).get("issues") or {}
    tgt = (inp.get("target") or {}).get("records") or {}
    tol = Decimal(str(cfg.reconciliation.amount_tolerance))
    total_field = ecfg.get("total_field")
    discrepancies = []
    for key in sorted(set(src) | set(tgt)):
        s, t = src.get(key), tgt.get(key)
        if s and not t:
            snapshot = {f: s.get(f) for f in ecfg.get("compare_fields", []) + ecfg.get("amount_fields", [])}
            discrepancies.append({"entity": b["entity"], "business_key": key, "discrepancy_type": "MISSING_IN_TARGET",
                                  "source_issue": issues.get(key), "source_value": json.dumps(snapshot, default=str)[:1000]})
            continue
        if t and not s:
            discrepancies.append({"entity": b["entity"], "business_key": key, "discrepancy_type": "UNEXPECTED_IN_TARGET"})
            continue
        for f in ecfg.get("compare_fields", []):
            if normalize_value(s.get(f)) != normalize_value(t.get(f)):
                discrepancies.append({"entity": b["entity"], "business_key": key, "discrepancy_type": "FIELD_MISMATCH", "field": f,
                                      "source_value": normalize_value(s.get(f)), "target_value": normalize_value(t.get(f))})
        for f in ecfg.get("amount_fields", []):
            sv, tv = as_decimal(s.get(f)), as_decimal(t.get(f))
            if sv is None or tv is None or abs(sv - tv) > tol:
                discrepancies.append({"entity": b["entity"], "business_key": key, "discrepancy_type": "AMOUNT_MISMATCH", "field": f,
                                      "source_value": str(sv), "target_value": str(tv)})

    def total(recs):
        if not total_field:
            return None
        return sum((as_decimal(r.get(total_field)) or Decimal(0)) for r in recs.values())
    st, tt = total(src), total(tgt)
    batch = {"batch_id": b["batchId"], "run_id": b["runId"], "entity": b["entity"], "key_from": b["keyFrom"], "key_to": b["keyTo"],
             "source_count": len(src), "target_count": len(tgt), "source_total": st, "target_total": tt,
             "mismatches": len(discrepancies), "status": "MATCHED" if not discrepancies else "MISMATCH"}
    store.save_recon_batch(batch, discrepancies)
    return {"batchId": b["batchId"], "entity": b["entity"], "status": batch["status"], "mismatches": len(discrepancies),
            "controlTotals": {"sourceCount": len(src), "targetCount": len(tgt), "sourceTotal": str(st) if st is not None else None,
                              "targetTotal": str(tt) if tt is not None else None}}


@worker_task(task_definition_name="poc6_aggregate")
def aggregate(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    run = store.recon_run(inp["runId"])
    totals: dict[str, dict] = defaultdict(lambda: {"sourceCount": 0, "targetCount": 0, "sourceTotal": Decimal(0),
                                                   "targetTotal": Decimal(0), "mismatches": 0, "batches": 0})
    for b in run["batches"]:
        t = totals[b["entity"]]
        t["sourceCount"] += b["source_count"]
        t["targetCount"] += b["target_count"]
        t["sourceTotal"] += Decimal(str(b["source_total"] or 0))
        t["targetTotal"] += Decimal(str(b["target_total"] or 0))
        t["mismatches"] += b["mismatches"]
        t["batches"] += 1
    expected = inp.get("expected") or 0
    by_type = defaultdict(int)
    for d in run["discrepancies"]:
        by_type[d["discrepancy_type"]] += 1
    totals_json = {e: {k: (str(v) if isinstance(v, Decimal) else v) for k, v in t.items()} for e, t in totals.items()}
    return {"anyMismatch": bool(run["discrepancies"]), "incomplete": len(run["batches"]) < expected,
            "batchesCompared": len(run["batches"]), "expected": expected, "totals": totals_json, "byType": dict(by_type),
            "discrepancyCount": len(run["discrepancies"])}


@worker_task(task_definition_name="poc6_classify_discrepancies")
def classify(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    run = store.recon_run(inp["runId"])
    updates, unclassified = [], []
    for d in run["discrepancies"]:
        hit = classify_discrepancy(cfg.rules, d, cfg.reconciliation.auto_correctable_fields)
        if hit:
            updates.append({"id": d["id"], "classification": hit["classification"], "resolution": hit["resolution"],
                            "classified_by": f"RULE:{hit['rule_id']}"})
        else:
            updates.append({"id": d["id"], "classification": "UNCLASSIFIED", "resolution": None, "classified_by": "none"})
            unclassified.append(d)
    # Deterministic pattern: do the missing records share one value (e.g. a channel)?
    # If so, name it and the incidents seen in this merger, so a person can see the likely cause.
    incidents = [f"{(store.item(h['item_id']) or {}).get('system_id', h['item_id']) if h['item_id'] else 'records'} "
                 f"{h['error_code']} ({h['outcome']})" for h in store.heals() if h["error_code"] != "MISSING_RECORDS"]
    by_id = {u["id"]: u for u in updates}
    for entity in {d["entity"] for d in run["discrepancies"]}:
        missing = [d for d in run["discrepancies"] if d["entity"] == entity and d["discrepancy_type"] == "MISSING_IN_TARGET"
                   and by_id[d["id"]]["classification"] == "SYNC_GAP"]
        if len(missing) < 2:
            continue
        snaps = [json.loads(d["source_value"] or "{}") for d in missing]
        for field in ("channel", "txn_type", "product_type", "currency"):
            values = Counter(s.get(field) for s in snaps)
            if len(values) == 1 and None not in values:
                why = (f"All {len(missing)} missing {entity} have {field}={next(iter(values))}. "
                       f"Incidents in this merger: {', '.join(incidents) or 'none'}.")
                for d in missing:
                    by_id[d["id"]]["explanation"] = why
                break
    store.update_discrepancies(updates)
    groups = defaultdict(list)
    for d in unclassified:
        groups[f"{d['entity']}:{d['discrepancy_type']}:{d.get('field') or ''}"].append(d)
    return {"classified": len(updates) - len(unclassified), "unclassified": len(unclassified),
            "groups": [{"group_id": gid, "entity": v[0]["entity"], "type": v[0]["discrepancy_type"], "field": v[0].get("field"),
                        "count": len(v), "samples": [{k: x.get(k) for k in ("business_key", "source_value", "target_value")} for x in v[:3]]}
                       for gid, v in groups.items()]}


@worker_task(task_definition_name="poc6_llm_explain")
def llm_explain(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    groups = inp.get("groups") or []
    client = llm(cfg, store)
    if not groups:
        return {"explained": 0}
    if not client.enabled("discrepancy_explanation"):
        return {"explained": 0, "message": "No LLM configured; unclassified discrepancies go to the exception queue"}
    incidents = [{"item": h["item_id"], "error": h["error_code"], "outcome": h["outcome"]} for h in store.heals()][-10:]
    res = client.complete_json("discrepancy_explanation", "discrepancy_explanation",
                               {"classes": cfg.rules.get("llm_assignable_discrepancy_classes", []) + ["EXCEPTION"],
                                "groups": groups, "context": {"incidents": incidents}}, DiscrepancyExplanations)
    if not res.ok:
        return {"explained": 0, "message": f"LLM unusable: {res.error}", "llm": res.meta()}
    allowed = set(cfg.rules.get("llm_assignable_discrepancy_classes", []))
    run = store.recon_run(inp["runId"])
    updates = []
    for ex in res.data["explanations"]:
        accept = ex["suggested_class"] in allowed and ex["confidence"] >= cfg.self_heal.llm_min_confidence
        for d in run["discrepancies"]:
            if d["classification"] == "UNCLASSIFIED" and f"{d['entity']}:{d['discrepancy_type']}:{d.get('field') or ''}" == ex["group_id"]:
                updates.append({"id": d["id"], "explanation": ex["likely_cause"], "classified_by": f"llm:{res.provider}",
                                "classification": ex["suggested_class"] if accept else "UNEXPLAINED",
                                "resolution": ("REPAIR" if ex["suggested_class"] == "SYNC_GAP" else "AUTO_FIX") if accept else "EXCEPTION"})
    store.update_discrepancies(updates)
    return {"explained": len(updates), "llm": res.meta()}


def _wave_items_for(store, entity_base: str, wave_number: int | None) -> list[dict]:
    items = [i for i in store.items(item_kind="DATA") if entity_base in i["entities"]]
    if wave_number is not None:
        waves = {}
        for i in items:
            w = store.wave(i["wave_id"])
            waves[i["item_id"]] = w["wave_number"] if w else None
        scoped = [i for i in items if waves.get(i["item_id"]) == wave_number]
        items = scoped or items
    return items


@worker_task(task_definition_name="poc6_resolve")
def resolve(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    run = store.recon_run(inp["runId"])
    discs = run["discrepancies"]
    limit = cfg.reconciliation.auto_fix_limit
    for d in discs:     # whatever is still unclassified after the LLM goes to a person
        if not d.get("resolution"):
            d["resolution"], d["classification"] = "EXCEPTION", d.get("classification") or "UNEXPLAINED"
    auto = [d for d in discs if d["resolution"] == "AUTO_FIX"]
    repair = [d for d in discs if d["resolution"] == "REPAIR"]
    updates, fixed, repairs = [], 0, []
    if len(auto) + len(repair) > limit:     # too many to fix automatically: a person decides
        for d in auto + repair:
            updates.append({"id": d["id"], "resolution": "EXCEPTION", "status": "EXCEPTION",
                            "explanation": (d.get("explanation") or "") + f" Over the auto-fix limit of {limit}."})
        auto, repair = [], []
    if auto:
        tgt, src_tag = bank(cfg, inp["targetBank"]), cfg.mappings["source_system_tag"]
        by_entity = defaultdict(list)
        for d in auto:
            by_entity[_ecfg(cfg, d["entity"])["base_entity"]].append(d)
        for entity, ds in by_entity.items():
            ecfg = _ecfg(cfg, entity)
            active = store.active_mapping_fields(entity)
            keys = sorted({d["business_key"] for d in ds})
            rows = {r[ecfg["source_key"]]: r for r in bank(cfg, inp["sourceBank"]).iter_rows(ecfg["source_resource"], from_key=keys[0], to_key=keys[-1])}
            records = [transform_record(cfg.mappings, entity, rows[k], active)[0] for k in keys if k in rows]
            item = next(iter(_wave_items_for(store, entity, inp.get("waveNumber"))), None)
            try:
                resp = tgt.ingest(entity, records, migration_batch_id=(item or {}).get("item_id", "recon-fix"), source_system=src_tag,
                                  idempotency_key=f"{inp['runId']}:fix:{entity}:{digest(records)}", mode="correct")
            except BankAPIError as e:
                raise Transient(str(e)) if e.retryable else RuntimeError(str(e))
            fixed += resp.get("corrected", 0)
            for d in ds:
                updates.append({"id": d["id"], "status": "FIXED"})
    if repair:
        grouped = defaultdict(list)
        for d in repair:
            grouped[_ecfg(cfg, d["entity"])["base_entity"]].append(d["business_key"])
        for entity, keys in grouped.items():
            items = _wave_items_for(store, entity, inp.get("waveNumber"))
            if not items:
                for d in [d for d in repair if _ecfg(cfg, d["entity"])["base_entity"] == entity]:
                    updates.append({"id": d["id"], "resolution": "EXCEPTION", "status": "EXCEPTION",
                                    "explanation": "No migration item owns this entity; cannot replay."})
                continue
            repairs.append({"itemId": items[0]["item_id"], "entity": entity, "sourceKeys": sorted(set(keys))})
        for d in repair:
            if not any(u["id"] == d["id"] for u in updates):
                updates.append({"id": d["id"], "status": "NEEDS_REPAIR"})
    for d in discs:
        if d["resolution"] == "EXCEPTION" and not any(u["id"] == d["id"] for u in updates):
            updates.append({"id": d["id"], "status": "EXCEPTION", "resolution": "EXCEPTION", "classification": d["classification"]})
    store.update_discrepancies(updates)
    exceptions = [u for u in updates if u.get("status") == "EXCEPTION"]
    return {"fixed": fixed, "repairs": repairs, "repairCount": sum(len(r["sourceKeys"]) for r in repairs),
            "exceptions": len(exceptions), "needsExceptionReview": bool(exceptions),
            "exceptionSummary": [f"{d['entity']} {d['business_key']}: {d['discrepancy_type']} {d.get('field') or ''} -> "
                                 f"{d.get('classification')}" for d in discs if any(u["id"] == d["id"] and u.get("status") == "EXCEPTION" for u in updates)][:25]}


@worker_task(task_definition_name="poc6_report")
def report(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    agg = inp.get("aggregate") or {}
    res = inp.get("resolve") or {}
    review = inp.get("review") or {}
    run_id = inp["runId"]
    if agg.get("incomplete"):
        status = "EXCEPTIONS"
    elif not agg.get("anyMismatch"):
        status = "MATCHED"
    elif res.get("exceptions"):
        status = "EXCEPTIONS"
    elif res.get("repairs"):
        status = "NEEDS_REPAIR"
    else:
        status = "FIXED"
    if status == "EXCEPTIONS" and review.get("approved"):
        store.update_discrepancies([{"id": d["id"], "status": "ACCEPTED"} for d in store.recon_run(run_id)["discrepancies"]
                                    if d["status"] == "EXCEPTION"])
    totals = agg.get("totals") or {}
    store.finish_recon_run(run_id, status, totals)
    if status in ("MATCHED", "FIXED"):
        # Earlier runs' sync gaps that this run no longer sees were repaired: close them with the proof.
        current = {(d["entity"], d["business_key"]) for d in store.recon_run(run_id)["discrepancies"]}
        entities = set(totals)
        store.update_discrepancies([
            {"id": d["id"], "status": "FIXED",
             "explanation": (d.get("explanation") or "") + f" Repaired; verified by reconciliation run {run_id}."}
            for d in store.discrepancies("NEEDS_REPAIR") if d["entity"] in entities and (d["entity"], d["business_key"]) not in current])
    evidence = [f"{e}: {t['sourceCount']} source vs {t['targetCount']} target records, totals {t['sourceTotal']} vs {t['targetTotal']}, "
                f"{t['mismatches']} mismatches" for e, t in totals.items()]
    if agg.get("byType"):
        evidence.append("Discrepancies by type: " + ", ".join(f"{k} {v}" for k, v in agg["byType"].items()))
    if res.get("fixed"):
        evidence.append(f"{res['fixed']} safe field corrections applied automatically")
    if res.get("repairs"):
        evidence.append(f"{res['repairCount']} records need replay (sync gap)")
    if res.get("exceptions"):
        evidence.append(f"{res['exceptions']} discrepancies sent to the exception queue")
        if review:
            evidence.append(f"Exception queue reviewed by {review.get('by')}: {review.get('decision')}")
    risk = {"MATCHED": "LOW", "FIXED": "LOW", "NEEDS_REPAIR": "MEDIUM", "EXCEPTIONS": "HIGH"}[status]
    store.audit(f"RECONCILIATION_{status}", "poc6", subject=run_id, workflow_id=wf_id(task), details={"totals": totals})
    action = "REPAIR_RECORDS" if status == "NEEDS_REPAIR" else "MANUAL_REVIEW" if status == "EXCEPTIONS" else "NONE"
    return contract(cfg.id, status, risk, evidence, action, runId=run_id, repairs=res.get("repairs") or [],
                    controlTotals=totals, exceptionsAccepted=bool(review.get("approved")))
