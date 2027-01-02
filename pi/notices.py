#!/usr/bin/env python3
"""Which notifications of the web app were dismissed. Kept on the Pi, so that one dismissed on the phone is gone on the PC too.

Only the page's own name for a notification is kept ("person:<camera>:<time>"). Recordings, photos and the entries
themselves are never touched, so a dismissal can be undone.
"""
import json
import os
import re
import threading

KEEP = 500                                         # far more than the page can show at once
KEY = re.compile(r"^[a-z]+:[A-Za-z0-9_.:+-]{1,120}$")


class Dismissed:
    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.rev = 0                               # the page asks for the list again when this has changed
        try:
            self.keys = [k for k in json.loads(path.read_text()) if isinstance(k, str) and KEY.match(k)][-KEEP:]
            self.rev = int(path.stat().st_mtime)
        except (OSError, ValueError, TypeError):
            self.keys = []

    def change(self, keys, back=False):
        """Dismisses these notifications, or brings them back."""
        if not isinstance(keys, list) or not 0 < len(keys) <= 200 or not all(isinstance(k, str) and KEY.match(k) for k in keys):
            raise ValueError("bad list of notifications")
        with self.lock:
            new = [k for k in self.keys if k not in set(keys)] + ([] if back else list(dict.fromkeys(keys)))
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(new[-KEEP:]))
            os.replace(tmp, self.path)
            self.keys = new[-KEEP:]
            self.rev += 1

    def view(self):
        with self.lock:
            return {"rev": self.rev, "keys": list(self.keys)}
