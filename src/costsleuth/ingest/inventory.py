"""Daily inventory snapshot: every resource in the tenant's subscriptions.

One run writes one ``resource_snapshot`` row per resource for the snapshot date,
replacing that date's rows if it runs again. A resource missing from a day's
snapshot no longer existed (or was no longer visible) that day.

``props_hash`` fingerprints the resource's configuration (kind, sku, plan and
properties) so later steps can find the days it changed. ``properties.extended``
is left out: it holds runtime state such as VM power state, which isn't
configuration.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Engine, update
from sqlalchemy.dialects.postgresql import insert

from costsleuth.azure import resource_graph
from costsleuth.azure.arm import list_subscriptions
from costsleuth.azure.http import AzureClient
from costsleuth.db.models import IngestionRun, ResourceSnapshot, Tenant
from costsleuth.db.session import tenant_session

log = logging.getLogger(__name__)

INVENTORY_KQL = """
resources
| project id, type, kind, sku, plan, location, resourceGroup, subscriptionId, tenantId,
          tags, properties
| order by id asc
"""
_UPSERT_CHUNK = 1000


class WrongTenantError(RuntimeError):
    """Azure returned data for a tenant other than the one being ingested."""


@dataclass(frozen=True)
class InventoryResult:
    run_id: UUID
    subscriptions: int
    resources: int


def props_hash(row: dict[str, Any]) -> str:
    properties = dict(row.get("properties") or {})
    properties.pop("extended", None)
    config = {
        "kind": row.get("kind"),
        "sku": row.get("sku"),
        "plan": row.get("plan"),
        "properties": properties,
    }
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def sku_of(row: dict[str, Any]) -> str | None:
    """The size that drives cost: ``sku.name``, or a VM's ``hardwareProfile.vmSize``."""
    sku = row.get("sku")
    if isinstance(sku, dict) and sku.get("name"):
        return str(sku["name"])
    vm_size = ((row.get("properties") or {}).get("hardwareProfile") or {}).get("vmSize")
    return str(vm_size) if vm_size else None


def to_snapshot(row: dict[str, Any], tenant_id: UUID, snapshot_date: date) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id,
        "resource_id": str(row["id"]).lower(),
        "snapshot_date": snapshot_date,
        "type": str(row["type"]).lower(),
        "sku": sku_of(row),
        "location": row.get("location") or None,
        "resource_group": (row.get("resourceGroup") or "").lower() or None,
        "subscription_id": UUID(row["subscriptionId"]),
        "tags": row.get("tags") or {},
        "props_hash": props_hash(row),
    }


def ingest_inventory(
    engine: Engine,
    client: AzureClient,
    tenant_id: UUID,
    *,
    snapshot_date: date | None = None,
    subscriptions: Sequence[UUID] | None = None,
) -> InventoryResult:
    """Snapshot the tenant's resources into ``resource_snapshot``."""
    day = snapshot_date or datetime.now(UTC).date()
    with tenant_session(engine, tenant_id) as s:
        tenant = s.get(Tenant, tenant_id)
        if tenant is None:
            raise LookupError(f"tenant {tenant_id} is not registered")
        if tenant.entra_tenant_id != client.tenant_id:
            raise WrongTenantError(
                f"tenant {tenant_id} is Entra tenant {tenant.entra_tenant_id}, "
                f"but the Azure client is signed in to {client.tenant_id}"
            )
        entra_tenant = tenant.entra_tenant_id
        run = IngestionRun(tenant_id=tenant_id, source="arg", scope="inventory")
        s.add(run)
        s.flush()
        run_id = run.id

    try:
        subs = list(subscriptions) if subscriptions is not None else list_subscriptions(client)
        snapshots: dict[str, dict[str, Any]] = {}
        for row in resource_graph.query(client, INVENTORY_KQL, subs):
            if UUID(row["tenantId"]) != entra_tenant:
                raise WrongTenantError(f"resource {row['id']} belongs to tenant {row['tenantId']}")
            snap = to_snapshot(row, tenant_id, day)
            snapshots[snap["resource_id"]] = snap  # an unstable page can repeat a row

        rows = list(snapshots.values())
        with tenant_session(engine, tenant_id) as s:
            for start in range(0, len(rows), _UPSERT_CHUNK):
                stmt = insert(ResourceSnapshot).values(rows[start : start + _UPSERT_CHUNK])
                s.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["tenant_id", "resource_id", "snapshot_date"],
                        set_={
                            c: stmt.excluded[c]
                            for c in rows[0]
                            if c not in {"tenant_id", "resource_id", "snapshot_date"}
                        },
                    )
                )
            s.execute(
                update(IngestionRun)
                .where(IngestionRun.id == run_id)
                .values(
                    status="succeeded",
                    rows=len(rows),
                    finished_at=datetime.now(UTC),
                    window_start=day,
                    window_end=day,
                )
            )
    except Exception as exc:
        with tenant_session(engine, tenant_id) as s:
            s.execute(
                update(IngestionRun)
                .where(IngestionRun.id == run_id)
                .values(status="failed", finished_at=datetime.now(UTC), error=str(exc)[:2000])
            )
        raise

    log.info("inventory: %d resources in %d subscriptions", len(rows), len(subs))
    return InventoryResult(run_id, len(subs), len(rows))
