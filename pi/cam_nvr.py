#!/usr/bin/env python3
"""ESP32-CAM NVR for a Raspberry Pi.

This process is the ONLY client of the camera. It:
  * records timestamped H.264 segments on the HDD with current motion and AI overlays
  * runs motion detection and draws bounding boxes on a separate live stream
  * serves that live stream (MJPEG) to everyone else on the LAN
  * logs motion events + saves annotated snapshots

Config is read from environment variables (see esp32cam-nvr.env).
"""
import os

# Must be set before cv2 is imported: fail stalled camera reads after 15 s.
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rw_timeout;15000000")

import base64
import concurrent.futures
import http.client
from collections import deque
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlparse, urlunparse
import json
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np

import camera_address
from person_check import PersonCheck
from view import View, clean as clean_view


# ------------------------------------------------------------------ config
def _env(name, default, cast=str):
    v = os.environ.get(name)
    return cast(v) if v not in (None, "") else default


CAM_URL = _env("CAM_URL", "http://192.168.1.50:81/stream")
CAMERA_CONF_DIR = Path(_env("CAMERA_CONF_DIR", "/etc/esp32cam-nvr.d"))
PUSH_MODE = _env("PUSH_MODE", 0, int) == 1
STORAGE = Path(_env("STORAGE_DIR", "/mnt/hdd/cam"))
REQUIRE_MOUNT = os.environ.get("REQUIRE_MOUNT", "/mnt/hdd")  # set to empty to disable the check
RECORD_FPS = _env("RECORD_FPS", 8.0, float)
SEGMENT_SECONDS = _env("SEGMENT_SECONDS", 600, int)
ENCODER = _env("ENCODER", "libx264")  # or h264_v4l2m2m (Pi 4 hardware encoder)
PRESET = _env("X264_PRESET", "veryfast")
CRF = _env("X264_CRF", 27, int)
HW_BITRATE = _env("HW_BITRATE", "2M")
# OpenCV threads per recorder. More threads cost more processor time in total and, on the busy Pi, save no time.
CV_THREADS = _env("CV_THREADS", 1, int)
cv2.setNumThreads(CV_THREADS)
TIMESTAMP = _env("TIMESTAMP", 1, int)

STREAM_PORT = _env("STREAM_PORT", 8081, int)
STREAM_FPS = _env("STREAM_FPS", 8.0, float)
STREAM_QUALITY = _env("STREAM_QUALITY", 70, int)
STREAM_USER = _env("STREAM_USER", "")
STREAM_PASS = _env("STREAM_PASS", "")

DETECT_WIDTH = _env("DETECT_WIDTH", 320, int)
MOTION_SENS = _env("MOTION_SENS", 32, int)            # MOG2 varThreshold, lower = more sensitive
# Motion detection is pure Pi CPU: it decodes, runs MOG2 and draws red boxes on
# every frame. Set MOTION_ENABLED=0 for a camera that does not need it (e.g. the
# MaixDuino, whose K210 is reserved for high-resolution capture) to stop both the
# CPU cost and the boxes being burned into the live view.
MOTION_ENABLED = _env("MOTION_ENABLED", 1, int) == 1
MOTION_MIN_AREA_PCT = _env("MOTION_MIN_AREA_PCT", 0.15, float)  # % of frame area
MOTION_FPS = _env("MOTION_FPS", 8.0, float)           # pictures per second searched for motion; the others keep the last boxes
MOTION_HOLD = _env("MOTION_HOLD", 3.0, float)         # seconds without motion before event ends
SNAPSHOT_EVERY = _env("SNAPSHOT_EVERY", 30.0, float)  # while motion continues

WATCHDOG_SECONDS = _env("WATCHDOG_SECONDS", 90, int)
BIND_HOST = _env("BIND_HOST", "0.0.0.0")
NANODET_MODEL = Path(_env("NANODET_MODEL", "/opt/esp32cam-nvr/models/object_detection_nanodet_2022nov.onnx"))


VIEW_FILE = Path(_env("VIEW_DIR", "/var/lib/esp32cam-nvr/view")) / f"{_env('CAM_ID', 'camera')}.json"
VIEW = View.load(VIEW_FILE)    # picture changes made here for the camera; replaced as a whole by POST /view
# Shortest time between two checks by the Pi's own detector. 0 = as often as the Pi can.
PI_DETECT_INTERVAL = _env("PI_DETECT_INTERVAL", 0.0, float)
# 1 = the Pi's detector looks for a person while something moves and raises the alert, see person_check.py. For cameras
# whose own detection is missing or weak. It works on what the recorders leave over of the processor.
PERSON_CHECK = _env("PERSON_CHECK", 0, int) == 1
PERSON_CONF = _env("PERSON_CONF", 0.45, float)
HUB_URL = _env("HUB_URL", "http://127.0.0.1:8080")


def log(*a):
    print(datetime.now().strftime("%F %T"), *a, flush=True)


# ------------------------------------------------------------------ shared state
class Shared:
    def __init__(self):
        self.lock = threading.Lock()
        self.raw = None
        self.source = None      # the same frame before VIEW changed it
        self.view_ms = 0.0
        self.raw_ts = 0.0
        self.boxes = []
        self.frames = 0
        self.last_frame_time = time.time()
        self.frame_times = deque()
        self.cond = threading.Condition()
        self.fresh = threading.Event()   # a new picture for the recorder
        self.jpeg = None
        self.jpeg_id = 0
        self.viewers = 0
        self.motion = False
        self.recording = False
        self.detections = {}
        self.frame_ai_boxes = None
        self.ai_config = {"engines": {}}
        self.ai_posts = 0
        self.pi_inference_ms = None
        self.pi_queue_wait_ms = None
        self.pi_skipped = 0

    def mark_frame(self, now):
        self.frames += 1
        self.last_frame_time = now
        self.frame_times.append(now)
        cutoff = now - 10.0
        while self.frame_times and self.frame_times[0] < cutoff:
            self.frame_times.popleft()

    def capture_fps(self, now):
        cutoff = now - 10.0
        while self.frame_times and self.frame_times[0] < cutoff:
            self.frame_times.popleft()
        if len(self.frame_times) < 2 or now - self.frame_times[-1] > 3.0:
            return 0.0
        span = self.frame_times[-1] - self.frame_times[0]
        return round((len(self.frame_times) - 1) / span, 1) if span > 0 else 0.0


S = Shared()
STOP = threading.Event()
PUSH_FRAME_LOCK = threading.Lock()


# ------------------------------------------------------------------ drawing
def stamp(img, text=None):
    """Timestamp on a solid dark strip (renders the same on every OpenCV version)."""
    text = text or datetime.now().strftime("%F %T")
    h = img.shape[0]
    scale = max(0.5, h / 1100)
    (tw, th), base = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 1)
    x, y = 8, h - 10
    cv2.rectangle(img, (x - 4, y - th - 6), (x + tw + 4, y + base + 4), (0, 0, 0), -1)
    cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255), 1, cv2.LINE_AA)


AI_BOX_TTL = _env("AI_BOX_TTL", 5.0, float)   # seconds a pushed label stays on the live view
# Areas where detections are ignored, in source-frame pixels: "x,y,w,h;x,y,w,h". A detection whose
# centre falls inside is dropped (e.g. a bracket the Pi model keeps calling "person"). Empty = none.
def _zones(v):
    out = []
    for part in (v or "").split(";"):
        try:
            x, y, w, h = [int(float(n)) for n in part.split(",")]
            out.append((x, y, w, h))
        except ValueError:
            pass
    return out
