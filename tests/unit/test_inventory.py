from __future__ import annotations

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from costsleuth.azure import resource_graph
from costsleuth.azure.arm import list_subscriptions
from costsleuth.ingest.inventory import props_hash, sku_of, to_snapshot
from fakes import FakeAzure, fake_client, resource

TENANT = UUID("11111111-1111-1111-1111-111111111111")
OTHER = UUID("99999999-9999-9999-9999-999999999999")


def test_query_follows_skip_token_with_same_query_and_scope() -> None:
    sub = uuid4()
    fake = FakeAzure(TENANT, [sub], [resource(sub, TENANT, f"vm{i}") for i in range(5)])
    with fake_client(fake, TENANT) as c:
        rows = list(resource_graph.query(c, "resources | order by id asc", [sub]))
    assert len(rows) == 5
    assert len(fake.arg_bodies) == 3
    first, *rest = fake.arg_bodies
    assert "$skipToken" not in first["options"]
    for body in rest:
        assert (body["query"], body["subscriptions"]) == (first["query"], first["subscriptions"])
    assert first["options"]["resultFormat"] == "objectArray"


def test_query_splits_subscriptions_into_groups_of_100() -> None:
    subs = [uuid4() for _ in range(250)]
    fake = FakeAzure(TENANT, subs, [])
    with fake_client(fake, TENANT) as c:
        assert list(resource_graph.query(c, "resources", subs)) == []
    assert [len(b["subscriptions"]) for b in fake.arg_bodies] == [100, 100, 50]


def test_short_result_raises() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"totalRecords": 3, "data": [{}], "resultTruncated": "true"}
        )

    with fake_client(handler, TENANT) as c, pytest.raises(resource_graph.IncompleteResultError):
        list(resource_graph.query(c, "resources", [uuid4()]))


def test_list_subscriptions_drops_other_tenants_and_disabled() -> None:
    mine, disabled, delegated, page2 = uuid4(), uuid4(), uuid4(), uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        def sub(s: UUID, t: UUID, state: str = "Enabled") -> dict[str, Any]:
            return {"subscriptionId": str(s), "tenantId": str(t), "state": state}

        if "skiptoken" in str(request.url):
            return httpx.Response(200, json={"value": [sub(page2, TENANT)]})
        return httpx.Response(
            200,
            json={
                "value": [sub(mine, TENANT), sub(disabled, TENANT, "Disabled"),
                          sub(delegated, OTHER)],
                "nextLink": "https://management.azure.com/subscriptions?$skiptoken=x",
            },
        )  # fmt: skip

    with fake_client(handler, TENANT) as c:
        assert list_subscriptions(c) == sorted([mine, page2])


def test_props_hash_ignores_runtime_state_and_key_order() -> None:
    sub = uuid4()
    base = resource(sub, TENANT, "vm")
    running = resource(sub, TENANT, "vm")
    running["properties"] = {
        "extended": {"instanceView": {"powerState": {"code": "PowerState/running"}}},
        **base["properties"],
    }
    resized = resource(sub, TENANT, "vm")
    resized["properties"] = {"hardwareProfile": {"vmSize": "Standard_D4s_v5"}}
    assert props_hash(base) == props_hash(running)
    assert props_hash(base) != props_hash(resized)
    assert props_hash(base) == props_hash(json.loads(json.dumps(base, sort_keys=True)))


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"sku": {"name": "Standard_LRS"}}, "Standard_LRS"),
        ({"properties": {"hardwareProfile": {"vmSize": "Standard_B2s"}}}, "Standard_B2s"),
        ({"sku": {}, "properties": None}, None),
        ({}, None),
    ],
)
def test_sku_of(row: dict[str, Any], expected: str | None) -> None:
    assert sku_of(row) == expected


def test_to_snapshot_lowercases_ids() -> None:
    sub = uuid4()
    snap = to_snapshot(resource(sub, TENANT, "VM-A"), uuid4(), date(2026, 1, 1))
    assert snap["resource_id"] == snap["resource_id"].lower()
    assert snap["resource_group"] == "rg-1"
    assert snap["type"] == "microsoft.compute/virtualmachines"
    assert snap["sku"] == "Standard_B2s"
    assert snap["subscription_id"] == sub
