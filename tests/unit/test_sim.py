from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

import pytest

from costsleuth.sim.generator import RESERVATION_METER, Scenario, generate

END = date(2026, 12, 18)


@pytest.fixture(scope="module")
def sc() -> Scenario:
    return generate(end=END)


def daily(sc: Scenario, rid: str | None, meter: str | None = None) -> dict[date, Decimal]:
    out: dict[date, Decimal] = defaultdict(Decimal)
    for r in sc.costs:
        if r["resource_id"] == rid and (meter is None or r["meter_name"] == meter):
            out[r["usage_date"]] += r["cost_amortized"]
    return out


def mean(values: list[Decimal]) -> float:
    return float(sum(values)) / len(values)


def test_is_deterministic() -> None:
    assert generate(end=END).costs == generate(end=END).costs
    assert generate(end=END, seed=1).costs != generate(end=END).costs


def test_window_is_90_days_ending_on_end(sc: Scenario) -> None:
    assert (sc.start, sc.end) == (END - timedelta(days=89), END)
    assert {r["usage_date"] for r in sc.costs} == {sc.start + timedelta(days=i) for i in range(90)}


def test_money_is_exact_and_non_negative(sc: Scenario) -> None:
    for r in sc.costs:
        for col in ("cost_actual", "cost_amortized"):
            assert isinstance(r[col], Decimal)
            assert r[col] >= 0
            assert r[col] == r[col].quantize(Decimal("0.000001"))


def test_cost_rows_have_unique_natural_keys(sc: Scenario) -> None:
    keys = [(r["usage_date"], r["resource_id"], r["meter_id"], r["pricing_model"],
             r["commitment_id"]) for r in sc.costs]  # fmt: skip
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize(("kind", "ratio"), [("sku_change", 3.5), ("scale_out", 2.5),
                                              ("egress_jump", 3.0)])  # fmt: skip
def test_spikes_step_up_on_their_start_date(sc: Scenario, kind: str, ratio: float) -> None:
    spike, start, rid = next(s for s in sc.spikes if s[0].kind == kind)
    series = daily(sc, rid, spike.meter if kind == "egress_jump" else None)
    before = [v for d, v in series.items() if start - timedelta(days=14) <= d < start]
    after = [v for d, v in series.items() if start <= d < start + timedelta(days=7)]
    assert mean(after) > ratio * mean(before)


def test_new_resource_has_no_cost_before_it_exists(sc: Scenario) -> None:
    _, start, rid = next(s for s in sc.spikes if s[0].kind == "new_resource")
    series = daily(sc, rid)
    assert min(series) == start


def test_weekly_seasonality(sc: Scenario) -> None:
    batch = next(r["resource_id"] for r in sc.costs if r["resource_id"].endswith("vm-batch-1"))
    compute = daily(sc, batch, "Virtual Machines Dsv5 Series")
    assert compute
    assert all(d.weekday() < 5 for d in compute)


def test_reserved_vm_has_amortized_but_no_actual_cost(sc: Scenario) -> None:
    rows = [r for r in sc.costs if (r["resource_id"] or "").endswith("vm-web-2")]
    assert all(r["cost_actual"] == 0 < r["cost_amortized"] for r in rows)
    assert all(r["commitment_id"] for r in rows)
    purchases = [r for r in sc.costs if r["meter_name"] == RESERVATION_METER]
    assert [r["usage_date"].day for r in purchases] == [1] * len(purchases)
    assert all(r["cost_amortized"] == 0 < r["cost_actual"] for r in purchases)


def test_explained_spikes_have_change_events_and_unexplained_do_not(sc: Scenario) -> None:
    by_resource = {c["resource_id"]: c for c in sc.changes}
    for spike, start, rid in sc.spikes:
        change = by_resource.get(rid)
        if spike.explained:
            assert change is not None
            assert change["change_time"].date() == start
        else:
            assert change is None


def test_snapshots_track_the_sku_change(sc: Scenario) -> None:
    _, start, rid = next(s for s in sc.spikes if s[0].kind == "sku_change")
    skus = {s["snapshot_date"]: s["sku"] for s in sc.snapshots if s["resource_id"] == rid}
    assert skus[start - timedelta(days=1)] == "Standard_B2s"
    assert skus[start] == "Standard_D4s_v5"


def test_longer_window_keeps_spikes_near_the_end() -> None:
    long = generate(end=END, days=120)
    assert [s[1] for s in long.spikes] == [s[1] for s in generate(end=END).spikes]
    assert long.start == END - timedelta(days=119)
    assert any(r["usage_date"] == long.start for r in long.costs)
