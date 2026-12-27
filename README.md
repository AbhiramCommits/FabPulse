# FabPulse

FabPulse loads semiconductor process data into a star schema, runs control charts,
Western-Electric run rules and Pareto analysis on it, and shows equipment health in a
FastAPI and React console. I tested the rules on real production data and the console on generated logs.

I ran everything below on my M3 MacBook Air.

## Results on real fab data

[UCI SECOM](https://doi.org/10.24432/C54305) is 1,567 production runs from a real semiconductor
line between July and October 2008, with 590 anonymous sensors and a pass/fail result for each run.
104 runs failed (6.6%). I loaded all 882,579 readings and charted the
474 sensors that vary; the other 116 never change.
All numbers are in [`secom_results.json`](reports/secom_results.json).

**The run rules fire constantly and say almost nothing about which runs fail.**

| Rule | Flags | Per failed run | Per passed run | AUC, limits from all runs | AUC, limits set on the first half |
|---|---:|---:|---:|---:|---:|
| 1 point beyond 3σ | 6,116 | 5.62 | 3.78 | 0.57 (0.51 to 0.62) | 0.48 (0.39 to 0.58) |
| 8 in a row on one side | 10,721 | 6.56 | 6.86 | 0.49 (0.43 to 0.54) | 0.50 (0.41 to 0.58) |
| 2 of 3 beyond 2σ | 4,147 | 2.78 | 2.64 | 0.52 (0.47 to 0.57) | 0.40 (0.31 to 0.49) |
| 4 of 5 beyond 1σ | 11,682 | 6.93 | 7.49 | 0.46 (0.40 to 0.52) | 0.42 (0.34 to 0.50) |

AUC is the chance that a failed run has more flags than a passed one: 0.50 is a coin flip.
Brackets are 95% intervals. In the last column the limits come from passed runs in the first
half and are judged on the second half, which is how a fab would use them.

- 99.9% of runs break at least one rule on at least one sensor. With hundreds of charts, some
  are always out.
- Only the 3σ rule is slightly better than chance, and that disappears on later runs. The process
  drifts, so every later run breaks the old 3σ limits somewhere, and the 2-of-3 rule even fires
  less on the failed runs.

Counting how many sensors are beyond 3σ at once helps a little:

| Sensors beyond 3σ | Runs | Failed | Share that failed | Share of all failures caught |
|---|---:|---:|---:|---:|
| 1 or more | 1,265 | 85 | 6.7% | 81.7% |
| 5 or more | 462 | 38 | 8.2% | 36.5% |
| 10 or more | 126 | 15 | 11.9% | 14.4% |
| 20 or more | 39 | 8 | 20.5% | 7.7% |

**The Pareto points at the wrong sensors.** It takes 196 sensors to reach 80% of the 3σ flags, so there
is no "vital few". 23 sensors do differ between failed and passed runs (5% false discovery rate), but
only 3 of them are among the 23 that flag most. The strongest one, S130, never crosses 3σ.

Some of that link is timing: failures fell from 15 of 65 runs in July to 18 of 588 in September
while sensors drifted. After removing each sensor's monthly mean, 6 sensors remain.

Running real data also exposed a bug. Rules 3 and 4 counted one excursion again on the normal
points that followed it. That is fixed, and the demo's rule count fell from 159 to 151.

## Console demo on generated data

SECOM has no tools, downtime or fault codes, so the console runs on a **synthetic** log from
[`data/generate.py`](data/generate.py): 12 tools, 90 days, with degradations and bad rows added on purpose.
These numbers show that the pipeline works, not how a fab behaves.

![Fleet overview: KPI cards, throughput control chart and fault Pareto](docs/fleet-overview.png)

![Tool drill-down: control chart, shift handoffs and event timeline](docs/tool-drilldown.png)

More screens: [fault heatmap](docs/fault-heatmap.png), [dark theme](docs/dark-mode.png), [phone layout](docs/mobile.png).

| What the demo shows ([report](reports/fabpulse_report.md)) | |
|---|---:|
| Events loaded | 309,796 |
| Days beyond 3σ, across tools and metrics | 19 |
| Run-rule violations | 151 |
| Fault codes behind 80% of 7,191 faults | 9 of 15 |

| API latency on PostgreSQL 15 ([all endpoints](reports/api_latency.json)) | p50 | p95 |
|---|---:|---:|
| Fault Pareto | 24 ms | 25 ms |
| Control chart | 332 ms | 336 ms |
| Fleet KPIs | 352 ms | 360 ms |
| Full engineer report | 1,122 ms | 1,150 ms |

## How it works

```
 SECOM files ───► fabpulse.secom ──► dim_sensor · fact_process_run · fact_sensor_reading ─┐
                                               │ shared dim_date · dim_shift              ├─► fabpulse.stats
 generated logs ► fabpulse.ingest ─► dim_tool · dim_fault · fact_tool_event ──────────────┘   limits, rules, Pareto
                  validates, counts rejects                                                         │
                                                                      React console ◄── FastAPI ◄───┘
```

PostgreSQL is the main database and SQLite works without a server. Counts and sums are done in SQL,
statistics in NumPy. The reasons are in [`DECISIONS.md`](docs/DECISIONS.md), the tables in
[`schema.sql`](scripts/schema.sql), and the API in [`openapi.json`](api/openapi.json).

## How to run

You need Python 3.11+ and Node 20.19+.

```bash
make setup
make secom          # download SECOM (2 MB), load it and test the rules

export FABPULSE_DATABASE_URL="sqlite:///$PWD/data/fabpulse.db"
make gen ingest     # generate and load the demo data
make api            # http://127.0.0.1:8000/docs
make web            # http://localhost:5173
```

`make ingest` rebuilds the whole database it points at. Without `FABPULSE_DATABASE_URL` that is a
local PostgreSQL database called `fabpulse` if one answers, otherwise SQLite. `make secom` always
uses its own file, `data/secom.db`.

`make test` runs the Python and web tests. GitHub Actions runs them too, loads the demo
into PostgreSQL 15, and passes on `main`.

## Validated and not validated

Validated: the SECOM results are the same on SQLite and PostgreSQL, each rule is tested on series
with known answers, and the loader is tested for ordering, missing readings and repeat loads.

Not validated:

- The equipment KPIs (uptime, MTBF, MTTR, yield) on real data. I found no public log with those fields.
- The shifts in SECOM. It records times but not shifts, so I assumed 06:00, 14:00 and 22:00.
- What any SECOM sensor measures. The names were removed by the publisher.

## Limitations

- The charts assume readings are roughly normal and independent. Many SECOM sensors are neither.
- There is no EWMA, CUSUM or multivariate chart, which suit slow drift better.
- p-values use a normal approximation.
- The console does not show SECOM; its results are only in the JSON report.
- The report endpoint scans the whole fact table on each request.
- There is no authentication.

## What I learned

- TODO
- TODO
- TODO
