"""Pair an issued feed-spacing forecast with a frozen 50/50 challenger.

The production report, public publication and feature database are read-only.
Only the separate study directory is writable. Issued pairs are immutable.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import gzip
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from statistics import median
import zlib

SCHEMA = "mta-shadow-gaps-v1"
TEMPORAL = "mta-temporal-evaluation-v1"
HORIZONS = (900, 1800)
DAY = 86400
GRACE = 3600
MAX_BATCH = 128
LIMIT_BYTES = 32 * 1024 * 1024
INPUT_ERRORS = (OSError, ValueError, KeyError, TypeError, OverflowError, EOFError, zlib.error)


def _snapshot(path):
    st = path.stat()
    try:
        wal_bytes = Path(str(path) + "-wal").stat().st_size
    except FileNotFoundError:
        wal_bytes = 0
    return (st.st_ino, st.st_size, st.st_mtime_ns), wal_bytes


@contextmanager
def _features(path):
    """Prefer SQLite locking. Allow a fully checkpointed read-only bind."""
    path = path.resolve()
    uri = path.as_uri() + "?mode=ro"
    immutable = False
    before = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            conn.execute("SELECT 1 FROM windows LIMIT 1").fetchone()
        except Exception:
            conn.close()
            raise
    except sqlite3.OperationalError as exc:
        before, wal = _snapshot(path)
        if wal or not any(msg in str(exc).lower() for msg in ("readonly", "read-only", "unable to open")):
            raise
        conn = sqlite3.connect(uri + "&immutable=1", uri=True, timeout=2)
        immutable = True
    with closing(conn):
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        yield conn
        if immutable and _snapshot(path) != (before, 0):
            raise sqlite3.OperationalError("Source changed during checkpointed read")


def _number(x):
    return type(x) in (int, float) and 0 <= x <= 86400 and math.isfinite(x)


def _value(source, ts, route, direction, cohort, fresh):
    """Read one exact, complete fixed-cohort target or input. Never interpolate."""
    if ts not in fresh:
        meta = source.execute("SELECT metadata_json FROM windows WHERE window_end=?", (ts,)).fetchone()
        if not meta:
            fresh[ts] = False
        else:
            w = json.loads(meta[0])
            polls = w.get("source_polls", [])
            fresh[ts] = bool(w["window_end"] == ts and w["complete_fresh_feed_coverage"] is True
                             and len(polls) == 8 and all(ts - 300 < p["available_ts"] <= ts for p in polls))
    if not fresh[ts]:
        return None
    found = source.execute(
        "SELECT payload_gzip FROM series WHERE route_id=? AND direction=? AND window_end=?",
        (route, direction, ts),
    ).fetchone()
    if not found:
        return None
    values = json.loads(gzip.decompress(found[0]))["platform_spacing_seconds"]
    if not all(_number(values.get(stop)) for stop in cohort):
        return None
    return median(values[stop] for stop in cohort)


def _ledger(db):
    page = db.execute("PRAGMA page_size").fetchone()[0]
    db.execute(f"PRAGMA max_page_count={LIMIT_BYTES // page}")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS totals(
          horizon INTEGER PRIMARY KEY, start_ts INTEGER, last_origin INTEGER,
          made INTEGER DEFAULT 0, scored INTEGER DEFAULT 0, expired INTEGER DEFAULT 0,
          selected_error REAL DEFAULT 0, blend_error REAL DEFAULT 0);
        INSERT OR IGNORE INTO totals(horizon) VALUES (900),(1800);
        CREATE TABLE IF NOT EXISTS predictions(
          origin INTEGER, horizon INTEGER, route TEXT, direction TEXT, cohort TEXT,
          target INTEGER, issued_ts INTEGER, selected REAL, blend REAL,
          settled_ts INTEGER, actual REAL,
          PRIMARY KEY(origin,horizon,route,direction),
          CHECK(issued_ts>=origin AND issued_ts<target AND target=origin+horizon),
          CHECK(settled_ts IS NULL OR settled_ts>=target)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS due ON predictions(target) WHERE settled_ts IS NULL;
    """)


def _settle(db, source, now, fresh):
    due = db.execute("""SELECT origin,horizon,route,direction,cohort,target,selected,blend
                        FROM predictions WHERE settled_ts IS NULL AND target<=?""", (now,)).fetchall()
    for origin, horizon, route, direction, cohort, target, selected, blend in due:
        actual = _value(source, target, route, direction, json.loads(cohort), fresh)
        if actual is None and now < target + GRACE:
            continue
        db.execute("""UPDATE predictions SET settled_ts=?,actual=?
                      WHERE origin=? AND horizon=? AND route=? AND direction=? AND settled_ts IS NULL""",
                   (now, actual, origin, horizon, route, direction))
        if actual is None:
            db.execute("UPDATE totals SET expired=expired+1 WHERE horizon=?", (horizon,))
        else:
            db.execute("""UPDATE totals SET scored=scored+1,selected_error=selected_error+?,
                          blend_error=blend_error+? WHERE horizon=?""",
                       (abs(selected - actual), abs(blend - actual), horizon))
    db.execute("DELETE FROM predictions WHERE origin<? AND settled_ts IS NOT NULL", (now - DAY,))


