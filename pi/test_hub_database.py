#!/usr/bin/env python3
"""Tests hub_patch_database.py on the hub in this folder: python3 pi/test_hub_database.py"""
import importlib.util, json, os, sqlite3, sys, tempfile, time, unittest
from pathlib import Path

HERE, W = Path(__file__).resolve().parent, Path(tempfile.mkdtemp())
(W / "conf").mkdir()
(W / "conf" / "cam-a.env").write_text("CAM_ID=cam-a\nSTREAM_PORT=1\nPUSH_MODE=1\n")
os.environ.update(CONF_DIR=str(W / "conf"), CAMERAS_JSON=str(W / "none"), HUB_DB=str(W / "hub.sqlite3"), ALERT_DIR=str(W / "alerts"))
sys.path.insert(0, str(HERE))
import hub_patch_database as change

code = (HERE / "nvr_hub.py").read_text(encoding="utf-8")
(W / "hub.py").write_text(code if "def save_metrics" in code else change.patch(code), encoding="utf-8")
spec = importlib.util.spec_from_file_location("hub", W / "hub.py")
hub = importlib.util.module_from_spec(spec); spec.loader.exec_module(hub); hub.init_db()


class Test(unittest.TestCase):
    def test_settings_change_is_seen_at_once(self):
        self.assertTrue(hub.settings("cam-a")["engines"]["k210"]["enabled"])
        hub.settings("cam-a")["engines"]["k210"]["enabled"] = "changed by a caller"
        self.assertIs(hub.settings("cam-a")["engines"]["k210"]["enabled"], True)
        c = hub.db(); c.execute("UPDATE ai_settings SET value=? WHERE camera='cam-a' AND engine='k210'", (json.dumps({"enabled": False}),)); c.commit(); c.close()
        self.assertFalse(hub.settings("cam-a")["engines"]["k210"]["enabled"])

    def test_results_of_the_last_minute(self):
        for skipped in (0, 2, 3): hub.add_metric("cam-a", "pi", 100, 50, 10, skipped)
        m = hub.metric("cam-a", "pi")
        self.assertEqual((m["results_60s"], m["avg_inference_ms"], m["skipped_frames"]), (3, 50, 5))
        for r in hub.METRICS[("cam-a", "pi")]: r["ts"] -= 100
        m = hub.metric("cam-a", "pi")
        self.assertEqual((m["results_60s"], m["last_result_age_s"] >= 100), (0, True))
        hub.add_metric("cam-a", "pi"); self.assertEqual(len(hub.METRICS[("cam-a", "pi")]), 1)
        self.assertIsNone(hub.metric("cam-a", "esp32")["last_result_age_s"])

    def test_a_busy_database_does_not_stop_readers_or_results(self):
        hub.settings("cam-a"); busy = sqlite3.connect(hub.DB_PATH); busy.execute("BEGIN IMMEDIATE"); t = time.time()
        try: hub.settings("cam-a"); hub.add_metric("cam-a", "k210"); hub.db().execute("SELECT * FROM pair_requests").fetchall()
        finally: busy.rollback(); busy.close()
        self.assertLess(time.time() - t, 1)


if __name__ == "__main__":
    unittest.main()
