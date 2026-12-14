# Can arrival estimates anticipate a new service notice?

[Open the live comparison](https://stelioszach.com/demos/mta-scan/#results) and choose **Service notices**. [Download the frozen historical test](../artifacts/notice-study/notice-study.json).

At each UTC half hour, a model selects three lines. The question is whether a newly observed official service message will mention a selected line in the following 30 minutes. One notice can name several lines. The score counts a line once per interval, even if several messages mention it. This measures message receipt. An actual disruption can start before the first notice arrives.

## What happened in the historical pilot

The chronological holdout had 101 half hours. Only 31 qualified, with 699 eligible line intervals and 85 positive line intervals. All 70 exclusions were due to insufficient alert coverage. This leaves a small, selectively observed sample.

| Ranking | Picks matching a new message | Precision | Recall | Unmatched picks per observed line-day | Median time to first receipt on a hit |
|---|---:|---:|---:|---:|---:|
| Regularized logistic model | 18 / 93 | 19.4% | 21.2% | 5.15 | 11.0 min |
| Prior notice rate by line | 15 / 93 | 16.1% | 17.6% | 5.36 | 12.35 min |

The three additional matches are exploratory. The comparison cannot establish operational benefit or a reliable incident detector. The model always fills three slots, even if there is little evidence for a new notice. The live anomaly map, official notices, gap forecasts and constructed replay remain separate.

## Frozen protocol

1. [Read the independent service-alert archive](SERVICE_ALERTS.md). Time starts at response availability. Check each distinct gzip payload against its stored SHA-256 and parse the complete feed. Suppress IDs already known before the archive begins and those in the first fresh baseline. Exclude planned work, unknown kinds, missing routes and inactive first observations. Retain only the routes present on the first observation of a service notice ID. A stale first observation cannot be promoted by a later revision. Exact route strings are preserved.
2. Store five-minute counts in a private, bounded ledger. At least one fresh receipt is required in the five minutes ending at the decision and each of the next six five-minute bins. An absent or stale interval is excluded. The alert time gate matches the collector, allowing source ages from −30 to 600 seconds. A fresh poll can repeat an unchanged feed. Initial bootstrap uses up to seven days of retained receipts, and later ticks append new intervals after a two-minute guard. The rolling ledger retains at most 90 days, with a 32 MiB SQLite budget.
3. Use the completed five-minute arrival feature window ending ten minutes before the decision. Require fresh coverage from all eight feeds and at least five platforms on a line. Pool directions, clip gap estimates at 1,800 seconds and compute the median, 90th percentile, fractions of gaps at least 15 minutes and at most two minutes, and log platform count. Time-of-day and weekend terms use New York time. The historical reconstruction uses stored feed receipt times. Historical computation latency cannot be proven.
4. Use the first 70% of elapsed half hours to fit the normalization, regularized logistic model, route offsets and smoothed prior rates. Training used 117 eligible half hours. Rank only lines with training support and observed features. Both rankings use the same eligible lines, three picks and deterministic route-ID tie breaks. Training labels stop at the split. Test labels start strictly after it. Scores measure rankings, not calibrated probabilities.
5. Match first eligible receipt in the interval open on the left and closed on the right. An interval containing a message for an ineligible line contributes to a separate unmatched count. Median lead measures minutes from the decision boundary to first receipt. Unmatched picks per observed line-day divide false picks by eligible line intervals and multiply by 48.
6. The prospective worker saves both rankings before the interval starts, skips missed decisions and never backfills a pick. Once the target interval closes, a decision becomes scored or excluded. It retains up to 90 days of decisions. Only totals and the frozen model digest leave private state. No public route-level warnings are issued.

## Parallel gap comparison

A second ledger pairs each published 15- or 30-minute forecast with an equal average of the current gap and the gap exactly one day before its target, falling back to the current value when necessary. The candidate must use the same fixed cohort as the published forecast. A pair must be recorded before its target time. An exact matching future observation settles both errors. Missing targets expire after a one-hour grace period. Cumulative counts survive pruning of settled rows after one day. This comparison leaves the production rule unchanged. [Inspect the historical comparison and its limitations](../artifacts/gap-comparison/README.md).

## Operation and testing

The implementation uses the existing history worker environment. The demo reads an [aggregate JSON document](https://stelioszach.com/demos/mta-scan/data/study-live.json). It refreshes every five minutes and labels stale summaries unavailable. The two timers in [infra](../infra/) use distinct schedules. The notice ledger uses the collector's systemd identity and opens the archive with SQLite read-only mode. The ranking worker receives read-only mounts of compact receipts and temporal data. Its private model and submitted picks stay outside the web root. The publisher copies only the prepared aggregate into a public runtime directory using atomic replacement. The nginx snippet uses an exact match. The temporal worker's deployment uses the scoped resource override in [temporal-budget.conf](../infra/temporal-budget.conf) during concurrent Parquet ingestion and evaluation.

The offline tests use constructed data and no network requests.

```sh
PYTHONPATH=. python -m pytest tests/test_alert_ledger.py tests/test_notice_study.py tests/test_shadow_gaps.py
(cd artifacts/gap-comparison && python -m unittest test_gaps)
```
