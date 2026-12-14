# Arrival spacing in the MTA feed

A fixed equal-weight average of the current gap and the previous day's gap reduced pooled mean absolute error (MAE) by **16.39 seconds at 30 minutes** and **10.04 seconds at 15 minutes**, compared with the existing selector. The average improved on the existing selector in all four 30-minute test periods and three of the four 15-minute periods. It performed worse on the 15-minute test starting November 24. The production rule is unchanged.

## What the error measures

At each five-minute forecast origin, estimate the gap that the MTA feed will show 15 or 30 minutes later. For each platform, the gap is the difference between the earliest two predicted arrivals for distinct trips. The target is the median gap across the fixed set of platforms for a route and direction. Actual train passages, passenger waits and incident start times are outside the scope of this comparison.

| Test measure | 15 minutes | 30 minutes |
|---|---:|---:|
| Common predictions | 270,899 | 269,919 |
| Possible origins in evaluated groups | 292,110 | 291,564 |
| Common coverage | 92.74% | 92.58% |
| Existing selector MAE, seconds | 155.50 | 169.47 |
| Last available gap | 157.62 | 175.64 |
| Previous day with fallback | 177.12 | 177.60 |
| Online linear model | 179.17 | 197.83 |
| New validation selector | 155.85 | 168.59 |
| Fixed equal-weight average | 145.46 | 153.08 |

Each pair has equal weight. Lower MAE is better. At 30 minutes the average improved on the existing selector on 21 of 23 routes and 18 of 24 New York dates. For example, MAE fell by 29.89 seconds on route R and rose by 11.07 seconds on route C. At 15 minutes the average improved on 18 of 23 routes. The route mix and available pairs vary over time.

## Comparison rules

- **Existing selector** reproduces the stored evaluator. For each route, direction, horizon and split, it defaults to persistence. A candidate needs identical validation coverage and at least a 5% reduction in validation MAE to replace persistence.
- **Persistence** predicts the current gap.
- **Previous day with fallback** uses the value exactly 24 hours before the target time. When unavailable, it uses the gap at the origin. This happened 2,637 times at 15 minutes and 2,550 times at 30 minutes on the common test sample.
- **Online linear** uses the existing small regularized residual model. Training examples mature in order. The model uses current values, lags and time of day. Weights stay fixed through validation and testing.
- **New validation selector** picks the lowest validation MAE among persistence, previous day with fallback and online linear on the same validation pairs. Ties follow that order. It chooses independently by route, direction, horizon and split. There is no minimum improvement threshold. On the 182 group and split combinations at 30 minutes, it chose persistence 112 times, the daily rule 29 times and the linear model 41 times.
- **Fixed equal-weight average** takes half of persistence and half of the previous day with fallback, before computing absolute error. If the previous day is missing, the result equals persistence. The weights are fixed and involve no fitting or search.

## Evaluation and coverage

The four test periods start at 10:10 UTC on November 17, November 24, December 1 and December 8, 2026. Each ends at 00:05 UTC on the following Monday. Every 28-day window uses elapsed-time splits of 60% for training, 20% for validation and 20% for testing, with 30-minute gaps after both boundaries. Origins and targets must remain in the same partition. The tests are disjoint. Training windows overlap and later training can use observations that were previously scored.

Training coverage alone fixes up to three platforms with at least 70% coverage in each group. The evaluator requires complete, fresh feed coverage and the entire fixed platform cohort at the origin, at the required 15-, 30- and 60-minute lags, and at the target. It requires at least 24 training, six validation and six test pairs. Checks cover feed receipt time, cohort consistency, the last training label, lag availability, partition boundaries and the absence of test rows in the new selector.

Coverage divides common predictions by all possible five-minute origins in the evaluated route and direction groups for which the target would fall inside the same test period. It does not describe coverage across every subway line. The existing selector chose a seasonal rule that lacked a test-time value for 30 otherwise eligible 15-minute pairs and 56 otherwise eligible 30-minute pairs. These pairs were excluded from every method. All included comparisons match the earlier production backtest sample.

This is a retrospective comparison on previously examined periods. Multiple forecasts share observations, and the folds are not independent replications. The results justify evaluating the fixed average prospectively on future weeks alongside production. They do not establish an improvement on unseen future service.

## Files and reproduction

`gaps.json` contains counts, MAE, selection frequencies and split boundaries. `gaps-breakdown.csv` pools results separately by route, route and direction, forecast-origin date and forecast-origin hour in America/New_York. Each dimension partitions the same observations. Summing across dimensions would multiply the counts. The direction suffixes N and S follow the versioned NYCT platform convention.

Run the included offline tests from the folder containing the artifacts.

```sh
python3 -B -m unittest -v test_gaps
```

Full reproduction requires an authorized feature store containing the same fixed windows from October 26, 2026 00:05 UTC through December 14, 2026 00:05 UTC. The data are subject to retention. The aggregate release omits individual feed records and predictions. The script checks the evaluator and feature code by SHA-256 and reports a fingerprint of the ordered timestamp and feature digests stored in the window metadata.

Use the [evaluator checkout](https://github.com/stelioszach03/NYC-Subway-Anomaly-Detection/tree/88505b29f3fe0a64fc2631079b8950480d27bd07) with its temporal dependencies installed. From that checkout, set `EXPERIMENT` to the directory containing the scripts, `FEATURE_DB` to the authorized database and `RESULTS` to a new local output directory. The following command runs the read-only calculation at low priority and renders only aggregates.

```bash
set -o pipefail
nice -n 19 ionice -c 3 python3 -B - --database "$FEATURE_DB" < "$EXPERIMENT/gaps.py" |
  python3 -B "$EXPERIMENT/gaps.py" --render "$RESULTS"
```

The offline regression checks compare all four periods against earlier counts and production MAEs. They also reconcile each breakdown with the pooled errors, test fallback and tie behavior, and reject malformed time boundaries or invalid cohort coverage.
