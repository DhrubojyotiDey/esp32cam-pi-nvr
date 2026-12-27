#!/usr/bin/env python3
"""Decides when a person is in front of a camera, from what the Pi's own detector (nanodet.py) sees.

The detector on the ESP32-S3 misses people who are clearly in its picture (measured 2026-12-27, docs/test-log.md). The
Pi's is better, but too slow for every picture. So the recorder has it look only while something moves (PERSON_CHECK=1 in
the camera's .env file). This file holds the rules; tools/person_check_recordings.py tries them on recordings.
"""
from collections import deque

PERSON_CONF = 0.45       # how sure the detector must be. A person close to the camera and cut off by its edge gets 0.4 to 0.6
MIN_HEIGHT = 0.12        # of the picture. With a wide lens somebody a few metres away has 0.22 to 0.27 (2026-12-27)
NEEDED, WINDOW = 2, 4.0  # so many pictures with a person within so many seconds
QUICK, SLOW = 0.5, 2.0   # seconds between two looks: at first, and when nobody was found in ...
PATIENCE = 12            # ... this many looks in a row, such as a curtain that keeps moving
QUIET = 60.0             # seconds after an alert in which nobody is looked for
STILL = 3.0              # somebody who stops moving is looked for this much longer


def touch(a, b):
    """Do two boxes (x, y, w, h) overlap?"""
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


class PersonCheck:
    def __init__(self, conf=PERSON_CONF, min_height=MIN_HEIGHT, quiet=QUIET):
        self.conf, self.min_height, self.quiet = conf, min_height, quiet
        self.moved = deque()          # (time, boxes) of the last moves
        self.hits = deque()           # (time, score, picture)
        self.looked = self.told = float("-inf")
        self.misses = 0

    def wants(self, now, boxes):
        """Is this picture worth a look? boxes: where something moves in it, as (x, y, w, h)."""
        if boxes:
            self.moved.append((now, boxes))
        while self.moved and now - self.moved[0][0] > STILL:
            self.moved.popleft()
        if not self.moved:
            self.misses = 0           # the next move is a new event
            return False
        if now - self.told < self.quiet or now - self.looked < (SLOW if self.misses >= PATIENCE else QUICK):
            return False
        self.looked = now
        return True

    def found(self, now, items, height, picture=None):
        """What the detector saw in a picture. Returns (score, picture) of the best one when it is time for an alert."""
        moved = [b for _, boxes in list(self.moved) for b in boxes]
        score = max((d["conf"] for d in items if d["label"] == "person" and d["conf"] >= self.conf
                     and d["h"] >= self.min_height * height
                     and any(touch((d["x"], d["y"], d["w"], d["h"]), b) for b in moved)), default=0)
        if not score:
            self.misses += 1
            return None
        self.misses = 0
        self.hits.append((now, score, picture))
        while now - self.hits[0][0] > WINDOW:
            self.hits.popleft()
        if len(self.hits) < NEEDED:
            return None
        best = max(self.hits, key=lambda h: h[1])
        self.hits.clear()
        self.told = now
        return best[1:]
