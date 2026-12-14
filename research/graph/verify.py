"""Verify released aggregate tables independently of training and the feature store.

Requires NumPy only. Pass --raw and --private to additionally compare each
held-out outcome, replayed point and interval against the private local inputs.
"""

from __future__ import annotations
import argparse
import csv
import hashlib
import json
from pathlib import Path
from collections import defaultdict
import math
import numpy as np

METHODS = (
    "persistence",
    "daily",
    "weekly",
    "blend",
    "historical",
    "temporal",
    "stgcn",
    "dcrnn",
    "wave_fixed",
    "graph_wavenet",
)
SPLITS = {"route": 4, "route_direction": 8, "hour_ny": 24, "date_utc": 14, "node_id": 214}


def check(good, reason):
    if not good:
        raise ValueError(reason)


def close(x, y):
    check(math.isclose(float(x), float(y), rel_tol=1e-7, abs_tol=1e-7), "Metric discrepancy")


def verify(folder):
    d = json.loads((folder / "graph-summary.json").read_bytes())
    csv_path = folder / "graph-slices.csv"
    check(d["slices_sha256"] == hashlib.sha256(csv_path.read_bytes()).hexdigest(), "CSV digest mismatch")
    with csv_path.open(encoding="utf8", newline="") as f:
        table = list(csv.DictReader(f))
    check(d["schema"] == "mta-graph-forecast-v1" and d["models"] == list(METHODS), "Unexpected release")
    check(len(table) == sum(SPLITS.values()) * 2 * len(METHODS), "Incomplete slice records")
    check(
        d["nodes"] == 214 and d["directed_edges"] == 208 and d["routes"] == ["1", "4", "7", "L"],
        "Changed scope",
    )
    groups = defaultdict(dict)
    masks = {}
    for row in table:
        h, method, kind, label = row["horizon_minutes"], row["model"], row["slice_type"], row["slice_value"]
        check(kind in SPLITS and method in METHODS and h in ("15", "30"), "Unexpected dimension")
        check(label not in groups[h, method, kind], "Duplicate slice")
        groups[h, method, kind][label] = row
        n, total, hit = int(row["n"]), int(row["expected"]), int(row["within_interval"])
        check(0 <= hit <= n <= total and total > 0, "Invalid coverage")
        check(masks.setdefault((h, kind, label), (n, total)) == (n, total), "Unmatched methods")
        close(n / total, row["coverage_fraction"])
        if n:
            close(hit / n, row["interval_coverage"])
            close(float(row["sum_absolute_error_s"]) / n, row["mae"])
            check(
                0 <= float(row["mean_width"]) <= 3600 and 0 <= float(row["mae"]) <= 3600, "Invalid width or MAE"
            )
    rng = np.random.default_rng(713)
    starts = rng.integers(0, 13, size=(4000, 7))
    picked = np.concatenate((starts, starts + 1), axis=1)
    for h in ("15", "30"):
        entry = d["horizons_minutes"][h]
        models = entry["models"]
        check(entry["expected"] == 214 * (14 * 288 - int(h) // 5), "Denominator drift")
        check(
            entry["chosen"] == min(METHODS, key=lambda m: models[m]["validation_mae"]),
            "Invalid model selection",
        )
        close(entry["n"] / entry["expected"], entry["coverage_fraction"])
        for method in METHODS:
            ms = models[method]
            check(
                0 <= ms["median_ae"] <= 3600 and ms["mae"] <= ms["rmse"] <= 3600, "Implausible error statistic"
            )
            for kind, size in SPLITS.items():
                records = groups[h, method, kind].values()
                check(
                    len(records) == size and sum(int(x["n"]) for x in records) == entry["n"],
                    "Incomplete partition",
                )
                check(sum(int(x["expected"]) for x in records) == entry["expected"], "Potential count differs")
                close(math.fsum(float(x["sum_absolute_error_s"]) for x in records) / entry["n"], ms["mae"])
                close(sum(int(x["within_interval"]) for x in records) / entry["n"], ms["interval_coverage"])
                close(
                    math.fsum(int(x["n"]) * float(x["mean_width"] or 0) for x in records) / entry["n"],
                    ms["mean_width"],
                )
            current = groups[h, method, "date_utc"]
            dates = sorted(current)
            ns = np.array([int(current[day]["n"]) for day in dates])
            for comparator in ("persistence", "temporal", "wave_fixed", "blend"):
                ref = groups[h, comparator, "date_utc"]
                losses = np.array(
                    [
                        float(current[day]["sum_absolute_error_s"]) - float(ref[day]["sum_absolute_error_s"])
                        for day in dates
                    ]
                )
                delta = losses[picked].sum(1) / ns[picked].sum(1)
                point, low, high = ms["delta_vs_" + comparator]
                close(point, losses.sum() / ns.sum())
                close(low, np.percentile(delta, 2.5))
                close(high, np.percentile(delta, 97.5))
    fits = folder / "graph-training.json"
    if fits.is_file():
        check(
            hashlib.sha256(fits.read_bytes()).hexdigest() == d["training_sha256"], "Training metadata changed"
        )
        data = json.loads(fits.read_bytes())
        check(data["fingerprint"] == d["source_fingerprint_sha256"], "Training fingerprint mismatch")
        check(
            [(r["model"], r["seed"]) for r in data["fits"]]
            == [(m, seed) for m in METHODS[5:] for seed in (42, 31415)],
            "Incorrect model runs",
        )
        for f in data["fits"]:
            means = np.mean(f["validation_mae_by_epoch"], axis=1)
            check(
                len(means) == 5 and np.isfinite(means).all() and np.argmin(means) + 1 == f["selected_epoch"],
                "Incorrect checkpoint selection",
            )
    exploratory = folder / "topology-check.json"
    if exploratory.is_file():
        checks = json.loads(exploratory.read_bytes())
        for model in ("adaptive_only", "permuted_walks"):
            for h, result in checks["models"][model]["horizons_minutes"].items():
                item = d["horizons_minutes"][h]
                check(item["n"] == result["n"], "Exploratory sample changed")
                close(item["models"]["graph_wavenet"]["mae"], result["full_model_mae"])
                close(result["mae"] - result["full_model_mae"], result["delta_control_minus_full"][0])
    return d


def verify_private(info, raw, local, weights):
    from .forecast import GapForecaster

    with np.load(raw, allow_pickle=False) as z:
        original = dict(z)
    check(
        hashlib.sha256(b"".join(v.tobytes() for v in original.values())).hexdigest()
        == info["source_fingerprint_sha256"],
        "Changed input",
    )
    y = original["spacing"]
    offset = len(y) - 14 * 288
    with np.load(local, allow_pickle=False) as values:
        out = dict(values)
    check(np.array_equal(out["ts"], original["ts"][offset:]), "Origin times changed")
    check(np.array_equal(out["node_id"], original["node_id"]), "Node order changed")
    check(np.array_equal(out["current"], y[offset:], equal_nan=True), "Current values differ")
    for index, horizon in enumerate(("15", "30")):
        step = int(horizon) // 5
        true = np.full_like(y[offset:], np.nan)
        true[:-step] = y[offset + step :]
        mask = np.isfinite(true) & np.isfinite(y[offset:])
        check(np.array_equal(out["eligible"][:, :, index], mask), "Different eligibility")
        check(np.array_equal(true, out["actual"][:, :, index], equal_nan=True), "Outcome timestamp error")
        row = info["horizons_minutes"][horizon]
        check(
            mask.sum() == row["n"] and out["chosen"][index] == row["chosen"], "Coverage or selection mismatch"
        )
        for i, method in enumerate(METHODS):
            estimate = out["all_predictions"][i, :, :, index]
            check(np.array_equal(np.isfinite(estimate), np.isfinite(y[offset:])), "Non-causal missing mask")
            if method == row["chosen"]:
                check(
                    np.array_equal(estimate, out["prediction"][:, :, index], equal_nan=True),
                    "Wrong winning model",
                )
                widths = (out["upper"][:, :, index] - out["lower"][:, :, index])[mask]
                inside = (out["lower"][:, :, index] <= true) & (out["upper"][:, :, index] >= true)
                close(widths.mean(dtype=np.float64), row["models"][method]["mean_width"])
                close(inside[mask].mean(), row["models"][method]["interval_coverage"])
            if method in ("persistence", "daily", "weekly", "blend"):
                lag = 2016 if method == "weekly" else 288
                earlier = y[offset - lag + step : len(y) - lag + step]
                base = np.where(np.isfinite(earlier), earlier, y[offset:])
                if method == "persistence":
                    base = y[offset:]
                if method == "blend":
                    base = (base + y[offset:]) / 2
                check(np.array_equal(base[mask], estimate[mask]), "Baseline mismatch")
            errors = np.abs(estimate[mask].astype(np.float64) - true[mask])
            ref = row["models"][method]
            close(errors.mean(), ref["mae"])
            close(np.median(errors), ref["median_ae"])
            close(np.sqrt(np.mean(errors**2)), ref["rmse"])
    if weights:
        model = GapForecaster(weights)
        check(np.array_equal(model.node_id, out["node_id"]), "Changed inference node IDs")
        maxima = {k: 0.0 for k in ("prediction", "lower", "upper", "daily", "current")}
        count = 0
        cache = {}
        for i, t in enumerate(out["ts"]):
            times = model.required_times(t)
            for stamp in times:
                if stamp not in cache:
                    j = (stamp - original["ts"][0]) // 300
                    cache[stamp] = dict(zip(model.node_id, y[j]))
            cache = {k: v for k, v in cache.items() if k >= times[0]}
            check(max(times) == t, "Future bin requested")
            pred = model.predict(t, cache)
            check(np.array_equal(pred["daily_available"], out["daily_available"][i]), "Daily mask discrepancy")
            for key in maxima:
                a, b = pred[key], out[key][i]
                check(np.array_equal(np.isnan(a), np.isnan(b)), "Missing-value discrepancy")
                v = np.abs(a - b)[np.isfinite(a)]
                if v.size:
                    maxima[key] = max(maxima[key], float(v.max()))
            count += int(np.isfinite(pred["prediction"]).sum())
        check(max(maxima.values()) <= 0.01, "NumPy forecasts drifted by over 0.01 s")
        print(json.dumps(dict(origins=len(out["ts"]), forecast_count=count, maximum_seconds=maxima)))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("--private", type=Path)
    p.add_argument("--raw", type=Path)
    p.add_argument("--weights", type=Path)
    args = p.parse_args()
    report = verify(args.folder)
    print("Passed aggregate and paired moving-block checks for 10 models and two horizons.", flush=True)
    if args.private and args.raw:
        verify_private(report, args.raw, args.private, args.weights)
        print("Passed held-out replay and accuracy checks.", flush=True)
    elif any((args.private, args.raw, args.weights)):
        p.error("Both --private and --raw are required for protected inputs.")


if __name__ == "__main__":
    main()
