"""Freeze both trained checkpoints and calibration radii for NumPy inference."""

from __future__ import annotations
import argparse
import json
import hashlib
from pathlib import Path
import shutil
import numpy as np
import torch
from .experiment import SEEDS, AHEAD, BOUNDARIES, ensure, fingerprint, load, predict
from .evaluate import calibrate
from .models import Forecaster


def export(input_file, output, device):
    data = load(input_file)
    root = output / "checkpoints"
    report = json.loads((output / "graph-summary.json").read_text())
    ensure(
        all(h["chosen"] == "graph_wavenet" for h in report["horizons_minutes"].values()),
        "Selected model changed",
    )
    ensure(report["source_fingerprint_sha256"] == fingerprint(data.arrays), "Source changed")
    state = {k: data.arrays[k] for k in ("node_id", "route", "station", "direction", "edge_index")}
    state.update(
        schema=np.array("mta-spacing-wave-v1"),
        center=data.center,
        horizons=AHEAD * 5,
        train_end=np.int64(BOUNDARIES[1]),
        calibration_end=np.int64(BOUNDARIES[3]),
    )
    grid = data.start["calibration"]
    frames = torch.as_tensor(data.x, device=device)
    predictions = []
    for j, seed in enumerate(SEEDS):
        net = Forecaster("graph_wavenet", data.x.shape[-1], data.supports, data.allowed)
        params = torch.load(root / f"graph_wavenet-{seed}.pt", map_location="cpu", weights_only=True)
        net.load_state_dict(params)
        net.to(device)
        predictions.append(predict(net, frames, grid, data.center))
        prefix = f"seed{j}."
        with torch.no_grad():
            state[prefix + "adaptive"] = net.block.learned().cpu().numpy()
        for k, v in params.items():
            if k not in ("block.left", "block.right", "block.allowed"):
                state[prefix + k] = v.cpu().numpy()
    prediction = np.mean(np.stack(predictions), axis=0)
    prediction[~np.isfinite(data.y[grid])] = np.nan
    np.savez(
        output / "cal.npz", ts=data.ts[grid], node_id=data.arrays["node_id"], prediction=prediction[:, :, 1]
    )
    radius = []
    for i in range(len(AHEAD)):
        errors = np.abs(prediction[:, :, i] - data.actual[grid, :, i])
        values, _ = calibrate(errors, data.eligible["calibration"][:, :, i], data.bands[grid])
        radius.append(values)
    state["radius"] = np.stack(radius, -1)
    target = output / "export"
    target.mkdir(exist_ok=True, parents=True)
    np.savez_compressed(target / "graph-weights.npz", **state)
    print(
        "Exported calibrated spacing model",
        hashlib.sha256((target / "graph-weights.npz").read_bytes()).hexdigest(),
    )
    runtime = Path(__file__).with_name("forecast.py")
    if runtime.exists():
        shutil.copyfile(runtime, target / "forecast.py")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--device", choices=["cpu", "mps", "cuda"], default="cpu")
    args = p.parse_args()
    export(args.input, args.output, args.device)
