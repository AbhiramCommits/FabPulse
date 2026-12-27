"""Real process data: load UCI SECOM and test the SPC rules against pass/fail.

SECOM is 1,567 production runs from a semiconductor line, each with 590
anonymous sensor readings and a pass/fail result. It has no tools, equipment
states, throughput or fault codes, so it is loaded as runs and readings next to
the tool-event facts, sharing ``dim_date`` and ``dim_shift``.

Usage:
    cd api
    python -m fabpulse.secom --src ../data/secom --out ../reports/secom_results.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import Engine, func, insert, inspect, select

from . import config, db, stats
from .ingest import build_date_dimension
from .schema import (
    SHIFT_ROWS,
    date_key,
    dim_date,
    dim_sensor,
    dim_shift,
    fact_process_run,
    fact_sensor_reading,
    fact_tool_event,
    operational_date,
)

DEFAULT_URL = f"sqlite:///{config.DATA_DIR / 'secom.db'}"
SENSOR_COUNT = 590
RULES = (
    "rule_1_3sigma",
    "rule_2_eight_same_side",
    "rule_3_two_of_three_2sigma",
    "rule_4_four_of_five_1sigma",
)
#: Runs with at least this many sensors beyond 3σ, for the alarm table.
ALARM_LEVELS = (1, 5, 10, 20)
#: Seed and size of the bootstrap behind every confidence interval.
BOOTSTRAP_SEED = 20261227
BOOTSTRAP_ROUNDS = 2000


def shift_code(hour: int) -> str:
    """Return the FabPulse shift for an hour. SECOM does not record shifts."""
    return "A" if 6 <= hour < 14 else "B" if 14 <= hour < 22 else "C"


def read_secom(src: str | Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Read ``secom.data`` and ``secom_labels.data``.

    Returns:
        ``(readings, runs)``: one row per run in both. ``readings`` has a column
        per sensor; ``runs`` has ``ts`` and ``failed``.

    Raises:
        ValueError: When the files disagree or hold an unknown label or time.
    """
    root = Path(src)
    readings = pd.read_csv(root / "secom.data", sep=r"\s+", header=None, na_values="NaN")
    labels = pd.read_csv(root / "secom_labels.data", sep=r"\s+", header=None, names=["label", "ts"])
    if readings.shape[1] != SENSOR_COUNT:
        raise ValueError(f"expected {SENSOR_COUNT} sensors, found {readings.shape[1]}")
    if len(readings) != len(labels):
        raise ValueError(f"{len(readings)} runs but {len(labels)} labels")
    if not labels["label"].isin([-1, 1]).all():
        raise ValueError("labels must be -1 (pass) or 1 (fail)")
    ts = pd.to_datetime(labels["ts"], format="%d/%m/%Y %H:%M:%S", utc=True)
    order = np.argsort(ts.to_numpy(), kind="stable")
    readings = readings.iloc[order].reset_index(drop=True).astype(float)
    readings.columns = [f"S{column + 1:03d}" for column in range(SENSOR_COUNT)]
    runs = pd.DataFrame({"ts": ts, "failed": labels["label"] == 1})
    return readings, runs.iloc[order].reset_index(drop=True)


