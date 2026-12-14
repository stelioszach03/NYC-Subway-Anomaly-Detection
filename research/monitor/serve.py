"""Read-only station forecasts and pre-outcome monitoring. No network or raw feed fetch."""

import argparse
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import time

import numpy as np

from worker.shadow_gaps import _features
from research.graph.forecast import GapForecaster
from .risk import estimate_at, EDGES, BANDS

MODEL_ID = "wave-20261213-v1"
SCHEMA = "mta-platform-v1"
FILES = {
    "graph-weights.npz": "0425d258d3a985b249a756f07fd292f9f4bfd9a9a62136c616a6a13426a3b822",
    "risk-model.npz": "b0d00d1893bd9a9143c9cc65d355e247b7893b2ac44a1dd70eaf79ce4cefe422",
}
MAX_AGE = 600


def load_model(folder):
    for f, expected in FILES.items():
        if hashlib.sha256((folder / f).read_bytes()).hexdigest() != expected:
            raise ValueError("Unverified model")
    model = GapForecaster(folder / "graph-weights.npz")
    with np.load(folder / "risk-model.npz", allow_pickle=False) as raw:
        params = dict(raw)
    if not np.array_equal(model.node_id, params.pop("node_id")):
        raise ValueError("Platform order mismatch")
    n = len(model.node_id)
    if (
        params["prob"].shape != (len(EDGES) + 1,)
        or params["threshold"].shape != (48, n)
        or params["recovery"].shape != (n, len(BANDS) + 1)
        or not np.isfinite(params["threshold"]).all()
        or not ((params["prob"] >= 0) & (params["prob"] <= 1)).all()
    ):
        raise ValueError("Incompatible risk calibration")
    return model, params


def snapshot(source, ts, routes=("1", "4", "7", "L")):
    row = source.execute("SELECT metadata_json FROM windows WHERE window_end=?", (int(ts),)).fetchone()
    if not row:
        return {}
    meta = json.loads(row[0])
    polls = meta.get("source_polls", [])
    if not (
        meta.get("window_end") == ts
        and meta.get("complete_fresh_feed_coverage") is True
        and len(polls) == 8
        and len({p["feed"] for p in polls}) == 8
        and all(
            ts - 300 < p["available_ts"] <= ts
            and p["status"] == "ok"
            and p["freshness"] == "fresh"
            and -60 <= ts - p["source_ts"] <= 180
            for p in polls
        )
    ):
        return {}
    out = {}
    for r in routes:
        for suffix in ("N", "S"):
            result = source.execute(
                "SELECT payload_gzip FROM series WHERE route_id=? AND direction=? AND window_end=?",
                (r, "platform:" + suffix, int(ts)),
            ).fetchone()
            if result is None:
                continue
            gaps = json.loads(gzip.decompress(result[0]))["platform_spacing_seconds"]
            for sid, value in gaps.items():
                if sid.endswith(suffix) and type(value) in (int, float) and 0 <= value <= 3600:
                    out[r + ":" + sid] = value
    return out


