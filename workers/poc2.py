"""POC 2: assess both technology stacks and build the migration plan."""
from __future__ import annotations

from conductor.client.worker.worker_task import worker_task

from agents.assessment_agent import assess_system, rule_decided
from agents.llm import CapabilityTag
from backend import inventory as inv
from backend.adapters.bank_client import BankAPIError, LegacyBankClient
from backend.planner import apply_edits, build_plan
from backend.rules import evaluate_assessment_rules, max_risk, system_facts
from workers.common import I, NonRetryableException, Transient, bank, contract, env, llm, wf_id

LEGACY_RESOURCE = {"customers": "clients", "accounts": "deposit-accounts", "transactions": "txn-journal", "loans": "loan-book"}


@worker_task(task_definition_name="poc2_fetch_inventory")
def fetch_inventory(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    bank_id = inp["bankId"]
    client = bank(cfg, bank_id)
    try:
        data = client.inventory(cfg.mappings.get("inventory_entity_codes"))
        if isinstance(client, LegacyBankClient):          # data volume feeds the risk score
            for s in data["systems"]:
                total = 0
                for e in s.get("data_entities", []):
                    if e in LEGACY_RESOURCE:
                        total += client._request("GET", f"/{LEGACY_RESOURCE[e]}", params={"limit": 1})["total"]
                s["record_count"] = total
    except BankAPIError as e:
        if e.retryable:
            raise Transient(str(e))
        raise NonRetryableException(f"cannot read {bank_id} inventory: {e}")
    store.save_inventory(bank_id, data["raw"])
    store.audit("INVENTORY_FETCHED", "poc2", subject=bank_id, workflow_id=wf_id(task),
                details={"systems": len(data["systems"]), "flavor": data["flavor"]})
    return {"bankId": bank_id, "flavor": data["flavor"], "count": len(data["systems"]), "systems": data["systems"]}


@worker_task(task_definition_name="poc2_normalize_inventory")
def normalize(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    store.ensure_merger()
    inventories = {r["bankId"]: {"systems": r["systems"]} for r in (inp.get("inventories") or {}).values() if isinstance(r, dict) and r.get("bankId")}
    if set(inventories) != {cfg.acquirer, cfg.target}:
        raise NonRetryableException(f"expected inventories for {cfg.acquirer} and {cfg.target}, got {sorted(inventories)}")
    systems = inv.normalize(cfg, inventories)
    untagged = [s["system_id"] for s in systems if not s.get("capability")]
    store.save_normalized(systems, inv.edges(systems))
    return {"systems": systems, "untagged": untagged,
            "counts": {b: sum(1 for s in systems if s["bank_id"] == b) for b in inventories},
            "keywordTagged": [s["system_id"] for s in systems if s["capability_source"] == "keyword"],
            "missingMetadata": {s["system_id"]: s["missing_metadata"] for s in systems if s["missing_metadata"]}}


@worker_task(task_definition_name="poc2_map_dependencies")
def map_dependencies(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    systems = inp["systems"]
    edges = inv.edges(systems)
    ids = {s["system_id"] for s in systems}
    core = {s["system_id"] for s in systems if s.get("is_core")}
    core_linked = sorted({e["from"] for e in edges if e["to"] in core and e["type"] in ("data_reference", "data_feed", "api_call")})
    dangling = [e for e in edges if e["to"] not in ids]
    store.save_normalized(systems, edges)
    mermaid = ["graph LR"] + [f"  {e['from'].replace('-', '_')} -->|{e['type']}| {e['to'].replace('-', '_')}" for e in edges]
    return {"edges": edges, "coreLinked": core_linked, "dangling": dangling, "mermaid": "\n".join(mermaid)}


@worker_task(task_definition_name="poc2_tag_capabilities")
def tag_capabilities(task) -> dict:
    """Keywords already ran in normalisation. The LLM is asked only for systems
    still untagged, and only answers inside the taxonomy."""
    inp = I(task)
    cfg, store = env(task)
    systems = inp["systems"]
    client = llm(cfg, store)
    log = []
    for s in systems:
        if s.get("capability"):
            continue
        if not client.enabled("capability_tagging"):
            log.append({"system_id": s["system_id"], "result": "untagged", "by": "none", "why": "LLM disabled"})
            continue
        res = client.complete_json("capability_tagging", "capability_tagging",
                                   {"taxonomy": sorted(cfg.inventory.capabilities),
                                    "system": {k: s.get(k) for k in ("system_id", "name", "type", "vendor", "version", "owner",
                                                                     "hosting", "interfaces", "data_entities", "integrations")}},
                                   CapabilityTag)
        if res.ok and res.data["capability"] in cfg.inventory.capabilities and res.data["confidence"] >= cfg.assessment.review_below_confidence:
            s["capability"], s["capability_source"] = res.data["capability"], "llm"
            log.append({"system_id": s["system_id"], "result": res.data["capability"], "by": f"llm:{res.provider}",
                        "confidence": res.data["confidence"], "rationale": res.data["rationale"]})
        else:
            log.append({"system_id": s["system_id"], "result": "untagged", "by": f"llm:{res.provider}",
                        "why": res.error or f"answer {res.data and res.data.get('capability')} below threshold or outside taxonomy"})
    store.save_normalized(systems, inv.edges(systems))
    store.audit("CAPABILITIES_TAGGED", "poc2", workflow_id=wf_id(task), details={"log": log})
    return {"systems": systems, "taggingLog": log, "stillUntagged": [s["system_id"] for s in systems if not s.get("capability")]}


@worker_task(task_definition_name="poc2_build_overlap_groups")
def overlap_groups(task) -> dict:
    cfg, store = env(task)
    systems = store.normalized_systems()
    groups = inv.overlap_groups(systems)
    return {"groups": groups, "count": len(groups), "comparison": inv.comparison(systems)}


def _ctx(cfg, store):
    systems = store.normalized_systems()
    return inv.context(cfg, systems, inv.edges(systems), store)


@worker_task(task_definition_name="poc2_apply_rules")
def apply_rules(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    group = inp["group"]
    ctx = _ctx(cfg, store)
    decided, pending, rules_by = [], [], {}
    for sid in group["acquirer"] + group["acquired"]:
        facts = system_facts(ctx["systems"][sid], ctx)
        rules = evaluate_assessment_rules(cfg.rules["assessment_rules"], facts)
        rules_by[sid] = rules
        if rules["conclusive"]:
            decided.append(rule_decided(cfg, ctx, sid, rules, facts))
        else:
            pending.append(sid)
    return {"decided": decided, "pending": pending, "rules": rules_by, "allDecided": not pending}


@worker_task(task_definition_name="poc2_assessment_agent")
def assessment_agent(task) -> dict:
    """LangGraph agent for every system the rules could not decide."""
    inp = I(task)
    cfg, store = env(task)
    ctx = _ctx(cfg, store)
    client = llm(cfg, store)
    out = [assess_system(cfg, ctx, sid, client, (inp.get("rules") or {}).get(sid)) for sid in inp.get("pending") or []]
    return {"assessments": out, "framework": "langgraph", "llmProvider": client.provider}


@worker_task(task_definition_name="poc2_finalize_assessment")
def finalize_assessment(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    results = list(inp.get("decided") or []) + list(((inp.get("agent") or {}).get("assessments")) or [])
    rules_by = inp.get("rules") or {}
    evidence = []
    for a in results:
        r = rules_by.get(a["system_id"]) or {}
        if r.get("mandatory") and a["recommendation"] != r["decision"]:      # defence in depth: re-check the guard
            a["reasoning"] = a.get("reasoning", []) + [f"Overridden to {r['decision']} by mandatory rule {r['mandatory_rule_id']}"]
            a["recommendation"], a["mandatory_rule_id"] = r["decision"], r["mandatory_rule_id"]
        a["item_kind"] = None
        a["effort_days"] = None
        store.save_assessment(a)
        evidence.append(f"{a['system_id']}: {a['recommendation']} risk {a['risk_level']} ({a['risk_score']}) "
                        f"confidence {a['confidence']:.2f} by {a['decided_by']}")
    risk = max_risk(*[a["risk_level"] for a in results])
    return contract(cfg.id, "ASSESSED", risk, evidence, "RECOMMENDATIONS", groupId=inp["group"]["group_id"],
                    recommendations=[{k: a.get(k) for k in ("system_id", "recommendation", "risk_level", "risk_score",
                                                            "confidence", "decided_by", "required_approvals")} for a in results])


@worker_task(task_definition_name="poc2_build_waves")
def build_waves(task) -> dict:
    cfg, store = env(task)
    assessments = store.assessments()
    ctx = _ctx(cfg, store)
    facts = {sid: system_facts(s, ctx) for sid, s in ctx["systems"].items()}
    try:
        plan = build_plan(cfg, assessments, ctx["systems"], facts)
    except ValueError as e:
        raise NonRetryableException(str(e))
    plan["status"] = "IN_REVIEW" if plan["review_items"] else "PLAN_READY"
    plan["comparison"] = inv.comparison(list(ctx["systems"].values()))
    store.save_plan(plan)
    for a in assessments:
        wave = next((w["wave_number"] for w in plan["waves"] for i in w["items"] if i["system_id"] == a["system_id"]), None)
        kind = next((i["item_kind"] for w in plan["waves"] for i in w["items"] if i["system_id"] == a["system_id"]), None)
        a.update(recommended_wave=wave, item_kind=kind,
                 effort_days=cfg.assessment.effort_days.get(kind, 0) if kind else 0)
        store.save_assessment(a)
    store.audit("PLAN_BUILT", "poc2", subject=plan["plan_id"], workflow_id=wf_id(task),
                details={"waves": len(plan["waves"]), "risk": plan["risk_level"], "review_items": len(plan["review_items"])})
    return {"planId": plan["plan_id"], "needsReview": bool(plan["review_items"]), "reviewItems": plan["review_items"],
            "riskLevel": plan["risk_level"],
            "summary": [f"Wave {w['wave_number']} ({w['name']}): " + ", ".join(f"{i['system_id']} {i['action']}" for i in w["items"])
                        for w in plan["waves"]],
            "retained": plan["retained"]}


@worker_task(task_definition_name="poc2_publish_plan")
def publish_plan(task) -> dict:
    inp = I(task)
    cfg, store = env(task)
    plan = store.plan(inp["planId"])
    review = inp.get("review") or {}
    evidence = []
    if inp.get("needsReview"):
        if not review.get("approved"):
            store.set_plan_status(plan["plan_id"], "BLOCKED")
            store.audit("PLAN_BLOCKED", review.get("by") or "architecture-review", subject=plan["plan_id"], workflow_id=wf_id(task),
                        details={"comment": review.get("comment")})
            return contract(cfg.id, "BLOCKED", "HIGH",
                            [f"Architecture review {review.get('decision', 'did not approve')} by {review.get('by')}: "
                             f"{review.get('comment') or 'no comment'}", "No migration will run without architecture approval."],
                            "REPLAN", planId=plan["plan_id"], plan=None)
        if review.get("edits"):
            assessments, min_waves, notes = apply_edits(store.assessments(), review["edits"])
            ctx = _ctx(cfg, store)
            facts = {sid: system_facts(s, ctx) for sid, s in ctx["systems"].items()}
            new = build_plan(cfg, assessments, ctx["systems"], facts, version=plan["version"] + 1, min_waves=min_waves)
            for a in assessments:
                if a.get("decided_by") == "HUMAN_EDIT":
                    store.save_assessment(a)
            store.set_plan_status(plan["plan_id"], "SUPERSEDED")
            new["comparison"] = plan.get("comparison")
            plan = new
            evidence += notes
        plan["architecture_review"] = {"status": "APPROVED", "by": review.get("by"), "comment": review.get("comment"),
                                       "approvalId": review.get("approvalId")}
        evidence.append(f"Architecture review approved by {review.get('by')}")
    plan["status"] = "PLAN_READY"
    store.save_plan(plan)
    store.audit("PLAN_PUBLISHED", review.get("by") or "poc2", subject=plan["plan_id"], workflow_id=wf_id(task))
    evidence += [f"Wave {w['wave_number']} ({w['name']}): {len(w['items'])} items, risk {w['risk_level']}" for w in plan["waves"]]
    evidence += [f"Retained: {r['system_id']} ({r['reason']})" for r in plan.get("retained", [])]
    return contract(cfg.id, "PLAN_READY", plan["risk_level"], evidence, "EXECUTE_PLAN", planId=plan["plan_id"],
                    plan={"plan_id": plan["plan_id"], "acquirer": cfg.acquirer, "acquired": cfg.target,
                          "risk_level": plan["risk_level"], "wave_count": len(plan["waves"])})