def load_secom(readings: pd.DataFrame, runs: pd.DataFrame, engine: Engine) -> dict[str, int]:
    """Replace the SECOM tables in *engine* and return the row counts.

    Raises:
        RuntimeError: When the warehouse holds tool events. The console takes its
            date range from ``dim_date``, so the two sets stay in separate files.
    """
    if inspect(engine).has_table(fact_tool_event.name):
        with engine.connect() as conn:
            if conn.execute(select(fact_tool_event.c.event_key).limit(1)).first():
                raise RuntimeError("this warehouse holds tool events; use a separate database")
    db.drop_all(engine)
    db.create_all(engine)

    codes = [shift_code(ts.hour) for ts in runs["ts"]]
    days = [operational_date(ts, code) for ts, code in zip(runs["ts"], codes)]
    shift_keys = {code: key for key, code, _start, _end in SHIFT_ROWS}
    naive = engine.dialect.name == "sqlite"
    run_rows = [
        {
            "run_key": index + 1,
            "date_key": date_key(day),
            "shift_key": shift_keys[code],
            "ts": (ts.tz_localize(None) if naive else ts).to_pydatetime(),
            "failed": bool(failed),
        }
        for index, (ts, failed, code, day) in enumerate(
            zip(runs["ts"], runs["failed"], codes, days)
        )
    ]
    sensors = [
        {
            "sensor_key": index + 1,
            "sensor_id": name,
            "n_readings": int(readings[name].notna().sum()),
            "is_constant": bool(readings[name].nunique() <= 1),
        }
        for index, name in enumerate(readings.columns)
    ]
    shift_rows = [
        dict(zip(("shift_key", "shift_code", "start_hour", "end_hour"), row)) for row in SHIFT_ROWS
    ]
    with engine.begin() as conn:
        dates = build_date_dimension(min(days), max(days))
        conn.execute(insert(dim_date), dates.to_dict(orient="records"))
        conn.execute(insert(dim_shift), shift_rows)
        conn.execute(insert(dim_sensor), sensors)
        conn.execute(insert(fact_process_run), run_rows)
        for index, name in enumerate(readings.columns):
            column = readings[name].dropna()
            if len(column):
                conn.execute(
                    insert(fact_sensor_reading),
                    [
                        {"sensor_key": index + 1, "run_key": int(run) + 1, "value": float(value)}
                        for run, value in column.items()
                    ],
                )
    tables = (dim_date, dim_shift, dim_sensor, fact_process_run, fact_sensor_reading)
    with engine.connect() as conn:
        return {
            table.name: int(conn.execute(select(func.count()).select_from(table)).scalar_one())
            for table in tables
        }


