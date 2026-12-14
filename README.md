# MTA-Scan

**[Live subway map](https://stelioszach.com/demos/mta-scan/)** · [Replay a day](https://stelioszach.com/demos/mta-scan/?view=history) · [Compare ten models](https://stelioszach.com/demos/mta-scan/?view=stations#results) · [Technical report (PDF)](artifacts/platform-study/mta-scan-study.pdf) · [Run the study](research/graph/README.md) · [Project timeline](TIMELINE.md)

MTA-Scan estimates how far apart the first two predicted arrivals on a subway platform will be **when the feed updates 15 or 30 minutes later**. It also flags unusual gaps in the current feed, explains each score and shows official service notices separately. A change in arrival estimates can reflect an updated prediction. Actual train passages and passenger waits are unobserved.

[![Historical map of New York, a platform forecast at Fulton Street, and the later estimate. Map © Mapbox © OpenStreetMap contributors.](artifacts/platform-study/replay.jpg)](https://stelioszach.com/demos/mta-scan/?view=history)

At **Fulton St, line 4, December 12 at 8 AM** the gap in the feed was 8m 56s. The offline model estimated 7m 37s for 8:30. The later feed showed 7m 42s. Move the timeline to inspect other outcomes, including misses and missing data. The six-day replay uses archived N platforms. The [189 forecasts recorded in advance](https://stelioszach.com/demos/mta-scan/?view=recorded#results) come from a separate line and direction model.

[View the project on the portfolio](https://stelioszach.com/projects/#mta-scan)

## Extended network and vehicle checks

The [additional-line study](artifacts/network-study/) covers 908 more route-platform pairs on 19 lines. Including the original four-line study, this brings the supported set to **1,122 route-platform pairs on 23 lines**. A platform needs a current reading to receive a forecast. The extension selects among a clock median, persistence and a blend. Live results use a separate versioned ledger so the four-line graph comparison stays intact.

In a separate [vehicle report check](artifacts/network-study/stop-reports.json), 131,542 of 187,536 first estimates for pairs of trips could be matched to later STOPPED_AT messages. The median absolute difference was 41 seconds. These messages report a vehicle standing at a stop. Dwell and reporting delays limit their precision.

## Which forecasts held up?

We compared ten methods across **214 directional platforms on lines 1, 4, 7 and L**. The 70-day archive has 42 days for training, seven for validation, seven for calibration and 14 for testing. Validation selected a compact adaptive Graph WaveNet for both horizons. All methods used the same observable pairs.

| Test horizon | Paired observations | Last gap MAE | Historical median MAE | Graph WaveNet MAE | Nominal 90% band coverage |
|---|---:|---:|---:|---:|---:|
| 15 minutes | 805,102 | 148.35 s | 116.76 s | **97.53 s** | 87.98% |
| 30 minutes | 803,568 | 165.08 s | 116.87 s | **112.67 s** | 89.81% |

- **At 15 minutes** the selected model beat the historical median on every test date. **At 30 minutes** it won on seven dates and lost on seven. The improvement concentrated on weekends. [Daily comparison](artifacts/platform-study/simple-comparison.json)
- Removing the fixed links changed error by less than 0.05 s when learned mixing remained. The evidence for an additional benefit from physical adjacency is weak. [Ablations](artifacts/platform-study/topology-check.json)
- **Forecasting official notices remains unsolved.** Ranking one of four lines by platform gap risk matched 1 of 31 new-notice windows versus 6 for the historical-rate rule. Insufficient coverage excluded 69 of 100 windows. [Numeric panel, clocks and checks](artifacts/platform-study/notices/)
- The [live scoring audit](artifacts/platform-study/scorer/) found a current-gap leak in the legacy baseline. The replacement estimates each timestamp before learning from its outcomes. A fresh two-day check found zero shifted predictions under 9,022 current-gap perturbations. The ongoing anomaly score is a ranking signal.

### Verify without a live feed

Use Python 3.11 or 3.12 with NumPy and New York timezone data. The second command rebuilds the selected model's forecasts, intervals and tail estimates on CPU. Choose a new directory for each run.

```sh
python -m research.graph.verify artifacts/platform-study
python -m research.graph.reproduce artifacts/platform-study --out run-platform
python -m research.monitor.notice_eval
python -m unittest research.graph.test_public research.monitor.test_notice_eval
```

[Data and attribution](artifacts/platform-study/inputs/) · [Protocol](research/graph/PROTOCOL.md) · [Training, evaluation and reproducibility](research/graph/) · [Live monitoring](research/monitor/) · [Scores by date, line, direction, platform and hour](artifacts/platform-study/graph-slices.csv) · [Report source](research/paper/)

## Earlier line-level results

- **Gap forecasts.** At 30 minutes, a fixed equal blend of the current and prior-day gap reduced mean absolute error from 169.47 to 153.08 seconds on 269,919 paired forecasts across four past tests. At 15 minutes it improved three of four periods. The blend is being evaluated alongside production on new observations. [Study, code and data](artifacts/gap-comparison/README.md) · [Results by line, date and hour](artifacts/gap-comparison/gaps-breakdown.csv)
- **Official service notices.** A model ranked three lines per half hour. In the historical holdout, 18 of 93 picks matched a new message, compared with 15 of 93 for the historical-rate ranking. Only 31 of 101 intervals met the coverage requirement. [Protocol, limitations and prospective scoring](docs/NOTICE_STUDY.md)
- **Scope.** The forecasts target the spacing of future feed estimates. Notices measure the first observed publication of a message. Neither establishes actual passenger waits or verified incident onset.

This repository contains the collection, modeling, retrospective evaluation and replay code. The separately maintained [portfolio adapter and UI](https://github.com/stelioszach03/stelioszach-portfolio/tree/main/demo-services/mta-scan) serve the public workspace.

## Architecture

GTFS-Realtime collector → per-stop headway features → online River model and heuristic baselines → database/API → dashboard. An optional PyTorch denoising-autoencoder shadow component is separate from the default local replay. An anomaly score is not a root-cause diagnosis.

The independent [raw history collector](docs/HISTORICAL_COLLECTION.md) preserves
original GTFS-RT snapshots and per-feed freshness in a bounded SQLite archive.
It can run continuously without the experimental stack or a live-model restart.
An optional daily exporter produces typed Parquet for completed UTC days with
verified hashes/counts and independent 90-day/10-GiB retention. This is
collection infrastructure with verified retained history, not an incident-label
source. Forecasting evidence is reported separately below.

The [December 13 audit](artifacts/collection/audit-2026-12-13.json) verified all 74 retained daily exports by digest, byte size and row count. The ingestion ledger contained 80 days at that point. [Earlier coverage audits](docs/COLLECTION_COVERAGE.md) are preserved.

## Official service-alert context

The independent [service-alert collector](docs/SERVICE_ALERTS.md) archives exact official subway-alert snapshots and revisions with response-availability timestamps. A separate read-only panel shows current official messages and route filtering, with source freshness and expiry checks. Collection begins prospectively; alerts are service context rather than validated incident labels.

## Autonomous temporal evaluation

The [offline temporal worker](docs/TEMPORAL_EVALUATION.md) ingests retained raw
snapshots and completed-day Parquet, maintains bounded feature history, and
compares persistence, a 24-hour seasonal baseline and a small incremental linear
model at 15/30 minutes. Train-only platform cohorts, response-availability
timestamps, chronological holdouts and 30-minute boundary purges prevent several
common forms of leakage. Validation selects the algorithm; test data never fit it.

Its target is **future feed-predicted arrival-spacing proxy**, separately by
route and platform direction. It is not observed headway or passenger waiting
time. Short-window feasibility is distinct from longitudinal evidence; public
forecasts require at least 14 days plus freshness and comparable-coverage gates.
Unknown metrics remain null and no incident labels are invented. The versioned
[safe summary interface](docs/TEMPORAL_INTERFACE.md) supports a read-only status
card without exposing the raw archive or starting computation on an HTTP request.

Systemd worker/timers, restart-safe checkpoints, explicit disk/CPU/time bounds
and offline tests are provided. The worker and [public history pane](https://stelioszach.com/demos/mta-scan/#temporalPanel)
are deployed; the [September 24 deployment receipt](docs/TEMPORAL_DEPLOYMENT_2026-09-24.md)
verifies actual operation, namespace isolation and preservation of earlier raw
records. The dated snapshot contains 21h 15m of evaluated feature coverage and
no public forecasts at that time. The October 9 snapshot records active gated
forecasts; check the live pane for their current freshness and availability.

## Constructed scenarios with the archived scorer

The replay uses the legacy scoring path for reproducibility. Its results do not evaluate the current scorer or the platform forecasts. The [sample CSV](evaluation/data/sample_subway_headways.csv) contains 216 representative scenario rows, 16 positive labels and three constructed incident scenarios. It is a demonstration fixture, **not an official MTA-labeled benchmark**. See the [data card](docs/DATA_CARD.md).

| Method | False-alarm rate | Precision@20 | Recall@20 | Detected scenarios |
|---|---:|---:|---:|---:|
| Online model | 0.030 | 0.80 | 1.000 | 3/3 |
| z-score | 0.010 | 0.50 | 0.625 | 3/3 |
| EWMA | 0.005 | 0.50 | 0.625 | 3/3 |
| Fixed threshold | 0.000 | 0.50 | 0.625 | 1/3 |

These recorded [metrics](docs/generated/replay/metrics.json) illustrate a sensitivity/false-alarm trade-off at threshold 0.6. There are no confidence intervals or large-scale quality claims. The legacy JSON field `mean_reciprocal_rank` averages reciprocal ranks of **all positive rows**; it is not standard query-level MRR and should not be compared with that metric.

## Offline checks and replay

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-dev.txt
PYTHONPATH=. python -m pytest -q -m 'not integration'
PYTHONPATH=. python scripts/run_replay_eval.py \
  --input evaluation/data/sample_subway_headways.csv --out-dir /tmp/mta-replay
```

With Node.js installed, `node --test tests/landing_feed.test.mjs` also checks that the landing page clears stale incident rows and starts without fabricated observations.

Replay reads the tracked fixture and writes new local artifacts. Stable BLAKE2 feature hashing avoids dependence on Python's randomized process hash. Unit checks use an in-memory database; live Postgres/MTA integration tests are separate and are not included in the command above.

For the complete stack, inspect the Compose environment and ports before running `docker compose up -d --build db api worker trainer dl_shadow ui`. This starts collectors and makes network calls. Docker must be available; static GTFS input and any external context credentials must be configured separately. The replay command does not start that stack.

## Limits

- Only three constructed incident scenarios; no evidence of transit-scale performance or causal lead-time benefit.
- Live feeds may be stale, incomplete or inconsistent. Weather/service-alert context is optional and needs its own source.
- Static GTFS data are absent, so map/stops views need separately prepared input.
- The PyTorch shadow model is installed in the worker image, not the minimal local requirements.
- No uptime/SLA, calibrated risk, official MTA endorsement or production deployment claim is made.

[MIT license](LICENSE); MTA data usage terms remain separate.
