import random
from datetime import date, timedelta
from decimal import Decimal

import pytest

from costsleuth.analysis.anomaly import NO_RESOURCE, CostPoint, Thresholds, detect, keys_for
from costsleuth.analysis.detect import _driver_ids

END = date(2026, 12, 20)
DAYS = 90
START = END - timedelta(days=DAYS - 1)
SUB = "00000000-0000-0000-0000-000000000001"
VM = f"/subscriptions/{SUB}/resourcegroups/rg/providers/microsoft.compute/virtualmachines/vm1"
DB = f"/subscriptions/{SUB}/resourcegroups/rg/providers/microsoft.sql/servers/s/databases/db"


def point(d: date, cost: float, resource: str | None = VM, meter: str = "m1") -> CostPoint:
    return CostPoint(d, SUB, "rg", resource, "svc", meter, Decimal(f"{cost:.2f}"), "USD")


def days() -> list[date]:
    return [START + timedelta(days=i) for i in range(DAYS)]


def noisy(base: float, rng: random.Random, noise: float = 0.03) -> float:
    return base * (1 + rng.uniform(-noise, noise))


def test_flat_noisy_cost_raises_nothing() -> None:
    rng = random.Random(7)
    pts = [point(d, noisy(40, rng)) for d in days()]
    pts += [point(d, noisy(25, rng), DB) for d in days()]
    assert detect(pts) == []


def test_weekday_pattern_is_not_an_anomaly() -> None:
    rng = random.Random(3)
    pts = [point(d, noisy(60 if d.weekday() < 5 else 15, rng)) for d in days()]
    assert detect(pts) == []


def test_step_up_is_found_with_exact_start_and_driver() -> None:
    rng = random.Random(11)
    jump = START + timedelta(days=70)
    pts = [point(d, noisy(40 if d < jump else 80, rng)) for d in days()]
    pts += [point(d, noisy(25, rng), DB) for d in days()]
    found = detect(pts, granularities=("dod",))
    subs = [a for a in found if a.level == "sub"]
    assert len(subs) == 1
    a = subs[0]
    assert a.period_start == jump
    assert a.kind == "spike"
    assert a.delta > 30
    assert a.score is not None
    assert a.score >= 3.5
    assert a.drivers[0].key == VM
    assert a.drivers[0].share > Decimal("0.8")
    resources = {a.key for a in found if a.level == "resource"}
    assert resources == {VM}


def test_small_absolute_change_is_ignored() -> None:
    rng = random.Random(5)
    jump = START + timedelta(days=70)
    # Doubling from 0.30 to 0.60 a day is large in percent but under min_delta.
    pts = [point(d, noisy(0.30 if d < jump else 0.60, rng, 0.01)) for d in days()]
    assert detect(pts) == []


def test_small_relative_change_is_ignored() -> None:
    rng = random.Random(5)
    jump = START + timedelta(days=70)
    # +10% on a large bill clears min_delta but not min_pct.
    pts = [point(d, noisy(1000 if d < jump else 1100, rng, 0.005)) for d in days()]
    assert [a for a in detect(pts) if a.granularity == "dod"] == []


def test_new_cost_is_flagged_as_new() -> None:
    rng = random.Random(9)
    born = START + timedelta(days=75)
    pts = [point(d, noisy(40, rng)) for d in days()]
    pts += [point(d, noisy(30, rng), DB) for d in days() if d >= born]
    found = [a for a in detect(pts, granularities=("dod",)) if a.key == DB]
    assert len(found) == 1
    assert found[0].kind == "new"
    assert found[0].period_start == born
    assert found[0].score is None


def test_stopped_cost_is_flagged_as_stopped() -> None:
    rng = random.Random(9)
    gone = START + timedelta(days=75)
    pts = [point(d, noisy(40, rng)) for d in days()]
    pts += [point(d, noisy(30, rng), DB) for d in days() if d < gone]
    found = [a for a in detect(pts, granularities=("dod",)) if a.key == DB]
    assert [a.kind for a in found] == ["stopped"]
    assert found[0].period_start == gone
    assert found[0].delta < 0


def test_evaluate_from_limits_judged_days() -> None:
    rng = random.Random(11)
    jump = START + timedelta(days=70)
    pts = [point(d, noisy(40 if d < jump else 80, rng)) for d in days()]
    assert detect(pts, evaluate_from=jump) != []
    assert detect(pts, evaluate_from=END + timedelta(days=1)) == []


def test_recent_anomaly_is_provisional() -> None:
    rng = random.Random(11)
    jump = END - timedelta(days=1)
    pts = [point(d, noisy(40 if d < jump else 90, rng)) for d in days()]
    found = [a for a in detect(pts, granularities=("dod",)) if a.level == "sub"]
    assert len(found) == 1
    assert found[0].provisional


def test_currencies_are_never_mixed() -> None:
    rng = random.Random(2)
    pts = [point(d, noisy(40, rng)) for d in days()]
    pts += [
        CostPoint(d, SUB, "rg", DB, "svc", "m1", Decimal("30.00"), "EUR")
        for d in days()
        if d >= START + timedelta(days=75)
    ]
    found = detect(pts, granularities=("dod",))
    assert {a.currency for a in found} == {"EUR"}


def test_empty_input() -> None:
    assert detect([]) == []


def test_thresholds_are_respected() -> None:
    rng = random.Random(11)
    jump = START + timedelta(days=70)
    pts = [point(d, noisy(40 if d < jump else 80, rng)) for d in days()]
    strict = Thresholds(min_delta=Decimal("1000"))
    assert detect(pts, thresholds=strict) == []


def test_keys_for_charge_without_resource() -> None:
    keys = keys_for(point(START, 1.0, resource=None))
    assert keys["resource"] == f"{SUB}{NO_RESOURCE}"
    assert keys["meter"] == f"{SUB}{NO_RESOURCE}|m1"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (VM, (VM, None)),
        (f"{VM}|meter-1", (VM, "meter-1")),
        (f"{SUB}{NO_RESOURCE}", (None, None)),
        (f"{SUB}{NO_RESOURCE}|meter-1", (None, "meter-1")),
    ],
)
def test_driver_ids(key: str, expected: tuple[str | None, str | None]) -> None:
    assert _driver_ids(key) == expected
