from backend.rules import (classify_discrepancy, classify_error, evaluate, evaluate_assessment_rules, governance_evaluate,
                           match_playbook, max_risk, risk_score)


def facts(**over):
    base = dict(system_id="X", side="acquired", name="x", type="application", capability="loan_origination", capability_known=True,
                capability_inferred=False, capability_source="inventory", criticality="high", is_core=False, stateless=False,
                has_equivalent=True, equivalent_ids=["A-X"], equivalent_names=["A x"], interfaces=["REST"],
                equivalent_interfaces=["REST"], interface_compatible=True, database_platform_change=False,
                end_of_support_components=[], data_entities=[], has_data=False, record_count=0, dependencies=[],
                dependency_count=0, dependents_count=0, core_linked=False, unresolved_dependencies=[], regulatory_tags=[],
                regulatory_hold=False, unmapped_required_fields=[], mapping_coverage=1.0, missing_metadata=[])
    base.update(over)
    return base


def test_condition_operators():
    f = {"a": 3, "b": [], "c": "x"}
    assert evaluate({"all": [{"fact": "a", "gte": 3}, {"fact": "b", "empty": True}, {"fact": "c", "in": ["x", "y"]}]}, f)
    assert not evaluate({"any": [{"fact": "a", "lt": 3}, {"not": {"fact": "c", "eq": "x"}}]}, f)


def test_acquirer_core_is_kept_by_mandatory_rule(cfg):
    out = evaluate_assessment_rules(cfg.rules["assessment_rules"], facts(side="acquirer", is_core=True))
    assert out["decision"] == "KEEP" and out["mandatory"] and out["mandatory_rule_id"] == "R-001"
    assert "R-001" in out["fired"][0]["explanation"] and "is_core=true" in out["fired"][0]["explanation"]


def test_acquired_core_migrates_but_never_automatically(cfg):
    out = evaluate_assessment_rules(cfg.rules["assessment_rules"], facts(is_core=True, criticality="critical"))
    assert out["decision"] == "MIGRATE" and out["mandatory"] and "architecture-review" in out["required_approvals"]
    assert out["risk_floor"] == "HIGH"


def test_regulatory_hold_beats_everything(cfg):
    out = evaluate_assessment_rules(cfg.rules["assessment_rules"], facts(regulatory_hold=True, stateless=True))
    assert out["decision"] == "KEEP" and out["mandatory_rule_id"] == "R-010" and "compliance" in out["required_approvals"]


def test_unresolved_dependency_blocks_auto_migration_and_unmapped_fields_need_governance(cfg):
    out = evaluate_assessment_rules(cfg.rules["assessment_rules"], facts(
        unresolved_dependencies=[{"system_id": "Z", "why": "?"}], unmapped_required_fields=["customers.date_of_birth"]))
    assert out["block_auto_migration"] and out["decision"] is None and not out["conclusive"]
    assert {"architecture-review", "data-governance"} <= set(out["required_approvals"]) and "MAPPING_REVIEW" in out["flags"]


def test_llm_inferred_capability_is_provisional(cfg):
    out = evaluate_assessment_rules(cfg.rules["assessment_rules"], facts(capability_inferred=True, capability_source="llm"))
    assert "R-016" in [f["rule_id"] for f in out["fired"]] and "architecture-review" in out["required_approvals"]


def test_stateless_equivalent_is_replaced_by_rule(cfg):
    out = evaluate_assessment_rules(cfg.rules["assessment_rules"], facts(capability="identity", stateless=True, type="platform"))
    assert out["decision"] == "REPLACE" and out["conclusive"] and not out["mandatory"]


def test_risk_score_is_traceable(cfg):
    r = risk_score(facts(criticality="critical", core_linked=True, dependency_count=2, interface_compatible=False,
                         unresolved_dependencies=[{"system_id": "Z"}]), cfg)
    assert r["breakdown"] == {"criticality": 30, "core_linked": 15, "dependencies": 8, "interface_mismatch": 10,
                              "unresolved_dependency": 25}
    assert r["score"] == 88 and r["level"] == "HIGH"
    assert risk_score(facts(criticality="low"), cfg)["level"] == "LOW"


