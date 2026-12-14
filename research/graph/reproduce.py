"""CPU replay from published derived snapshots and the frozen graph weights.

Only NumPy, timezone data, and the Python standard library are required. No
neural training, primary feeds, network, or accelerator are involved. Scratch outputs
are written only to a new caller-supplied directory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import shutil
from datetime import datetime
import numpy as np

from .inputs import validate_inputs, check
from .forecast import GapForecaster, _ZONE, _clock
from .verify import verify
from ..monitor import risk

GRAPH_SHA = "0425d258d3a985b249a756f07fd292f9f4bfd9a9a62136c616a6a13426a3b822"
RISK_SHA = "b0d00d1893bd9a9143c9cc65d355e247b7893b2ac44a1dd70eaf79ce4cefe422"
STEPS = np.array([3, 6])
TOLERANCE = 0.01


def point_inputs(y, ts, center):
    """Known history, matching daily lags and deterministic calendar features."""
    x = np.empty((*y.shape, 11), np.float32)
    for j, lag in enumerate((0, 285, 282)):
        source = np.full_like(y, np.nan)
        source[lag:] = y[: len(y) - lag]
        x[:, :, j * 2] = np.nan_to_num((source - center) / 300.0, nan=0.0)
        x[:, :, j * 2 + 1] = np.isfinite(source)
    x[:, :, 6:10] = np.array([_clock(t) for t in ts], np.float32)[:, None, :]
    x[:, :, 10] = center / 300.0
    return x


def outcomes(y, start, stop):
    """Use only targets which have matured before this split's exclusive cutoff."""
    truth = np.full((stop - start, y.shape[1], 2), np.nan, np.float32)
    for j, step in enumerate(STEPS):
        truth[:-step, :, j] = y[start + step : stop]
    return truth


def calibration_check(data, forecaster, estimates, start, stop, slots):
    truth = outcomes(data["spacing"], start, stop)
    err = np.abs(estimates - truth)
    disagreements = []
    for k in range(4):
        e = err[slots == k]
        for node in range(e.shape[1]):
            for h in (0, 1):
                residuals = e[:, node, h]
                residuals = residuals[np.isfinite(residuals)]
                check(len(residuals) >= 96, "Unexpected pooled calibration case")
                rank = math.ceil(0.9 * (len(residuals) + 1)) - 1
                radius = np.sort(residuals)[rank]
                disagreements.append(abs(float(radius) - float(forecaster.radius[k, node, h])))
    check(max(disagreements) <= TOLERANCE, "Frozen calibration drift")
    return max(disagreements)


