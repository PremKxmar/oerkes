"""Dependency-aware migration planning.

Input: final assessments (rule + agent), the normalised inventory and the
dependency graph. Output: a plan of waves built from the actual inventory and
the merger YAML (wave size, approvals), not from fixed wave assignments.

Placement rules, in order:
 1. Only acquired-bank systems recommended MIGRATE or REPLACE become items.
    KEEP systems are listed as retained, with the reason.
 2. Each item gets a base stage from its sequencing class:
      FOUNDATION 0   stateless platform replaced by the acquirer's equivalent
      CORE_DATA 1    the acquired core's data
      INTEGRATION 1  payment / partner integrations
      BUSINESS_APP 2 applications without a core link
      CORE_LINKED 3  systems that reference core data and need architecture approval
 3. Dependencies between items: a `data_reference` dependency must be in an
    earlier wave (rows need their parents); any other dependency may share the
    wave but never be later.
 4. Waves hold at most migration.wave_size items; overflow moves to the next
    wave, which can push dependants further out (processed in topological order).
"""
from __future__ import annotations

from collections import defaultdict

from backend.config import MergerConfig
from backend.rules import max_risk

STAGE = {"FOUNDATION": 0, "CORE_DATA": 1, "INTEGRATION": 1, "BUSINESS_APP": 2, "CORE_LINKED": 3}
STAGE_NAMES = {0: "Foundation platforms", 1: "Core data and integrations", 2: "Business applications",
               3: "Core-linked systems (architecture approval)"}
RISK_ORDER = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}


def item_kind(system: dict, action: str) -> str:
    if action == "MIGRATE" and system.get("data_entities"):
        return "DATA"
    if system.get("type") == "integration":
        return "INTEGRATION"
    return "PLATFORM"


def sequence_class(system: dict, assessment: dict, facts: dict) -> str:
    hint = assessment.get("sequence_hint")
    if hint in STAGE:
        return hint
    kind = item_kind(system, assessment["recommendation"])
    if facts.get("stateless") and assessment["recommendation"] == "REPLACE":
        return "FOUNDATION"
    if system.get("is_core"):
        return "CORE_DATA"
    if kind == "INTEGRATION":
        return "INTEGRATION"
    if facts.get("core_linked") and any(d["type"] == "data_reference" for d in facts.get("dependencies", [])):
        return "CORE_LINKED"
    return "BUSINESS_APP"


def _topo(ids: list[str], deps: dict[str, list[str]], priority) -> list[str]:
    indeg = {i: 0 for i in ids}
    children = defaultdict(list)
    for i in ids:
        for d in deps[i]:
            indeg[i] += 1
            children[d].append(i)
    ready = sorted([i for i in ids if indeg[i] == 0], key=priority)
    order = []
    while ready:
        n = ready.pop(0)
        order.append(n)
        for c in children[n]:
            indeg[c] -= 1
            if indeg[c] == 0:
                ready.append(c)
        ready.sort(key=priority)
    if len(order) != len(ids):
        cyclic = sorted(set(ids) - set(order))
        raise ValueError(f"dependency cycle between {cyclic}; break it in the inventory or with an architecture edit")
    return order


