"""Score frozen checkpoints and export aggregates. Keep the replay array private."""

from __future__ import annotations
import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import numpy as np
import torch
from .experiment import (
    AHEAD,
    BOUNDARIES,
    NEURAL,
    LABELS,
    PARTITIONS,
    SEEDS,
    Forecaster,
    ensure,
    fingerprint,
    load,
    predict,
)

DRAWS, BOOT_SEED = 4000, 713
DAY_STEPS = 288
LEVEL, MINIMUM = 0.90, 96


def qradius(errors, level=LEVEL):
    x = np.asarray(errors)
    n = x.size
    ensure(n > 0 and np.isfinite(x).all(), "Empty or invalid calibration")
    rank = min(n, math.ceil(level * (n + 1))) - 1
    return float(np.partition(x.ravel(), rank)[rank])


def calibrate(errors, eligible, bands):
    """Return one radius per six-hour band and platform. Input is calibration only."""
    fallback = qradius(errors[eligible])
    stats = np.empty((4, errors.shape[1]), dtype=np.float32)
    pooled = 0
    for band in range(4):
        valid = eligible & (bands == band)[:, None]
        common = qradius(errors[valid]) if valid.sum() >= MINIMUM else fallback
        for j in range(errors.shape[1]):
            available = errors[:, j][valid[:, j]]
            if len(available) >= MINIMUM:
                stats[band, j] = qradius(available)
            else:
                stats[band, j] = common
                pooled += 1
    return stats, pooled


def bounds(prediction, radius):
    return np.maximum(0, prediction - radius), np.minimum(3600, prediction + radius)


