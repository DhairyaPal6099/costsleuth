"""The migrated schema, its grants and its row-level security, on a real PostgreSQL."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from psycopg import errors
from sqlalchemy import Engine, Table, delete, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError

from costsleuth.db import migrate, models
from costsleuth.db.models import Base
from costsleuth.db.session import UnsafeDatabaseRoleError, create_app_engine, tenant_session

from .conftest import DAY, Database, Seeded

TABLES = list(Base.metadata.tables.values())
each_table = pytest.mark.parametrize("table", TABLES, ids=lambda t: t.name)


def _tenant_col(table: Table) -> str:
    return "id" if table.name == "tenant" else "tenant_id"


def _privileges(engine: Engine, table: Table) -> set[str]:
    with engine.connect() as conn:
        return {
            p
            for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
            if conn.execute(select(func.has_table_privilege(table.name, p))).scalar_one()
        }


def test_migrations_match_models(admin_engine: Engine, tenants: object) -> None:
    def include(_obj: object, name: str | None, type_: str, *_: object) -> bool:
        return not (type_ == "table" and (name or "").startswith("cost_daily_"))

    with admin_engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"include_object": include})
        assert compare_metadata(ctx, Base.metadata) == []


def test_upgrade_can_be_repeated(database: Database) -> None:
    migrate.upgrade(database.admin_url, database.app_url)


def test_every_table_enforces_rls(admin_engine: Engine, tenants: object) -> None:
    # Reads the catalog, not the models, so it includes partitions and forgotten tables.
    with admin_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT relname, relrowsecurity AND relforcerowsecurity FROM pg_class "
                "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p') "
                "AND relname <> 'alembic_version'"
            )
        ).all()
    assert {t.name for t in TABLES} < {name for name, _ in rows}
    assert [name for name, enforced in rows if not enforced] == []


@each_table
def test_query_without_where_sees_only_own_rows(
    app_engine: Engine, tenants: tuple[Seeded, Seeded], table: Table
) -> None:
    for tenant in tenants:
        with tenant_session(app_engine, tenant.tenant_id) as s:
            assert s.scalars(select(table.c[_tenant_col(table)])).all() == [tenant.tenant_id]


@each_table
def test_no_tenant_means_no_rows(
    app_engine: Engine, tenants: tuple[Seeded, Seeded], table: Table
) -> None:
    # Runs after sessions that set a tenant on this pool, so it also covers leakage.
    with app_engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(table)).scalar_one() == 0


@each_table
def test_cannot_change_another_tenants_rows(
    app_engine: Engine, tenants: tuple[Seeded, Seeded], table: Table
) -> None:
    a, b = tenants
    col = table.c[_tenant_col(table)]
    allowed = _privileges(app_engine, table)
    for privilege, stmt in (
        ("UPDATE", update(table).where(col == b.tenant_id).values({col.name: b.tenant_id})),
        ("DELETE", delete(table).where(col == b.tenant_id)),
    ):
        if privilege in allowed:
            with tenant_session(app_engine, a.tenant_id) as s:
                assert s.execute(stmt.returning(col)).all() == []


def test_cannot_insert_for_another_tenant(
    app_engine: Engine, tenants: tuple[Seeded, Seeded]
) -> None:
    a, b = tenants
    stmt = insert(models.AppUser).values(tenant_id=b.tenant_id, entra_oid=uuid4(), role="admin")
    with pytest.raises(DBAPIError) as exc, tenant_session(app_engine, a.tenant_id) as s:
        s.execute(stmt)
    assert isinstance(exc.value.orig, errors.InsufficientPrivilege)


def test_cannot_move_a_row_to_another_tenant(
    app_engine: Engine, tenants: tuple[Seeded, Seeded]
) -> None:
    a, b = tenants
    with pytest.raises(DBAPIError) as exc, tenant_session(app_engine, a.tenant_id) as s:
        s.execute(update(models.AppUser).values(tenant_id=b.tenant_id))
    assert isinstance(exc.value.orig, errors.InsufficientPrivilege)


def test_cannot_reference_another_tenants_row(
    app_engine: Engine, tenants: tuple[Seeded, Seeded]
) -> None:
    a, b = tenants
    stmt = insert(models.AnomalyDriver).values(
        tenant_id=a.tenant_id, anomaly_id=b.anomaly_id, delta=1, share=1, rank=99
    )
    with pytest.raises(DBAPIError) as exc, tenant_session(app_engine, a.tenant_id) as s:
        s.execute(stmt)
    assert isinstance(exc.value.orig, errors.ForeignKeyViolation)


def test_history_tables_are_append_only(app_engine: Engine) -> None:
    for model in (models.AuditEvent, models.Explanation, models.ResourceChange):
        table = Base.metadata.tables[model.__tablename__]
        assert _privileges(app_engine, table) == {"SELECT", "INSERT"}


def test_audit_update_and_delete_are_refused(
    app_engine: Engine, tenants: tuple[Seeded, Seeded]
) -> None:
    for stmt in (update(models.AuditEvent).values(result="x"), delete(models.AuditEvent)):
        with (
            pytest.raises(DBAPIError) as exc,
            tenant_session(app_engine, tenants[0].tenant_id) as s,
        ):
            s.execute(stmt)
        assert isinstance(exc.value.orig, errors.InsufficientPrivilege)


def test_partitions_are_not_directly_readable(
    app_engine: Engine, tenants: tuple[Seeded, Seeded]
) -> None:
    with (
        pytest.raises(DBAPIError) as exc,
        tenant_session(app_engine, tenants[0].tenant_id) as s,
    ):
        s.execute(select(text("*")).select_from(text(f"cost_daily_{DAY:%Y%m}")))
    assert isinstance(exc.value.orig, errors.InsufficientPrivilege)


@pytest.mark.parametrize("day", [date(1999, 1, 1), date(2999, 1, 1)])
def test_partition_function_rejects_implausible_dates(app_engine: Engine, day: date) -> None:
    with pytest.raises(DBAPIError) as exc, app_engine.begin() as conn:
        conn.execute(select(func.ensure_cost_daily_partition(day)))
    assert isinstance(exc.value.orig, errors.InvalidParameterValue)


def test_cost_upsert_treats_null_keys_as_equal(
    app_engine: Engine, tenants: tuple[Seeded, Seeded]
) -> None:
    a = tenants[0]
    with tenant_session(app_engine, a.tenant_id) as s:
        existing = s.scalars(select(models.CostDaily)).one()
        assert existing.resource_id is None
        stmt = (
            pg_insert(models.CostDaily)
            .values(
                tenant_id=a.tenant_id,
                usage_date=DAY,
                subscription_id=existing.subscription_id,
                meter_id="m",
                currency="USD",
                cost_actual=Decimal("2.25"),
                ingestion_run_id=a.run_id,
            )
            .on_conflict_do_update(
                index_elements=[
                    "tenant_id",
                    "usage_date",
                    "subscription_id",
                    "resource_id",
                    "meter_id",
                    "pricing_model",
                    "commitment_id",
                    "currency",
                ],
                set_={"cost_actual": Decimal("2.25")},
            )
        )
        s.execute(stmt)
    with tenant_session(app_engine, a.tenant_id) as s:
        assert s.scalars(select(models.CostDaily.cost_actual)).all() == [Decimal("2.25")]


def test_app_engine_refuses_the_schema_owner(database: Database) -> None:
    engine = create_app_engine(database.admin_url)
    with pytest.raises(UnsafeDatabaseRoleError):
        engine.connect()


def test_upgrade_refuses_admin_as_app_login(database: Database) -> None:
    with pytest.raises(ValueError, match="bypasses tenant isolation"):
        migrate.upgrade(database.admin_url, database.admin_url)
