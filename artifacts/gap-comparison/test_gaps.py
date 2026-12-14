"""Offline checks. No database or network access required."""
import csv
from datetime import datetime
import json
from pathlib import Path
import unittest
import gaps

HERE = Path(__file__).resolve().parent


def fixture():
    split = dict(train_start=0, train_end=90000,
                 validation_start=91800, validation_end=96000,
                 test_start=97800, test_end=102000)
    row = {"partition": "validation", "horizon_seconds": 900, "origin_ts": 91800,
           "target_ts": 92700, "origin_value_seconds": 100, "target_value_seconds": 19,
           "cohort_coverage_fraction": 1.0, "selected_prediction_seconds": 100,
           "predictions": {"persistence": 100, "seasonal_24h": 20, "online_linear": 82}}
    return split, row, set(range(0, 102001, 300))


class Sanity(unittest.TestCase):
    def test_boundaries(self):
        s, _, _ = fixture()
        gaps.boundaries([s])
        with self.assertRaises(ValueError):
            gaps.boundaries([s, s])
        with self.assertRaises(ValueError):
            gaps.boundaries([{**s, "test_start": 96600}])

    def test_selector_requires_validation_only(self):
        s, r, v = fixture()
        self.assertEqual(gaps.select([r], s, 900, v, 1), 1)
        with self.assertRaises(ValueError):
            gaps.select([{**r, "partition": "test"}], s, 900, v, 1)
        with self.assertRaises(ValueError):
            gaps.select([r], s, 900, v, 2)

    def test_fallback_and_tie(self):
        s, r, v = fixture()
        r["predictions"]["seasonal_24h"] = None
        self.assertEqual(gaps.base(r), (100, 100, 82))
        self.assertEqual(gaps.select([r], s, 900, v, 1), 2)
        r["target_value_seconds"] = 100
        self.assertEqual(gaps.select([r], s, 900, v, 1), 0)
        self.assertEqual(gaps.test_errors(r, 0)[-1], 0)

    def test_challenger_and_zero_seasonal(self):
        s, r, v = fixture()
        r["predictions"]["seasonal_24h"] = 0
        self.assertEqual(gaps.test_errors(r, 1), (81, 81, 19, 63, 19, 31))

    def test_invalid_lag_and_validation_boundary(self):
        s, r, v = fixture()
        for t in (91800, 92700, 90900, 90000, 88200, 6300):
            with self.assertRaises(ValueError):
                gaps.select([r], s, 900, v - {t}, 1)
        for invalid in ({"target_ts": 93000}, {"cohort_coverage_fraction": .5},
                        {"origin_ts": 95700, "target_ts": 96600}):
            with self.assertRaises(ValueError):
                gaps.select([{**r, **invalid}], s, 900, v, 1)

    def test_only_missing_seasonal_omitted(self):
        _, r, _ = fixture()
        r.update(selected_algorithm="persistence")
        self.assertTrue(gaps.comparable(r))
        r.update(selected_prediction_seconds=None)
        with self.assertRaises(ValueError):
            gaps.comparable(r)
        r["predictions"]["seasonal_24h"] = None
        r["selected_algorithm"] = "seasonal_24h"
        self.assertFalse(gaps.comparable(r))
        r["predictions"]["online_linear"] = None
        r["selected_algorithm"] = "online_linear"
        with self.assertRaises(ValueError):
            gaps.comparable(r)

    def test_ny_clock(self):
        self.assertEqual(gaps.clock_key(gaps.ANCHOR), ("2026-12-13", "19"))

    def test_aggregator_empty_and_fractional(self):
        st = gaps.Stats()
        self.assertIsNone(st.summary()["mae_seconds"]["blend"])
        st.expected = 2
        st.add([.5] * 6, True)
        self.assertEqual(st.summary()["coverage_fraction"], .5)
        self.assertEqual(st.summary()["fallbacks"], 1)


