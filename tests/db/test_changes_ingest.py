"""Change ingest end to end against PostgreSQL, with Azure faked."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, select

from changes_data import activity_event, arg_change
from costsleuth.db.models import IngestionRun, ResourceChange, Tenant
from costsleuth.db.session import tenant_session
from costsleuth.ingest.changes import ingest_changes
from costsleuth.ingest.runs import WrongTenantError
from fakes import FakeAzure, fake_client

NOW = datetime(2026, 12, 20, tzinfo=UTC)


def register(engine: Engine) -> tuple[UUID, UUID]:
    tenant_id, entra = uuid4(), uuid4()
    with tenant_session(engine, tenant_id) as s:
        s.add(Tenant(id=tenant_id, display_name="chg", entra_tenant_id=entra))
    return tenant_id, entra


def stored(engine: Engine, tenant_id: UUID) -> list[tuple[str, str, str]]:
    with tenant_session(engine, tenant_id) as s:
        rows = s.execute(
            select(ResourceChange.source, ResourceChange.source_event_id, ResourceChange.actor_type)
            .order_by(ResourceChange.source, ResourceChange.source_event_id)
        )  # fmt: skip
        return [tuple(r) for r in rows]  # type: ignore[misc]


def statuses(engine: Engine, tenant_id: UUID) -> list[tuple[str, str]]:
    with tenant_session(engine, tenant_id) as s:
        rows = s.execute(select(IngestionRun.source, IngestionRun.status))
        return sorted(tuple(r) for r in rows)  # type: ignore[misc]


def test_ingests_both_sources_and_dedupes_on_rerun(app_engine: Engine) -> None:
    tenant_id, entra = register(app_engine)
    sub = uuid4()
    fake = FakeAzure(entra, [sub], [arg_change(sub, entra, f"vm{i}", f"c{i}") for i in range(3)])
    fake.activity = {
        str(sub): [
            activity_event(sub, entra, "e1"),
            activity_event(sub, entra, "e2", status="Started"),
            activity_event(sub, entra, "e3", caller="0b1f5ad3-1a2b-4c3d-8e9f-001122334455"),
        ]
    }
    with fake_client(fake, entra) as c:
        first = ingest_changes(app_engine, c, tenant_id, now=NOW)
        again = ingest_changes(app_engine, c, tenant_id, now=NOW)

    assert (first.arg_changes, first.activity_changes) == (3, 2)
    assert (again.arg_changes, again.activity_changes) == (0, 0)
    assert stored(app_engine, tenant_id) == [
        ("activity", "e1", "user"),
        ("activity", "e3", "service_principal"),
        ("arg", "c0", "user"),
        ("arg", "c1", "user"),
        ("arg", "c2", "user"),
    ]
    assert (
        statuses(app_engine, tenant_id)
        == [("activity", "succeeded")] * 2 + [("arg", "succeeded")] * 2
    )

    (req, _) = fake.activity_requests
    assert "eventTimestamp ge '2026-12-06T00:00:00Z'" in req.url.params["$filter"]
    assert req.url.params["api-version"] == "2015-04-01"


def test_event_from_another_tenant_fails_that_source(app_engine: Engine) -> None:
    tenant_id, entra = register(app_engine)
    sub = uuid4()
    fake = FakeAzure(entra, [sub], [arg_change(sub, entra, "vm", "ok")])
    fake.activity = {str(sub): [activity_event(sub, uuid4(), "intruder")]}
    with fake_client(fake, entra) as c, pytest.raises(WrongTenantError):
        ingest_changes(app_engine, c, tenant_id, now=NOW)

    assert stored(app_engine, tenant_id) == [("arg", "ok", "user")]
    assert statuses(app_engine, tenant_id) == [("activity", "failed"), ("arg", "succeeded")]
