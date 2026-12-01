"""Bank APIs over real PostgreSQL: auth, pagination, validation, transaction
safety, idempotency, concurrency, safe rollback, routing, faults, adapter."""
import os
import threading

from fastapi.testclient import TestClient

from backend.adapters.bank_client import BankAPIError, client_for
from banks.service import create_app
from scripts.scenarios import row_counts

CUST = {"customer_id": "B-T1", "source_ref": "T1", "first_name": "Ann", "last_name": "Lee", "date_of_birth": "1990-01-31",
        "email": "a@x.org", "segment": "RETAIL", "kyc_status": "VERIFIED"}


def ingest(apps, records, key, entity="customers", batch="batch-1", mode="insert"):
    headers = {**apps["ka"], **({"Idempotency-Key": key} if key else {})}
    return apps["a"].post(f"/bank-a/migrate/{entity}", headers=headers,
                          json={"migration_batch_id": batch, "source_system": "bank_b", "mode": mode, "records": records})


def test_health_is_public_everything_else_needs_a_key(bank_apps, fresh_banks):
    assert bank_apps["a"].get("/bank-a/health").json()["database"] == "UP"
    r = bank_apps["b"].get("/bank-b/inventory")
    assert r.status_code == 401 and r.json() == {"error": "AUTH_INVALID", "message": "missing or invalid X-API-Key",
                                                 "retryable": False, "details": {}}
    assert bank_apps["b"].get("/bank-b/inventory", headers={"X-API-Key": "wrong"}).status_code == 401
    assert bank_apps["a"].post("/bank-a/admin/faults", headers=bank_apps["ka"], json={"kind": "unavailable", "target": "*"}).status_code == 403


def test_the_two_banks_have_different_contracts(bank_apps, fresh_banks):
    a = bank_apps["a"].get("/bank-a/inventory", headers=bank_apps["ka"]).json()
    b = bank_apps["b"].get("/bank-b/inventory", headers=bank_apps["kb"]).json()
    assert "applications" in a and a["applications"][0]["appId"].startswith("A-")
    assert "sys_catalog" in b and {"sys_cd", "fn_area", "tier", "core_ind"} <= set(b["sys_catalog"][0])
    client = bank_apps["b"].get("/bank-b/clients?limit=1", headers=bank_apps["kb"]).json()["rows"][0]
    assert set(client) == {"client_ref", "full_name", "dob", "email_addr", "cust_seg_cd", "kyc_flag"}
    assert client["dob"][2] == "/"                       # DD/MM/YYYY text in the legacy bank


def test_pagination_both_flavours(bank_apps, fresh_banks):
    seen, token = [], None
    while True:
        page = bank_apps["a"].get("/bank-a/accounts", headers=bank_apps["ka"],
                                  params={"page_size": 50, **({"page_token": token} if token else {})}).json()
        seen += [r["account_id"] for r in page["data"]]
        token = page["next_page_token"]
        if not token:
            break
    assert len(seen) == len(set(seen)) == 120 and seen == sorted(seen)
    p = bank_apps["b"].get("/bank-b/txn-journal", headers=bank_apps["kb"], params={"offset": 590, "limit": 50}).json()
    assert p["total"] == 600 and len(p["rows"]) == 10
    assert bank_apps["b"].get("/bank-b/clients", headers=bank_apps["kb"], params={"limit": 501}).status_code == 400


def test_format_error_rejects_the_whole_batch_atomically(bank_apps, fresh_banks):
    good = {**CUST, "customer_id": "B-T0", "source_ref": "T0"}
    r = ingest(bank_apps, [good, {**CUST, "date_of_birth": "31/01/1990"}], "k-format")
    assert r.status_code == 422 and r.json()["error"] == "FIELD_FORMAT" and r.json()["details"]["field"] == "date_of_birth"
    assert bank_apps["a"].get("/bank-a/customers", headers=bank_apps["ka"], params={"source_system": "bank_b"}).json()["data"] == []


def test_idempotency_replay_and_conflict(bank_apps, fresh_banks):
    r1 = ingest(bank_apps, [CUST], "k-1")
    r2 = ingest(bank_apps, [CUST], "k-1")
    assert r1.json()["written"] == 1 and r2.json()["written"] == 1 and r2.headers.get("Idempotent-Replay") == "true"
    assert ingest(bank_apps, [{**CUST, "first_name": "Other"}], "k-1").status_code == 409
    r3 = ingest(bank_apps, [CUST], "k-2")                 # new key, same record: no duplicate row
    assert r3.json()["written"] == 0 and r3.json()["duplicates"] == 1
    assert ingest(bank_apps, [CUST], None).status_code == 400


def test_concurrent_identical_requests_write_once(bank_apps, fresh_banks):
    results = []

    def go():
        c = TestClient(create_app("bank_a", "modern"))
        results.append(c.post("/bank-a/migrate/customers", headers={**bank_apps["ka"], "Idempotency-Key": "k-race"},
                              json={"migration_batch_id": "batch-race", "source_system": "bank_b", "records": [CUST]}).status_code)
    threads = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    rows = bank_apps["a"].get("/bank-a/customers", headers=bank_apps["ka"], params={"source_system": "bank_b"}).json()["data"]
    assert len(rows) == 1 and all(s in (200, 409) for s in results) and results.count(200) >= 1


