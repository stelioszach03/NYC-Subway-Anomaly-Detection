"""No network or private data required."""

import json
from pathlib import Path
import tempfile
import unittest

from research.monitor import notice_eval as audit


class NoticeChecks(unittest.TestCase):
    def test_closed_right_endpoint_and_deduplication(self):
        t = audit.START
        ledger = dict(
            first=t,
            last=audit.STOP,
            bins=[[t + i * 300, 1, 1] for i in range(8)],
            events=[
                [t, t - 19, None, ["1"], []],
                [t + 10, t - 10, None, ["1", "1", "4"], []],
                [t + 120, t + 100, None, ["1"], []],
                [t + 1800, t + 1770, None, ["7"], []],
                [t + 1801, None, None, ["L", "7X"], []],
            ],
        )
        _, y = audit.labels(ledger)
        self.assertEqual(
            y, {(t, "1"): (10, -10), (t, "4"): (10, -10), (t, "7"): (1800, 1770), (t + 1800, "L"): (1, None)}
        )

    def test_creation_metadata_cannot_postdate_receipt(self):
        t = audit.START
        with self.assertRaises(ValueError):
            audit.labels(
                dict(first=t, last=audit.STOP, bins=[[t + 300, 1, 1]], events=[[t + 1, t + 2, None, ["1"], []]])
            )

    def test_one_missing_bin_censors_both_rankers(self):
        t = audit.START
        bins = {t + n * 300 for n in range(7)}
        self.assertEqual(audit.coverage(t, bins), 127)
        for origin in bins:
            mask = audit.coverage(t, bins - {origin})
            train, _, counts = audit.split_panel({t: [(mask, 1, 1, 0.2, None, None)] * 4})
            self.assertFalse(train)
            self.assertEqual(counts["training"]["receipt_gap"], 1)
            with self.assertRaises(ValueError):
                audit.split_panel({t: [(mask, 1, 1, 0.2, 0, None)] * 4})

    def test_only_current_platforms_affect_scores(self):
        lines = ["1", "1", "1", "1"]
        row = audit.line_scores(lines, ["N", "S", "S", "N"], [0.15, 0.3, 0.45, 1.0], [True, True, True, False])[0]
        self.assertEqual(row[:2], (1, 2))
        self.assertAlmostEqual(row[2], 0.3)
        with self.assertRaises(ValueError):
            audit.line_scores(lines, ["N"] * 4, [float("nan")] * 4, [True] * 4)

    def test_public_arithmetic_and_incomplete_panel(self):
        root = audit.ROOT / "artifacts/platform-study/notices"
        panel = root / "line-panel.csv"
        stats = audit.evaluate(panel)
        self.assertEqual(stats, json.loads((root / "results.json").read_text()))
        self.assertEqual(stats["test"]["qualified"] + stats["test"]["excluded"]["receipt_gap"], 100)
        self.assertEqual(
            stats["comparison"]["risk_only"] - stats["comparison"]["prior_only"],
            stats["methods"]["risk"]["matched"] - stats["methods"]["prior"]["matched"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "partial.csv"
            bad.write_text("\n".join(panel.read_text().splitlines()[:-1]))
            with self.assertRaises(ValueError):
                audit.evaluate(bad)
