#!/usr/bin/env python3
"""Tests that "recording" means a growing file, and that a disk that has gone away doesn't stop the pictures: python3 pi/test_recording.py"""
import os, signal, sys, tempfile, threading, time, unittest
from pathlib import Path

HERE, W = Path(__file__).resolve().parent, Path(tempfile.mkdtemp())
os.environ.update(CAM_ID="cam-a", STORAGE_DIR=str(W / "video"), VIEW_DIR=str(W / "view"), REQUIRE_MOUNT="", RECORD_FPS="10", CONF_DIR=str(W), CAMERAS_JSON=str(W / "none"),
                  WEBAPP_STATE=str(W / "webapp.json"))
sys.path.insert(0, str(HERE))
import numpy as np
import cam_nvr, webapp


def until(what, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return True
        time.sleep(.05)
    return False


class Recording(unittest.TestCase):
    def test_a_disk_that_has_gone_away(self):
        S, REC = cam_nvr.S, cam_nvr.REC
        cam_nvr.NOT_GROWING = 6
        health = lambda: S.recording and REC.saving()

        def camera():
            noise = np.random.default_rng(1)
            while not cam_nvr.STOP.wait(.1):
                with S.lock:
                    S.raw, S.raw_ts = noise.integers(0, 255, (240, 320, 3), np.uint8), time.time()
                S.fresh.set()
        for fn in (cam_nvr.writer_loop, camera, lambda: cam_nvr.growth_loop(.2)):
            threading.Thread(target=fn, daemon=True).start()
        try:
            self.assertTrue(until(health))
            self.assertTrue(until(lambda: (cam_nvr.recorded(REC.proc.pid) or ("", 0))[1] > 0))
            name = cam_nvr.recorded(REC.proc.pid)[0]
            self.assertTrue((W / "video" / "segments" / name).is_file())
            time.sleep(8)
            self.assertTrue(health(), "goes on")
            ffmpeg = REC.proc.pid
            os.kill(ffmpeg, signal.SIGSTOP)               # waits like a program whose disk doesn't answer
            time.sleep(3)
            self.assertTrue(health(), "a disk may be slow for a moment")
            self.assertTrue(until(lambda: not health(), 6))
            os.kill(ffmpeg, signal.SIGCONT)
            self.assertTrue(until(health, 5))
            REC.proc.kill()                               # ffmpeg itself fails: a new one goes on
            self.assertTrue(until(lambda: REC.proc and REC.proc.pid != ffmpeg and REC.proc.poll() is None and cam_nvr.recorded(REC.proc.pid)))
            self.assertTrue(health())
        finally:
            cam_nvr.STOP.set()
            REC.shutdown()

    def test_events_do_not_wait_for_the_disk(self):
        frame, waits, wrote = np.zeros((48, 64, 3), np.uint8), threading.Event(), []
        threading.Thread(target=cam_nvr.disk_loop, daemon=True).start()
        cam_nvr.to_disk("test", waits.wait)               # the disk hangs
        e, t = cam_nvr.Events(), time.monotonic()
        for i in range(100):
            e.update(frame, [(1, 1, 5, 5)] if i % 2 else [], 1000.0 + i * 10)
        self.assertLess(time.monotonic() - t, 2)
        self.assertTrue(cam_nvr.DISK_JOBS.full())
        waits.set()
        self.assertTrue(until(cam_nvr.DISK_JOBS.empty, 5))
        time.sleep(.2)
        self.assertIn("motion_start", (W / "video" / "events.jsonl").read_text())
        self.assertTrue(list((W / "video" / "snapshots").glob("snap_*.jpg")))


class Notice(unittest.TestCase):
    def test_one_entry_for_all_cameras(self):
        clock = [1_000_000.0]
        webapp.OUTAGES = webapp.Outages(W / "outages.json", lambda: clock[0])
        webapp.workers = lambda: {"a": {}, "b": {}}
        webapp.is_removed, webapp.fw_update.updating = lambda c: False, lambda c: None

        def run(seconds, a, b):
            webapp.HEALTH.update(a=a, b=b)
            for _ in range(seconds // 5):
                clock[0] += 5
                webapp.look_for_outages()
            return [(e["camera"], bool(e["to"])) for e in webapp.OUTAGES.recent({"a", "b", webapp.SAVING})]
        good, lost = {"last_frame_age_s": .1, "recording": True}, {"last_frame_age_s": .1, "recording": False}
        self.assertEqual(run(300, good, good), [])
        self.assertEqual(run(100, good, lost) + run(30, good, good), [], "a restart of the recorder")
        self.assertEqual(run(300, good, {**lost, "paused": True}), [], "a firmware update")
        self.assertEqual(run(300, lost, lost), [(webapp.SAVING, False)])
        self.assertEqual(run(60, good, good), [(webapp.SAVING, True)])
        self.assertEqual(run(300, good, {}), [(webapp.SAVING, True), ("b", False)], "a camera without pictures is another matter")


if __name__ == "__main__":
    unittest.main()
