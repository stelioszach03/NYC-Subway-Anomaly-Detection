"""Fast offline tests of the released model, frozen risk map and live issue ledger."""

from pathlib import Path
import gzip
import sqlite3
import json
import numpy as np
import pytest
from research.monitor import serve, risk
from research.monitor.mercury import Mercury, extract, gtfs
from research.monitor.replay_export import receipts
from research.monitor.issued import issued

MODELS = Path(__file__).resolve().parents[1] / "artifacts/platform-study/model"
ORIGIN = 1797206400


def feeds(source, t, gap=240, shift=0):
    polls = [dict(feed=i, available_ts=t + shift, source_ts=t - 5, status="ok", freshness="fresh") for i in range(8)]
    meta = dict(source_polls=polls, complete_fresh_feed_coverage=True, window_end=t)
    source.execute("insert into windows values (?,?)", (t, json.dumps(meta)))
    blob = gzip.compress(json.dumps(dict(platform_spacing_seconds={"101N": gap, "103S": 300})).encode())
    source.execute("insert into series values ('1','platform:N',?,?)", (t, blob))


@pytest.fixture()
def state():
    source = sqlite3.connect(":memory:")
    source.executescript("""create table windows(window_end integer primary key,metadata_json text);
        create table series(route_id text,direction text,window_end integer,payload_gzip blob);""")
    db = sqlite3.connect(":memory:")
    serve.ledger(db)
    model, params = serve.load_model(MODELS)
    yield source, db, model, params
    source.close()
    db.close()


def test_origin_mask_and_ledger(state):
    source, db, *_ = state
    feeds(source, ORIGIN, 0)
    a = serve.process(*state, clock=lambda: ORIGIN + 60)
    assert a["status"] == "ready" and len(a["forecasts"]) == 1
    row = a["forecasts"][0]
    assert row["stop_id"] == "101N" and row["lower_sec"] <= row["forecast_sec"] <= row["upper_sec"]
    assert 0 <= row["risk"] <= 1 and row["recovery_min"] is None
    assert a["evaluation"]["15"]["mae_sec"] is None
    assert db.execute("select count(*) from issues").fetchone()[0] == 2
    serve.process(*state, clock=lambda: ORIGIN + 90)
    assert db.execute("select count(*) from issues").fetchone()[0] == 2
    feeds(source, ORIGIN + 900, 378)
    serve.settle(db, source, ORIGIN + 899)
    assert serve.report(db)["15"]["pending"] == 1
    serve.settle(db, source, ORIGIN + 900)
    serve.settle(db, source, ORIGIN + 901)
    e = serve.report(db)
    assert e["15"]["scored"] == 1 and e["15"]["persistence_mae_sec"] == 378
    assert e["30"]["pending"] == 1
    serve.settle(db, source, ORIGIN + 5400)
    assert serve.report(db)["30"]["missing"] == 1 and serve.report(db)["30"]["mae_sec"] is None


def test_stale_late_and_response_in_future(state):
    source, db, model, _ = state
    feeds(source, ORIGIN - 300, shift=1)
    assert not serve.snapshot(source, ORIGIN - 300)
    feeds(source, ORIGIN)
    assert serve.process(*state, clock=lambda: ORIGIN + 600)["status"] == "withheld"
    clock = iter((ORIGIN + 599, ORIGIN + 600))
    assert serve.process(*state, clock=clock.__next__)["forecasts"] == []
    with pytest.raises(ValueError):
        serve.issue(db, model, {}, ORIGIN, ORIGIN - 1)
    with pytest.raises(ValueError):
        serve.issue(db, model, {}, ORIGIN, ORIGIN + 600)
    assert serve.report(db)["30"]["made"] == 0


def test_future_inputs_cannot_change_the_forecast(state):
    _, _, model, _ = state
    x = {ORIGIN: {"1:101N": 400}}
    a = model.rows(ORIGIN, x)
    x[ORIGIN + 1800] = {"1:101N": 800}
    assert len(a) == 2 and model.rows(ORIGIN, x) == a
    assert max(model.required_times(ORIGIN)) == ORIGIN


def test_digest_check(tmp_path):
    (tmp_path / "graph-weights.npz").write_bytes(b"wrong weights")
    with pytest.raises(ValueError, match="Unverified"):
        serve.load_model(tmp_path)


def test_monotone_probabilities():
    assert np.allclose(risk.pava([0, 2, 1, 0, 1], [1, 2, 2, 0, 1]), [0, 0.75, 0.75, 0.875, 1])
    with pytest.raises(ValueError):
        risk.pava([2], [1])
    with pytest.raises(ValueError):
        risk.pava([0], [0])


def test_first_return_fixed_reference_and_censoring():
    y = np.array([[500, 500, 500], [450, np.nan, 200], [250, 30, 100]], float)
    ref = np.array([[300] * 3, [800] * 3, [100] * 3], float)
    hi, dur, events = risk.times(y, ref)
    assert hi[0].all() and dur[0].tolist() == [2, 0, 1]
    assert events[0].tolist() == [True, False, True]
    assert risk.km(events[0], dur[0]) == 5
    assert risk.km(np.array([False]), np.array([12])) == 60


def test_notice_windows_require_complete_coverage():
    rows = {
        "bins": [(t, 1, 1) for t in range(0, 1801, 300)],
        "events": [(0, None, None, ["1"], []), (1800, 1759, "Delays", ["4"], [])],
    }
    assert receipts(rows, 0) == {"4": (1800, "Delays", 1759)}
    rows["bins"][3] = (900, 1, 0)
    assert receipts(rows, 0) is None


def test_mercury_timing_subset():
    msg = Mercury(created_at=123456, alert_type="Delays").SerializeToString()
    # Length-delimited extension 1001, parsed by the independent GTFS container.
    wire = bytes([0xCA, 0x3E, len(msg)]) + msg
    assert extract(gtfs.Alert.FromString(wire)).created_at == 123456
    assert extract(gtfs.Alert.FromString(wire + wire)) is None
    assert extract(gtfs.Alert()) is None


def test_replay_requires_pre_target_issuance(tmp_path):
    path = tmp_path / "issued.db"
    db = sqlite3.connect(path)
    db.execute(
        "create table predictions(origin,horizon,route,direction,cohort,target,issued_ts,selected,blend,settled_ts,actual)"
    )
    db.execute("""insert into predictions values (0,900,'1','platform:N','["101N"]',900,900,120,370,900,100)""")
    db.commit()
    db.close()
    with pytest.raises(ValueError, match="time order"):
        issued(path, 0, 1000)
