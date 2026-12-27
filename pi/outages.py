#!/usr/bin/env python3
"""Notices when a camera sends no pictures, and when it does again, for the notifications of the web app.

One entry per outage: it appears after AFTER seconds without a picture, and gets its end when pictures have been coming
for STEADY seconds. The entries are kept in a file, so a restart of the page or the Pi neither repeats nor loses one.
webapp.py calls look() after every round of status questions.
"""
import json
import os
import threading
import time

AFTER = 120            # seconds without a picture
STEADY = 20            # seconds of pictures after which a camera counts as back; one that comes and goes stays one outage
GAP = 60               # the page itself was away that long (restart, Pi off): start counting anew
KEEP = 50


class Outages:
    def __init__(self, path, clock=time.time):
        self.path, self.clock, self.lock = path, clock, threading.Lock()
        self.last = {}                 # camera -> when its last picture came, or when it was first looked at
        self.since = {}                # camera -> since when pictures have been coming without a break
        self.looked = None
        try:
            self.list = [e for e in json.loads(path.read_text()) if {"id", "camera", "from", "to"} <= set(e)]
        except (OSError, ValueError, TypeError):
            self.list = []

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.list))
        os.replace(tmp, self.path)

    def _open(self, cid):
        return next((e for e in reversed(self.list) if e["camera"] == cid and e["to"] is None), None)

    def look(self, cameras):
        """cameras: {id: (age of the last picture in seconds or None, is it paused on purpose?)}. Returns what is new."""
        now, news = self.clock(), []
        with self.lock:
            if self.looked is None or not -5 < now - self.looked < GAP:        # or the clock was set
                self.last, self.since = {}, {}
            self.looked = now
            for cid in set(self.last) - set(cameras):
                self.last.pop(cid)
                self.since.pop(cid, None)
            for cid, (age, paused) in cameras.items():
                out = self._open(cid)
                self.last.setdefault(cid, now)
                if age is not None and age < 10:
                    self.last[cid] = now - age
                    if now - self.since.setdefault(cid, now) >= STEADY and out:
                        out["to"] = self.since[cid]
                        news.append(dict(out))
                    continue
                self.since.pop(cid, None)
                if paused:                     # an update restarts the camera; the time counts from its end
                    self.last[cid] = now
                elif not out and now - self.last[cid] >= AFTER:
                    out = {"id": max((e["id"] for e in self.list), default=0) + 1, "camera": cid, "from": self.last[cid], "to": None}
                    self.list = (self.list + [out])[-KEEP:]
                    news.append(dict(out))
            if news:
                self._save()
        return news

    def recent(self, cameras, n=20):
        """The last entries of these cameras, newest last."""
        with self.lock:
            return [dict(e) for e in self.list if e["camera"] in cameras][-n:]
