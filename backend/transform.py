"""Field and code mapping from the acquired bank's records to the acquirer's
canonical records, driven entirely by config/mappings/<pair>.yaml.

A field mapping marked `activation: requires_approval` is only applied once
the control-plane registry says it is ACTIVE. Until then the raw source value
is passed through unchanged, which is exactly how a real cutover breaks
(Bank A rejects '14/03/1987' as a date) and what POC 5 then repairs.
"""
from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

CENT = Decimal("0.01")


class MappingIssue(dict):
    """A per-record problem that prevents migrating that record."""


def _split_name(full: str) -> tuple[str, str]:
    parts = (full or "").strip().split(" ", 1)
    return parts[0], parts[1] if len(parts) > 1 else ""


def _apply(transform: str, value: Any, params: dict, code_tables: dict, record: dict) -> tuple[Any, dict | None]:
    if transform == "copy":
        return value, None
    if transform == "strip":
        return value.strip() if isinstance(value, str) else value, None
    if transform == "lower_strip":
        return value.strip().lower() if isinstance(value, str) else value, None
    if transform == "split_name_first":
        return _split_name(value)[0], None
    if transform == "split_name_last":
        return _split_name(value)[1], None
    if transform == "template":
        return params["template"].format(value=value), None
    if transform == "cents_to_decimal":
        return str((Decimal(int(value)) / 100).quantize(CENT)), None
    if transform == "signed_cents":
        amount, indicator = value
        d = (Decimal(int(amount)) / 100).quantize(CENT)
        return str(-d if indicator == "D" else d), None
    if transform == "bps_to_rate":
        return str((Decimal(int(value)) / 10000).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)), None
    if transform == "date_format":
        try:
            return dt.datetime.strptime(str(value), params["from"]).date().isoformat(), None
        except ValueError:
            return None, {"type": "invalid_format", "value": value, "expected": params["from"]}
    if transform == "datetime_format":
        try:
            return dt.datetime.strptime(str(value), params["from"]).isoformat(), None
        except ValueError:
            return None, {"type": "invalid_format", "value": value, "expected": params["from"]}
    if transform == "code":
        table = code_tables[params["table"]]
        if value not in table:
            return None, {"type": "unmapped_code", "value": value, "table": params["table"]}
        return table[value], None
    raise ValueError(f"unknown transform {transform}")


def entity_config(mappings: dict, entity: str) -> dict:
    cfg = mappings["entities"][entity]
    if "alias_of" in cfg:
        base = dict(mappings["entities"][cfg["alias_of"]])
        base.update({k: v for k, v in cfg.items() if k != "alias_of"})
        base["base_entity"] = cfg["alias_of"]
        return base
    return {**cfg, "base_entity": entity}


def target_key(ecfg: dict, source_key_value: str) -> str:
    return ecfg["target_key_template"].format(key=source_key_value)


def transform_record(mappings: dict, entity: str, record: dict, active: set[str]) -> tuple[dict, list[dict]]:
    """Map one source record. `active` holds target field names whose
    requires_approval mapping has been approved. Returns (canonical, issues)."""
    ecfg = entity_config(mappings, entity)
    code_tables = mappings.get("code_tables", {})
    src_key = record[ecfg["source_key"]]
    out: dict[str, Any] = {ecfg["target_key"]: target_key(ecfg, src_key), "source_ref": src_key}
    issues: list[dict] = []
    for f in ecfg["fields"]:
        source = f["source"]
        raw = [record.get(s) for s in source] if isinstance(source, list) else record.get(source)
        if f.get("activation") == "requires_approval" and f["target"] not in active:
            out[f["target"]] = raw            # not approved yet: pass through untransformed
            continue
        if raw is None or raw == "":
            out[f["target"]] = None
            continue
        value, issue = _apply(f.get("transform", "copy"), raw, f.get("params", {}), code_tables, record)
        out[f["target"]] = value
        if issue:
            issues.append({**issue, "field": f["target"], "source_field": source, "record_key": src_key})
    return out, issues


def mapping_coverage(mappings: dict, entity: str, active: set[str]) -> dict:
    """Which required target fields have a usable mapping right now."""
    ecfg = entity_config(mappings, entity)
    required = [f for f in ecfg["fields"] if f.get("required")]
    unmapped = [f["target"] for f in required if f.get("activation") == "requires_approval" and f["target"] not in active]
    return {"required": len(required), "unmapped_required": unmapped,
            "coverage": 1.0 if not required else round(1 - len(unmapped) / len(required), 3)}


def gated_fields(mappings: dict) -> list[tuple[str, dict]]:
    """(entity, field-mapping) for every mapping that needs approval."""
    out = []
    for entity, cfg in mappings["entities"].items():
        for f in cfg.get("fields", []):
            if f.get("activation") == "requires_approval":
                out.append((entity, f))
    return out


# ---------------------------------------------------------------- comparison helpers

def as_decimal(v) -> Decimal | None:
    if v is None or v == "":
        return None
    return Decimal(str(v)).quantize(CENT) if "." in str(v) or str(v).lstrip("-").isdigit() else Decimal(str(v))


def normalize_value(v) -> str | None:
    """Canonical text form used for field comparison."""
    if v is None:
        return None
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    s = str(v).strip()
    try:     # 2026-09-01T08:00:00 vs 2026-09-01 08:00:00
        if len(s) >= 19 and s[4] == "-" and s[10] in "T ":
            return dt.datetime.fromisoformat(s.replace(" ", "T")).isoformat()
    except ValueError:
        pass
    return s
