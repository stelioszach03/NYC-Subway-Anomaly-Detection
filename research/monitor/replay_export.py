"""Reconstruct disjoint archived views from a held-out graph study, one day per file."""

from datetime import datetime, timedelta
from pathlib import Path
import csv
import json
import sys
from zoneinfo import ZoneInfo
import numpy as np

NY = ZoneInfo("America/New_York")
ROUTES = ("1", "4", "7", "L")
LABELS = {
    "persistence": "Last estimate",
    "daily": "Previous day",
    "weekly": "Previous week",
    "blend": "Equal blend",
    "historical": "Historical median",
    "temporal": "Temporal only",
    "stgcn": "STGCN",
    "dcrnn": "Diffusion GRU",
    "wave_fixed": "Fixed graph WaveNet",
    "graph_wavenet": "Graph WaveNet",
}
SIMPLE = ("persistence", "daily", "weekly", "blend", "historical")


def write(path, obj):
    path.write_text(json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n")


def results(d):
    rows = []
    for h, a in d["horizons_minutes"].items():
        base = min(SIMPLE, key=lambda k: a["models"][k]["validation_mae"])
        for key, stats in sorted(a["models"].items(), key=lambda entry: entry[1]["mae"]):
            rows.append(
                dict(
                    name=LABELS[key],
                    horizon_min=int(h),
                    mae_sec=stats["mae"],
                    rmse_sec=stats["rmse"],
                    n=a["n"],
                    selected=key == a["chosen"],
                    coverage_90=stats["interval_coverage"],
                    simple=key in SIMPLE,
                    reference=key == base,
                    model_id=key,
                    validation_mae_sec=stats["validation_mae"],
                )
            )
    return dict(
        schema="mta-graph-results-v1",
        scope="Lines 1, 4, 7 and L · 14 test days · 5-minute snapshots",
        nodes=d["nodes"],
        edges=d["directed_edges"],
        start_ts=1795996800,
        end_ts=1797206400,
        rows=rows,
        details_url="data/mta-scan-study.pdf",
        data_url="data/graph-slices.csv",
    )


def receipts(data, t):
    covered = {ts for ts, _, n in data["bins"] if n > 0}
    if not all(i in covered for i in range(t, t + 1801, 300)):
        return None
    out = {}
    for ts, created, kind, routes, _ in data["events"]:
        if t < ts <= t + 1800:
            for r in routes:
                if r not in out or out[r][0] > ts:
                    out[r] = (ts, kind or "Service notice", created)
    return out


def safe(x, digits=1):
    return round(float(x), digits) if np.isfinite(x) else None


def make(d, stops_path, out):
    out.mkdir(parents=True, exist_ok=True)
    p = dict(np.load(d / "graph/predictions.npz", allow_pickle=False))
    r = dict(np.load(d / "graph/risk-values.npz", allow_pickle=False))
    g = json.loads((d / "graph/graph-summary.json").read_text())
    notes = json.loads((d / "raw/notices.json").read_text())
    with stops_path.open() as f:
        stops = {x["stop_id"]: x for x in csv.DictReader(f)}
    if not (p["horizons"][1] == 30 and g["horizons_minutes"]["30"]["chosen"] == p["chosen"][1]):
        raise ValueError("Unexpected method")
    write(out / "history-results.json", results(g))
    write(out / "issued.json", json.loads((d / "raw/issued.json").read_text()))
    (out / "graph-slices.csv").write_bytes((d / "graph/graph-slices.csv").read_bytes())
    days = []
    ix = {int(t): i for i, t in enumerate(p["ts"])}
    nodes = np.where(p["direction"] == "N")[0]
    feature = p["current"]
    for offset in range(6):
        start = datetime(2026, 12, 7, tzinfo=NY) + timedelta(days=offset)
        day = start.date().isoformat()
        frames = []
        for t in range(int(start.timestamp()), int(start.timestamp()) + 86400, 1800):
            i = ix[t]
            first = receipts(notes, t)
            points = []
            for j in nodes:
                now = feature[i, j]
                if not np.isfinite(now):
                    continue
                station = stops[p["station"][j]]
                route = str(p["route"][j])
                prior = feature[i - 12 : i, j]
                prior = prior[np.isfinite(prior)]
                if len(prior) < 6:
                    continue
                ref = float(np.median(prior))
                delta = float(now) - ref
                mad = float(np.median(np.abs(prior - ref)))
                surprise = abs(delta) / max(60, 1.4826 * mad)
                score = min(1.0, surprise / 4)
                label = (
                    "Matches the prior-hour median"
                    if not delta
                    else f"{round(abs(delta))} s {'above' if delta > 0 else 'below'} the prior-hour median"
                )
                notice = first.get(route) if first is not None else None
                actual = safe(p["actual"][i, j, 1]) if p["eligible"][i, j, 1] else None
                points.append(
                    dict(
                        stop_id=station["stop_id"],
                        stop_name=station["stop_name"],
                        route_id=route,
                        lat=float(station["lat"]),
                        lon=float(station["lon"]),
                        headway_sec=int(now),
                        predicted_headway_sec=ref,
                        anomaly_score=round(score, 4),
                        reasons=[label],
                        forecast_sec=safe(p["prediction"][i, j, 1]),
                        actual_sec=actual,
                        horizon_min=30,
                        lower_sec=safe(p["lower"][i, j, 1]),
                        upper_sec=safe(p["upper"][i, j, 1]),
                        notice=None if first is None else bool(notice),
                        notice_label=notice[1] if notice else None,
                        notice_ts=notice[0] if notice else None,
                        notice_created_ts=notice[2] if notice else None,
                        risk=safe(r["risk"][i, j], 4),
                        gap_threshold_sec=safe(r["threshold"][i, j]),
                        origin_threshold_sec=safe(r["origin_threshold"][i, j]),
                        recovery_min=safe(r["recovery"][i, j], 0),
                    )
                )
            focus = max(
                points,
                key=lambda x: (x["headway_sec"] - x["predicted_headway_sec"]) / max(60, x["predicted_headway_sec"]),
                default=None,
            )
            frames.append(dict(ts=t, points=points, focus_stop_id=focus["stop_id"] if focus else None))
        file = f"history-{day}.json"
        write(out / file, dict(frames=frames))
        days.append(dict(day=day, file=file, frames=len(frames)))
        print(
            day,
            len(frames),
            sum(len(f["points"]) for f in frames),
            sum(1 for f in frames if any(pt["notice"] for pt in f["points"])),
            (out / file).stat().st_size,
        )
    write(
        out / "history.json",
        dict(
            schema="mta-history-v1",
            scope="Archived estimates for N platforms on lines 1, 4, 7 and L. Forecasts were reconstructed offline. Times are local to New York.",
            model=LABELS[p["chosen"][1]],
            days=days,
        ),
    )


if __name__ == "__main__":
    make(*map(Path, sys.argv[1:]))
