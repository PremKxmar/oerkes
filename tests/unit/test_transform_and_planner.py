import pytest

from backend.planner import apply_edits, build_plan
from backend.transform import mapping_coverage, normalize_value, transform_record

CLIENT = {"client_ref": "BC00001", "full_name": "Avery Moreau", "dob": "13/11/1996", "email_addr": "  AVERY@EXAMPLE.COM ",
          "cust_seg_cd": "R", "kyc_flag": "Y"}
TXN = {"jrnl_id": "BJ1", "acct_no": "BA1", "txn_ts": "20260901080000", "amt_cents": 12345, "dr_cr_ind": "D", "ccy_cd": "USD",
       "chan_cd": "BPY", "narrative": " Payment "}


def test_customer_mapping_with_and_without_the_gated_date_mapping(cfg):
    rec, issues = transform_record(cfg.mappings, "customers", CLIENT, active=set())
    assert rec["date_of_birth"] == "13/11/1996"          # not approved: raw value passes through (the target rejects it)
    assert rec["customer_id"] == "B-BC00001" and rec["source_ref"] == "BC00001"
    assert (rec["first_name"], rec["last_name"], rec["email"], rec["segment"], rec["kyc_status"]) == \
        ("Avery", "Moreau", "avery@example.com", "RETAIL", "VERIFIED")
    rec, _ = transform_record(cfg.mappings, "customers", CLIENT, active={"date_of_birth"})
    assert rec["date_of_birth"] == "1996-11-13" and not issues


def test_transaction_amount_sign_and_codes(cfg):
    rec, issues = transform_record(cfg.mappings, "transactions", TXN, set())
    assert rec["amount"] == "-123.45" and rec["txn_type"] == "DEBIT" and rec["channel"] == "BILL_PAY"
    assert rec["posted_at"] == "2026-09-01T08:00:00" and rec["description"] == "Payment" and not issues


def test_unmapped_code_is_reported_not_guessed(cfg):
    rec, issues = transform_record(cfg.mappings, "transactions", {**TXN, "chan_cd": "XXX"}, set())
    assert rec["channel"] is None and issues[0]["type"] == "unmapped_code" and issues[0]["field"] == "channel"


def test_mapping_coverage(cfg):
    assert mapping_coverage(cfg.mappings, "customers", set())["unmapped_required"] == ["date_of_birth"]
    assert mapping_coverage(cfg.mappings, "customers", {"date_of_birth"})["coverage"] == 1.0
    assert normalize_value("2026-09-01 08:00:00") == normalize_value("2026-09-01T08:00:00")


def sysd(sid, deps=(), **kw):
    return {"system_id": sid, "name": sid, "side": "acquired", "bank_id": "bank_b", "type": kw.get("type", "application"),
            "data_entities": kw.get("data", []), "is_core": kw.get("core", False), "integrations": [],
            "depends_on": [{"system_id": d, "type": t, "critical": True} for d, t in deps]}


def a(sid, rec="MIGRATE", risk="LOW", hint=None, **kw):
    return {"system_id": sid, "recommendation": rec, "risk_level": risk, "sequence_hint": hint, "confidence": kw.get("conf", 0.9),
            "required_approvals": kw.get("appr", []), "decided_by": "AGENT_HEURISTIC", "counterpart_ids": [],
            "mandatory_rule_id": kw.get("mand"), "reasoning": ["r"]}


def test_dependency_ordering_and_wave_size(cfg):
    systems = {s["system_id"]: s for s in [
        sysd("CORE", core=True, data=["customers"]), sysd("LOS", [("CORE", "data_reference")], data=["loans"]),
        sysd("PAY", [("CORE", "data_feed")], type="integration"), sysd("P1"), sysd("P2"), sysd("P3"), sysd("P4"), sysd("P5"),
        sysd("KEPT")]}
    ass = [a("CORE", hint="CORE_DATA", risk="HIGH"), a("LOS", hint="CORE_LINKED"), a("PAY", hint="INTEGRATION"),
           *[a(f"P{i}", "REPLACE", hint="FOUNDATION") for i in range(1, 6)], a("KEPT", "KEEP")]
    plan = build_plan(cfg, ass, systems, {k: {} for k in systems})
    wave = {i["system_id"]: w["wave_number"] for w in plan["waves"] for i in w["items"]}
    assert all(len(w["items"]) <= cfg.migration.wave_size for w in plan["waves"])
    assert wave["LOS"] > wave["CORE"]                       # data_reference: strictly later
    assert wave["PAY"] >= wave["CORE"]                      # data_feed: same wave or later
    assert wave["P1"] == 1 and "KEPT" not in wave and plan["retained"][0]["system_id"] == "KEPT"
    assert plan["risk_level"] == "HIGH"
    core_wave = next(w for w in plan["waves"] if w["wave_number"] == wave["CORE"])
    assert core_wave["reconcile_entities"] == ["customers"] and "change-board" in core_wave["required_approvals"]


def test_cycle_is_reported(cfg):
    systems = {"X": sysd("X", [("Y", "api_call")]), "Y": sysd("Y", [("X", "api_call")])}
    with pytest.raises(ValueError, match="cycle"):
        build_plan(cfg, [a("X"), a("Y")], systems, {"X": {}, "Y": {}})


def test_edits_cannot_override_mandatory_rules():
    out, min_waves, notes = apply_edits([a("CORE", mand="R-011"), a("ACH")],
                                        [{"system_id": "CORE", "action": "KEEP"}, {"system_id": "ACH", "action": "KEEP"},
                                         {"system_id": "ACH", "min_wave": 3}, {"system_id": "NOPE", "action": "KEEP"}])
    by = {x["system_id"]: x for x in out}
    assert by["CORE"]["recommendation"] == "MIGRATE" and by["ACH"]["recommendation"] == "KEEP"
    assert min_waves == {"ACH": 3} and any("refused" in n for n in notes) and any("unknown" in n for n in notes)
