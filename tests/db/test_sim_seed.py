from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import Engine, func, select

from costsleuth.db.models import CostDaily, IngestionRun, ResourceChange, ResourceSnapshot, Tenant
from costsleuth.db.session import tenant_session
from costsleuth.ingest.inventory import ingest_inventory
from costsleuth.ingest.runs import WrongTenantError
from costsleuth.sim.seed import SimulationExistsError, seed, sim_tenant_id
from fakes import fake_client

END = date(2026, 12, 18)


def test_seed_writes_a_labelled_tenant_once(app_engine: Engine) -> None:
    scenario = seed(app_engine, "seedtest", end=END)
    tid = sim_tenant_id("seedtest")
    with tenant_session(app_engine, tid) as s:
        tenant = s.get(Tenant, tid)
        assert tenant is not None
        assert tenant.simulated
        assert "simulated" in tenant.display_name
        for model, expected in (
            (CostDaily, len(scenario.costs)),
            (ResourceSnapshot, len(scenario.snapshots)),
            (ResourceChange, len(scenario.changes)),
        ):
            assert s.scalar(select(func.count()).select_from(model)) == expected
        run = s.scalars(select(IngestionRun)).one()
        assert (run.source, run.status) == ("sim", "succeeded")

    with pytest.raises(SimulationExistsError):
        seed(app_engine, "seedtest", end=END)


def test_real_ingest_refuses_a_simulated_tenant(app_engine: Engine) -> None:
    scenario = seed(app_engine, "noazure", end=END)
    with (
        fake_client(lambda r: None, scenario.entra_tenant_id) as c,  # type: ignore[arg-type, return-value]
        pytest.raises(WrongTenantError, match="simulated"),
    ):
        ingest_inventory(app_engine, c, sim_tenant_id("noazure"))
