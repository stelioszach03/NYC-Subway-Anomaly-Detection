import fcntl
import hashlib
import json
import sqlite3

import pytest
from google.transit import gtfs_realtime_pb2 as gtfs

from worker import alert_ledger as ledger
from worker.service_alerts import Archive, decode

T = 1_800_000_000


def message(name, routes=("A",), *, kind="alert", start=None, end=None):
    return name, routes, kind, start, end


def receipt(store, ts, *messages, source_ts=None, status="ok"):
    if status == "error":
        store.record(None, None, [], ts, status)
        return
    f = gtfs.FeedMessage()
    f.header.gtfs_realtime_version = "2.0"
    f.header.timestamp = ts if source_ts is None else source_ts
    for name, routes, kind, start, end in messages:
        entity = f.entity.add()
        entity.id = f"lmm:{kind}:{name}"
        entity.alert.header_text.translation.add(text="Private test headline", language="en")
        for route in routes:
            entity.alert.informed_entity.add(route_id=route)
        if start is not None or end is not None:
            period = entity.alert.active_period.add()
            if start is not None:
                period.start = start
            if end is not None:
                period.end = end
    raw = f.SerializeToString()
    stamp, items = decode(raw, ts)
    store.record(raw, stamp, items, ts, status)


def key(name):
    return hashlib.sha256(f"lmm:alert:{name}".encode()).hexdigest()


@pytest.fixture
def archive(tmp_path):
    store = Archive(tmp_path)
    try:
        yield store
    finally:
        store.close()


def run(archive, end):
    return ledger.run_once(archive.path, archive.path.parent / "private", now=end + 120)


def test_boundary_coverage_first_observation_and_minimal_export(archive):
    receipt(archive, T - 15, message("existing"))
    receipt(archive, T, message("left"))
    receipt(archive, T + 1, message("left"), message("existing"), message("event", ["Z", "A", "Z"]))
    receipt(archive, T + 42, status="error")
    receipt(archive, T + 300, message("new"), message("event", ["B"]))
    receipt(archive, T + 301, message("unelapsed"))
    before = archive.path.read_bytes()
    result = run(archive, T + 300)
    assert result == dict(
        generated_ts=T + 420,
        first_end=T + 300,
        last_end=T + 300,
        bins=[[T + 300, 3, 2]],
        events=[[T + 1, key("event"), ["A", "Z"]], [T + 300, key("new"), ["A"]]],
    )
    assert archive.path.read_bytes() == before
    state = archive.path.parent / "private"
    out = state / "study" / "receipts.json"
    assert json.loads(out.read_bytes()) == result
    assert state.stat().st_mode & 0o777 == 0o700
    assert out.parent.stat().st_mode & 0o777 == 0o755
    assert out.stat().st_mode & 0o777 == 0o644
    assert (state / "ledger.sqlite3").stat().st_mode & 0o777 == 0o600
    for path in [out, state / "ledger.sqlite3"]:
        data = path.read_bytes()
        assert b"lmm:alert:" not in data and b"Private test headline" not in data
        assert str(archive.path).encode() not in data


def test_stale_first_unrouted_inactive_and_planned_are_not_promoted(archive):
    receipt(archive, T)
    receipt(archive, T + 10, message("stale"), source_ts=T - 750, status="stale")
    receipt(archive, T + 20, message("late"), source_ts=T - 700)
    receipt(archive, T + 40, message("future-clock"), source_ts=T + 71)
    receipt(
        archive,
        T + 60,
        message("unrouted", []),
        message("inactive", start=T + 61),
        message("ended", end=T + 60),
        message("scheduled", kind="planned_work"),
    )
    receipt(archive, T + 120, *(message(n) for n in ["stale", "late", "future-clock", "unrouted", "inactive", "ended"]))
    result = run(archive, T + 300)
    assert result["bins"] == [[T + 300, 5, 2]]
    assert result["events"] == []
    receipt(archive, T + 350, message("stale", ["F"]), message("unrouted", ["M"]), message("accepted", start=T + 350))
    assert run(archive, T + 600)["events"] == [[T + 350, key("accepted"), ["A"]]]


