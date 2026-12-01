"""Deterministic synthetic data for the mock banks. No real customer data.

Four profiles:
  bank_a  modern schema, acquirer in mrg-042
  bank_b  legacy schema, acquired in mrg-042 (DD/MM/YYYY dates, CHK/SAV/MMA codes)
  bank_c  modern schema, acquirer in mrg-077
  bank_d  legacy schema, acquired in mrg-077 (MM/DD/YYYY dates, DDA/SAV/CD codes)

Inventories carry deliberate gaps a real estate has: a system with no
capability tag (B-OLB), a system nobody catalogued properly (B-FEDLINE),
end-of-support databases, protocol mismatches (SFTP vs REST, SOAP vs REST),
a system under regulatory hold, and dependencies on the core.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import random
from decimal import Decimal

from sqlalchemy import delete, insert

from backend.db import engine_for, session_scope
from banks import models as m

FIRST = ["Avery", "Jordan", "Riley", "Morgan", "Casey", "Quinn", "Rowan", "Sasha", "Elliot", "Harper", "Kai", "Noor",
         "Imani", "Mateo", "Priya", "Lena", "Omar", "Tariq", "Yuki", "Zara", "Diego", "Ines", "Farah", "Hugo"]
LAST = ["Okafor", "Lindqvist", "Moreau", "Tanaka", "Haddad", "Novak", "Castillo", "Mbeki", "Reyes", "Kowalski",
        "Fischer", "Nakamura", "Osei", "Varga", "Duarte", "Iyer", "Brennan", "Sato", "Abara", "Klein"]


def _app(app_id, name, capability, app_type, criticality, interfaces, *, vendor="Synthetic", version="1.0", is_core=False,
         owner="IT", hosting="Data centre", data=(), reg=(), hold=False):
    return dict(app_id=app_id, name=name, capability=capability, app_type=app_type, vendor=vendor, product_version=version,
                criticality=criticality, is_core=is_core, owner=owner, hosting=hosting, interfaces=list(interfaces),
                data_entities=list(data), regulatory_tags=list(reg), regulatory_hold=hold)


def _tech(system_id, app_id, layer, product, version, eos=None):
    return dict(system_id=system_id, app_id=app_id, layer=layer, product=product, version=version,
                end_of_support=dt.date.fromisoformat(eos) if eos else None)


def _int(integration_id, app_id, name, protocol, counterparty, endpoint, auth="api_key", fmt="JSON", direction="both"):
    return dict(integration_id=integration_id, app_id=app_id, name=name, protocol=protocol, direction=direction,
                counterparty=counterparty, auth_type=auth, data_format=fmt, _endpoint=endpoint)


def _dep(app_id, on, kind, critical=True):
    return dict(app_id=app_id, depends_on_app_id=on, dependency_type=kind, is_critical=critical)


# ------------------------------------------------------------------ inventories

INVENTORY = {
    "bank_a": {
        "profile": dict(legal_name="Bank A (synthetic acquirer)", core_platform="Atlas Core Banking 12 on PostgreSQL 16"),
        "apps": [
            _app("A-CORE", "Atlas Core Banking 12", "core_banking", "application", "critical", ["REST", "MQ"], vendor="Synthetic CoreWorks",
                 version="12.4", is_core=True, owner="Core Platform", hosting="Cloud (Kubernetes)",
                 data=["customers", "accounts", "transactions"], reg=["SOX", "GLBA"]),
            _app("A-LOS", "Loan origination system v7", "loan_origination", "application", "high", ["REST"], version="7.2",
                 owner="Lending Tech", hosting="Cloud (Kubernetes)", data=["loans"]),
            _app("A-OLB", "Digital banking portal", "online_banking", "application", "high", ["REST", "OIDC", "SAML"], version="5.0",
                 owner="Digital", hosting="Cloud (Kubernetes)"),
            _app("A-BILLPAY", "Bill-pay API gateway", "bill_pay", "integration", "high", ["REST"], version="2.3", owner="Payments"),
            _app("A-CARD", "Card processing API", "card_processing", "integration", "high", ["ISO8583", "REST"], version="4.1", owner="Payments"),
            _app("A-ACH", "ACH payments API", "ach_payments", "integration", "high", ["REST"], version="3.0", owner="Payments"),
            _app("A-AML", "Sanctions and AML screening", "aml_compliance", "application", "high", ["REST"], owner="Compliance Tech",
                 reg=["BSA", "OFAC"]),
            _app("A-IDP", "Cloud directory (SSO)", "identity", "platform", "high", ["OIDC", "SAML", "LDAP"], owner="Security"),
            _app("A-SDWAN", "SD-WAN branch network", "network", "platform", "medium", ["IPSEC"], owner="Network"),
            _app("A-PKI", "Certificate manager", "certificates", "platform", "medium", ["TLS", "ACME"], owner="Security"),
            _app("A-OBS", "Logging and monitoring stack", "monitoring", "platform", "medium", ["SYSLOG", "OTLP"], owner="SRE"),
            _app("A-K8S", "Cloud hosting (Kubernetes)", "hosting", "platform", "high", ["CONTAINER", "VMDK"], owner="SRE"),
        ],
        "tech": [
            _tech("A-T-CORE-DB", "A-CORE", "database", "PostgreSQL", "16"),
            _tech("A-T-CORE-RT", "A-CORE", "runtime", "Java", "21"),
            _tech("A-T-CORE-MQ", "A-CORE", "middleware", "Kafka", "3.7"),
            _tech("A-T-LOS-DB", "A-LOS", "database", "PostgreSQL", "16"),
            _tech("A-T-OLB-RT", "A-OLB", "runtime", "Node.js", "22"),
        ],
        "integrations": [
            _int("INT-A-CORE", "A-CORE", "Core posting bus", "MQ", "internal", "mq://core.bank-a.example/QM1"),
            _int("INT-A-LOS", "A-LOS", "Loan origination API", "REST", "internal", "https://api.bank-a.example/los/v7"),
            _int("INT-A-OLB", "A-OLB", "Digital banking front door", "REST", "customers", "https://online.bank-a.example"),
            _int("INT-A-BILLPAY", "A-BILLPAY", "Bill-pay gateway", "REST", "PayCo (synthetic)", "https://api.bank-a.example/billpay/v2"),
            _int("INT-A-CARD", "A-CARD", "Card processor", "ISO8583", "CardNet (synthetic)", "tcp://cards.bank-a.example:7001"),
            _int("INT-A-ACH", "A-ACH", "ACH API", "REST", "ACH operator (synthetic)", "https://api.bank-a.example/ach/v3"),
            _int("INT-A-IDP", "A-IDP", "Directory", "LDAP", "internal", "ldaps://idp.bank-a.example"),
            _int("INT-A-SDWAN", "A-SDWAN", "Branch network", "IPSEC", "internal", "ipsec://sdwan.bank-a.example"),
            _int("INT-A-PKI", "A-PKI", "Certificate issuance", "ACME", "internal", "https://pki.bank-a.example/acme"),
            _int("INT-A-OBS", "A-OBS", "Log intake", "SYSLOG", "internal", "syslog://logs.bank-a.example:6514"),
            _int("INT-A-K8S", "A-K8S", "Workload import", "VMDK", "internal", "https://k8s.bank-a.example/import"),
        ],
        "deps": [
            _dep("A-LOS", "A-CORE", "data_reference"),
            _dep("A-OLB", "A-CORE", "api_call"),
            _dep("A-OLB", "A-IDP", "auth"),
            _dep("A-BILLPAY", "A-CORE", "data_feed"),
            _dep("A-CARD", "A-CORE", "data_feed"),
            _dep("A-ACH", "A-CORE", "data_feed"),
        ],
    },
    "bank_b": {
        "profile": dict(legal_name="Bank B (synthetic acquired bank)", core_platform="LegacyCore 8.2 on Oracle 12c"),
        "apps": [
            _app("B-CORE", "LegacyCore Deposit System 8.2", "core_banking", "application", "critical", ["MQ", "SOAP"],
                 vendor="Synthetic LegacySys", version="8.2", is_core=True, owner="Core Operations", hosting="On-prem data centre",
                 data=["CLIENT", "DEPACCT", "TXN"], reg=["SOX", "GLBA"]),
            _app("B-LOS", "LoanStar Origination 4.1", "loan_origination", "application", "high", ["SOAP"], version="4.1",
                 owner="Lending", hosting="On-prem data centre", data=["LOAN"]),
            # Capability tag missing in the source inventory on purpose (tagged by keyword).
            _app("B-OLB", "Online banking portal (B)", None, "application", "high", ["REST", "SAML"], version="3.4",
                 owner="Digital", hosting="VMware cluster"),
            _app("B-BILLPAY", "Bill-pay partner link", "bill_pay", "integration", "high", ["REST"], owner="Payments"),
            _app("B-CARD", "Card processor link", "card_processing", "integration", "high", ["ISO8583"], owner="Payments"),
            _app("B-ACH", "Nightly ACH file drop (SFTP)", "ach_payments", "integration", "high", ["SFTP"], owner="Payments"),
            _app("B-WIRE", "Wire transfer desk", "wire_transfers", "application", "high", ["SOAP"], owner="Treasury Ops"),
            # Nobody catalogued this one properly: no capability, owner or hosting.
            _app("B-FEDLINE", "FedLine Advantage terminal", None, "platform", "high", ["PROPRIETARY"], owner=None, hosting=None),
            _app("B-AML", "Sanctions screening (B)", "aml_compliance", "application", "high", ["SOAP"], owner="Compliance",
                 reg=["BSA", "OFAC"], hold=True),
            _app("B-AD", "On-prem Active Directory", "identity", "platform", "high", ["LDAP", "KERBEROS"], owner="IT Security"),
            _app("B-VPN", "Branch VPN", "network", "platform", "medium", ["IPSEC"], owner="Network"),
            _app("B-PKI", "TLS certificates", "certificates", "platform", "medium", ["TLS"], owner="IT Security"),
            _app("B-SYSLOG", "Syslog collector", "monitoring", "platform", "low", ["SYSLOG"], owner="IT Ops"),
            _app("B-VMW", "VMware cluster (data centre)", "hosting", "platform", "high", ["VMDK"], owner="IT Ops"),
        ],
        "tech": [
            _tech("B-T-CORE-DB", "B-CORE", "database", "Oracle Database", "12c", "2022-03-31"),
            _tech("B-T-CORE-MQ", "B-CORE", "middleware", "IBM MQ", "9.1"),
            _tech("B-T-CORE-OS", "B-CORE", "os", "AIX", "7.2"),
            _tech("B-T-LOS-DB", "B-LOS", "database", "SQL Server", "2014", "2024-07-09"),
            _tech("B-T-OLB-RT", "B-OLB", "runtime", "Java", "8"),
        ],
        "integrations": [
            _int("INT-B-CORE", "B-CORE", "Core posting queue", "MQ", "internal", "mq://core.bank-b.example/QM.LEGACY"),
            _int("INT-B-LOS", "B-LOS", "LoanStar SOAP service", "SOAP", "internal", "https://los.bank-b.example/soap"),
            _int("INT-B-OLB", "B-OLB", "Online banking front door", "REST", "customers", "https://online.bank-b.example"),
            _int("INT-B-BILLPAY", "B-BILLPAY", "Bill-pay partner", "REST", "PayCo (synthetic)", "https://billpay.bank-b.example/v1",
                 auth="oauth_client_credentials"),
            _int("INT-B-CARD", "B-CARD", "Card processor", "ISO8583", "CardNet (synthetic)", "tcp://cards.bank-b.example:7001"),
            _int("INT-B-ACH", "B-ACH", "ACH file drop", "SFTP", "ACH operator (synthetic)", "sftp://ach.bank-b.example/outbound",
                 auth="ssh_key", fmt="NACHA"),
            _int("INT-B-WIRE", "B-WIRE", "Wire desk", "SOAP", "internal", "https://wire.bank-b.example/soap"),
            _int("INT-B-AD", "B-AD", "Directory", "LDAP", "internal", "ldaps://dc01.bank-b.example"),
            _int("INT-B-VPN", "B-VPN", "Branch VPN", "IPSEC", "internal", "ipsec://vpn.bank-b.example"),
            _int("INT-B-PKI", "B-PKI", "Certificate store", "TLS", "internal", "file://pki.bank-b.example/certs"),
            _int("INT-B-SYSLOG", "B-SYSLOG", "Syslog", "SYSLOG", "internal", "syslog://syslog.bank-b.example:514"),
            _int("INT-B-VMW", "B-VMW", "vCenter", "VMDK", "internal", "https://vcenter.bank-b.example"),
        ],
        "deps": [
            _dep("B-LOS", "B-CORE", "data_reference"),
            _dep("B-OLB", "B-CORE", "api_call"),
            _dep("B-OLB", "B-AD", "auth"),
            _dep("B-OLB", "B-VMW", "hosting", critical=False),
            _dep("B-BILLPAY", "B-CORE", "data_feed"),
            _dep("B-CARD", "B-CORE", "data_feed"),
            _dep("B-ACH", "B-CORE", "data_feed"),
            _dep("B-WIRE", "B-FEDLINE", "api_call"),
            _dep("B-WIRE", "B-CORE", "data_feed"),
        ],
    },
    "bank_c": {
        "profile": dict(legal_name="Bank C (synthetic acquirer)", core_platform="Harbor Core 9 on PostgreSQL 15"),
        "apps": [
            _app("C-CORE", "Harbor Core 9", "core_banking", "application", "critical", ["REST", "MQ"], version="9.1", is_core=True,
                 owner="Core", hosting="Cloud", data=["customers", "accounts", "transactions"], reg=["SOX"]),
            _app("C-LOS", "Harbor Lending", "loan_origination", "application", "high", ["REST"], owner="Lending", hosting="Cloud",
                 data=["loans"]),
            _app("C-BILLPAY", "Bill-pay hub", "bill_pay", "integration", "high", ["REST"], owner="Payments"),
            _app("C-IDP", "Identity platform", "identity", "platform", "high", ["OIDC", "LDAP"], owner="Security"),
            _app("C-OBS", "Observability", "monitoring", "platform", "medium", ["SYSLOG", "OTLP"], owner="SRE"),
            _app("C-NET", "Managed WAN", "network", "platform", "medium", ["IPSEC", "MPLS"], owner="Network"),
        ],
        "tech": [_tech("C-T-CORE-DB", "C-CORE", "database", "PostgreSQL", "15")],
        "integrations": [
            _int("INT-C-CORE", "C-CORE", "Core API", "REST", "internal", "https://api.bank-c.example/core"),
            _int("INT-C-LOS", "C-LOS", "Lending API", "REST", "internal", "https://api.bank-c.example/lending"),
            _int("INT-C-BILLPAY", "C-BILLPAY", "Bill-pay hub", "REST", "PayCo (synthetic)", "https://api.bank-c.example/billpay"),
            _int("INT-C-IDP", "C-IDP", "Directory", "LDAP", "internal", "ldaps://idp.bank-c.example"),
            _int("INT-C-OBS", "C-OBS", "Log intake", "SYSLOG", "internal", "syslog://logs.bank-c.example:6514"),
            _int("INT-C-NET", "C-NET", "WAN", "IPSEC", "internal", "ipsec://wan.bank-c.example"),
        ],
        "deps": [_dep("C-LOS", "C-CORE", "data_reference"), _dep("C-BILLPAY", "C-CORE", "data_feed")],
    },
    "bank_d": {
        "profile": dict(legal_name="Bank D (synthetic acquired bank)", core_platform="CommunityCore 5 on DB2"),
        "apps": [
            _app("D-CORE", "CommunityCore 5", "core_banking", "application", "critical", ["MQ"], version="5.3", is_core=True,
                 owner="Operations", hosting="On-prem", data=["CLIENT", "DEPACCT", "TXN"], reg=["SOX"]),
            _app("D-LOS", "QuickLoan 2", "loan_origination", "application", "high", ["REST"], owner="Lending", hosting="On-prem",
                 data=["LOAN"]),
            _app("D-BILLPAY", "Bill-pay connector", "bill_pay", "integration", "high", ["REST"], owner="Payments"),
            _app("D-AD", "Active Directory", "identity", "platform", "high", ["LDAP"], owner="IT"),
            _app("D-SYSLOG", "Log server", "monitoring", "platform", "low", ["SYSLOG"], owner="IT"),
            _app("D-SDB", "Safe deposit box manager", "safe_deposit", "application", "low", ["REST"], owner="Branch Ops"),
        ],
        "tech": [_tech("D-T-CORE-DB", "D-CORE", "database", "IBM Db2", "10.5", "2023-04-30")],
        "integrations": [
            _int("INT-D-CORE", "D-CORE", "Core queue", "MQ", "internal", "mq://core.bank-d.example/QM1"),
            _int("INT-D-LOS", "D-LOS", "QuickLoan API", "REST", "internal", "https://loans.bank-d.example/api"),
            _int("INT-D-BILLPAY", "D-BILLPAY", "Bill-pay partner", "REST", "PayCo (synthetic)", "https://billpay.bank-d.example"),
            _int("INT-D-AD", "D-AD", "Directory", "LDAP", "internal", "ldaps://dc.bank-d.example"),
            _int("INT-D-SYSLOG", "D-SYSLOG", "Syslog", "SYSLOG", "internal", "syslog://log.bank-d.example:514"),
            _int("INT-D-SDB", "D-SDB", "Safe deposit API", "REST", "internal", "https://sdb.bank-d.example"),
        ],
        "deps": [_dep("D-LOS", "D-CORE", "data_reference"), _dep("D-BILLPAY", "D-CORE", "data_feed")],
    },
}

PROFILES = {
    "bank_a": dict(family="modern", role="acquirer", prefix="A", customers=80, accounts=120, loans=50, txns=700, seed=1101),
    "bank_b": dict(family="legacy", role="acquired", prefix="B", customers=60, accounts=90, loans=40, txns=600, seed=2202,
                   dob_format="%d/%m/%Y", account_codes=["CHK", "SAV", "MMA"], segment_codes=["R", "S", "P"],
                   loan_codes=["MTG", "AUT", "PER", "HEL"]),
    "bank_c": dict(family="modern", role="acquirer", prefix="C", customers=50, accounts=70, loans=30, txns=400, seed=3303),
    "bank_d": dict(family="legacy", role="acquired", prefix="D", customers=40, accounts=55, loans=20, txns=300, seed=4404,
                   dob_format="%m/%d/%Y", account_codes=["DDA", "SAV", "CD"], segment_codes=["R", "C"],
                   loan_codes=["MTG", "CON"]),
}

LEGACY_CHANNELS = [("ATM", 18), ("WEB", 30), ("BRN", 12), ("ACH", 15), ("BPY", 12), ("CRD", 13)]
MODERN_CHANNELS = ["ATM", "ONLINE", "BRANCH", "ACH", "BILL_PAY", "CARD"]


def _rng(profile: dict) -> random.Random:
    return random.Random(profile["seed"])


def _rand_date(rng, start_year, end_year) -> dt.date:
    start = dt.date(start_year, 1, 1).toordinal()
    end = dt.date(end_year, 12, 28).toordinal()
    return dt.date.fromordinal(rng.randint(start, end))


def _weighted(rng, pairs):
    total = sum(w for _, w in pairs)
    x = rng.uniform(0, total)
    for v, w in pairs:
        x -= w
        if x <= 0:
            return v
    return pairs[-1][0]


def _inventory_rows(bank_id: str):
    inv = INVENTORY[bank_id]
    apps = inv["apps"]
    integrations = [{k: v for k, v in i.items() if not k.startswith("_")} for i in inv["integrations"]]
    routes = [dict(route_id=f"RT-{i['integration_id']}", integration_id=i["integration_id"], active_endpoint=i["_endpoint"],
                   previous_endpoint=None, route_version=1, updated_by="seed") for i in inv["integrations"]]
    return apps, inv["tech"], integrations, inv["deps"], routes


def legacy_data(bank_id: str) -> dict[str, list[dict]]:
    p = PROFILES[bank_id]
    rng = _rng(p)
    clients, accounts, loans, txns = [], [], [], []
    for i in range(1, p["customers"] + 1):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        email = f"{first}.{last}{i}@example.com"
        if i % 7 == 0:
            email = f"  {email.upper()} "     # legacy data quality: case and padding
        clients.append(dict(client_ref=f"{p['prefix']}C{i:05d}", full_name=f"{first} {last}",
                            dob=_rand_date(rng, 1950, 2003).strftime(p["dob_format"]), email_addr=email,
                            cust_seg_cd=rng.choice(p["segment_codes"]), kyc_flag=rng.choice("YYYYN")))
    for i in range(1, p["accounts"] + 1):
        accounts.append(dict(acct_no=f"{p['prefix']}A{i:06d}", client_ref=rng.choice(clients)["client_ref"],
                             acct_type_cd=rng.choice(p["account_codes"]), ccy_cd="USD" if rng.random() < 0.9 else "CAD",
                             ledger_bal_cents=rng.randint(0, 2_500_000), acct_stat_cd=rng.choice("AAAAD"),
                             open_dt=_rand_date(rng, 2005, 2024).strftime("%Y%m%d")))
    acct_ccy = {a["acct_no"]: a["ccy_cd"] for a in accounts}
    for i in range(1, p["loans"] + 1):
        orig = rng.randint(500_000, 45_000_000)
        loans.append(dict(loan_no=f"{p['prefix']}L{i:05d}", client_ref=rng.choice(clients)["client_ref"],
                          prod_cd=rng.choice(p["loan_codes"]), orig_amt_cents=orig,
                          outstanding_cents=int(orig * rng.uniform(0.05, 0.98)), int_rate_bps=rng.randint(300, 1200),
                          loan_stat_cd=rng.choice(["CUR", "CUR", "CUR", "DLQ", "PO"]),
                          orig_dt=_rand_date(rng, 2012, 2025).strftime("%Y%m%d")))
    base = dt.datetime(2026, 9, 1, 8, 0, 0)
    balances = {a["acct_no"]: 0 for a in accounts}
    for i in range(1, p["txns"] + 1):
        acct = rng.choice(accounts)["acct_no"]
        amt = rng.randint(500, 250_000)
        drcr = "D" if rng.random() < 0.55 else "C"
        ts = base + dt.timedelta(minutes=rng.randint(0, 60 * 24 * 45))
        chan = _weighted(rng, LEGACY_CHANNELS)
        txns.append(dict(jrnl_id=f"{p['prefix']}J{i:09d}", acct_no=acct, txn_ts=ts.strftime("%Y%m%d%H%M%S"), amt_cents=amt,
                         dr_cr_ind=drcr, ccy_cd=acct_ccy[acct], chan_cd=chan,
                         narrative=f"{'Payment' if drcr == 'D' else 'Deposit'} via {chan} #{i}"))
        balances[acct] += -amt if drcr == "D" else amt
    for a in accounts:   # ledger balance = opening balance + journal movements
        a["ledger_bal_cents"] = a["ledger_bal_cents"] + balances[a["acct_no"]]
    return {"clients": clients, "deposit_accounts": accounts, "loan_book": loans, "txn_journal": txns}


def modern_data(bank_id: str) -> dict[str, list[dict]]:
    p = PROFILES[bank_id]
    rng = _rng(p)
    pre = p["prefix"]
    customers, accounts, loans, txns = [], [], [], []
    for i in range(1, p["customers"] + 1):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        customers.append(dict(customer_id=f"{pre}-C{i:05d}", first_name=first, last_name=last,
                              date_of_birth=_rand_date(rng, 1950, 2003), email=f"{first}.{last}.{i}@example.org".lower(),
                              segment=rng.choice(["RETAIL", "SMALL_BUSINESS", "PRIVATE"]),
                              kyc_status=rng.choice(["VERIFIED"] * 4 + ["PENDING"])))
    for i in range(1, p["accounts"] + 1):
        accounts.append(dict(account_id=f"{pre}-A{i:06d}", customer_id=rng.choice(customers)["customer_id"],
                             product_type=rng.choice(["CHECKING", "SAVINGS", "MONEY_MARKET"]), currency="USD",
                             balance=Decimal(rng.randint(0, 5_000_000)) / 100, status="ACTIVE",
                             opened_on=_rand_date(rng, 2000, 2024)))
    for i in range(1, p["loans"] + 1):
        principal = Decimal(rng.randint(500_000, 60_000_000)) / 100
        loans.append(dict(loan_id=f"{pre}-L{i:05d}", customer_id=rng.choice(customers)["customer_id"],
                          product_code=rng.choice(["MORTGAGE", "AUTO", "PERSONAL", "HOME_EQUITY"]), principal=principal,
                          outstanding=(principal * Decimal(str(round(rng.uniform(0.1, 0.95), 2)))).quantize(Decimal("0.01")),
                          interest_rate=Decimal(rng.randint(300, 1100)) / 10000, status="CURRENT",
                          originated_on=_rand_date(rng, 2012, 2025)))
    base = dt.datetime(2026, 9, 1, 8, 0, 0)
    for i in range(1, p["txns"] + 1):
        amount = Decimal(rng.randint(500, 300_000)) / 100
        debit = rng.random() < 0.5
        txns.append(dict(transaction_id=f"{pre}-T{i:07d}", account_id=rng.choice(accounts)["account_id"],
                         posted_at=base + dt.timedelta(minutes=rng.randint(0, 60 * 24 * 45)),
                         amount=-amount if debit else amount, currency="USD", txn_type="DEBIT" if debit else "CREDIT",
                         channel=rng.choice(MODERN_CHANNELS), description=f"Native transaction {i}"))
    return {"customers": customers, "accounts": accounts, "loans": loans, "transactions": txns}


def seed_bank(database_url: str, bank_id: str, *, recreate: bool = False) -> dict[str, int]:
    """Load the profile. Tables are kept (they belong to Alembic); every row is
    replaced. Missing tables are created only as a fallback for ad-hoc
    databases; recreate=True drops and recreates them (tests)."""
    p = PROFILES[bank_id]
    engine = engine_for(database_url)
    if recreate:
        m.drop_schema(engine, p["family"])
    m.create_schema(engine, p["family"])
    with session_scope(database_url) as s:
        for md in reversed(m.metadatas(p["family"])):
            for table in reversed(md.sorted_tables):
                s.execute(table.delete())
    apps, tech, integrations, deps, routes = _inventory_rows(bank_id)
    counts: dict[str, int] = {}
    with session_scope(database_url) as s:
        s.execute(insert(m.BankProfile), [dict(bank_id=bank_id, role=p["role"], schema_family=p["family"],
                                              **INVENTORY[bank_id]["profile"])])
        for model, rows in [(m.Application, apps), (m.TechnologySystem, tech), (m.Integration, integrations),
                            (m.SystemDependency, deps), (m.IntegrationRoute, routes)]:
            s.execute(insert(model), rows)
            counts[model.__tablename__] = len(rows)
        data = modern_data(bank_id) if p["family"] == "modern" else legacy_data(bank_id)
        tables = ({"customers": m.Customer, "accounts": m.Account, "loans": m.Loan, "transactions": m.Transaction}
                  if p["family"] == "modern" else
                  {"clients": m.Client, "deposit_accounts": m.DepositAccount, "loan_book": m.LoanBook, "txn_journal": m.TxnJournal})
        for name, model in tables.items():
            s.execute(insert(model), data[name])
            counts[name] = len(data[name])
    return counts


def reset_runtime_state(database_url: str) -> None:
    """Clear faults, idempotency keys, logs and archives without reseeding data."""
    with session_scope(database_url) as s:
        for model in (m.FaultInjection, m.IdempotencyKey, m.ApiRequestLog, m.RollbackArchive, m.ApiCredential):
            s.execute(delete(model))


def fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
