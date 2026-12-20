"""Initial schema, row-level security and app role grants.

Revision ID: 0001
Revises:
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# What the app role may do to each table. Every table must be listed. Tables that
# record history (audit_event, explanation, resource_change) can't be rewritten.
GRANTS = {
    "tenant": "SELECT, INSERT, UPDATE",
    "app_user": "SELECT, INSERT, UPDATE, DELETE",
    "scope_grant": "SELECT, INSERT, UPDATE, DELETE",
    "ingestion_run": "SELECT, INSERT, UPDATE",
    "resource_snapshot": "SELECT, INSERT, UPDATE, DELETE",
    "resource_change": "SELECT, INSERT",
    "cost_daily": "SELECT, INSERT, UPDATE, DELETE",
    "anomaly": "SELECT, INSERT, UPDATE, DELETE",
    "anomaly_driver": "SELECT, INSERT, UPDATE, DELETE",
    "explanation": "SELECT, INSERT",
    "advisor_rec": "SELECT, INSERT, UPDATE",
    "audit_event": "SELECT, INSERT",
}

CREATE_APP_ROLE = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'costsleuth_app') THEN
        CREATE ROLE costsleuth_app NOLOGIN;
    ELSIF (SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = 'costsleuth_app') THEN
        RAISE EXCEPTION 'role costsleuth_app must not be a superuser or have BYPASSRLS';
    END IF;
END
$$
"""

# The app role can't run DDL, so it creates monthly partitions through this function.
# The date limits stop a bad date from creating partitions without end.
CREATE_PARTITION_FUNCTION = """
CREATE FUNCTION public.ensure_cost_daily_partition(p_day date) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    month_start date := date_trunc('month', p_day)::date;
    part text := 'cost_daily_' || to_char(month_start, 'YYYYMM');
BEGIN
    IF p_day IS NULL OR p_day < DATE '2015-01-01' OR p_day > current_date + 62 THEN
        RAISE EXCEPTION 'usage date out of range: %', p_day
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF to_regclass('public.' || part) IS NOT NULL THEN
        RETURN;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext('cost_daily_partition'));
    IF to_regclass('public.' || part) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE public.%I PARTITION OF public.cost_daily FOR VALUES FROM (%L) TO (%L)',
            part, month_start, (month_start + interval '1 month')::date
        );
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', part);
        EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', part);
    END IF;
END
$$
"""


def _secure(table: str, privileges: str) -> None:
    column = "id" if table == "tenant" else "tenant_id"
    # Unset or empty app.tenant_id becomes NULL, which matches no rows.
    match = f"{column} = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
    op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON public.{table} USING ({match}) WITH CHECK ({match})"
    )
    op.execute(f"GRANT {privileges} ON public.{table} TO costsleuth_app")


