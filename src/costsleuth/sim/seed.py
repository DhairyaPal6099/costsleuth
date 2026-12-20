"""Write a simulated tenant into the database through the normal tables."""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import Engine, func, insert, select

from costsleuth.azure.cost_query import month_chunks
from costsleuth.db.models import CostDaily, ResourceChange, ResourceSnapshot, Tenant
from costsleuth.db.session import tenant_session
from costsleuth.ingest.runs import recorded_run
from costsleuth.sim.generator import CURRENCY, Scenario, generate, sim_uuid

_CHUNK = 1000


class SimulationExistsError(RuntimeError):
    """A simulated tenant with this name is already in the database."""


def sim_tenant_id(name: str) -> UUID:
    return sim_uuid("tenant", name)


def seed(engine: Engine, name: str = "demo", *, end: date, seed: int = 42) -> Scenario:
    """Create the simulated tenant ``name`` and fill it; return the scenario written."""
    scenario = generate(name, end=end, seed=seed)
    tenant_id = sim_tenant_id(name)
    with tenant_session(engine, tenant_id) as s:
        if s.get(Tenant, tenant_id) is not None:
            raise SimulationExistsError(f"simulated tenant {name!r} ({tenant_id}) already exists")
        s.add(
            Tenant(
                id=tenant_id,
                display_name=f"{name} (simulated)",
                entra_tenant_id=scenario.entra_tenant_id,
                billing_currency=CURRENCY,
                simulated=True,
            )
        )

    with recorded_run(engine, tenant_id, "sim", "simulator", scenario.start, scenario.end) as run:
        with tenant_session(engine, tenant_id) as s:
            for lo, _ in month_chunks(scenario.start, scenario.end):
                s.execute(select(func.ensure_cost_daily_partition(lo)))
            for model, rows in (
                (CostDaily, [{**r, "ingestion_run_id": run.id} for r in scenario.costs]),
                (ResourceSnapshot, scenario.snapshots),
                (ResourceChange, scenario.changes),
            ):
                _insert(s, model, tenant_id, rows)
        run.rows = len(scenario.costs)
    return scenario


def _insert(session: Any, model: Any, tenant_id: UUID, rows: list[dict[str, Any]]) -> None:
    for i in range(0, len(rows), _CHUNK):
        session.execute(
            insert(model).values([{**r, "tenant_id": tenant_id} for r in rows[i : i + _CHUNK]])
        )
