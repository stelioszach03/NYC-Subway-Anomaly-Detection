# Forecasting platform gaps on four subway routes

Can other stops on the same line help estimate the gap that will appear in the MTA feed 15 or 30 minutes later? On this test period, the model that learned how to combine observations across stops had the lowest pooled error. Removing the fixed stop-to-stop edges from that model changed mean absolute error by less than 0.05 seconds at either horizon. The experiment supports learned relationships within a line and direction. It provides little evidence of an additional benefit from the physical edges.

The unit of analysis is a **route and directional platform** on the 1, 4, 7 or L. At each eligible five-minute snapshot the collector takes the two earliest predicted arrivals for distinct trips within the next hour and subtracts their timestamps. The target is that gap in a later snapshot. It measures what the feed will show. Actual train passages, platform waits, train identities across snapshots and incident times are outside the target.

[Protocol](PROTOCOL.md) · [Derived input data](../../artifacts/platform-study/inputs/README.md) · [Results](../../artifacts/platform-study/graph-summary.json) · [All slices](../../artifacts/platform-study/graph-slices.csv) · [Training record](../../artifacts/platform-study/graph-training.json) · [Structural checks](../../artifacts/platform-study/topology-check.json)

## Held-out comparison

Lower mean absolute error (MAE) in seconds is better. The 14 held-out UTC days start on November 30 and end on December 13, 2026. Both horizons use the same eligibility rule across methods. A missing outcome excludes that pair from every method. Missing inputs at the origin withhold that platform's forecast. The replay can therefore show an issued estimate even when there is no subsequent reading to score.

| Method | 15 min MAE | 30 min MAE |
|---|---:|---:|
| Last gap | 148.35 | 165.08 |
| Prior day with fallback | 168.67 | 169.17 |
| Prior week with fallback | 152.69 | 153.52 |
| Equal-weight last gap and prior day | 137.09 | 143.49 |
| Training median by platform and clock slot | 116.76 | 116.87 |
| Temporal convolution without spatial mixing | 113.29 | 117.73 |
| Compact STGCN | 113.17 | 117.53 |
| Direct diffusion GRU | 112.84 | 117.46 |
| Graph WaveNet with fixed walks only | 113.23 | 117.67 |
| **Compact Graph WaveNet with learned relationships** | **97.53** | **112.67** |

The adaptive model won **validation** at both horizons before calibration or test scoring. In the table, it has 34.26% lower test MAE than persistence at 15 minutes and 31.75% lower at 30 minutes. Against the temporal convolution, the reductions are 15.76 and 5.05 seconds. At 30 minutes the simple historical median had lower error on the 4 and 7 and on seven individual test days. Error varies substantially by service pattern. The earlier route-level experiment aggregates a small group of platforms. Its MAEs are not directly comparable with these individual platform outcomes.

| Held-out measure | 15 minutes | 30 minutes |
|---|---:|---:|
| Common forecast/outcome pairs | 805,102 | 803,568 |
| Possible pairs | 862,206 | 861,564 |
| Pair coverage | 93.38% | 93.27% |
| Median absolute error | 62.14 s | 73.28 s |
| Root mean square error | 152.92 s | 171.79 s |
| Empirical coverage of nominal 90% bands | 87.98% | 89.81% |
| Mean band width | 398.51 s | 499.11 s |

An [exploratory comparison](../../artifacts/platform-study/simple-comparison.json) uses the strongest simple reference on validation, the historical clock median. The selected model's MAE minus the median's was −19.23 seconds at 15 minutes and −4.19 seconds at 30 minutes. The corresponding day-block ranges were [−25.75, −13.16] and [−10.56, +1.39] seconds. At the longer horizon the range crosses zero. Grouping by **UTC origin date**, the model's error was 20.31 seconds lower on the four weekend dates and 1.31 seconds higher on the ten weekdays. The sample is too short to establish a stable weekend effect.

