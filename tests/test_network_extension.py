import json
import sqlite3
from pathlib import Path
import numpy as np
import pytest
from research.network.clock import ClockModel, slot, predict, VERSION
from research.network.study import radius
from research.network.live import process
from research.network.stops import compare
from research.monitor.serve import ledger
from test_platform_forecast import feeds, ORIGIN

BASE = Path(__file__).resolve().parents[1] / "artifacts/network-study"


def test_models():
    m = ClockModel(BASE / "clock.npz")
    assert len(m.node_id) == 908 and len(m.routes) == 19 and not set(m.routes).intersection(("1", "4", "7", "L"))
    assert (m.history >= 0).all()
    with pytest.raises(ValueError):
        m.forecast(ORIGIN - 300, {})
    assert np.isnan(m.forecast(ORIGIN, {})["prediction"]).all()
    pred = m.forecast(ORIGIN, {m.node_id[1]: 0})
    assert np.isfinite(pred["prediction"]).sum() == 2
    assert slot(ORIGIN) != slot(ORIGIN + 1800)
    assert radius(np.arange(1, 100)) == 90
    assert list(predict(np.array([100, 100, 100]), np.array([200, 200, 200]), np.arange(3))) == [100, 200, 175]


def test_calendar_prospective_pairs_and_stale():
    import gzip

    src = sqlite3.connect(":memory:")
    src.executescript("""create table windows(window_end integer primary key,metadata_json text);
        create table series(route_id text,direction text,window_end integer,payload_gzip blob);""")
    db = sqlite3.connect(":memory:")
    ledger(db, VERSION)
    m = ClockModel(BASE / "clock.npz")
    key = next(k for k in m.node_id if k.endswith("N"))
    route, sid = key.split(":")
    for t in [ORIGIN, ORIGIN + 900, ORIGIN + 1800]:
        feeds(src, t)
        blob = gzip.compress(json.dumps(dict(platform_spacing_seconds={sid: 250})).encode())
        src.execute("insert into series values (?,?,?,?)", (route, "platform:N", t, blob))
    for _ in range(2):
        result = process(src, db, m, ORIGIN, lambda: ORIGIN + 100)
        assert result["evaluation"]["30"]["made"] == 1 and result["forecasts"][0]["stop_id"] == sid
    assert process(src, db, m, ORIGIN, lambda: ORIGIN + 610)["status"] == "withheld"
    result = process(src, db, m, ORIGIN + 1800, lambda: ORIGIN + 1900)
    assert result["evaluation"]["30"]["scored"] == 1 and result["evaluation"]["15"]["scored"] == 1
    assert result["evaluation"]["30"]["persistence_mae_sec"] == 0


def test_matched_stops():
    rows = [(100, "1", "a", "b", 120), (110, "1", "a", "b", 100), (160, "1", "b", "c", 90), (99, "1", "d", "a", 90)]
    totals = compare(rows, {"a": (150, 160), "b": (280, 285), "d": (80, 95)})["all"]
    assert totals["matched"] == 1 and totals["mae"] == 10 and totals["bias"] == -10
    assert totals["candidate_pairs"] == 3 and totals["already_reported"] == totals["missing_report"] == 1


def test_counts():
    data = json.loads((BASE / "results.json").read_text())
    for h, v in data["summary"].items():
        assert v["n"] == sum(e["horizons"][h]["n"] for e in data["lines"])
        assert v["mae"] == pytest.approx(v["absolute_error"] / v["n"])
    reports = json.loads((BASE / "stop-reports.json").read_text())["groups"]
    assert reports["all"]["matched"] == sum(reports[r]["matched"] for r in ["1", "4", "7", "L"])