def test_business_validation_is_per_record(bank_apps, fresh_banks):
    acct = {"account_id": "B-X1", "source_ref": "X1", "customer_id": "B-NOPE", "product_type": "CHECKING", "currency": "USD",
            "balance": "10.00", "status": "ACTIVE", "opened_on": "2020-01-01"}
    r = ingest(bank_apps, [acct, {**acct, "account_id": "B-X2", "currency": "XXX"}], "k-acct", entity="accounts").json()
    assert {x["reason"].split(":")[0] for x in r["rejected"]} == {"MISSING_PARENT", "INVALID_CODE"} and r["written"] == 0


def test_rollback_only_removes_tagged_rows_and_archives_them(bank_apps, cfg, fresh_banks):
    before = row_counts(cfg.bank("bank_a").database_url, "modern")
    ingest(bank_apps, [CUST], "k-rb", batch="wave-9")
    r = bank_apps["a"].post("/bank-a/migrate/rollback", headers={**bank_apps["ka"], "Idempotency-Key": "rb-1"},
                            json={"migration_batch_ids": ["wave-9"], "entities": ["customers"]}).json()
    assert r["removed"] == {"customers": 1} and r["archived"] == 1
    assert row_counts(cfg.bank("bank_a").database_url, "modern") == before          # native rows untouched
    # correct-mode can never touch a native (non-migrated) row
    native = bank_apps["a"].get("/bank-a/customers?page_size=1", headers=bank_apps["ka"]).json()["data"][0]
    r = ingest(bank_apps, [{**native, "email": "x@y"}], "k-native", mode="correct").json()
    assert r["corrected"] == 0 and r["rejected"][0]["reason"] == "NOT_MIGRATED_ROW"


def test_route_repoint_and_restore(bank_apps, fresh_banks):
    h = bank_apps["kb"]
    r = bank_apps["b"].put("/bank-b/integrations/INT-B-BILLPAY/route", headers=h, json={"endpoint": "https://a/gw", "updated_by": "t"}).json()
    assert r["activeEndpoint"] == "https://a/gw" and r["previousEndpoint"].startswith("https://billpay.bank-b")
    again = bank_apps["b"].put("/bank-b/integrations/INT-B-BILLPAY/route", headers=h, json={"endpoint": "https://a/gw", "updated_by": "t"}).json()
    assert again["routeVersion"] == r["routeVersion"]          # idempotent
    back = bank_apps["b"].post("/bank-b/integrations/INT-B-BILLPAY/route/restore", headers=h, json={"updated_by": "t"}).json()
    assert back["restored"] and back["activeEndpoint"] == r["previousEndpoint"]


def test_faults_credentials_and_logs(bank_apps, fresh_banks):
    adm, k = bank_apps["admin_a"], bank_apps["ka"]
    bank_apps["a"].post("/bank-a/admin/faults", headers=adm, json={"kind": "credential_expired", "target": "INT-B-BILLPAY"})
    body = {"integration_id": "INT-B-BILLPAY", "source_bank": "bank_b", "name": "bp", "protocol": "REST", "counterparty": "p", "endpoint": "e"}
    r = bank_apps["a"].post("/bank-a/integrations/onboard", headers={**k, "Idempotency-Key": "o1"}, json=body)
    assert r.status_code == 401 and r.json()["error"] == "CREDENTIAL_EXPIRED"
    bad = bank_apps["a"].post("/bank-a/integrations/INT-B-BILLPAY/credentials/rotate", headers={**k, "X-Client-Secret": "nope"})
    assert bad.status_code == 401
    ok = bank_apps["a"].post("/bank-a/integrations/INT-B-BILLPAY/credentials/rotate",
                             headers={**k, "X-Client-Secret": os.environ["INT_B_BILLPAY_CLIENT_SECRET"]})
    assert ok.json()["rotated"]
    assert bank_apps["a"].post("/bank-a/integrations/onboard", headers={**k, "Idempotency-Key": "o1"}, json=body).status_code == 200
    logs = bank_apps["a"].get("/bank-a/logs", headers=k, params={"integration_id": "INT-B-BILLPAY"}).json()["logs"]
    assert {"CREDENTIAL_EXPIRED", "CLIENT_SECRET_INVALID"} <= {x["errorCode"] for x in logs}
    bank_apps["a"].post("/bank-a/admin/faults", headers=adm, json={"kind": "unavailable", "target": "health", "remaining": 1})
    assert bank_apps["a"].get("/bank-a/health").status_code == 503 and bank_apps["a"].get("/bank-a/health").status_code == 200


def test_adapter_normalises_both_contracts_and_classifies_errors(cfg, fresh_banks):
    b = client_for(cfg, "bank_b").inventory(cfg.mappings["inventory_entity_codes"])
    core = next(s for s in b["systems"] if s["system_id"] == "B-CORE")
    assert core["criticality"] == "critical" and core["is_core"] and core["data_entities"] == ["customers", "accounts", "transactions"]
    assert core["technology"][0]["end_of_support"] == "2022-03-31"
    olb = next(s for s in b["systems"] if s["system_id"] == "B-OLB")
    assert olb["capability"] is None                     # the gap the keyword/LLM tagging step must fill
    a = client_for(cfg, "bank_a")
    a.add_fault("unavailable", "migrate", remaining=1)
    try:
        a.ingest("customers", [CUST], migration_batch_id="batch-z", source_system="bank_b", idempotency_key="z")
        raise AssertionError("expected an error")
    except BankAPIError as e:
        assert e.status == 503 and e.retryable
    try:
        a.ingest("customers", [{**CUST, "date_of_birth": "1/2/90"}], migration_batch_id="batch-y", source_system="bank_b", idempotency_key="y")
        raise AssertionError("expected an error")
    except BankAPIError as e:
        assert e.status == 422 and not e.retryable and e.code == "FIELD_FORMAT"