def predict(data, model):
    y, ts = data["spacing"], data["ts"]
    train, val, cal = np.searchsorted(ts, [data[k] for k in ("train_end", "val_end", "calibration_end")])
    check(np.array_equal(model.center, np.nanmedian(y[:train], axis=0)), "Wrong training medians")
    check(
        np.array_equal(data["node_id"], model.node_id) and np.array_equal(data["edge_index"], model.edge_index),
        "Unmatched graph",
    )
    route, direction = data["route"], data["direction"]
    allowed = (route[:, None] == route) & (direction[:, None] == direction)
    edges = data["edge_index"]
    graph = np.zeros((len(route), len(route)), np.float32)
    graph[tuple(edges)] = 1
    for params in model._seeds:
        learned = params["adaptive"]
        check(
            np.all(learned[~allowed] == 0) and np.allclose(learned.sum(-1), 1, atol=1e-5),
            "Adaptive support differs from allowed route and direction groups",
        )
        for key, source in (("out_walk", graph), ("in_walk", graph.T)):
            expected = source / np.maximum(1, source.sum(1, keepdims=True))
            check(np.array_equal(params["block." + key], expected), "Unexpected fixed graph operator")
    features = point_inputs(y, ts, model.center)
    bands = np.array([datetime.fromtimestamp(int(t), _ZONE).hour // 6 for t in ts])
    out = np.empty((len(ts) - val, y.shape[1], 2), np.float32)
    for i in range(val, len(ts), 16):
        end = min(i + 16, len(ts))
        times = np.arange(i, end)[:, None] - np.arange(7, -1, -1)
        out[i - val : end - val] = model._ensemble(features[times])
    out[~np.isfinite(y[val:])] = np.nan
    fitted = out[: cal - val]
    max_diff = calibration_check(data, model, fitted, val, cal, bands[val:cal])
    calibration = dict(ts=ts[val:cal], node_id=data["node_id"], prediction=fitted[:, :, 1])
    current = y[cal:]
    future = outcomes(y, cal, len(y))
    valid = np.isfinite(future) & np.isfinite(current[:, :, None])
    prediction = out[cal - val :]
    radius = model.radius[bands[cal:]]
    prev = y[np.arange(cal, len(ts))[:, None] + STEPS - 288].transpose(0, 2, 1)
    daily = np.where(np.isfinite(prev), prev, current[:, :, None])
    daily[~np.isfinite(current)] = np.nan
    test = {k: data[k] for k in ("node_id", "route", "station", "direction", "edge_index")}
    test.update(
        ts=ts[cal:],
        horizons=STEPS * 5,
        models=np.array(["graph_wavenet"]),
        chosen=np.array(["graph_wavenet", "graph_wavenet"]),
        prediction=prediction,
        all_predictions=prediction[None],
        current=current,
        actual=future,
        eligible=valid,
        daily=daily,
        daily_available=np.isfinite(prev),
        blend=(daily + current[:, :, None]) / 2,
        lower=np.maximum(0, prediction - radius),
        upper=np.minimum(3600, prediction + radius),
    )
    return calibration, test, max_diff


def validate_points(report, test):
    horizons = {}
    for j, label in enumerate(("15", "30")):
        reference = report["horizons_minutes"][label]
        target = reference["models"]["graph_wavenet"]
        mask = test["eligible"][:, :, j]
        truth = test["actual"][:, :, j][mask]
        pred = test["prediction"][:, :, j][mask]
        low = test["lower"][:, :, j][mask]
        high = test["upper"][:, :, j][mask]
        residuals = pred.astype(np.float64) - truth
        metrics = {
            "mae": float(np.abs(residuals).mean()),
            "rmse": float(np.sqrt((residuals**2).mean())),
            "median_ae": float(np.median(np.abs(residuals))),
            "interval_coverage": float(((low <= truth) & (truth <= high)).mean()),
            "mean_width": float((high - low).mean(dtype=np.float64)),
        }
        check(
            int(mask.sum()) == reference["n"] and reference["chosen"] == "graph_wavenet",
            "Different scored subset",
        )
        for k, v in metrics.items():
            tolerance = 1e-4 if k == "interval_coverage" else TOLERANCE
            check(abs(v - target[k]) <= tolerance, "Frozen scoring drift in " + k)
        horizons[label] = dict(n=len(truth), **metrics)
    return horizons


def reconstruct(folder, work=None):
    report = verify(folder)
    data = validate_inputs(folder / "inputs/graph.npz", folder / "inputs/links.json")
    weights = folder / "model/graph-weights.npz"
    risk_weights = folder / "model/risk-model.npz"
    for file, sha in [(weights, GRAPH_SHA), (risk_weights, RISK_SHA)]:
        check(hashlib.sha256(file.read_bytes()).hexdigest() == sha, "Model file digest drift")
    model = GapForecaster(weights)
    calibration, test, drift = predict(data, model)
    horizons = validate_points(report, test)
    params, values, risk_stats = risk.fit(data, calibration, test)
    with np.load(risk_weights, allow_pickle=False) as raw:
        deployed = dict(raw)
    check(set(deployed) == set(params), "Unexpected risk model keys")
    for k in ("threshold", "recovery", "node_id"):
        check(np.array_equal(params[k], deployed[k]), "Different risk parameter " + k)
    probability_change = float(np.max(np.abs(deployed["prob"] - params["prob"])))
    check(probability_change <= 1e-3, "Risk calibration drift exceeded 0.001")
    # A score on a bin boundary may move after a floating-point backend change.
    frozen_risk = []
    for stamp, current, yhat in zip(test["ts"], test["current"], test["prediction"][:, :, 1]):
        _, values_t, _, _ = risk.estimate_at(
            stamp, current, yhat, deployed["threshold"], deployed["recovery"], deployed["prob"]
        )
        frozen_risk.append(values_t)
    use = test["eligible"][:, :, 1]
    event = (test["actual"][:, :, 1] > values["threshold"])[use].astype(float)
    brier = float(np.mean((np.array(frozen_risk)[use] - event) ** 2))
    expected = json.loads((folder / "risk.json").read_bytes())
    check(
        expected["calibration_n"]
        == risk_stats["calibration_n"]
        == report["horizons_minutes"]["30"]["calibration_n"],
        "Risk calibration mask mismatch",
    )
    for method in ("graph", "persistence", "constant"):
        for key in ("n", "positives"):
            check(risk_stats[method][key] == expected[method][key], "Changed held-out counts")
        for key in ("brier", "mean_risk", "frequency"):
            check(
                abs(risk_stats[method][key] - expected[method][key]) < 1e-5,
                "Unexpected probability metric drift",
            )
    check(abs(brier - expected["graph"]["brier"]) < 1e-5, "Frozen risk score mismatch")
    check(
        all(abs(value - expected["recovery"][key]) < 1e-6 for key, value in risk_stats["recovery"].items()),
        "Recovery estimate drift",
    )
    summary = dict(
        horizons_minutes=horizons,
        maximum_radius_difference_s=drift,
        maximum_risk_refit_probability_difference=probability_change,
        risk_refit_brier=risk_stats["graph"]["brier"],
        risk_frozen_brier=brier,
        risk_n=int(use.sum()),
        risk_positives=int(event.sum()),
        recovery=risk_stats["recovery"],
    )
    if work is not None:
        work.mkdir(parents=True, exist_ok=False)
        (work / "raw").mkdir()
        out = work / "graph"
        out.mkdir()
        shutil.copyfile(folder / "inputs/graph.npz", work / "raw/graph.npz")
        shutil.copyfile(folder / "graph-summary.json", out / "graph-summary.json")
        shutil.copyfile(folder / "graph-slices.csv", out / "graph-slices.csv")
        np.savez(out / "cal.npz", **calibration)
        np.savez(out / "predictions.npz", **test)
        np.savez_compressed(out / "risk-model.npz", **params)
        np.savez_compressed(out / "risk-values.npz", **values)
        (out / "risk.json").write_text(json.dumps(risk_stats, indent=2, allow_nan=False) + "\n")
        (work / "cpu-check.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Released artifacts/platform-study directory")
    parser.add_argument("--out", type=Path, help="New scratch folder for local arrays and risk parameters")
    args = parser.parse_args()
    print(json.dumps(reconstruct(args.folder, args.out), indent=2, allow_nan=False))
