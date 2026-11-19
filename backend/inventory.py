"""Inventory normalisation for POC 2: both banks' systems in one schema,
capability tagging (keywords first, LLM only for what keywords cannot tag),
dependency edges and the shared assessment context."""
from __future__ import annotations

from backend.config import MergerConfig


def keyword_tag(system: dict, cfg: MergerConfig) -> str | None:
    text = f"{system.get('name', '')} {system.get('vendor') or ''}".lower()
    for cap, d in cfg.inventory.capabilities.items():
        if any(k in text for k in d.keywords):
            return cap
    return None


def normalize(cfg: MergerConfig, inventories: dict[str, dict]) -> list[dict]:
    """inventories: {bank_id: adapter.inventory() output}. Adds side and capability_source."""
    out = []
    for bank_id, inv in inventories.items():
        side = "acquirer" if bank_id == cfg.acquirer else "acquired"
        for s in inv["systems"]:
            x = dict(s)
            x["side"] = side
            if x.get("capability"):
                x["capability_source"] = "inventory"
            else:
                tag = keyword_tag(x, cfg)
                x["capability"], x["capability_source"] = (tag, "keyword") if tag else (None, "untagged")
            x["missing_metadata"] = [f for f in cfg.inventory.required_metadata if not x.get(f)]
            out.append(x)
    return sorted(out, key=lambda s: (s["side"] != "acquirer", s["system_id"]))


def edges(systems: list[dict]) -> list[dict]:
    return [{"from": s["system_id"], "to": d["system_id"], "type": d["type"], "critical": d["critical"]}
            for s in systems for d in s.get("depends_on", [])]


def overlap_groups(systems: list[dict]) -> list[dict]:
    """One group per capability present in the acquired bank (plus one for
    untagged systems). Each group carries both banks' systems."""
    groups: dict[str, dict] = {}
    for s in systems:
        key = s.get("capability") or f"untagged:{s['system_id']}"
        if s["side"] == "acquired" or key in groups:
            g = groups.setdefault(key, {"capability": s.get("capability"), "group_id": key.replace(":", "_"),
                                        "acquired": [], "acquirer": []})
            g[s["side"]].append(s["system_id"])
    for s in systems:     # acquirer systems that overlap an acquired capability
        if s["side"] == "acquirer" and s.get("capability") in groups and s["system_id"] not in groups[s["capability"]]["acquirer"]:
            groups[s["capability"]]["acquirer"].append(s["system_id"])
    acquirer_only = [s["system_id"] for s in systems if s["side"] == "acquirer"
                     and not any(s["system_id"] in g["acquirer"] for g in groups.values())]
    if acquirer_only:
        groups["acquirer_only"] = {"capability": None, "group_id": "acquirer_only", "acquired": [], "acquirer": acquirer_only}
    return sorted(groups.values(), key=lambda g: g["group_id"])


def context(cfg: MergerConfig, systems: list[dict], edge_list: list[dict], store) -> dict:
    active = {e: store.active_mapping_fields(e) for e in cfg.mappings.get("entities", {})}
    return {"cfg": cfg, "systems": {s["system_id"]: s for s in systems}, "edges": edge_list, "active_mappings": active}


def comparison(systems: list[dict]) -> list[dict]:
    """Bank A vs Bank B per capability (for the report)."""
    caps = sorted({s.get("capability") or "untagged" for s in systems})
    rows = []
    for c in caps:
        a = [s for s in systems if (s.get("capability") or "untagged") == c and s["side"] == "acquirer"]
        b = [s for s in systems if (s.get("capability") or "untagged") == c and s["side"] == "acquired"]
        rows.append({"capability": c, "acquirer": [f"{s['system_id']} {s['name']}" for s in a],
                     "acquired": [f"{s['system_id']} {s['name']}" for s in b],
                     "overlap": bool(a and b)})
    return rows
