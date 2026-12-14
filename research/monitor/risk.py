"""Platform gap risk and time to first return below a fixed reference.

The event is a change in *feed estimates*. This is not a passenger wait or
incident resolution model. Thresholds and time-to-return curves use train only.
"""

from datetime import datetime
from zoneinfo import ZoneInfo
import numpy as np

ZONE = ZoneInfo("America/New_York")
STEP = 300
HORIZON = 6
LIMIT = 12
EDGES = np.array(
    [0.3, 0.4, 0.5, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9, 0.95, 1.0, 1.05, 1.1, 1.2, 1.3, 1.4, 1.6, 1.8, 2.0, 2.5]
)
BANDS = np.array([1.15, 1.5, 2.0])


def slot(ts):
    t = datetime.fromtimestamp(int(ts), ZONE)
    return t.hour + 24 * int(t.weekday() >= 5)


def pava(positives, totals):
    """Weighted isotonic bin estimates, pooling empty bins with their nearest fit."""
    if len(positives) != len(totals) or sum(totals) < 1:
        raise ValueError("Insufficient calibration")
    blocks = []
    for i, (p, n) in enumerate(zip(positives, totals)):
        if p < 0 or n < 0 or p > n:
            raise ValueError("Invalid counts")
        if n == 0:
            continue
        blocks.append([i, i, float(p), float(n)])
        while len(blocks) > 1 and blocks[-2][2] * blocks[-1][3] > blocks[-1][2] * blocks[-2][3]:
            a, b = blocks[-2:]
            blocks[-2:] = [[a[0], b[1], a[2] + b[2], a[3] + b[3]]]
    val = np.full(len(totals), np.nan)
    for start, end, p, n in blocks:
        val[start : end + 1] = p / n
    valid = np.flatnonzero(np.isfinite(val))
    return np.interp(np.arange(len(val)), valid, val[valid])


def thresholds(y, time):
    slots = np.array([slot(x) for x in time])
    if len(y) != len(time):
        raise ValueError("No aligned training times")
    bounds = []
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=RuntimeWarning)
        fallback = np.nanquantile(y, 0.90, axis=0)
        for j in range(48):
            group = y[slots == j]
            quantile = np.nanquantile(group, 0.90, axis=0)
            bounds.append(np.where(np.isfinite(group).sum(0) >= 64, quantile, fallback))
    # Exclude artificial tiny gaps from the upper-tail definition.
    bounds = np.maximum(60.0, np.stack(bounds))
    if not np.isfinite(bounds).all():
        raise ValueError("Empty training series")
    return bounds


def times(y, q):
    """Duration for a high reading, right-censored at the first absent observation."""
    high = np.isfinite(y) & (y > q)
    duration = np.zeros(y.shape, dtype=np.int16)
    resolved = np.zeros(y.shape, dtype=bool)
    active = high.copy()
    for lag in range(1, LIMIT + 1):
        active[-lag:] = False
        active[:-lag] &= np.isfinite(y[lag:])
        duration[active] = lag
        event = np.zeros_like(active)
        event[:-lag] = active[:-lag] & (y[lag:] <= q[:-lag])
        resolved[event] = True
        active[event] = False
    return high, duration, resolved


def km(events, followup):
    """Discrete Kaplan-Meier median truncated at twelve five-minute slots."""
    if len(events) != len(followup):
        raise ValueError("Mismatched observations")
    survival = 1.0
    for j in range(1, LIMIT + 1):
        at_risk = np.count_nonzero(followup >= j)
        if not at_risk:
            break
        failures = np.count_nonzero(events & (followup == j))
        survival *= 1 - failures / at_risk
        if survival <= 0.5:
            return j * 5
    return LIMIT * 5


def train_recovery(y, q):
    high, duration, events = times(y, q)
    bands = np.searchsorted(BANDS, y / q)
    overall = km(events[high], duration[high])
    predictions = np.zeros((y.shape[1], len(BANDS) + 1), dtype=np.int16)
    for j in range(len(BANDS) + 1):
        part = high & (bands == j)
        fallback = km(events[part], duration[part]) if part.sum() >= 100 else overall
        for i in range(y.shape[1]):
            at = part[:, i]
            predictions[i, j] = km(events[at, i], duration[at, i]) if at.sum() >= 40 else fallback
    return predictions, overall


def calibrate(ratio, labels):
    b = np.searchsorted(EDGES, ratio)
    counts = np.bincount(b, minlength=len(EDGES) + 1)
    positives = np.bincount(b, weights=labels, minlength=len(EDGES) + 1)
    return pava(positives, counts), counts, positives


def estimate_at(ts, current, prediction, table, curves, prob):
    q = table[slot(ts)]
    threshold = table[slot(ts + STEP * HORIZON)]
    activate = np.isfinite(current) & (current > q)
    lookup = curves[np.arange(len(current)), np.searchsorted(BANDS, current / q)]
    risk = np.where(np.isfinite(prediction), prob[np.searchsorted(EDGES, prediction / threshold)], np.nan)
    return threshold, risk, np.where(activate, lookup, np.nan), q


