"""Daily cost per resource and meter from the Cost Management Query API.

For each subscription and day in the window, the run replaces whatever
``cost_daily`` held with fresh numbers, so re-running is harmless and late
corrections from Azure land. By default the window is the last 3 days: cost data
keeps changing for a while after the day ends.

Each (day, resource, meter) row carries both actual and amortized cost. They come
from two queries; a key missing from one of them cost nothing on that basis (for
example, usage covered by a reservation has amortized cost but no actual cost).
The Query API allows only two group-by dimensions, so pricing model, commitment,
service and meter names stay empty here; the export reader (Task 13) fills them.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Engine, delete, func, insert, select, update

from costsleuth.azure.arm import list_subscriptions
from costsleuth.azure.cost_query import CostRow, month_chunks, query_subscription
from costsleuth.azure.http import AzureClient
from costsleuth.db.models import CostDaily, IngestionRun
from costsleuth.db.session import tenant_session
from costsleuth.ingest.runs import entra_tenant_of, recorded_run

log = logging.getLogger(__name__)

DEFAULT_LOOKBACK_DAYS = 3
_INSERT_CHUNK = 1000


@dataclass(frozen=True)
class CostsResult:
    run_id: UUID
    subscriptions: int
    rows: int
    qpu: Decimal


def resource_group_of(resource_id: str | None) -> str | None:
    if not resource_id:
        return None
    parts = resource_id.lower().split("/")
    try:
        return parts[parts.index("resourcegroups") + 1] or None
    except (ValueError, IndexError):
        return None


def merge(
    actual: Sequence[CostRow], amortized: Sequence[CostRow]
) -> dict[tuple[date, str | None, str, str], dict[str, Decimal]]:
    merged: dict[tuple[date, str | None, str, str], dict[str, Decimal]] = {}
    for column, rows in (("cost_actual", actual), ("cost_amortized", amortized)):
        for r in rows:
            key = (r.usage_date, r.resource_id, r.meter_id, r.currency)
            slot = merged.setdefault(key, {"cost_actual": Decimal(0), "cost_amortized": Decimal(0)})
            slot[column] += r.cost
    return merged


def ingest_costs(
    engine: Engine,
    client: AzureClient,
    tenant_id: UUID,
    *,
    start: date | None = None,
    end: date | None = None,
    subscriptions: Sequence[UUID] | None = None,
) -> CostsResult:
    """Replace ``cost_daily`` for ``[start, end]`` (inclusive) in every subscription."""
    today = datetime.now(UTC).date()
    end = end or today
    start = start or end - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    if start > end:
        raise ValueError(f"start {start} is after end {end}")
    entra_tenant_of(engine, client, tenant_id)
    subs = list(subscriptions) if subscriptions is not None else list_subscriptions(client)

    total_rows = 0
    total_qpu = Decimal(0)
    with recorded_run(engine, tenant_id, "query", "subscriptions", start, end) as run:
        for sub in subs:
            actual: list[CostRow] = []
            amortized: list[CostRow] = []
            for lo, hi in month_chunks(start, end):
                a = query_subscription(client, sub, "ActualCost", lo, hi)
                m = query_subscription(client, sub, "AmortizedCost", lo, hi)
                actual += a.rows
                amortized += m.rows
                total_qpu += a.qpu + m.qpu

            rows: list[dict[str, Any]] = [
                {
                    "tenant_id": tenant_id,
                    "usage_date": day,
                    "subscription_id": sub,
                    "resource_group": resource_group_of(resource),
                    "resource_id": resource,
                    "meter_id": meter,
                    "currency": currency,
                    "ingestion_run_id": run.id,
                    **costs,
                }
                for (day, resource, meter, currency), costs in merge(actual, amortized).items()
                if start <= day <= end
            ]
            with tenant_session(engine, tenant_id) as s:
                for lo, _ in month_chunks(start, end):
                    s.execute(select(func.ensure_cost_daily_partition(lo)))
                s.execute(
                    delete(CostDaily).where(
                        CostDaily.subscription_id == sub,
                        CostDaily.usage_date.between(start, end),
                    )
                )
                for i in range(0, len(rows), _INSERT_CHUNK):
                    s.execute(insert(CostDaily).values(rows[i : i + _INSERT_CHUNK]))
            total_rows += len(rows)
            log.info("costs: subscription %s, %d rows", sub, len(rows))
        run.rows = total_rows

    with tenant_session(engine, tenant_id) as s:
        s.execute(update(IngestionRun).where(IngestionRun.id == run.id).values(qpu_used=total_qpu))
    return CostsResult(run.id, len(subs), total_rows, total_qpu)
