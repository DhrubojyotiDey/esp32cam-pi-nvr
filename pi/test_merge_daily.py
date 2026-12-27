#!/usr/bin/env python3
"""Tests the nightly clean-up on a small pretend recording folder (needs ffmpeg): python3 pi/test_merge_daily.py"""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
DAY = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
TODAY = time.strftime("%Y-%m-%d")


def clip(path, size="64x48", seconds=2):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"testsrc=s={size}:r=5:d={seconds}", "-c:v", "libx264",
                    "-preset", "ultrafast", str(path)], check=True)


def age(path, days):
    t = time.time() - days * 86400
    os.utime(path, (t, t))


class T(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cam, self.conf = self.dir / "cam", self.dir / "conf"
        self.seg = self.cam / "segments"
        for i in range(3):
            clip(self.seg / f"cam_{DAY}_0{i}-00-00.ts")
        clip(self.seg / f"cam_{TODAY}_00-00-00.ts")
        self.conf.mkdir()
        (self.conf / "cam.env").write_bytes(f"STORAGE_DIR={self.cam}\r\nREQUIRE_MOUNT=/\r\nRETENTION_DAYS=60\r\nMIN_FREE_GB=0\r\n".encode())
        (self.conf / "doorbell.env").write_text("DOORBELL=1\n")

    def files(self):
        return sorted(str(p.relative_to(self.cam)) for p in self.cam.rglob("*") if p.is_file())

    def run_it(self, *args):
        r = subprocess.run([HERE / "merge_all.sh", *args], env={**os.environ, "CONF": str(self.conf)}, capture_output=True, text=True)
        return r.stdout + r.stderr

    def old_files(self):
        clip(self.cam / "daily" / "2026-01-01.mkv")
        clip(self.seg / "cam_2026-01-02_00-00-00.ts")
        clip(self.cam / "daily" / "young.mkv")
        (self.cam / "snapshots").mkdir()
        (self.cam / "snapshots" / "old.jpg").write_bytes(b"x")
        for p, d in (("daily/2026-01-01.mkv", 61.5), ("segments/cam_2026-01-02_00-00-00.ts", 61.5), ("daily/young.mkv", 59), ("snapshots/old.jpg", 31.5)):
            age(self.cam / p, d)

    def test_list_changes_nothing(self):
        self.old_files()
        (self.seg / f"cam_{DAY}_09-00-00.ts").write_bytes(b"broken")
        before = self.files()
        out = self.run_it("--list")
        self.assertEqual(self.files(), before)
        self.assertIn(f"would merge 3 segments of {DAY}", out)
        self.assertIn("would move to", out)
        for name in ("2026-01-01.mkv", "cam_2026-01-02_00-00-00.ts", "old.jpg"):
            self.assertRegex(out, f"would delete .*{name}")
        self.assertNotIn("young", out)
        self.assertNotIn("doorbell", out)
        self.assertNotIn("not mounted", out)

    def test_merge_and_prune(self):
        self.old_files()
        out = self.run_it()
        self.assertIn("merged 3 segments", out)
        self.assertEqual(self.files(), [f"daily/{DAY}.mkv", "daily/young.mkv", f"segments/cam_{TODAY}_00-00-00.ts"])
        n = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0",
                            str(self.cam / "daily" / f"{DAY}.mkv")], capture_output=True, text=True).stdout.strip()
        self.assertEqual(n, "30")
        self.assertIn("already exists" if (self.seg / f"cam_{DAY}_00-00-00.ts").exists() else "no segments", self.run_it())

    def test_turned_camera_keeps_its_segments_but_old_files_go(self):
        self.old_files()
        clip(self.seg / f"cam_{DAY}_05-00-00.ts", "48x64")
        self.assertIn("more than one picture size", self.run_it())
        left = self.files()
        self.assertEqual(sum(DAY in f for f in left), 4)
        self.assertNotIn("daily/2026-01-01.mkv", left)

    def test_only_broken_segments(self):
        for p in self.seg.glob(f"cam_{DAY}_*"):
            p.write_bytes(b"broken")
        self.assertIn("no readable segments", self.run_it())
        self.assertEqual(sum(f.startswith("segments/bad/") for f in self.files()), 3)

    def test_disk_missing(self):
        (self.conf / "cam.env").write_text(f"STORAGE_DIR={self.cam}\nREQUIRE_MOUNT=/no/such/disk\n")
        before = self.files()
        self.assertIn("not mounted", self.run_it())
        self.assertEqual(self.files(), before)

    def test_low_disk(self):
        with (self.conf / "cam.env").open("a") as f:
            f.write("MIN_FREE_GB=99999999\n")
        clip(self.cam / "daily" / "2026-01-01.mkv")
        before = self.files()
        self.assertIn("would delete the oldest daily files", self.run_it("--list"))
        self.assertEqual(self.files(), before)
        self.assertIn("low disk", self.run_it())
        self.assertFalse(list((self.cam / "daily").glob("2026-01-01.mkv")))


if __name__ == "__main__":
    unittest.main()
