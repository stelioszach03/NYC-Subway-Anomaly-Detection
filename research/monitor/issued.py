"""Export timestamped pairs whose target was available after the decision."""

import json
import sqlite3
from pathlib import Path


def issued(file, start, cutoff):
    db = sqlite3.connect(Path(file).resolve().as_uri() + "?mode=ro", uri=True, timeout=4)
    db.execute("PRAGMA query_only=ON")
    data = []
    for o, h, r, d, st, target, t, v, b, settled, a in db.execute(
        "select origin,horizon,route,direction,cohort,target,issued_ts,selected,blend,settled_ts,actual from predictions "
        "where origin>=? and settled_ts<=? and actual is not null order by origin, route, direction, horizon",
        (start, cutoff),
    ):
        if r not in ("1", "4", "7", "L") or d not in ("platform:N", "platform:S"):
            continue
        if not (o <= t < target == o + h <= settled <= cutoff and h in (900, 1800)):
            raise ValueError("Invalid time order")
        data.append(
            dict(
                origin_ts=o,
                issued_ts=t,
                target_ts=target,
                route_id=r,
                direction=d[-1],
                horizon_min=h // 60,
                forecast_sec=round(v, 3),
                actual_sec=round(a, 3),
                blend_sec=round(b, 3),
                platform_count=len(json.loads(st)),
            )
        )
    db.close()
    return dict(schema="mta-issued-v1", rows=data)


if __name__ == "__main__":
    import sys

    print(json.dumps(issued(sys.argv[1], int(sys.argv[2]), int(sys.argv[3])), separators=(",", ":")))