AI_IGNORE_ZONES = _zones(_env("AI_IGNORE_ZONES", ""))


AI_BOX_TTL = _env("AI_BOX_TTL", 5.0, float)
ENGINE_COLORS = {"k210": (0, 165, 255), "pi": (255, 255, 0), "esp32": (255, 0, 255)}
ENGINE_TAGS = {"k210": "K210", "pi": "PI", "esp32": "ESP32"}

def store_detections(engine, items, iw, ih, inference_ms=0):
    now = time.time()
    zones = AI_IGNORE_ZONES
    if zones and engine == "pi":     # this engine sees the changed picture, zones are in the camera's own
        sw, sh = (ih, iw) if VIEW.values["rotate"] in (90, 270) else (iw, ih)
        zones = [VIEW.map_box(*z, sw, sh)[:4] for z in zones]
    if zones and items:
        items = [d for d in items if not any(zx <= d["x"] + d["w"] / 2.0 < zx + zw and zy <= d["y"] + d["h"] / 2.0 < zy + zh
                                             for zx, zy, zw, zh in zones)]
    with S.lock:
        S.detections[engine] = {"items": list(items), "iw": iw, "ih": ih, "ts": now,
                                "inference_ms": inference_ms}
        S.ai_posts += 1
    log_ai_event(engine, items)
    with S.cond:
        S.cond.notify_all()
    return items

def place_boxes(engine, items, iw, ih, fw, fh):
    """Scale detections (found on an iw x ih picture) to the fw x fh frame that is shown.

    A detector on the camera saw the picture before VIEW turned it; the Pi's detector, and a K210
    that fetches /small.jpg from here, saw it afterwards.
    """
    out = []
    before = engine == "esp32" or (engine == "k210" and PUSH_MODE)
    for d in items:
        x, y, w, h, bw, bh = d["x"], d["y"], d["w"], d["h"], iw, ih
        if before:
            x, y, w, h, bw, bh = VIEW.map_box(x, y, w, h, iw, ih)
        sx, sy = fw / float(bw), fh / float(bh)
        out.append((int(x*sx), int(y*sy), int(w*sx), int(h*sy), d.get("label", "?"), float(d.get("conf", 0)), engine))
    return out

def change_view(frame):
    """Apply VIEW to a new camera frame and note how long it took."""
    t = time.perf_counter()
    out = VIEW.apply(frame)
    S.view_ms += 0.1 * ((time.perf_counter() - t) * 1000 - S.view_ms)
    return out

def ai_boxes_for(frame):
    with S.lock:
        results = dict(S.detections)
        configs = dict(S.ai_config.get("engines", {}))
    fh, fw = frame.shape[:2]
    out = []
    for engine, result in results.items():
        cfg = configs.get(engine, {})
        if not cfg.get("overlay", True):
            continue
        if time.time() - result["ts"] > AI_BOX_TTL:
            continue
        out += place_boxes(engine, result["items"], result["iw"], result["ih"], fw, fh)
    return out

def annotate(frame, boxes, add_ai=True, add_stamp=True, ai_snapshot=None):
    out = frame.copy()
    for x, y, w, h in boxes:
        cv2.rectangle(out, (x, y), (x+w, y+h), (0, 0, 255), 2)
    if boxes:
        cv2.putText(out, "MOTION", (10, 28), cv2.FONT_HERSHEY_SIMPLEX, .9, (0, 0, 255), 2, cv2.LINE_AA)
    if add_ai:
        for x, y, w, h, label, conf, engine in (ai_snapshot if ai_snapshot is not None else ai_boxes_for(frame)):
            color = ENGINE_COLORS.get(engine, (0, 220, 0))
            cv2.rectangle(out, (x, y), (x+w, y+h), color, 2)
            text = "%s %s %.2f" % (ENGINE_TAGS.get(engine, engine.upper()), label, conf)
            (tw, th), base = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, .6, 2)
            ty = max(th+4, y-4)
            cv2.rectangle(out, (x, ty-th-4), (x+tw+6, ty+base), (0, 0, 0), -1)
            cv2.putText(out, text, (x+3, ty), cv2.FONT_HERSHEY_SIMPLEX, .6, color, 2, cv2.LINE_AA)
    if add_stamp:
        stamp(out)
    return out

def encode_jpeg(img, quality):
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes() if ok else None


# ------------------------------------------------------------------ motion
class Motion:
    def __init__(self):
        self.bs = cv2.createBackgroundSubtractorMOG2(history=300, varThreshold=MOTION_SENS, detectShadows=True)
        self.k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        self.warm = 30
        self.view = VIEW
        self.boxes, self.due = [], 0.0
        self.flood = False             # nearly the whole picture changed: a light, or somebody right in front of the camera

    def detect(self, frame):
        if self.view is not VIEW:      # a turned or recoloured picture is not motion: learn it again
            self.__init__()
        now = time.monotonic()
        if now < self.due:
            return self.boxes
        self.due = max(self.due + 1 / MOTION_FPS, now) if MOTION_FPS > 0 else now
        self.boxes = self._search(frame)
        return self.boxes

    def _search(self, frame):
        h, w = frame.shape[:2]
        dw = DETECT_WIDTH
        dh = max(1, int(h * dw / w))
        # grey before shrinking gives the same picture in half the time
        small = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (dw, dh), interpolation=cv2.INTER_AREA)
        gray = cv2.GaussianBlur(small, (5, 5), 0)
        fg = self.bs.apply(gray)
        if self.warm > 0:
            self.warm -= 1
            return []
        self.flood = False
        _, fg = cv2.threshold(fg, 200, 255, cv2.THRESH_BINARY)  # drops shadow pixels (127)
        fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, self.k)
        fg = cv2.dilate(fg, self.k, iterations=2)
        if cv2.countNonZero(fg) > 0.4 * fg.size:  # auto-exposure / lights switched: ignore, let model adapt
            self.warm = 10
            self.flood = True
            return []
        cnts, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        min_area = MOTION_MIN_AREA_PCT / 100.0 * fg.size
        sx, sy = w / dw, h / dh
        boxes = []
        for c in cnts:
            if cv2.contourArea(c) < min_area:
                continue
            x, y, bw, bh = cv2.boundingRect(c)
            boxes.append((int(x * sx), int(y * sy), int(bw * sx), int(bh * sy)))
        return boxes


AI_EVENT_EVERY = _env("AI_EVENT_EVERY", 30.0, float)  # re-log an unchanged label set at most this often
_ai_event_state = {"labels": None, "t": 0.0}


