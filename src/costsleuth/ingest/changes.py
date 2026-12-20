"""Change history: who changed what, and when, for every resource.

Two sources go into ``resource_change``:

* **Resource Graph ``resourcechanges``**: property-level diffs (for example
  ``properties.hardwareProfile.vmSize`` before and after). Azure keeps them for
  14 days only, so each daily run re-reads the full 14 days and keeps every
  change it hasn't seen.
* **Activity Log**: successful write, delete and action operations in the
  Administrative category, and Autoscale events. These catch scale and deploy
  operations that Resource Graph doesn't diff.

Rows are deduplicated on the source's own event ID, so overlapping runs are
harmless. The table is append-only for the app.

People are not stored. ``changedBy`` and ``caller`` (user names, emails, app
IDs) and ``claims`` are dropped at ingest; only the kind of actor is kept.
Email addresses inside the recorded diffs are redacted too.

Sources (checked 2026-12-20):
https://learn.microsoft.com/azure/governance/resource-graph/how-to/get-resource-changes
https://learn.microsoft.com/rest/api/monitor/activity-logs/list
https://learn.microsoft.com/azure/azure-monitor/fundamentals/activity-log-schema
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql import insert

from costsleuth.azure import resource_graph
from costsleuth.azure.arm import iter_next_link, list_subscriptions
from costsleuth.azure.http import AzureClient
from costsleuth.db.models import ResourceChange
from costsleuth.db.session import tenant_session
from costsleuth.ingest.runs import check_row_tenant, entra_tenant_of, recorded_run

log = logging.getLogger(__name__)

ARG_RETENTION = timedelta(days=14)
ACTIVITY_LOG_URL = "/subscriptions/{sub}/providers/Microsoft.Insights/eventtypes/management/values"
ACTIVITY_LOG_API_VERSION = "2015-04-01"
ACTIVITY_CATEGORIES = frozenset({"administrative", "autoscale"})
_INSERT_CHUNK = 1000

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


@dataclass(frozen=True)
class ChangesResult:
    arg_run_id: UUID
    activity_run_id: UUID
    subscriptions: int
    arg_changes: int
    activity_changes: int


def _kql_time(t: datetime) -> str:
    return t.astimezone(UTC).strftime("datetime(%Y-%m-%dT%H:%M:%SZ)")


def parse_time(value: object) -> datetime:
    """An Azure timestamp; one without a zone is UTC."""
    t = datetime.fromisoformat(str(value))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def changes_kql(start: datetime, end: datetime) -> str:
    return f"""
resourcechanges
| extend changeTime = todatetime(properties.changeAttributes.timestamp)
| where changeTime >= {_kql_time(start)} and changeTime < {_kql_time(end)}
| project id, tenantId, subscriptionId, changeTime, properties
| order by id asc
"""


def redact(value: Any) -> Any:
    """Replace email addresses anywhere inside a JSON value."""
    if isinstance(value, str):
        return _EMAIL.sub("[email]", value)
    if isinstance(value, dict):
        return {redact(k): redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def arg_actor_type(changed_by_type: object) -> str:
    kind = str(changed_by_type or "").strip().lower()
    if kind == "user":
        return "user"
    if kind in {"application", "serviceprincipal", "app", "managedidentity"}:
        return "service_principal"
    if kind == "system":
        return "system"
    return "unknown"


def activity_actor_type(event: dict[str, Any]) -> str:
    """User or service principal, from the token claims or the caller's shape."""
    claims = event.get("claims") or {}
    idtyp = str(claims.get("idtyp") or "").lower()
    if idtyp in {"user", "app"}:
        return "user" if idtyp == "user" else "service_principal"
    caller = str(event.get("caller") or "")
    if "@" in caller:
        return "user"
    if _GUID.match(caller):
        return "service_principal"
    return "unknown"


def from_resource_change(row: dict[str, Any], tenant_id: UUID) -> dict[str, Any] | None:
    props = row.get("properties") or {}
    attrs = props.get("changeAttributes") or {}
    target = props.get("targetResourceId")
    when = row.get("changeTime") or attrs.get("timestamp")
    if not target or not when:
        return None
    change_type = str(props.get("changeType") or "").lower()
    event_id = (
        row.get("id")
        or hashlib.sha256(
            f"{target}|{when}|{attrs.get('newResourceSnapshotId')}".lower().encode()
        ).hexdigest()
    )
    return {
        "tenant_id": tenant_id,
        "resource_id": str(target).lower(),
        "change_time": parse_time(when),
        "change_type": change_type if change_type in {"create", "update", "delete"} else "update",
        "actor_type": arg_actor_type(attrs.get("changedByType")),
        "operation": (str(attrs["operation"]).lower() if attrs.get("operation") else None),
        "changes": redact(
            {"diff": props.get("changes") or {}, "correlation_id": attrs.get("correlationId")}
        ),
        "source": "arg",
        "source_event_id": str(event_id),
    }


