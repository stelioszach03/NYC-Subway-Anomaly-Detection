"""Secondary check using only public daily aggregates and a validation-selected simple reference."""

from __future__ import annotations

import argparse
import csv
from datetime import date
import json
from pathlib import Path

import numpy as np

from .verify import verify


def compare(folder):
    report = verify(folder)
    with (folder / "graph-slices.csv").open(encoding="utf8", newline="") as src:
        rows = [r for r in csv.DictReader(src) if r["slice_type"] == "date_utc"]
    reference_set = ("persistence", "daily", "weekly", "blend", "historical")
    sampling = report["bootstrap"]
    rng = np.random.default_rng(sampling["seed"])
    starts = rng.integers(0, 13, (sampling["draws"], 7))
    draws = np.column_stack((starts, starts + 1))
    output = dict(
        scope="Exploratory comparison with the validation-selected simple reference. Day grouping uses UTC origin dates.",
        sign="Selected model MAE minus reference MAE in seconds. Lower is better.",
        slice_hash=report["slices_sha256"],
        bootstrap=sampling,
        horizons_minutes={},
    )
    for h, record in report["horizons_minutes"].items():
        reference = min(reference_set, key=lambda name: record["models"][name]["validation_mae"])
        model = record["chosen"]

        def collect(label):
            records = [d for d in rows if d["horizon_minutes"] == h and d["model"] == label]
            return sorted(records, key=lambda d: d["slice_value"])

        left, right = collect(model), collect(reference)
        n = np.array([int(d["n"]) for d in left])
        is_weekend = np.array([date.fromisoformat(d["slice_value"]).weekday() >= 5 for d in left])
        diff = np.array(
            [float(a["sum_absolute_error_s"]) - float(b["sum_absolute_error_s"]) for a, b in zip(left, right)]
        )
        sensitivity = diff[draws].sum(1) / n[draws].sum(1)
        detail = dict(
            selected=model,
            reference=reference,
            point=float(diff.sum() / n.sum()),
            percentiles=np.quantile(sensitivity, [0.025, 0.975]).tolist(),
            days_lower_error=int((diff < 0).sum()),
        )
        for name, mask in (("weekday_utc", ~is_weekend), ("weekend_utc", is_weekend)):
            detail[name] = dict(
                days=int(mask.sum()), n=int(n[mask].sum()), point=float(diff[mask].sum() / n[mask].sum())
            )
        output["horizons_minutes"][h] = detail
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    print(json.dumps(compare(parser.parse_args().folder), allow_nan=False, indent=2))
