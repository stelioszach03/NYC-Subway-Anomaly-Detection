"""Paired, retrospective comparisons for the MTA-Scan arrival-spacing proxy.

Run from the evaluator checkout with its interpreter and --database, then pipe
the aggregate JSON envelope into this program with --render DIRECTORY.
No feed rows, platform codes, or pair-level records are written or returned.
"""
import argparse
import collections
import contextlib
import csv
import datetime as dt
import gzip
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

ANCHOR = 1797206700
DAY = 86400
BIN = 300
HORIZONS = (900, 1800)
MODELS = ("selected", "persistence", "seasonal_else_persistence",
          "online_linear", "validation_selector", "blend")
BASE = MODELS[1:4]
ZONE = ZoneInfo("America/New_York")
EVALUATOR = "a91dfdebeeb6f3518d0e68b991954ca5e886c2d79cf5a6342e1c60d0de1ff2b7"
FEATURES = "c9987de860d2d92160df2890711cc4761fdbdf0231df745fd19b377baf34e926"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def utc(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()


def boundaries(windows):
    previous = None
    for w in windows:
        check(w["train_start"] < w["train_end"] <= w["validation_start"] - max(HORIZONS)
              < w["validation_end"] <= w["test_start"] - max(HORIZONS) < w["test_end"],
              "Embargo or partition order invalid")
        check(previous is None or previous < w["test_start"], "Overlapping tests")
        previous = w["test_end"]


def base(row):
    p = row["predictions"]
    s = p["seasonal_24h"]
    return p["persistence"], p["persistence"] if s is None else s, p["online_linear"]


def validate_row(row, part, split, horizon, valid):
    t, end = row["origin_ts"], row["target_ts"]
    check(row["partition"] == part and row["horizon_seconds"] == horizon and
          end == t + horizon and split[part + "_start"] <= t < end <= split[part + "_end"],
          "Cross-partition origin or target")
    check(t in valid and end in valid and t - 900 in valid and t - 1800 in valid
          and t - 3600 in valid, "Missing or stale feature or target")
    if row["predictions"]["seasonal_24h"] is not None:
        check(end - DAY in valid and end - DAY < t, "Invalid seasonal lag")
    check(row["predictions"]["persistence"] == row["origin_value_seconds"] and
          row["cohort_coverage_fraction"] == 1.0, "Non-comparable cohort")


def select(validation, split, horizon, valid, minimum):
    """Use only the three candidates on matched validation rows. Stable tie order."""
    check(len(validation) >= minimum, "Insufficient validation data")
    errors = [0., 0., 0.]
    for row in validation:
        validate_row(row, "validation", split, horizon, valid)
        target = row["target_value_seconds"]
        for j, prediction in enumerate(base(row)):
            errors[j] += abs(prediction - target)
    check(all(math.isfinite(x) for x in errors), "Missing or nonfinite validation data")
    return min(range(3), key=errors.__getitem__)


def comparable(row):
    """Only an unavailable exact seasonal lag can suppress a production comparison."""
    method = row["selected_algorithm"]
    check(method in ("persistence", "seasonal_24h", "online_linear") and
          row["predictions"][method] == row["selected_prediction_seconds"], "Invalid production prediction")
    if row["selected_prediction_seconds"] is None:
        check(method == "seasonal_24h", "Unexpected missing baseline")
        return False
    return True


def test_errors(row, choice):
    a, b, c = values = base(row)
    p = (row["selected_prediction_seconds"], a, b, c, values[choice], (a + b) / 2)
    return tuple(abs(x - row["target_value_seconds"]) for x in p)


class Stats:
    def __init__(self):
        self.n = self.expected = self.fallbacks = self.omitted = 0
        self.sums = [0.] * len(MODELS)
        self.choices = collections.Counter()

    def add(self, errors, fallback):
        self.n += 1
        self.fallbacks += fallback
        for k, value in enumerate(errors):
            self.sums[k] += value

    def summary(self):
        check(self.expected >= self.n and all(math.isfinite(v) for v in self.sums),
              "Invalid denominator or nonfinite loss")
        return dict(n=self.n, expected=self.expected,
                    coverage_fraction=round(self.n / self.expected, 8) if self.expected else None,
                    fallbacks=self.fallbacks, omitted_unavailable_selected=self.omitted,
                    mae_seconds={m: round(v / self.n, 6) if self.n else None
                                 for m, v in zip(MODELS, self.sums)}, choices=dict(self.choices))


def clock_key(t):
    at = dt.datetime.fromtimestamp(t, ZONE)
    return at.date().isoformat(), f"{at.hour:02d}"


def run(database):
    def source_hash(file):
        return hashlib.sha256(Path(file).read_bytes()).hexdigest()

    check(source_hash("evaluation/temporal.py") == EVALUATOR and
          source_hash("worker/temporal_features.py") == FEATURES, "Evaluator version mismatch")
    from evaluation.temporal import EvaluationConfig, chronological_split, evaluate_group

    cfg = EvaluationConfig()
    check(cfg.evaluation_days == 28 and cfg.horizons_seconds == HORIZONS, "Unexpected configuration")
    splits = [chronological_split(end - 28 * DAY, end, cfg)
              for end in [ANCHOR - i * 7 * DAY for i in (3, 2, 1, 0)]]
    boundaries(splits)
    lo, hi = splits[0]["train_start"], splits[-1]["test_end"]
    fresh = set()
    windows = {}
    window_hash = hashlib.sha256()
    received = 0
    with contextlib.closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro", uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA temp_store = MEMORY")
        check(db.execute("select value from metadata where key='deriver_sha256'").fetchone() == (FEATURES,),
              "Stored features version mismatch")
        for t, raw in db.execute("select window_end,metadata_json from windows where window_end between ? and ? order by window_end", (lo, hi)):
            metadata = json.loads(raw)
            check(t == metadata["window_end"] and t % BIN == 0, "Invalid feature window")
            windows[t] = metadata["derived_sha256"]
            window_hash.update(f"{t} {metadata['derived_sha256']}\n".encode())
            if metadata["complete_fresh_feed_coverage"]:
                fresh.add(t)
                for poll in metadata["source_polls"]:
                    check(t-BIN < poll["available_ts"] <= t, "Late feed used")
                    received += 1
        valid = [{t for t in fresh if s["train_start"] <= t <= s["test_end"]} for s in splits]
        for s, v in zip(splits, valid):
            check(s["train_start"] in windows and s["test_end"] in windows and
                  len(v) >= (28 * DAY // BIN + 1) * cfg.min_feed_window_coverage,
                  "Insufficient retained data")
        keys = db.execute("select distinct route_id,direction from series where window_end between ? and ? order by route_id,direction", (lo, hi)).fetchall()
        clocks = {t: clock_key(t) for s in splits for t in range(s["test_start"], s["test_end"]+BIN, BIN)}
        overall = collections.defaultdict(Stats)
        runs = [collections.defaultdict(Stats) for s in splits]
        slices = collections.defaultdict(Stats)
        for route, direction in keys:
            rows = db.execute("select window_end,payload_gzip from series where route_id=? and direction=? and window_end between ? and ? order by window_end",
                              (route, direction, lo, hi))
            data = {t: json.loads(gzip.decompress(blob)) for t, blob in rows}
            for w, (s, available) in enumerate(zip(splits, valid)):
                source = {t: row for t, row in data.items() if t in available}
                details, paired = evaluate_group(route, direction, source, available, s, cfg)
                parts = collections.defaultdict(list)
                for r in paired:
                    check(r["cohort_sha256"] == details["cohort_sha256"], "Cohort changed")
                    parts[r["horizon_seconds"], r["partition"]].append(r)
                for h in details.get("horizons", []):
                    if not h["ready"]:
                        continue
                    duration = h["horizon_seconds"]
                    check(h["latest_training_label_ts"] <= s["train_end"] and
                          h["train_label_cutoff_ts"] == s["train_end"], "Late training labels")
                    picked = select(parts[duration, "validation"], s, duration, available, cfg.min_validation_pairs)
                    summary = (overall[duration], runs[w][duration])
                    for agg in summary:
                        agg.choices[BASE[picked]] += 1
                    group = (slices["route", route, duration],
                             slices["route_direction", f"{route} {direction}", duration])
                    count = h["test_expected_origin_slots"]
                    for agg in summary + group:
                        agg.expected += count
                    indexing = {}
                    for t in range(s["test_start"], s["test_end"] - duration + 1, BIN):
                        date, hour = clocks[t]
                        day = slices["date_ny", date, duration]
                        hour = slices["hour_ny", hour, duration]
                        day.expected += 1
                        hour.expected += 1
                        indexing[t] = (day, hour)
                    check(len(indexing) == count, "Unexpected origin count")
                    previous = None
                    for r in parts[duration, "test"]:
                        validate_row(r, "test", s, duration, available)
                        t = r["origin_ts"]
                        check(previous is None or t > previous, "Duplicate or unordered tests")
                        previous = t
                        aggregates = summary + group + indexing[t]
                        if not comparable(r):
                            for agg in aggregates:
                                agg.omitted += 1
                            continue
                        losses = test_errors(r, picked)
                        fallback = r["predictions"]["seasonal_24h"] is None
                        for agg in aggregates:
                            agg.add(losses, fallback)
            del data, source, parts, paired
    def to_map(groups):
        return {str(h//60): groups[h].summary() for h in HORIZONS}

    report = dict(schema="mta-arrival-gaps-v1", evaluator_sha256=EVALUATOR, feature_deriver_sha256=FEATURES,
                  window_fingerprint_sha256=window_hash.hexdigest(), cutoff_utc=utc(hi),
                  checked_fresh_input_receipts=received, horizons_minutes=to_map(overall),
                  runs=[dict(train_start_utc=utc(s["train_start"]), train_end_utc=utc(s["train_end"]),
                             validation_start_utc=utc(s["validation_start"]), validation_end_utc=utc(s["validation_end"]),
                             test_start_utc=utc(s["test_start"]), test_end_utc=utc(s["test_end"]),
                             fresh_slots=len(valid[w]), horizons_minutes=to_map(runs[w]))
                        for w,s in enumerate(splits)])
    breakdown = []
    for (kind, label, horizon), numbers in sorted(slices.items()):
        stats = numbers.summary()
        row = dict(slice_type=kind, slice_value=label, horizon_minutes=horizon//60)
        row.update({k: stats[k] for k in ["n", "expected", "coverage_fraction", "fallbacks"]})
        row.update({k + "_mae_seconds": v for k, v in stats["mae_seconds"].items()})
        breakdown.append(row)
    for h in HORIZONS:
        for dimension in ("route", "route_direction", "date_ny", "hour_ny"):
            groups = [v for (d,k,b),v in slices.items() if b == h and d == dimension]
            for field in ("n", "expected", "fallbacks", "omitted"):
                check(sum(getattr(g, field) for g in groups) == getattr(overall[h], field), "Bad slice sum")
            for i in range(len(MODELS)):
                check(math.isclose(sum(g.sums[i] for g in groups), overall[h].sums[i], rel_tol=1e-10),
                      "Bad sliced error sum")
    return {"summary": report, "breakdown": breakdown}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group(required=True)
    options.add_argument("--database", type=Path)
    options.add_argument("--render", type=Path)
    opt = parser.parse_args()
    if opt.database:
        print(json.dumps(run(opt.database), allow_nan=False))
    else:
        result = json.load(sys.stdin)
        opt.render.mkdir(exist_ok=True, parents=True)
        table = result["breakdown"]
        with (opt.render / "gaps-breakdown.csv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(table[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(table)
        (opt.render / "gaps.json").write_text(json.dumps(result["summary"], indent=2, allow_nan=False)+"\n", encoding="utf-8")


if __name__ == "__main__":
    main()
