"""A frozen top-three ranking against first receipts of official subway notices.

A decision at each UTC half hour uses one completed feature window ending
ten minutes earlier. Test bins never overlap. Missing coverage is censored.
Prospective picks must be persisted before their target interval begins.
"""

import argparse
from collections import Counter, defaultdict
from worker.shadow_gaps import _features
from datetime import datetime
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
from statistics import median
import sqlite3
import time
from zoneinfo import ZoneInfo

STEP, LAG, BIN = 1800, 600, 300
NY = ZoneInfo("America/New_York")
PROTOCOL = "mta-notice-rank-v1"
ROUTE = re.compile(r"[A-Za-z0-9_-]{1,16}")


def write_atomic(path, value, public=False):
    data = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    if len(data) > (128 * 1024 if public else 12 * 1024 * 1024):
        raise ValueError("Report exceeds its storage budget")
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(tmp, 0o644 if public else 0o600)
    tmp.replace(path)


def features_for_route(values, origin):
    """Describe predicted gaps across platforms. No future data or alert text."""
    ordered = sorted(min(1800, max(0, x)) for x in values)
    n = len(ordered)
    dt = datetime.fromtimestamp(origin, NY)
    phase = 2 * math.pi * (dt.hour + dt.minute / 60) / 24
    return [
        median(ordered) / 600,
        ordered[math.ceil(0.9 * n) - 1] / 900,
        sum(v >= 900 for v in ordered) / n,
        sum(v <= 120 for v in ordered) / n,
        math.log1p(n) / 4,
        math.cos(phase),
        math.sin(phase),
        float(dt.weekday() >= 5),
    ]


def read_rows(db_file, first, last):
    """Open the source as read-only. One range scan, limited to required half hours."""
    if first > last:
        return {}
    if last - first > 8 * 86400:
        raise ValueError("Oversized bootstrap")
    data = defaultdict(lambda: defaultdict(list))
    with _features(Path(db_file)) as db:
        valid = set()
        for t, meta in db.execute(
            "SELECT window_end,metadata_json FROM windows WHERE window_end BETWEEN ? AND ? AND (window_end+?)%?=0",
            (first - LAG, last - LAG, LAG, STEP),
        ):
            win = json.loads(meta)
            if (
                win["complete_fresh_feed_coverage"]
                and len(win["source_polls"]) == 8
                and win["window_end"] == t
                and all(t - BIN < p["available_ts"] <= t for p in win["source_polls"])
            ):
                valid.add(t)
        if not valid:
            return {}
        # Covering index starts with route and direction. Avoid scanning 90 days every tick.
        for route, direction in db.execute("select distinct route_id,direction from series"):
            if not ROUTE.fullmatch(route):
                continue
            for t, raw in db.execute(
                "SELECT window_end,payload_gzip FROM series WHERE route_id=? AND direction=? "
                "AND window_end BETWEEN ? AND ? AND (window_end+?)%?=0",
                (route, direction, first - LAG, last - LAG, LAG, STEP),
            ):
                if t in valid:
                    data[t + LAG][route].extend(json.loads(gzip.decompress(raw))["platform_spacing_seconds"].values())
    return {t: {r: features_for_route(v, t) for r, v in group.items() if len(v) >= 5} for t, group in data.items()}


