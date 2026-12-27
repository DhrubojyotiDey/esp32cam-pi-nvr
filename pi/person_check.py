#!/usr/bin/env python3
"""Decides when a person is in front of a camera, from what the Pi's own detector (nanodet.py) sees.

The detector on the ESP32-S3 misses people who are clearly in its picture (measured 2026-12-27, docs/test-log.md). The
Pi's is better, but one look takes it 0.3 to 0.5 s. So the recorder has it look only when something moves (PERSON_CHECK=1
in the camera's .env file): quickly where it is usually still, and now and then where something moves all the time, such
as a tree. This file holds the rules; tools/person_check_recordings.py tries them on recordings.
"""
from collections import deque

import numpy as np

PERSON_CONF = 0.45       # how sure the detector must be. A person close to the camera and cut off by its edge gets 0.4 to 0.6
MIN_HEIGHT = 0.12        # of the picture. With a wide lens somebody a few metres away has 0.22 to 0.27 (2026-12-27)
NEEDED, WINDOW = 2, 6.0  # so many pictures with a person within so many seconds
QUICK, SLOW = 0.5, 3.0   # seconds between two looks
AT_ONCE, REFILL = 30, 0.2    # so many quick looks in a row, and how many come back per second
CELLS = (16, 12)         # the picture is divided into so many columns and rows, to learn where it usually moves
MEMORY = 600.0           # seconds; how long that takes. With 120, a visitor's own place was "usual" after 6 s
USUAL = 0.05             # share of the time from which on motion in a place is nothing special
QUIET = 60.0             # seconds after an alert in which nobody is looked for
STILL = 3.0              # somebody who stops moving is looked for this much longer


def touch(a, b):
    """Do two boxes (x, y, w, h) overlap?"""
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


class PersonCheck:
    def __init__(self, conf=PERSON_CONF, min_height=MIN_HEIGHT, quiet=QUIET):
        self.conf, self.min_height, self.quiet = conf, min_height, quiet
        self.usual = np.zeros(CELLS[::-1], np.float32)      # share of the time in which each cell moves
        self.seen = None              # when wants() was last asked
        self.moved = deque()          # (time, boxes, is it special?) of the last moves
        self.hits = deque()           # (time, score, picture)
        self.looked = self.told = float("-inf")
        self.quick = float(AT_ONCE)   # quick looks left

    def _cells(self, box, size):
        x, y, w, h = box
        cw, ch = size[0] / CELLS[0], size[1] / CELLS[1]
        return slice(int(y / ch), int((y + h - 1) / ch) + 1), slice(int(x / cw), int((x + w - 1) / cw) + 1)

    def _learn(self, now, boxes, size):
        """Notes where it moves. Returns whether one of the boxes is where it is usually still."""
        special = any(self.usual[self._cells(b, size)].mean() < USUAL for b in boxes)
        passed = min(now - self.seen, 1.0) if self.seen is not None else 0.0
        self.seen = now
        moving = np.zeros_like(self.usual)
        for b in boxes:
            moving[self._cells(b, size)] = 1
        self.usual += (moving - self.usual) * (passed / MEMORY)
        self.quick = min(AT_ONCE, self.quick + passed * REFILL)
        return special

    def wants(self, now, boxes, size):
        """Is this picture worth a look? boxes: where something moves in it, as (x, y, w, h). size: its width and height."""
        special = self._learn(now, boxes, size)
        if boxes:
            self.moved.append((now, boxes, special))
        while self.moved and now - self.moved[0][0] > STILL:
            self.moved.popleft()
        if not self.moved or now - self.told < self.quiet:
            return False
        quick = self.quick >= 1 and (bool(self.hits) and now - self.hits[-1][0] < WINDOW or any(m[2] for m in self.moved))
        if now - self.looked < (QUICK if quick else SLOW):
            return False
        self.quick -= quick
        self.looked = now
        return True

    def found(self, now, items, height, picture=None):
        """What the detector saw in a picture. Returns (score, picture) of the best one when it is time for an alert."""
        moved = [b for _, boxes, _ in list(self.moved) for b in boxes]
        score = max((d["conf"] for d in items if d["label"] == "person" and d["conf"] >= self.conf
                     and d["h"] >= self.min_height * height
                     and any(touch((d["x"], d["y"], d["w"], d["h"]), b) for b in moved)), default=0)
        if not score:
            return None
        self.quick = max(self.quick, 4.0)      # make sure soon
        self.hits.append((now, score, picture))
        while now - self.hits[0][0] > WINDOW:
            self.hits.popleft()
        if len(self.hits) < NEEDED:
            return None
        best = max(self.hits, key=lambda h: h[1])
        self.hits.clear()
        self.told = now
        return best[1:]
