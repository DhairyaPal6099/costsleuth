"""Cost anomaly detection (docs/architecture-plan.md, section 5).

Pure functions over daily amortized cost; no database, no clock, no randomness.

**Series.** Daily cost per (level, key, currency). The default levels are the
subscription (a summary, with resources as drivers) and the resource (with meters
as drivers). Resource group, service and meter levels are available too. A day
with no cost row costs 0.

**Day over day (``dod``).** Day D is compared with a baseline of earlier days:

* the same weekday in the previous 4 weeks, once there are 4 weeks of history
  (so a weekday-only batch job isn't a "spike" every Monday);
* otherwise the previous 14 days, once there are 14 days of history.

D is flagged as a spike only if **all three** hold: robust z-score >= 3.5,
increase >= ``min_delta`` and increase >= ``min_pct`` of the baseline. The z-score
uses the median and the MAD (median absolute deviation). The noise estimate is
the larger of the baseline days' MAD and the MAD of each of the last 28 days'
distance from its own baseline: four to eight same-weekday points alone
underestimate noise and raise false alarms. A floor of ``noise_floor`` x the
median stops a perfectly flat series making a tiny wobble look infinitely
unusual.

**New and stopped cost.** A series whose baseline is all zero and that now costs
>= ``min_delta`` is *new*. One whose baseline median is >= ``min_delta`` and that
now costs nothing has *stopped*. Ordinary decreases aren't flagged.

**Week over week (``wow``).** The 7-day sum ending on D against the 7-day sums
ending 7, 14, 21 and 28 days earlier, with the same three-part rule (``min_delta``
x 7 for the absolute part).

**Runs.** Flagged days of one series form one anomaly. Gaps of up to
``merge_gap`` days are bridged. The anomaly's start is the first day the series
left its baseline band (median + 2 sigma), walking back from the first flagged day.
Its baseline is the per-day baseline at that start; actual is the mean over the
flagged days; delta is the difference.

**Drivers.** Each anomaly's delta is split across its children (subscription ->
resources, resource -> meters) by each child's own change against the same
baseline days, largest first, until 80% of the delta is explained.

**Provisional.** Azure keeps revising the latest day, so an anomaly that
reaches the last day of data is marked provisional.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

Level = Literal["sub", "rg", "service", "resource", "meter"]
Granularity = Literal["dod", "wow"]

Z_THRESHOLD = 3.5
MAD_SCALE = 1.4826  # makes the MAD comparable to a standard deviation
WEEKS_FOR_WEEKDAY_BASELINE = 4  # minimum; more weeks give a steadier noise estimate
MAX_WEEKS_FOR_WEEKDAY_BASELINE = 8
TRAILING_DAYS = 14
POOLED_DAYS = 28  # days of residuals behind each noise estimate
DRIVER_COVERAGE = 0.8
_CENT = Decimal("0.000001")
_CHILD_LEVEL: dict[str, str] = {"sub": "resource", "rg": "resource", "service": "resource",
                                "resource": "meter"}  # fmt: skip


@dataclass(frozen=True)
class Thresholds:
    min_delta: Decimal = Decimal("1.00")  # currency units per day
    min_pct: float = 0.20
    z: float = Z_THRESHOLD
    noise_floor: float = 0.05
    merge_gap: int = 2


@dataclass(frozen=True)
class CostPoint:
    """One cost row, reduced to what detection needs."""

    usage_date: date
    subscription_id: str
    resource_group: str | None
    resource_id: str | None
    service_name: str | None
    meter: str
    cost: Decimal
    currency: str


@dataclass(frozen=True)
class Driver:
    key: str
    delta: Decimal
    share: Decimal


@dataclass
class Anomaly:
    level: str
    key: str
    granularity: str
    currency: str
    period_start: date
    period_end: date
    baseline: Decimal
    actual: Decimal
    delta: Decimal
    score: float | None  # None for new or stopped cost: nothing to score against
    provisional: bool
    kind: str = "spike"  # spike, new or stopped, judged on the first flagged day
    drivers: list[Driver] = field(default_factory=list)


@dataclass(frozen=True)
class _Verdict:
    flagged: bool
    baseline: float
    sigma: float
    z: float | None


Series = dict[date, float]


NO_RESOURCE = "/(no resource)"


def keys_for(p: CostPoint) -> dict[str, str]:
    """The series key of a cost point at each level."""
    resource = p.resource_id or f"{p.subscription_id}{NO_RESOURCE}"
    return {
        "sub": p.subscription_id,
        "rg": f"{p.subscription_id}/{p.resource_group or '(none)'}",
        "service": f"{p.subscription_id}/{p.service_name or '(unknown)'}",
        "resource": resource,
        "meter": f"{resource}|{p.meter}",
    }


def build_series(
    points: Iterable[CostPoint], levels: Sequence[str]
) -> dict[tuple[str, str, str], Series]:
    out: dict[tuple[str, str, str], Series] = defaultdict(lambda: defaultdict(float))
    for p in points:
        keys = keys_for(p)
        for level in levels:
            out[(level, keys[level], p.currency)][p.usage_date] += float(p.cost)
    return out


def _robust(values: Sequence[float], floor: float) -> tuple[float, float]:
    med = statistics.median(values)
    mad = statistics.median(abs(v - med) for v in values)
    return med, max(MAD_SCALE * mad, floor * abs(med), 0.01)


def baseline_days(day: date, first: date) -> list[date] | None:
    """The days a value on ``day`` is compared with, or None without enough history."""
    weekly = [
        day - timedelta(weeks=w)
        for w in range(1, MAX_WEEKS_FOR_WEEKDAY_BASELINE + 1)
        if day - timedelta(weeks=w) >= first
    ]
    if len(weekly) >= WEEKS_FOR_WEEKDAY_BASELINE:
        return weekly
    trailing = [day - timedelta(days=d) for d in range(1, TRAILING_DAYS + 1)]
    if trailing[-1] >= first:
        return trailing
    return None


def _judge(
    value: float, base: Sequence[float], t: Thresholds, scale: float, pooled: float = 0.0
) -> _Verdict:
    med, sigma = _robust(base, t.noise_floor)
    sigma = max(sigma, pooled)
    min_delta = float(t.min_delta) * scale
    if all(b == 0 for b in base):
        return _Verdict(value >= min_delta, 0.0, sigma, None)
    if value == 0:
        return _Verdict(med >= min_delta, med, sigma, None)
    delta = value - med
    z = delta / sigma
    flagged = z >= t.z and delta >= min_delta and (med <= 0 or delta >= t.min_pct * med)
    return _Verdict(flagged, med, sigma, z)


def _value(s: Series, d: date) -> float:
    return s.get(d, 0.0)


def _week_sum(s: Series, end: date) -> float:
    return sum(_value(s, end - timedelta(days=i)) for i in range(7))


def _verdicts(
    s: Series, first: date, last: date, gran: str, t: Thresholds, evaluate_from: date
) -> dict[date, _Verdict]:
    out: dict[date, _Verdict] = {}
    residual = _residuals(s, first, last) if gran == "dod" else {}
    d = max(evaluate_from, first)
    while d <= last:
        if gran == "dod":
            days = baseline_days(d, first)
            if days is not None:
                pooled = [
                    r for i in range(1, POOLED_DAYS + 1)
                    if (r := residual.get(d - timedelta(days=i))) is not None
                ]  # fmt: skip
                scale = MAD_SCALE * statistics.median(pooled) if len(pooled) >= 14 else 0.0
                out[d] = _judge(_value(s, d), [_value(s, b) for b in days], t, 1.0, scale)
        else:
            ends = [d - timedelta(weeks=w) for w in range(1, 5)]
            if ends[-1] - timedelta(days=6) >= first:
                out[d] = _judge(_week_sum(s, d), [_week_sum(s, e) for e in ends], t, 7.0)
        d += timedelta(days=1)
    return out


def _residuals(s: Series, first: date, last: date) -> dict[date, float]:
    """Each day's distance from its own baseline median, for pooling the noise estimate."""
    out: dict[date, float] = {}
    d = first
    while d <= last:
        days = baseline_days(d, first)
        if days is not None:
            out[d] = abs(_value(s, d) - statistics.median(_value(s, b) for b in days))
        d += timedelta(days=1)
    return out


