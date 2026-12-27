"""SECOM loader and analysis, on a small invented file in the same format."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import func, select

from fabpulse import db, secom, stats
from fabpulse.schema import dim_sensor, fact_process_run, fact_tool_event

RUNS = 120


@pytest.fixture()
def source(tmp_path):
    """Invented readings: sensor 1 jumps on failed runs, sensor 2 is constant."""
    rng = np.random.default_rng(5)
    values = rng.normal(size=(RUNS, secom.SENSOR_COUNT))
    failed = np.zeros(RUNS, dtype=bool)
    failed[5::10] = True
    values[failed, 0] += 8
    values[:, 1] = 100.0
    values[3, 2] = np.nan
    times = pd.date_range("2008-07-19 23:30", periods=RUNS, freq="3h")
    pd.DataFrame(values).to_csv(tmp_path / "secom.data", sep=" ", header=False, index=False, na_rep="NaN")
    lines = [
        f'{1 if bad else -1} "{when:%d/%m/%Y %H:%M:%S}"\n' for bad, when in zip(failed, times)
    ]
    # Out of time order on purpose: the rules only make sense on ordered runs.
    order = [1, 0, *range(2, RUNS)]
    (tmp_path / "secom_labels.data").write_text("".join(lines[i] for i in order))
    return tmp_path


def test_load_keeps_order_missing_values_and_shared_dimensions(source, sqlite_engine):
    readings, runs = secom.read_secom(source)
    assert runs["ts"].is_monotonic_increasing
    counts = secom.load_secom(readings, runs, sqlite_engine)
    assert counts["fact_process_run"] == RUNS
    assert counts["fact_sensor_reading"] == RUNS * secom.SENSOR_COUNT - 1
    with sqlite_engine.connect() as conn:
        # 02:30 belongs to the night shift that began the day before.
        keys = conn.execute(
            select(fact_process_run.c.date_key, fact_process_run.c.shift_key).limit(2)
        ).all()
        assert keys == [(20080719, 3), (20080719, 3)]
        constant = conn.execute(select(dim_sensor.c.sensor_id).where(dim_sensor.c.is_constant)).all()
        assert constant == [("S002",)]
    # Loading again replaces the tables instead of doubling them.
    assert secom.load_secom(readings, runs, sqlite_engine) == counts


def test_analysis_finds_the_sensor_that_fails(source, sqlite_engine):
    readings, runs = secom.read_secom(source)
    secom.load_secom(readings, runs, sqlite_engine)
    result = secom.analyse(sqlite_engine)
    assert result["failed_runs"] == 12
    assert result["sensors_charted"] == secom.SENSOR_COUNT - 1
    strongest = result["association"]["strongest"][0]
    assert strongest["sensor"] == "S001" and strongest["q"] < 1e-6
    assert sum(month["runs"] for month in result["by_month"]) == RUNS
    assert result["alarms"][-1]["precision_pct"] is None  # no run has 20 sensors out


def test_loader_refuses_a_warehouse_with_tool_events(warehouse, source):
    readings, runs = secom.read_secom(source)
    engine = db.get_engine()
    with pytest.raises(RuntimeError, match="tool events"):
        secom.load_secom(readings, runs, engine)
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(fact_tool_event)).scalar_one() > 0


@pytest.mark.parametrize("label", ["0", "2"])
def test_unknown_label_is_refused(source, label):
    path = source / "secom_labels.data"
    path.write_text(path.read_text().replace("-1 ", f"{label} ", 1))
    with pytest.raises(ValueError, match="labels must be"):
        secom.read_secom(source)


def test_auc_and_adjusted_p_values_on_known_numbers():
    failed = np.array([True, True, False, False])
    assert secom.auc(np.array([3.0, 4.0, 1.0, 2.0]), failed) == 1.0
    assert secom.auc(np.array([1.0, 1.0, 1.0, 1.0]), failed) == 0.5
    adjusted = secom.benjamini_hochberg(np.array([0.04, 0.01, 0.03]))
    assert adjusted == pytest.approx([0.04, 0.03, 0.04])


def test_monthly_means_remove_a_shared_drift():
    """A sensor that only drifts with the failure rate is not linked within months."""
    rng = np.random.default_rng(3)
    month = np.repeat([1, 2], 200)
    failed = rng.random(400) < np.where(month == 1, 0.4, 0.05)
    sensor = pd.DataFrame({"S001": rng.normal(size=400) + np.where(month == 1, 3.0, 0.0)})
    assert secom.sensor_association(sensor, failed)[0] < 0.001
    assert secom.sensor_association(sensor, failed, month)[0] > 0.05


def test_zone_rules_do_not_fire_on_a_normal_point():
    """Rules 3 and 4 used to count one excursion again on the points after it."""
    two = stats.detect_run_rules([2.5, 2.5, 0.1], center=0.0, sigma=1.0)
    assert [v["index"] for v in two if v["rule"].startswith("rule_3")] == []
    four = stats.detect_run_rules([0.0, 1.5, 1.5, 1.5, 1.5, 0.1], center=0.0, sigma=1.0)
    assert [v["index"] for v in four if v["rule"].startswith("rule_4")] == [4]
