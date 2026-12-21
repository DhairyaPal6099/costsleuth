"""Grade the anomaly engine against the simulator's ground truth.

For each seed, the simulator builds the same tenant twice: once with its four
planted spikes and once without (the control). The engine runs on both.

* **Found**: a resource-level day-over-day anomaly on the spike's resource whose
  start is within a day of the planted start. **Exact** means the same day.
* **False alarm**: any resource-level anomaly that matches no planted spike, plus
  any anomaly at all (any level, either granularity) in the control.
* **Attributed**: a subscription-level anomaly whose largest driver is a resource
  with a planted spike.

Everything is deterministic: the same seeds always give the same report.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date

from costsleuth.analysis.anomaly import Anomaly, CostPoint, detect
from costsleuth.sim.generator import NOISE, SPIKES, Scenario, generate


@dataclass
class Report:
    noise: float = NOISE
    seeds: int = 0
    planted: Counter[str] = field(default_factory=Counter)
    found: Counter[str] = field(default_factory=Counter)
    exact: Counter[str] = field(default_factory=Counter)
    false_alarms: int = 0
    control_false_alarms: int = 0
    sub_anomalies: int = 0
    sub_attributed: int = 0

    @property
    def recall(self) -> float:
        return sum(self.found.values()) / max(sum(self.planted.values()), 1)


def points_of(sc: Scenario) -> list[CostPoint]:
    return [
        CostPoint(
            usage_date=r["usage_date"],
            subscription_id=str(r["subscription_id"]),
            resource_group=r["resource_group"],
            resource_id=r["resource_id"],
            service_name=r["service_name"],
            meter=r["meter_id"],
            cost=r["cost_amortized"],
            currency=r["currency"],
        )
        for r in sc.costs
    ]


def _grade(sc: Scenario, anomalies: list[Anomaly], report: Report) -> None:
    planted = [(spike, start, rid) for spike, start, rid in sc.spikes]
    resource = [a for a in anomalies if a.level == "resource"]
    used: set[int] = set()
    for spike, start, rid in planted:
        report.planted[spike.kind] += 1
        for i, a in enumerate(resource):
            if i in used or a.granularity != "dod" or a.key != rid:
                continue
            if abs((a.period_start - start).days) <= 1:
                report.found[spike.kind] += 1
                report.exact[spike.kind] += a.period_start == start
                used.add(i)
                break
    for i, a in enumerate(resource):
        if i in used:
            continue
        # A week-over-week view of a planted spike is the same event, not an alarm.
        same_event = a.granularity == "wow" and any(
            a.key == rid and 0 <= (a.period_start - start).days <= 7 for _, start, rid in planted
        )
        report.false_alarms += not same_event
    planted_rids = {rid for _, _, rid in planted}
    for a in anomalies:
        if a.level == "sub":
            report.sub_anomalies += 1
            report.sub_attributed += bool(a.drivers) and a.drivers[0].key in planted_rids


def evaluate(seeds: Iterable[int], end: date, noise: float = NOISE) -> Report:
    report = Report(noise=noise)
    for seed in seeds:
        report.seeds += 1
        sc = generate(end=end, seed=seed, noise=noise)
        _grade(sc, detect(points_of(sc)), report)
        control = generate(end=end, seed=seed, inject=False, noise=noise)
        report.control_false_alarms += len(detect(points_of(control)))
    return report


def render(report: Report) -> str:
    lines = [
        f"CostSleuth anomaly engine vs simulator ground truth "
        f"({report.seeds} seeds, {report.noise:.0%} daily noise)",
        "",
        f"{'planted spike':<22}{'found':>10}{'exact start':>14}",
    ]
    for spike in SPIKES:
        n = report.planted[spike.kind]
        lines.append(
            f"{spike.kind.replace('_', ' '):<22}{report.found[spike.kind]:>5} / {n:<3}"
            f"{report.exact[spike.kind]:>9} / {n:<3}"
        )
    lines += [
        "",
        f"recall: {report.recall:.0%}",
        f"false alarms with spikes planted: {report.false_alarms}",
        f"false alarms in the control (same tenants, no spikes): "
        f"{report.control_false_alarms} ({report.control_false_alarms / max(report.seeds, 1):.2f}"
        " per tenant per 90 days)",
        f"subscription-level anomalies blamed on a planted resource: "
        f"{report.sub_attributed} / {report.sub_anomalies}",
    ]
    return "\n".join(lines)
