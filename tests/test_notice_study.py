"""Offline regression tests for label availability, splits, ranking and outcome maturity."""

import json
from unittest.mock import patch
from worker import notice_study as n

T = 1800000000
lines = list("ABCD")
group = {r: [i] * 8 for i, r in enumerate(lines)}
model = {
    "routes": dict.fromkeys(lines, 0),
    "rate": {r: float(5 - i) for i, r in enumerate(lines)},
    "weights": [1] * 8,
    "scale": [1] * 8,
    "mean": [0] * 8,
}


def ledger(origin=T):
    return dict(
        first_end=origin,
        last_end=origin + n.STEP,
        bins=[[t, 1, 1] for t in range(origin, origin + n.STEP + 1, n.BIN)],
        events=[[origin + 5, "id1", ["A", "B"]], [origin + 700, "id1", ["D"]], [origin + n.STEP, "id2", ["B"]]],
    )


def empty():
    return dict(protocol=n.PROTOCOL, first_origin=T, decisions={}, model=model)


def test_edges_dedup():
    observations = ledger()
    observations["events"] += [[T, "previous", ["A"]], [T + 1801, "next", ["D"]]]
    fresh, events = n.receipt_index(observations)
    assert n.covered(T, fresh)
    assert not n.covered(T, fresh - {T + 300})
    assert events[T] == {"A": T + 5, "B": T + 5}
    assert events[T - 1800]["A"] == T and events[T + 1800]["D"] == T + 1801


def test_equal_budgets_and_metrics():
    p = n.rank(model, group)
    assert p["model"] == list("DCB") and p["frequency"] == list("ABC")
    res = n.evaluate([n.label(p, T, {T: dict(A=T + 3, B=T + 5, E=T + 900)})])
    assert res["unmatched_line_windows"] == 1 and res["positive_line_windows"] == 2
    assert res["model"]["precision"] == 1 / 3 and res["frequency"]["precision"] == 2 / 3
    assert res["model"]["recall"] == 0.5 and res["model"]["median_lead_min"] == 5 / 60
    assert n.evaluate([])["model"]["precision"] is None


def test_no_test_labels_in_training():
    a = ledger()
    a["last_end"] = T + 4 * 86400
    slots = list(range(T, a["last_end"], n.STEP))
    a["bins"] = [[t, 1, 1] for t in range(T, a["last_end"] + 1, n.BIN)]
    a["events"] = [[t + 1, str(t), ["D"]] for t in slots[:60]]
    with patch.object(n, "read_rows", return_value={t: group for t in slots}) as get:
        s1 = n.bootstrap(a, None, a["last_end"] + 20)
        split = s1["history"]["split_ts"]
        a["events"].append([split + 42, "test-only", ["B"]])
        s2 = n.bootstrap(a, None, a["last_end"] + 20)
        get.assert_called_with(None, T, a["last_end"] - n.STEP)
    assert s1["model_sha256"] == s2["model_sha256"]
    assert s1["history"]["positive_line_windows"] == 0 and s2["history"]["positive_line_windows"] == 1


def test_cannot_backfill_or_change_decisions():
    s = empty()
    observations = ledger()
    with patch.object(n, "read_rows", return_value={T: group}):
        assert n.tick(s, observations, None, T - 300, lambda: T)["pending"] == 0
        observations["last_end"] = T - 600
        assert n.tick(s, observations, None, T - 250, lambda: T - 248)["pending"] == 1
        assert n.tick(s, observations, None, T - 200, lambda: T - 198)["pending"] == 1
        assert s["decisions"][str(T)]["issued_ts"] == T - 248
    observations["last_end"] = T + 1800
    result = n.tick(s, observations, None, T + 2000)
    assert result["slots"] == 1 and result["model"]["matched"] == 1
    observations["events"] = []
    assert n.tick(s, observations, None, T + 2200) == result
    assert n.tick(empty(), observations, None, T + 2000)["missed"] == 1


def test_stale_is_never_a_negative():
    s = empty()
    observations = ledger()
    s["decisions"][str(T)] = dict(**n.rank(model, group), issued_ts=T - 1, status="pending")
    observations["bins"][4][-1] = 0
    report = n.tick(s, observations, None, T + 2000)
    assert report["excluded"] == 1 and report["slots"] == 0 and report["model"]["precision"] is None


def test_public_report_no_individual_alerts(tmp_path):
    observations = ledger()
    observations.update(generated_ts=T + 2100)
    src = tmp_path / "ledger.json"
    src.write_text(json.dumps(observations))
    history = n.evaluate([])
    state = dict(**empty(), frozen_ts=T - 10, history=history, model_sha256="x")
    n.write_atomic(tmp_path / "ranking.json", state)
    with patch("worker.shadow_gaps.update", return_value=None):
        n.run(tmp_path, src, tmp_path, tmp_path / "public.json", T + 2100)
    body = (tmp_path / "public.json").read_text()
    assert "id1" not in body and "issued_ts" not in body and "weights" not in body
