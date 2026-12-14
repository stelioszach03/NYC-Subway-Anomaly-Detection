"""Offline chronological audit of the v3.1 arrival-gap scorer. No feed or network access."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import platform
import statistics
import sys
import time

import numpy as np
import river

if __package__:
    from . import preview_v3 as preview
else:
    import preview_v3 as preview

DAY = 86400
STEP = 300
START = 1795996800
LINES = ("1", "4", "7", "L")
GRAPH_DIGEST = "82d25d442048440b8caac02180b6d4494f89cff97698c72167e3e06b2526ce28"
COLUMNS = (
    "ts",
    "spacing",
    "mask",
    "node_id",
    "route",
    "station",
    "direction",
    "edge_index",
    "train_end",
    "val_end",
    "calibration_end",
)


def check(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def utc(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat()


def load_graph(path, start):
    with np.load(path, allow_pickle=False) as data:
        graph = {k: data[k] for k in COLUMNS}
    fingerprint = hashlib.sha256(b"".join(a.tobytes() for a in graph.values())).hexdigest()
    check(fingerprint == GRAPH_DIGEST, "Wrong source arrays")
    check(int(graph["calibration_end"]) == START, "Boundary changed")
    selected = []
    for route in LINES:
        for direction in ("N", "S"):
            positions = sorted(
                np.flatnonzero((graph["route"] == route) & (graph["direction"] == direction)),
                key=lambda i: graph["station"][i],
            )
            check(len(positions) >= 4, "Too few platform IDs")
            selected.extend([positions[len(positions) // 4], positions[3 * len(positions) // 4]])
    slots = np.flatnonzero((graph["ts"] >= start) & (graph["ts"] < start + 2 * DAY))
    check(
        np.array_equal(graph["ts"][slots], np.arange(start, start + 2 * DAY, STEP)),
        "Irregular five-minute grid",
    )
    return graph, selected, slots


def metrics(rows):
    comparison = {}
    for name in ("gated_v3_1", "rolling_six", "preview_v3", "legacy_v2"):
        errors = [row[name] - row["gap"] for row in rows]
        comparison[name] = dict(
            n=len(errors),
            mae_s=round(statistics.fmean(map(abs, errors)), 6),
            median_abs_error_s=round(statistics.median(map(abs, errors)), 6),
            rmse_s=round(math.sqrt(statistics.fmean(x * x for x in errors)), 6),
            mean_signed_error_s=round(statistics.fmean(errors), 6),
        )
    return comparison


def distribution(rows, key):
    scores = [row[key] for row in rows]
    return {
        "n": len(scores),
        "median": round(statistics.median(scores), 6),
        "p95": round(float(np.percentile(scores, 95)), 6),
        "at_least_0_60": sum(s >= 0.60 for s in scores),
        "at_least_0_85": sum(s >= 0.85 for s in scores),
        "at_one": sum(s == 1.0 for s in scores),
    }


def run(graph_path, adapter, *, confirmation=False):
    sys.path.insert(0, str(adapter.resolve()))
    from mtascan import online_score as live
    from mtascan import legacy_replay_score as legacy
    from mtascan.features import FeatureEngine, feature_vector_from_row

    check(Path(live.__file__).resolve().parent == (adapter / "mtascan").resolve(), "Wrong adapter imported")
    start = START + (2 * DAY if confirmation else 0)
    graph, nodes, ticks = load_graph(graph_path, start)
    previous = FeatureEngine(legacy_replay=True)
    current = FeatureEngine()
    old, model, prior_model = legacy.new_bundle(), live.new_bundle(), preview.new_bundle()
    check(live.SCORE_REVISION == "past-only-v3.1", "Wrong live scorer revision")
    check(
        sha(Path(preview.__file__)) == "5b717ed0b9d93094f65c008e12cc61b787408c6a005ab6edcb38c27eb6afc690",
        "The preview under audit has changed",
    )
    costs = defaultdict(list)
    records = []
    coverage = Counter()
    for tick in ticks:
        stamp = int(graph["ts"][tick])
        prior = live.calibration(model)
        actual, changed, historical, work = [], [], [], []
        for j in nodes:
            coverage["possible"] += 1
            if not graph["mask"][tick, j]:
                coverage["missing"] += 1
                continue
            gap = float(graph["spacing"][tick, j])
            if not 60 <= gap <= 3600:
                coverage["outside_live_band"] += 1
                continue
            route, station = str(graph["route"][j]), str(graph["station"][j])
            fields = dict(route_id=route, stop_id=station, observed_ts=stamp, event_ts=None, learn=False)
            alternative = gap + 60 if gap <= 3540 else gap - 60
            a = current.compute(headway_sec=gap, **fields)
            b = current.compute(headway_sec=alternative, **fields)
            p = previous.compute(headway_sec=gap, **fields)
            q = previous.compute(headway_sec=alternative, **fields)
            check(
                live.prediction_features(a) == live.prediction_features(b),
                "Target entered a prediction input",
            )
            actual.append(a)
            changed.append(live._predict(model, b, prior))
            historical.append((p, q))
            work.append(dict(route=route, gap=gap, stamp=stamp, station=station))
        if not work:
            continue
        coverage["nonempty_windows"] += 1
        t0 = time.perf_counter_ns()
        original = preview.score_snapshot(prior_model, actual, stamp)
        costs["preview_v3"].append(time.perf_counter_ns() - t0)
        paired = list(model.shadow_errors)
        use_blend = len(paired) == 250 and math.fsum(x[1] for x in paired) < math.fsum(x[0] for x in paired)
        check(live.prefer_blend(model) == use_blend, "Gate differs from strict paired MAE rule")
        t0 = time.perf_counter_ns()
        after = live.score_snapshot(model, actual, stamp)
        costs["gated_v3_1"].append(time.perf_counter_ns() - t0)
        previous_ns = 0
        for row, features, alt, (p, q), now, first in zip(
            work, actual, changed, historical, after, original, strict=True
        ):
            # Freeze the legacy predictor before each training call. Calling
            # legacy score_feature_row(learn=False) would itself mutate its EMA.
            raw_alt = old.reg.predict_one(feature_vector_from_row(q))
            historic_alternative = (
                q["rolling_mean_6"] if raw_alt is None else 0.65 * float(raw_alt) + 0.35 * q["rolling_mean_6"]
            )
            t0 = time.perf_counter_ns()
            before = legacy.score_feature_row(old, p, learn=True)
            previous_ns += time.perf_counter_ns() - t0
            pred = now["predicted_headway_sec"]
            check(now["feature_vector"] == alt["feature_vector"], "Noninvariant v3 feature vector")
            check(pred == alt["predicted_headway_sec"], "Counterfactual changed the v3 prediction")
            check(math.isclose(now["residual"], row["gap"] - pred, abs_tol=1e-9), "Residual discrepancy")
            terms = now["score_details"]["components"]
            check(
                math.isclose(sum(x["contribution"] for x in terms), now["anomaly_score"], abs_tol=1e-9),
                "Explanations do not sum to score",
            )
            check(0 <= now["anomaly_score"] <= 1 and math.isfinite(pred) and pred > 0, "Invalid output range")
            cold = features["history_count"] < 3
            check((now["score_details"]["status"] == "cold") == cold, "Cold gate mismatch")
            if not cold:
                check(
                    (now["score_details"]["baseline"] == "bounded_pa_blend") == use_blend,
                    "Selection changed within a snapshot",
                )
            if cold:
                check(not terms and now["anomaly_score"] == 0, "Cold score escaped")
            # The old collector stored the nonnegative projection, unlike the
            # raw legacy anomaly calculation. Reproduce that on-wire estimate.
            estimate = before["predicted_headway_sec"]
            row.update(
                status=now["score_details"]["status"],
                cold=cold,
                preview_v3=first["predicted_headway_sec"],
                gated_v3_1=pred,
                baseline=now["score_details"]["baseline"],
                preview_score=first["anomaly_score"],
                legacy_v2=max(estimate, 0.0),
                legacy_negative=estimate < 0,
                legacy_changed=abs(historic_alternative - estimate) > 1e-9,
                legacy_stored_changed=abs(max(0.0, historic_alternative) - max(0.0, estimate)) > 1e-9,
                rolling_six=features["rolling_mean_6"],
                v31_score=now["anomaly_score"],
                legacy_score=before["anomaly_score"],
                v3_signal_changed=now["anomaly_score"] != alt["anomaly_score"],
            )
            records.append(row)
            for engine in (current, previous):
                engine.observe(row["route"], row["station"], stamp, row["gap"])
        costs["legacy_v2"].append(previous_ns)
    eligible = [x for x in records if not x["cold"]]
    cold = [x for x in records if x["cold"]]
    day2 = [x for x in eligible if x["stamp"] >= start + DAY]
    coverage["eligible"] = len(eligible)
    coverage["cold"] = len(cold)
    check(
        coverage["possible"] == len(records) + coverage["missing"] + coverage["outside_live_band"],
        "Denominator",
    )
    check(len(cold) == 3 * len(nodes) and all(any(x["route"] == r for x in day2) for r in LINES), "Coverage")
    result = {
        "schema": "mta-live-score-audit-v2",
        "revision": live.SCORE_REVISION,
        "exploratory_reuse_of_diagnostic_slice": not confirmation,
        "slice": "subsequent_two_days" if confirmation else "development",
        "preview_sha256": sha(Path(preview.__file__)),
        "baseline_selections": dict(Counter(row["baseline"] for row in eligible)),
        "is_incident_evaluation": False,
        "graph_array_sha256": GRAPH_DIGEST,
        "start_utc": utc(start),
        "end_exclusive_utc": utc(start + 2 * DAY),
        "window_seconds": STEP,
        "platform_ids": [str(graph["node_id"][i]) for i in nodes],
        "source_sha256": {
            n: sha(adapter / "mtascan" / n) for n in ("online_score.py", "features.py", "legacy_replay_score.py")
        },
        "script_sha256": sha(Path(__file__)),
        "coverage": dict(coverage),
        "status_counts": dict(Counter(x["status"] for x in records)),
        "counterfactual": {
            "checked": len(records),
            "v31_changed_inputs": 0,
            "v31_changed_predictions": 0,
            "v31_changed_anomaly_scores": sum(x["v3_signal_changed"] for x in records),
            "legacy_changed_predictions": sum(x["legacy_changed"] for x in records),
            "legacy_changed_stored_predictions": sum(x["legacy_stored_changed"] for x in records),
        },
        "legacy_negative_estimates": sum(x["legacy_negative"] for x in records),
        "cold_start": {"v31_ranking_eligible": 0, "legacy_scores": distribution(cold, "legacy_score")},
        "comparisons": {
            "all_eligible": metrics(eligible),
            "second_day": metrics(day2),
            "by_line": {line: metrics([x for x in eligible if x["route"] == line]) for line in LINES},
        },
        "score_distributions": {k: distribution(eligible, k) for k in ("legacy_score", "preview_score", "v31_score")},
        "drift_resets": {
            "legacy_v2": old.telemetry.drift_events,
            "preview_v3": prior_model.telemetry.drift_events,
            "gated_v3_1": model.telemetry.drift_events,
        },
    }
    cost = dict(
        python=platform.python_version(),
        platform=platform.system(),
        machine=platform.machine(),
        river=river.__version__,
        numpy=np.__version__,
        rows=len(records),
        nonempty_windows=len(costs["legacy_v2"]),
        scoring_and_learning={
            k: dict(
                seconds=round(sum(v) / 1e9, 6),
                mean_us_per_row=round(sum(v) / len(records) / 1e3, 3),
                median_ms_per_nonempty_window=round(statistics.median(v) / 1e6, 4),
                p95_ms_per_nonempty_window=round(float(np.percentile(v, 95)) / 1e6, 4),
            )
            for k, v in costs.items()
        },
    )
    return result, cost


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--graph", type=Path, required=True)
    p.add_argument("--adapter", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--confirmation", action="store_true", help="Run the next two UTC days from a fresh state")
    args = p.parse_args()
    if args.out.exists():
        p.error("Use a fresh output directory")
    report, cost = run(args.graph, args.adapter, confirmation=args.confirmation)
    args.out.mkdir(parents=True)
    for name, obj in [("results", report), ("cost", cost)]:
        (args.out / (name + ".json")).write_text(json.dumps(obj, sort_keys=True, allow_nan=False, indent=2) + "\n")
    print(json.dumps({"coverage": report["coverage"], "audit": report["counterfactual"], "cost": cost}, indent=2))
