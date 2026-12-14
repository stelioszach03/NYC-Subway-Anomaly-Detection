"""Stream bounded historical features from the read-only MTA-Scan store as gzip JSONL."""

import argparse
from contextlib import closing
import gzip
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from datetime import datetime, timezone
from collections import Counter

LINES = ("1", "4", "7", "L")
START = int(datetime(2026, 10, 5, tzinfo=timezone.utc).timestamp())
STOP = START + 70 * 86400


def edges(base):
    import pyarrow.parquet as pq

    validated = []
    counts = Counter()
    for day in ("2026-10-05", "2026-10-06"):
        folder = base / day
        file = folder / "observations.parquet"
        metadata = json.loads((folder / "manifest.json").read_text())
        with file.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != metadata["sha256"]:
                raise ValueError("Unexpected source archive")
        parquet = pq.ParquetFile(file)
        if parquet.metadata.num_rows != metadata["rows"]:
            raise ValueError("Unexpected archive size")
        previous = None
        for batch in parquet.iter_batches(
            batch_size=32768,
            columns=["route_id", "stop_id", "poll_id", "trip_id", "record_type", "arrival_ts", "departure_ts"],
            use_threads=False,
        ):
            import pyarrow as pa
            import pyarrow.compute as pc

            selected = batch.filter(pc.is_in(batch.column(0), value_set=pa.array(LINES)))
            for r, k, p, t, kind, a, d in zip(*(col.to_pylist() for col in selected.columns)):
                if kind != "trip_stop_update" or not t or not k or k[-1] not in "NS":
                    previous = None
                    continue
                if previous and previous[:3] == (r, p, t):
                    prev_k, prev_t = previous[3:]
                    if prev_k != k and prev_k[-1] == k[-1] and (a or d) and prev_t and 0 < (a or d) - prev_t <= 900:
                        counts[(r, prev_k, k)] += 1
                previous = (r, p, t, k, d or a)
        validated.append([day, metadata["sha256"]])
    return dict(sources=validated, observed=[[r, a, b, n] for (r, a, b), n in sorted(counts.items())])


def export(db_file, output, routes=LINES):
    uri = db_file.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=4)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        end = START
        while end < STOP:
            cutoff = end + 86400
            valid = set()
            with db:
                db.execute("BEGIN")
                for ts, md in db.execute(
                    "SELECT window_end,metadata_json FROM windows WHERE window_end>=? AND window_end<? ORDER BY window_end",
                    (end, cutoff),
                ):
                    info = json.loads(md)
                    polls = info["source_polls"]
                    if (
                        info["complete_fresh_feed_coverage"]
                        and len(polls) == 8
                        and all(ts - 300 < x["available_ts"] <= ts for x in polls)
                    ):
                        valid.add(ts)
                output.write((json.dumps(["fresh", sorted(valid)]) + "\n").encode())
                for route in routes:
                    for suffix in ("N", "S"):
                        for ts, raw in db.execute(
                            "SELECT window_end,payload_gzip FROM series WHERE route_id=? AND direction=? AND window_end>=? AND window_end<? ORDER BY window_end",
                            (route, "platform:" + suffix, end, cutoff),
                        ):
                            if ts not in valid:
                                continue
                            group = json.loads(gzip.decompress(raw))
                            spacing = group["platform_spacing_seconds"]
                            if any(not k.endswith(suffix) or not (0 <= v <= 3600) for k, v in spacing.items()):
                                raise ValueError("Bad record")
                            output.write(
                                (
                                    json.dumps([ts, route, spacing], sort_keys=True, separators=(",", ":")) + "\n"
                                ).encode()
                            )
            end = cutoff


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("job", choices=["edges", "windows"])
    cli.add_argument("source", type=Path)
    args = cli.parse_args()
    if args.job == "edges":
        print(json.dumps(edges(args.source)))
    else:
        with gzip.GzipFile(fileobj=sys.stdout.buffer, mode="wb", mtime=0, compresslevel=3) as out:
            export(args.source, out)