class Regression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((HERE / "gaps.json").read_text())
        with (HERE / "gaps-breakdown.csv").open(newline="") as raw:
            cls.rows = list(csv.DictReader(raw))

    def test_prior_results(self):
        # Earlier independent test totals, including the frozen report in the last fold.
        expected = {
            "15": [(68062, 534, 151.3846, 153.0167, 165.1139),
                   (65488, 1041, 145.9493, 148.1545, 197.7819),
                   (68593, 805, 170.8221, 172.8480, 187.1886),
                   (68756, 257, 153.3930, 156.0118, 159.2891)],
            "30": [(67834, 534, 160.8561, 170.6606, 165.1231),
                   (65137, 957, 160.7333, 163.4705, 198.8039),
                   (68374, 804, 188.1021, 194.7570, 187.9818),
                   (68574, 255, 167.7092, 173.0784, 159.4479)]}
        self.assertEqual(len(self.data["runs"]), 4)
        for h, values in expected.items():
            for run, (n, fallback, *loss) in zip(self.data["runs"], values):
                got = run["horizons_minutes"][h]
                self.assertEqual((got["n"], got["fallbacks"]), (n, fallback))
                for name, measured in zip(gaps.MODELS[:3], loss):
                    self.assertAlmostEqual(got["mae_seconds"][name], measured, delta=.000051)

    def test_test_dates_and_embargo(self):
        parsed = [{k.removesuffix("_utc"): int(datetime.fromisoformat(v).timestamp())
                   for k, v in row.items() if k.endswith("_utc")} for row in self.data["runs"]]
        gaps.boundaries(parsed)
        self.assertEqual(parsed[-1]["test_end"], gaps.ANCHOR)
        self.assertEqual([gaps.ANCHOR - p["test_end"] for p in parsed],
                         [i * 7 * gaps.DAY for i in (3, 2, 1, 0)])

    def test_every_slice_reconciles(self):
        for h, total in self.data["horizons_minutes"].items():
            self.assertEqual(total["omitted_unavailable_selected"],
                             sum(run["horizons_minutes"][h]["omitted_unavailable_selected"]
                                 for run in self.data["runs"]))
            self.assertLessEqual(total["n"] + total["omitted_unavailable_selected"], total["expected"])
            self.assertAlmostEqual(total["coverage_fraction"], total["n"] / total["expected"])
            for kind in ("route", "route_direction", "date_ny", "hour_ny"):
                cells = [x for x in self.rows if x["horizon_minutes"] == h and x["slice_type"] == kind]
                for field in ("n", "expected", "fallbacks"):
                    self.assertEqual(sum(int(x[field]) for x in cells), total[field])
                for name in gaps.MODELS:
                    weighted = sum(int(x["n"]) * float(x[name + "_mae_seconds"]) for x in cells if int(x["n"]))
                    self.assertAlmostEqual(weighted / total["n"], total["mae_seconds"][name], delta=.0000011)

    def test_existing_code_and_scope(self):
        self.assertEqual(self.data["evaluator_sha256"], gaps.EVALUATOR)
        self.assertEqual(self.data["feature_deriver_sha256"], gaps.FEATURES)
        self.assertGreater(self.data["checked_fresh_input_receipts"], 0)
        self.assertEqual(set(self.data["horizons_minutes"]), {"15", "30"})
        for horizon, total in self.data["horizons_minutes"].items():
            all_rows = [r["horizons_minutes"][horizon] for r in self.data["runs"]]
            self.assertTrue(set(total["choices"]).issubset(gaps.BASE))
            self.assertEqual(total["n"], sum(r["n"] for r in all_rows))
            for name in gaps.MODELS:
                weighted = sum(r["n"] * r["mae_seconds"][name] for r in all_rows) / total["n"]
                self.assertAlmostEqual(weighted, total["mae_seconds"][name], delta=.0000011)


if __name__ == "__main__":
    unittest.main()
