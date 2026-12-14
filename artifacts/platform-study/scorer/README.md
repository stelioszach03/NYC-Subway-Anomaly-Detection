# Live scorer audit

Changing only the current gap changed **none of 9,022 expected gaps** in the December 2–3 check. It changed **8,924 downstream anomaly scores**. This separation is intentional. First estimate the gap from prior information, then use the current observation to measure the discrepancy.

The target here is the gap between two feed-predicted arrival times **at the current timestamp**. The separate 15- and 30-minute platform experiments target future feed snapshots. None of these measurements establish passenger waits, realized train spacing or detection of actual incidents.

## What changed after the initial check

The first past-only implementation (v3 preview) had **117.02 seconds MAE**, above the **109.22 seconds** of the simple rolling mean on November 30 and December 1. That observation motivated a new selection rule. The preview also passed unbounded absolute errors in seconds to ADWIN, which reset the learner 15 times during this two-day replay. The updated v3.1 scorer supplies a bounded dimensionless error and defaults to the rolling mean. It switches to a learned blend only when a complete preceding window of paired errors favors it.

| Method | Development MAE (s) | Subsequent MAE (s) | Subsequent median absolute error (s) | Subsequent RMSE (s) |
|---|---:|---:|---:|---:|
| Rolling mean of up to six earlier gaps | 109.22 | 124.46 | 83.33 | 187.40 |
| v3.1 with past-error selection | 106.71 | 120.98 | 81.17 | 182.64 |
| v3 preview with ungated blend | 117.02 | 123.28 | 83.72 | 183.81 |
| Legacy v2 as displayed | 259.01 | 243.83 | 163.77 | 344.07 |

The first comparison reuses the data that motivated the change and is subject to selection bias. Before computing the next two days, we fixed the scorer, sample, date range, initialization and primary comparison. Each scorer started again from an empty state for December 2–3. The primary difference there was **−3.48 seconds MAE** for v3.1 versus the rolling mean over 8,974 matched observations. The direction was the same for all four lines. The preview remained slightly better on line 4 (161.23 vs 161.85 seconds) and on December 3 alone (126.44 vs 126.66). We did not tune again after this check.

This is a retrospective check on an adjacent interval from the same archive. It uses the same platforms and correlated observations. It is neither a prospective deployment test nor independent replication. The selection rule and drift signal changed together, so their separate effects cannot be identified here.

## Sampling and coverage

Use the [platform array](../inputs/graph.npz) generated from five-minute observations with fresh inputs across the eight feed groups. Platform eligibility uses earlier training-period coverage. This audit reads observed spacing and validity masks only. It does not use neural predictions or graph edges.

For each line (1, 4, 7, L) and direction (N, S), sort the eligible platform IDs lexicographically and take zero-based indices floor(n/4) and floor(3n/4). Process the resulting 16 platforms in that order within each timestamp. Each interval contains 576 five-minute timestamps, beginning at 00:00 UTC inclusive and ending at 00:00 UTC two days later, exclusive.

| UTC dates in 2026 | Possible | Missing | Outside 60–3,600 s | Valid | Cold | Matched |
|---|---:|---:|---:|---:|---:|---:|
| Nov 30 and Dec 1 | 9,216 | 184 | 117 | 8,915 | 48 | 8,867 |
| Dec 2 and Dec 3 | 9,216 | 59 | 135 | 9,022 | 48 | 8,974 |

No interpolation fills missing gaps. The five-minute archive can repeat trip pairs. The live adapter scores a pair's first observed snapshot within its tracking window. This difference in sampling and the small platform selection limit transfer to the live network.

## Temporal controls

