"""Inventory ingest end to end against PostgreSQL, with Azure faked."""

from __future__ import annotations

from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, select

from costsleuth.db.models import IngestionRun, ResourceSnapshot, Tenant
from costsleuth.db.session import tenant_session
from costsleuth.ingest.inventory import WrongTenantError, ingest_inventory
from fakes import FakeAzure, fake_client, resource

DAY = date(2026, 3, 1)


def register(engine: Engine) -> tuple[UUID, UUID]:
    tenant_id, entra = uuid4(), uuid4()
    with tenant_session(engine, tenant_id) as s:
        s.add(Tenant(id=tenant_id, display_name="inv", entra_tenant_id=entra))
    return tenant_id, entra


def snapshots(engine: Engine, tenant_id: UUID) -> list[ResourceSnapshot]:
    with tenant_session(engine, tenant_id) as s:
        rows = list(s.scalars(select(ResourceSnapshot).order_by(ResourceSnapshot.resource_id)))
        s.expunge_all()
        return rows


def runs(engine: Engine, tenant_id: UUID) -> list[IngestionRun]:
    with tenant_session(engine, tenant_id) as s:
        rows = list(s.scalars(select(IngestionRun).order_by(IngestionRun.started_at)))
        s.expunge_all()
        return rows


def test_snapshots_every_resource_and_records_the_run(app_engine: Engine) -> None:
    tenant_id, entra = register(app_engine)
    subs = [uuid4(), uuid4()]
    fake = FakeAzure(entra, subs, [resource(s, entra, f"vm{i}") for s in subs for i in range(3)])
    with fake_client(fake, entra) as c:
        result = ingest_inventory(app_engine, c, tenant_id, snapshot_date=DAY)

    assert (result.subscriptions, result.resources) == (2, 6)
    rows = snapshots(app_engine, tenant_id)
    assert len(rows) == 6
    assert {r.snapshot_date for r in rows} == {DAY}
    assert all(r.sku == "Standard_B2s" and r.tags == {"env": "dev"} for r in rows)
    (run,) = runs(app_engine, tenant_id)
    assert (run.id, run.status, run.rows, run.source) == (result.run_id, "succeeded", 6, "arg")


def test_rerun_on_the_same_day_replaces_rows(app_engine: Engine) -> None:
    tenant_id, entra = register(app_engine)
    sub = uuid4()
    fake = FakeAzure(entra, [sub], [resource(sub, entra, "vm")])
    with fake_client(fake, entra) as c:
        ingest_inventory(app_engine, c, tenant_id, snapshot_date=DAY)
        first = snapshots(app_engine, tenant_id)[0].props_hash
        fake.rows = [resource(sub, entra, "vm", properties={"hardwareProfile": {"vmSize": "D4"}})]
        ingest_inventory(app_engine, c, tenant_id, snapshot_date=DAY)

    (row,) = snapshots(app_engine, tenant_id)
    assert (row.sku, row.props_hash != first) == ("D4", True)


def test_row_from_another_tenant_fails_the_run_and_writes_nothing(app_engine: Engine) -> None:
    tenant_id, entra = register(app_engine)
    sub = uuid4()
    fake = FakeAzure(entra, [sub], [resource(sub, entra, "a"), resource(sub, uuid4(), "b")])
    with fake_client(fake, entra) as c, pytest.raises(WrongTenantError):
        ingest_inventory(app_engine, c, tenant_id, snapshot_date=DAY)

    assert snapshots(app_engine, tenant_id) == []
    (run,) = runs(app_engine, tenant_id)
    assert run.status == "failed"
    assert "belongs to tenant" in (run.error or "")


def test_refuses_a_client_signed_in_to_another_tenant(app_engine: Engine) -> None:
    tenant_id, _ = register(app_engine)
    with fake_client(FakeAzure(uuid4(), [], []), uuid4()) as c, pytest.raises(WrongTenantError):
        ingest_inventory(app_engine, c, tenant_id, snapshot_date=DAY)
    assert runs(app_engine, tenant_id) == []
