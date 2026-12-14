"""Synthetic study tests. No network or production data."""
from contextlib import closing
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

try:
    from worker import shadow_gaps as sg
except ImportError:
    import shadow_gaps as sg


T = 1_800_000_000


class ProspectiveGapStudy(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "state"
        self.features = self.root / "features.sqlite3"
        self.report = self.root / "latest-evaluation.json"
        self.summary = self.root / "public" / "summary.json"
        self.summary.parent.mkdir()
        self.db = sqlite3.connect(self.features)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE windows(window_end INTEGER PRIMARY KEY, metadata_json TEXT);
            CREATE TABLE series(route_id TEXT, direction TEXT, window_end INTEGER, payload_gzip BLOB,
                                PRIMARY KEY(route_id,direction,window_end));
        """)
        self.window(T, 60)
        self.window(T - sg.DAY + 900, 120)
        self.publish()

    def window(self, ts, value, fresh=True, delay=0, cohort="a"):
        metadata = {"window_end": ts, "complete_fresh_feed_coverage": fresh,
                    "source_polls": [{"available_ts": ts + delay}] * 8}
        payload = gzip.compress(json.dumps({"platform_spacing_seconds": {cohort: value}}).encode())
        self.db.execute("INSERT OR REPLACE INTO windows VALUES(?,?)", (ts, json.dumps(metadata)))
        self.db.execute("INSERT OR REPLACE INTO series VALUES('R','N',?,?)", (ts, payload))
        self.db.commit()

    def publish(self, t=T, cohort="a", selected=60, ready=True):
        sig = hashlib.sha256(json.dumps([cohort]).encode()).hexdigest()
        common = dict(schema=sg.TEMPORAL, readiness={"public_forecasts_ready": ready})
        identity = dict(route_id="R", direction="N", cohort_sha256=sig)
        public = dict(**common, generated_ts=t+5, valid_until_ts=t+600,
                      feature_cutoff_ts=t, evaluation_cutoff_ts=t-300, forecasts=[
                          dict(**identity, paired_platform_count=1, cohort_coverage_fraction=1,
                               algorithm="persistence", predicted_proxy_seconds=selected,
                               origin_ts=t, target_ts=t+h, horizon_seconds=h) for h in sg.HORIZONS])
        private = dict(**common, cutoff_ts=t-300, groups=[
            dict(**identity, ready=True, cohort_platform_ids=[cohort], horizons=[
                dict(horizon_seconds=h, ready=True, selected_algorithm_from_validation="persistence")
                for h in sg.HORIZONS])])
        self.summary.write_text(json.dumps(public))
        self.report.write_text(json.dumps(private))

    def read(self, ts=T+60):
        return sg.update(self.state, self.features, self.report, ts)

    def audit(self):
        with closing(sqlite3.connect(self.state / "shadow-gaps.sqlite3")) as con:
            return con.execute("""SELECT horizon, issued_ts, target, selected, blend, actual, settled_ts
                                  FROM predictions ORDER BY horizon""").fetchall()

    def test_issued_once_before_outcomes_and_no_backfill(self):
        baseline = self.features.read_bytes()
        first = self.read()
        self.assertEqual(first["input_status"], "recorded")
        self.assertEqual(first["start_ts"], T+60)
        self.assertEqual(first["horizons_minutes"]["15"]["pending"], 1)
        self.assertIsNone(first["horizons_minutes"]["15"]["blend_mae"])
        self.publish(selected=75)
        self.assertEqual(self.read(T+120)["input_status"], "already_recorded")
        self.assertEqual(self.audit(), [(900,T+60,T+900,60,90,None,None), (1800,T+60,T+1800,60,60,None,None)])
        self.assertEqual(self.features.read_bytes(), baseline)
        self.assertEqual(self.read(T+3600)["horizons_minutes"]["15"]["made"], 1)

    def test_exact_time_fixed_cohort_and_no_revisits(self):
        self.read()
        self.window(T+900, 100)
        self.window(T+1800, 50)
        self.assertEqual(self.read(T+899)["horizons_minutes"]["15"]["scored"], 0)
        self.publish(t=T+900, cohort="b")
        short = self.read(T+925)["horizons_minutes"]
        self.assertEqual(short["15"]["selected_mae"], 40)
        self.assertEqual(short["15"]["blend_mae"], 10)
        self.assertEqual(short["30"]["pending"], 1)
        self.window(T+900, 900)
        self.summary.unlink()
        final = self.read(T+1800)["horizons_minutes"]
        self.assertEqual(final["15"]["selected_mae"], 40)
        self.assertEqual(final["30"]["blend_mae"], 10)
        self.assertEqual(self.audit()[0][-2:], (100,T+925))
        self.read(T+sg.DAY+120)
        self.assertFalse(self.audit())
        self.assertEqual(self.read(T+sg.DAY+300)["horizons_minutes"], final)

    def test_missing_target_expires_without_imputation(self):
        self.read()
        self.window(T+900, 100, fresh=False)
        self.window(T+1200, 40)
        self.window(T+1800, 40, cohort="b")
        self.assertEqual(self.read(T+1500)["horizons_minutes"]["15"]["pending"], 1)
        totals = self.read(T+1800+sg.GRACE)["horizons_minutes"]
        self.assertEqual([x["expired"] for x in totals.values()], [1,1])
        self.window(T+900, 100)
        self.assertEqual(self.read(T+1800+sg.GRACE+60)["horizons_minutes"], totals)

    def test_rejects_stale_future_or_unpublished_forecasts(self):
        for ts in (T-20,T+3,T+600,T+1000):
            self.assertEqual(self.read(ts)["input_status"], "unavailable")
        self.publish(ready=False)
        self.assertIsNone(self.read()["start_ts"])
        self.publish()
        item = json.loads(self.report.read_text())
        item["cutoff_ts"] -= 300
        self.report.write_text(json.dumps(item))
        self.assertIsNone(self.read()["start_ts"])
        self.publish()
        item = json.loads(self.summary.read_text())
        for f in item["forecasts"]:
            f["cohort_sha256"] = "incorrect"
        self.summary.write_text(json.dumps(item))
        self.assertIsNone(self.read()["start_ts"])
        self.publish()
        self.window(T, 100, delay=1)
        self.assertIsNone(self.read()["start_ts"])
        self.assertFalse(self.audit())

    def test_resumes_with_valid_inputs_after_unavailable_source(self):
        self.read()
        before = self.audit()
        failed = sg.update(self.state, self.root / "absent", self.report, T+1800)
        self.assertEqual(failed["status"], "unavailable")
        self.assertEqual(self.audit(), before)
        self.assertFalse((self.root / "absent").exists())
        self.window(T+900, 100)
        self.window(T+1800, 120)
        self.window(T+2100, 125)
        self.publish(t=T+2100, selected=125)
        recovered = self.read(T+2150)
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(recovered["horizons_minutes"]["30"]["made"], 2)
        self.assertEqual(recovered["horizons_minutes"]["30"]["pending"], 1)

    def test_nonempty_wal_blocks_immutable_fallback(self):
        error = sqlite3.OperationalError("attempt to write a readonly database")
        with patch.object(sg, "_snapshot", return_value=((1, 1, 1), 3)), patch.object(
                sqlite3, "connect", side_effect=error) as connect:
            with self.assertRaises(sqlite3.OperationalError):
                with sg._features(self.features):
                    self.fail("unsafe read")
            self.assertEqual(connect.call_count, 1)

    def test_checkpointed_fallback_read_only_and_race_check(self):
        original = sqlite3.connect

        def simulate(name, **opts):
            if "immutable" not in name:
                raise sqlite3.OperationalError("attempt to write a readonly database")
            return original(name, **opts)

        with patch.object(sqlite3, "connect", side_effect=simulate):
            with sg._features(self.features) as check:
                self.assertEqual(check.execute("PRAGMA query_only").fetchone()[0], 1)
            with patch.object(sg, "_snapshot", side_effect=[((1,1,1),0), ((1,1,2),0)]):
                with self.assertRaises(sqlite3.OperationalError):
                    with sg._features(self.features):
                        pass


if __name__ == "__main__":
    unittest.main()
