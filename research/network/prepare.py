"""Build independent additional-line inputs for the fixed October–December window."""

import gzip
import json
from pathlib import Path
import sys

import numpy as np

from ..monitor.export_graph import START, STOP, export
from ..monitor.build_graph import TRAIN

ROUTES = tuple("2 3 5 6 6X 7X A B C D E F FS G GS H J M N Q R SI SS W Z".split())


def main(path, output):
    seen = set()
    times = np.arange(START, STOP, 300)
    cols = {}
    with gzip.open(path, "rt") as src:
        for line in src:
            row = json.loads(line)
            if row[0] == "fresh":
                seen.update(row[1])
                continue
            t, route, values = row
            if not (START <= t < STOP and t in seen and route in ROUTES and t % 300 == 0):
                raise ValueError("Invalid origin")
            i = (t - START) // 300
            for station, gap in values.items():
                key = f"{route}:{station}"
                if key not in cols:
                    cols[key] = np.full(len(times), -1, dtype=np.int16)
                if cols[key][i] != -1 or not 0 <= gap <= 3600 or int(gap) != gap:
                    raise ValueError("Duplicate or invalid record")
                cols[key][i] = gap
    nodes = sorted(k for k, c in cols.items() if (c[times < TRAIN] >= 0).mean() >= 0.70)
    groups = {k.split(":")[0] for k in nodes}
    print(len(seen), len(nodes), len(cols), sorted(groups))
    out = Path(output)
    out.mkdir(exist_ok=True, parents=True)
    for group in sorted(groups):
        sub = [k for k in nodes if k.startswith(group + ":")]
        a = np.stack([cols[k] for k in sub], axis=1)
        print(group, len(sub), int((a >= 0).sum()))
        np.savez_compressed(out / (group + ".npz"), times=times, nodes=np.array(sub), gaps=a)


if __name__ == "__main__":
    if sys.argv[1] == "--export":
        with gzip.GzipFile(fileobj=sys.stdout.buffer, mode="wb", mtime=0, compresslevel=3) as out:
            export(Path(sys.argv[2]), out, ROUTES)
    else:
        main(*sys.argv[1:])
