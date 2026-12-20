from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from cost_data import FakeCostQuery, money
from costsleuth.azure.cost_query import (
    UnexpectedResponseError,
    month_chunks,
    parse_rows,
    query_body,
    query_subscription,
)
from costsleuth.ingest.costs import merge, resource_group_of
from fakes import fake_client

TENANT = UUID("11111111-1111-1111-1111-111111111111")
VM = "/subscriptions/x/resourceGroups/RG-A/providers/Microsoft.Compute/virtualMachines/VM1"


def test_month_chunks_split_on_calendar_months() -> None:
    assert list(month_chunks(date(2026, 1, 30), date(2026, 3, 2))) == [
        (date(2026, 1, 30), date(2026, 1, 31)),
        (date(2026, 2, 1), date(2026, 2, 28)),
        (date(2026, 3, 1), date(2026, 3, 2)),
    ]
    assert list(month_chunks(date(2026, 1, 2), date(2026, 1, 1))) == []


def test_query_body_groups_by_resource_and_meter_daily() -> None:
    body = query_body("AmortizedCost", date(2026, 1, 1), date(2026, 1, 31))
    assert body["type"] == "AmortizedCost"
    assert body["timePeriod"] == {"from": "2026-01-01T00:00:00Z", "to": "2026-01-31T23:59:59Z"}
    assert body["dataset"]["granularity"] == "Daily"
    assert [g["name"] for g in body["dataset"]["grouping"]] == ["ResourceId", "MeterId"]


def test_parse_rows_by_column_name_with_exact_money() -> None:
    props = {
        "columns": [{"name": n} for n in ("Currency", "MeterId", "PreTaxCost", "ResourceId",
                                          "UsageDate")],
        "rows": [["usd", "m1", Decimal("0.1234567"), VM, 20260105], ["USD", "m2", 2, "", 20260105]],
    }  # fmt: skip
    first, second = parse_rows(props)
    assert first.cost == Decimal("0.1234567")
    assert first.usage_date == date(2026, 1, 5)
    assert first.resource_id == VM.lower()
    assert first.currency == "USD"
    assert second.resource_id is None


def test_parse_rows_rejects_unknown_shape() -> None:
    with pytest.raises(UnexpectedResponseError):
        parse_rows({"columns": [{"name": "Cost"}], "rows": []})


def test_query_pages_with_same_body_and_counts_qpu() -> None:
    sub = uuid4()
    rows = [[money("1.10"), 20260101 + i, VM, "m", "USD"] for i in range(5)]
    fake = FakeCostQuery({"ActualCost": rows}, page_size=2)
    with fake_client(fake, TENANT) as c:
        result = query_subscription(c, sub, "ActualCost", date(2026, 1, 1), date(2026, 1, 31))
    assert len(result.rows) == 5
    assert result.rows[0].cost == Decimal("1.10")
    assert result.qpu == 3
    assert len(fake.requests) == 3
    assert all(body == fake.requests[0][1] for _, body in fake.requests)
    assert "$skiptoken=2" in fake.requests[1][0]


def test_merge_fills_the_missing_basis_with_zero() -> None:
    from costsleuth.azure.cost_query import CostRow

    d = date(2026, 1, 1)
    actual = [
        CostRow(d, "r", "m", Decimal("5"), "USD"),
        CostRow(d, None, "ri", Decimal("100"), "USD"),
    ]
    amortized = [CostRow(d, "r", "m", Decimal("8"), "USD")]
    merged = merge(actual, amortized)
    assert merged[(d, "r", "m", "USD")] == {"cost_actual": 5, "cost_amortized": 8}
    assert merged[(d, None, "ri", "USD")] == {"cost_actual": 100, "cost_amortized": 0}


@pytest.mark.parametrize(
    ("rid", "expected"), [(VM, "rg-a"), ("/subscriptions/x", None), (None, None), ("", None)]
)
def test_resource_group_of(rid: str | None, expected: str | None) -> None:
    assert resource_group_of(rid) == expected
