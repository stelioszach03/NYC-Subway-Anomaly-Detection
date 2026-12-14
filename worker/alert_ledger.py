"""Compact first-receipt ledger for the official subway service-alert feed.

Run with python -m worker.alert_ledger. Uses the existing, read-only raw archive.
An event records the first eligible observation of a message ID. It does not
identify when an incident occurred, or whether it affected a particular stop.
"""

import argparse
from contextlib import closing
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time

from worker.service_alerts import MAX_AGE, MAX_FEED_BYTES, active_interval, decode

BIN = 300
TAIL = 120
DAY = 86400
RETENTION = 90 * DAY
MAX_POLLS = 10080
MAX_DB = 32 * 1024**2
MAX_EXPORT = 8 * 1024**2


def digest(ident):
    return hashlib.sha256(ident.encode("utf-8")).digest()


def setup(db):
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    db.execute(f"PRAGMA max_page_count={MAX_DB // page_size}")
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS checkpoint(
            id INTEGER PRIMARY KEY CHECK(id=1), first_end INTEGER, last_end INTEGER, seeded INTEGER);
        CREATE TABLE IF NOT EXISTS bins(
            end_ts INTEGER PRIMARY KEY, polls INTEGER NOT NULL, fresh INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS decoded(
            sha BLOB PRIMARY KEY, source_ts INTEGER NOT NULL, last_seen INTEGER NOT NULL) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS seen(
            key BLOB PRIMARY KEY, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, routes TEXT) WITHOUT ROWID;
    """)


def snapshot(source, sha, ts):
    # Fetch and close each statement before decompressing. A read transaction
    # over the whole bootstrap would block the collector's periodic commits.
    row = source.execute("SELECT source_ts, payload FROM snapshots WHERE sha=?", (sha,)).fetchone()
    if row is None:
        raise ValueError("Snapshot pruned during collection. Retry on next invocation.")
    with gzip.GzipFile(fileobj=io.BytesIO(row[1])) as stream:
        raw = stream.read(MAX_FEED_BYTES + 1)
    if len(raw) > MAX_FEED_BYTES or hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("Snapshot integrity check failed")
    source_ts, items = decode(raw, ts)
    if source_ts != row[0]:
        raise ValueError("Snapshot timestamp mismatch")
    return source_ts, items


def record_poll(source, db, ts, status, sha, eligible):
    if status == "error":
        return False
    if status not in ("ok", "stale") or not sha:
        raise ValueError("Unexpected poll metadata")
    key = bytes.fromhex(sha)
    previous = db.execute("SELECT source_ts FROM decoded WHERE sha=?", (key,)).fetchone()
    if previous:
        db.execute("UPDATE decoded SET last_seen=? WHERE sha=?", (ts, key))
        return status == "ok" and -30 <= ts - previous[0] <= MAX_AGE

    source_ts, items = snapshot(source, sha, ts)
    fresh = status == "ok" and -30 <= ts - source_ts <= MAX_AGE
    for item in items:
        if item["kind"] != "service_alert":
            continue
        routes = None
        if eligible and fresh and item["routes"] and active_interval(item["active_periods"], ts) is not None:
            routes = json.dumps(item["routes"], separators=(",", ":"))
        # A NULL route list is a permanent exclusion while this identity is
        # retained. Later revisions cannot upgrade it or extend its route set.
        db.execute(
            "INSERT INTO seen VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET last_seen=excluded.last_seen",
            (digest(item["id"]), ts, ts, routes),
        )
    db.execute("INSERT INTO decoded VALUES (?,?,?)", (key, source_ts, ts))
    return fresh


def ingest(source, db, end, deadline):
    previous = db.execute("SELECT first_end,last_end,seeded FROM checkpoint").fetchone()
    if previous and end < previous[1]:
        raise ValueError("Refusing to move the ledger backwards")
    if previous and end == previous[1]:
        return previous[:2]
    oldest = source.execute(
        "SELECT min(available_ts) FROM polls WHERE available_ts>=? AND available_ts<=?", (end - 7 * DAY, end)
    ).fetchone()[0]
    if oldest is None:
        return None
    floor = end - RETENTION
    first, last, seeded = previous or (0, 0, False)
    reset = not previous or oldest > last
    if reset:
        # Omit the partial initial interval and use the first fresh full
        # snapshot as baseline. Earlier revisions only exclude existing IDs.
        lower = ((oldest + BIN - 1) // BIN) * BIN
        if lower + BIN > end:
            return None
        if not previous or last <= floor:
            first = lower + BIN
        last, seeded = oldest - 1, False
        rows = source.execute(
            "SELECT DISTINCT alert_id FROM revisions WHERE first_seen<? AND alert_id GLOB 'lmm:alert:*'",
            (oldest,),
        ).fetchall()
        db.executemany(
            "INSERT OR IGNORE INTO seen VALUES (?,?,?,NULL)", ((digest(r[0]), oldest - 1, oldest - 1) for r in rows)
        )
    else:
        lower = last
    first = max(first, floor + BIN)
    polls = source.execute(
        "SELECT available_ts,status,sha FROM polls WHERE available_ts>? AND available_ts<=? "
        "ORDER BY available_ts,id LIMIT ?",
        (last, end, MAX_POLLS + 1),
    ).fetchall()
    if len(polls) > MAX_POLLS:
        raise ValueError("Source exceeds the bounded archive size")
    db.execute("DELETE FROM bins WHERE end_ts<=?", (floor,))
    db.execute("DELETE FROM seen WHERE last_seen<=?", (floor,))
    db.execute("DELETE FROM decoded WHERE last_seen<=?", (floor,))
    counts = {}
    for ts, status, sha in polls:
        if time.monotonic() > deadline:
            raise TimeoutError("Alert ledger time budget exceeded")
        fresh = record_poll(source, db, ts, status, sha, seeded and ts > lower)
        seeded = seeded or fresh
        if ts > lower:
            bucket = counts.setdefault(((ts + BIN - 1) // BIN) * BIN, [0, 0])
            bucket[0] += 1
            bucket[1] += int(fresh)
    db.executemany("INSERT INTO bins VALUES (?,?,?)", ((t, *v) for t, v in counts.items()))
    db.execute("INSERT OR REPLACE INTO checkpoint VALUES (1,?,?,?)", (first, end, int(seeded)))
    return first, end


def report(db, bounds, now):
    first, last = bounds
    bins = [list(row) for row in db.execute("SELECT end_ts,polls,fresh FROM bins ORDER BY end_ts")]
    events = []
    budget = MAX_EXPORT - 128 - 32 * len(bins)
    for ts, key, routes in db.execute(
        "SELECT first_seen,key,routes FROM seen WHERE routes IS NOT NULL AND first_seen>? AND first_seen<=? "
        "ORDER BY first_seen,key",
        (first - BIN, last),
    ):
        budget -= 90 + len(routes)
        if budget < 0:
            raise ValueError("Receipt export exceeds size bound")
        events.append([ts, key.hex(), json.loads(routes)])
    return dict(generated_ts=now, first_end=first, last_end=last, bins=bins, events=events)


def publish(study, data):
    study.mkdir(mode=0o755, exist_ok=True)
    study.chmod(0o755)
    tmp = study / "receipts.json.tmp"
    with tmp.open("wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    tmp.chmod(0o644)
    tmp.replace(study / "receipts.json")


def run_once(source, state, *, now=None):
    now = int(time.time() if now is None else now)
    end = ((now - TAIL) // BIN) * BIN
    state = Path(state)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if shutil.disk_usage(state).free < 256 * 1024**2:
        raise OSError("Ledger disk space reserve reached")
    with (state / "ledger.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        path = state / "ledger.sqlite3"
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        uri = Path(source).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as raw, closing(sqlite3.connect(path)) as db:
            raw.execute("PRAGMA query_only=ON")
            setup(db)
            with db:
                bounds = ingest(raw, db, end, time.monotonic() + 240)
                if not bounds:
                    return None
                result = report(db, bounds, now)
                data = (json.dumps(result, separators=(",", ":")) + "\n").encode()
                if len(data) > MAX_EXPORT:
                    raise ValueError("Receipt export exceeds size bound")
        publish(state / "study", data)
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    result = run_once(args.source, args.state)
    print(
        json.dumps(
            {"events": len(result["events"]), "bins": len(result["bins"]), "last_end": result["last_end"]}
            if result
            else {"status": "skipped"}
        )
    )
