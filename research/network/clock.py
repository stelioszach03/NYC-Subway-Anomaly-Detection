"""A validation-selected timetable reference for platforms outside the graph study."""

from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

NY = ZoneInfo("America/New_York")
VERSION = "calendar-20261214-v1"
HORIZONS = (15, 30)
METHODS = ("last", "median", "blend")
NAMES = ("Last estimate", "Historical median", "75% median + 25% current")


def slot(t):
    local = datetime.fromtimestamp(int(t), NY)
    return 48 * int(local.weekday() >= 5) + 2 * local.hour + local.minute // 30


def predict(current, medians, choices):
    return np.where(choices == 0, current, np.where(choices == 1, medians, 0.75 * medians + 0.25 * current))


class ClockModel:
    horizons = HORIZONS

    def __init__(self, source):
        with np.load(source, allow_pickle=False) as z:
            self.node_id, self.history, self.choices, self.radius = (
                z[k] for k in ("nodes", "history", "choices", "radius")
            )
            self.start = int(z["start"])
        self.routes = tuple(sorted({n.split(":")[0] for n in self.node_id}))
        n = len(self.node_id)
        if (
            len(set(self.node_id)) != n
            or self.history.shape != (96, n)
            or self.choices.shape != (n, 2)
            or self.radius.shape != (4, n, 2)
            or not np.isin(self.choices, [0, 1, 2]).all()
            or not np.all((self.history >= 0) & (self.history <= 3600))
            or not np.all((self.radius >= 0) & (self.radius <= 3600))
        ):
            raise ValueError("Invalid calendar weights")

    def forecast(self, origin, observations):
        if origin < self.start or origin % 300:
            raise ValueError("Unqualified calendar origin")
        x = np.array([observations.get(k, np.nan) for k in self.node_id], float)
        m = self.history[[slot(origin + h * 60) for h in HORIZONS]].T
        p = predict(x[:, None], m, self.choices)
        p[~np.isfinite(x)] = np.nan
        r = self.radius[(slot(origin) % 48) // 12]
        return dict(current=x, prediction=p, lower=np.maximum(0, p - r), upper=np.minimum(3600, p + r))
