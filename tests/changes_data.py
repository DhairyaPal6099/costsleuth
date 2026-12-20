"""Canned resourcechanges rows and Activity Log events, shaped like Learn's examples."""

from __future__ import annotations

from typing import Any
from uuid import UUID


def arg_change(
    sub: UUID, tenant: UUID, vm: str, change_id: str, change_type: str = "Update"
) -> dict[str, Any]:
    target = (
        f"/subscriptions/{sub}/resourceGroups/myResourceGroup/providers/"
        f"Microsoft.Compute/virtualMachines/{vm}"
    )
    return {
        "id": change_id,
        "tenantId": str(tenant),
        "subscriptionId": str(sub),
        "changeTime": "2026-12-18T13:26:17.347Z",
        "properties": {
            "targetResourceId": target,
            "targetResourceType": "microsoft.compute/virtualmachines",
            "changeType": change_type,
            "changeAttributes": {
                "correlationId": "11111111-1111-1111-1111-111111111111",
                "changedByType": "User",
                "changesCount": 1,
                "clientType": "Azure Portal",
                "changedBy": "john@contoso.com",
                "operation": "microsoft.compute/virtualmachines/write",
                "timestamp": "2026-12-18T13:26:17.347+00:00",
            },
            "changes": {
                "properties.hardwareProfile.vmSize": {
                    "newValue": "Standard_D4s_v5",
                    "previousValue": "Standard_B2s",
                },
                "tags.owner": {"newValue": "jane@contoso.com", "previousValue": "null"},
            },
        },
    }


def activity_event(
    sub: UUID,
    tenant: UUID,
    event_id: str,
    *,
    operation: str = "Microsoft.Compute/virtualMachines/write",
    status: str = "Succeeded",
    category: str = "Administrative",
    caller: str = "admin@contoso.com",
) -> dict[str, Any]:
    return {
        "eventDataId": event_id,
        "correlationId": "22222222-2222-2222-2222-222222222222",
        "tenantId": str(tenant),
        "subscriptionId": str(sub),
        "eventTimestamp": "2026-12-18T21:52:14.3627301Z",
        "category": {"value": category, "localizedValue": category},
        "operationName": {"value": operation, "localizedValue": operation},
        "status": {"value": status, "localizedValue": status},
        "resourceId": f"/subscriptions/{sub}/resourceGroups/RG/providers/"
        "Microsoft.Compute/virtualMachines/VM1",
        "caller": caller,
        "claims": {"name": "Admin", "upn": caller},
    }
