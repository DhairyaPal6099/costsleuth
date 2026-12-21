"""A deterministic synthetic tenant: inventory, daily costs and change events.

One subscription with about ten resources and 90 days of cost, with weekly
seasonality, a little noise, a reserved VM (actual cost 0, amortized cost > 0,
plus the monthly reservation charge), and four injected spikes:

====================  ==========  ===================================================
spike                 starts day  explained by a change event?
====================  ==========  ===================================================
VM SKU change          60         yes: ``properties.hardwareProfile.vmSize`` update
scale set scale-out    70         yes: ``sku.capacity`` 2 -> 6
new GPU VM             75         yes: resource created
storage egress jump    80         no: there is no change event (tests "inconclusive")
====================  ==========  ===================================================

``SPIKES`` in the result is the ground truth the anomaly engine is tested
against. The same ``seed`` and ``end`` always give the same data.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

NAMESPACE = uuid5(NAMESPACE_URL, "https://github.com/DhairyaPal6099/costsleuth/sim")
DAYS = 90
CURRENCY = "USD"
NOISE = 0.03
_CENT = Decimal("0.000001")

VM = "microsoft.compute/virtualmachines"
VMSS = "microsoft.compute/virtualmachinescalesets"


def sim_uuid(*parts: object) -> UUID:
    return uuid5(NAMESPACE, "/".join(str(p) for p in parts))


@dataclass(frozen=True)
class Resource:
    name: str
    type: str
    resource_group: str
    location: str = "eastus"
    created_day: int = 0


@dataclass(frozen=True)
class Spike:
    kind: str
    resource: str  # resource name
    meter: str
    start_day: int
    explained: bool


@dataclass
class Scenario:
    name: str
    entra_tenant_id: UUID
    subscription_id: UUID
    start: date
    end: date
    spikes: list[tuple[Spike, date, str]]  # spike, start date, resource ID
    costs: list[dict[str, Any]] = field(default_factory=list)
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    changes: list[dict[str, Any]] = field(default_factory=list)

    def resource_id(self, name: str) -> str:
        return resource_id(self.subscription_id, RESOURCES[name])


RESOURCES = {
    r.name: r
    for r in (
        Resource("vm-web-1", VM, "rg-web"),
        Resource("vm-web-2", VM, "rg-web"),
        Resource("vmss-api", VMSS, "rg-web"),
        Resource("app-plan-portal", "microsoft.web/serverfarms", "rg-web"),
        Resource("vm-batch-1", VM, "rg-batch"),
        Resource("vm-gpu-1", VM, "rg-batch", created_day=75),
        Resource("sqldb-orders", "microsoft.sql/servers/databases", "rg-data"),
        Resource("stdata001", "microsoft.storage/storageaccounts", "rg-data"),
    )
}

SPIKES = (
    Spike("sku_change", "vm-web-1", "Virtual Machines Dsv5 Series", 60, explained=True),
    Spike("scale_out", "vmss-api", "Virtual Machines Dsv5 Series", 70, explained=True),
    Spike("new_resource", "vm-gpu-1", "Virtual Machines NCasT4 v3 Series", 75, explained=True),
    Spike("egress_jump", "stdata001", "Data Transfer Out", 80, explained=False),
)


def resource_id(subscription: UUID, r: Resource) -> str:
    provider, _, kind = r.type.partition("/")
    return (
        f"/subscriptions/{subscription}/resourcegroups/{r.resource_group}"
        f"/providers/{provider}/{kind}/{r.name}"
    ).lower()


def _weekday(day: date) -> bool:
    return day.weekday() < 5


# Each resource's daily cost on day ``i``: (meter, actual, amortized) before noise.
Meters = list[tuple[str, float, float]]


def _vm_web_1(i: int, d: date) -> Meters:
    if i < 60:
        return [("Virtual Machines Bsv2 Series", 1.00, 1.00)]
    return [("Virtual Machines Dsv5 Series", 4.61, 4.61)]


def _vm_web_2(i: int, d: date) -> Meters:
    return [("Virtual Machines Bsv2 Series", 0.0, 0.62)]  # covered by a reservation


def _vmss_api(i: int, d: date) -> Meters:
    instances = 2 if i < 70 else 6
    return [("Virtual Machines Dsv5 Series", 2.30 * instances, 2.30 * instances)]


def _app_plan(i: int, d: date) -> Meters:
    return [("Premium v3 App Service Hours", 4.32, 4.32)]


def _vm_batch(i: int, d: date) -> Meters:
    compute = 9.22 if _weekday(d) else 0.0
    return [
        ("Virtual Machines Dsv5 Series", compute, compute),
        ("Premium SSD Managed Disks", 0.40, 0.40),
    ]


def _vm_gpu(i: int, d: date) -> Meters:
    return [("Virtual Machines NCasT4 v3 Series", 12.62, 12.62)]


def _sqldb(i: int, d: date) -> Meters:
    vcore = 6.00 * (1.10 if _weekday(d) else 0.85)
    return [("vCore", vcore, vcore)]


def _storage(i: int, d: date) -> Meters:
    capacity = 0.50 * (1.005 ** (i / 7))
    egress = (0.80 if _weekday(d) else 0.30) * (5 if i >= 80 else 1)
    return [("Hot LRS Data Stored", capacity, capacity), ("Data Transfer Out", egress, egress)]


_COSTS: dict[str, Callable[[int, date], Meters]] = {
    "vm-web-1": _vm_web_1,
    "vm-web-2": _vm_web_2,
    "vmss-api": _vmss_api,
    "app-plan-portal": _app_plan,
    "vm-batch-1": _vm_batch,
    "vm-gpu-1": _vm_gpu,
    "sqldb-orders": _sqldb,
    "stdata001": _storage,
}
RESERVATION_MONTHLY = 0.62 * 30  # charged on the 1st, to no resource
RESERVATION_METER = "Reservation-Base VM"


def _money(x: float) -> Decimal:
    return Decimal(repr(max(x, 0.0))).quantize(_CENT, rounding=ROUND_HALF_EVEN)


def _sku(name: str, i: int) -> str | None:
    return {
        "vm-web-1": "Standard_B2s" if i < 60 else "Standard_D4s_v5",
        "vm-web-2": "Standard_B2s",
        "vmss-api": "Standard_D2s_v5",
        "app-plan-portal": "P1v3",
        "vm-batch-1": "Standard_D8s_v5",
        "vm-gpu-1": "Standard_NC4as_T4_v3",
        "sqldb-orders": "GP_S_Gen5_2",
        "stdata001": "Standard_LRS",
    }.get(name)


def _props_hash(config: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def generate(
    name: str = "demo",
    *,
    end: date,
    seed: int = 42,
    days: int = DAYS,
    inject: bool = True,
    noise: float = NOISE,
) -> Scenario:
    """Build the scenario ending on ``end`` (inclusive).

    The script is 90 days long; with a different ``days`` the spikes stay the same
    distance from ``end``, and a longer window adds steady history before them.
    ``inject=False`` gives the same tenant with no spikes and no spike changes:
    the control for measuring false alarms.
    """
    rng = random.Random(f"{seed}:{name}")  # noqa: S311 (simulation, not security)
    start = end - timedelta(days=days - 1)
    sub = sim_uuid("subscription", name)
    scenario = Scenario(
        name=name,
        entra_tenant_id=sim_uuid("entra-tenant", name),
        subscription_id=sub,
        start=start,
        end=end,
        spikes=[],
    )
    offset = days - DAYS  # keep the spikes at the end of a longer or shorter window
    for s in SPIKES if inject else ():
        scenario.spikes.append(
            (s, start + timedelta(days=s.start_day + offset), scenario.resource_id(s.resource))
        )

    for i in range(days):
        d = start + timedelta(days=i)
        k = i - offset  # day index in the 90-day script
        for res_name, res in RESOURCES.items():
            if res.created_day and (k < res.created_day or not inject):
                continue
            rid = resource_id(sub, res)
            # Every spike starts on day 60 or later; without them, day 59 continues.
            script_day = k if inject else min(k, SPIKES[0].start_day - 1)
            for meter, actual, amortized in _COSTS[res_name](script_day, d):
                if actual == 0 and amortized == 0:
                    continue
                factor = rng.gauss(1.0, noise)
                scenario.costs.append(
                    _cost_row(sub, d, rid, res.resource_group, meter,
                              _money(actual * factor), _money(amortized * factor))
                )  # fmt: skip
            sku = _sku(res_name, script_day)
            capacity = (2 if script_day < 70 else 6) if res_name == "vmss-api" else None
            scenario.snapshots.append(
                {
                    "resource_id": rid,
                    "snapshot_date": d,
                    "type": res.type,
                    "sku": sku,
                    "location": res.location,
                    "resource_group": res.resource_group,
                    "subscription_id": sub,
                    "tags": {"env": "prod", "app": res.resource_group.removeprefix("rg-")},
                    "props_hash": _props_hash({"sku": sku, "capacity": capacity}),
                }
            )
        if d.day == 1:
            scenario.costs.append(
                _cost_row(sub, d, None, None, RESERVATION_METER, _money(RESERVATION_MONTHLY),
                          Decimal(0), pricing_model="Reservation")
            )  # fmt: skip

    def change(day: int, name: str, kind: str, actor: str, diff: dict[str, Any]) -> None:
        if day + offset < 0:  # before a shortened window
            return
        when = datetime.combine(start + timedelta(days=day + offset), time(14, 5), tzinfo=UTC)
        res = RESOURCES[name]
        scenario.changes.append(
            {
                "resource_id": resource_id(sub, res),
                "change_time": when,
                "change_type": kind,
                "actor_type": actor,
                "operation": f"{res.type}/write" if kind != "delete" else f"{res.type}/delete",
                "changes": {"diff": diff, "correlation_id": str(sim_uuid("corr", name, day))},
                "source": "sim",
                "source_event_id": f"sim-{name}-{day}-{kind}",
            }
        )

    def diff(path: str, old: object, new: object) -> dict[str, Any]:
        return {path: {"previousValue": old, "newValue": new}}

    change(20, "app-plan-portal", "update", "user", diff("tags.owner", "null", "team-portal"))
    change(50, "sqldb-orders", "update", "user", diff("tags.costcenter", "100", "200"))
    if not inject:
        return scenario
    change(
        60,
        "vm-web-1",
        "update",
        "user",
        diff("properties.hardwareProfile.vmSize", "Standard_B2s", "Standard_D4s_v5"),
    )
    change(70, "vmss-api", "update", "service_principal", diff("sku.capacity", 2, 6))
    change(75, "vm-gpu-1", "create", "user", {})  # fmt: skip
    return scenario


def _cost_row(
    sub: UUID,
    d: date,
    rid: str | None,
    rg: str | None,
    meter: str,
    actual: Decimal,
    amortized: Decimal,
    pricing_model: str = "OnDemand",
) -> dict[str, Any]:
    return {
        "usage_date": d,
        "subscription_id": sub,
        "resource_group": rg,
        "resource_id": rid,
        "service_name": "Virtual Machines" if rid and "virtualmachine" in rid else None,
        "meter_id": str(sim_uuid("meter", meter)),
        "meter_name": meter,
        "pricing_model": pricing_model if rid != _reserved_vm(sub) else "Reservation",
        "commitment_id": str(sim_uuid("reservation")) if rid in {None, _reserved_vm(sub)} else None,
        "cost_actual": actual,
        "cost_amortized": amortized,
        "currency": CURRENCY,
    }


def _reserved_vm(sub: UUID) -> str:
    return resource_id(sub, RESOURCES["vm-web-2"])
