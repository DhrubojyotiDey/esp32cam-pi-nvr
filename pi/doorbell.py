#!/usr/bin/env python3
"""Doorbell person alerts for the MaixDuino (K210) camera.

The MaixDuino runs YOLO on every frame it captures and sends its detections
with the frame (X-Detections header on POST /api/v1/local-frame). The hub hands
each frame to Doorbell.observe(). A person must be seen in CONFIRM_FRAMES
frames inside CONFIRM_WINDOW_S seconds before an alert is sent, so a single
false detection never pages anyone. After an alert the camera stays quiet for
COOLDOWN_S seconds: one alert per visitor, not one per frame.

Alerts are shown as notifications on the Pi's streaming page: the page polls
recent() through the hub, and the photo is served from the Pi. The owner's rule
is that the doorbell feed stays on the Pi, so nothing leaves the LAN by default.

Optional, off unless NTFY_URL is set: also push a text-only alert through ntfy
(ATTACH_PHOTO=1 adds the photo; only use that with a self-hosted ntfy on the Pi).

Config: /etc/esp32cam-nvr.d/doorbell.env (KEY=VALUE lines), re-read when it
changes. Keep the ntfy topic out of git: anyone who knows it can read alerts.

  DOORBELL_CAMERAS=maixduino-gc0328   comma-separated camera ids
  NTFY_URL=https://ntfy.sh/<long-random-topic>
  NTFY_TOKEN=                         optional access token (self-hosted ntfy)
  ATTACH_PHOTO=0                      1 = attach the frame to the alert
  LIVE_URL=                           optional LAN link added to the alert text
  MIN_CONF=0.6                        YOLO person confidence threshold
  CONFIRM_FRAMES=3
  CONFIRM_WINDOW_S=3
  COOLDOWN_S=60
  SNAP_ROOT=/storage/cam              alert photos go to <root>/<camera>/doorbell/
"""
import json
import os
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime
from pathlib import Path

CONF_PATH = Path(os.environ.get("DOORBELL_ENV", "/etc/esp32cam-nvr.d/doorbell.env"))
DEFAULTS = {
    "DOORBELL_CAMERAS": "maixduino-gc0328",
    "NTFY_URL": "",
    "NTFY_TOKEN": "",
    "ATTACH_PHOTO": "0",
    "LIVE_URL": "",
    "MIN_CONF": "0.6",
    "CONFIRM_FRAMES": "3",
    "CONFIRM_WINDOW_S": "3",
    "COOLDOWN_S": "60",
    "SNAP_ROOT": "/storage/cam",
}


def _log(*a):
    print("doorbell:", *a, flush=True)


def read_env(path):
    out = {}
    try:
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def person_conf(items, min_conf):
    """Highest person confidence at or above min_conf in a detections list, else 0."""
    best = 0.0
    if not isinstance(items, list):
        return 0.0
    for d in items:
        if not isinstance(d, dict) or str(d.get("label", "")) != "person":
            continue
        try:
            c = float(d.get("conf", 0))
        except (TypeError, ValueError):
            continue
        if c >= min_conf and c > best:
            best = c
    return best