def stats(risk, y):
    result = []
    for group in range(10):
        use = np.minimum(9, (risk * 10).astype(int)) == group
        if not use.any():
            continue
        result.append(
            dict(bin_lower=group / 10, n=int(use.sum()), mean=float(risk[use].mean()), observed=float(y[use].mean()))
        )
    return dict(
        n=len(risk),
        positives=int(y.sum()),
        brier=float(np.mean((risk - y) ** 2)),
        mean_risk=float(risk.mean()),
        frequency=float(y.mean()),
        expected_calibration_error=sum(abs(x["mean"] - x["observed"]) * x["n"] for x in result) / len(risk),
        bins=result,
    )


def fit(data, cal, test):
    if not np.array_equal(data["node_id"], cal["node_id"]) or not np.array_equal(data["node_id"], test["node_id"]):
        raise ValueError("Node order changed")
    ts = data["ts"]
    x = data["spacing"]
    nt = int(np.searchsorted(ts, data["train_end"]))
    nv = int(np.searchsorted(ts, data["val_end"]))
    nc = int(np.searchsorted(ts, data["calibration_end"]))
    if not np.array_equal(cal["ts"], ts[nv:nc]) or not np.array_equal(test["ts"], ts[nc:]):
        raise ValueError("Cutoff mismatch")
    qtable = thresholds(x[:nt], ts[:nt])
    q = np.array([qtable[slot(t)] for t in ts])
    recover, prior = train_recovery(x[:nt], q[:nt])
    h = HORIZON
    fc = cal["prediction"][:-h]
    if fc.ndim == 3:
        fc = fc[:, :, 1]
    origin = x[nv : nc - h]
    target = x[nv + h : nc]
    threshold = q[nv + h : nc]
    mask = np.isfinite(fc) & np.isfinite(target) & np.isfinite(origin)
    lab = (target > threshold)[mask].astype(float)
    prob, pop, pos = calibrate((fc / threshold)[mask], lab)
    simple, _, _ = calibrate((origin / threshold)[mask], lab)
    pred = test["prediction"][:, :, 1]
    future = q[nc + h :]
    use = test["eligible"][:-h, :, 1]
    valid = np.isfinite(x[nc:-h]) & np.isfinite(x[nc + h :]) & np.isfinite(pred[:-h])
    if not np.array_equal(use, valid):
        raise ValueError("Test mask mismatch")
    event = (x[nc + h :] > future)[use].astype(float)
    est = [estimate_at(t, y, f, qtable, recover, prob) for t, y, f in zip(ts[nc:], x[nc:], pred)]
    thresh, risk, recovery, origin_q = map(np.stack, zip(*est))
    reference = simple[np.searchsorted(EDGES, (x[nc:-h] / future)[use])]
    conditional = stats(risk[:-h][use], event)
    high, time, resolved = times(x[nc:], q[nc:])
    ok = high & (resolved | (time == LIMIT))
    valid_time = time[ok] * 5
    rec = recovery[ok]
    time_stats = dict(
        high=int(high.sum()),
        scored=int(ok.sum()),
        excluded=int((high & ~ok).sum()),
        within_hour=int(resolved.sum()),
        model_mae_min=float(np.abs(rec - valid_time).mean()),
        simple_median_min=int(prior),
        simple_mae_min=float(np.abs(prior - valid_time).mean()),
    )
    summary = dict(
        schema="platform-tail-v1",
        train_seconds=nt * STEP,
        calibration_n=int(mask.sum()),
        event="30-minute predicted-arrival gap exceeds the train-only 90th percentile for the target platform and local hour, grouped by weekend status",
        graph=conditional,
        persistence=stats(reference, event),
        constant=stats(np.full(event.shape, lab.mean()), event),
        recovery=time_stats,
        calibration_counts=pop.tolist(),
        calibration_positives=pos.tolist(),
    )
    return (
        dict(threshold=qtable, recovery=recover, prob=prob, node_id=data["node_id"]),
        dict(risk=risk, recovery=recovery, threshold=thresh, origin_threshold=origin_q),
        summary,
    )


if __name__ == "__main__":
    import sys
    import json
    from pathlib import Path

    d = Path(sys.argv[1])
    data, cal, test = [
        dict(np.load(d / name, allow_pickle=False))
        for name in ("raw/graph.npz", "graph/cal.npz", "graph/predictions.npz")
    ]
    params, out, summary = fit(data, cal, test)
    np.savez_compressed(d / "graph/risk-model.npz", **params)
    np.savez_compressed(d / "graph/risk-values.npz", **out)
    (d / "graph/risk.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    print(summary["recovery"], [summary[x]["brier"] for x in ("graph", "persistence", "constant")])