* The live estimator sees line and platform identity, calendar, elapsed observation time and summaries from the **previous** 24 valid observations per platform. All rows at one timestamp are scored before fitting on any of them.
* The first three observations per platform accumulate history without entering the scored comparison. The five-minute initialization value is an unscored seed. The preview and v3.1 withheld all 48 cold entries in each interval. The legacy score reached exactly one on six cold entries in development and four in the subsequent check.
* Let M be the mean of up to six earlier gaps. Once 64 eligible errors have accumulated after initialization or reset, compute an alternative B = 0.65 M + 0.35 clip(P, 0.5 M, 1.5 M), where P is the online passive-aggressive regression estimate. The preview used B whenever available. Revision 3.1 compares both methods' absolute errors on the preceding 250 eligible paired observations pooled over platforms. It chooses B only for a strictly smaller sum. An incomplete window or tie keeps M. The choice is fixed for the entire timestamp.
* Revision 3.1 selected B on 4,981 development rows and 4,911 subsequent rows. ADWIN consumes min(1, absolute error / max(expected gap, 120 seconds)). A reset clears the predictor, tree, shadow errors and calibration history while retaining route-stop observations. There were six resets in each interval. Fewer resets alone do not establish a better model.

## Reading the score

The score is a weighted sum of available unit-interval signals. Weights renormalize when signals are still warming up. Every reported decomposition is checked against the score.

| Signal | Full weight | Definition |
|---|---:|---|
| Error tail | 0.40 | Absolute error above the prior median, divided by max(30 s, prior p99 minus median), clipped to [0, 1]. Requires 64 prior errors. |
| Relative gap | 0.25 | Absolute error divided by max(expected gap, 120 s), capped at one. |
| Local gap | 0.25 | Absolute distance to the prior median divided by three times max(30 s, 1.4826 × local MAD), capped at one. |
| Isolation | 0.10 | HalfSpaceTrees on bounded residual, local deviations and calendar inputs. Requires a 250-observation reference window. |

The residual buffer retains at most 8,000 eligible errors. At a threshold of 0.60 the new rule selected 815 subsequent observations versus 1,306 for v2. Counts describe ranking behavior, not classification accuracy.

For each valid observation, increase the gap by 60 seconds or decrease it by 60 if an increase exceeds the upper filter bound. Hold the prior state fixed. Require exactly identical v3.1 predictor inputs and expected gaps. Never learn from the alternative. The legacy model used current-gap ratios, deltas and cold-start imputations. Its raw prediction changed by more than 1e−9 seconds in 8,868 of 8,915 development probes and 8,976 of 9,022 subsequent probes. For error comparisons we use max(0, legacy estimate), reproducing what the previous adapter displayed. The original anomaly score was calculated before clipping.

The [development](results.json) and [subsequent](confirmation/results.json) results give per-line and second-day metrics, reset counts, selected methods and input hashes. [Development cost](cost.json) and [subsequent cost](confirmation/cost.json) record local arm64 CPU measurements. The subsequent means were 39.06 microseconds per valid row for v3.1 and 218.87 for legacy. Timings cover scoring and learning, excluding feature construction, counterfactual probes, network and database I/O. The new code computes reference quantiles once per timestamp. The old code recomputes them row by row. These measurements do not establish production response times.

## Reproduce

Use Python 3.12, NumPy 2.5.5, River 0.25.0 and the matching [portfolio adapter](https://github.com/stelioszach03/stelioszach-portfolio/tree/main/demo-services/mta-scan/mtascan). The [audit script](../../../research/monitor/audit_score.py) imports the live modules from that checkout. The [archived preview](../../../research/monitor/preview_v3.py) is retained only for the diagnostic comparison. Its SHA-256 is checked before execution. From this repository root, with fresh output paths, run

```sh
export ADAPTER=/path/to/stelioszach-portfolio/demo-services/mta-scan
export STUDY=artifacts/platform-study
python research/monitor/audit_score.py --graph "$STUDY/inputs/graph.npz" \
  --adapter "$ADAPTER" --out /tmp/score-development
python research/monitor/audit_score.py --graph "$STUDY/inputs/graph.npz" \
  --adapter "$ADAPTER" --confirmation --out /tmp/score-subsequent
cmp "$STUDY/scorer/results.json" /tmp/score-development/results.json
cmp "$STUDY/scorer/confirmation/results.json" /tmp/score-subsequent/results.json
```

The timer is isolated in cost.json and varies between runs. The release omits raw feed messages, trip identifiers, private paths and live checkpoints.