def receipt_index(ledger):
    fresh = {t for t, polls, n in ledger["bins"] if 0 < n <= polls}
    events = defaultdict(dict)
    seen = set()
    for ts, digest, routes in sorted(ledger["events"]):
        if digest in seen:
            continue
        seen.add(digest)
        start = ((ts - 1) // STEP) * STEP
        for route in set(routes):
            if ROUTE.fullmatch(route):
                events[start][route] = min(ts, events[start].get(route, ts))
    return fresh, events


def covered(t, fresh):
    return all(t + delta in fresh for delta in range(0, STEP + 1, BIN))


def fit(rows, events):
    """Fixed, full-batch ridge logistic model with a route intercept, fitted once."""
    samples = [(r, v, float(r in events.get(t, {}))) for t, g in sorted(rows.items()) for r, v in sorted(g.items())]
    if len(samples) < 100 or sum(x[2] for x in samples) < 5:
        raise ValueError("Not enough observed outcomes to fit")
    n = len(samples)
    means = [sum(v[i] for _, v, _ in samples) / n for i in range(8)]
    scales = [max(0.1, math.sqrt(sum((v[i] - means[i]) ** 2 for _, v, _ in samples) / n)) for i in range(8)]
    samples = [(r, [(v[i] - means[i]) / scales[i] for i in range(8)], y) for r, v, y in samples]
    totals = Counter(r for r, _, _ in samples)
    positives = Counter(r for r, _, y in samples if y)
    rate = {r: (positives[r] + 1) / (total + 2) for r, total in totals.items()}
    weights = [0.0] * 8
    prior = sum(positives.values()) / n
    intercept = math.log(prior / max(0.001, 1 - prior))
    routes = dict.fromkeys(totals, 0.0)
    for _ in range(60):
        ga = 0.0
        gw = [0.0] * 8
        gr = Counter()
        for r, v, y in samples:
            logit = intercept + routes[r] + sum(a * b for a, b in zip(weights, v))
            e = 1 / (1 + math.exp(-max(-30, min(30, logit)))) - y
            ga += e
            gr[r] += e
            for i, z in enumerate(v):
                gw[i] += e * z
        intercept -= 0.35 * ga / n
        for i in range(8):
            weights[i] -= 0.35 * (gw[i] / n + 0.025 * weights[i])
        for r in routes:
            routes[r] -= 0.35 * (gr[r] / totals[r] + 0.025 * routes[r])
    return dict(weights=weights, intercept=intercept, routes=routes, mean=means, scale=scales, rate=rate)


def rank(model, group):
    common = sorted(set(group) & set(model["routes"]))

    def score(r):
        return model["routes"][r] + sum(
            w * (v - m) / s for w, v, m, s in zip(model["weights"], group[r], model["mean"], model["scale"])
        )

    return {
        "available": common,
        "model": sorted(common, key=lambda r: -score(r))[:3],
        "frequency": sorted(common, key=lambda r: -model["rate"][r])[:3],
    }


def evaluate(records):
    """One positive per eligible line/slot, regardless of notice revisions or multiplicity."""
    pairs = sum(len(d["available"]) for d in records)
    positives = sum(len(d["hits"]) for d in records)
    out = dict(
        slots=len(records),
        line_windows=pairs,
        positive_line_windows=positives,
        unmatched_line_windows=sum(d["unmatched"] for d in records),
    )
    for algo in ("model", "frequency"):
        picks = sum(len(d[algo]) for d in records)
        minutes = [r["hits"][x] / 60 for r in records for x in r[algo] if x in r["hits"]]
        tp = len(minutes)
        out[algo] = dict(
            picks=picks,
            matched=tp,
            precision=tp / picks if picks else None,
            recall=tp / positives if positives else None,
            false_picks_per_observed_line_day=(picks - tp) * 48 / pairs if pairs else None,
            median_lead_min=median(minutes) if minutes else None,
        )
    return out


def label(pick, t, events):
    target = events.get(t, {})
    return {
        **pick,
        "hits": {r: stamp - t for r, stamp in target.items() if r in pick["available"]},
        "unmatched": len(set(target) - set(pick["available"])),
    }


def bootstrap(ledger, db_file, now):
    first = ((ledger["first_end"] + STEP - 1) // STEP) * STEP
    last = ledger["last_end"] // STEP * STEP
    first = max(first, last - 7 * 86400)
    if last - first < 3 * 86400:
        raise ValueError("Need more receipt history")
    split = first + int(0.7 * ((last - first) // STEP)) * STEP
    data = read_rows(db_file, first, last - STEP)
    fresh, events = receipt_index(ledger)
    origins = list(range(first, last, STEP))
    train = {t: data[t] for t in origins if t < split and covered(t, fresh) and len(data.get(t, {})) >= 3}
    model = fit(train, events)
    records = []
    excluded = Counter()
    for t in range(split, last, STEP):
        if not covered(t, fresh):
            excluded["receipt_gaps"] += 1
            continue
        pick = rank(model, data.get(t, {}))
        if len(pick["available"]) < 3:
            excluded["missing_features"] += 1
            continue
        records.append(label(pick, t, events))
    report = dict(
        start_ts=first,
        split_ts=split,
        end_ts=last,
        training_slots=len(train),
        test_slots=(last - split) // STEP,
        excluded=dict(excluded),
        **evaluate(records),
    )
    version = hashlib.sha256(json.dumps(model, sort_keys=True).encode()).hexdigest()
    return dict(
        protocol=PROTOCOL,
        model=model,
        model_sha256=version,
        history=report,
        frozen_ts=now,
        first_origin=(now // STEP + 1) * STEP,
        decisions={},
    )


def tick(state, ledger, db_file, now, clock=time.time):
    if state["protocol"] != PROTOCOL:
        raise ValueError("Use a new versioned state directory")
    first = state["first_origin"]
    decisions = state["decisions"]
    fresh, events = receipt_index(ledger)
    last = ledger["last_end"]
    t = (now // STEP + 1) * STEP
    # Only create decisions before the start of their exact 30-minute interval.
    if t >= first and t - LAG <= now < t and str(t) not in decisions:
        x = read_rows(db_file, t, t).get(t, {})
        pick = rank(state["model"], x)
        issued = int(clock())
        if len(pick["model"]) == 3 and t - LAG <= issued < t:
            decisions[str(t)] = dict(**pick, issued_ts=issued, status="pending")
    # Evaluate only previously recorded decisions, never backfill a missed slot.
    for key, d in list(decisions.items()):
        origin = int(key)
        if origin < now - 90 * 86400:
            del decisions[key]
        elif d["status"] == "pending" and origin + STEP <= last:
            if d["issued_ts"] >= origin or not covered(origin, fresh):
                d["status"] = "excluded"
            else:
                d.update(label(d, origin, events), status="scored")
    lo = max(first, math.ceil((now - 90 * 86400) / STEP) * STEP)
    counts = Counter(d["status"] for d in decisions.values())
    complete = max(0, (last - lo) // STEP)
    return dict(
        start_ts=lo,
        pending=counts["pending"],
        excluded=counts["excluded"],
        missed=max(0, complete - counts["excluded"] - counts["scored"]),
        **evaluate([d for d in decisions.values() if d["status"] == "scored"]),
    )


def run(state_dir, ledger_path, source, public, now):
    from worker import shadow_gaps

    if ledger_path.stat().st_size > 32 * 1024**2:
        raise ValueError("Oversized receipt ledger")
    ledger = json.loads(ledger_path.read_bytes())
    if not 0 <= now - ledger["generated_ts"] <= 1800 or not 0 <= now - ledger["last_end"] <= 2400:
        raise ValueError("Stale receipt ledger")
    db = source / "features.sqlite3"
    state_path = state_dir / "ranking.json"
    state = json.loads(state_path.read_bytes()) if state_path.exists() else bootstrap(ledger, db, now)
    prospective = tick(state, ledger, db, now)
    write_atomic(state_path, state)
    try:
        shadow = shadow_gaps.update(state_dir, db, source / "latest-evaluation.json", int(time.time()))
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, RuntimeError) as e:
        print("Gap comparison unavailable", type(e).__name__)
        shadow = None
    recent = [b for b in ledger["bins"] if b[0] > ledger["last_end"] - 86400]
    result = dict(
        protocol=PROTOCOL,
        generated_ts=now,
        through_ts=ledger["last_end"],
        model_sha256=state["model_sha256"],
        frozen_ts=state["frozen_ts"],
        fresh_bins_24h=sum(1 for _, _, n in recent if n > 0),
        expected_bins_24h=288,
        history=state["history"],
        prospective=prospective,
        shadow=shadow,
    )
    write_atomic(public, result, True)
    print("Published study", prospective["slots"], "eligible prospective slots")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for key in ("state", "ledger", "source", "public"):
        p.add_argument("--" + key, type=Path, required=True)
    args = p.parse_args()
    run(args.state, args.ledger, args.source, args.public, int(time.time()))
