"""Local export of public message timing and line membership, no descriptions or IDs."""

from collections import Counter
import gzip
import hashlib
import json
import sqlite3
from pathlib import Path
from google.transit import gtfs_realtime_pb2 as gtfs
from .mercury import extract


def archive(ledger_path, archive_db, stop):
    ledger = json.loads(Path(ledger_path).read_bytes())
    db = sqlite3.connect(Path(archive_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    db.execute("PRAGMA query_only=ON")
    packets = {
        t: sha
        for t, sha in db.execute('select available_ts,sha from polls where status="ok" and available_ts<=?', (stop,))
    }
    classification = Counter()
    events = []
    for t, key, lines in ledger["events"]:
        if t > stop:
            continue
        created = kind = None
        stations = []
        if t in packets:
            payload = db.execute("SELECT payload FROM snapshots WHERE sha=?", (packets[t],)).fetchone()
            if payload:
                raw = gzip.decompress(payload[0])
                if hashlib.sha256(raw).hexdigest() != packets[t]:
                    raise ValueError("Digest mismatch")
                for ent in gtfs.FeedMessage.FromString(raw).entity:
                    if hashlib.sha256(ent.id.encode()).hexdigest() != key:
                        continue
                    info = extract(ent.alert)
                    if info:
                        created = info.created_at or None
                        kind = info.alert_type or None
                        stations = sorted({e.stop_id for e in info.affected_stations if e.stop_id})
                    break
        classification[kind or "unknown"] += 1
        events.append([t, created, kind, lines, stations])
    bins = [row for row in ledger["bins"] if row[0] <= stop]
    return dict(
        events=events,
        bins=bins,
        first=ledger["first_end"],
        last=min(ledger["last_end"], stop),
        type_counts=dict(classification),
    )


if __name__ == "__main__":
    import sys

    print(json.dumps(archive(sys.argv[1], sys.argv[2], int(sys.argv[3])), separators=(",", ":")))
