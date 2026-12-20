"""Tables for Phase 1 (docs/architecture-plan.md, section 4).

Rules that hold for every table:

* It has a ``tenant_id`` and a row-level security policy (``tenant`` itself is
  keyed by ``id``). The policies live in the migrations, not here.
* References between tenant-owned tables include ``tenant_id``. PostgreSQL skips
  row-level security when it checks foreign keys, so a plain ``id`` reference
  could point at another tenant's row.
* Money is ``numeric(18,6)`` next to a currency column, never a float.
* ARM resource IDs are stored in lower case. Azure treats them as
  case-insensitive and its APIs disagree on casing, which would break joins.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

Json = dict[str, Any]
Money = Numeric(18, 6)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {  # noqa: RUF012 (SQLAlchemy's documented form)
        str: Text,
        datetime: DateTime(timezone=True),
        Json: JSONB(none_as_null=True),
    }


def _one_of(column: str, *values: str) -> CheckConstraint:
    allowed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=column)


def _lower(column: str) -> CheckConstraint:
    return CheckConstraint(f"{column} = lower({column})", name=f"{column}_lower")


class TenantOwned:
    """Mixin: primary key plus the tenant column that row-level security filters on."""

    id: Mapped[UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()"), sort_order=-2
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenant.id"), sort_order=-1)


class Tenant(Base):
    __tablename__ = "tenant"
    __table_args__ = (
        _one_of("channel", "direct", "lighthouse"),
        _one_of("agreement_type", "ea", "mca", "mpa", "mosp"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    display_name: Mapped[str]
    entra_tenant_id: Mapped[UUID] = mapped_column(unique=True)
    channel: Mapped[str] = mapped_column(server_default="direct")
    partner_id: Mapped[str | None]
    agreement_type: Mapped[str | None]  # unknown until onboarding detects it
    billing_currency: Mapped[str | None]
    # Simulator data (costsleuth.sim): never billed, always labelled as simulated.
    simulated: Mapped[bool] = mapped_column(server_default=text("false"))
    kill_switch: Mapped[bool] = mapped_column(server_default=text("false"))
    actions_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AppUser(TenantOwned, Base):
    __tablename__ = "app_user"
    __table_args__ = (
        UniqueConstraint("tenant_id", "entra_oid"),
        _one_of("role", "viewer", "approver", "admin"),
    )

    entra_oid: Mapped[UUID]
    role: Mapped[str]


class ScopeGrant(TenantOwned, Base):
    __tablename__ = "scope_grant"
    __table_args__ = (
        UniqueConstraint("tenant_id", "arm_scope_id", "tier"),
        _one_of("kind", "mg", "sub", "rg"),
        _one_of("tier", "read", "action"),
        _lower("arm_scope_id"),
    )

    arm_scope_id: Mapped[str]
    kind: Mapped[str]
    tier: Mapped[str]
    verified_at: Mapped[datetime | None]
    verification: Mapped[Json | None]


class IngestionRun(TenantOwned, Base):
    __tablename__ = "ingestion_run"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        Index(None, "tenant_id", "source", "started_at"),
        _one_of("source", "query", "export", "arg", "activity", "advisor", "sim"),
        _one_of("status", "running", "succeeded", "failed"),
    )

    source: Mapped[str]
    scope: Mapped[str]
    window_start: Mapped[date | None]
    window_end: Mapped[date | None]
    status: Mapped[str] = mapped_column(server_default="running")
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]
    rows: Mapped[int | None]
    qpu_used: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    error: Mapped[str | None]


class ResourceSnapshot(TenantOwned, Base):
    __tablename__ = "resource_snapshot"
    __table_args__ = (
        UniqueConstraint("tenant_id", "resource_id", "snapshot_date"),
        _lower("resource_id"),
    )

    resource_id: Mapped[str]
    snapshot_date: Mapped[date]
    type: Mapped[str]
    sku: Mapped[str | None]
    location: Mapped[str | None]
    resource_group: Mapped[str | None]
    subscription_id: Mapped[UUID]
    tags: Mapped[Json] = mapped_column(server_default=text("'{}'::jsonb"))
    props_hash: Mapped[str]


class ResourceChange(TenantOwned, Base):
    __tablename__ = "resource_change"
    __table_args__ = (
        # source_event_id is the change or event ID from Azure; daily pulls overlap.
        UniqueConstraint("tenant_id", "source", "source_event_id"),
        Index(None, "tenant_id", "resource_id", "change_time"),
        _one_of("change_type", "create", "update", "delete", "action"),
        _one_of("actor_type", "user", "service_principal", "system", "unknown"),
        _one_of("source", "arg", "activity", "sim"),
        _lower("resource_id"),
    )

    resource_id: Mapped[str]
    change_time: Mapped[datetime]
    change_type: Mapped[str]
    actor_type: Mapped[str] = mapped_column(server_default="unknown")
    operation: Mapped[str | None]
    changes: Mapped[Json] = mapped_column(server_default=text("'{}'::jsonb"))
    source: Mapped[str]
    source_event_id: Mapped[str]


class CostDaily(Base):
    """One day of cost for a resource and meter; partitioned by month of ``usage_date``.

    ``resource_id`` is null for charges that have no resource. The unique key treats
    nulls as equal so re-ingesting a day updates rows instead of duplicating them.
    """

    __tablename__ = "cost_daily"
    __table_args__ = (
        PrimaryKeyConstraint("usage_date", "id"),
        UniqueConstraint(
            "tenant_id",
            "usage_date",
            "subscription_id",
            "resource_id",
            "meter_id",
            "pricing_model",
            "commitment_id",
            "currency",
            name="uq_cost_daily_natural_key",
            postgresql_nulls_not_distinct=True,
        ),
        ForeignKeyConstraint(
            ["tenant_id", "ingestion_run_id"], ["ingestion_run.tenant_id", "ingestion_run.id"]
        ),
        _lower("resource_id"),
        {"postgresql_partition_by": "RANGE (usage_date)"},
    )

    id: Mapped[UUID] = mapped_column(server_default=text("gen_random_uuid()"))
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenant.id"))
    usage_date: Mapped[date] = mapped_column(Date)
    subscription_id: Mapped[UUID]
    resource_group: Mapped[str | None]
    resource_id: Mapped[str | None]
    service_name: Mapped[str | None]
    meter_id: Mapped[str]
    meter_name: Mapped[str | None]
    pricing_model: Mapped[str | None]
    commitment_id: Mapped[str | None]
    cost_actual: Mapped[Decimal | None] = mapped_column(Money)
    cost_amortized: Mapped[Decimal | None] = mapped_column(Money)
    currency: Mapped[str]
    ingestion_run_id: Mapped[UUID]


class Anomaly(TenantOwned, Base):
    __tablename__ = "anomaly"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "level", "key", "granularity", "period_start"),
        _one_of("level", "sub", "rg", "service", "meter", "resource"),
        _one_of("granularity", "dod", "wow"),
        _one_of("status", "open", "acknowledged", "resolved"),
        CheckConstraint("period_end >= period_start", name="period"),
    )

    level: Mapped[str]
    key: Mapped[str]
    granularity: Mapped[str]
    period_start: Mapped[date]
    period_end: Mapped[date]
    baseline: Mapped[Decimal] = mapped_column(Money)
    actual: Mapped[Decimal] = mapped_column(Money)
    delta: Mapped[Decimal] = mapped_column(Money)
    currency: Mapped[str]
    score: Mapped[float | None]  # null when there is no baseline to score against
    provisional: Mapped[bool] = mapped_column(server_default=text("false"))
    status: Mapped[str] = mapped_column(server_default="open")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AnomalyDriver(TenantOwned, Base):
    __tablename__ = "anomaly_driver"
    __table_args__ = (
        UniqueConstraint("tenant_id", "anomaly_id", "rank"),
        ForeignKeyConstraint(
            ["tenant_id", "anomaly_id"], ["anomaly.tenant_id", "anomaly.id"], ondelete="CASCADE"
        ),
        _lower("resource_id"),
    )

    anomaly_id: Mapped[UUID]
    resource_id: Mapped[str | None]
    meter_id: Mapped[str | None]
    delta: Mapped[Decimal] = mapped_column(Money)
    share: Mapped[Decimal] = mapped_column(Numeric(9, 6))
    rank: Mapped[int]


class Explanation(TenantOwned, Base):
    __tablename__ = "explanation"
    __table_args__ = (
        Index(None, "tenant_id", "anomaly_id", "created_at"),
        ForeignKeyConstraint(["tenant_id", "anomaly_id"], ["anomaly.tenant_id", "anomaly.id"]),
        _one_of("validation", "pass", "fallback"),
    )

    anomaly_id: Mapped[UUID]
    evidence: Mapped[Json]
    evidence_sha256: Mapped[str]
    prompt_version: Mapped[str]
    model: Mapped[str]
    output: Mapped[Json]
    validation: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AdvisorRec(TenantOwned, Base):
    __tablename__ = "advisor_rec"
    __table_args__ = (
        UniqueConstraint("tenant_id", "rec_id"),
        _one_of("impact", "high", "medium", "low"),
        _one_of("status", "active", "resolved"),
        _lower("resource_id"),
    )

    rec_id: Mapped[str]
    resource_id: Mapped[str | None]
    impact: Mapped[str]
    annual_savings: Mapped[Decimal | None] = mapped_column(Money)
    currency: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="active")
    raw: Mapped[Json]
    first_seen: Mapped[datetime] = mapped_column(server_default=func.now())
    last_seen: Mapped[datetime] = mapped_column(server_default=func.now())


class AuditEvent(Base):
    """Append-only: the app role may insert and select, never update or delete."""

    __tablename__ = "audit_event"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "seq"),
        CheckConstraint("seq > 0", name="seq"),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenant.id"))
    seq: Mapped[int] = mapped_column(BigInteger, autoincrement=False)
    at: Mapped[datetime]
    actor: Mapped[str]
    action: Mapped[str]
    target: Mapped[str | None]
    before: Mapped[Json | None]
    after: Mapped[Json | None]
    result: Mapped[str]
    prev_hash: Mapped[str]
    hash: Mapped[str]