def read_warehouse(engine: Engine) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return ``(readings, runs)`` from the warehouse, varying sensors only."""
    runs = pd.read_sql_query(
        select(
            fact_process_run.c.run_key,
            fact_process_run.c.ts,
            fact_process_run.c.failed,
            dim_date.c.year,
            dim_date.c.month,
            dim_shift.c.shift_code,
        )
        .join(dim_date, dim_date.c.date_key == fact_process_run.c.date_key)
        .join(dim_shift, dim_shift.c.shift_key == fact_process_run.c.shift_key)
        .order_by(fact_process_run.c.run_key),
        engine,
    ).set_index("run_key")
    runs["failed"] = runs["failed"].astype(bool)
    long = pd.read_sql_query(
        select(
            fact_sensor_reading.c.run_key, dim_sensor.c.sensor_id, fact_sensor_reading.c.value
        )
        .join(dim_sensor, dim_sensor.c.sensor_key == fact_sensor_reading.c.sensor_key)
        .where(dim_sensor.c.is_constant.is_(False)),
        engine,
    )
    readings = long.pivot(index="run_key", columns="sensor_id", values="value")
    return readings.reindex(runs.index), runs


def rule_flags(readings: pd.DataFrame, baseline: np.ndarray) -> dict[str, np.ndarray]:
    """Apply the run rules to every sensor.

    Args:
        readings: Runs in time order by sensor.
        baseline: Which runs set each sensor's mean and σ.

    Returns:
        Rule name to a run × sensor boolean array.
    """
    flags = {rule: np.zeros(readings.shape, dtype=bool) for rule in RULES}
    for column, name in enumerate(readings.columns):
        values = readings[name].to_numpy()
        reference = values[baseline]
        reference = reference[~np.isnan(reference)]
        sigma = float(np.std(reference, ddof=1)) if len(reference) > 1 else 0.0
        if sigma <= 0:
            continue
        for hit in stats.detect_run_rules(values, float(np.mean(reference)), sigma):
            flags[hit["rule"]][hit["index"], column] = True
    return flags


def auc(score: np.ndarray, failed: np.ndarray) -> float:
    """Chance that a failed run scores higher than a passed one (0.5 = no signal)."""
    ranks = pd.Series(score).rank().to_numpy()
    n_fail, n_pass = int(failed.sum()), int((~failed).sum())
    if not n_fail or not n_pass:
        return float("nan")
    return float((ranks[failed].sum() - n_fail * (n_fail + 1) / 2) / (n_fail * n_pass))


def auc_interval(score: np.ndarray, failed: np.ndarray) -> list[float]:
    """95% bootstrap interval for :func:`auc`, resampling failed and passed runs."""
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    fails, passes = score[failed], score[~failed]
    labels = np.r_[np.ones(len(fails), dtype=bool), np.zeros(len(passes), dtype=bool)]
    draws = [
        auc(np.r_[rng.choice(fails, len(fails)), rng.choice(passes, len(passes))], labels)
        for _ in range(BOOTSTRAP_ROUNDS)
    ]
    return [round(float(edge), 3) for edge in np.percentile(draws, [2.5, 97.5])]


def benjamini_hochberg(p_values: np.ndarray) -> np.ndarray:
    """Return false-discovery-rate adjusted p-values."""
    order = np.argsort(p_values)
    scaled = p_values[order] * len(p_values) / np.arange(1, len(p_values) + 1)
    adjusted = np.empty(len(p_values))
    adjusted[order] = np.minimum(np.minimum.accumulate(scaled[::-1])[::-1], 1.0)
    return adjusted


def sensor_association(
    readings: pd.DataFrame, failed: np.ndarray, groups: np.ndarray | None = None
) -> np.ndarray:
    """p-value per sensor for a shift between failed and passed runs (Welch).

    With *groups*, each group's mean is removed first, so a sensor that only
    drifted while the failure rate changed does not count.
    """
    result = np.ones(readings.shape[1])
    for column, name in enumerate(readings.columns):
        values = readings[name]
        if groups is not None:
            values = values - values.groupby(groups).transform("mean")
        a, b = values[failed].dropna().to_numpy(), values[~failed].dropna().to_numpy()
        if len(a) < 5 or len(b) < 5:
            continue
        error = math.sqrt(a.var(ddof=1) / len(a) + b.var(ddof=1) / len(b))
        if error > 0:
            result[column] = math.erfc(abs(a.mean() - b.mean()) / error / math.sqrt(2))
    return result


def _compare(flags: dict[str, np.ndarray], failed: np.ndarray, rows: np.ndarray) -> dict[str, Any]:
    """Summarise how each rule's flags line up with failure over *rows*."""
    outcome = failed[rows]
    combined = dict(flags)
    combined["any_rule"] = np.logical_or.reduce([flags[rule] for rule in RULES])
    summary = {}
    for rule, hits in combined.items():
        per_run = hits[rows].sum(axis=1).astype(float)
        summary[rule] = {
            "flags": int(per_run.sum()),
            "runs_flagged_pct": round(float((per_run > 0).mean() * 100), 1),
            "mean_flags_failed_run": round(float(per_run[outcome].mean()), 2),
            "mean_flags_passed_run": round(float(per_run[~outcome].mean()), 2),
            "auc": round(auc(per_run, outcome), 3),
            "auc_95": auc_interval(per_run, outcome),
        }
    return summary