def blocks(days=14):
    """Counts of day appearances in each bootstrap draw."""
    ensure(days >= 2 and days % 2 == 0, "Need an even number of days")
    rng = np.random.default_rng(BOOT_SEED)
    starts = rng.integers(0, days - 1, (DRAWS, days // 2))
    found = np.zeros((DRAWS, days), np.int64)
    for off in (0, 1):
        np.add.at(found, (np.arange(DRAWS)[:, None], starts + off), 1)
    return found


def paired(day_errors, day_n, draws, base):
    """Signed errors are model MAE minus comparator MAE, in seconds."""
    diff = day_errors - day_errors[base : base + 1]
    observed = diff.sum(axis=1) / day_n.sum()
    replicate = (draws @ diff.T) / (draws @ day_n)[:, None]
    return np.vstack((observed, np.quantile(replicate, [0.025, 0.975], axis=0))).T


def pick(validation):
    return np.argmin(validation, axis=0)


def fit_predictions(data, work, device):
    t = np.concatenate([data.start[k] for k in PARTITIONS[1:]])
    x = torch.as_tensor(data.x, device=device)
    baselines = data.simple(t)
    individual = {}
    models = {}
    for name in NEURAL:
        preds = []
        for seed in SEEDS:
            model = Forecaster(name, data.x.shape[-1], data.supports, data.allowed)
            state = torch.load(work / f"{name}-{seed}.pt", map_location="cpu", weights_only=True)
            model.load_state_dict(state)
            pred = predict(model.to(device), x, t, data.center)
            ensure(np.isfinite(pred).all(), "Invalid neural prediction")
            preds.append(pred)
        individual[name] = np.stack(preds)
        models[name] = np.mean(individual[name], axis=0)
    combined = np.stack([(baselines | models)[label] for label in LABELS])
    combined = np.where(np.isfinite(data.y[t][None, :, :, None]), combined, np.nan)
    offsets = np.cumsum([len(data.start[k]) for k in PARTITIONS[1:]])[:-1]
    return (*np.split(combined, offsets, axis=1), individual)


def errors(data, part, forecasts):
    mask = data.eligible[part]
    delta = forecasts - data.actual[data.start[part]][None]
    ensure(np.isfinite(delta[:, mask]).all(), "A method omitted a common eligible outcome")
    mae = np.stack(
        [np.mean(np.abs(delta[:, :, :, i][:, mask[:, :, i]]), axis=1, dtype=np.float64) for i in range(2)], -1
    )
    return delta, mae


def slices(data, h, abs_loss, observed, low, high, mask):
    """Disjoint marginal tables. Every dimension must reconcile with the pooled MAE."""
    t = data.start["test"]
    a = data.arrays
    fields = [
        ("route", a["route"], 1),
        ("route_direction", np.char.add(np.char.add(a["route"], ":"), a["direction"]), 1),
        ("node_id", a["node_id"], 1),
        ("date_utc", (data.ts[t] // 86400).astype("datetime64[D]").astype(str), 0),
        ("hour_ny", (data.slots[t] % 48) // 2, 0),
    ]
    for label, unit, axis in fields:
        totals = np.zeros(len(LABELS))
        count = 0
        slots = np.zeros(len(LABELS))
        for value in np.unique(unit):
            ind = unit == value
            sel = (ind, slice(None)) if axis == 0 else (slice(None), ind)
            use = mask[sel]
            n = int(use.sum())
            possible = data.possible["test"][:, h]
            expected = int(possible[ind].sum() * data.n if axis == 0 else possible.sum() * ind.sum())
            count += n
            local = abs_loss[(slice(None),) + sel][:, use]
            sums = local.sum(axis=1, dtype=np.float64)
            below = low[(slice(None),) + sel][:, use]
            above = high[(slice(None),) + sel][:, use]
            truth = observed[sel][use]
            covered = ((below <= truth) & (truth <= above)).sum(axis=1)
            width = (above - below).sum(axis=1, dtype=np.float64)
            totals += sums
            slots += expected
            for m, name in enumerate(LABELS):
                yield dict(
                    slice_type=label,
                    slice_value=str(value),
                    horizon_minutes=int(AHEAD[h] * 5),
                    model=name,
                    n=n,
                    expected=expected,
                    coverage_fraction=n / expected if expected else None,
                    sum_absolute_error_s=float(sums[m]),
                    mae=float(sums[m] / n) if n else None,
                    within_interval=int(covered[m]),
                    interval_coverage=covered[m] / n if n else None,
                    mean_width=width[m] / n if n else None,
                )
        ensure(
            count == mask.sum() and np.all(slots == data.possible["test"][:, h].sum() * data.n),
            "Slice count mismatch",
        )
        ensure(
            np.allclose(totals, abs_loss[:, mask].sum(axis=1, dtype=np.float64), rtol=1e-12),
            "Slice loss mismatch",
        )


def iso(ts):
    return datetime.fromtimestamp(int(ts), timezone.utc).isoformat().replace("+00:00", "Z")


def evaluate(data, work, out, device):
    training = json.loads((work / "training.json").read_text())
    ensure(training["fingerprint"] == fingerprint(data.arrays), "Checkpoint source mismatch")
    ensure(
        [(r["model"], r["seed"]) for r in training["fits"]] == [(name, s) for name in NEURAL for s in SEEDS],
        "Incomplete fit schedule",
    )
    val, cal, test, individual = fit_predictions(data, work, device)
    _, va = errors(data, "validation", val)
    winners = pick(va)
    chosen = [LABELS[k] for k in winners]
    print("Validation selection", chosen, flush=True)
    cal_resid, _ = errors(data, "calibration", cal)
    t = data.start["test"]
    tx = data.ts[t]
    target = data.actual[t]
    resid, ma = errors(data, "test", test)
    seed_metrics = {name: errors(data, "test", p[:, -len(t) :])[1] for name, p in individual.items()}
    test_mask = data.eligible["test"]
    boot = blocks()
    report = dict(
        schema="mta-graph-forecast-v1",
        target="Future feed-predicted arrival spacing in seconds",
        observed_passages=False,
        models=list(LABELS),
        nodes=int(data.n),
        directed_edges=int(data.arrays["edge_index"].shape[1]),
        source_fingerprint_sha256=training["fingerprint"],
        routes=sorted(np.unique(data.arrays["route"]).tolist()),
        horizons_minutes={},
        periods={
            k: dict(start=iso(s), end_exclusive=iso(e))
            for k, s, e in zip(PARTITIONS, BOUNDARIES, BOUNDARIES[1:])
        },
        nominal_coverage=LEVEL,
        calibration_minimum=MINIMUM,
        bootstrap=dict(
            draws=DRAWS, seed=BOOT_SEED, block_days=2, unit="UTC origin day", interval=[0.025, 0.975]
        ),
        delta_format="MAE difference in seconds [point, p025, p975]. Negative favors this row.",
        selected_using="Lowest validation MAE per horizon, before calibration and testing.",
        experiment=dict(
            device=training["device"],
            numpy=training["numpy"],
            torch=training["torch"],
            epochs=training["epochs"],
            seeds=training["seeds"],
            batch=training["batch"],
            learning_rate=training["learning_rate"],
            hidden_channels=training["hidden_channels"],
        ),
    )
    replay = {k: data.arrays[k] for k in ("route", "station", "direction", "node_id", "edge_index")}
    replay.update(
        ts=tx,
        horizons=AHEAD * 5,
        models=np.array(LABELS),
        chosen=np.array(chosen),
        current=data.y[t],
        eligible=test_mask,
        actual=target,
        daily=test[LABELS.index("daily")],
        blend=test[LABELS.index("blend")],
        daily_available=np.isfinite(data.daily[t]),
        all_predictions=test,
    )
    for key in ("prediction", "lower", "upper"):
        replay[key] = np.empty_like(target)
    out.mkdir(parents=True, exist_ok=True)
    with (out / "graph-slices.csv").open("w", encoding="utf8", newline="") as stream:
        writer = None
        for j, h in enumerate(AHEAD):
            limit = data.possible["test"][:, j]
            mask = test_mask[:, :, j]
            n = int(mask.sum())
            expected = int(limit.sum()) * data.n
            val_n = int(data.eligible["validation"][:, :, j].sum())
            cal_n = int(data.eligible["calibration"][:, :, j].sum())
            d = dict(
                chosen=chosen[j],
                n=n,
                expected=expected,
                coverage_fraction=n / expected,
                validation_n=val_n,
                calibration_n=cal_n,
                daily_fallbacks=int((mask & ~replay["daily_available"][:, :, j]).sum()),
                models={},
            )
            abs_loss = np.abs(resid[:, :, :, j])
            day_n = mask.reshape(14, -1).sum(axis=1)
            ensure((day_n > 0).all(), "Empty test day")
            day_errors = (
                np.where(mask[None], abs_loss, 0.0).reshape(len(LABELS), 14, -1).sum(axis=2, dtype=np.float64)
            )
            comps = {
                m: paired(day_errors, day_n, boot, LABELS.index(m))
                for m in ("persistence", "temporal", "wave_fixed", "blend")
            }
            lo = np.empty_like(test[:, :, :, j])
            hi = np.empty_like(lo)
            for m, name in enumerate(LABELS):
                radii, pooled = calibrate(
                    np.abs(cal_resid[m, :, :, j]),
                    data.eligible["calibration"][:, :, j],
                    data.bands[data.start["calibration"]],
                )
                lo[m], hi[m] = bounds(test[m, :, :, j], radii[data.bands[t]])
                values = abs_loss[m][mask].astype(np.float64)
                covered = (lo[m] <= target[:, :, j]) & (target[:, :, j] <= hi[m])
                record = dict(
                    validation_mae=float(va[m, j]),
                    mae=float(ma[m, j]),
                    rmse=float(np.sqrt((values**2).mean())),
                    median_ae=float(np.median(values)),
                    interval_coverage=float(covered[mask].mean()),
                    mean_width=float((hi[m] - lo[m])[mask].mean(dtype=np.float64)),
                    pooled_calibration_cells=pooled,
                    **{"delta_vs_" + k: v[m].tolist() for k, v in comps.items()},
                )
                if name in seed_metrics:
                    record["test_mae_by_seed"] = seed_metrics[name][:, j].tolist()
                d["models"][name] = record
                print(
                    int(h * 5),
                    name,
                    round(record["validation_mae"], 3),
                    round(record["mae"], 3),
                    round(record["interval_coverage"], 3),
                    flush=True,
                )
            report["horizons_minutes"][str(h * 5)] = d
            replay["prediction"][:, :, j] = test[winners[j], :, :, j]
            replay["lower"][:, :, j] = lo[winners[j]]
            replay["upper"][:, :, j] = hi[winners[j]]
            for row in slices(data, j, abs_loss, target[:, :, j], lo, hi, mask):
                if writer is None:
                    writer = csv.DictWriter(stream, fieldnames=list(row), lineterminator="\n")
                    writer.writeheader()
                writer.writerow(row)
    report["slices_sha256"] = hashlib.sha256((out / "graph-slices.csv").read_bytes()).hexdigest()
    report["training_sha256"] = hashlib.sha256((work / "training.json").read_bytes()).hexdigest()
    (out / "graph-summary.json").write_text(json.dumps(report, allow_nan=False, indent=2) + "\n")
    # Private array only. Do not deploy or check into a source repository.
    np.savez(out / "predictions.npz", **replay)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("data", "work", "out"):
        p.add_argument(key, type=Path)
    p.add_argument("--device", choices=["cpu", "mps", "cuda"], default="cpu")
    args = p.parse_args()
    torch.set_num_threads(6)
    evaluate(load(args.data), args.work, args.out, args.device)


if __name__ == "__main__":
    main()
