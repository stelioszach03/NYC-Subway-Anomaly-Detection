"""Current target and post-observation context cannot change its own baseline."""

import pickle

from worker.features import build_feature_frame
from worker.ml_online import new_bundle, score_feature_row, _bundle_from_object


def rows(current):
    return [
        dict(
            id=i + 1,
            route_id="A",
            stop_id="A12N",
            observed_ts=f"2026-03-01T10:{i:02d}:00Z",
            event_ts=None,
            headway_sec=v,
            weather_severity=0.0,
            precipitation_mm=0.0,
            service_alert_active=0.0,
            service_alert_severity=0.0,
        )
        for i, v in enumerate(current)
    ]


def test_predictors_are_independent_of_the_observed_target():
    for prior in [[], [60, 150, 180, 200, 240]]:
        first, second = [build_feature_frame(rows(prior + [gap])).iloc[-1].to_dict() for gap in [90, 900]]
        b = new_bundle()
        x, y = [score_feature_row(b, r, learn=False) for r in [first, second]]
        assert x["predicted_headway_sec"] == y["predicted_headway_sec"]
        assert x["feature_vector"] == y["feature_vector"]
        assert x["score_details"]["history_count"] == len(prior)
        assert y["residual"] - x["residual"] == 810
        assert "headway_delta_mean" not in y["feature_vector"]
        assert "event_lead_sec" not in y["feature_vector"]


def test_same_timestamp_never_becomes_its_own_lag():
    data = rows([180, 200, 170, 1000, 480])
    data[-1]["observed_ts"] = data[-2]["observed_ts"]
    current = build_feature_frame(data).tail(2)
    assert list(current["lag_headway_1"]) == [170, 170]
    assert list(current["history_count"]) == [3, 3]


def test_no_implicit_adoption_of_earlier_models():
    b = new_bundle()
    assert _bundle_from_object(pickle.loads(pickle.dumps(b))) is not None
    b.__dict__.pop("score_version", None)
    assert _bundle_from_object(b) is None


def test_gate_and_detector_use_only_prior_pairs():
    from unittest.mock import Mock

    b = new_bundle()
    b.adwin = Mock(drift_detected=False)
    b.residual_buffer = [35.0] * 64
    b.shadow_errors.extend([(1.0, 2.0)] * 250)
    row = build_feature_frame(rows([200, 240, 300, 3600])).iloc[-1].to_dict()
    result = score_feature_row(b, row)
    assert result["score_details"]["baseline"] == "rolling_mean"
    b.adwin.update.assert_called_once_with(1.0)
    assert len(b.shadow_errors) == 250
    b.__dict__.pop("score_revision")
    assert _bundle_from_object(b) is None
