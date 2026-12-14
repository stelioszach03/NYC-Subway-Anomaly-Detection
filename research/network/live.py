"""Separate ledger for a calendar model on additional lines. Shared feature snapshot only."""

import hashlib
import json
import sqlite3
import time
from contextlib import closing

import numpy as np

from .clock import ClockModel, VERSION, NAMES
from ..monitor.serve import MAX_AGE, snapshot, ledger, issue, settle, report, SCHEMA

EXPECTED = "5ce03e2c7eaaebb4c8cd12179c3bd98b10c2a47f5168cc6f4348ca05b5c85f86"


def process(source, db, model, t, clock=time.time):
    now = int(clock())
    settle(db, source, now, VERSION, model.routes, retain=8 * 3600)
    result = dict(
        schema=SCHEMA, model=VERSION, status="withheld", origin_ts=t, generated_ts=now, valid_until_ts=now, forecasts=[]
    )
    if t and 0 <= now - t < MAX_AGE and t >= model.start:
        current = snapshot(source, t, model.routes)
        if current:
            values = model.forecast(t, current)
            issued = int(clock())
            if 0 <= issued - t < MAX_AGE:
                issue(db, model, values, t, issued, VERSION)
                for i in np.flatnonzero(np.isfinite(values["current"])):
                    line, stop = str(model.node_id[i]).split(":")
                    result["forecasts"].append(
                        dict(
                            route_id=line,
                            stop_id=stop,
                            horizon_min=30,
                            target_ts=t + 1800,
                            forecast_sec=round(float(values["prediction"][i, 1]), 1),
                            lower_sec=round(float(values["lower"][i, 1]), 1),
                            upper_sec=round(float(values["upper"][i, 1]), 1),
                            method=NAMES[model.choices[i, 1]],
                        )
                    )
                if result["forecasts"]:
                    result.update(status="ready", generated_ts=issued, valid_until_ts=t + MAX_AGE)
    result["evaluation"] = report(db, VERSION)
    return result


def supplement(source, archive, path, origin):
    if hashlib.sha256(archive.read_bytes()).hexdigest() != EXPECTED:
        raise ValueError("Unexpected calendar file")
    model = ClockModel(archive)
    with closing(sqlite3.connect(path, timeout=2)) as db:
        ledger(db, VERSION)
        with db:
            result = process(source, db, model, origin)
            if len(json.dumps(result, separators=(",", ":"), allow_nan=False).encode()) > 256 * 1024:
                raise ValueError("Excessive network output")
    return result
