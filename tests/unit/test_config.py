import copy

import pytest
from pydantic import ValidationError

from backend.config import MergerConfig, load_merger, load_raw, validate


@pytest.mark.parametrize("merger", ["mrg-042", "mrg-077"])
def test_shipped_configs_are_valid(merger):
    assert validate(merger) == []


def test_env_references_are_resolved_and_missing_ones_reported(monkeypatch):
    raw, missing = load_raw("mrg-042")
    assert raw["banks"]["bank_a"]["api_key"].startswith("test-")       # resolved from the environment
    assert raw["llm"]["provider"] == "none"
    monkeypatch.delenv("BANK_B_API_KEY")
    assert "environment variable BANK_B_API_KEY is not set" in validate("mrg-042")


def _raw():
    raw, _ = load_raw("mrg-042")
    return copy.deepcopy(raw)


@pytest.mark.parametrize("mutate, message", [
    (lambda r: r["assessment"]["risk_thresholds"].update(medium=80, high=60), "must be below"),
    (lambda r: r["approvals"]["groups"]["change-board"].update(escalate_to="nobody"), "unknown group"),
    (lambda r: r["merger"].update(target="bank_x"), "not under banks"),
    (lambda r: r["reconciliation"].update(entities=["accounts", "safes"]), "no mapping"),
    (lambda r: r.update(unexpected_key=1), "Extra inputs"),
    (lambda r: r["banks"]["bank_a"].update(schema_family="legacy"), "modern ingest API"),
])
def test_invalid_configs_are_rejected(mutate, message):
    raw = _raw()
    mutate(raw)
    with pytest.raises(ValidationError, match=message):
        MergerConfig.model_validate(raw)


def test_second_merger_differs_only_in_configuration():
    a, b = load_merger("mrg-042"), load_merger("mrg-077")
    assert (a.acquirer, a.target) == ("bank_a", "bank_b") and (b.acquirer, b.target) == ("bank_c", "bank_d")
    assert a.migration.wave_size == 4 and b.migration.wave_size == 3
    assert a.rules == b.rules                                   # same rules file
    dob = lambda c: next(f for f in c.mappings["entities"]["customers"]["fields"] if f["target"] == "date_of_birth")  # noqa: E731
    assert dob(a)["params"]["from"] == "%d/%m/%Y" and dob(b)["params"]["from"] == "%m/%d/%Y"