def log_ai_event(source, items):
    """Append an ai_detect record to events.jsonl.

    Rate limited: a POST is logged when the set of labels changes, or when
    AI_EVENT_EVERY seconds have passed with the same set. At a few frames per
    second an unfiltered log would be megabytes an hour.
    """
    labels = sorted({str(d.get("label", "?")) for d in items})
    now = time.time()
    if labels == _ai_event_state["labels"] and now - _ai_event_state["t"] < AI_EVENT_EVERY:
        return False
    _ai_event_state["labels"] = labels
    _ai_event_state["t"] = now
    try:
        STORAGE.mkdir(parents=True, exist_ok=True)
        rec = {"t": datetime.now().isoformat(timespec="seconds"), "event": "ai_detect",
               "source": source, "labels": labels, "n": len(items),
               "top": max((round(float(d.get("conf", 0)), 2) for d in items), default=0.0)}
        with open(STORAGE / "events.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
        return True
    except OSError as e:
        log("ai event log failed:", e)
        return False


DISK_JOBS = queue.Queue(maxsize=30)


def disk_loop():
    """Writes events and snapshots. A disk that has gone away holds up its writer for good, so the pictures don't wait for it."""
    while True:
        what, job = DISK_JOBS.get()
        try:
            job()
        except OSError as e:
            log(f"{what} failed:", e)


def to_disk(what, job):
    try:
        DISK_JOBS.put_nowait((what, job))
    except queue.Full:
        log(f"{what} left out, the disk doesn't keep up")


class Events:
    def __init__(self):
        self.active = False
        self.start = 0.0
        self.last_motion = 0.0
        self.last_snap = 0.0

    def _log_event(self, kind, **extra):
        rec = {"t": datetime.now().isoformat(timespec="seconds"), "event": kind, **extra}

        def job():
            STORAGE.mkdir(parents=True, exist_ok=True)
            with open(STORAGE / "events.jsonl", "a") as f:
                f.write(json.dumps(rec) + "\n")
        to_disk("event log", job)

    def _snapshot(self, frame, boxes, now):
        self.last_snap = now
        name = datetime.fromtimestamp(now).strftime("snap_%Y-%m-%d_%H-%M-%S.jpg")
        jpg = encode_jpeg(annotate(frame, boxes), 85)

        def job():
            d = STORAGE / "snapshots"
            d.mkdir(parents=True, exist_ok=True)
            (d / name).write_bytes(jpg)
        if jpg:
            to_disk("snapshot", job)

    def update(self, frame, boxes, now):
        if boxes:
            self.last_motion = now
            if not self.active:
                self.active = True
                self.start = now
                self._log_event("motion_start", boxes=len(boxes))
                self._snapshot(frame, boxes, now)
            elif now - self.last_snap > SNAPSHOT_EVERY:
                self._snapshot(frame, boxes, now)
        elif self.active and now - self.last_motion > MOTION_HOLD:
            self.active = False
            self._log_event("motion_end", seconds=round(now - self.start, 1))
        S.motion = self.active


PUSH_MOTION = Motion()
PUSH_EVENTS = Events()


# ------------------------------------------------------------------ Pi CPU detector; maxsize=1 deliberately drops stale queued frames
PI_INFER_LOCK = threading.Lock()

class PiDetector:
    def __init__(self):
        self.q = queue.Queue(maxsize=1)
        self.lock = threading.Lock()
        self.enabled = False
        self.confidence = .35
        self.classes = []
        self.skipped = 0
        self.errors = 0
        self.model = None
        self.last = 0.0
        self.person = PersonCheck(PERSON_CONF) if PERSON_CHECK else None
        self.person_looks = self.person_alerts = 0
        threading.Thread(target=self.run, daemon=True).start()

    def configure(self, settings):
        cfg = settings.get("engines", {}).get("pi", {})
        with self.lock:
            self.enabled = bool(cfg.get("effective_enabled", cfg.get("enabled", False)))
            self.confidence = max(0, min(1, float(cfg.get("confidence", .35))))
            self.classes = list(cfg.get("classes", []))
        if not self.enabled:
            while True:
                try: self.q.get_nowait()
                except queue.Empty: break

    def offer(self, frame, boxes=()):
        now = time.time()
        with self.lock:
            look = self.person is not None and self.person.wants(now, list(boxes), frame.shape[1::-1], frame)
            enabled = self.enabled and now - self.last >= PI_DETECT_INTERVAL
        if not enabled and not look: return
        self.last = now
        item = (frame.copy(), now)
        try: self.q.put_nowait(item)
        except queue.Full:
            try: self.q.get_nowait()
            except queue.Empty: pass
            with self.lock: self.skipped += 1
            try: self.q.put_nowait(item)
            except queue.Full: pass

    def hint(self, items):
        """What the camera's own detector found. It is wrong too often to raise an alert, but it's a reason to look."""
        if self.person and any(d["label"] == "person" for d in items):
            with self.lock:
                self.person.hint(time.time())

    def look_for_person(self, frame, seen, items):
        """After each look: raises the alert when somebody was seen often enough."""
        shown = annotate(frame, [], ai_snapshot=place_boxes("pi", [d for d in items if d["label"] == "person"],
                                                            frame.shape[1], frame.shape[0], frame.shape[1], frame.shape[0])) if items else None
        with self.lock:
            self.person_looks += 1
            best = self.person.found(seen, items, frame.shape[0], shown)
        if not best:
            return False
        score, picture = best
        self.person_alerts += 1
        log(f"person seen by the Pi, score {score:.2f}")
        try:
            req = urllib.request.Request(HUB_URL + "/api/v1/person", encode_jpeg(picture, 88), method="POST",
                                         headers={"Content-Type": "image/jpeg", "X-Camera-Id": CAM_ID, "X-Score": f"{score:.3f}"})
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read(1000)
        except OSError as e:
            log("person alert not delivered:", e)
            with self.lock:
                self.person.told = float("-inf")      # try again as soon as the person is seen again
        return True

    def look_near(self, detect, conf):
        """After a first find: the pictures just before and after it, see NEAR in person_check.py."""
        while not STOP.is_set():
            with self.lock:
                near = self.person.next_near()
            if not near:
                return
            with PI_INFER_LOCK:
                items = detect(self.model, near[1], conf, ["person"])
            if self.look_for_person(near[1], near[0], items):
                return

    def run(self):
        if self.person:      # the recorders go first
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        while not STOP.is_set():
            try: frame, queued_at = self.q.get(timeout=.5)
            except queue.Empty: continue
            if not NANODET_MODEL.is_file():
                with self.lock: self.errors += 1
                time.sleep(1)
                continue
            try:
                if self.model is None:
                    from nanodet import NanoDet
                    self.model = NanoDet(NANODET_MODEL)
                with self.lock:
                    conf, classes, skipped = self.confidence, list(self.classes), self.skipped
                    if self.person and not self.enabled:
                        conf, classes = min(PERSON_CONF, .35), ["person"]
                    self.skipped = 0
                started = time.time()
                with PI_INFER_LOCK:
                    from nanodet import detect
                    items = detect(self.model, frame, conf, classes)
                ms = (time.time()-started)*1000
                items = store_detections("pi", items, frame.shape[1], frame.shape[0], ms)
                with S.lock:
                    S.pi_inference_ms = ms
                    S.pi_queue_wait_ms = max(0, (started-queued_at)*1000)
                    S.pi_skipped += skipped
                if self.person:
                    if not self.look_for_person(frame, queued_at, items):
                        self.look_near(detect, min(PERSON_CONF, .35))
            except Exception as e:
                with self.lock: self.errors += 1
                log("NanoDet inference failed:", e)
                time.sleep(1)

PI_AI = PiDetector()

# ------------------------------------------------------------------ camera discovery
# CAM_URL may use a name (esp32cam.local, resolved by mDNS) so no fixed IP is needed.
# If the name stops resolving, scan the local subnet for a board that identifies itself.
CAM_SCAN = _env("CAM_SCAN", "1") == "1"
_cam_ip = None


CAM_ID = _env("CAM_ID", "")
BOARD_PORT = int(_env("BOARD_PORT", "80"))      # where the camera answers everything but the stream


def _is_cam(ip, port=BOARD_PORT):
    """Camera identity check on port 80 (/info), which is never blocked by the video stream."""
    try:
        with urllib.request.urlopen(f"http://{ip}:{port}/info", timeout=1.2) as r:
            info = json.loads(r.read(4096).decode(errors="replace"))
        return info.get("type") == "esp32cam" and (not CAM_ID or info.get("id") == CAM_ID)
    except Exception:
        return False


def _who_answers(ip, port=BOARD_PORT):
    """True: our camera is there. False: nobody, or something else. None: it answers too slowly to tell, so it may be busy."""
    try:
        s = socket.create_connection((ip, port), 2)
    except OSError:
        return False
    try:
        c = http.client.HTTPConnection(ip, port)
        c.sock = s
        s.settimeout(3.5)
        c.request("GET", "/info")
        return json.loads(c.getresponse().read(4096).decode(errors="replace")).get("id") == CAM_ID
    except (OSError, http.client.HTTPException):
        return None
    except (ValueError, AttributeError):
        return False
    finally:
        s.close()


def _search():
    """Looks through the local network for this camera. Gives up as soon as the camera is to be left alone."""
    ex = concurrent.futures.ThreadPoolExecutor(48)
    try:
        hosts = [str(h) for h in _local_net().hosts()]
        for ip, ok in zip(hosts, ex.map(_is_cam, hosts)):
            if ok or on_hold():
                return ip if ok else None
    except OSError:
        pass
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return None


def _fixed_address(host, look):
    """CAM_URL holds an address, but the camera may have another one since, for example on another Wi-Fi network.
    CAM_SCAN=0 only means that this recorder doesn't search itself; it follows what the web app has found."""
    global _cam_ip
    known = _cam_ip or camera_address.get(CAM_ID) or host
    if not look:
        return known
    for ip in dict.fromkeys((known, camera_address.get(CAM_ID) or host, host)):
        there = _who_answers(ip)
        if there:
            _cam_ip = ip
            camera_address.put(CAM_ID, ip)
        if there is not False or on_hold():
            return ip
    if CAM_SCAN and camera_address.may_search(CAM_ID, 40):
        log(f"the camera is not at {known} any more, searching the network")
        ip = _search()
        if ip:
            _cam_ip = ip
            camera_address.put(CAM_ID, ip)
            log(f"found camera at {ip}")
            return ip
    return known


def _local_net():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    finally:
        s.close()
    return ipaddress.ip_network(ip + "/24", strict=False)


def current_cam_url(look=False):
    """URL to open now: the configured one if it resolves, else a discovered board. look: make sure that the camera is there."""
    global _cam_ip
    u = urlparse(CAM_URL)
    host, port = u.hostname, u.port or 80   # port = the stream port; identity is checked on port 80
    if CAM_ID and re.fullmatch(r"[0-9.]+", host or ""):
        return urlunparse(u._replace(netloc=f"{_fixed_address(host, look)}:{port}"))
    try:
        ip = socket.getaddrinfo(host, port, socket.AF_INET)[0][4][0]   # resolve here: ffmpeg's own mDNS lookup is flaky
        _cam_ip = None
        if CAM_ID and not ip.startswith("127."):
            camera_address.put(CAM_ID, ip)      # for the times when the name doesn't resolve
        return urlunparse(u._replace(netloc=f"{ip}:{port}"))
    except OSError:
        pass
    noted = CAM_ID and camera_address.get(CAM_ID)
    if noted and _is_cam(noted):
        return urlunparse(u._replace(netloc=f"{noted}:{port}"))
    if not CAM_SCAN:
        return CAM_URL
    if _cam_ip and _is_cam(_cam_ip):
        return urlunparse(u._replace(netloc=f"{_cam_ip}:{port}"))
    log(f"{host} does not resolve, scanning the LAN for the camera")
    hosts = [str(h) for h in _local_net().hosts()]
    with concurrent.futures.ThreadPoolExecutor(48) as ex:
        for ip, ok in zip(hosts, ex.map(_is_cam, hosts)):
            if ok:
                _cam_ip = ip
                log(f"found camera at {ip}")
                return urlunparse(u._replace(netloc=f"{ip}:{port}"))
    return CAM_URL


def camera_registry():
    """Return only public camera IDs and ports from per-camera env files."""
    items = {}
    try:
        for conf in CAMERA_CONF_DIR.glob("*.env"):
            values = {}
            try:
                for line in conf.read_text(encoding="utf-8").splitlines():
                    if not line or line.lstrip().startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    if key in ("CAM_ID", "STREAM_PORT", "PUSH_MODE"):
                        values[key] = value.strip()
            except OSError:
                continue
            if values.get("PUSH_MODE") == "1":
                continue
            camera = values.get("CAM_ID", conf.stem)
            try:
                port = int(values.get("STREAM_PORT", "0"))
            except ValueError:
                continue
            if camera and 1 <= port <= 65535:
                items[port] = camera
    except OSError:
        pass
    if not PUSH_MODE and CAM_ID and 1 <= STREAM_PORT <= 65535:
        items.setdefault(STREAM_PORT, CAM_ID)
    return [{"camera": camera, "port": port} for port, camera in sorted(items.items())]


# A camera sends its stream only to the Pi it is paired with, and takes changes, updates and restarts only from there.
# It knows the Pi by address. So the Pi pairs before every opening of the stream and keeps checking while it runs.
PAIR = {"state": None, "at": 0.0, "host": None}    # ok, refused (paired with another device), old (its firmware can't), silent
PAIR_LOCK = threading.Lock()
PAIR_CHECK, PAIR_RETRY = 600, 30                    # seconds until the next request after a good one, and after a failed one


def pair_camera(url):
    """Tell the camera who we are, so http://<camera-ip>/ redirects to this Pi's live view. Returns the new state."""
    host, text = urlparse(url).hostname, ""
    with PAIR_LOCK:
        try:
            with urllib.request.urlopen(f"http://{host}:{BOARD_PORT}/pair?port=8080", timeout=4) as r:
                answer = r.read(200).decode(errors="replace")
            # Firmware without /pair may lead to another page. With it, newer cameras answer in JSON, older ones "paired".
            state = "ok" if '"pair"' in answer or answer.startswith("paired") else "old"
        except urllib.error.HTTPError as e:
            state, text = ("refused" if e.code in (403, 409) else "old" if e.code in (404, 405) else "silent"), f"HTTP {e.code}"
        except Exception as e:
            state, text = "silent", str(e)
        if (state, host) != (PAIR["state"], PAIR["host"]):
            log({"ok": "paired with the camera", "refused": "the camera is paired with another device", "old": "the camera's firmware can't be paired again",
                 "silent": "camera pairing skipped"}[state] + (f": {text}" if text else ""))
        PAIR.update(state=state, at=time.monotonic(), host=host)
        return state


def pair_loop():
    """While the stream runs. Without one, capture_loop pairs before each try."""
    while not STOP.wait(min(5, PAIR_RETRY / 2)):
        with S.lock:
            running = S.raw is not None and time.time() - S.raw_ts < 10
        if running and PAIR["host"] and not on_hold() and time.monotonic() - PAIR["at"] > (PAIR_CHECK if PAIR["state"] in ("ok", "old") else PAIR_RETRY):
            pair_camera(f"http://{PAIR['host']}")


# ------------------------------------------------------------------ capture (the only camera client)
HOLD = {"until": 0.0, "active": threading.Event()}      # while its firmware is updated, the camera is left alone


REOPEN = [0.0]      # when to open the stream again: OpenCV scales every picture to the size the stream began with


def reopen_due():
    if REOPEN[0] and time.monotonic() > REOPEN[0]:
        REOPEN[0] = 0.0
        return True
    return False


def on_hold():
    return time.monotonic() < HOLD["until"]


def hold(seconds):
    """Pauses the recording and lets go of the camera; 0 ends it. It ends by itself, so a recording can never stay off
    because whoever asked for the pause has gone."""
    HOLD["until"] = time.monotonic() + seconds
    log(f"paused for at most {seconds:.0f} s, the camera gets new firmware" if seconds else "pause ended")
    if seconds:
        HOLD["active"].wait(8)
    return HOLD["active"].is_set()


def capture_loop():
    if PUSH_MODE:
        log("push mode: waiting for MaixDuino JPEG frames")
        while not STOP.wait(1):
            pass
        return
    motion = Motion()
    events = Events()
    credit, counted = 1.0, 0.0       # live pictures that may be sent now; up to 2, as they arrive unevenly
    backoff = 1
    while not STOP.is_set():
        if on_hold():
            HOLD["active"].set()
            STOP.wait(0.2)
            continue
        HOLD["active"].clear()
        url = current_cam_url(look=True)
        if on_hold():
            continue
        pair_camera(url)   # the camera only streams to the Pi it is paired with
        REOPEN[0] = 0.0
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        if not cap.isOpened():
            log(f"camera not reachable ({url}), retry in {backoff}s")
            cap.release()
            end = time.monotonic() + backoff
            while time.monotonic() < end and not on_hold() and not REOPEN[0] and not STOP.wait(0.2):
                pass
            backoff = 1 if REOPEN[0] else min(backoff * 2, 30)
            continue
        log("camera connected")
        backoff = 1
        again = False
        while not STOP.is_set() and not on_hold():
            again = reopen_due()
            if again:
                break
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            now = time.time()
            source, frame = frame, change_view(frame)
            moved = motion.detect(frame) if MOTION_ENABLED or PERSON_CHECK else []
            boxes = moved if MOTION_ENABLED else []      # else motion is only a reason to look for a person
            events.update(frame, boxes, now)
            with S.lock:
                S.raw, S.raw_ts, S.boxes, S.source = frame, now, boxes, source
                S.frame_ai_boxes = None
                S.mark_frame(now)
            S.fresh.set()
            PI_AI.offer(frame, moved or ([(0, 0, frame.shape[1], frame.shape[0])] if motion.flood else []))
            credit, counted = min(2.0, credit + max(0.0, now - counted) * STREAM_FPS), now
            if S.viewers > 0 and credit >= 1:
                credit -= 1
                jpg = encode_jpeg(annotate(frame, boxes), STREAM_QUALITY)
                if jpg:
                    with S.cond:
                        S.jpeg = jpg
                        S.jpeg_id += 1
                        S.cond.notify_all()
        cap.release()
        if again:
            log("opening the stream again")
        if again or on_hold():
            continue
        log("camera stream lost, reconnecting")
        STOP.wait(2)


# ------------------------------------------------------------------ recorder
NOT_GROWING = 45       # seconds without a new byte in the file after which a recording counts as failed


def recorded(pid):
    """How far ffmpeg has got in its recording, as (file, bytes), or None. The kernel tells it without asking the disk,
    because a disk that has gone away may never answer."""
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                name = os.path.basename(os.readlink(f"/proc/{pid}/fd/{fd}"))
                if name.startswith("cam_") and name.endswith(".ts"):
                    return name, int(re.search(r"^pos:\s*(\d+)", Path(f"/proc/{pid}/fdinfo/{fd}").read_text(), re.M)[1])
            except OSError:      # just closed
                pass
    except OSError:
        pass
    return None


class Recorder:
    def __init__(self):
        self.grew = time.monotonic()      # when the file last grew, or since when it should
        self.proc = None
        self.shape = None
        self.yuv = False
        self.closed = False
        self.lock = threading.Lock()

    def _start(self, w, h):
        seg = STORAGE / "segments"
        seg.mkdir(parents=True, exist_ok=True)
        # The encoder needs yuv420p. OpenCV converts to it cheaper than ffmpeg does, and half as much goes through the pipe.
        self.yuv = w % 2 == 0 and h % 2 == 0
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
               # Frames are timed as they arrive, so only new pictures are encoded, not repeats.
               "-use_wallclock_as_timestamps", "1",
               "-f", "rawvideo", "-pix_fmt", "yuv420p" if self.yuv else "bgr24", "-s", f"{w}x{h}",
               "-framerate", str(RECORD_FPS), "-i", "-", "-an", "-fps_mode", "vfr"]
        if ENCODER == "libx264":
            cmd += ["-c:v", "libx264", "-preset", PRESET, "-crf", str(CRF)]
        else:
            cmd += ["-c:v", ENCODER, "-b:v", HW_BITRATE]
        cmd += ["-pix_fmt", "yuv420p", "-g", str(max(1, int(RECORD_FPS * 2))),
                "-f", "segment", "-segment_time", str(SEGMENT_SECONDS),
                "-segment_atclocktime", "1", "-reset_timestamps", "1", "-strftime", "1",
                "-segment_format", "mpegts", "-segment_format_options", "flush_packets=1", str(seg / "cam_%Y-%m-%d_%H-%M-%S.ts")]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        self.shape = (h, w)
        log(f"recording started {w}x{h} @ {RECORD_FPS} fps, {ENCODER}")

    def _stop(self):
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=15)   # lets ffmpeg finalize the current segment
        except subprocess.TimeoutExpired:
            p.kill()

    def write(self, frame):
        with self.lock:
            if self.closed:
                return
            if self.proc is None or self.proc.poll() is not None or self.shape != frame.shape[:2]:
                self._stop()
                h, w = frame.shape[:2]
                self._start(w, h)
            try:
                self.proc.stdin.write((cv2.cvtColor(frame, cv2.COLOR_BGR2YUV_I420) if self.yuv else frame).tobytes())
            except (BrokenPipeError, OSError):
                log("ffmpeg pipe broke, restarting recorder")
                self._stop()

    def pause(self):
        """Stop recording but allow restart later (e.g. HDD unmounted)."""
        with self.lock:
            self._stop()
        self.grew = time.monotonic()

    def saving(self):
        return time.monotonic() - self.grew < NOT_GROWING

    def shutdown(self):
        """Final stop: nothing can restart the recorder afterwards."""
        got = self.lock.acquire(timeout=5)
        try:
            self.closed = True
            if got:
                self._stop()
            elif self.proc is not None:
                self.proc.kill()
        finally:
            if got:
                self.lock.release()


