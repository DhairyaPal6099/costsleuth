"""Cost ingest end to end against PostgreSQL, with the Query API faked."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import Engine, select

from cost_data import FakeCostQuery, money
from costsleuth.db.models import CostDaily, IngestionRun, Tenant
from costsleuth.db.session import tenant_session
from costsleuth.ingest.costs import ingest_costs
from fakes import fake_client

VM = "/subscriptions/x/resourceGroups/RG-A/providers/Microsoft.Compute/virtualMachines/VM1"


def register(engine: Engine) -> tuple[UUID, UUID]:
    tenant_id, entra = uuid4(), uuid4()
    with tenant_session(engine, tenant_id) as s:
        s.add(Tenant(id=tenant_id, display_name="cost", entra_tenant_id=entra))
    return tenant_id, entra


def costs(engine: Engine, tenant_id: UUID) -> list[tuple[date, str | None, Decimal, Decimal]]:
    with tenant_session(engine, tenant_id) as s:
        rows = s.execute(
            select(CostDaily.usage_date, CostDaily.resource_id, CostDaily.cost_actual,
                   CostDaily.cost_amortized)
            .order_by(CostDaily.usage_date, CostDaily.resource_id)
        )  # fmt: skip
        return [tuple(r) for r in rows]  # type: ignore[misc]


def test_ingest_merges_bases_and_replaces_the_window(app_engine: Engine) -> None:
    tenant_id, entra = register(app_engine)
    sub = uuid4()
    fake = FakeCostQuery(
        {
            "ActualCost": [
                [money("1.25"), 20260130, VM, "m", "USD"],
                [money("2.50"), 20260201, VM, "m", "USD"],
                [money("100"), 20260201, "", "ri", "USD"],
            ],
            "AmortizedCost": [
                [money("1.25"), 20260130, VM, "m", "USD"],
                [money("3.75"), 20260201, VM, "m", "USD"],
            ],
        }
    )
    with fake_client(fake, entra) as c:
        result = ingest_costs(
            app_engine, c, tenant_id, start=date(2026, 1, 30), end=date(2026, 2, 1),
            subscriptions=[sub],
        )  # fmt: skip

        assert (result.rows, result.qpu) == (3, Decimal(4))  # 2 months x 2 cost types
        assert costs(app_engine, tenant_id) == [
            (date(2026, 1, 30), VM.lower(), Decimal("1.25"), Decimal("1.25")),
            (date(2026, 2, 1), VM.lower(), Decimal("2.5"), Decimal("3.75")),
            (date(2026, 2, 1), None, Decimal("100"), Decimal("0")),
        ]

        # Azure corrects 1 Feb and the reservation row disappears; 30 Jan is outside
        # the second window and must stay as it was.
        fake.rows = {
            "ActualCost": [[money("9"), 20260201, VM, "m", "USD"]],
            "AmortizedCost": [[money("9"), 20260201, VM, "m", "USD"]],
        }
        ingest_costs(
            app_engine, c, tenant_id, start=date(2026, 2, 1), end=date(2026, 2, 1),
            subscriptions=[sub],
        )  # fmt: skip

    assert costs(app_engine, tenant_id) == [
        (date(2026, 1, 30), VM.lower(), Decimal("1.25"), Decimal("1.25")),
        (date(2026, 2, 1), VM.lower(), Decimal("9"), Decimal("9")),
    ]
    with tenant_session(app_engine, tenant_id) as s:
        runs = s.execute(select(IngestionRun.status, IngestionRun.qpu_used)).all()
    assert sorted(runs) == [("succeeded", Decimal("2")), ("succeeded", Decimal("4"))]
