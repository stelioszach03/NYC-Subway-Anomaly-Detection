"""Strict schema, provenance, adjacency and mask checks for the derived arrays."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import zipfile

import numpy as np

FINGERPRINT = "82d25d442048440b8caac02180b6d4494f89cff97698c72167e3e06b2526ce28"
LINK_HASH = "3ac50b1e878e645305d52d223081b18cb0d9fcd063078cf1f99b99af2bf42e31"
SHAPE = (20160, 214)
COLUMNS = {
    "ts": ("<i8", (20160,)),
    "spacing": ("<f4", SHAPE),
    "mask": ("|b1", SHAPE),
    "node_id": ("<U6", (214,)),
    "route": ("<U1", (214,)),
    "station": ("<U4", (214,)),
    "direction": ("<U1", (214,)),
    "edge_index": ("<i8", (2, 208)),
    "train_end": ("<i8", ()),
    "val_end": ("<i8", ()),
    "calibration_end": ("<i8", ()),
}
ROUTES = {"1", "4", "7", "L"}


def check(condition, text):
    if not condition:
        raise ValueError(text)


def station(code):
    return type(code) is str and re.fullmatch(r"[0-9A-Z]{3}[NS]", code) is not None


def validate_inputs(graph_path: Path, links_path: Path):
    with zipfile.ZipFile(graph_path) as pack:
        check(
            pack.namelist() == [c + ".npy" for c in COLUMNS] and not pack.comment, "Unexpected archive member"
        )
        for part in pack.infolist():
            check(not part.comment and part.file_size <= 18_000_000, "Invalid member size or annotations")
    with np.load(graph_path, allow_pickle=False) as file:
        data = {name: file[name] for name in COLUMNS}
    for key, (dtype, shape) in COLUMNS.items():
        check(data[key].dtype == np.dtype(dtype) and data[key].shape == shape, "Unexpected array schema")
    ts, y, valid = data["ts"], data["spacing"], data["mask"]
    check(np.array_equal(ts, np.arange(1791158400, 1797206400, 300)), "Incomplete UTC grid")
    check(
        [data[f].item() for f in ("train_end", "val_end", "calibration_end")]
        == [1794787200, 1795392000, 1795996800],
        "Changed time boundaries",
    )
    check(
        valid.sum() == 4129518 and np.array_equal(valid, np.isfinite(y)) and np.isnan(y[~valid]).all(),
        "Missingness mismatch",
    )
    observed = y[valid]
    check(
        (observed >= 0).all() and (observed <= 3600).all() and (observed % 1 == 0).all(), "Invalid gap seconds"
    )
    check((valid[ts < data["train_end"]].mean(0) >= 0.7).all(), "Coverage rule mismatch")
    nodes = {}
    for j, (name, line, stop, direction) in enumerate(
        zip(data["node_id"], data["route"], data["station"], data["direction"])
    ):
        check(
            station(str(stop)) and line in ROUTES and direction == stop[-1] and name == line + ":" + stop,
            "Unexpected platform metadata",
        )
        nodes[line, stop] = j
    check(len(nodes) == 214, "Duplicate platforms")
    raw = links_path.read_bytes()
    check(hashlib.sha256(raw).hexdigest() == LINK_HASH, "Unexpected link source")
    links = json.loads(raw)
    check(set(links) == {"sources", "observed"} and len(links["observed"]) == 350, "Invalid topology schema")
    check(
        [x[0] for x in links["sources"]] == ["2026-10-05", "2026-10-06"]
        and all(len(x) == 2 and re.fullmatch("[a-f0-9]{64}", x[1]) for x in links["sources"]),
        "Source days changed",
    )
    total = Counter()
    for r, a, b, n in links["observed"]:
        check(
            r in ROUTES
            and station(a)
            and station(b)
            and a[-1] == b[-1]
            and a != b
            and type(n) is int
            and n > 0,
            "Invalid transition record",
        )
        total[r, a] += n
    edges = [
        (nodes[r, a], nodes[r, b])
        for r, a, b, n in links["observed"]
        if (r, a) in nodes and (r, b) in nodes and n >= 100 and n * 10 >= total[r, a]
    ]
    check(len(set(edges)) == 208 and np.array_equal(np.array(edges).T, data["edge_index"]), "Topology mismatch")
    check(len(np.unique(data["edge_index"])) == len(nodes), "Isolated platforms")
    digest = hashlib.sha256()
    for x in data.values():
        digest.update(x.tobytes())
    check(digest.hexdigest() == FINGERPRINT, "Unexpected feature values")
    return data


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    f = p.parse_args().folder
    validate_inputs(f / "graph.npz", f / "links.json")
    print(
        "Passed derived input schema, fingerprint, 214 platform IDs, 350 transitions and 208 directed edge checks."
    )
