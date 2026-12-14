"""Post-hoc refits to distinguish fixed topology from learned within-group mixing.

These structural checks do not participate in production selection or replay.
"""

from __future__ import annotations
import argparse
from pathlib import Path
import json
import numpy as np
import torch
from .experiment import SEEDS, fit, load, predict, Forecaster, ensure
from .evaluate import errors, blocks, paired


def assign(supports, allowed, kind):
    sym, fwd, rev = supports
    if kind == "adaptive_only":
        return sym, torch.eye(len(fwd)), torch.eye(len(fwd))
    ensure(kind == "permuted_walks", "Unknown control")
    # Reassign the same coarse route/direction topology to other nodes of that group.
    indices = np.arange(len(fwd))
    rng = np.random.default_rng(811)
    for mask in np.unique(allowed, axis=0):
        indices[mask] = rng.permutation(indices[mask])
    ensure(allowed[np.arange(len(fwd)), indices].all(), "Cross-route permutation")
    return sym, fwd[indices][:, indices], rev[indices][:, indices]


def main():
    arg = argparse.ArgumentParser(description=__doc__)
    arg.add_argument("source", type=Path)
    arg.add_argument("output", type=Path)
    arg.add_argument("--device", default="cpu")
    args = arg.parse_args()
    torch.set_num_threads(6)
    data = load(args.source)
    work = args.output / "exploratory"
    work.mkdir(exist_ok=False)
    original = data.supports
    with np.load(args.output / "predictions.npz", allow_pickle=False) as arr:
        ensure(np.array_equal(arr["chosen"], ["graph_wavenet", "graph_wavenet"]), "Unexpected selected method")
        ensure(np.array_equal(data.eligible["test"], arr["eligible"]), "Score mask changed")
        full = arr["prediction"]
    p = data.start["test"]
    y = data.actual[p]
    frames = torch.as_tensor(data.x, device=args.device)
    out = dict(
        scope="Exploratory refits after the main analysis. No change to selection or forecasts.",
        permutation_seed=811,
        models={},
    )
    for kind in ("adaptive_only", "permuted_walks"):
        folder = work / kind
        folder.mkdir()
        data.supports = assign(original, data.allowed, kind)
        logs = fit(data, folder, args.device, names=("graph_wavenet",))
        preds = []
        for seed in SEEDS:
            model = Forecaster("graph_wavenet", data.x.shape[-1], data.supports, data.allowed)
            model.load_state_dict(
                torch.load(folder / f"graph_wavenet-{seed}.pt", map_location="cpu", weights_only=True)
            )
            preds.append(predict(model.to(args.device), frames, p, data.center))
        pooled = np.stack([np.mean(preds, axis=0), full])
        _, maes = errors(data, "test", pooled)
        metrics = dict(fits=logs, horizons_minutes={})
        for i, h in enumerate(("15", "30")):
            mask = data.eligible["test"][:, :, i]
            n = mask.reshape(14, -1).sum(1)
            daily = (
                np.where(mask, np.abs(pooled[:, :, :, i] - y[:, :, i]), 0.0)
                .reshape(2, 14, -1)
                .sum(-1, dtype=np.float64)
            )
            diff = paired(daily, n, blocks(), 1)[0]
            metrics["horizons_minutes"][h] = dict(
                n=int(n.sum()),
                mae=float(maes[0, i]),
                full_model_mae=float(maes[1, i]),
                delta_control_minus_full=diff.tolist(),
            )
        out["models"][kind] = metrics
    (args.output / "topology-check.json").write_text(json.dumps(out, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