def upgrade() -> None:
    op.create_table(
        "tenant",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("entra_tenant_id", sa.Uuid(), nullable=False),
        sa.Column("channel", sa.Text(), server_default="direct", nullable=False),
        sa.Column("partner_id", sa.Text(), nullable=True),
        sa.Column("agreement_type", sa.Text(), nullable=True),
        sa.Column("billing_currency", sa.Text(), nullable=True),
        sa.Column("kill_switch", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("actions_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "agreement_type IN ('ea', 'mca', 'mpa', 'mosp')", name=op.f("ck_tenant_agreement_type")
        ),
        sa.CheckConstraint("channel IN ('direct', 'lighthouse')", name=op.f("ck_tenant_channel")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant")),
        sa.UniqueConstraint("entra_tenant_id", name=op.f("uq_tenant_entra_tenant_id")),
    )
    op.create_table(
        "advisor_rec",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("rec_id", sa.Text(), nullable=False),
        sa.Column("resource_id", sa.Text(), nullable=True),
        sa.Column("impact", sa.Text(), nullable=False),
        sa.Column("annual_savings", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("currency", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
        sa.Column(
            "raw", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=False
        ),
        sa.Column(
            "first_seen",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "impact IN ('high', 'medium', 'low')", name=op.f("ck_advisor_rec_impact")
        ),
        sa.CheckConstraint("status IN ('active', 'resolved')", name=op.f("ck_advisor_rec_status")),
        sa.CheckConstraint(
            "resource_id = lower(resource_id)", name=op.f("ck_advisor_rec_resource_id_lower")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_advisor_rec_tenant_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_advisor_rec")),
        sa.UniqueConstraint("tenant_id", "rec_id", name=op.f("uq_advisor_rec_tenant_id_rec_id")),
    )
    op.create_table(
        "anomaly",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("level", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("granularity", sa.Text(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("baseline", sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column("actual", sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column("delta", sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("score", sa.Double(), nullable=True),
        sa.Column("provisional", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("status", sa.Text(), server_default="open", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("granularity IN ('dod', 'wow')", name=op.f("ck_anomaly_granularity")),
        sa.CheckConstraint(
            "level IN ('sub', 'rg', 'service', 'meter', 'resource')", name=op.f("ck_anomaly_level")
        ),
        sa.CheckConstraint(
            "status IN ('open', 'acknowledged', 'resolved')", name=op.f("ck_anomaly_status")
        ),
        sa.CheckConstraint("period_end >= period_start", name=op.f("ck_anomaly_period")),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], name=op.f("fk_anomaly_tenant_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_anomaly")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_anomaly_tenant_id_id")),
        sa.UniqueConstraint(
            "tenant_id",
            "level",
            "key",
            "granularity",
            "period_start",
            name=op.f("uq_anomaly_tenant_id_level_key_granularity_period_start"),
        ),
    )
    op.create_table(
        "app_user",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("entra_oid", sa.Uuid(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "role IN ('viewer', 'approver', 'admin')", name=op.f("ck_app_user_role")
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], name=op.f("fk_app_user_tenant_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_app_user")),
        sa.UniqueConstraint("tenant_id", "entra_oid", name=op.f("uq_app_user_tenant_id_entra_oid")),
    )
    op.create_table(
        "audit_event",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=True),
        sa.Column(
            "before", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True
        ),
        sa.Column(
            "after", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True
        ),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("prev_hash", sa.Text(), nullable=False),
        sa.Column("hash", sa.Text(), nullable=False),
        sa.CheckConstraint("seq > 0", name=op.f("ck_audit_event_seq")),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_audit_event_tenant_id")
        ),
        sa.PrimaryKeyConstraint("tenant_id", "seq", name=op.f("pk_audit_event")),
    )
    op.create_table(
        "ingestion_run",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("window_start", sa.Date(), nullable=True),
        sa.Column("window_end", sa.Date(), nullable=True),
        sa.Column("status", sa.Text(), server_default="running", nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rows", sa.Integer(), nullable=True),
        sa.Column("qpu_used", sa.Numeric(precision=12, scale=4), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "source IN ('query', 'export', 'arg', 'activity', 'advisor')",
            name=op.f("ck_ingestion_run_source"),
        ),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed')", name=op.f("ck_ingestion_run_status")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_ingestion_run_tenant_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ingestion_run")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_ingestion_run_tenant_id_id")),
    )
    op.create_index(
        op.f("ix_ingestion_run_tenant_id_source_started_at"),
        "ingestion_run",
        ["tenant_id", "source", "started_at"],
        unique=False,
    )
    op.create_table(
        "resource_change",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("resource_id", sa.Text(), nullable=False),
        sa.Column("change_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("change_type", sa.Text(), nullable=False),
        sa.Column("actor_type", sa.Text(), server_default="unknown", nullable=False),
        sa.Column("operation", sa.Text(), nullable=True),
        sa.Column(
            "changes",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_event_id", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "actor_type IN ('user', 'service_principal', 'system', 'unknown')",
            name=op.f("ck_resource_change_actor_type"),
        ),
        sa.CheckConstraint(
            "change_type IN ('create', 'update', 'delete', 'action')",
            name=op.f("ck_resource_change_change_type"),
        ),
        sa.CheckConstraint("source IN ('arg', 'activity')", name=op.f("ck_resource_change_source")),
        sa.CheckConstraint(
            "resource_id = lower(resource_id)", name=op.f("ck_resource_change_resource_id_lower")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_resource_change_tenant_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_resource_change")),
        sa.UniqueConstraint(
            "tenant_id",
            "source",
            "source_event_id",
            name=op.f("uq_resource_change_tenant_id_source_source_event_id"),
        ),
    )
    op.create_index(
        op.f("ix_resource_change_tenant_id_resource_id_change_time"),
        "resource_change",
        ["tenant_id", "resource_id", "change_time"],
        unique=False,
    )
    op.create_table(
        "resource_snapshot",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("resource_id", sa.Text(), nullable=False),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("sku", sa.Text(), nullable=True),
        sa.Column("location", sa.Text(), nullable=True),
        sa.Column("resource_group", sa.Text(), nullable=True),
        sa.Column("subscription_id", sa.Uuid(), nullable=False),
        sa.Column(
            "tags",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("props_hash", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "resource_id = lower(resource_id)", name=op.f("ck_resource_snapshot_resource_id_lower")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_resource_snapshot_tenant_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_resource_snapshot")),
        sa.UniqueConstraint(
            "tenant_id",
            "resource_id",
            "snapshot_date",
            name=op.f("uq_resource_snapshot_tenant_id_resource_id_snapshot_date"),
        ),
    )
    op.create_table(
        "scope_grant",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("arm_scope_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("tier", sa.Text(), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "verification",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            nullable=True,
        ),
        sa.CheckConstraint("kind IN ('mg', 'sub', 'rg')", name=op.f("ck_scope_grant_kind")),
        sa.CheckConstraint("tier IN ('read', 'action')", name=op.f("ck_scope_grant_tier")),
        sa.CheckConstraint(
            "arm_scope_id = lower(arm_scope_id)", name=op.f("ck_scope_grant_arm_scope_id_lower")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_scope_grant_tenant_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scope_grant")),
        sa.UniqueConstraint(
            "tenant_id",
            "arm_scope_id",
            "tier",
            name=op.f("uq_scope_grant_tenant_id_arm_scope_id_tier"),
        ),
    )
    op.create_table(
        "anomaly_driver",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("anomaly_id", sa.Uuid(), nullable=False),
        sa.Column("resource_id", sa.Text(), nullable=True),
        sa.Column("meter_id", sa.Text(), nullable=True),
        sa.Column("delta", sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column("share", sa.Numeric(precision=9, scale=6), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "resource_id = lower(resource_id)", name=op.f("ck_anomaly_driver_resource_id_lower")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "anomaly_id"],
            ["anomaly.tenant_id", "anomaly.id"],
            name=op.f("fk_anomaly_driver_tenant_id_anomaly_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_anomaly_driver_tenant_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_anomaly_driver")),
        sa.UniqueConstraint(
            "tenant_id",
            "anomaly_id",
            "rank",
            name=op.f("uq_anomaly_driver_tenant_id_anomaly_id_rank"),
        ),
    )
    op.create_table(
        "cost_daily",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("subscription_id", sa.Uuid(), nullable=False),
        sa.Column("resource_group", sa.Text(), nullable=True),
        sa.Column("resource_id", sa.Text(), nullable=True),
        sa.Column("service_name", sa.Text(), nullable=True),
        sa.Column("meter_id", sa.Text(), nullable=False),
        sa.Column("meter_name", sa.Text(), nullable=True),
        sa.Column("pricing_model", sa.Text(), nullable=True),
        sa.Column("commitment_id", sa.Text(), nullable=True),
        sa.Column("cost_actual", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("cost_amortized", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("ingestion_run_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "resource_id = lower(resource_id)", name=op.f("ck_cost_daily_resource_id_lower")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "ingestion_run_id"],
            ["ingestion_run.tenant_id", "ingestion_run.id"],
            name=op.f("fk_cost_daily_tenant_id_ingestion_run_id"),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], name=op.f("fk_cost_daily_tenant_id")),
        sa.PrimaryKeyConstraint("usage_date", "id", name=op.f("pk_cost_daily")),
        sa.UniqueConstraint(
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
        postgresql_partition_by="RANGE (usage_date)",
    )
    op.create_table(
        "explanation",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("anomaly_id", sa.Uuid(), nullable=False),
        sa.Column(
            "evidence", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=False
        ),
        sa.Column("evidence_sha256", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column(
            "output", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=False
        ),
        sa.Column("validation", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "validation IN ('pass', 'fallback')", name=op.f("ck_explanation_validation")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "anomaly_id"],
            ["anomaly.tenant_id", "anomaly.id"],
            name=op.f("fk_explanation_tenant_id_anomaly_id"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenant.id"], name=op.f("fk_explanation_tenant_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_explanation")),
    )
    op.create_index(
        op.f("ix_explanation_tenant_id_anomaly_id_created_at"),
        "explanation",
        ["tenant_id", "anomaly_id", "created_at"],
        unique=False,
    )

    op.execute(CREATE_APP_ROLE)
    op.execute("GRANT USAGE ON SCHEMA public TO costsleuth_app")
    for table, privileges in GRANTS.items():
        _secure(table, privileges)

    op.execute(CREATE_PARTITION_FUNCTION)
    op.execute("REVOKE ALL ON FUNCTION public.ensure_cost_daily_partition(date) FROM PUBLIC")
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.ensure_cost_daily_partition(date) TO costsleuth_app"
    )


def downgrade() -> None:
    # The costsleuth_app role stays: roles are shared by every database on the server.
    op.execute("DROP FUNCTION public.ensure_cost_daily_partition(date)")
    for table in (
        "explanation",
        "cost_daily",
        "anomaly_driver",
        "scope_grant",
        "resource_snapshot",
        "resource_change",
        "ingestion_run",
        "audit_event",
        "app_user",
        "anomaly",
        "advisor_rec",
        "tenant",
    ):
        op.drop_table(table)