def _runs(flagged: Sequence[date], gap: int) -> list[list[date]]:
    runs: list[list[date]] = []
    for d in sorted(flagged):
        if runs and (d - runs[-1][-1]).days <= gap + 1:
            runs[-1].append(d)
        else:
            runs.append([d])
    return runs


def _start_of(
    s: Series, first_flag: date, verdicts: dict[date, _Verdict], floor: date | None
) -> date:
    """Walk back while each earlier day stayed above its own band (median + 2 sigma).

    Never past ``floor``: the day after the previous anomaly of the same series.
    """
    start = first_flag
    d = first_flag - timedelta(days=1)
    while (floor is None or d >= floor) and (v := verdicts.get(d)) is not None and v.baseline > 0:
        if _value(s, d) <= v.baseline + 2 * v.sigma:
            break
        start = d
        d -= timedelta(days=1)
    return start


def _kind(v: _Verdict) -> str:
    if v.z is not None:
        return "spike"
    return "new" if v.baseline == 0 else "stopped"


def _money(x: float) -> Decimal:
    return Decimal(repr(x)).quantize(_CENT)


def detect(
    points: Sequence[CostPoint],
    *,
    levels: Sequence[str] = ("sub", "resource"),
    granularities: Sequence[str] = ("dod", "wow"),
    thresholds: Thresholds | None = None,
    evaluate_from: date | None = None,
) -> list[Anomaly]:
    """Find anomalies in ``points``; only days on or after ``evaluate_from`` are judged."""
    t = thresholds or Thresholds()
    if not points:
        return []
    first = min(p.usage_date for p in points)
    last = max(p.usage_date for p in points)
    child_levels = sorted({_CHILD_LEVEL[lv] for lv in levels if lv in _CHILD_LEVEL})
    series = build_series(points, sorted({*levels, *child_levels}))
    children = _children(points, levels)

    found: list[Anomaly] = []
    for (level, key, currency), s in sorted(series.items()):
        if level not in levels:
            continue
        for gran in granularities:
            verdicts = _verdicts(s, first, last, gran, t, evaluate_from or first)
            flagged = [d for d, v in verdicts.items() if v.flagged]
            floor: date | None = None
            for run in _runs(flagged, t.merge_gap):
                scale = 7.0 if gran == "wow" else 1.0
                per_day = [
                    (_week_sum(s, d) if gran == "wow" else _value(s, d)) / scale for d in run
                ]
                actual = sum(per_day) / len(per_day)
                # Each day against its own baseline: a run spanning weekdays and a
                # weekend mustn't compare Monday with Saturday.
                baseline = sum(verdicts[d].baseline for d in run) / len(run) / scale
                kind = _kind(verdicts[run[0]])
                # New or stopped cost has no baseline spread to score against, and
                # later days of the run would score against the run's own first days.
                zs = [z for d in run if (z := verdicts[d].z) is not None and kind == "spike"]
                anomaly = Anomaly(
                    level=level,
                    key=key,
                    granularity=gran,
                    currency=currency,
                    period_start=_start_of(s, run[0], verdicts, floor) if gran == "dod" else run[0],
                    period_end=run[-1],
                    baseline=_money(baseline),
                    actual=_money(actual),
                    delta=_money(actual - baseline),
                    score=round(max(zs), 2) if zs else None,
                    provisional=run[-1] >= last - timedelta(days=1),
                    kind=kind,
                )
                anomaly.drivers = _drivers(anomaly, run, gran, series, children, first)
                found.append(anomaly)
                floor = run[-1] + timedelta(days=1)
    return found


