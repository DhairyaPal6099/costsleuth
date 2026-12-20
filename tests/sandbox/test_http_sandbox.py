"""Checks the throttling headers AzureClient relies on against the sandbox tenant.

Run with ``pytest -m sandbox -s`` to see the raw headers. Needs Reader and Cost
Management Reader on at least one sandbox subscription.
"""

from __future__ import annotations

from uuid import UUID

import pytest

from costsleuth.azure.credentials import get_credential
from costsleuth.azure.http import (
    ARG_REMAINING,
    ARG_RESETS_AFTER,
    QPU_CONSUMED,
    QPU_REMAINING,
    Api,
    AzureClient,
    parse_hms,
    parse_qpu_remaining,
)
from costsleuth.core.settings import Settings

ARG_URL = "/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01"
COST_QUERY = {
    "type": "ActualCost",
    "timeframe": "MonthToDate",
    "dataset": {
        "granularity": "None",
        "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
    },
}


@pytest.fixture
def azure(sandbox_tenant_id: UUID) -> AzureClient:
    return AzureClient(get_credential(Settings(), sandbox_tenant_id), sandbox_tenant_id)


@pytest.mark.sandbox
def test_resource_graph_reports_user_quota(azure: AzureClient) -> None:
    with azure:
        r = azure.request(
            "POST",
            ARG_URL,
            api=Api.RESOURCE_GRAPH,
            idempotent=True,
            json={"query": "resourcecontainers | where type =~ 'microsoft.resources/subscriptions' "
                  "| project subscriptionId | limit 1"},
        )  # fmt: skip
    print(f"{ARG_REMAINING}: {r.headers.get(ARG_REMAINING)!r}")
    print(f"{ARG_RESETS_AFTER}: {r.headers.get(ARG_RESETS_AFTER)!r}")
    assert r.headers[ARG_REMAINING].isdigit()
    assert parse_hms(r.headers[ARG_RESETS_AFTER]) is not None


@pytest.mark.sandbox
def test_cost_query_reports_qpu(azure: AzureClient) -> None:
    with azure:
        subs = azure.request("GET", "/subscriptions?api-version=2022-12-01").json()["value"]
        assert subs, "the sandbox tenant should have a visible subscription"
        r = azure.request(
            "POST",
            f"/subscriptions/{subs[0]['subscriptionId']}/providers/Microsoft.CostManagement"
            "/query?api-version=2026-06-01",
            api=Api.COST_QUERY,
            idempotent=True,
            json=COST_QUERY,
        )
    print(f"{QPU_CONSUMED}: {r.headers.get(QPU_CONSUMED)!r}")
    print(f"{QPU_REMAINING}: {r.headers.get(QPU_REMAINING)!r}")
    assert parse_qpu_remaining(r.headers.get(QPU_CONSUMED))
    assert parse_qpu_remaining(r.headers.get(QPU_REMAINING))


@pytest.mark.sandbox
def test_cost_query_shape_matches_our_assumptions(azure: AzureClient) -> None:
    """Dimension names, the Cost column and UsageDate format (undocumented on Learn)."""
    from datetime import UTC, datetime, timedelta

    from costsleuth.azure.cost_query import query_subscription

    with azure:
        subs = azure.request("GET", "/subscriptions?api-version=2022-12-01").json()["value"]
        end = datetime.now(UTC).date()
        result = query_subscription(
            azure, UUID(subs[0]["subscriptionId"]), "AmortizedCost", end - timedelta(days=7), end
        )
    print(f"{len(result.rows)} rows, {result.qpu} QPU; first: {result.rows[:1]}")
    assert result.qpu > 0
