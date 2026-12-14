# Additional platforms and vehicle stop reports

[Live monitor](https://stelioszach.com/demos/mta-scan/) · [Code](../../research/network/) · [Results by line](results.json) · [Vehicle report counts](stop-reports.json)

## A clock reference for 19 more lines

This extension covers a different set of platforms from the original four-line graph model. We kept 908 of 2,585 candidate route-platform keys on 2, 3, 5, 6, A, C, D, E, F, FS, G, GS, H, J, M, N, Q, R and SI. Eligibility requires two estimated arrivals from distinct trips in at least 70% of training snapshots. A route can cover only part of its advertised service. Joining these counts to the four original lines gives 1,122 supported keys. The number actually forecast varies with current source coverage.

We reused the [availability and timestamp rules](../../research/graph/PROTOCOL.md) and UTC cutoffs of the original study. October 5 through November 15, 2026 supply training observations. The following two weeks are reserved separately for method selection and interval calibration. Held-out origins and their target times must both fall between November 30 inclusive and December 14 exclusive. Estimates refer to the gap between predicted arrivals in that later feed snapshot.

| Horizon | Observable pairs | Last estimate MAE | Clock median MAE | Selected MAE | Band coverage | Mean width |
|---|---:|---:|---:|---:|---:|---:|
| 15 min | 3,359,571 | 208.58 s | 164.66 s | 163.84 s | 90.06% | 724.27 s |
| 30 min | 3,348,017 | 230.24 s | 164.79 s | 165.07 s | 90.42% | 747.05 s |

For each horizon and line we selected the lowest validation MAE among persistence, a median by platform and local target half-hour split by weekday versus weekend, and 75% median plus 25% current. Missing clock cells fall back to the training platform median. At 15 minutes, 12 lines selected median, six selected blend and one selected persistence. At 30 minutes, 16 selected median and three blend. The simple median slightly outperformed the selected model overall at 30 minutes. Train and test periods are correlated and the study did not evaluate a different season. No test-based method switch took place.

Nominal 90% intervals use the calibration absolute error at rank ceil(0.90 × (n + 1)), clipped to the available sample. Group by platform and local six-hour origin band, pooling across platforms in that band when fewer than 96 residuals are available, then across all bands. Endpoints stay within 0 to 3,600 seconds. Broad intervals can cover many outcomes even when the point forecast misses.

## Independent check against vehicle reports

For lines 1, 4, 7 and L, we extracted the earliest eligible prediction for each ordered pair of trips and platform from December 9–12 UTC. We used the first two distinct predicted arrivals within the next hour and a 60-second gap floor, preserving the day and trip start time in the matching key. The archived polls require a complete snapshot, fresh response and usable timestamp. Over 13,194 fresh polls including lookback and follow-up, 185,528 unique station-trip keys had a qualifying [GTFS Realtime STOPPED_AT report](https://gtfs.org/documentation/realtime/reference/). No trip or vehicle identifiers are published.

- Of 187,536 candidate pairs, 131,542 had both vehicle timestamps later than the prediction, both reports received later, in the predicted order and within one hour.
- 52,900 lacked at least one matching report. Another 2,087 were already reported or had a timestamp no later than the estimate. The remaining 1,007 failed the order or horizon check.
- Mean absolute difference was 68.87 seconds, median absolute difference 41 seconds and mean signed difference −13.15 seconds (feed minus report gap).

The outcome is the spacing of first observed vehicle timestamps while stopped. It depends on polling cadence, dwell and matching success. It cannot establish true arrival instants or passenger waits. This check measures the initial feed gap separately from the 15- and 30-minute forecast benchmark. Missing matches could be systematic.

## Reproduction and operation

From the repository root, Python 3.11 with NumPy and a New York timezone database can reproduce the numerical summary from the 19 included arrays. Times are Unix seconds, gaps are integer seconds and −1 is missing. The clock arrays contain trained medians, validation choices and calibration radii. The code pins the deployed weights by SHA-256. A different archive encoding can have the same array values but a different file digest.

~~~sh
python -m research.network.study artifacts/network-study/inputs work/network-reproduction
python -m pytest tests/test_network_extension.py tests/test_platform_forecast.py
~~~

The optional source reconstruction requires an authorized archive retaining these dates and the GTFS bindings. Run these commands against a snapshot, writing to new paths.

~~~sh
python -m research.network.prepare --export /path/to/features.sqlite3 > work/lines.gz
python -m research.network.prepare work/lines.gz work/derived
python -m research.network.stops /path/to/history.sqlite3 > work/stop-reports.json
~~~

The public inputs suffice for the clock study. Only summarized vehicle counts are available after raw archive rotation. The live worker publishes a separate network object within the existing JSON endpoint. An independent 64 MiB ledger stores forecasts before the outcome, keeps detailed settled rows for eight hours, aggregates scores by horizon, and withholds stale origins. A missing target expires after one hour and never counts as zero error.

Data derived from [Metropolitan Transportation Authority feeds](https://www.mta.info/developers). Estimates may be delayed or incomplete. Independent study, unaffiliated with the MTA. [Feed terms](https://www.mta.info/developers/terms-and-conditions) apply separately from the software license.