def build_plan(cfg: MergerConfig, assessments: list[dict], systems: dict[str, dict], facts_by_id: dict[str, dict],
               *, version: int = 1, min_waves: dict[str, int] | None = None) -> dict:
    min_waves = min_waves or {}
    acquired = {a["system_id"]: a for a in assessments if systems[a["system_id"]]["side"] == "acquired"}
    movers = {sid: a for sid, a in acquired.items() if a["recommendation"] in ("MIGRATE", "REPLACE")}
    retained = [{"system_id": sid, "name": systems[sid]["name"], "reason": (a.get("reasoning") or ["retained"])[0],
                 "risk_level": a["risk_level"], "decided_by": a["decided_by"]}
                for sid, a in sorted(acquired.items()) if a["recommendation"] == "KEEP"]

    hard: dict[str, list[str]] = {}      # must be in an earlier wave
    soft: dict[str, list[str]] = {}      # same wave or earlier
    for sid in movers:
        deps = [d for d in systems[sid].get("depends_on", []) if d["system_id"] in movers]
        hard[sid] = [d["system_id"] for d in deps if d["type"] == "data_reference"]
        soft[sid] = [d["system_id"] for d in deps if d["type"] != "data_reference"]

    stage = {sid: STAGE[sequence_class(systems[sid], a, facts_by_id[sid])] for sid, a in movers.items()}
    priority = lambda sid: (stage[sid], RISK_ORDER[movers[sid]["risk_level"]], sid)  # noqa: E731
    order = _topo(list(movers), {s: hard[s] + soft[s] for s in movers}, priority)

    size = cfg.migration.wave_size
    wave_of: dict[str, int] = {}
    load: dict[int, int] = defaultdict(int)
    for sid in order:
        w = max([stage[sid], min_waves.get(sid, 0) - 1]
                + [wave_of[d] + 1 for d in hard[sid]] + [wave_of[d] for d in soft[sid]])
        while load[w] >= size:
            w += 1
        wave_of[sid] = w
        load[w] += 1

    used = sorted(set(wave_of.values()))
    renumber = {old: n for n, old in enumerate(used, start=1)}
    waves = []
    for old in used:
        n = renumber[old]
        members = sorted([s for s in movers if wave_of[s] == old], key=priority)
        items = []
        for sid in members:
            a, sys_ = movers[sid], systems[sid]
            kind = item_kind(sys_, a["recommendation"])
            order_entities = cfg.mappings.get("entity_order", [])
            entities = [e for e in order_entities if e in sys_.get("data_entities", [])] if kind == "DATA" else []
            counterpart = (a.get("counterpart_ids") or [None])[0]
            target_endpoint = None
            if counterpart and counterpart in systems:
                target_endpoint = next((i.get("endpoint") for i in systems[counterpart].get("integrations", [])), None)
            items.append({
                "item_id": f"{cfg.id}-v{version}-{sid}",
                "system_id": sid, "name": sys_["name"], "target_system_id": counterpart, "action": a["recommendation"],
                "item_kind": kind, "entities": entities,
                "integrations": [{**i, "target_endpoint": target_endpoint} for i in sys_.get("integrations", [])],
                "depends_on": [{"system_id": d, "strict": d in hard[sid]} for d in hard[sid] + soft[sid]],
                "risk_level": a["risk_level"], "risk_score": a.get("risk_score"), "confidence": a.get("confidence"),
                "required_approvals": a.get("required_approvals", []), "decided_by": a.get("decided_by"),
                "mandatory_decision": a["recommendation"] if a.get("mandatory_rule_id") else None,
                "mandatory_rule_id": a.get("mandatory_rule_id"),
                "sequence_class": [k for k, v in STAGE.items() if v == stage[sid]][0],
            })
        entities = sorted({e for i in items for e in i["entities"]}, key=lambda e: cfg.reconciliation.entities.index(e)
                          if e in cfg.reconciliation.entities else 99)
        if "accounts" in entities and "balances" in cfg.reconciliation.entities:
            entities.insert(entities.index("accounts") + 1, "balances")
        entities = [e for e in entities if e in cfg.reconciliation.entities]
        stages = sorted({stage[s] for s in members})
        waves.append({
            "wave_id": f"{cfg.id}-v{version}-w{n}", "wave_number": n,
            "name": " + ".join(STAGE_NAMES[s] for s in stages),
            "risk_level": max_risk(*[i["risk_level"] for i in items]),
            "reconcile_entities": entities,
            "required_approvals": sorted({g for i in items for g in i["required_approvals"]} | {"change-board"}),
            "items": items,
        })
    for sid, w in wave_of.items():
        movers[sid]["recommended_wave"] = renumber[w]

    review_items = []
    for sid, a in sorted(movers.items()):
        reasons = []
        if "architecture-review" in a.get("required_approvals", []):
            reasons.append("rule or agent requires architecture review")
        if a.get("confidence", 1) < cfg.assessment.review_below_confidence:
            reasons.append(f"agent confidence {a['confidence']:.2f} below {cfg.assessment.review_below_confidence}")
        if reasons:
            review_items.append({"system_id": sid, "action": a["recommendation"], "risk_level": a["risk_level"],
                                 "wave": movers[sid]["recommended_wave"], "reasons": reasons})
    for a in acquired.values():   # KEEP decisions an architect must still confirm
        if a["recommendation"] == "KEEP" and "architecture-review" in a.get("required_approvals", []):
            review_items.append({"system_id": a["system_id"], "action": "KEEP", "risk_level": a["risk_level"], "wave": None,
                                 "reasons": ["retained pending architecture review"]})

    return {
        "plan_id": f"{cfg.id}-plan-v{version}", "merger_id": cfg.id, "version": version, "status": "DRAFT",
        "acquirer": cfg.acquirer, "acquired": cfg.target,
        "risk_level": max_risk(*[w["risk_level"] for w in waves]) if waves else "LOW",
        "waves": waves, "retained": retained, "review_items": review_items,
        "wave_size": size, "strategy": cfg.migration.strategy,
        "effort_days": sum(cfg.assessment.effort_days.get(i["item_kind"], 0) for w in waves for i in w["items"]),
    }


def apply_edits(assessments: list[dict], edits: list[dict]) -> tuple[list[dict], dict[str, int], list[str]]:
    """Architecture review edit-and-approve. Supported edits:
       {"system_id": X, "action": KEEP|MIGRATE|REPLACE}   change the recommendation
       {"system_id": X, "min_wave": n}                    do not schedule before wave n
    Edits that contradict a mandatory rule are refused (and reported)."""
    by_id = {a["system_id"]: dict(a) for a in assessments}
    min_waves: dict[str, int] = {}
    notes = []
    for e in edits or []:
        sid = e.get("system_id")
        if sid not in by_id:
            notes.append(f"edit ignored: unknown system {sid}")
            continue
        a = by_id[sid]
        if "action" in e:
            if a.get("mandatory_rule_id") and e["action"] != a["recommendation"]:
                notes.append(f"edit refused: {sid} {a['recommendation']} is mandatory under {a['mandatory_rule_id']}")
            elif e["action"] in ("KEEP", "MIGRATE", "REPLACE"):
                notes.append(f"edit applied: {sid} {a['recommendation']} -> {e['action']}")
                a["recommendation"] = e["action"]
                a["decided_by"] = "HUMAN_EDIT"
                a["reasoning"] = [f"Architecture review changed the recommendation to {e['action']}"] + list(a.get("reasoning", []))
        if "min_wave" in e:
            min_waves[sid] = int(e["min_wave"])
            notes.append(f"edit applied: {sid} not before wave {e['min_wave']}")
    return list(by_id.values()), min_waves, notes
