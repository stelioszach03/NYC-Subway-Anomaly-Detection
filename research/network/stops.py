"""Compare two-trip ETAs with later STOPPED_AT reports, from a read-only GTFS-RT archive.

Only aggregated counts and errors leave this process. No train identifiers are exported.
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
from statistics import mean, median

FIRST = int(datetime(2026, 12, 9, tzinfo=timezone.utc).timestamp())
LAST = FIRST + 4 * 86400
LINES = ("1", "4", "7", "L")


def compare(pairs, reports):
    errors = defaultdict(list)
    counts = defaultdict(Counter)
    seen = set()
    for when, line, one, two, delta in pairs:
        groups = (line, "all")
        if (one, two) in seen:
            continue
        seen.add((one, two))
        for group in groups:
            counts[group]["candidate_pairs"] += 1
        a, b = reports.get(one), reports.get(two)
        if not a or not b:
            reason = "missing_report"
        elif min(a[0], b[0]) <= when or min(a[1], b[1]) <= when:
            reason = "already_reported"
        elif b[0] <= a[0] or max(a[0], b[0]) > when + 3600:
            reason = "order_or_horizon"
        else:
            reason = "matched"
            for group in groups:
                errors[group].append(delta - (b[0] - a[0]))
        for group in groups:
            counts[group][reason] += 1
    return {
        group: dict(
            **c,
            mae=round(mean(map(abs, errors[group])), 2) if errors[group] else None,
            median_ae=median(map(abs, errors[group])) if errors[group] else None,
            bias=round(mean(errors[group]), 2) if errors[group] else None,
        )
        for group, c in sorted(counts.items())
    }


def load(db):
    from google.transit import gtfs_realtime_pb2 as gtfs

    reports, pairs = {}, []
    counted = Counter()
    # Bounded, independent half-day reads avoid holding a lock on the writer.
    for lo in range(FIRST - 43200, LAST + 43200, 43200):
        hi = min(lo + 43200, LAST + 7200)
        rows = db.execute(
            """SELECT observed_ts,metadata_json,p.sha256,s.payload_gzip FROM polls p
        JOIN snapshots s USING(sha256) WHERE observed_ts>=? AND observed_ts<? AND
        feed in ('1234567','L') AND status='ok' AND freshness='fresh' ORDER BY observed_ts,id""",
            (lo, hi),
        ).fetchall()
        for stamp, metadata, digest, blob in rows:
            available = json.loads(metadata).get("response_available_ts")
            if not available:
                continue
            raw = gzip.decompress(blob)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("Archive digest mismatch")
            packet = gtfs.FeedMessage.FromString(raw)
            if not -60 <= available - packet.header.timestamp <= 180 or packet.header.incrementality != 0:
                continue
            counted["fresh_polls"] += 1
            trips = defaultdict(dict)
            for entity in packet.entity:
                if entity.is_deleted:
                    continue
                if entity.HasField("vehicle"):
                    v = entity.vehicle
                    if v.current_status != gtfs.VehiclePosition.STOPPED_AT or not v.HasField("current_status"):
                        continue
                    if not (v.timestamp and -60 <= available - v.timestamp <= 180 and v.stop_id):
                        continue
                    trip = v.trip
                    if trip.route_id in LINES and trip.trip_id and trip.start_date:
                        key = (trip.route_id, v.stop_id, trip.start_date, trip.trip_id, trip.start_time)
                        reports.setdefault(key, (v.timestamp, available))
                    continue
                if not (entity.HasField("trip_update") and FIRST <= available < LAST):
                    continue
                update = entity.trip_update
                trip = update.trip
                if (
                    trip.route_id not in LINES
                    or not trip.trip_id
                    or not trip.start_date
                    or trip.schedule_relationship not in (0, 1, 2)
                ):
                    continue
                for row in update.stop_time_update:
                    sid = row.stop_id
                    if not sid.endswith(("N", "S")) or row.schedule_relationship not in (0, 3):
                        continue
                    arrival = row.arrival.time
                    if available <= arrival <= available + 3600:
                        key = (trip.route_id, sid, trip.start_date, trip.trip_id, trip.start_time)
                        g = trips[trip.route_id, sid]
                        g[key] = min(arrival, g.get(key, arrival))
            for (line, _), entries in trips.items():
                if len(entries) >= 2:
                    ((one, a), (two, b)) = sorted(entries.items(), key=lambda z: (z[1], z[0]))[:2]
                    if 60 <= b - a <= 3600:
                        pairs.append((available, line, one, two, b - a))
    return dict(start=FIRST, stop=LAST, **counted, unique_reports=len(reports), groups=compare(sorted(pairs), reports))


if __name__ == "__main__":
    arg = argparse.ArgumentParser()
    arg.add_argument("archive", type=Path)
    db = sqlite3.connect(arg.parse_args().archive.resolve().as_uri() + "?mode=ro", uri=True)
    print(json.dumps(load(db), indent=2))