class Doorbell:
    def __init__(self, conf_path=CONF_PATH, sender=None, clock=time.time):
        self.conf_path = Path(conf_path)
        self.clock = clock
        self.sender = sender or self.send_ntfy
        self.lock = threading.Lock()
        self.hits = {}         # camera -> deque of timestamps with a confirmed-enough person
        self.last_alert = {}   # camera -> time of last alert
        self.alerts = deque(maxlen=50)  # newest last: dicts for the page
        self.next_id = 1
        self.stats = {"frames": 0, "person_frames": 0, "alerts": 0, "send_errors": 0,
                      "last_alert": None, "last_error": None}
        self._mtime = None
        self.cfg = dict(DEFAULTS)
        self.reload()
        self._restore()

    def _restore(self):
        """Takes the last alerts from the cameras' event logs, so a restart does not empty the page's list."""
        found = []
        for cid in self.cameras():
            f = Path(self.cfg.get("SNAP_ROOT", DEFAULTS["SNAP_ROOT"])) / cid / "events.jsonl"
            try:
                with open(f, "rb") as h:
                    h.seek(max(0, f.stat().st_size - (1 << 20)))       # motion is logged there too; the last MB is plenty
                    lines = h.read().decode("utf-8", "replace").splitlines()
            except OSError:
                continue
            for line in lines:
                if '"doorbell_alert"' not in line:
                    continue
                try:
                    r = json.loads(line)
                    when, conf = str(r["t"]), float(r["conf"])
                    photo = Path(r["photo"]).name if r.get("photo") else None
                except (ValueError, KeyError, TypeError):              # the first line can be cut off
                    continue
                found.append({"t": when, "camera": cid, "conf": conf, "title": "Person at the door", "photo": photo,
                              "message": "%s saw a person at %s (confidence %.2f)" % (cid, when[11:19], conf),
                              **({"by": r["by"]} if r.get("by") in ("camera", "pi") else {})})
        for a in sorted(found, key=lambda a: a["t"])[-self.alerts.maxlen:]:
            self.alerts.append({"id": self.next_id, **a})
            self.next_id += 1
        if self.alerts:
            self.stats["last_alert"] = self.alerts[-1]["t"]

    # ---------------------------------------------------------------- config
    def reload(self):
        try:
            m = self.conf_path.stat().st_mtime
        except OSError:
            m = None
        if m == self._mtime:
            return
        self._mtime = m
        cfg = dict(DEFAULTS)
        cfg.update(read_env(self.conf_path))
        self.cfg = cfg

    def _f(self, k):
        try:
            return float(self.cfg.get(k, DEFAULTS[k]))
        except (TypeError, ValueError):
            return float(DEFAULTS[k])

    def cameras(self):
        return {c.strip() for c in self.cfg.get("DOORBELL_CAMERAS", "").split(",") if c.strip()}

    # ---------------------------------------------------------------- main hook
    def observe(self, cid, detections, jpeg=None, ctype="image/jpeg"):
        """Feed one frame's detections. Returns True when an alert was started.

        detections: list of dicts, or the raw X-Detections JSON string.
        Never raises: a broken alert path must not break video ingest.
        """
        try:
            self.reload()
            if cid not in self.cameras():
                return False
            if isinstance(detections, (str, bytes)):
                try:
                    detections = json.loads(detections or "[]")
                except ValueError:
                    return False
            now = self.clock()
            conf = person_conf(detections, self._f("MIN_CONF"))
            with self.lock:
                self.stats["frames"] += 1
                if conf <= 0:
                    return False
                self.stats["person_frames"] += 1
                q = self.hits.setdefault(cid, deque())
                q.append(now)
                window = self._f("CONFIRM_WINDOW_S")
                while q and now - q[0] > window:
                    q.popleft()
                if len(q) < int(self._f("CONFIRM_FRAMES")):
                    return False
                last = self.last_alert.get(cid)
                if last is not None and now - last < self._f("COOLDOWN_S"):
                    return False
                self.last_alert[cid] = now
                q.clear()
            photo = jpeg if (jpeg and str(ctype).lower().startswith("image/jpeg")) else None
            threading.Thread(target=self._alert, args=(cid, conf, photo, now, "camera"), daemon=True).start()
            return True
        except Exception as e:  # noqa: BLE001 - must never break ingest
            _log("observe error:", e)
            return False

    def person(self, cid, conf, jpeg):
        """A person that has been confirmed already, by the recorder's own check. Returns True when an alert was started."""
        self.reload()
        if cid not in self.cameras():
            return False
        now = self.clock()
        with self.lock:
            last = self.last_alert.get(cid)
            if last is not None and now - last < self._f("COOLDOWN_S"):
                return False
            self.last_alert[cid] = now
        photo = jpeg if jpeg and jpeg[:2] == b"\xff\xd8" else None
        threading.Thread(target=self._alert, args=(cid, conf, photo, now, "pi"), daemon=True).start()
        return True

    # ---------------------------------------------------------------- alert
    def _save_photo(self, cid, photo, now):
        if not photo:
            return None
        try:
            d = Path(self.cfg.get("SNAP_ROOT", DEFAULTS["SNAP_ROOT"])) / cid / "doorbell"
            d.mkdir(parents=True, exist_ok=True)
            p = d / datetime.fromtimestamp(now).strftime("person_%Y-%m-%d_%H-%M-%S.jpg")
            p.write_bytes(photo)
            return p
        except OSError as e:
            _log("photo save failed:", e)
            return None

    def _event(self, cid, rec):
        try:
            d = Path(self.cfg.get("SNAP_ROOT", DEFAULTS["SNAP_ROOT"])) / cid
            d.mkdir(parents=True, exist_ok=True)
            rec = {"t": datetime.now().isoformat(timespec="seconds"), "event": "doorbell_alert", **rec}
            with open(d / "events.jsonl", "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as e:
            _log("event log failed:", e)

    def _alert(self, cid, conf, photo, now, by):
        path = self._save_photo(cid, photo, now)
        when = datetime.fromtimestamp(now).strftime("%H:%M:%S")
        title = "Person at the door"
        msg = "%s saw a person at %s (confidence %.2f)" % (cid, when, conf)
        live = self.cfg.get("LIVE_URL", "").strip()
        if live:
            msg += " - live view: " + live
        with self.lock:
            rec = {"id": self.next_id, "t": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
                   "camera": cid, "conf": round(conf, 3), "title": title, "message": msg,
                   "photo": path.name if path else None, "by": by}      # by: whose detector it was
            self.next_id += 1
            self.alerts.append(rec)
            self.stats["alerts"] += 1
            self.stats["last_alert"] = rec["t"]
        ok, err = None, None
        if self.cfg.get("NTFY_URL", "").strip():
            attach = photo if self.cfg.get("ATTACH_PHOTO", "0").strip() == "1" else None
            try:
                ok = bool(self.sender(title, msg, attach))
            except Exception as e:  # noqa: BLE001
                ok, err = False, str(e)[:200]
            if not ok:
                with self.lock:
                    self.stats["send_errors"] += 1
                    self.stats["last_error"] = err or "not sent"
        self._event(cid, {"t": rec["t"], "conf": round(conf, 3), "photo": str(path) if path else None, "by": by,
                          "pushed": ok, "error": err})
        _log("alert", cid, "conf=%.2f" % conf, "photo=%s" % (path.name if path else None),
             "" if ok is None else ("pushed" if ok else "push FAILED " + (err or "")))

    def recent(self, since=0, cid=None):
        """Alerts with id > since (newest last), for the streaming page."""
        with self.lock:
            return [a for a in self.alerts if a["id"] > since and (cid is None or a["camera"] == cid)]

    def photo_path(self, cid, name):
        """Safe path of a saved alert photo, or None."""
        if cid not in self.cameras() or not name or "/" in name or "\\" in name or name.startswith("."):
            return None
        if not (name.startswith("person_") and name.endswith(".jpg")):
            return None
        p = Path(self.cfg.get("SNAP_ROOT", DEFAULTS["SNAP_ROOT"])) / cid / "doorbell" / name
        return p if p.is_file() else None

    def send_ntfy(self, title, message, photo=None):
        url = self.cfg.get("NTFY_URL", "").strip()
        if not url:
            raise RuntimeError("NTFY_URL not set")
        headers = {"Title": title, "Tags": "bell,bust_in_silhouette", "Priority": "high"}
        tok = self.cfg.get("NTFY_TOKEN", "").strip()
        if tok:
            headers["Authorization"] = "Bearer " + tok
        if photo:
            # ntfy: a PUT body is the attachment; the text goes in the Message header.
            headers["Message"] = message
            headers["Filename"] = "door.jpg"
            req = urllib.request.Request(url, data=photo, headers=headers, method="PUT")
        else:
            req = urllib.request.Request(url, data=message.encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300

    def test(self, cid, photo=None):
        """Send a test alert now, ignoring confirmation and cooldown."""
        self.reload()
        return bool(self.sender("Doorbell test", "Test alert from %s" % cid, photo))

    def status(self):
        with self.lock:
            s = dict(self.stats)
        s["push_configured"] = bool(self.cfg.get("NTFY_URL"))
        s["cameras"] = sorted(self.cameras())
        s["attach_photo"] = self.cfg.get("ATTACH_PHOTO", "0").strip() == "1"
        s["min_conf"] = self._f("MIN_CONF")
        s["confirm_frames"] = int(self._f("CONFIRM_FRAMES"))
        s["confirm_window_s"] = self._f("CONFIRM_WINDOW_S")
        s["cooldown_s"] = self._f("COOLDOWN_S")
        return s