def analyse(engine: Engine) -> dict[str, Any]:
    """Run control charts, run rules and a Pareto, and compare them with pass/fail."""
    readings, runs = read_warehouse(engine)
    failed = runs["failed"].to_numpy()
    everything = np.ones(len(runs), dtype=bool)

    # 1) Limits from every run, the way the console draws its charts.
    flags = rule_flags(readings, everything)
    beyond = flags["rule_1_3sigma"]
    per_run = beyond.sum(axis=1)
    alarms = []
    for level in ALARM_LEVELS:
        hit = per_run >= level
        alarms.append(
            {
                "min_sensors_beyond_3sigma": level,
                "runs": int(hit.sum()),
                "failed_runs": int(failed[hit].sum()),
                "precision_pct": round(float(failed[hit].mean() * 100), 1) if hit.any() else None,
                "recall_pct": round(float(failed[hit].sum() / failed.sum() * 100), 1),
            }
        )

    # 2) Limits from the passed runs in the first half, judged on the second half.
    half = np.arange(len(runs)) < len(runs) // 2
    monitored = rule_flags(readings, half & ~failed)

    # 3) Pareto of sensors by 3σ flags, against the sensors that do differ.
    months = (runs["year"] * 100 + runs["month"]).to_numpy()
    p_values = sensor_association(readings, failed)
    adjusted = benjamini_hochberg(p_values)
    within_month = benjamini_hochberg(sensor_association(readings, failed, months))
    pareto = pd.DataFrame(
        {"sensor": readings.columns, "flags": beyond.sum(axis=0), "q": adjusted, "p": p_values}
    ).sort_values(["flags", "sensor"], ascending=[False, True], ignore_index=True)
    pareto["cumulative_pct"] = pareto["flags"].cumsum() / max(pareto["flags"].sum(), 1) * 100
    linked = set(pareto.loc[pareto["q"] < 0.05, "sensor"])
    top = list(pareto["sensor"].head(len(linked)))

    by_month = runs.groupby(["year", "month"])["failed"].agg(["size", "sum"]).reset_index()
    by_shift = runs.groupby("shift_code")["failed"].agg(["size", "sum"]).reset_index()
    return {
        "runs": len(runs),
        "failed_runs": int(failed.sum()),
        "failed_pct": round(float(failed.mean() * 100), 2),
        "first_run": str(runs["ts"].iloc[0]),
        "last_run": str(runs["ts"].iloc[-1]),
        "sensors_charted": int(readings.shape[1]),
        "by_month": [
            {"month": f"{r.year}-{r.month:02d}", "runs": int(r.size_), "failed": int(r.failed_)}
            for r in by_month.rename(columns={"size": "size_", "sum": "failed_"}).itertuples()
        ],
        "by_shift": [
            {"shift": r.shift_code, "runs": int(r.size_), "failed": int(r.failed_)}
            for r in by_shift.rename(columns={"size": "size_", "sum": "failed_"}).itertuples()
        ],
        "limits_from_all_runs": _compare(flags, failed, everything),
        "alarms": alarms,
        "limits_from_first_half": {
            "baseline_passed_runs": int((half & ~failed).sum()),
            "monitored_runs": int((~half).sum()),
            "monitored_failed_runs": int(failed[~half].sum()),
            "rules": _compare(monitored, failed, ~half),
        },
        "pareto": {
            "sensors_with_flags": int((pareto["flags"] > 0).sum()),
            "sensors_for_80_pct": int((pareto["cumulative_pct"] < 80).sum() + 1),
            "top": [
                {
                    "sensor": r.sensor,
                    "flags": int(r.flags),
                    "cumulative_pct": round(float(r.cumulative_pct), 1),
                    "linked_to_failure": bool(r.q < 0.05),
                }
                for r in pareto.head(10).itertuples()
            ],
        },
        "association": {
            "linked_sensors": len(linked),
            "linked_after_removing_monthly_means": int((within_month < 0.05).sum()),
            "linked_in_top_of_pareto": len(linked & set(top)),
            "top_of_pareto_size": len(top),
            "strongest": [
                {"sensor": r.sensor, "q": float(f"{r.q:.2g}"), "flags": int(r.flags)}
                for r in pareto.sort_values("p").head(10).itertuples()
            ],
        },
    }


def main(argv: list[str] | None = None) -> int:
    """CLI: load SECOM into its own warehouse, analyse it and write the results."""
    parser = argparse.ArgumentParser(description="Load UCI SECOM and test the SPC rules on it")
    parser.add_argument("--src", default="../data/secom", help="directory with the SECOM files")
    parser.add_argument("--db-url", default=DEFAULT_URL, help="warehouse to rebuild for SECOM")
    parser.add_argument("--out", help="write the results as JSON")
    args = parser.parse_args(argv)
    try:
        started = time.perf_counter()
        readings, runs = read_secom(args.src)
        engine = db.get_engine(args.db_url)
        counts = load_secom(readings, runs, engine)
        loaded = time.perf_counter()
        results = analyse(engine)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"SECOM load failed: {exc}", file=sys.stderr)
        return 1
    results = {
        "source": "UCI SECOM, https://doi.org/10.24432/C54305",
        "warehouse_rows": counts,
        "missing_readings": int(readings.isna().sum().sum()),
        "constant_sensors": int((readings.nunique() <= 1).sum()),
        "load_s": round(loaded - started, 1),
        "analysis_s": round(time.perf_counter() - loaded, 1),
        **results,
    }
    text = json.dumps(results, indent=2) + "\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
