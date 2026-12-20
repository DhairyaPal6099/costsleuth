"""A fresh, migrated database per test run, plus two tenants with a row in every table."""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, create_engine, func, make_url, select, text

from costsleuth.db import migrate, models
from costsleuth.db.session import create_app_engine, tenant_session

DAY = date(2026, 1, 15)
NOW = datetime(2026, 1, 15, tzinfo=UTC)


@dataclass(frozen=True)
class Database:
    admin_url: str
    app_url: str


@pytest.fixture(scope="session")
def database() -> Iterator[Database]:
    raw = os.environ.get("COSTSLEUTH_TEST_DATABASE_URL")
    if not raw:
        if os.environ.get("CI"):
            pytest.fail("CI must set COSTSLEUTH_TEST_DATABASE_URL")
        pytest.skip("set COSTSLEUTH_TEST_DATABASE_URL to run database tests")

    name = f"costsleuth_test_{secrets.token_hex(4)}"  # used for both database and login role
    server = create_engine(raw, isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    admin = make_url(raw).set(database=name)
    app = admin.set(username=name, password=secrets.token_hex(16))
    db = Database(
        admin.render_as_string(hide_password=False), app.render_as_string(hide_password=False)
    )
    try:
        migrate.upgrade(db.admin_url, db.app_url)
        yield db
    finally:
        with server.connect() as conn:
            conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
            conn.execute(text(f"DROP ROLE IF EXISTS {name}"))
        server.dispose()


@pytest.fixture(scope="session")
def admin_engine(database: Database) -> Iterator[Engine]:
    engine = create_engine(database.admin_url)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def app_engine(database: Database) -> Iterator[Engine]:
    engine = create_app_engine(database.app_url)
    yield engine
    engine.dispose()


@dataclass(frozen=True)
class Seeded:
    tenant_id: UUID
    run_id: UUID
    anomaly_id: UUID


def seed(engine: Engine, name: str) -> Seeded:
    s = Seeded(uuid4(), uuid4(), uuid4())
    t = s.tenant_id
    sub = uuid4()
    money = Decimal("1.5")
    with tenant_session(engine, t) as session:
        session.execute(select(func.ensure_cost_daily_partition(DAY)))
        session.add(models.Tenant(id=t, display_name=name, entra_tenant_id=uuid4()))
        session.flush()
        session.add_all(
            [
                models.IngestionRun(id=s.run_id, tenant_id=t, source="query", scope="/x"),
                models.Anomaly(
                    id=s.anomaly_id,
                    tenant_id=t,
                    level="sub",
                    key=str(sub),
                    granularity="dod",
                    period_start=DAY,
                    period_end=DAY,
                    baseline=money,
                    actual=money,
                    delta=money,
                    currency="USD",
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                models.AppUser(tenant_id=t, entra_oid=uuid4(), role="viewer"),
                models.ScopeGrant(tenant_id=t, arm_scope_id="/x", kind="sub", tier="read"),
                models.ResourceSnapshot(
                    tenant_id=t,
                    resource_id="/x/vm",
                    snapshot_date=DAY,
                    type="vm",
                    subscription_id=sub,
                    props_hash="h",
                ),
                models.ResourceChange(
                    tenant_id=t,
                    resource_id="/x/vm",
                    change_time=NOW,
                    change_type="update",
                    source="arg",
                    source_event_id="e1",
                ),
                models.CostDaily(
                    tenant_id=t,
                    usage_date=DAY,
                    subscription_id=sub,
                    meter_id="m",
                    currency="USD",
                    cost_actual=money,
                    ingestion_run_id=s.run_id,
                ),
                models.AnomalyDriver(
                    tenant_id=t, anomaly_id=s.anomaly_id, delta=money, share=Decimal(1), rank=1
                ),
                models.Explanation(
                    tenant_id=t,
                    anomaly_id=s.anomaly_id,
                    evidence={},
                    evidence_sha256="h",
                    prompt_version="1",
                    model="m",
                    output={},
                    validation="pass",
                ),
                models.AdvisorRec(tenant_id=t, rec_id="r", impact="high", raw={}),
                models.AuditEvent(
                    tenant_id=t,
                    seq=1,
                    at=NOW,
                    actor="system",
                    action="seed",
                    result="ok",
                    prev_hash="",
                    hash="h",
                ),
            ]
        )
    return s


@pytest.fixture(scope="session")
def tenants(app_engine: Engine) -> tuple[Seeded, Seeded]:
    return seed(app_engine, "a"), seed(app_engine, "b")
