"""Azure Resource Graph queries with ``$skipToken`` paging.

Every query is scoped to an explicit subscription list, at most 100 per request,
and sorted so pages are repeatable. Microsoft's guidance is fewer than 300
subscriptions per query, and paging is only stable when the query is ordered.
https://learn.microsoft.com/azure/governance/resource-graph/concepts/work-with-data
https://learn.microsoft.com/azure/governance/resource-graph/concepts/guidance-for-throttled-requests
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from itertools import batched
from typing import Any
from uuid import UUID

from costsleuth.azure.http import Api, AzureClient

RESOURCES_URL = "/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01"
SUBSCRIPTIONS_PER_QUERY = 100
PAGE_SIZE = 1000  # the API's maximum


class IncompleteResultError(RuntimeError):
    """Resource Graph returned fewer rows than it said matched the query."""


def query(
    client: AzureClient,
    kql: str,
    subscriptions: Sequence[UUID],
    *,
    page_size: int = PAGE_SIZE,
) -> Iterator[dict[str, Any]]:
    """Yield every row of ``kql`` across ``subscriptions``.

    The query must not use ``limit``, ``take`` or ``sample``: those turn paging off,
    and the result would be silently cut short. A short result raises instead.
    """
    for group in batched(subscriptions, SUBSCRIPTIONS_PER_QUERY):
        body: dict[str, Any] = {
            "query": kql,
            "subscriptions": [str(s) for s in group],
            "options": {"$top": page_size, "resultFormat": "objectArray"},
        }
        seen = 0
        total: int | None = None
        while True:
            page = client.request(
                "POST", RESOURCES_URL, api=Api.RESOURCE_GRAPH, idempotent=True, json=body
            ).json()
            if total is None:
                total = int(page["totalRecords"])
            rows = page.get("data") or []
            seen += len(rows)
            yield from rows
            token = page.get("$skipToken")
            if not token:
                break
            body["options"] = {**body["options"], "$skipToken": token}
        if seen < total:
            raise IncompleteResultError(
                f"Resource Graph returned {seen} of {total} rows; the query can't be paged"
            )