def test_error_classification(cfg):
    assert classify_error(cfg.rules, {"errorCode": "CREDENTIAL_EXPIRED", "httpStatus": 401})["action"] == "REFRESH_CREDENTIAL"
    assert classify_error(cfg.rules, {"errorCode": "FIELD_FORMAT", "httpStatus": 422})["error_class"] == "MAPPING"
    assert classify_error(cfg.rules, {"errorCode": "ANYTHING", "httpStatus": 503})["error_class"] == "TRANSIENT"
    assert classify_error(cfg.rules, {"errorCode": "ENDPOINT_NOT_FOUND"})["action"] == "REPOINT_ENDPOINT"
    assert classify_error(cfg.rules, {"errorCode": "DISK_FULL", "httpStatus": None}) is None


def test_discrepancy_classification(cfg):
    ac = cfg.reconciliation.auto_correctable_fields
    assert classify_discrepancy(cfg.rules, {"discrepancy_type": "MISSING_IN_TARGET", "source_issue": "unmapped_code"}, ac)["resolution"] == "EXCEPTION"
    assert classify_discrepancy(cfg.rules, {"discrepancy_type": "MISSING_IN_TARGET"}, ac)["classification"] == "SYNC_GAP"
    assert classify_discrepancy(cfg.rules, {"discrepancy_type": "FIELD_MISMATCH", "field": "email"}, ac)["resolution"] == "AUTO_FIX"
    assert classify_discrepancy(cfg.rules, {"discrepancy_type": "FIELD_MISMATCH", "field": "last_name"}, ac) is None
    assert classify_discrepancy(cfg.rules, {"discrepancy_type": "AMOUNT_MISMATCH", "field": "balance"}, ac)["resolution"] == "EXCEPTION"


def test_playbooks(cfg):
    assert match_playbook(cfg.rules, "MERGER_ASSESSMENT")["playbook"] == "MERGER_MIGRATION"
    assert match_playbook(cfg.rules, "INTEGRATION_FAILURE")["playbook"] == "SELF_HEAL"
    assert match_playbook(cfg.rules, "SOMETHING_NEW") is None


def _plan(risk="LOW", items=None, review=None):
    return {"risk_level": risk, "architecture_review": review,
            "waves": [{"wave_number": 1, "items": items or [{"system_id": "x", "risk_level": risk, "action": "MIGRATE"}]}]}


def test_governance_verdicts(cfg):
    assert governance_evaluate(_plan("LOW"), cfg)["verdict"] == "AUTO"
    v = governance_evaluate(_plan("HIGH"), cfg)
    assert v["verdict"] == "APPROVE" and v["groups"] == ["program-owner"]
    high = [{"system_id": f"s{i}", "risk_level": "HIGH", "action": "MIGRATE"} for i in range(4)]
    assert governance_evaluate(_plan("HIGH", high), cfg)["verdict"] == "REJECT"
    bad = [{"system_id": "c", "risk_level": "LOW", "action": "REPLACE", "mandatory_decision": "KEEP", "mandatory_rule_id": "R-010"}]
    assert any(f.startswith("G-004") for f in governance_evaluate(_plan("LOW", bad), cfg)["findings"])
    arch = [{"system_id": "c", "risk_level": "LOW", "action": "MIGRATE", "required_approvals": ["architecture-review"]}]
    assert governance_evaluate(_plan("LOW", arch), cfg)["verdict"] == "REJECT"
    assert governance_evaluate(_plan("LOW", arch, {"status": "APPROVED", "by": "alice"}), cfg)["verdict"] == "AUTO"


def test_max_risk():
    assert max_risk("LOW", "HIGH", "MEDIUM") == "HIGH" and max_risk() == "LOW"
