"""Cost Management Query API: daily cost per resource and meter.

Learn documents the request shape and the response's ``columns``/``rows``/
``nextLink``, the limit of two group-by clauses, and ``UsageDate`` as a number
such as ``20180331``. It does not document the dimension names, the cost column
name for ActualCost/AmortizedCost, the maximum date range, or how ``nextLink``
is called. This module therefore:

* uses the names the Azure portal's own queries use (``ResourceId``, ``MeterId``,
  ``Cost``) and finds response columns by name, never by position;
* asks for one calendar month at a time (about 1 QPU each);
* follows ``nextLink`` with the same POST body;
* parses amounts as exact decimals.

The sandbox test checks these assumptions against a real subscription.
https://learn.microsoft.com/rest/api/cost-management/query/usage
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from costsleuth.azure.http import QPU_CONSUMED, Api, AzureClient, parse_qpu_remaining

API_VERSION = "2026-06-01"
CostType = Literal["ActualCost", "AmortizedCost"]
_COST_COLUMNS = ("Cost", "PreTaxCost")


class UnexpectedResponseError(RuntimeError):
    """The Query API answered in a shape this module doesn't understand."""


@dataclass(frozen=True)
class CostRow:
    usage_date: date
    resource_id: str | None
    meter_id: str
    cost: Decimal
    currency: str


def month_chunks(start: date, end: date) -> Iterator[tuple[date, date]]:
    """Split ``[start, end]`` (inclusive) into calendar-month pieces."""
    if end < start:
        return
    cur = start
    while cur <= end:
        next_month = (cur.replace(day=1) + timedelta(days=32)).replace(day=1)
        last = min(end, next_month - timedelta(days=1))
        yield cur, last
        cur = last + timedelta(days=1)


def query_body(cost_type: CostType, start: date, end: date) -> dict[str, Any]:
    return {
        "type": cost_type,
        "timeframe": "Custom",
        "timePeriod": {"from": f"{start}T00:00:00Z", "to": f"{end}T23:59:59Z"},
        "dataset": {
            "granularity": "Daily",
            "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
            "grouping": [
                {"type": "Dimension", "name": "ResourceId"},
                {"type": "Dimension", "name": "MeterId"},
            ],
        },
    }


def _usage_date(value: object) -> date:
    text = str(int(value)) if isinstance(value, int | Decimal) else str(value)
    digits = text.replace("-", "")[:8]
    if len(digits) != 8 or not digits.isdigit():
        raise UnexpectedResponseError(f"can't read UsageDate {value!r}")
    return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))


def parse_rows(properties: dict[str, Any]) -> list[CostRow]:
    names = [str(c["name"]).lower() for c in properties.get("columns") or []]
    try:
        cost_i = next(names.index(c.lower()) for c in _COST_COLUMNS if c.lower() in names)
        date_i = names.index("usagedate")
        res_i = names.index("resourceid")
        meter_i = names.index("meterid")
        cur_i = names.index("currency")
    except (StopIteration, ValueError) as exc:
        raise UnexpectedResponseError(f"Query API columns were {names}") from exc

    out = []
    for row in properties.get("rows") or []:
        resource = str(row[res_i] or "").strip().lower()
        out.append(
            CostRow(
                usage_date=_usage_date(row[date_i]),
                resource_id=resource or None,
                meter_id=str(row[meter_i] or ""),
                cost=Decimal(str(row[cost_i])),
                currency=str(row[cur_i] or "").upper(),
            )
        )
    return out


@dataclass
class QueryResult:
    rows: list[CostRow]
    qpu: Decimal


def query_subscription(
    client: AzureClient, subscription: UUID, cost_type: CostType, start: date, end: date
) -> QueryResult:
    """Daily cost per (resource, meter) for one subscription, one month at most."""
    url: str | None = (
        f"/subscriptions/{subscription}/providers/Microsoft.CostManagement/query"
        f"?api-version={API_VERSION}"
    )
    body = query_body(cost_type, start, end)
    rows: list[CostRow] = []
    qpu = Decimal(0)
    while url:
        response = client.request(
            "POST", url, api=Api.COST_QUERY, idempotent=True, json=body, estimated_qpu=1
        )
        consumed = parse_qpu_remaining(response.headers.get(QPU_CONSUMED))
        qpu += Decimal(str(consumed[0])) if consumed else Decimal(0)
        payload = json.loads(response.content, parse_float=Decimal)
        properties = payload.get("properties") or {}
        rows.extend(parse_rows(properties))
        url = properties.get("nextLink") or None
    return QueryResult(rows, qpu)
