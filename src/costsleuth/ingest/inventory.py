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

from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql import insert

from costsleuth.azure import resource_graph
from costsleuth.azure.arm import list_subscriptions
from costsleuth.azure.http import AzureClient
from costsleuth.db.models import ResourceSnapshot
from costsleuth.db.session import tenant_session
from costsleuth.ingest.runs import WrongTenantError, check_row_tenant, entra_tenant_of, recorded_run

__all__ = ["InventoryResult", "WrongTenantError", "ingest_inventory"]

log = logging.getLogger(__name__)

INVENTORY_KQL = """
resources
| project id, type, kind, sku, plan, location, resourceGroup, subscriptionId, tenantId,
          tags, properties
| order by id asc
"""
_UPSERT_CHUNK = 1000
_UPDATABLE = ("type", "sku", "location", "resource_group", "subscription_id", "tags", "props_hash")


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
    entra_tenant = entra_tenant_of(engine, client, tenant_id)

    with recorded_run(engine, tenant_id, "arg", "inventory", day, day) as run:
        subs = list(subscriptions) if subscriptions is not None else list_subscriptions(client)
        snapshots: dict[str, dict[str, Any]] = {}
        for row in resource_graph.query(client, INVENTORY_KQL, subs):
            check_row_tenant(row.get("tenantId"), entra_tenant, f"resource {row['id']}")
            snap = to_snapshot(row, tenant_id, day)
            snapshots[snap["resource_id"]] = snap  # an unstable page can repeat a row

        rows = list(snapshots.values())
        with tenant_session(engine, tenant_id) as s:
            for start in range(0, len(rows), _UPSERT_CHUNK):
                stmt = insert(ResourceSnapshot).values(rows[start : start + _UPSERT_CHUNK])
                s.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["tenant_id", "resource_id", "snapshot_date"],
                        set_={c: stmt.excluded[c] for c in _UPDATABLE},
                    )
                )
        run.rows = len(rows)

    log.info("inventory: %d resources in %d subscriptions", len(rows), len(subs))
    return InventoryResult(run.id, len(subs), len(rows))