Band widths matter alongside coverage. At 15 minutes, coverage fell to 83.50% on December 6. The intervals use the next seven days of residuals after validation, grouped by platform and six-hour local time band. They are clipped to the one-hour feasible range. Calibration uses only outcomes strictly before the test period. The [split residual rank](https://arxiv.org/abs/2107.07511) is a practical calibration rule here. Dependence, changes in service and informative missingness prevent a distribution-free guarantee.

### How much did the learned graph add?

We kept the same dilated temporal model, removed its adaptive support by replacing it with identity, and retained the observed forward and reverse walks. The full model's test MAE minus the fixed model's MAE was −15.70 seconds at 15 minutes and −4.99 seconds at 30 minutes. Central 95% ranges across paired resamples of consecutive two-day blocks were [−16.56, −14.56] and [−5.71, −4.05] seconds. This comparison changes both information sharing and the number of learned parameters. The adaptive model has 6,998 parameters per seed versus 4,430 in the fixed-support model.

Two **exploratory refits** followed the primary comparison. They did not affect model choice, calibration or the replay.

| Structural control | 15 min MAE | 30 min MAE |
|---|---:|---:|
| Learned support, both fixed walks replaced with identity | 97.57 | 112.66 |
| Learned support, assigned fixed walks permuted within line and direction | 98.35 | 113.03 |

For the first control, the signed MAE difference from the full model was +0.045 seconds and −0.012 seconds respectively. Both day-block ranges include zero. One permutation alone cannot establish that the actual topology always beats a random one. A learned support matrix can also encode station-specific differences and common schedules. Its entries are not causal effects.

## What the models see

The 70-day grid contains 20,160 five-minute timestamps, with 20,093 complete fresh-feed bins. Among 280 candidate route/platform combinations, 214 met the 70% training coverage threshold. The retained tensor contains 4,129,518 observed gaps. Missing entries stay missing, and a genuine zero is preserved. Fixed edges come from successive stops in the October 5–6 training feed records, retaining transitions with at least 100 observations and at least 10% of the origin stop's observed next-stop transitions. There are 208 directed edges. No edge or learned support crosses a route or direction boundary. Links are historical service adjacencies, not a full track or transfer map.

Training spans October 5 through November 15 UTC. Checkpoint and model selection use November 16–22. Calibration uses November 23–29. Test origins and outcomes are confined to November 30 through December 13. Only earlier measurements enter a later origin. For each horizon, the last three or six five-minute bins in a partition have no in-partition label. Calendar inputs use New York local time, including the autumn clock change. Daily and weekly matches use elapsed UTC time before the target. If a matching value is missing, the simple baseline substitutes the current gap. The historical clock baseline uses local half-hour and weekday/weekend groups with a training-median fallback.

The neural inputs cover eight consecutive five-minute snapshots ending at the origin. Each step uses three gaps (current and the two prior-day horizon matches), three observed flags, four clock and weekly sine/cosine terms, and the training median. Centered gaps are divided by 300 seconds. Missing features use the training median and an explicit flag. The loss excludes every missing target. Each model outputs both horizons directly.

[models.py](models.py) uses dense PyTorch operators on 214 nodes. The following compact variants implement specific components of published designs. Their sizes, output heads and training procedures differ from the original studies.

- [STGCN](https://www.ijcai.org/proceedings/2018/505) uses two gated temporal convolution blocks around a first-order symmetric normalized graph operation. Replacing the support with identity gives the parameter-matched temporal control.
- [DCRNN](https://arxiv.org/abs/1707.01926) motivates the diffusion GRU. The reset, update and proposal maps use the input and one forward and one reverse random-walk step. A direct prediction head replaces the autoregressive decoder.
- [Graph WaveNet](https://www.ijcai.org/proceedings/2019/264) uses gated causal taps at dilations 1, 2 and 4, residual and skip paths, forward and reverse random walks, and a learned matrix. Products of two six-dimensional node embeddings pass through a rectifier and a masked row softmax. The fixed variant removes the learned matrix.

Each neural entry averages two forecasts trained with seeds 42 and 31415. Width is 12. AdamW uses learning rate 0.004, weight decay 0.01, gradient norm cap 5 and batches of 96 randomly ordered origins. Five epochs were run for each fit. The mean validation MAE across the two horizons selects each seed's checkpoint. The lowest ensemble validation error then selects one model per horizon. No held-out labels determine the model or its interval width.

The [moving-block calculation](https://doi.org/10.1214/aos/1176347265) resamples paired days, retaining all methods and stops at once. A draw concatenates seven sampled two-day blocks from 13 overlapping blocks. Reported point differences use all original pairs. The range is the 2.5th to 97.5th percentiles over 4,000 draws, seed 713. It describes sensitivity to the observed day mix and does not characterize a future season. A million overlapping pairs do not amount to a million independent trials.

## Reproduce from the repository root

The [input data](../../artifacts/platform-study/inputs/README.md) are project calculations from the [MTA subway feeds](https://www.mta.info/developers). This independent analysis has no MTA endorsement. The historical inputs may be incomplete or delayed. See the [MTA feed terms](https://www.mta.info/developers/terms-and-conditions). No source feed, database access, accelerator or PyTorch installation is needed to check the selected model.

### 1. Replay the released model on CPU

Use Python 3.12, NumPy and the America/New_York timezone database. Install dependencies once, then all commands below can run offline. In a new virtual environment the recorded NumPy version can be installed with the first command. Omit it for an already provisioned environment.

~~~sh
python -m pip install numpy==2.5.5
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1
EVIDENCE=artifacts/platform-study
python -m unittest -v research.graph.test_public
python -m research.graph.inputs "$EVIDENCE/inputs"
python -m research.graph.verify "$EVIDENCE"
python -m research.graph.simple_comparison "$EVIDENCE"
python -m research.graph.reproduce "$EVIDENCE"
~~~

The input checker validates the exact schema, array fingerprint and edge derivation. The aggregate checker reconciles all 5,280 rows, model choice, checkpoint selection, pooled MAEs, empirical interval coverage, mean widths and paired day-block summaries. Each slice dimension covers the same observations. Summing across the five dimensions would multiply the counts by five.

The CPU replay checks the published model and risk digests, reconstructs the 19-bin input schedule, recomputes calibration residual ranks and forecasts all 4,032 held-out origins. It measures MAE, RMSE, median absolute error, interval coverage and width on the common sample. It then rebuilds the training thresholds, time-to-return curves and monotone risk map and checks the test Brier score. The [CPU check record](../../artifacts/platform-study/cpu-check.json) shows the observed numerical agreement.

To retain the arrays, specify a **new** scratch folder. The final command repeats only the risk calculation from the regenerated arrays.

~~~sh
RUN=run-cpu
python -m research.graph.reproduce artifacts/platform-study --out "$RUN"
python -m research.monitor.risk "$RUN"
~~~

The CPU command copies the released input array into the scratch folder. It never replaces the committed weights.

| File relative to the run folder | Meaning |
|---|---|
| raw/graph.npz | Released 70-day tensor and the UTC cutoffs |
| graph/cal.npz | Validation-selected 30-minute predictions on 2,016 calibration origins × 214 platforms, in seconds |
| graph/predictions.npz | Current gaps, predictions, limits, labels and masks over 4,032 test origins × 214 platforms × two horizons |
| graph/risk-model.npz | Reconstructed threshold table, return-time medians and isotonic probability bins |
| graph/risk-values.npz | Test risk, threshold and time-to-return arrays at the same origins and node indices |
| graph/risk.json | Test metrics and calibration counts calculated by the shared risk module |
| cpu-check.json | Recomputed errors, radius discrepancies and risk checks |

The node order is identical across files. The horizon axis is [15, 30] minutes. The CPU replay's all_predictions axis contains only the selected ensemble. The fresh-fit path below includes all ten methods. Each row at t aligns to the same node at t+3 or t+6 grid positions. Targets outside their own split or missing at the exact future time remain unscored. Risk calibration therefore uses 399,840 scored 30-minute calibration pairs and 803,568 test pairs. The test labels include 83,398 above-threshold outcomes. The threshold uses the training-only platform, local hour and weekend group at the **target time**. It falls back to the platform quantile if fewer than 64 observations are available and has a 60-second floor. Recovery instead fixes the **origin threshold** and measures time to the first later feed reading at or below it, censored at the first missing reading and capped at one hour.

The CPU risk rebuild reproduced the released risk parameters exactly on the recorded host. A prediction near a probability-bin edge can map to an adjacent bin after floating-point rounding. In one test case the two backends produced 336.00003 and 336.00000 seconds at a 480-second threshold. The resulting ratios straddled the 0.70 edge. One probability differed among 803,568 scored pairs. Both Brier scores round to 0.091275. The verifier allows absolute differences of 0.01 seconds in timing metrics, 0.0001 in interval coverage, 0.001 in refitted probabilities and 0.00001 in aggregate risk metrics. Use the stored risk parameters to serve the versioned model.

### 2. Optionally refit all methods

The recorded environment used Python 3.12.13, PyTorch 2.15.0 and NumPy 2.5.5 on Apple M4 Max using Metal. CPU and CUDA are supported by the same code path. Floating-point differences across backends can alter optimization. These commands use a separate new output folder. Set DEVICE to mps for the recorded backend.

~~~sh
python -m pip install -r research/graph/requirements.txt
python -m unittest -v research.graph.test_graph
DEVICE=cpu
RUN=run-refit
mkdir -p "$RUN/raw"
cp artifacts/platform-study/inputs/graph.npz "$RUN/raw/graph.npz"
python -m research.graph.experiment "$RUN/raw/graph.npz" "$RUN/graph/checkpoints" --device "$DEVICE"
python -m research.graph.evaluate "$RUN/raw/graph.npz" "$RUN/graph/checkpoints" "$RUN/graph" --device "$DEVICE"
python -m research.graph.export_weights "$RUN/raw/graph.npz" "$RUN/graph" --device "$DEVICE"
python -m research.monitor.risk "$RUN"
python -m research.graph.topology "$RUN/raw/graph.npz" "$RUN/graph" --device "$DEVICE"
python -m research.graph.verify "$RUN/graph" --raw "$RUN/raw/graph.npz" --private "$RUN/graph/predictions.npz" --weights "$RUN/graph/export/graph-weights.npz"
~~~

The experiment writes one checkpoint per seed and architecture, selected by validation MAE. Evaluation generates the complete test comparison. The exporter writes the 30-minute calibration predictions, shared deployment module and refitted graph parameters. It stops if the new validation selection differs from the architecture supported by this deployment. The optional topology command performs only the exploratory refits. The full replay check compares the CPU runtime with the model outputs for every test origin.

### 3. Optionally reconstruct the historical features

Only this step needs authorized access to the original feature database, the archived training days and PyArrow. It is unnecessary to replay or train from the released data. Write the intermediate export into a separate local workspace. Availability of the archived days depends on retention.

~~~sh
python -m research.monitor.export_graph windows /path/features.sqlite3 > windows.jsonl.gz
python -m research.monitor.export_graph edges /path/parquet > links.json
python -m research.monitor.build_graph windows.jsonl.gz links.json graph.npz
~~~

Compare the ordered array fingerprint with 82d25d442048440b8caac02180b6d4494f89cff97698c72167e3e06b2526ce28. A fresh reconstruction from the original exported windows and transition counts matched the released file byte for byte on the recorded host.

### Portable prediction

[forecast.py](forecast.py) needs only NumPy, Python's standard library and local timezone data. [The model file](../../artifacts/platform-study/model/graph-weights.npz) contains the two trained parameter sets, fixed and learned supports, training medians, residual radii and public graph metadata. It contains no individual observations. Each timestamp requests 19 distinct historical bins ending at or before the origin. Supply only eligible, completed snapshots. A caller must separately check the source age and the model digest before publication.

~~~python
from research.graph.forecast import GapForecaster

model = GapForecaster("artifacts/platform-study/model/graph-weights.npz")
# origin is an integer UTC epoch on a 300-second boundary.
# read_fresh_snapshot(t) supplies {route_platform_key: gap_seconds} or {}.
snapshots = {t: read_fresh_snapshot(t) for t in model.required_times(origin)}
records = model.rows(origin, snapshots)
~~~

The [portable parity pass](../../artifacts/platform-study/numpy-parity.json) checked every held-out origin against Metal, including forecasts with no subsequent reading. On 1,622,952 finite predictions, maximum disagreement was 0.000306 seconds or less for predictions and bounds. Current and prior-day values and all missing masks agreed. The verifier allows up to 0.01 seconds for platform differences. The recorded local prediction time excludes data retrieval, graph construction, the API and browser rendering.