def test_repeated_payload_decoded_once_and_sparse_gap_is_unknown(archive, monkeypatch):
    receipt(archive, T)
    receipt(archive, T + 60, message("one"))
    receipt(archive, T + 120, message("one"), source_ts=T + 60)
    calls = []

    def measured(raw, ts):
        calls.append(ts)
        return decode(raw, ts)

    monkeypatch.setattr(ledger, "decode", measured)
    result = run(archive, T + 300)
    assert run(archive, T + 300) == result
    receipt(archive, T + 601, message("one"), source_ts=T + 60)
    receipt(archive, T + 661, message("one"), source_ts=T + 60, status="stale")
    result = run(archive, T + 900)
    assert result["bins"] == [[T + 300, 2, 2], [T + 900, 2, 1]]
    assert result["events"] == [[T + 60, key("one"), ["A"]]]
    assert calls == [T, T + 60]


def test_older_revisions_and_initial_stale_span_are_left_censored(archive):
    receipt(archive, T - 8 * ledger.DAY, message("prior"))
    receipt(archive, T, message("stale"), source_ts=T - 86400, status="stale")
    receipt(archive, T + 60, message("present"))
    receipt(archive, T + 120, message("prior"), message("present"), message("stale"), message("new"))
    assert run(archive, T + 300)["events"] == [[T + 120, key("new"), ["A"]]]


def test_corruption_rolls_back_and_preserves_last_valid_export(archive):
    receipt(archive, T)
    receipt(archive, T + 60, message("one"))
    run(archive, T + 300)
    out = archive.path.parent / "private/study/receipts.json"
    before = out.read_bytes()
    receipt(archive, T + 360, message("two"))
    receipt(archive, T + 420, message("three"))
    original = archive.db.execute("SELECT payload FROM snapshots WHERE source_ts=?", (T + 420,)).fetchone()[0]
    with archive.db:
        archive.db.execute(
            "UPDATE snapshots SET payload=(SELECT payload FROM snapshots WHERE source_ts=?) WHERE source_ts=?",
            (T + 360, T + 420),
        )
    with pytest.raises(ValueError, match="integrity"):
        run(archive, T + 600)
    assert out.read_bytes() == before
    with archive.db:
        archive.db.execute("UPDATE snapshots SET payload=? WHERE source_ts=?", (original, T + 420))
    result = run(archive, T + 600)
    assert len(result["events"]) == 3 and result["bins"][-1] == [T + 600, 2, 2]


def test_retention_gap_reseeds_and_lock_skips(archive):
    receipt(archive, T)
    receipt(archive, T + 200, message("expired"))
    run(archive, T + 300)
    cutoff = T + 91 * ledger.DAY
    receipt(archive, cutoff, message("present"))
    receipt(archive, cutoff + 60, message("present"), message("new"))
    state = archive.path.parent / "private"
    with (state / "ledger.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert run(archive, cutoff + 300) is None
    result = run(archive, cutoff + 300)
    assert result["first_end"] == cutoff + 300
    assert result["bins"] == [[cutoff + 300, 1, 1]]
    assert result["events"] == [[cutoff + 60, key("new"), ["A"]]]
    with sqlite3.connect(state / "ledger.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM bins").fetchone() == (1,)


def test_empty_first_partial_or_insufficient_export_budget(archive, monkeypatch):
    assert run(archive, T) is None
    receipt(archive, T + 60, message("preexisting"))
    assert run(archive, T + 300) is None
    receipt(archive, T + 360, message("one"))
    monkeypatch.setattr(ledger, "MAX_EXPORT", 160)
    with pytest.raises(ValueError, match="size bound"):
        run(archive, T + 600)
    assert not (archive.path.parent / "private/study/receipts.json").exists()