def _value(field: object) -> str:
    if isinstance(field, dict):
        return str(field.get("value") or "")
    return str(field or "")


def from_activity_event(event: dict[str, Any], tenant_id: UUID) -> dict[str, Any] | None:
    """A change row for a finished write/delete/action event; None for anything else."""
    category = _value(event.get("category")).lower()
    status = _value(event.get("status")).lower()
    operation = _value(event.get("operationName")).lower()
    if category not in ACTIVITY_CATEGORIES or status != "succeeded":
        return None
    if operation.endswith("/delete"):
        change_type = "delete"
    elif operation.endswith("/write"):
        change_type = "update"  # the Activity Log doesn't tell create from update
    elif operation.endswith("/action"):
        change_type = "action"
    else:
        return None
    if not event.get("resourceId") or not event.get("eventDataId"):
        return None
    return {
        "tenant_id": tenant_id,
        "resource_id": str(event["resourceId"]).lower(),
        "change_time": parse_time(event["eventTimestamp"]),
        "change_type": change_type,
        "actor_type": activity_actor_type(event),
        "operation": operation,
        "changes": {"correlation_id": event.get("correlationId")},
        "source": "activity",
        "source_event_id": str(event["eventDataId"]),
    }


def _store(engine: Engine, tenant_id: UUID, rows: Iterable[dict[str, Any]]) -> int:
    """Insert rows not already stored; return how many were new."""
    unique = list({r["source_event_id"]: r for r in rows}.values())
    added = 0
    with tenant_session(engine, tenant_id) as s:
        for start in range(0, len(unique), _INSERT_CHUNK):
            result = s.execute(
                insert(ResourceChange)
                .values(unique[start : start + _INSERT_CHUNK])
                .on_conflict_do_nothing(index_elements=["tenant_id", "source", "source_event_id"])
                .returning(ResourceChange.id)
            )
            added += len(result.all())
    return added


def ingest_changes(
    engine: Engine,
    client: AzureClient,
    tenant_id: UUID,
    *,
    now: datetime | None = None,
    lookback: timedelta = ARG_RETENTION,
    subscriptions: Sequence[UUID] | None = None,
) -> ChangesResult:
    """Copy the last ``lookback`` of changes from both sources into ``resource_change``."""
    end = now or datetime.now(UTC)
    start = end - lookback
    entra_tenant = entra_tenant_of(engine, client, tenant_id)
    subs = list(subscriptions) if subscriptions is not None else list_subscriptions(client)

    with recorded_run(
        engine, tenant_id, "arg", "resourcechanges", start.date(), end.date()
    ) as arg_run:
        arg_rows = []
        for row in resource_graph.query(client, changes_kql(start, end), subs):
            check_row_tenant(row.get("tenantId"), entra_tenant, f"change {row.get('id')}")
            change = from_resource_change(row, tenant_id)
            if change is not None:
                arg_rows.append(change)
        arg_run.rows = _store(engine, tenant_id, arg_rows)

    with recorded_run(
        engine, tenant_id, "activity", "activitylog", start.date(), end.date()
    ) as act_run:
        act_rows = []
        timespan = (
            f"eventTimestamp ge '{start.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}' "
            f"and eventTimestamp le '{end.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}'"
        )
        for sub in subs:
            events = iter_next_link(
                client,
                ACTIVITY_LOG_URL.format(sub=sub),
                {"api-version": ACTIVITY_LOG_API_VERSION, "$filter": timespan},
            )
            for event in events:
                check_row_tenant(
                    event.get("tenantId"), entra_tenant, f"event {event.get('eventDataId')}"
                )
                change = from_activity_event(event, tenant_id)
                if change is not None:
                    act_rows.append(change)
        act_run.rows = _store(engine, tenant_id, act_rows)

    log.info("changes: %d from ARG, %d from Activity Log", arg_run.rows, act_run.rows)
    return ChangesResult(arg_run.id, act_run.id, len(subs), arg_run.rows, act_run.rows)
