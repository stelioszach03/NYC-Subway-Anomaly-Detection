"""Prequential arrival-gap scoring shared by the online MTA adapters.

Only previous route-stop windows and a known calendar enter the forecast.
Current observations are used for deviation scoring and then for learning.
The numbers describe a ranking rule, not incident probabilities.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
from typing import Any

import numpy as np
from river import anomaly, drift, linear_model, preprocessing


SCORE_VERSION = "past-only-v3"  # Stable display schema.
SCORE_REVISION = "past-only-v3.1"  # State and ranking cutoff.
SHADOW_WINDOW = 250
MIN_LOCAL = 3
MIN_ERRORS = 64
TREE_WINDOW = 250
BUFFER_LENGTH = 8000
INITIAL_PRIOR = 300.0  # Explicit five-minute seed, never used as a ranked signal.
PREDICTORS = (
    "hour",
    "day_of_week",
    "is_weekend",
    "is_peak",
    "route_hash",
    "stop_hash",
    "direction_code",
    "route_direction_hash",
    "lag_headway_1",
    "lag_headway_2",
    "observation_gap_sec",
    "rolling_mean_6",
    "rolling_std_6",
    "rolling_q10_12",
    "rolling_q50_12",
    "rolling_q90_12",
    "station_median_24",
    "station_mad_24",
)
COMPONENTS = {
    "residual_tail": ("Error relative to past errors", 0.40),
    "relative_gap": ("Error relative to expected gap", 0.25),
    "local_gap": ("Deviation from recent local median", 0.25),
    "isolation": ("Unusual combination of signals", 0.10),
}


@dataclass
class ModelTelemetry:
    score_version: str = SCORE_VERSION
    score_revision: str = SCORE_REVISION
    rows_seen: int = 0
    rows_scored: int = 0
    rows_updated: int = 0
    drift_events: int = 0
    mae_ema: float = 0.0
    residual_q90: float = 0.0
    residual_q99: float = 0.0
    last_batch_scored: int = 0
    last_batch_processed: int = 0
    unscored_backlog: int = 0
    last_run_utc: str | None = None


@dataclass
class ModelBundle:
    reg: Any
    hst: Any
    adwin: Any
    telemetry: ModelTelemetry = field(default_factory=ModelTelemetry)
    residual_buffer: list[float] = field(default_factory=list)
    score_version: str = SCORE_VERSION
    score_revision: str = SCORE_REVISION
    trained_through: float | None = None
    shadow_errors: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=SHADOW_WINDOW))


def new_bundle():
    return ModelBundle(
        preprocessing.StandardScaler() | linear_model.PARegressor(),
        anomaly.HalfSpaceTrees(seed=42, window_size=TREE_WINDOW),
        drift.ADWIN(),
    )


def compatible(obj):
    # Old pickles can resolve a new class-level default without having saved
    # that attribute. Check instance state before trusting a model version.
    return (
        isinstance(obj, ModelBundle)
        and vars(obj).get("score_version") == SCORE_VERSION
        and vars(obj).get("score_revision") == SCORE_REVISION
        and isinstance(vars(obj).get("shadow_errors"), deque)
        and obj.shadow_errors.maxlen == SHADOW_WINDOW
        and isinstance(obj.telemetry, ModelTelemetry)
        and isinstance(obj.residual_buffer, list)
        and len(obj.residual_buffer) <= BUFFER_LENGTH
    )


def _finite(value):
    v = float(value or 0.0)
    if not math.isfinite(v):
        raise ValueError("Non-finite scoring value")
    return v


def prediction_features(row):
    """Positive allowlist. No ETA, current gap, deltas, feed age, alerts or weather."""
    return {k: _finite(row.get(k)) for k in PREDICTORS}


def _online_context_features(row, residual):
    # Fixed monotone transforms avoid fitting a range using the current point.
    # A signed input of zero maps to 0.5; both tails approach the unit bounds.
    def signed(x, scale):
        x = _finite(x)
        return 0.5 + 0.5 * x / (scale + abs(x))

    return {
        "residual": signed(residual, 120.0),
        "rolling_zscore": signed(row.get("rolling_zscore"), 2.0),
        "station_baseline_deviation": signed(row.get("station_baseline_deviation"), 2.0),
        "hour": min(1.0, max(0.0, _finite(row.get("hour")) / 23.0)),
        "is_peak": float(bool(row.get("is_peak"))),
    }


def calibration(bundle):
    if len(bundle.residual_buffer) < MIN_ERRORS:
        return None
    return tuple(map(float, np.percentile(bundle.residual_buffer, [50, 90, 99])))


def components(values):
    """Unavailable channels have no weight. Return the exact additive explanation."""
    mass = sum(COMPONENTS[k][1] for k in values)
    terms = []
    for key, (label, weight) in COMPONENTS.items():
        if key not in values:
            continue
        value = round(min(1.0, max(0.0, _finite(values[key]))), 6)
        weight = weight / mass
        terms.append(dict(key=key, label=label, value=value, weight=weight, contribution=value * weight))
    return terms


def prefer_blend(bundle):
    """Choose only on matched errors from strictly earlier snapshots, network-wide."""
    history = bundle.shadow_errors
    if len(history) != SHADOW_WINDOW:
        return False
    rolling, blend = zip(*history)
    return math.fsum(blend) < math.fsum(rolling)


def _predict(bundle, row, reference, *, use_blend=None):
    y = _finite(row["headway_sec"])
    if y <= 0:
        raise ValueError("headway_sec must be positive")
    count = int(row["history_count"])
    if not 0 <= count <= 24:
        raise ValueError("Invalid prior history count")
    x = prediction_features(row)
    baseline = x["rolling_mean_6"] if count else INITIAL_PRIOR
    if baseline <= 0:
        raise ValueError("Invalid prior mean")
    method = "rolling_mean" if count else "initial_prior"
    estimate = baseline
    challenger = None
    if count >= MIN_LOCAL and reference is not None:
        pa = bundle.reg.predict_one(x)
        if pa is not None and math.isfinite(float(pa)):
            challenger = 0.65 * baseline + 0.35 * min(1.5 * baseline, max(0.5 * baseline, float(pa)))
            if use_blend is None:
                use_blend = prefer_blend(bundle)
            if use_blend:
                estimate = challenger
                method = "bounded_pa_blend"

    residual = y - estimate
    absolute = abs(residual)
    values = {}
    status = "cold"
    if count >= MIN_LOCAL:
        status = "warming"
        values["relative_gap"] = absolute / max(estimate, 120.0)
        values["local_gap"] = abs(y - x["station_median_24"]) / (3 * max(30.0, 1.4826 * x["station_mad_24"]))
        if reference is not None:
            q50, _, q99 = reference
            values["residual_tail"] = (absolute - q50) / max(q99 - q50, 30.0)
        if len(bundle.residual_buffer) >= TREE_WINDOW:
            values["isolation"] = bundle.hst.score_one(_online_context_features(row, residual))
            status = "ready"
    terms = components(values)
    score = math.fsum(t["contribution"] for t in terms)
    details = dict(
        revision=SCORE_REVISION, history_count=count, status=status, baseline=method, components=terms
    )
    reasons = [
        dict(key=t["key"], label=t["label"], score=t["contribution"])
        for t in sorted(terms, key=lambda t: -t["contribution"])
        if t["contribution"] > 0
    ][:3]
    if not terms:
        reasons = [dict(key="cold", label="Fewer than three previous gaps", score=0.0)]
    return dict(
        predicted_headway_sec=estimate,
        residual=residual,
        anomaly_score=score,
        score_version=SCORE_VERSION,
        score_details=details,
        reasons=reasons,
        feature_vector=x,
        # Internal pre-update alternatives, never estimated again after learning.
        shadow_predictions=(baseline, challenger) if challenger is not None else None,
        generation=bundle.telemetry.drift_events,
        residual_q90=reference[1] if reference else 0.0,
        residual_q99=reference[2] if reference else 0.0,
        drifted=False,
    )


def learn_observation(bundle, row, result):
    if result["score_details"]["status"] == "cold":
        return
    error = abs(result["residual"])
    # ADWIN operates on a dimensionless signal bounded to its unit interval.
    bundle.adwin.update(min(1.0, error / max(120.0, result["predicted_headway_sec"])))
    if bundle.adwin.drift_detected:
        fresh = new_bundle()
        bundle.reg, bundle.hst, bundle.adwin = fresh.reg, fresh.hst, fresh.adwin
        bundle.residual_buffer.clear()
        bundle.shadow_errors.clear()
        bundle.telemetry.drift_events += 1
        result["drifted"] = True
    # A drift reset can occur partway through a simultaneous cohort. Its
    # remaining predictions were still made by the retired model.
    if result["generation"] == bundle.telemetry.drift_events and result["shadow_predictions"] is not None:
        rolling, blend = result["shadow_predictions"]
        actual = float(row["headway_sec"])
        bundle.shadow_errors.append((abs(actual - rolling), abs(actual - blend)))
    bundle.reg.learn_one(result["feature_vector"], row["headway_sec"])
    bundle.hst.learn_one(_online_context_features(row, result["residual"]))
    stats = bundle.telemetry
    stats.mae_ema = (0.92 * stats.mae_ema + 0.08 * error) if bundle.residual_buffer else error
    stats.residual_q90 = result["residual_q90"] if not result["drifted"] else 0.0
    stats.residual_q99 = result["residual_q99"] if not result["drifted"] else 0.0
    bundle.residual_buffer.append(error)
    if len(bundle.residual_buffer) > BUFFER_LENGTH:
        del bundle.residual_buffer[:-BUFFER_LENGTH]
    stats.rows_seen += 1


def score_feature_row(bundle, row, learn=True):
    """For one row in an ordered stream. Group simultaneous observations below."""
    result = _predict(bundle, row, calibration(bundle))
    if learn:
        learn_observation(bundle, row, result)
    return result


def score_snapshot(bundle, rows, epoch):
    """Score the full timestamp before any learner sees its targets.

    Splitting a timestamp at an upstream SQL batch boundary or encountering
    late data uses only lagged local baselines, without fitting out of order.
    """
    current = bundle.trained_through is None or epoch > bundle.trained_through
    active = bundle if current else new_bundle()
    prior = calibration(active)
    gate = prefer_blend(active)
    results = [_predict(active, row, prior, use_blend=gate) for row in rows]
    if current and rows:
        for row, result in zip(rows, results):
            learn_observation(bundle, row, result)
        bundle.trained_through = epoch
    return results
