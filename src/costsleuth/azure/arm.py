"""Plain ARM reads: ``nextLink`` paging and the subscription list."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any
from uuid import UUID

from costsleuth.azure.http import AzureClient

# Subscriptions - List: https://learn.microsoft.com/rest/api/resources/subscriptions/list
SUBSCRIPTIONS_URL = "/subscriptions?api-version=2022-12-01"


def iter_next_link(
    client: AzureClient, url: str, params: Mapping[str, str] | None = None
) -> Iterator[dict[str, Any]]:
    """Yield every item of a GET list that pages with ``nextLink``.

    ``params`` apply to the first request only; ``nextLink`` already carries them.
    """
    next_url: str | None = url
    while next_url:
        page = client.request("GET", next_url, params=params).json()
        params = None
        yield from page.get("value", [])
        next_url = page.get("nextLink")


def list_subscriptions(client: AzureClient) -> list[UUID]:
    """Enabled subscriptions that belong to the client's own tenant.

    The list also includes subscriptions delegated from other tenants through Azure
    Lighthouse; their ``tenantId`` differs, and they are dropped.
    """
    return sorted(
        UUID(s["subscriptionId"])
        for s in iter_next_link(client, SUBSCRIPTIONS_URL)
        if UUID(s["tenantId"]) == client.tenant_id and s.get("state") in {"Enabled", "PastDue"}
    )
