"""Online learning loop for subway headway anomaly scoring.

Design:
- Collector writes raw `headway_sec` rows.
- Trainer scores only rows that do not yet have `predicted_headway_sec`.
- Model state is persisted to disk (pickle + telemetry json).
- Drift (ADWIN over bounded relative errors) triggers model reset.
- Self-supervised calibration maps residuals to anomaly scores using rolling quantiles.
"""

from __future__ import annotations

import argparse
import json
import os
import pickle
import time
from dataclasses import asdict
from itertools import groupby
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from api.app.core.logging import get_logger
from api.app.models import Score
from api.app.storage.session import get_engine
from .drift import save_model
from .features import latest_batch_for_training
from .online_score import (
    ModelBundle,
    ModelTelemetry,
    compatible,
    new_bundle,
    score_snapshot,
    score_feature_row,
)

__all__ = [
    "ModelBundle",
    "ModelTelemetry",
    "new_bundle",
    "score_feature_row",
    "load_latest_bundle",
    "process_once",
]


log = get_logger(__name__)
DEFAULT_MODELS_DIR = "/data/gtfs/models"
TELEMETRY_FILENAME = "telemetry.json"


MODEL_PREFIX = "model-past-only-v3.1"


def _bundle_from_object(obj: object) -> Optional[ModelBundle]:
    return obj if compatible(obj) else None


def load_latest_bundle(models_dir: str) -> Optional[ModelBundle]:
    try:
        if not os.path.isdir(models_dir):
            return None
        files = [f for f in os.listdir(models_dir) if f.startswith(MODEL_PREFIX + "-") and f.endswith(".pkl")]
        if not files:
            return None
        files.sort(reverse=True)
        path = os.path.join(models_dir, files[0])
        with open(path, "rb") as f:
            obj = pickle.load(f)
        bundle = _bundle_from_object(obj)
        if bundle is None:
            return None
        log.info("loaded model bundle: {}", path)
        return bundle
    except Exception as e:
        log.warning("failed to load bundle: {}", repr(e))
        return None


def _write_telemetry_json(models_dir: str, telemetry: ModelTelemetry) -> None:
    try:
        os.makedirs(models_dir, exist_ok=True)
        path = os.path.join(models_dir, TELEMETRY_FILENAME)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(telemetry), f, ensure_ascii=True, indent=2)
    except Exception as e:
        log.warning("failed to persist telemetry json: {}", repr(e))


def _row_by_id(session, score_id: int) -> Optional[Score]:
    try:
        return session.get(Score, int(score_id))
    except Exception:
        return None


def _query_unscored_backlog(session) -> int:
    return int(
        session.execute(
            select(func.count(Score.id))
            .where(Score.headway_sec.is_not(None))
            .where(Score.predicted_headway_sec.is_(None))
        ).scalar()
        or 0
    )


def process_once(
    models_dir: Optional[str] = None,
    batch_limit: int = 1024,
    max_batches: int = 4,
) -> int:
    """Score the oldest unscored rows and persist updated model state."""
    target_models_dir = models_dir or os.environ.get("MODELS_DIR", DEFAULT_MODELS_DIR)
    bundle = load_latest_bundle(target_models_dir) if target_models_dir else None
    if bundle is None:
        bundle = new_bundle()

    engine = get_engine()
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

    now_utc = datetime.now(timezone.utc)
    total_updated = 0

    chunk_size = max(64, int(batch_limit))
    loops = max(1, int(max_batches))

    for _ in range(loops):
        batch = latest_batch_for_training(limit=chunk_size)
        if not batch:
            break

        updated_batch = 0
        with SessionLocal() as session:
            scored = []
            for ts, group in groupby(batch, key=lambda item: item["observed_ts"]):
                cohort = list(group)
                results = score_snapshot(bundle, cohort, float(ts.timestamp()))
                scored.extend(zip(cohort, results, strict=True))
            for item, result in scored:
                score_id = int(item.get("id"))
                y = float(item.get("headway_sec", 0.0))
                if y <= 0:
                    continue

                row = _row_by_id(session, score_id)
                if row is None:
                    continue
                row.headway_sec = float(y)
                row.predicted_headway_sec = float(result["predicted_headway_sec"])
                row.residual = float(result["residual"])
                row.anomaly_score = float(result["anomaly_score"])
                row.window_sec = row.window_sec or 300
                updated_batch += 1

            session.commit()

        total_updated += int(updated_batch)
        bundle.telemetry.last_batch_processed = int(updated_batch)

        # Queue drained for now.
        if len(batch) < chunk_size:
            break

    with SessionLocal() as session:
        bundle.telemetry.unscored_backlog = _query_unscored_backlog(session)

    bundle.telemetry.rows_updated += int(total_updated)
    bundle.telemetry.last_run_utc = now_utc.isoformat(timespec="seconds").replace("+00:00", "Z")

    if target_models_dir:
        try:
            save_model(target_models_dir, bundle, prefix=MODEL_PREFIX)
            _write_telemetry_json(target_models_dir, bundle.telemetry)
        except Exception as e:
            log.warning("failed to persist bundle: {}", repr(e))

    return total_updated


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Online anomaly learner for subway headways")
    parser.add_argument("--tick", type=int, default=10, help="Seconds between cycles")
    parser.add_argument("--batch-limit", type=int, default=1024, help="Rows scored per batch")
    parser.add_argument("--max-batches", type=int, default=4, help="Max batches per cycle")
    parser.add_argument(
        "--models-dir",
        type=str,
        default=DEFAULT_MODELS_DIR,
        help="Directory to store rotated models and telemetry json",
    )
    args = parser.parse_args(argv)

    os.makedirs(args.models_dir, exist_ok=True)
    log.info(
        "ml_online starting: tick={}s batch_limit={} max_batches={} models_dir={}",
        args.tick,
        args.batch_limit,
        args.max_batches,
        args.models_dir,
    )
    while True:
        try:
            n = process_once(
                models_dir=args.models_dir,
                batch_limit=args.batch_limit,
                max_batches=args.max_batches,
            )
            log.info("processed {} rows; sleeping {}s", n, args.tick)
        except Exception as e:
            log.warning("ml_online cycle error: {}", repr(e))
        time.sleep(max(1, int(args.tick)))


if __name__ == "__main__":
    main()
