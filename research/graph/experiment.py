"""Offline paired experiment. Use a fresh local workspace for private checkpoints."""

from __future__ import annotations
import argparse
import hashlib
import json
import random
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import numpy as np
import torch
from .models import HISTORY, NEURAL, Forecaster, operators

SEEDS = (42, 31415)
BATCH, EPOCHS, LR, SCALE = 96, 5, 0.004, 300.0
AHEAD = np.array([3, 6], dtype=np.int64)
LABELS = ("persistence", "daily", "weekly", "blend", "historical") + NEURAL
BOUNDARIES = (1791158400, 1794787200, 1795392000, 1795996800, 1797206400)
PARTITIONS = ("train", "validation", "calibration", "test")
ZONE = ZoneInfo("America/New_York")


def ensure(ok, msg):
    if not ok:
        raise ValueError(msg)


def fingerprint(a):
    h = hashlib.sha256()
    for v in a.values():
        h.update(v.tobytes())
    return h.hexdigest()


def lead(y, step):
    """At origin t, use the row at t+step. Leave the nonoverlapping tail missing."""
    out = np.full(y.shape, np.nan, np.float32)
    if step < 0:
        out[-step:] = y[:step]
    elif step > 0:
        out[:-step] = y[step:]
    else:
        out[:] = y
    return out


def local_clock(ts):
    local = [datetime.fromtimestamp(int(t), ZONE) for t in ts]
    minute = np.array([x.hour * 60 + x.minute for x in local])
    dow = np.array([x.weekday() for x in local])
    angle = minute * (2 * np.pi / 1440)
    week = (dow + minute / 1440) * (2 * np.pi / 7)
    periodic = np.stack([np.sin(angle), np.cos(angle), np.sin(week), np.cos(week)], -1)
    return periodic.astype(np.float32), minute // 360, minute // 30 + (dow >= 5) * 48


def validate(a):
    ts = a["ts"]
    ensure(np.array_equal(ts, np.arange(BOUNDARIES[0], BOUNDARIES[-1], 300)), "Incomplete grid")
    ensure(
        tuple(a[k].item() for k in ("train_end", "val_end", "calibration_end")) == BOUNDARIES[1:4],
        "Incorrect split",
    )
    n = len(a["node_id"])
    ensure(
        n == len(np.unique(a["node_id"])) and all(len(a[k]) == n for k in ("route", "station", "direction")),
        "Bad node metadata",
    )
    ensure(
        all(
            k == f"{r}:{s}" and s.endswith(d)
            for k, r, s, d in zip(a["node_id"], a["route"], a["station"], a["direction"])
        ),
        "Node key mismatch",
    )
    mask, y = a["mask"], a["spacing"]
    ensure(mask.dtype == np.bool_ and y.shape == mask.shape == (len(ts), n), "Bad observation schema")
    ensure(np.isfinite(y[mask]).all() and (0 <= y[mask]).all() and (y[mask] <= 3600).all(), "Invalid gap")
    ensure((mask[ts < BOUNDARIES[1]].mean(0) >= 0.70).all(), "Low training coverage")
    route, direction = a["route"], a["direction"]
    allowed = (route[:, None] == route) & (direction[:, None] == direction)
    edges = a["edge_index"]
    ensure(
        edges.ndim == 2
        and edges.shape[0] == 2
        and edges.shape[1] > 0
        and np.issubdtype(edges.dtype, np.integer)
        and edges.min() >= 0
        and edges.max() < n,
        "Bad edges",
    )
    ensure(allowed[tuple(edges)].all() and (edges[0] != edges[1]).all(), "Unrelated nodes connected")
    ensure(np.unique(edges, axis=1).shape == edges.shape, "Repeated directed edge")
    weights = a.get("edge_weight", np.ones(edges.shape[1], np.float32))
    ensure(
        len(weights) == edges.shape[1] and np.isfinite(weights).all() and (weights > 0).all(),
        "Invalid edge weight",
    )
    return operators(n, edges, weights), allowed


class Data:
    def __init__(self, arrays):
        self.arrays = arrays
        self.supports, self.allowed = validate(arrays)
        self.ts = arrays["ts"]
        self.y = np.where(arrays["mask"], arrays["spacing"], np.nan).astype(np.float32)
        self.n = self.y.shape[1]
        self.bounds = np.searchsorted(self.ts, BOUNDARIES)
        end = self.bounds[1]
        self.center = np.nanmedian(self.y[:end], axis=0)
        periodic, self.bands, self.slots = local_clock(self.ts)
        self.actual = np.stack([lead(self.y, h) for h in AHEAD], -1)
        self.daily = np.stack([lead(self.y, h - 288) for h in AHEAD], -1)

        # Input construction never consults a future label or its availability.
        def normalized(y):
            return np.nan_to_num((y - self.center) / SCALE, nan=0.0)

        self.x = np.empty((*self.y.shape, 11), dtype=np.float32)
        for j, source in enumerate((self.y, self.daily[:, :, 0], self.daily[:, :, 1])):
            self.x[:, :, 2 * j] = normalized(source)
            self.x[:, :, 2 * j + 1] = np.isfinite(source)
        self.x[:, :, 6:10] = periodic[:, None, :]
        self.x[:, :, 10] = self.center / SCALE
        self.start = {}
        self.eligible = {}
        self.possible = {}
        for name, lo, hi in zip(PARTITIONS, self.bounds, self.bounds[1:]):
            grid = np.arange(max(HISTORY - 1, lo), hi, dtype=np.int64)
            self.start[name] = grid
            inside = grid[:, None] + AHEAD < hi
            self.possible[name] = inside
            self.eligible[name] = (
                np.isfinite(self.y[grid, :, None]) & np.isfinite(self.actual[grid]) & inside[:, None, :]
            )

    def historical(self, grid):
        import warnings

        a = self.y[: self.bounds[1]]
        medians = np.empty((96, self.n), np.float32)
        for k in range(96):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                values = np.nanmedian(a[self.slots[: len(a)] == k], axis=0)
            medians[k] = np.where(np.isfinite(values), values, self.center)
        # Known target clock, including the target weekday/weekend marker.
        _, _, slots = local_clock((self.ts[grid, None] + 300 * AHEAD).ravel())
        return medians[slots.reshape(-1, 2)].transpose(0, 2, 1)

    def simple(self, grid):
        base = np.broadcast_to(self.y[grid, :, None], (len(grid), self.n, len(AHEAD)))
        daily = np.where(np.isfinite(self.daily[grid]), self.daily[grid], base)
        idx = grid[:, None] + AHEAD - 7 * 288
        available = self.y[np.maximum(0, idx)]
        weekly = np.where(idx[:, :, None] >= 0, available, np.nan).transpose(0, 2, 1)
        return dict(
            persistence=base,
            daily=daily,
            weekly=np.where(np.isfinite(weekly), weekly, base),
            blend=(base + daily) / 2,
            historical=self.historical(grid),
        )