REC = Recorder()


def growth_loop(every=5):
    """Watches from outside whether the recording really grows: with the disk gone, ffmpeg and the writer just wait."""
    last, told = None, False
    while not STOP.wait(every):
        p = REC.proc
        at = recorded(p.pid) if p else None
        if at and at[1] and at != last:
            last, REC.grew = at, time.monotonic()
            if told:
                told = False
                log("the recording grows again")
        elif S.recording and not told and not REC.saving():
            told = True
            log(f"the recording has not grown for {NOT_GROWING} s, is the disk still there?")


def writer_loop():
    """Records each new picture as it arrives, at most RECORD_FPS per second on average."""
    warned = False
    last_ts, last_write = None, 0.0
    credit, counted = 1.0, time.monotonic()      # pictures that may be written now; up to 2, as they arrive unevenly
    while not STOP.is_set():
        S.fresh.wait(1.0)                        # a still picture is kept going at 1 fps
        S.fresh.clear()
        now = time.monotonic()
        credit, counted = min(2.0, credit + (now - counted) * RECORD_FPS), now
        if credit < 1:
            STOP.wait((1 - credit) / RECORD_FPS)
            credit, counted = 1.0, time.monotonic()
        if on_hold():
            REC.pause()
            S.recording = False
            STOP.wait(0.2)
            continue
        if REQUIRE_MOUNT and not os.path.ismount(REQUIRE_MOUNT):
            if not warned:
                log(f"{REQUIRE_MOUNT} is not mounted, NOT recording (protects the SD card)")
                warned = True
            REC.pause()
            S.recording = False
            STOP.wait(1)
            continue
        warned = False
        with S.lock:
            frame, ts, boxes, ai_snapshot = S.raw, S.raw_ts, list(S.boxes), S.frame_ai_boxes
        if frame is None:
            REC.grew = time.monotonic()          # nothing to record yet
        if frame is None or (ts == last_ts and time.monotonic() - last_write < 1.0):
            STOP.wait(0.05)
            continue
        credit -= 1
        last_ts, last_write = ts, time.monotonic()
        f = annotate(frame, boxes, add_stamp=False, ai_snapshot=ai_snapshot)
        stale = time.time() - ts > 3
        if stale:
            cv2.putText(f, "NO SIGNAL", (10, 60), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (0, 0, 255), 3, cv2.LINE_AA)
        if TIMESTAMP or stale:
            stamp(f)
        REC.write(f)
        S.recording = REC.proc is not None and not REC.closed