def _children(
    points: Iterable[CostPoint], levels: Sequence[str]
) -> dict[tuple[str, str], set[str]]:
    out: dict[tuple[str, str], set[str]] = defaultdict(set)
    for p in points:
        keys = keys_for(p)
        for level in levels:
            child = _CHILD_LEVEL.get(level)
            if child:
                out[(level, keys[level])].add(keys[child])
    return out


def _drivers(
    a: Anomaly,
    run: Sequence[date],
    gran: str,
    series: dict[tuple[str, str, str], Series],
    children: dict[tuple[str, str], set[str]],
    first: date,
) -> list[Driver]:
    child_level = _CHILD_LEVEL.get(a.level)
    if child_level is None or a.delta == 0:
        return []
    deltas: list[tuple[str, float]] = []
    for child in children.get((a.level, a.key), set()):
        s = series.get((child_level, child, a.currency))
        if s is None:
            continue
        change = 0.0
        for d in run:
            if gran == "dod":
                days = baseline_days(d, first) or []
                then = statistics.median(_value(s, b) for b in days) if days else 0.0
                change += _value(s, d) - then
            else:
                ends = [d - timedelta(weeks=w) for w in range(1, 5)]
                change += (_week_sum(s, d) - statistics.median(_week_sum(s, e) for e in ends)) / 7
        deltas.append((child, change / len(run)))

    total = float(a.delta)
    deltas.sort(key=lambda kv: kv[1], reverse=total > 0)
    out: list[Driver] = []
    explained = 0.0
    for child, delta in deltas:
        if explained >= DRIVER_COVERAGE * abs(total) or delta * total <= 0:
            break
        explained += abs(delta)
        out.append(Driver(child, _money(delta), Decimal(repr(round(delta / total, 6)))))
    return out
