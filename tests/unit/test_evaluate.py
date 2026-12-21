from datetime import date

from costsleuth.sim.evaluate import evaluate, render
from costsleuth.sim.generator import SPIKES

END = date(2026, 12, 20)


def test_default_noise_finds_every_spike_without_false_alarms() -> None:
    """Guard: a change that costs recall or adds alarms at default noise fails here."""
    report = evaluate(range(1, 21), end=END)
    assert report.seeds == 20
    assert report.recall == 1.0
    assert sum(report.exact.values()) == 20 * len(SPIKES)
    assert report.false_alarms == 0
    assert report.control_false_alarms == 0
    assert report.sub_attributed == report.sub_anomalies > 0


def test_render_names_every_spike() -> None:
    text = render(evaluate([1], end=END))
    assert "recall: 100%" in text
    for spike in SPIKES:
        assert spike.kind.replace("_", " ") in text
