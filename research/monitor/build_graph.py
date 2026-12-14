"""Build a regular platform tensor. All station selection uses training days."""

from pathlib import Path
import argparse
import gzip
import hashlib
import json
from collections import Counter, defaultdict
import numpy as np
from .export_graph import START, STOP, LINES

TRAIN = START + 42 * 86400
VAL = TRAIN + 7 * 86400
CAL = VAL + 7 * 86400
THRESHOLD = 0.70


def build(source, linkfile, out):
    ts = np.arange(START, STOP, 300, dtype=np.int64)
    data = defaultdict(lambda: np.full(len(ts), np.nan, np.float32))
    fresh = set()
    with gzip.open(source, "rt") as rows:
        for raw in rows:
            item = json.loads(raw)
            if item[0] == "fresh":
                fresh.update(item[1])
                continue
            t, route, values = item
            if not (START <= t < STOP and (t - START) % 300 == 0 and t in fresh and route in LINES):
                raise ValueError("Invalid timestamp or route")
            ix = (t - START) // 300
            for platform, gap in values.items():
                arr = data[(route, platform)]
                if np.isfinite(arr[ix]) or not (0 <= gap <= 3600):
                    raise ValueError("Duplicate or invalid spacing")
                arr[ix] = gap
    eligible = sorted(k for k, v in data.items() if np.isfinite(v[ts < TRAIN]).mean() >= THRESHOLD)
    print("nodes", len(eligible), "out of", len(data), Counter((k[0], k[1][-1]) for k in eligible))
    print("cutoffs", START, TRAIN, VAL, CAL, STOP)
    ix = {k: i for i, k in enumerate(eligible)}
    links = json.loads(Path(linkfile).read_text())
    observations = links["observed"]
    total = Counter()
    for r, a, b, n in observations:
        total[r, a] += n
    edges = []
    for r, a, b, n in observations:
        if (r, a) in ix and (r, b) in ix and n >= 100 and n >= 0.10 * total[r, a]:
            edges.append((ix[r, a], ix[r, b]))
    if not edges:
        raise ValueError("Missing training graph")
    print("edges", len(edges), "isolated", len(eligible) - len({i for e in edges for i in e}))
    values = np.stack([data[k] for k in eligible], axis=1)
    print("fresh bins", len(fresh), "valid obs", int(np.isfinite(values).sum()))
    arrays = dict(
        ts=ts,
        spacing=values,
        mask=np.isfinite(values),
        node_id=np.array([r + ":" + s for r, s in eligible]),
        route=np.array([r for r, s in eligible]),
        station=np.array([s for r, s in eligible]),
        direction=np.array([s[-1] for r, s in eligible]),
        edge_index=np.array(edges, dtype=np.int64).T,
        train_end=np.int64(TRAIN),
        val_end=np.int64(VAL),
        calibration_end=np.int64(CAL),
    )
    np.savez_compressed(out, **arrays)
    print("fingerprint", hashlib.sha256(b"".join(v.tobytes() for v in arrays.values())).hexdigest())


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("source", type=Path)
    cli.add_argument("links", type=Path)
    cli.add_argument("out", type=Path)
    args = cli.parse_args()
    build(args.source, args.links, args.out)
