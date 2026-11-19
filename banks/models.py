"""SQL schemas of the mock banks.

Every bank database holds two groups of tables:

* Technology inventory and integration plumbing (same shape in every bank,
  because it describes the bank's IT estate, not its customers):
  bank_profile, applications, technology_systems, integrations,
  system_dependencies, integration_routes, api_credentials,
  fault_injections, idempotency_keys, api_request_log, rollback_archive.

* Banking data, in one of two deliberately different schema families:

  modern  (Bank A, Bank C - acquirers)   customers / accounts / loans / transactions
          ISO dates, NUMERIC money, enum words (CHECKING), signed amounts,
          migration lineage columns (source_system, source_ref, migration_batch_id)

  legacy  (Bank B, Bank D - acquired)    clients / deposit_accounts / loan_book / txn_journal
          dates as text in the bank's local format, money in integer cents,
          short codes (CHK, A, BPY), unsigned amount + D/C indicator

The differences are the integration problem the POC has to solve.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import (JSON, BigInteger, Boolean, Date, DateTime, ForeignKey, Index, Integer, MetaData, Numeric,
                        String, Text, UniqueConstraint, func)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


NAMING = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
          "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s", "pk": "pk_%(table_name)s"}


# ---------------------------------------------------------------- inventory

class InventoryBase(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class BankProfile(InventoryBase):
    __tablename__ = "bank_profile"
    bank_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    legal_name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))
    schema_family: Mapped[str] = mapped_column(String(20))
    core_platform: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Application(InventoryBase):
    __tablename__ = "applications"
    app_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    capability: Mapped[str | None] = mapped_column(String(60), nullable=True)   # may be missing on purpose
    app_type: Mapped[str] = mapped_column(String(30))       # application | integration | platform
    vendor: Mapped[str | None] = mapped_column(String(120), nullable=True)
    product_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    criticality: Mapped[str] = mapped_column(String(10))    # critical | high | medium | low
    is_core: Mapped[bool] = mapped_column(Boolean, default=False)
    owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    hosting: Mapped[str | None] = mapped_column(String(120), nullable=True)
    interfaces: Mapped[list] = mapped_column(JSON, default=list)        # protocols it speaks
    data_entities: Mapped[list] = mapped_column(JSON, default=list)     # bank's own entity codes
    regulatory_tags: Mapped[list] = mapped_column(JSON, default=list)
    regulatory_hold: Mapped[bool] = mapped_column(Boolean, default=False)
    lifecycle_status: Mapped[str] = mapped_column(String(30), default="ACTIVE")
    replaced_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class TechnologySystem(InventoryBase):
    __tablename__ = "technology_systems"
    system_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    app_id: Mapped[str] = mapped_column(ForeignKey("applications.app_id"), index=True)
    layer: Mapped[str] = mapped_column(String(30))          # database | runtime | middleware | os
    product: Mapped[str] = mapped_column(String(80))
    version: Mapped[str] = mapped_column(String(40))
    end_of_support: Mapped[dt.date | None] = mapped_column(Date, nullable=True)


class Integration(InventoryBase):
    __tablename__ = "integrations"
    integration_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    app_id: Mapped[str] = mapped_column(ForeignKey("applications.app_id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    protocol: Mapped[str] = mapped_column(String(20))
    direction: Mapped[str] = mapped_column(String(10))      # inbound | outbound | both
    counterparty: Mapped[str] = mapped_column(String(120))
    auth_type: Mapped[str] = mapped_column(String(30))
    data_format: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")
    source_bank: Mapped[str | None] = mapped_column(String(32), nullable=True)   # set when onboarded from another bank


class SystemDependency(InventoryBase):
    __tablename__ = "system_dependencies"
    __table_args__ = (UniqueConstraint("app_id", "depends_on_app_id", name="uq_dependency_pair"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    app_id: Mapped[str] = mapped_column(ForeignKey("applications.app_id"), index=True)
    depends_on_app_id: Mapped[str] = mapped_column(ForeignKey("applications.app_id"), index=True)
    dependency_type: Mapped[str] = mapped_column(String(30))  # data_reference | data_feed | api_call | auth | hosting
    is_critical: Mapped[bool] = mapped_column(Boolean, default=False)


class IntegrationRoute(InventoryBase):
    __tablename__ = "integration_routes"
    route_id: Mapped[str] = mapped_column(String(60), primary_key=True)
    integration_id: Mapped[str] = mapped_column(ForeignKey("integrations.integration_id"), unique=True)
    active_endpoint: Mapped[str] = mapped_column(String(300))
    previous_endpoint: Mapped[str | None] = mapped_column(String(300), nullable=True)
    route_version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str] = mapped_column(String(120), default="seed")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ApiCredential(InventoryBase):
    __tablename__ = "api_credentials"
    credential_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    integration_id: Mapped[str] = mapped_column(String(40), index=True)
    token_fingerprint: Mapped[str] = mapped_column(String(64))   # never the token itself
    issued_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")


class FaultInjection(InventoryBase):
    """Controlled failures for the demo scenarios (admin API only)."""
    __tablename__ = "fault_injections"
    fault_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(40))      # credential_expired | token_service_down | drop_records | unavailable | endpoint_not_found | corrupt_field
    target: Mapped[str] = mapped_column(String(80))
    remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)   # None = until cleared
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class IdempotencyKey(InventoryBase):
    __tablename__ = "idempotency_keys"
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(120))
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int] = mapped_column(Integer)
    response: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ApiRequestLog(InventoryBase):
    __tablename__ = "api_request_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    method: Mapped[str] = mapped_column(String(10))
    path: Mapped[str] = mapped_column(String(300))
    status_code: Mapped[int] = mapped_column(Integer)
    integration_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)


class RollbackArchive(InventoryBase):
    """Rows removed by a rollback are copied here first, so rollback is reversible."""
    __tablename__ = "rollback_archive"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity: Mapped[str] = mapped_column(String(40))
    record_key: Mapped[str] = mapped_column(String(80))
    migration_batch_id: Mapped[str] = mapped_column(String(120), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    archived_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


# ---------------------------------------------------------------- modern family

class ModernBase(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class _Lineage:
    """Where a migrated row came from. Native rows have all three NULL."""
    source_system: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_ref: Mapped[str | None] = mapped_column(String(80), nullable=True)
    migration_batch_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)


class Customer(_Lineage, ModernBase):
    __tablename__ = "customers"
    __table_args__ = (UniqueConstraint("source_system", "source_ref", name="uq_customers_source"),)
    customer_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    first_name: Mapped[str] = mapped_column(String(80))
    last_name: Mapped[str] = mapped_column(String(80))
    date_of_birth: Mapped[dt.date] = mapped_column(Date)
    email: Mapped[str | None] = mapped_column(String(160), nullable=True)
    segment: Mapped[str] = mapped_column(String(20))
    kyc_status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Account(_Lineage, ModernBase):
    __tablename__ = "accounts"
    __table_args__ = (UniqueConstraint("source_system", "source_ref", name="uq_accounts_source"),)
    account_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.customer_id"), index=True)
    product_type: Mapped[str] = mapped_column(String(20))
    currency: Mapped[str] = mapped_column(String(3))
    balance: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    status: Mapped[str] = mapped_column(String(20))
    opened_on: Mapped[dt.date] = mapped_column(Date)


class Loan(_Lineage, ModernBase):
    __tablename__ = "loans"
    __table_args__ = (UniqueConstraint("source_system", "source_ref", name="uq_loans_source"),)
    loan_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.customer_id"), index=True)
    product_code: Mapped[str] = mapped_column(String(20))
    principal: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    outstanding: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    interest_rate: Mapped[Decimal] = mapped_column(Numeric(7, 4))
    status: Mapped[str] = mapped_column(String(20))
    originated_on: Mapped[dt.date] = mapped_column(Date)


class Transaction(_Lineage, ModernBase):
    __tablename__ = "transactions"
    __table_args__ = (UniqueConstraint("source_system", "source_ref", name="uq_transactions_source"),
                      Index("ix_transactions_account_posted", "account_id", "posted_at"))
    transaction_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.account_id"))
    posted_at: Mapped[dt.datetime] = mapped_column(DateTime)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))     # signed: negative = debit
    currency: Mapped[str] = mapped_column(String(3))
    txn_type: Mapped[str] = mapped_column(String(10))
    channel: Mapped[str] = mapped_column(String(20))
    description: Mapped[str | None] = mapped_column(String(200), nullable=True)


MODERN_ENTITIES = {"customers": Customer, "accounts": Account, "loans": Loan, "transactions": Transaction}
MODERN_KEYS = {"customers": "customer_id", "accounts": "account_id", "loans": "loan_id", "transactions": "transaction_id"}


# ---------------------------------------------------------------- legacy family

class LegacyBase(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class Client(LegacyBase):
    __tablename__ = "clients"
    client_ref: Mapped[str] = mapped_column(String(12), primary_key=True)
    full_name: Mapped[str] = mapped_column(String(120))
    dob: Mapped[str] = mapped_column(String(10))            # bank-local text format, e.g. 14/03/1987
    email_addr: Mapped[str | None] = mapped_column(String(160), nullable=True)
    cust_seg_cd: Mapped[str] = mapped_column(String(2))
    kyc_flag: Mapped[str] = mapped_column(String(1))


class DepositAccount(LegacyBase):
    __tablename__ = "deposit_accounts"
    acct_no: Mapped[str] = mapped_column(String(12), primary_key=True)
    client_ref: Mapped[str] = mapped_column(ForeignKey("clients.client_ref"), index=True)
    acct_type_cd: Mapped[str] = mapped_column(String(4))
    ccy_cd: Mapped[str] = mapped_column(String(3))
    ledger_bal_cents: Mapped[int] = mapped_column(BigInteger)
    acct_stat_cd: Mapped[str] = mapped_column(String(1))
    open_dt: Mapped[str] = mapped_column(String(8))         # YYYYMMDD


class LoanBook(LegacyBase):
    __tablename__ = "loan_book"
    loan_no: Mapped[str] = mapped_column(String(12), primary_key=True)
    client_ref: Mapped[str] = mapped_column(ForeignKey("clients.client_ref"), index=True)
    prod_cd: Mapped[str] = mapped_column(String(4))
    orig_amt_cents: Mapped[int] = mapped_column(BigInteger)
    outstanding_cents: Mapped[int] = mapped_column(BigInteger)
    int_rate_bps: Mapped[int] = mapped_column(Integer)
    loan_stat_cd: Mapped[str] = mapped_column(String(4))
    orig_dt: Mapped[str] = mapped_column(String(8))


class TxnJournal(LegacyBase):
    __tablename__ = "txn_journal"
    jrnl_id: Mapped[str] = mapped_column(String(14), primary_key=True)
    acct_no: Mapped[str] = mapped_column(ForeignKey("deposit_accounts.acct_no"), index=True)
    txn_ts: Mapped[str] = mapped_column(String(14))         # YYYYMMDDHHMMSS
    amt_cents: Mapped[int] = mapped_column(BigInteger)       # always positive
    dr_cr_ind: Mapped[str] = mapped_column(String(1))
    ccy_cd: Mapped[str] = mapped_column(String(3))
    chan_cd: Mapped[str] = mapped_column(String(4))
    narrative: Mapped[str | None] = mapped_column(String(200), nullable=True)


LEGACY_RESOURCES = {"clients": Client, "deposit-accounts": DepositAccount, "loan-book": LoanBook, "txn-journal": TxnJournal}
LEGACY_KEYS = {"clients": "client_ref", "deposit-accounts": "acct_no", "loan-book": "loan_no", "txn-journal": "jrnl_id"}


def metadatas(family: str) -> list[MetaData]:
    return [InventoryBase.metadata, ModernBase.metadata if family == "modern" else LegacyBase.metadata]


def create_schema(engine, family: str) -> None:
    for md in metadatas(family):
        md.create_all(engine)


def drop_schema(engine, family: str) -> None:
    for md in reversed(metadatas(family)):
        md.drop_all(engine)