# ------------------------------------------------------------------ live stream server
INDEX = b"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>ESP32-CAM</title><body style="margin:0;background:#111;color:#ccc;font:14px sans-serif">
<img src="/stream" style="width:100%;max-height:100vh;object-fit:contain;display:block">
<div style="padding:6px"><a style="color:#8cf" href="/snapshot.jpg">snapshot</a> &middot;
<a style="color:#8cf" href="/health">health</a></div></body>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _authed(self):
        if not STREAM_USER:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                if base64.b64decode(h[6:]).decode() == f"{STREAM_USER}:{STREAM_PASS}":
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="cam"')
        self.end_headers()
        return False

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._authed():
            return
        path = self.path.split("?")[0]
        if path == "/":
            self._send(200, "text/html", INDEX)
        elif path == "/cameras":
            self._send(200, "application/json", json.dumps(camera_registry()).encode())
        elif path == "/health":
            with S.lock:
                age = round(time.time() - S.raw_ts, 1) if S.raw is not None else None
                body = {"camera": CAM_ID, "stream_port": STREAM_PORT, "push_mode": PUSH_MODE,
                        "frames": S.frames, "capture_fps": S.capture_fps(time.time()),
                        "last_frame_age_s": age, "motion": S.motion,
                        "width": None if S.raw is None else S.raw.shape[1], "height": None if S.raw is None else S.raw.shape[0],
                        "view_ms": round(S.view_ms, 1),
                        "recording": S.recording and REC.saving(), "paused": on_hold(), "viewers": S.viewers,
                        "pairing": None if PUSH_MODE or not PAIR["state"] else {"state": PAIR["state"], "age_s": round(time.monotonic() - PAIR["at"])},
                        "ai_posts": S.ai_posts,
                        "engines": {k: {"labels": [d.get("label") for d in v["items"]], "age_s": round(time.time()-v["ts"], 1)} for k,v in S.detections.items()},
                        "pi_model_available": NANODET_MODEL.is_file(),
                        "pi_inference_ms": getattr(S, "pi_inference_ms", None),
                        "pi_queue_wait_ms": getattr(S, "pi_queue_wait_ms", None),
                        "pi_skipped_frames": getattr(S, "pi_skipped", 0),
                        "person_check": {"looks": PI_AI.person_looks, "alerts": PI_AI.person_alerts} if PERSON_CHECK else None}
            self._send(200, "application/json", json.dumps(body).encode())
        elif path == "/settings":
            self._camera_settings_get()
        elif path == "/board-status":
            self._ask_camera("/status")
        elif path == "/view":
            self._send(200, "application/json", json.dumps(VIEW.values).encode())
        elif path == "/preview.jpg":
            jpg = self._preview(*self._preview_args())
            self._send(200, "image/jpeg", jpg) if jpg else self._send(503, "text/plain", b"no frame yet")
        elif path == "/recordings":
            self._recordings()
        elif path.startswith("/recordings/"):
            self._recording(path[len("/recordings/"):])
        elif path == "/snapshot.jpg":
            with S.lock:
                frame, boxes = S.raw, list(S.boxes)
            if frame is None:
                self._send(503, "text/plain", b"no frame yet")
            else:
                self._send(200, "image/jpeg", encode_jpeg(annotate(frame, boxes), 85))
        elif path == "/small.jpg":
            # small clean frame (no boxes) for edge-AI nodes such as the MaixDuino: /small.jpg?w=320&q=60
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            w = max(64, min(640, int(qs.get("w", ["320"])[0])))
            q = max(20, min(90, int(qs.get("q", ["60"])[0])))
            with S.lock:
                frame = S.raw
            if frame is None:
                self._send(503, "text/plain", b"no frame yet")
            else:
                h = int(qs["h"][0]) if "h" in qs else int(frame.shape[0] * w / frame.shape[1])
                h = max(64, min(480, h))
                small = cv2.resize(frame, (w, h), interpolation=cv2.INTER_AREA)
                self._send(200, "image/jpeg", encode_jpeg(small, q))
        elif path == "/stream":
            self._preview_stream() if "w=" in self.path else self._stream()
        else:
            self._send(404, "text/plain", b"not found")

    MAX_POST = 8192
    MAX_FRAME = 200 * 1024
    MAX_ITEMS = 32

    def _json_body(self, limit=8192):
        try: n = int(self.headers.get("Content-Length", "0"))
        except ValueError: n = 0
        if n <= 0 or n > limit: raise ValueError("bad content-length")
        msg = json.loads(self.rfile.read(n).decode("utf-8", "replace"))
        if not isinstance(msg, dict): raise ValueError("expected JSON object")
        return msg

    def _post_frame(self):
        with PUSH_FRAME_LOCK:
            return self._post_frame_serialized()

    def _post_frame_serialized(self):
        if not PUSH_MODE:
            self._send(404, "application/json", b'{"error":"frame upload disabled"}')
            return
        try: n = int(self.headers.get("Content-Length", "0"))
        except ValueError: n = 0
        if n <= 0 or n > self.MAX_FRAME:
            self._send(413, "application/json", b'{"error":"bad frame length"}'); return
        k210_enabled = self.headers.get("X-K210-Enabled", "0") == "1"
        frame_id = self.headers.get("X-Frame-Id", "")
        k210_frame_id = self.headers.get("X-K210-Frame-Id", "")
        if k210_enabled and (not frame_id or frame_id != k210_frame_id):
            self._send(409, "application/json", b'{"error":"fresh K210 inference required"}'); return
        raw = self.rfile.read(n)
        content_type = self.headers.get("Content-Type", "image/jpeg").split(";", 1)[0].strip().lower()
        if content_type == "application/x-rgb565le":
            try:
                iw = int(self.headers.get("X-Image-Width", "320"))
                ih = int(self.headers.get("X-Image-Height", "240"))
                if iw <= 0 or ih <= 0 or iw * ih * 2 != n:
                    raise ValueError("RGB565 dimensions do not match the frame length")
                packed = np.frombuffer(raw, dtype="<u2").reshape((ih, iw))
                frame = np.empty((ih, iw, 3), dtype=np.uint8)
                frame[:, :, 2] = ((packed >> 11) & 0x1F) * 255 // 31
                frame[:, :, 1] = ((packed >> 5) & 0x3F) * 255 // 63
                frame[:, :, 0] = (packed & 0x1F) * 255 // 31
            except (ValueError, TypeError) as e:
                self._send(400, "application/json", json.dumps({"error":str(e)}).encode()); return
        else:
            frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                self._send(400, "application/json", b'{"error":"invalid image"}'); return
        try:
            header = self.headers.get("X-Detections", "[]")
            if len(header) > 4096: raise ValueError("detections header too large")
            items = json.loads(header)
            if not isinstance(items, list): raise ValueError("detections must be a list")
            iw = max(16, min(4096, int(self.headers.get("X-Image-Width", 320))))
            ih = max(16, min(4096, int(self.headers.get("X-Image-Height", 240))))
        except (ValueError, TypeError) as e:
            self._send(400, "application/json", json.dumps({"error": str(e)}).encode()); return
        clean = []
        for d in items[:self.MAX_ITEMS]:
            if not isinstance(d, dict): continue
            try: clean.append({"label":str(d.get("label","?"))[:32],"conf":max(0,min(1,float(d.get("conf",0)))),"x":int(d.get("x",0)),"y":int(d.get("y",0)),"w":max(1,int(d.get("w",1))),"h":max(1,int(d.get("h",1)))})
            except (ValueError,TypeError): pass
        source=frame;frame=change_view(frame)
        now=time.time();boxes=PUSH_MOTION.detect(frame) if MOTION_ENABLED else []
        fh,fw=frame.shape[:2]
        ai_snapshot=[]
        if k210_enabled:
            ai_snapshot=place_boxes("k210",clean,iw,ih,fw,fh)
        with S.lock:
            S.raw,S.raw_ts,S.boxes,S.source=frame,now,boxes,source
            S.frame_ai_boxes=ai_snapshot
            S.mark_frame(now)
            frames=S.frames
        S.fresh.set()
        PI_AI.offer(frame)   # push mode: Pi NanoDet runs when its engine is on (ticked, or fallback with K210 off);
                             # 2026-12-26: also alongside K210, whose VOC model misses or mislabels some objects
        if MOTION_ENABLED: PUSH_EVENTS.update(frame,boxes,now)
        inference_ms = max(0.0, float(self.headers.get("X-K210-Inference-Ms", "0")))
        store_detections("k210", clean if k210_enabled else [], iw, ih, inference_ms)
        if S.viewers > 0:                                      # nobody watching: save the encoding work
            pi_boxes=[b for b in ai_boxes_for(frame) if b[6]=="pi"]   # latest Pi NanoDet result (bounded TTL)
            jpg=encode_jpeg(annotate(frame,boxes,ai_snapshot=ai_snapshot+pi_boxes),STREAM_QUALITY)
            if jpg:
                with S.cond:S.jpeg=jpg;S.jpeg_id+=1;S.cond.notify_all()
        self._send(200,"application/json",json.dumps({"ok":True,"frames":frames,"detections":len(clean)}).encode())

    def _camera_ip(self):
        try:
            u=urlparse(current_cam_url())
            return u.hostname
        except Exception:return None

    def _camera_settings_get(self):
        if PUSH_MODE:
            self._send(404,"application/json",b'{"error":"push source has no ESP32 sensor"}');return
        self._ask_camera("/settings")

    def _ask_camera(self, path, timeout=3):
        """Pass on the camera's own answer; 404 = its firmware lacks this, 503 = no answer."""
        if PUSH_MODE:
            self._send(404, "application/json", b'{"error":"this board has no web server"}'); return
        try:
            url = "http://%s:%d%s" % (self._camera_ip(), BOARD_PORT, path)
            try:
                with urllib.request.urlopen(url, timeout=timeout) as r:
                    return self._send(r.status, "application/json", r.read(4096))
            except urllib.error.HTTPError as e:
                # 403: it doesn't take us for its Pi, for example because our address has changed. Pair again, then ask once more.
                if e.code != 403 or on_hold() or pair_camera(url) != "ok":
                    return self._send(e.code, "application/json", e.read(4096))
            with urllib.request.urlopen(url, timeout=timeout) as r:
                self._send(r.status, "application/json", r.read(4096))
        except urllib.error.HTTPError as e:
            self._send(e.code, "application/json", e.read(4096))
        except Exception as e:
            self._send(503, "application/json", json.dumps({"ok": False, "error": str(e)}).encode())

    def _camera_settings_set(self):
        if PUSH_MODE:
            self._send(400,"application/json",b'{"error":"push source has no ESP32 sensor"}');return
        try:
            msg=self._json_body(); allowed={"framesize","quality","fps","brightness","contrast","sharpness","hmirror","vflip",
                                             "saturation","warmth","tint","denoise","night","packets"}
            values={k:msg[k] for k in allowed if k in msg}
        except ValueError as e:
            self._send(400,"application/json",json.dumps({"ok":False,"error":str(e)}).encode());return
        self._ask_camera("/settings?"+urllib.parse.urlencode(values),5)
        if "framesize" in values:
            REOPEN[0]=time.monotonic()+3          # the board needs a moment to change over; one that restarts ends the stream itself

    def _view_set(self):
        global VIEW
        try:
            new = View(clean_view(self._json_body(), VIEW.values))
            new.save(VIEW_FILE)
        except ValueError as e:
            self._send(400, "application/json", json.dumps({"error": str(e)}).encode()); return
        except OSError as e:
            self._send(500, "application/json", json.dumps({"error": "not saved: %s" % e}).encode()); return
        if new.values != VIEW.values:
            VIEW = new
            with S.lock:
                S.detections.clear()     # old boxes belong to the old picture
        self._send(200, "application/json", json.dumps(VIEW.values).encode())

    # Small pictures for the overview page. All viewers of one size share the encoding work.
    PREVIEWS, PREVIEW_LOCK = {}, threading.Lock()

    def _preview_args(self):
        qs = urllib.parse.parse_qs(urlparse(self.path).query)
        try: w = int(qs.get("w", ["640"])[0])
        except ValueError: w = 640
        w = min((160, 200, 320, 480, 640), key=lambda x: abs(x - w))
        return w, "clean" in qs, "raw" in qs      # clean = no boxes; raw = also before colour changes

    def _preview(self, w, clean, raw):
        with S.lock:
            frame, ts, boxes, source, ai = S.raw, S.raw_ts, list(S.boxes), S.source, S.frame_ai_boxes
        if frame is None:
            return None
        key = (w, clean, raw)
        with self.PREVIEW_LOCK:
            hit = self.PREVIEWS.get(key)
            if hit and hit[0] == ts and hit[1] is VIEW:
                return hit[2]
            view = VIEW
            if raw:
                frame = View({k: view.values[k] for k in ("hmirror", "vflip", "rotate")}).apply(source)
            elif not clean:
                if ai is not None:
                    ai = ai + [b for b in ai_boxes_for(frame) if b[6] == "pi"]
                frame = annotate(frame, boxes, ai_snapshot=ai, add_stamp=False)
            h = max(1, round(frame.shape[0] * w / frame.shape[1]))
            jpg = encode_jpeg(cv2.resize(frame, (w, h), interpolation=cv2.INTER_LINEAR if 2 * w >= frame.shape[1] else cv2.INTER_AREA), 75)
            self.PREVIEWS[key] = (ts, view, jpg)
            return jpg

    def _preview_stream(self):
        args = self._preview_args()
        try: fps = float(urllib.parse.parse_qs(urlparse(self.path).query).get("fps", ["6"])[0])
        except ValueError: fps = 6.0
        pause = 1.0 / max(0.5, min(10.0, fps))
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last, sent = None, 0.0
        try:
            while not STOP.wait(pause):
                # The last picture is repeated every 5 s: writing is the only way to notice a viewer has left.
                if S.raw_ts == last and time.time() - sent < 5:
                    continue
                last, sent = S.raw_ts, time.time()
                jpg = self._preview(*args)
                if jpg:
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg) + jpg + b"\r\n")
        except OSError:
            pass

    def _recordings(self):
        STORAGE.mkdir(parents=True,exist_ok=True)
        files=sorted((f for f in STORAGE.rglob("*") if f.suffix in (".mkv", ".ts")),key=lambda p:p.stat().st_mtime,reverse=True)[:100]
        rows=[]
        for f in files:
            try:rows.append({"name":str(f.relative_to(STORAGE)).replace("\\\\","/"),"size":f.stat().st_size,"modified":datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds"),"url":"/recordings/"+urllib.parse.quote(str(f.relative_to(STORAGE)).replace("\\\\","/"))})
            except OSError:pass
        self._send(200,"application/json",json.dumps(rows).encode())

    def _recording(self,name):
        name=urllib.parse.unquote(name)
        path=(STORAGE/name).resolve()
        if not str(path).startswith(str(STORAGE.resolve())+os.sep) or not path.is_file():
            self._send(404,"text/plain",b"recording not found");return
        self.send_response(200);self.send_header("Content-Type","video/mp2t" if path.suffix==".ts" else "video/x-matroska");self.send_header("Content-Length",str(path.stat().st_size));self.send_header("Cache-Control","no-store");self.end_headers()
        try:
            with path.open("rb") as f:
                while True:
                    part=f.read(65536)
                    if not part:break
                    self.wfile.write(part)
        except (BrokenPipeError,ConnectionResetError,OSError):pass

    def do_POST(self):
        if not self._authed():return
        path=self.path.split("?")[0]
        if path=="/frame.jpg":return self._post_frame()
        if path=="/ai":
            try:
                msg=self._json_body();S.ai_config=msg;PI_AI.configure(msg);self._send(200,"application/json",b'{"ok":true}')
            except Exception as e:self._send(400,"application/json",json.dumps({"error":str(e)}).encode())
            return
        if path=="/settings":return self._camera_settings_set()
        if path=="/view":return self._view_set()
        if path=="/hold":return self._hold()
        if path=="/reconnect":return self._reconnect()
        if path not in ("/labels","/detections"):
            self._send(404,"text/plain",b"not found");return
        try:
            msg=self._json_body(self.MAX_POST)
            engine="k210" if path=="/labels" else str(msg.get("engine","k210"))
            if engine not in ("k210","pi","esp32"):raise ValueError("invalid engine")
            iw=max(16,min(4096,int(msg.get("iw",320))));ih=max(16,min(4096,int(msg.get("ih",240))))
            items=[]
            for d in (msg.get("detections") or [])[:self.MAX_ITEMS]:
                if not isinstance(d,dict):continue
                try:items.append({"label":str(d.get("label","?"))[:32],"conf":max(0,min(1,float(d.get("conf",0)))),"x":int(d.get("x",0)),"y":int(d.get("y",0)),"w":max(1,int(d.get("w",1))),"h":max(1,int(d.get("h",1)))})
                except (ValueError,TypeError):pass
            store_detections(engine,items,iw,ih,float(msg.get("inference_ms",0)))
            if engine=="esp32":PI_AI.hint(items)
            self._send(200,"application/json",json.dumps({"ok":True,"engine":engine,"accepted":len(items)}).encode())
        except Exception as e:self._send(400,"application/json",json.dumps({"error":str(e)}).encode())

    def _hold(self):
        """Only programs on the Pi itself may pause a recording."""
        if self.client_address[0]!="127.0.0.1" or PUSH_MODE:
            return self._send(403,"application/json",b'{"error":"not allowed"}')
        try:seconds=max(0.0,min(300.0,float(self._json_body()["seconds"])))
        except (ValueError,KeyError,TypeError):return self._send(400,"application/json",b'{"error":"seconds?"}')
        self._send(200,"application/json",json.dumps({"ok":True,"paused":hold(seconds) and seconds>0}).encode())

    def _reconnect(self):
        """The page asks for the stream to be opened again. One that has stalled is noticed after 15 seconds at the latest."""
        if self.client_address[0]!="127.0.0.1" or PUSH_MODE:
            return self._send(403,"application/json",b'{"error":"not allowed"}')
        REOPEN[0]=time.monotonic()
        self._send(200,"application/json",b'{"ok":true}')

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with S.cond:
            S.viewers += 1
        last = -1
        try:
            while not STOP.is_set():
                with S.cond:
                    S.cond.wait_for(lambda: S.jpeg is not None and S.jpeg_id != last, timeout=5)
                    if S.jpeg is None:
                        continue             # an unchanged picture is sent again, to notice a viewer who left
                    data, last = S.jpeg, S.jpeg_id
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(data))
                self.wfile.write(data)
                self.wfile.write(b"\r\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with S.cond:
                S.viewers -= 1


# ------------------------------------------------------------------ main
def watchdog():
    while not STOP.wait(10):
        if PUSH_MODE and S.frames == 0:
            continue
        if on_hold():
            S.last_frame_time = time.time()
        if time.time() - S.last_frame_time > WATCHDOG_SECONDS:
            log(f"no frames for {WATCHDOG_SECONDS}s, exiting so systemd restarts me")
            REC.shutdown()
            os._exit(2)


def shutdown(*_):
    log("shutting down")
    STOP.set()
    REC.shutdown()
    os._exit(0)


def main():
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log(f"camera: {CAM_URL}  storage: {STORAGE}  live view: http://<pi-ip>:{STREAM_PORT}/")
    for fn in (capture_loop, writer_loop, growth_loop, disk_loop, watchdog, *(() if PUSH_MODE else (pair_loop,))):
        threading.Thread(target=fn, daemon=True).start()
    srv = ThreadingHTTPServer((BIND_HOST, STREAM_PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
