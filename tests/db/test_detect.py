from __future__ import annotations

from datetime import date

from sqlalchemy import Engine, func, select

from costsleuth.analysis.detect import run_detection
from costsleuth.db.models import Anomaly, AnomalyDriver
from costsleuth.db.session import tenant_session
from costsleuth.sim.seed import seed, sim_tenant_id

END = date(2026, 12, 18)


def test_detect_finds_planted_spikes_and_reruns_in_place(app_engine: Engine) -> None:
    scenario = seed(app_engine, "detecttest", end=END)
    tid = sim_tenant_id("detecttest")
    first = run_detection(app_engine, tid)
    assert first.anomalies > 0

    with tenant_session(app_engine, tid) as s:
        rows = s.scalars(select(Anomaly).where(Anomaly.granularity == "dod")).all()
        starts = {(a.key.lower(), a.period_start) for a in rows if a.level == "resource"}
        for _, start, rid in scenario.spikes:
            assert (rid.lower(), start) in starts
        sub = [a for a in rows if a.level == "sub"]
        assert sub
        drivers = s.scalars(
            select(AnomalyDriver).where(AnomalyDriver.anomaly_id == sub[0].id)
        ).all()
        assert drivers
        assert [d.rank for d in drivers] == sorted(d.rank for d in drivers)
        counts = (
            s.scalar(select(func.count()).select_from(Anomaly)),
            s.scalar(select(func.count()).select_from(AnomalyDriver)),
        )

    second = run_detection(app_engine, tid)
    assert second.anomalies == first.anomalies
    with tenant_session(app_engine, tid) as s:
        assert (
            s.scalar(select(func.count()).select_from(Anomaly)),
            s.scalar(select(func.count()).select_from(AnomalyDriver)),
        ) == counts


def test_detect_sees_only_its_own_tenant(app_engine: Engine) -> None:
    seed(app_engine, "detect-a", end=END)
    seed(app_engine, "detect-b", end=END)
    run_detection(app_engine, sim_tenant_id("detect-a"))
    with tenant_session(app_engine, sim_tenant_id("detect-b")) as s:
        assert s.scalar(select(func.count()).select_from(Anomaly)) == 0
