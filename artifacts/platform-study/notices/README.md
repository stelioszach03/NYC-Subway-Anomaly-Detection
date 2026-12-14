# Does a high forecast gap risk identify the next line with a notice?

The historical frequency reference matched **6 of 31** picks. Ranking by mean calibrated platform risk matched **1 of 31**. This exploratory check provides no support for using the upper-tail gap forecast to predict official messages. The experiment measures the timing of first recorded message receipts. It cannot establish when a disruption began, which trains it affected or whether an unannounced incident occurred.

| One line per eligible origin | Matches | Precision | Recall over 11 positive line intervals | Median seconds to receipt | Median seconds to creation |
|---|---:|---:|---:|---:|---:|
| Mean 30-minute gap risk | 1 | 3.23% | 9.09% | 1,126 | 1,113 |
| Prior receipt frequency | 6 | 19.35% | 54.55% | 532.5 | 392 |

## Decisions and eligibility

The study uses non-overlapping half hours from December 7, 2026 at 01:00 UTC through December 14 at 00:00 UTC. The split at December 11 at 22:00 UTC matches the [earlier notice experiment](../../notice-study/notice-study.json). The graph archive ends half an hour earlier than that experiment. The earlier ranking used a different candidate set and three picks. This check uses one pick from lines 1, 4, 7 and L.

At origin t, each line needs at least one reporting platform per direction. Average the calibrated risks across all currently reporting platforms on each line. Each risk estimates whether the **feed-predicted arrival gap** at t + 30 minutes exceeds a platform, local-hour and weekend-specific upper-tail threshold. It was calibrated on data before the notice period. No model was fitted to the test notices. The audit rechecks the calibration lookup against raw forecast values. It uses the current observation mask and never selects on availability of future gap labels.

For coverage, require at least one fresh receipt in each five-minute bin ending at t, t + 5 minutes, through t + 30 minutes. Freshness after the decision is used only to establish whether a label can be evaluated. A missing bin censors the entire interval for both rules. This does not imply uninterrupted availability within a bin. Training retained 115 of 234 origins. Gaps censored 117, and 2 lacked direction coverage. Testing retained 31 of 100 origins. The other 69 had incomplete receipt coverage.

The reference ranks by (positive training intervals + 1) / (eligible training intervals + 2). Counts were 21, 20, 4 and 8 in line order 1, 4, 7 and L. Both rules use that order to break ties. The reference always chose line 1. Gap risk chose L 25 times and each other line twice. L had only one positive test interval. Both methods matched once on the same origin, five matched the prior alone, none matched the risk alone, and neither matched in 25.

## Labels and two clocks

The bounded archive retains first-eligible, fresh, active, routed service notices. The collector excludes planned work and does not upgrade a previously observed stale, inactive or unrouted ID. The initial snapshot is left-censored. A message naming several lines can produce several positive line outcomes. A line scores once in (t, t + 30 minutes] using its earliest eligible receipt. Thus 10 positive test origins produced 11 positive line intervals on a grid of 124. Precision divides matched picks by 31. Recall divides matched line intervals by 11.

Lead here means timestamp minus decision time. Creation uses the published Mercury creation field for that first receipt. Missing or ambiguous creation metadata is left blank. In the test grid all 11 were known. Median lead to receipt was 582 seconds and median lead to creation was 394 seconds. Two notices were created before the decision, one 997 seconds earlier. Neither method selected those lines. Median receipt minus creation was 38 seconds. These clocks cannot measure warning time before physical incidents.

## Sensitivity to coverage and timing

The paired precision difference, gap risk minus reference, was −16.13 percentage points. A descriptive resampling range was −25.81 to −6.98 points. Each of 20,000 seeded draws resamples ten contiguous five-hour blocks with replacement and retains both rankings, all lines and the missing intervals in each block. Two blocks had no eligible observations. The prior is held fixed. This short, correlated 50-hour test provides no reliable population confidence interval.

With 69 censored slots, even the sign could change over the complete grid. Assigning every unknown paired difference its extreme values gives conservative limits of −74 to +64 percentage points. The conclusion applies only to the qualified sample.

## Reproduction

From the repository root, run the public checks using Python 3.11 or later.

```sh
python -m research.monitor.notice_eval
python -m unittest research.monitor.test_notice_eval -v
```

The [numeric panel](line-panel.csv) includes Unix origin time, zero-based line code, seven freshness bits (least significant first), current northbound and southbound counts, mean risk, and receipt and creation offsets in seconds. A blank receipt is censored. Zero means no recorded match in an evaluable interval. [Results](results.json) include checksums of the panel and script. No raw alert IDs, message text, trip data or station selectors are included.

The original derivation requires the private notice ledger export, the platform tensor, the 30-minute forecasts and the calibration tables. Run `python -m research.monitor.notice_eval --source /path/to/source --folder /new/output` with NumPy and those files in raw/ and graph/ as named in the script. The public verification recalculates the statistics from the derived panel. It cannot independently reconstruct the original archive.
