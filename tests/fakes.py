"""Test doubles shared by unit and database tests."""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from typing import Any
from uuid import UUID

import httpx
from azure.core.credentials import AccessToken

from costsleuth.azure.http import ArgPacer, AzureClient, QpuBudget

Handler = Callable[[httpx.Request], httpx.Response]


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeCredential:
    def __init__(self) -> None:
        self.calls = 0

    def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
        self.calls += 1
        return AccessToken("tok", 4_102_444_800)


def fake_client(
    handler: Handler, tenant_id: UUID, clock: FakeClock | None = None, **kwargs: Any
) -> AzureClient:
    clock = clock or FakeClock()
    kwargs.setdefault("qpu_budget", QpuBudget(clock=clock, sleep=clock.sleep))
    kwargs.setdefault("arg_pacer", ArgPacer(clock=clock, sleep=clock.sleep, rng=random.Random(1)))
    return AzureClient(
        FakeCredential(),
        tenant_id,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        rng=random.Random(0),
        **kwargs,
    )


class FakeAzure:
    """Serves the subscription list and Resource Graph pages, recording ARG bodies."""

    def __init__(
        self, tenant_id: UUID, subscriptions: list[UUID], rows: list[dict[str, Any]]
    ) -> None:
        self.tenant_id = tenant_id
        self.subscriptions = subscriptions
        self.rows = rows
        self.page_size = 2
        self.arg_bodies: list[dict[str, Any]] = []
        self.activity = {}
        self.activity_requests: list[httpx.Request] = []

    activity: dict[str, list[dict[str, Any]]]  # subscription ID -> events

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/eventtypes/management/values"):
            self.activity_requests.append(request)
            sub = request.url.path.split("/")[2]
            return httpx.Response(200, json={"value": self.activity.get(sub, [])})
        if request.url.path == "/subscriptions":
            tid = str(self.tenant_id)
            listed = [{"subscriptionId": str(s), "tenantId": tid, "state": "Enabled"}
                    for s in self.subscriptions]  # fmt: skip
            return httpx.Response(200, json={"value": listed})
        body = json.loads(request.content)
        self.arg_bodies.append(body)
        subs = set(body["subscriptions"])
        matching = [r for r in self.rows if r["subscriptionId"] in subs]
        start = int(body["options"].get("$skipToken") or 0)
        page = matching[start : start + self.page_size]
        out: dict[str, Any] = {"totalRecords": len(matching), "count": len(page), "data": page}
        if start + self.page_size < len(matching):
            out["$skipToken"] = str(start + self.page_size)
        return httpx.Response(200, json=out)


def resource(sub: UUID, tenant: UUID, name: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": f"/subscriptions/{sub}/resourceGroups/RG-1/providers/Microsoft.Compute/"
        f"virtualMachines/{name}",
        "type": "Microsoft.Compute/virtualMachines",
        "kind": None,
        "sku": None,
        "plan": None,
        "location": "eastus",
        "resourceGroup": "RG-1",
        "subscriptionId": str(sub),
        "tenantId": str(tenant),
        "tags": {"env": "dev"},
        "properties": {"hardwareProfile": {"vmSize": "Standard_B2s"}},
        **extra,
    }
