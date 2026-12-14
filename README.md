# MTA-Scan

**[Live NYC subway monitor](https://stelioszach.com/demos/mta-scan/)** · [Deployed adapter and UI source](https://github.com/stelioszach03/stelioszach-portfolio/tree/main/demo-services/mta-scan)

Start with **Explore a stop** to compare a predicted gap with its station baseline. Open the line's forecasts or [compare six forecasting methods](https://stelioszach.com/demos/mta-scan/#results). The map uses eight GTFS-Realtime feeds.

## Results you can inspect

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

## Recorded replay evidence

The [sample CSV](evaluation/data/sample_subway_headways.csv) contains 216 representative scenario rows, 16 positive labels and three constructed incident scenarios. It is a demonstration fixture, **not an official MTA-labeled benchmark**. See the [data card](docs/DATA_CARD.md).

| Method | False-alarm rate | Precision@20 | Recall@20 | Detected scenarios |
|---|---:|---:|---:|---:|
| Online model | 0.030 | 0.80 | 1.000 | 3/3 |
| z-score | 0.010 | 0.50 | 0.625 | 3/3 |
| EWMA | 0.005 | 0.50 | 0.625 | 3/3 |
| Fixed threshold | 0.000 | 0.50 | 0.625 | 1/3 |

These recorded [metrics](docs/generated/replay/metrics.json) illustrate a sensitivity/false-alarm trade-off at threshold0.6. There are no confidence intervals or large-scale quality claims. The legacy JSON field `mean_reciprocal_rank` averages reciprocal ranks of **all positive rows**; it is not standard query-level MRR and should not be compared with that metric.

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
