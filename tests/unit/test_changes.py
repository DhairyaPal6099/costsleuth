from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from changes_data import activity_event, arg_change
from costsleuth.ingest.changes import (
    activity_actor_type,
    arg_actor_type,
    changes_kql,
    from_activity_event,
    from_resource_change,
    parse_time,
    redact,
)

TENANT = UUID("11111111-1111-1111-1111-111111111111")
SUB = UUID("33333333-3333-3333-3333-333333333333")
T = uuid4()


def test_resource_change_keeps_diff_and_drops_people() -> None:
    row = from_resource_change(arg_change(SUB, TENANT, "myVM", "c1"), T)
    assert row is not None
    assert row["resource_id"] == row["resource_id"].lower()
    assert row["change_time"] == datetime(2026, 12, 18, 13, 26, 17, 347000, tzinfo=UTC)
    assert (row["change_type"], row["actor_type"]) == ("update", "user")
    assert row["operation"] == "microsoft.compute/virtualmachines/write"
    diff = row["changes"]["diff"]
    assert diff["properties.hardwareProfile.vmSize"]["newValue"] == "Standard_D4s_v5"
    stored = json.dumps(row, default=str)
    assert "contoso.com" not in stored
    assert "Azure Portal" not in stored  # clientType can be an app ID


@pytest.mark.parametrize(
    ("raw", "expected"), [("Create", "create"), ("Delete", "delete"), ("Weird", "update")]
)
def test_resource_change_types(raw: str, expected: str) -> None:
    row = from_resource_change(arg_change(SUB, TENANT, "vm", "c", raw), T)
    assert row is not None
    assert row["change_type"] == expected


def test_resource_change_without_id_gets_a_stable_one() -> None:
    a, b = arg_change(SUB, TENANT, "vm", ""), arg_change(SUB, TENANT, "vm", "")
    ra, rb = from_resource_change(a, T), from_resource_change(b, T)
    assert ra is not None
    assert rb is not None
    assert ra["source_event_id"] == rb["source_event_id"] != ""


def test_resource_change_without_target_is_skipped() -> None:
    row = arg_change(SUB, TENANT, "vm", "c")
    del row["properties"]["targetResourceId"]
    assert from_resource_change(row, T) is None


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("User", "user"), ("Application", "service_principal"), ("System", "system"),
     ("Unspecified", "unknown"), (None, "unknown")],
)  # fmt: skip
def test_arg_actor_type(kind: str | None, expected: str) -> None:
    assert arg_actor_type(kind) == expected


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"caller": "admin@contoso.com"}, "user"),
        ({"caller": "0b1f5ad3-1a2b-4c3d-8e9f-001122334455"}, "service_principal"),
        ({"caller": "x", "claims": {"idtyp": "app"}}, "service_principal"),
        ({"caller": "x", "claims": {"idtyp": "user"}}, "user"),
        ({}, "unknown"),
    ],
)
def test_activity_actor_type(event: dict[str, Any], expected: str) -> None:
    assert activity_actor_type(event) == expected


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        ("Microsoft.Compute/virtualMachines/write", "update"),
        ("Microsoft.Compute/virtualMachines/delete", "delete"),
        ("Microsoft.Compute/virtualMachines/deallocate/action", "action"),
        ("Microsoft.Compute/virtualMachines/read", None),
    ],
)
def test_activity_operations(operation: str, expected: str | None) -> None:
    row = from_activity_event(activity_event(SUB, TENANT, "e", operation=operation), T)
    assert (row["change_type"] if row else None) == expected


@pytest.mark.parametrize(
    "overrides",
    [{"status": "Started"}, {"status": "Failed"}, {"category": "ServiceHealth"},
     {"category": "Policy"}],
)  # fmt: skip
def test_activity_keeps_only_finished_changes(overrides: dict[str, str]) -> None:
    assert from_activity_event(activity_event(SUB, TENANT, "e", **overrides), T) is None


def test_activity_event_drops_caller_and_claims() -> None:
    row = from_activity_event(activity_event(SUB, TENANT, "e1"), T)
    assert row is not None
    assert row["source_event_id"] == "e1"
    assert row["actor_type"] == "user"
    assert "contoso.com" not in json.dumps(row, default=str)


def test_autoscale_events_are_kept() -> None:
    event = activity_event(
        SUB, TENANT, "e", category="Autoscale",
        operation="Microsoft.Insights/AutoscaleSettings/Scaleup/Action", caller="",
    )  # fmt: skip
    row = from_activity_event(event, T)
    assert row is not None
    assert row["change_type"] == "action"


def test_redact_reaches_nested_values_and_keys() -> None:
    assert redact({"a@b.io": ["x c@d.co.uk y", 1, None]}) == {"[email]": ["x [email] y", 1, None]}


def test_parse_time_defaults_to_utc() -> None:
    assert parse_time("2026-01-01T00:00:00").tzinfo is UTC


def test_changes_kql_window_and_order() -> None:
    end = datetime(2026, 12, 20, tzinfo=UTC)
    kql = changes_kql(end - timedelta(days=14), end)
    assert "changeTime >= datetime(2026-12-06T00:00:00Z)" in kql
    assert "changeTime < datetime(2026-12-20T00:00:00Z)" in kql
    assert "order by id asc" in kql
    assert "limit" not in kql
    assert "take" not in kql
