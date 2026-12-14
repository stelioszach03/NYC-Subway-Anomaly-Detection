"""Post-hoc transfer check: calibrated platform-gap risk versus first notice receipt.

The published line panel is numeric. Verification requires only the standard library.
"""

from __future__ import annotations
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
import argparse
import csv
import hashlib
import json
import math
import random

START, SPLIT, STOP = 1796605200, 1797026400, 1797206400
STEP, BIN = 1800, 300
LINES = ("1", "4", "7", "L")
FULL = 127
DRAWS, SEED = 20000, 20261213
ROOT = Path(__file__).resolve().parents[2]
FIELDS = (
    "origin_utc_s line_code freshness_bits north_count south_count mean_risk receipt_offset_s creation_offset_s".split()
)


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def labels(ledger):
    check(ledger["first"] <= START and ledger["last"] >= STOP, "Incomplete source span")
    seen, fresh = set(), set()
    for t, polls, n in ledger["bins"]:
        check(t % BIN == 0 and t not in seen and 0 <= n <= polls, "Invalid receipt bin")
        seen.add(t)
        if n:
            fresh.add(t)
    events = defaultdict(list)
    for at, created, _, routes, _stations in ledger["events"]:
        if not START < at <= STOP:
            continue
        check((at + BIN - 1) // BIN * BIN in fresh, "Receipt missing fresh source")
        if created is not None:
            check(type(created) is int and 0 < created <= at, "Creation timestamp after receipt")
        origin = (at - 1) // STEP * STEP
        for line in set(routes).intersection(LINES):
            events[origin, line].append((at, created))
    summary = {}
    for key, values in events.items():
        first = min(x[0] for x in values)
        clocks = {c for t, c in values if t == first}
        created = next(iter(clocks)) if len(clocks) == 1 else None
        summary[key] = (first - key[0], None if created is None else created - key[0])
    return fresh, summary


def coverage(t, fresh):
    return sum(1 << i for i in range(7) if t + i * BIN in fresh)


def line_scores(routes, directions, values, current):
    result = []
    for line in LINES:
        indices = [i for i, r in enumerate(routes) if r == line and current[i]]
        check(all(math.isfinite(values[i]) and 0 <= values[i] <= 1 for i in indices), "Invalid current risk")
        north = sum(1 for i in indices if directions[i] == "N")
        south = sum(1 for i in indices if directions[i] == "S")
        check(north + south == len(indices), "Unexpected direction")
        score = math.fsum(values[i] for i in indices) / len(indices) if indices else None
        result.append((north, south, score))
    return result


def export(source, path):
    import numpy as np
    from research.monitor.risk import EDGES, slot

    ledger = json.loads((source / "raw/notices.json").read_text())
    fresh, events = labels(ledger)
    with np.load(source / "raw/graph.npz", allow_pickle=False) as data:
        ts = data["ts"]
        valid = data["mask"]
        ids = data["node_id"]
        routes, directions = data["route"], data["direction"]
        cutoff = int(data["calibration_end"])
    with np.load(source / "graph/predictions.npz", allow_pickle=False) as pred:
        lookup = pred["ts"]
        check(np.array_equal(ids, pred["node_id"]) and list(pred["horizons"]) == [15, 30], "Prediction keys changed")
        check(np.array_equal(ts[ts >= cutoff], lookup) and cutoff <= START, "Calibration boundary")
        forecast = pred["prediction"][:, :, 1]
    with np.load(source / "graph/risk-values.npz", allow_pickle=False) as values:
        risk = values["risk"]
    with np.load(source / "graph/risk-model.npz", allow_pickle=False) as model:
        check(np.array_equal(model["node_id"], ids), "Calibration keys changed")
        prob, threshold = model["prob"], model["threshold"]
    check(risk.shape == forecast.shape and set(routes) == set(LINES), "Unexpected risk panel")
    check(
        np.array_equal(np.isfinite(risk), valid[ts >= cutoff]), "Risk availability must depend on current observations"
    )
    with path.open("x", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(FIELDS)
        for t in range(START, STOP, STEP):
            i, j = int(np.searchsorted(ts, t)), int(np.searchsorted(lookup, t))
            check(ts[i] == lookup[j] == t, "Unaligned prediction")
            mask = valid[i]
            check(np.isfinite(forecast[j, mask]).all(), "Missing current forecasts")
            recomputed = prob[np.searchsorted(EDGES, forecast[j, mask] / threshold[slot(t + STEP), mask])]
            check(np.array_equal(recomputed, risk[j, mask]), "Wrong calibration lookup")
            bits = coverage(t, fresh)
            scores = line_scores(routes, directions, risk[j], mask)
            eligible = bits == FULL and all(n and s for n, s, _ in scores)
            for code, (north, south, score) in enumerate(scores):
                event = events.get((t, LINES[code]), (0, None)) if eligible else (None, None)
                writer.writerow([t, code, bits, north, south, score, *event])


def read(path):
    by_time = defaultdict(list)
    with path.open(newline="") as f:
        reader = csv.reader(f)
        check(next(reader) == FIELDS, "Unexpected schema")
        for fields in reader:
            check(len(fields) == len(FIELDS), "Invalid column count")
            t, line, bits, n, s = map(int, fields[:5])
            value = float(fields[5]) if fields[5] else None
            at, created = [int(v) if v else None for v in fields[6:]]
            check(n >= 0 and s >= 0 and 0 <= bits <= FULL, "Invalid coverage")
            check((value is not None and 0 <= value <= 1) if n + s else value is None, "Invalid risk")
            check(at is None or 0 <= at <= STEP, "Receipt outside horizon")
            check(created is None or (at and created <= at), "Inconsistent creation clock")
            check(line == len(by_time[t]) < 4, "Line order or duplicate")
            by_time[t].append((bits, n, s, value, at, created))
    check(list(by_time) == list(range(START, STOP, STEP)), "Incomplete origin grid")
    return by_time


def split_panel(panel):
    train, test = {}, {}
    excluded = {"training": Counter(), "test": Counter()}
    for t, rows in panel.items():
        check(len(rows) == 4 and len({row[0] for row in rows}) == 1, "Incomplete matched grid")
        group = "training" if t < SPLIT else "test"
        cause = (
            "receipt_gap"
            if rows[0][0] != FULL
            else "missing_direction"
            if not all(r[1] and r[2] for r in rows)
            else None
        )
        if cause:
            excluded[group][cause] += 1
            check(all(row[4] is None and row[5] is None for row in rows), "Censored labels present")
        else:
            check(all(row[4] is not None for row in rows), "Missing label")
            (train if t < SPLIT else test)[t] = rows
    return train, test, excluded


def summary(items):
    return dict(
        n=len(items),
        median=median(items) if items else None,
        minimum=min(items, default=None),
        maximum=max(items, default=None),
    )


def uncertainty(records):
    # Resample elapsed blocks rather than compressing unobserved periods away.
    blocks = [[0, 0, 0] for _ in range(10)]
    for t, a, b in records:
        block = blocks[(t - SPLIT) // (10 * STEP)]
        block[0] += 1
        block[1] += a
        block[2] += b
    rng = random.Random(SEED)
    samples = []
    for _ in range(DRAWS):
        n, hits, prior = map(sum, zip(*(rng.choice(blocks) for _ in blocks)))
        if n:
            samples.append((hits - prior) / n)
    samples.sort()

    def q(p):
        index = (len(samples) - 1) * p
        a, b = math.floor(index), math.ceil(index)
        return samples[a] + (index - a) * (samples[b] - samples[a])

    return dict(
        seed=SEED,
        draws=DRAWS,
        nonempty_draws=len(samples),
        elapsed_block_hours=5,
        counts_n_risk_prior=blocks,
        p025=q(0.025),
        p975=q(0.975),
    )


def evaluate(path):
    panel = read(path)
    train, test, excluded = split_panel(panel)
    check(train and test, "No eligible observations")
    positives = [sum(rows[i][4] > 0 for rows in train.values()) for i in range(4)]
    prior = [(n + 1) / (len(train) + 2) for n in positives]

    def rank(values):
        return max(range(4), key=values.__getitem__)

    prior_pick = rank(prior)
    all_events = [r[4:] for row in test.values() for r in row if r[4]]
    scored = []
    methods = {}
    for name in ("risk", "prior"):
        selected = []
        matched = []
        for t, rows in test.items():
            index = prior_pick if name == "prior" else rank([r[3] for r in rows])
            selected.append(index)
            if rows[index][4]:
                matched.append(rows[index][4:])
            if name == "risk":
                scored.append([t, int(rows[index][4] > 0), int(rows[prior_pick][4] > 0)])
        methods[name] = dict(
            picks=len(test),
            matched=len(matched),
            precision=len(matched) / len(test),
            recall=len(matched) / len(all_events) if all_events else None,
            selected_by_line={line: selected.count(i) for i, line in enumerate(LINES)},
            receipt_lead_seconds=summary([at for at, _ in matched]),
            creation_lead_seconds=summary([c for _, c in matched if c is not None]),
            received_after_creation_seconds=summary([at - c for at, c in matched if c is not None]),
            created_after_origin=sum(c is not None and c > 0 for _, c in matched),
        )
    total = (STOP - SPLIT) // STEP
    delta = methods["risk"]["matched"] - methods["prior"]["matched"]
    paired = Counter(f"{a}{b}" for _, a, b in scored)
    return dict(
        schema="mta-gap-risk-to-notice-v1",
        exploratory=True,
        incident_labels=False,
        panel_sha256=digest(path),
        script_sha256=digest(Path(__file__)),
        lines=list(LINES),
        start_utc=stamp(START),
        split_utc=stamp(SPLIT),
        end_utc=stamp(STOP),
        training=dict(
            origins=(SPLIT - START) // STEP,
            qualified=len(train),
            excluded=dict(excluded["training"]),
            positives=dict(zip(LINES, positives)),
            rates=dict(zip(LINES, prior)),
        ),
        test=dict(
            origins=total,
            qualified=len(test),
            excluded=dict(excluded["test"]),
            line_windows=4 * len(test),
            positive_line_windows=len(all_events),
            positive_origins=sum(any(r[4] for r in row) for row in test.values()),
            positive_by_line={line: sum(rows[i][4] > 0 for rows in test.values()) for i, line in enumerate(LINES)},
            already_created=sum(c is not None and c <= 0 for _, c in all_events),
            unknown_creation=sum(c is None for _, c in all_events),
            receipt_lead_seconds=summary([at for at, _ in all_events]),
            creation_lead_seconds=summary([c for _, c in all_events if c is not None]),
            received_after_creation_seconds=summary([at - c for at, c in all_events if c is not None]),
        ),
        methods=methods,
        comparison=dict(
            precision_difference=delta / len(test),
            both=paired["11"],
            risk_only=paired["10"],
            prior_only=paired["01"],
            neither=paired["00"],
            block_sensitivity=uncertainty(scored),
            worst_case_difference_over_all_slots=[
                (delta - (total - len(test))) / total,
                (delta + total - len(test)) / total,
            ],
        ),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Build from private derived arrays; omit for public verification")
    parser.add_argument("--folder", type=Path, default=ROOT / "artifacts/platform-study/notices")
    args = parser.parse_args()
    previous = json.loads((ROOT / "artifacts/notice-study/notice-study.json").read_bytes())["history"]
    check((previous["start_ts"], previous["split_ts"]) == (START, SPLIT), "Reference split changed")
    path = args.folder / "line-panel.csv"
    report = args.folder / "results.json"
    if args.source:
        args.folder.mkdir(parents=True, exist_ok=False)
        export(args.source, path)
    stats = evaluate(path)
    if args.source:
        report.write_text(json.dumps(stats, sort_keys=True, indent=2, allow_nan=False) + "\n")
    else:
        check(json.loads(report.read_bytes()) == stats, "Published summary differs from recomputed results")
    print(
        "Matched",
        stats["test"]["qualified"],
        "origins. Risk hits",
        stats["methods"]["risk"]["matched"],
        "Prior hits",
        stats["methods"]["prior"]["matched"],
    )


if __name__ == "__main__":
    main()
