"""Small offline tests of causal windows, masking, graph operators and deployment."""

import io
import json
import unittest

import numpy as np
import torch
from .evaluate import blocks, bounds, calibrate, paired, pick, qradius
from .experiment import AHEAD, BOUNDARIES, Data, HISTORY, LABELS, NEURAL, lead, local_clock, setup
from .forecast import GapForecaster
from .models import Forecaster, operators
from .topology import assign


def example():
    times = np.arange(BOUNDARIES[0], BOUNDARIES[-1], 300)
    values = np.random.default_rng(1).integers(0, 2000, size=(len(times), 6)).astype(np.float32)
    values[::12, 2] = np.nan
    sites = np.array(["A1N", "A2N", "A3N", "B1S", "B2S", "B3S"])
    routes = np.array(["1"] * 3 + ["4"] * 3)
    return dict(
        ts=times,
        node_id=np.char.add(np.char.add(routes, ":"), sites),
        route=routes,
        station=sites,
        direction=np.array(["N"] * 3 + ["S"] * 3),
        mask=np.isfinite(values),
        spacing=values,
        edge_index=np.array([[0, 1, 3, 4], [1, 2, 4, 5]], dtype=np.int64),
        train_end=np.int64(BOUNDARIES[1]),
        val_end=np.int64(BOUNDARIES[2]),
        calibration_end=np.int64(BOUNDARIES[3]),
    )


def deploy(data, net):
    values = {
        k: data.arrays[k]
        for k in ("node_id", "route", "station", "direction", "edge_index", "train_end", "calibration_end")
    }
    values.update(
        schema=np.array("mta-spacing-wave-v1"),
        center=data.center,
        horizons=AHEAD * 5,
        radius=np.full((4, 6, 2), 125, np.float32),
    )
    for i in range(2):
        prefix = f"seed{i}."
        for k, v in net.state_dict().items():
            values[prefix + k] = v.cpu().numpy()
        values[prefix + "adaptive"] = net.block.learned().detach().numpy()
    archive = io.BytesIO()
    np.savez(archive, **values)
    archive.seek(0)
    return GapForecaster(archive)


class ForecastTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        setup(42)
        cls.data = Data(example())
        cls.net = Forecaster("graph_wavenet", 11, cls.data.supports, cls.data.allowed)
        cls.runtime = deploy(cls.data, cls.net)

    def test_no_wrapping_or_fake_zero(self):
        sample = np.array([[0.0], [1.0], [2.0]], np.float32)
        np.testing.assert_equal(lead(sample, 1), np.array([[1.0], [2.0], [np.nan]]))
        np.testing.assert_equal(lead(sample, -1), np.array([[np.nan], [0.0], [1.0]]))

    def test_split_ends_and_missing_targets(self):
        data = self.data
        for part in ("train", "validation", "calibration", "test"):
            for j, h in enumerate(AHEAD):
                self.assertFalse(data.eligible[part][-h:, :, j].any())
                self.assertTrue(data.eligible[part][-h - 1, 0, j])
                self.assertTrue(
                    np.all(
                        data.start[part][data.eligible[part][:, :, j].any(axis=1)] + h <= data.start[part][-1]
                    )
                )
        self.assertFalse(data.eligible["test"][0, 2].any())
        self.assertTrue(np.isnan(data.actual[-1]).all())

    def test_future_changes_do_not_modify_inputs_or_center(self):
        j = self.data.start["test"][0]
        changed = example()
        changed["spacing"][j + 1 :, :] = 3000.0
        changed["mask"][j + 1 :, :] = True
        other = Data(changed)
        np.testing.assert_array_equal(self.data.center, other.center)
        np.testing.assert_array_equal(self.data.x[: j + 1], other.x[: j + 1])
        self.assertNotEqual(self.data.actual[j, 0, 1], other.actual[j, 0, 1])
        for name in LABELS[:5]:
            np.testing.assert_array_equal(
                self.data.simple(np.array([j]))[name], other.simple(np.array([j]))[name]
            )

    def test_weekly_fallback_is_per_origin(self):
        grid = np.array([12, 2016])
        weekly = self.data.simple(grid)["weekly"]
        self.assertEqual(weekly[0, 0, 0], self.data.y[12, 0])
        self.assertEqual(weekly[1, 0, 0], self.data.y[3, 0])

    def test_validation_selection_checks_each_horizon(self):
        np.testing.assert_array_equal(pick(np.array([[10, 4], [8, 5], [9, 4]])), [1, 0])

    def test_bad_graph_grid_and_train_coverage(self):
        for defect in ["future", "misaligned", "duplicate", "poor"]:
            d = example()
            if defect == "future":
                d["edge_index"][1, 0] = 3
            elif defect == "misaligned":
                d["ts"][100] += 30
            elif defect == "duplicate":
                d["edge_index"][:, 0] = d["edge_index"][:, 1]
            else:
                d["mask"][:10000, 0] = False
            with self.assertRaises(ValueError):
                Data(d)

    def test_diffusion_direction(self):
        _, fwd, rev = operators(3, np.array([[0, 1], [1, 2]]), np.array([1, 1], np.float32))
        vec = torch.tensor([[1.0], [2.0], [3.0]])
        self.assertEqual((fwd @ vec).flatten().tolist(), [2.0, 3.0, 0.0])
        self.assertEqual((rev @ vec).flatten().tolist(), [0.0, 1.0, 2.0])

    def test_no_crossing_messages_and_temporal_control(self):
        x = torch.randn(3, HISTORY, 6, 11)
        y = x.clone()
        y[:, :, 3:, :] += 3
        for name in NEURAL:
            net = Forecaster(name, 11, self.data.supports, self.data.allowed)
            torch.testing.assert_close(net(x)[:, :3], net(y)[:, :3], rtol=0, atol=0)
            if name == "temporal":
                z = x.clone()
                z[:, :, 1:, :] += 10
                torch.testing.assert_close(net(x)[:, 0], net(z)[:, 0], rtol=0, atol=0)
            loss = net(x).abs().mean()
            loss.backward()
            self.assertTrue(all(torch.isfinite(p.grad).all() for p in net.parameters()))

    def test_topology_ablation(self):
        for name in ("adaptive_only", "permuted_walks"):
            _, fwd, rev = assign(self.data.supports, self.data.allowed, name)
            for matrix in (fwd, rev):
                self.assertTrue((matrix[~self.data.allowed] == 0).all())
        np.testing.assert_allclose(self.net.block.learned().detach().sum(1), 1, atol=1e-6)

    def test_calibration_rank_pooling_and_clipping(self):
        self.assertEqual(qradius(np.arange(10)), 9.0)
        x = np.tile(np.arange(100, dtype=np.float32)[:, None], (1, 2))
        mask = np.ones_like(x, bool)
        mask[:, 1] = False
        radius, pooled = calibrate(x, mask, np.zeros(100, int))
        self.assertEqual(pooled, 7)
        self.assertTrue(np.all(radius == 90))
        out = bounds(np.array([10, 3590]), radius[0])
        np.testing.assert_equal(out[0], [0, 3500])
        np.testing.assert_equal(out[1], [100, 3600])

    def test_moving_pairs(self):
        draws = blocks()
        self.assertTrue((draws.sum(1) == 14).all())
        n = np.arange(1, 15)
        losses = np.stack([n * 2, n * 3, n * 5])
        np.testing.assert_allclose(paired(losses, n, draws, 1), [[-1] * 3, [0] * 3, [2] * 3])

    def test_portable_cpu_matches_training(self):
        d = self.data
        model = self.runtime
        for i in (d.start["test"][0], d.start["test"][101], d.start["test"][-1]):
            ts = int(d.ts[i])
            needed = model.required_times(ts)
            self.assertEqual(len(needed), 19)
            self.assertEqual(max(needed), ts)
            snapshots = {t: dict(zip(d.arrays["node_id"], d.y[(t - d.ts[0]) // 300])) for t in needed}
            snapshots[ts + 900] = {"1:A1N": 3600.0}
            design, _ = model._design(ts, snapshots)
            np.testing.assert_array_equal(design, d.x[i - 7 : i + 1])
            with torch.no_grad():
                pred = np.clip(
                    self.net(torch.from_numpy(design[None])).numpy()[0] * 300.0 + d.center[:, None], 0, 3600
                )
            pred[~np.isfinite(d.y[i])] = np.nan
            result = model.predict(ts, snapshots)
            np.testing.assert_allclose(pred, result["prediction"], atol=0.001, equal_nan=True)
            self.assertTrue((result["lower"][np.isfinite(pred)] <= pred[np.isfinite(pred)]).all())
            json.dumps(model.rows(ts, snapshots), allow_nan=False)

    def test_empty_and_out_of_range(self):
        start = self.runtime.calibration_end
        self.assertEqual(self.runtime.rows(start, {}), [])
        self.assertEqual(self.runtime.rows(start, {start: {"1:A1N": 0}})[0]["daily"], 0)
        with self.assertRaises(ValueError):
            self.runtime.predict(start, {start: {"1:A1N": -1.0}})
        for t in [start - 300, start + 1]:
            with self.assertRaises(ValueError):
                self.runtime.predict(t, {})

    def test_dst_hour_repeats_without_duplicate_utc_rows(self):
        # 2026-11-01 01:30 in EDT and EST.
        import datetime as dt

        stamps = [int(dt.datetime(2026, 11, 1, h, 30, tzinfo=dt.timezone.utc).timestamp()) for h in (5, 6)]
        periodic, bands, slots = local_clock(stamps)
        np.testing.assert_equal(periodic[0], periodic[1])
        np.testing.assert_equal(bands, [0, 0])
        np.testing.assert_equal(slots, [51, 51])


if __name__ == "__main__":
    unittest.main()