def ledger(db, version=MODEL_ID):
    pages = 64 * 1024**2 // db.execute("PRAGMA page_size").fetchone()[0]
    db.execute(f"PRAGMA max_page_count={pages}")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS issues (version TEXT, origin INTEGER,horizon INTEGER,node TEXT,
      issued INTEGER, value REAL, current REAL, low REAL, high REAL, actual REAL, settled INTEGER,
      PRIMARY KEY(version,origin,horizon,node), CHECK(issued>=origin AND issued<origin+horizon*60),
      CHECK(settled IS NULL OR settled>=origin+horizon*60));
    CREATE INDEX IF NOT EXISTS pending ON issues(version,origin) WHERE settled IS NULL;
    CREATE TABLE IF NOT EXISTS totals (version TEXT,horizon INTEGER, made INTEGER, scored INTEGER, missing INTEGER,
      graph_abs REAL, persistence_abs REAL, in_band INTEGER, first_issued INTEGER, latest INTEGER,PRIMARY KEY(version,horizon));
    """)
    for h in (15, 30):
        db.execute("INSERT OR IGNORE INTO totals VALUES(?,?,0,0,0,0,0,0,NULL,NULL)", (version, h))


def settle(db, source, now, version=MODEL_ID, routes=("1", "4", "7", "L"), retain=2 * 86400):
    # Age out absent targets after a one-hour grace period. They never count as zero error.
    seen = {}
    q = db.execute(
        "SELECT origin,horizon,node,value,current,low,high FROM issues WHERE version=? AND settled IS NULL AND origin+horizon*60<=?",
        (version, now),
    ).fetchall()
    for origin, h, key, y, x, lo, hi in q:
        target = origin + 60 * h
        if target not in seen:
            seen[target] = snapshot(source, target, routes)
        truth = seen[target].get(key)
        if truth is None and now - target < 3600:
            continue
        db.execute(
            "UPDATE issues SET settled=?,actual=? WHERE version=? AND origin=? AND horizon=? AND node=?",
            (now, truth, version, origin, h, key),
        )
        if truth is None:
            db.execute("UPDATE totals SET missing=missing+1 WHERE version=? AND horizon=?", (version, h))
        else:
            db.execute(
                "UPDATE totals SET scored=scored+1,graph_abs=graph_abs+?,persistence_abs=persistence_abs+?,in_band=in_band+? WHERE version=? AND horizon=?",
                (abs(truth - y), abs(truth - x), int(lo <= truth <= hi), version, h),
            )
    db.execute("DELETE FROM issues WHERE settled IS NOT NULL AND origin<?", (now - retain,))


def issue(db, model, result, origin, now, version=MODEL_ID):
    if not 0 <= now - origin < MAX_AGE:
        raise ValueError("Stale or future origin")
    for j, h in enumerate(model.horizons):
        last = db.execute("SELECT latest FROM totals WHERE version=? AND horizon=?", (version, h)).fetchone()[0]
        if last is not None and origin <= last:
            continue
        values = [
            (
                version,
                origin,
                h,
                str(model.node_id[i]),
                now,
                float(result["prediction"][i, j]),
                float(result["current"][i]),
                float(result["lower"][i, j]),
                float(result["upper"][i, j]),
            )
            for i in np.flatnonzero(np.isfinite(result["current"]))
        ]
        if values:
            db.executemany("INSERT INTO issues VALUES (?,?,?,?,?,?,?,?,?,NULL,NULL)", values)
            db.execute(
                "UPDATE totals SET made=made+?, first_issued=coalesce(first_issued,?),latest=? WHERE version=? AND horizon=?",
                (len(values), now, origin, version, h),
            )


def report(db, version=MODEL_ID):
    totals = {}
    for h, m, n, miss, err, ref, inside, start in db.execute(
        "SELECT horizon,made,scored,missing,graph_abs,persistence_abs,in_band,first_issued FROM totals WHERE version=?",
        (version,),
    ):
        totals[str(h)] = dict(
            made=m,
            scored=n,
            missing=miss,
            pending=m - n - miss,
            first_issued=start,
            mae_sec=round(err / n, 3) if n else None,
            persistence_mae_sec=round(ref / n, 3) if n else None,
            coverage=round(inside / n, 5) if n else None,
        )
    return totals


def process(source, db, model, params, clock=time.time):
    now = int(clock())
    settle(db, source, now)
    origin = source.execute("SELECT max(window_end) FROM windows WHERE window_end<=?", (now,)).fetchone()[0]
    result = dict(
        schema=SCHEMA,
        model=MODEL_ID,
        generated_ts=now,
        origin_ts=origin,
        valid_until_ts=now,
        forecasts=[],
        status="withheld",
    )
    if origin and 0 <= now - origin < MAX_AGE and origin >= model.calibration_end:
        snapshots = {t: snapshot(source, t) for t in model.required_times(origin)}
        if snapshots[origin]:
            pred = model.predict(origin, snapshots)
            current = pred["current"]
            threshold, risk, recovery, current_limit = estimate_at(
                origin, current, pred["prediction"][:, 1], params["threshold"], params["recovery"], params["prob"]
            )
            issued = int(clock())
            if 0 <= issued - origin < MAX_AGE:
                issue(db, model, pred, origin, issued)
                for i in np.flatnonzero(np.isfinite(current)):
                    result["forecasts"].append(
                        dict(
                            route_id=str(model.route[i]),
                            stop_id=str(model.station[i]),
                            horizon_min=30,
                            target_ts=origin + 1800,
                            forecast_sec=round(float(pred["prediction"][i, 1]), 1),
                            lower_sec=round(float(pred["lower"][i, 1]), 1),
                            upper_sec=round(float(pred["upper"][i, 1]), 1),
                            risk=round(float(risk[i]), 4),
                            gap_threshold_sec=round(float(threshold[i]), 1),
                            origin_threshold_sec=round(float(current_limit[i]), 1),
                            recovery_min=int(recovery[i]) if math.isfinite(recovery[i]) else None,
                        )
                    )
                if result["forecasts"]:
                    result.update(status="ready", generated_ts=issued, valid_until_ts=origin + MAX_AGE)
    result["evaluation"] = report(db)
    return result


def run(db_path, source_path, model_path, output):
    model, params = load_model(model_path)
    with closing(sqlite3.connect(db_path, timeout=3)) as db:
        ledger(db)
        with db:
            with _features(source_path) as source:
                public = process(source, db, model, params)
                calendar = model_path.parent.parent / "network-study" / "clock.npz"
                if calendar.is_file():
                    try:
                        from research.network.live import supplement

                        public["network"] = supplement(
                            source, calendar, db_path.with_name("network.sqlite3"), public["origin_ts"]
                        )
                    except Exception as exc:
                        # The optional extension cannot interrupt the existing four-line report.
                        print("Withheld additional lines:", type(exc).__name__)
                payload = json.dumps(public, allow_nan=False, separators=(",", ":")).encode()
                if len(payload) > 384 * 1024:
                    raise ValueError("Report too large")
    tmp = output.with_suffix(".tmp")
    tmp.write_bytes(payload)
    os.chmod(tmp, 0o644)
    tmp.replace(output)
    return public


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("state", "source", "weights", "output"):
        p.add_argument("--" + key, type=Path, required=True)
    args = p.parse_args()
    result = run(args.state / "issued.sqlite3", args.source, args.weights, args.output)
    print(result["status"], len(result["forecasts"]), "platform forecasts")
