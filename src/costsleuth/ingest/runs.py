"""Bookkeeping shared by every ingest: the tenant check and the ``ingestion_run`` row."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy import Engine, update

from costsleuth.azure.http import AzureClient
from costsleuth.db.models import IngestionRun, Tenant
from costsleuth.db.session import tenant_session


class WrongTenantError(RuntimeError):
    """Azure returned data for a tenant other than the one being ingested."""


def entra_tenant_of(engine: Engine, client: AzureClient, tenant_id: UUID) -> UUID:
    """The tenant's Entra ID, after checking the client is signed in to that tenant."""
    with tenant_session(engine, tenant_id) as s:
        tenant = s.get(Tenant, tenant_id)
        if tenant is None:
            raise LookupError(f"tenant {tenant_id} is not registered")
        if tenant.simulated:
            raise WrongTenantError(f"tenant {tenant_id} is simulated; it has no Azure data")
        if tenant.entra_tenant_id != client.tenant_id:
            raise WrongTenantError(
                f"tenant {tenant_id} is Entra tenant {tenant.entra_tenant_id}, "
                f"but the Azure client is signed in to {client.tenant_id}"
            )
        return tenant.entra_tenant_id


def check_row_tenant(row_tenant: object, expected: UUID, what: str) -> None:
    """Refuse a row that names a different tenant (missing tenant IDs pass)."""
    if row_tenant and UUID(str(row_tenant)) != expected:
        raise WrongTenantError(f"{what} belongs to tenant {row_tenant}")


@dataclass
class Run:
    id: UUID
    rows: int = 0


@contextmanager
def recorded_run(
    engine: Engine,
    tenant_id: UUID,
    source: str,
    scope: str,
    window_start: date | None = None,
    window_end: date | None = None,
) -> Iterator[Run]:
    """Record an ingestion run: ``running`` now, then ``succeeded`` or ``failed``.

    The row is committed before the work starts, so a crash still leaves a trace.
    Set ``run.rows`` before leaving the block.
    """
    with tenant_session(engine, tenant_id) as s:
        row = IngestionRun(
            tenant_id=tenant_id,
            source=source,
            scope=scope,
            window_start=window_start,
            window_end=window_end,
        )
        s.add(row)
        s.flush()
        run = Run(row.id)

    try:
        yield run
    except BaseException as exc:
        _finish(engine, tenant_id, run.id, status="failed", error=f"{type(exc).__name__}: {exc}")
        raise
    _finish(engine, tenant_id, run.id, status="succeeded", rows=run.rows)


def _finish(engine: Engine, tenant_id: UUID, run_id: UUID, **values: object) -> None:
    if isinstance(values.get("error"), str):
        values["error"] = str(values["error"])[:2000]
    with tenant_session(engine, tenant_id) as s:
        s.execute(
            update(IngestionRun)
            .where(IngestionRun.id == run_id)
            .values(finished_at=datetime.now(UTC), **values)
        )
