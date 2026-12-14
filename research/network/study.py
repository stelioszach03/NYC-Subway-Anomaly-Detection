"""Four contiguous partitions. One method per route and horizon, chosen on validation only."""

from pathlib import Path
import hashlib
import json
import sys
import warnings
import numpy as np
from .clock import HORIZONS, METHODS, VERSION, slot, predict

DAY = 288
START = 1791158400
TIMES = np.arange(START, START + 70 * 86400, 300)
SLOTS = np.array([slot(t) for t in TIMES])
TRAIN, VAL, CAL, END = [x * DAY for x in (42, 49, 56, 70)]


def history(x):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        prior = np.nanmedian(x, axis=0)
        medians = np.stack([np.nanmedian(x[SLOTS[:TRAIN] == k], axis=0) for k in range(96)])
    return np.where(np.isfinite(medians), medians, prior)


def radius(errors):
    valid = errors[np.isfinite(errors)]
    if not len(valid):
        raise ValueError("Missing calibration")
    index = min(len(valid) - 1, int(np.ceil(0.9 * (len(valid) + 1))) - 1)
    return np.partition(valid, index)[index]


def fit(x, h, m):
    def window(lo, hi):
        current = x[lo : hi - h]
        y = x[lo + h : hi]
        median = m[SLOTS[lo + h : hi]]
        return current, median, y, np.isfinite(y) & np.isfinite(current)

    current, median, y, mask = window(TRAIN, VAL)
    validation = {k: float(np.abs(predict(current, median, j) - y)[mask].mean()) for j, k in enumerate(METHODS)}
    j = int(np.argmin(list(validation.values())))
    current, median, y, mask = window(VAL, CAL)
    err = np.where(mask, np.abs(predict(current, median, j) - y), np.nan)
    bands = SLOTS[VAL : CAL - h] % 48 // 12
    widths = []
    for b in range(4):
        group = err[bands == b]
        default = radius(group if np.isfinite(group).sum() >= 96 else err)
        widths.append([radius(c) if np.isfinite(c).sum() >= 96 else default for c in group.T])
    current, median, y, mask = window(CAL, END)
    p = predict(current, median, j)
    r = np.array(widths)[SLOTS[CAL : END - h] % 48 // 12]
    use = np.abs(p - y)[mask]
    summary = dict(
        method=METHODS[j],
        validation=validation,
        n=len(use),
        possible=mask.size,
        absolute_error=float(use.sum()),
        persistence_error=float(np.abs(current - y)[mask].sum()),
        median_error=float(np.abs(median - y)[mask].sum()),
        covered=int((use <= r[mask]).sum()),
        band_seconds=float((np.minimum(3600, p + r) - np.maximum(0, p - r))[mask].sum()),
    )
    return summary, np.full(x.shape[1], j), np.array(widths)


def run(source, output):
    rows = []
    models = []
    for path in sorted(Path(source).glob("*.npz")):
        with np.load(path, allow_pickle=False) as archive:
            x = archive["gaps"].astype(float)
            keys = archive["nodes"]
            if (
                not np.array_equal(archive["times"], TIMES)
                or x.shape != (END, len(keys))
                or (x > 3600).any()
                or (x < -1).any()
                or not all(k.startswith(path.stem + ":") for k in keys)
                or np.any((x[:TRAIN] >= 0).mean(0) < 0.70)
            ):
                raise ValueError("Invalid archive")
        x[x < 0] = np.nan
        hist = history(x[:TRAIN])
        metrics, choices, radii = zip(*[fit(x, h // 5, hist) for h in HORIZONS])
        models.append((keys, hist, np.stack(choices, -1), np.stack(radii, -1)))
        rows.append(
            dict(
                line=path.stem,
                nodes=len(keys),
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                horizons=dict(zip(HORIZONS, metrics)),
            )
        )
    nodes, m, c, r = zip(*models)
    summary = {}
    for h in HORIZONS:
        sums = {
            k: sum(row["horizons"][h][k] for row in rows)
            for k in ("absolute_error", "persistence_error", "median_error", "n", "possible", "covered", "band_seconds")
        }
        n = sums["n"]
        summary[h] = dict(
            **sums,
            mae=sums["absolute_error"] / n,
            persistence=sums["persistence_error"] / n,
            median=sums["median_error"] / n,
            coverage=sums["covered"] / n,
            band=sums["band_seconds"] / n,
        )
    root = Path(output)
    root.mkdir(exist_ok=True, parents=True)
    data = dict(version=VERSION, nodes=sum(map(len, nodes)), summary=summary, lines=rows)
    (root / "results.json").write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    np.savez_compressed(
        root / "clock.npz",
        nodes=np.concatenate(nodes),
        history=np.concatenate(m, axis=1),
        choices=np.concatenate(c),
        radius=np.concatenate(r, axis=1),
        start=TIMES[-1] + 300,
    )
    print(summary)


if __name__ == "__main__":
    run(*sys.argv[1:])
