"""A fake Cost Management Query endpoint, shaped like Learn's sample responses."""

from __future__ import annotations

import json
from typing import Any

import httpx

from costsleuth.azure.http import QPU_CONSUMED

COLUMNS = [
    {"name": "Cost", "type": "Number"},
    {"name": "UsageDate", "type": "Number"},
    {"name": "ResourceId", "type": "String"},
    {"name": "MeterId", "type": "String"},
    {"name": "Currency", "type": "String"},
]


class FakeCostQuery:
    """Answers per cost type; ``rows[type]`` are [cost, yyyymmdd, resource, meter, currency]."""

    def __init__(self, rows: dict[str, list[list[Any]]], page_size: int = 1000) -> None:
        self.rows = rows
        self.page_size = page_size
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((str(request.url), body))
        start, end = (body["timePeriod"][k][:10].replace("-", "") for k in ("from", "to"))
        rows = [r for r in self.rows.get(body["type"], []) if start <= str(r[1]) <= end]
        offset = int(request.url.params.get("$skiptoken") or 0)
        page = rows[offset : offset + self.page_size]
        props: dict[str, Any] = {"columns": COLUMNS, "rows": page, "nextLink": None}
        if offset + self.page_size < len(rows):
            props["nextLink"] = (
                f"https://management.azure.com{request.url.path}"
                f"?api-version=2026-06-01&$skiptoken={offset + self.page_size}"
            )
        text = json.dumps({"properties": props}).replace('"COST', "").replace('COST"', "")
        return httpx.Response(200, content=text, headers={QPU_CONSUMED: "1"})


def money(value: str) -> str:
    """Embed an exact decimal as a JSON number (see the replace in FakeCostQuery)."""
    return f"COST{value}COST"
