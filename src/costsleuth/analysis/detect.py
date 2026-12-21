"""Run anomaly detection for one tenant and store the results.

Reads amortized daily cost from ``cost_daily`` (actual cost where amortized is
missing), runs :func:`costsleuth.analysis.anomaly.detect`, and upserts each
anomaly on (level, key, granularity, start). A later run that extends an
anomaly updates it in place and replaces its drivers. Anomalies are never
deleted: explanations refer to them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import Engine, delete, func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from costsleuth.analysis.anomaly import NO_RESOURCE, CostPoint, Thresholds, detect
from costsleuth.db.models import Anomaly as AnomalyRow
from costsleuth.db.models import AnomalyDriver, CostDaily
from costsleuth.db.session import tenant_session

_UPDATABLE = ("period_end", "baseline", "actual", "delta", "currency", "score", "provisional")


def _driver_ids(key: str) -> tuple[str | None, str | None]:
    """Split a resource or meter series key into (resource_id, meter_id)."""
    resource, _, meter = key.partition("|")
    if resource.endswith(NO_RESOURCE):
        return None, meter or None
    return resource, meter or None


@dataclass(frozen=True)
class DetectResult:
    anomalies: int
    provisional: int


def load_points(engine: Engine, tenant_id: UUID) -> list[CostPoint]:
    with tenant_session(engine, tenant_id) as s:
        rows = s.execute(
            select(
                CostDaily.usage_date,
                CostDaily.subscription_id,
                CostDaily.resource_group,
                CostDaily.resource_id,
                CostDaily.service_name,
                CostDaily.meter_id,
                func.coalesce(CostDaily.cost_amortized, CostDaily.cost_actual, 0),
                CostDaily.currency,
            )
        ).all()
    return [
        CostPoint(d, str(sub), rg, rid, svc, meter, cost, cur)
        for d, sub, rg, rid, svc, meter, cost, cur in rows
    ]


def run_detection(
    engine: Engine,
    tenant_id: UUID,
    *,
    thresholds: Thresholds | None = None,
    evaluate_from: date | None = None,
    levels: Sequence[str] = ("sub", "resource"),
) -> DetectResult:
    found = detect(
        load_points(engine, tenant_id),
        levels=levels,
        thresholds=thresholds,
        evaluate_from=evaluate_from,
    )
    with tenant_session(engine, tenant_id) as s:
        for a in found:
            values = {
                "tenant_id": tenant_id,
                "level": a.level,
                "key": a.key,
                "granularity": a.granularity,
                "period_start": a.period_start,
                "period_end": a.period_end,
                "baseline": a.baseline,
                "actual": a.actual,
                "delta": a.delta,
                "currency": a.currency,
                "score": a.score,
                "provisional": a.provisional,
            }
            stmt = pg_insert(AnomalyRow).values(values)
            anomaly_id = s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["tenant_id", "level", "key", "granularity", "period_start"],
                    set_={c: stmt.excluded[c] for c in _UPDATABLE},
                ).returning(AnomalyRow.id)
            ).scalar_one()
            s.execute(delete(AnomalyDriver).where(AnomalyDriver.anomaly_id == anomaly_id))
            if a.drivers:
                s.execute(
                    insert(AnomalyDriver).values(
                        [
                            {
                                "tenant_id": tenant_id,
                                "anomaly_id": anomaly_id,
                                "resource_id": _driver_ids(d.key)[0],
                                "meter_id": _driver_ids(d.key)[1],
                                "delta": d.delta,
                                "share": d.share,
                                "rank": rank,
                            }
                            for rank, d in enumerate(a.drivers, start=1)
                        ]
                    )
                )
    return DetectResult(len(found), sum(a.provisional for a in found))