def setup(seed):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


def predict(model, x, t, center, batch=BATCH):
    model.eval()
    with torch.no_grad():
        values = []
        for i in range(0, len(t), batch):
            selection = t[i : i + batch, None] - np.arange(HISTORY - 1, -1, -1)
            inp = x[torch.as_tensor(selection, device=x.device)]
            values.append(model(inp).cpu().numpy())
        return np.clip(np.concatenate(values) * SCALE + center[None, :, None], 0, 3600)


def fit(data, output, device, names=NEURAL):
    x = torch.as_tensor(data.x, device=device)
    eligible = data.eligible["train"]
    t = data.start["train"]
    target = np.nan_to_num((data.actual[t] - data.center[None, :, None]) / SCALE, nan=0.0)
    # Explicit zeros also remove any label beyond the training cutoff from the loss graph.
    y = torch.as_tensor(np.where(eligible, target, 0.0), device=device)
    w = torch.as_tensor(eligible.astype(np.float32), device=device)
    val = data.start["validation"]
    train_ids = np.flatnonzero(eligible.any(axis=(1, 2)))
    records = []
    for name in names:
        for seed in SEEDS:
            setup(seed)
            model = Forecaster(name, data.x.shape[-1], data.supports, data.allowed).to(device)
            opt = torch.optim.AdamW(model.parameters(), lr=LR, weight_decay=0.01)
            rng = np.random.default_rng(seed)
            log = dict(
                model=name,
                seed=seed,
                parameters=sum(v.numel() for v in model.parameters()),
                validation_mae_by_epoch=[],
            )
            loss_best = np.inf
            for epoch in range(1, EPOCHS + 1):
                start = time.monotonic()
                model.train()
                perm = rng.permutation(train_ids)
                for j in range(0, len(perm), BATCH):
                    b = perm[j : j + BATCH]
                    idx = torch.as_tensor(b, device=device)
                    frames = torch.as_tensor(t[b, None] - np.arange(HISTORY - 1, -1, -1), device=device)
                    opt.zero_grad(set_to_none=True)
                    pred = model(x[frames])
                    weight = w[idx]
                    loss = ((pred - y[idx]).abs() * weight).sum() / weight.sum()
                    loss.backward()
                    torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=5.0)
                    opt.step()
                out = predict(model, x, val, data.center)
                mae = [
                    float(
                        np.mean(
                            np.abs(out[:, :, i] - data.actual[val, :, i])[data.eligible["validation"][:, :, i]],
                            dtype=np.float64,
                        )
                    )
                    for i in range(2)
                ]
                ensure(np.isfinite(mae).all(), "Nonfinite validation loss")
                log["validation_mae_by_epoch"].append(mae)
                if np.mean(mae) < loss_best:
                    loss_best = np.mean(mae)
                    log["selected_epoch"] = epoch
                    torch.save(
                        {k: v.detach().cpu() for k, v in model.state_dict().items()},
                        output / f"{name}-{seed}.pt",
                    )
                print(
                    name,
                    seed,
                    epoch,
                    round(time.monotonic() - start, 2),
                    "s",
                    *[round(m, 4) for m in mae],
                    flush=True,
                )
            records.append(log)
    return records


def load(path):
    with np.load(path, allow_pickle=False) as z:
        arrays = dict(z)
    return Data(arrays)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("work", type=Path)
    p.add_argument("--device", choices=["cpu", "mps", "cuda"], default="cpu")
    args = p.parse_args()
    torch.set_num_threads(6)
    data = load(args.data)
    args.work.mkdir(exist_ok=False, parents=True)
    config = dict(
        fingerprint=fingerprint(data.arrays),
        device=args.device,
        torch=torch.__version__,
        numpy=np.__version__,
        seeds=list(SEEDS),
        batch=BATCH,
        epochs=EPOCHS,
        hidden_channels=12,
        learning_rate=LR,
    )
    print(config, flush=True)
    config["fits"] = fit(data, args.work, args.device)
    (args.work / "training.json").write_text(json.dumps(config, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