def _published(db, source, report_path, now, fresh):
    """Issue only the forecasts a visitor could actually have seen."""
    public = json.loads((report_path.parent / "public" / "summary.json").read_bytes())
    origin = public["feature_cutoff_ts"]
    if not (public["schema"] == TEMPORAL and public["readiness"]["public_forecasts_ready"] is True
            and type(origin) is int and origin % 300 == 0 and origin <= public["generated_ts"] <= now
            and now < min(origin + 600, public["valid_until_ts"])
            and 0 < len(public["forecasts"]) <= MAX_BATCH):
        return "unavailable"
    previous = db.execute("SELECT max(last_origin) FROM totals").fetchone()[0]
    if previous is not None and previous >= origin:
        return "already_recorded"
    report = json.loads(report_path.read_bytes())
    if not (report["schema"] == TEMPORAL and report["readiness"]["public_forecasts_ready"] is True
            and public["evaluation_cutoff_ts"] == report["cutoff_ts"]
            and origin - 6 * 3600 <= report["cutoff_ts"] <= origin):
        return "unavailable"
    groups = {(g["route_id"], g["direction"]): g for g in report["groups"] if g.get("ready")}
    pairs = {}
    for f in public["forecasts"]:
        route, direction, horizon = f["route_id"], f["direction"], f["horizon_seconds"]
        target = origin + horizon
        selected = f["predicted_proxy_seconds"]
        group = groups.get((route, direction))
        if not (group and horizon in HORIZONS and f["origin_ts"] == origin and f["target_ts"] == target
                and now < target and _number(selected)):
            continue
        cohort = group["cohort_platform_ids"]
        encoded = json.dumps(cohort, separators=(",", ":"))
        signature = hashlib.sha256(encoded.encode()).hexdigest()
        if not (1 <= len(cohort) <= 3 and len(set(cohort)) == len(cohort)
                and f["paired_platform_count"] == len(cohort) and f["cohort_coverage_fraction"] == 1
                and signature == group["cohort_sha256"] == f["cohort_sha256"]):
            continue
        if not any(h["horizon_seconds"] == horizon and h["ready"]
                   and h["selected_algorithm_from_validation"] == f["algorithm"]
                   for h in group["horizons"]):
            continue
        current = _value(source, origin, route, direction, cohort, fresh)
        if current is None:
            continue
        prior = _value(source, target - DAY, route, direction, cohort, fresh)
        blend = current if prior is None else (current + prior) / 2
        pairs[horizon, route, direction] = (origin, horizon, route, direction, encoded, target, now, selected, blend)
    if not pairs:
        return "unavailable"
    db.executemany("""INSERT INTO predictions(origin,horizon,route,direction,cohort,target,issued_ts,selected,blend)
                      VALUES (?,?,?,?,?,?,?,?,?)""", pairs.values())
    for h in HORIZONS:
        made = sum(key[0] == h for key in pairs)
        if made:
            db.execute("""UPDATE totals SET made=made+?,start_ts=coalesce(start_ts,?),last_origin=?
                          WHERE horizon=?""", (made, now, origin, h))
    return "recorded"


def _report(db=None, inputs="unavailable"):
    result = {}
    started = []
    for h in HORIZONS:
        made, scored, expired, sel, mix, start = (0, 0, 0, 0, 0, None) if db is None else db.execute(
            "SELECT made,scored,expired,selected_error,blend_error,start_ts FROM totals WHERE horizon=?", (h,)
        ).fetchone()
        if start is not None:
            started.append(start)
        result[str(h // 60)] = dict(
            made=made, scored=scored, expired=expired, pending=made - scored - expired, start_ts=start,
            selected_mae=round(sel / scored, 4) if scored else None,
            blend_mae=round(mix / scored, 4) if scored else None,
        )
    status = "ready" if all(x["scored"] for x in result.values()) else "collecting"
    return dict(schema=SCHEMA, start_ts=min(started, default=None), input_status=inputs,
                status="unavailable" if inputs == "unavailable" else status, horizons_minutes=result)


def update(state: Path, features: Path, report_path: Path, now: int) -> dict:
    """Advance a bounded private ledger, returning only cumulative paired counts and MAE."""
    try:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(state / "shadow-gaps.sqlite3", timeout=3)) as db:
            _ledger(db)
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    with _features(features) as source:
                        fresh = {}
                        _settle(db, source, now, fresh)
                        try:
                            inputs = _published(db, source, report_path, now, fresh)
                        except INPUT_ERRORS:
                            inputs = "unavailable"
                return _report(db, inputs)
            except INPUT_ERRORS + (sqlite3.Error,):
                return _report(db)
    except INPUT_ERRORS + (sqlite3.Error,):
        return _report()
