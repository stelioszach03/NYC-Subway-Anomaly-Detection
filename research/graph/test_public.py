"""Lightweight checks for published inputs, deployment features and risk boundary handling."""

import unittest
from pathlib import Path

import numpy as np
from .inputs import validate_inputs
from .forecast import GapForecaster
from .reproduce import outcomes, point_inputs
from ..monitor.risk import EDGES, estimate_at


PUBLIC = Path(__file__).resolve().parents[2] / "artifacts" / "platform-study"


class PublicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = validate_inputs(PUBLIC / "inputs/graph.npz", PUBLIC / "inputs/links.json")
        cls.model = GapForecaster(PUBLIC / "model/graph-weights.npz")

    def test_no_future_outcome_use(self):
        y = np.arange(60, dtype=np.float32).reshape(20, 3)
        y[8] = np.nan
        values = outcomes(y, 2, 12)
        np.testing.assert_equal(values[:7, :, 0], y[5:12])
        np.testing.assert_equal(values[:4, :, 1], y[8:12])
        self.assertTrue(np.isnan(values[-3:, :, 0]).all() and np.isnan(values[-6:, :, 1]).all())

    def test_combined_cpu_design_matches_single_origin(self):
        ts = self.data["ts"]
        y = self.data["spacing"]
        for i in (18000, 19000, 20000):
            instant = int(ts[i])
            features = point_inputs(y[i - 299 : i + 1], ts[i - 299 : i + 1], self.model.center)
            history = {
                stamp: dict(zip(self.model.node_id, y[(stamp - ts[0]) // 300]))
                for stamp in self.model.required_times(instant)
            }
            singleton, _ = self.model._design(instant, history)
            np.testing.assert_array_equal(features[-8:], singleton)

    def test_probability_boundary(self):
        # A single-precision step above a boundary belongs to the next bin.
        q = np.full((48, 1), 480.0)
        curves = np.full((1, 4), 10)
        probability = np.arange(len(EDGES) + 1) / (len(EDGES) + 1)
        x = np.array([336.0], np.float32)
        _, low, _, _ = estimate_at(self.data["ts"][0], x, x, q, curves, probability)
        _, high, _, _ = estimate_at(
            self.data["ts"][0], x, np.nextafter(x, np.float32(np.inf)), q, curves, probability
        )
        self.assertLess(low[0], high[0])

    def test_required_clock(self):
        origin = int(self.data["ts"][-1])
        self.assertEqual(max(self.model.required_times(origin)), origin)
        self.assertTrue(all(t % 300 == 0 for t in self.model.required_times(origin)))
        self.assertEqual(self.model.rows(origin, {}), [])


if __name__ == "__main__":
    unittest.main()
