#!/usr/bin/env python3
"""Tests the notice "camera is offline / is back": python3 pi/test_outages.py"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from outages import Outages


class Clock:
    t = 1_000_000.0

    def __call__(self):
        return self.t


class T(unittest.TestCase):
    def setUp(self):
        self.path, self.clock = Path(tempfile.mkdtemp()) / "state" / "outages.json", Clock()
        self.o = Outages(self.path, self.clock)

    def run_for(self, seconds, age=0, paused=False, step=5, cid="cam"):
        """The status is asked every step seconds. age None: the recorder has no picture or doesn't answer. Returns the news."""
        news = []
        for _ in range(int(seconds / step)):
            self.clock.t += step
            news += self.o.look({cid: (age, paused)})
        return news

    def test_one_notice_after_two_minutes_and_one_when_back(self):
        self.run_for(60)
        last = self.clock.t
        self.assertEqual(self.run_for(115, None), [])
        news = self.run_for(3600, None)
        self.assertEqual([(e["camera"], e["from"], e["to"]) for e in news], [("cam", last, None)])
        news = self.run_for(60)
        self.assertEqual([(e["id"], e["to"]) for e in news], [(1, last + 115 + 3600 - 115 % 5 + 5)])
        self.assertEqual(self.run_for(3600), [])
        self.assertEqual(len(self.o.recent({"cam"})), 1)

    def test_an_old_picture_counts_from_its_own_time(self):
        self.run_for(60)
        last = self.clock.t
        news = []
        for age in range(5, 200, 5):
            self.clock.t += 5
            news += self.o.look({"cam": (age, False)})
        self.assertEqual([e["from"] for e in news], [last])

    def test_short_gaps_and_flapping(self):
        self.run_for(60)
        for _ in range(10):
            self.assertEqual(self.run_for(100, None) + self.run_for(10), [], "less than two minutes at a time")
        self.assertEqual(len(self.run_for(130, None)), 1)
        for _ in range(10):                          # comes back for a moment only
            self.assertEqual(self.run_for(15) + self.run_for(200, None), [])
        self.assertEqual([bool(e["to"]) for e in self.run_for(30)], [True])

    def test_nothing_during_an_update(self):
        self.run_for(60)
        self.assertEqual(self.run_for(600, None, paused=True) + self.run_for(100, None) + self.run_for(60), [])
        self.assertEqual(self.run_for(600, None, paused=True) + self.run_for(115, None), [])
        self.assertEqual(len(self.run_for(10, None)), 1, "but when it doesn't come back afterwards")

    def test_restart_of_the_page_or_the_pi(self):
        self.run_for(60)
        self.assertEqual(len(self.run_for(130, None)), 1)
        self.clock.t += 3600                         # the Pi was off
        self.o = Outages(self.path, self.clock)
        self.assertEqual(self.run_for(600, None), [], "still the same outage")
        self.clock.t += 3600
        self.o = Outages(self.path, self.clock)
        self.assertEqual([bool(e["to"]) for e in self.run_for(60)], [True])
        self.clock.t += 3600
        self.o = Outages(self.path, self.clock)
        self.assertEqual(self.run_for(100, None) + self.run_for(60), [], "a camera may take a while after a start")
        self.assertEqual(len(json.loads(self.path.read_text())), 1)

    def test_the_clock_is_set(self):
        self.run_for(60)
        self.clock.t += 90000
        self.assertEqual(self.run_for(60, None), [])
        self.clock.t -= 50000
        self.assertEqual(self.run_for(60, None), [])

    def test_several_cameras_and_a_removed_one(self):
        for _ in range(40):
            self.clock.t += 5
            self.o.look({"a": (None, False), "b": (1, False), "c": (None, False)})
        self.assertEqual({e["camera"] for e in self.o.recent({"a", "b", "c"})}, {"a", "c"})
        self.assertEqual({e["camera"] for e in self.o.recent({"a", "b"})}, {"a"})
        self.o.look({"a": (None, False)})
        self.assertEqual(set(self.o.last), {"a"})

    def test_a_damaged_file(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("[{")
        self.assertEqual(Outages(self.path, self.clock).recent({"cam"}), [])


if __name__ == "__main__":
    unittest.main()
