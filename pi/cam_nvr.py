#!/usr/bin/env python3
"""ESP32-CAM NVR for a Raspberry Pi.

This process is the ONLY client of the camera. It:
  * records the clean stream (with a small timestamp) to H.264 .mkv segments on the HDD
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
import ipaddress
import socket
import urllib.request
from urllib.parse import urlparse, urlunparse
import json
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


# ------------------------------------------------------------------ config
def _env(name, default, cast=str):
    v = os.environ.get(name)
    return cast(v) if v not in (None, "") else default


CAM_URL = _env("CAM_URL", "http://192.168.1.50:81/stream")
STORAGE = Path(_env("STORAGE_DIR", "/mnt/hdd/cam"))
REQUIRE_MOUNT = os.environ.get("REQUIRE_MOUNT", "/mnt/hdd")  # set to empty to disable the check
RECORD_FPS = _env("RECORD_FPS", 8.0, float)
SEGMENT_SECONDS = _env("SEGMENT_SECONDS", 600, int)
ENCODER = _env("ENCODER", "libx264")  # or h264_v4l2m2m (Pi 4 hardware encoder)
PRESET = _env("X264_PRESET", "veryfast")
CRF = _env("X264_CRF", 27, int)
HW_BITRATE = _env("HW_BITRATE", "2M")
TIMESTAMP = _env("TIMESTAMP", 1, int)

STREAM_PORT = _env("STREAM_PORT", 8081, int)
STREAM_FPS = _env("STREAM_FPS", 8.0, float)
STREAM_QUALITY = _env("STREAM_QUALITY", 70, int)
STREAM_USER = _env("STREAM_USER", "")
STREAM_PASS = _env("STREAM_PASS", "")

DETECT_WIDTH = _env("DETECT_WIDTH", 320, int)
MOTION_SENS = _env("MOTION_SENS", 32, int)            # MOG2 varThreshold, lower = more sensitive
MOTION_MIN_AREA_PCT = _env("MOTION_MIN_AREA_PCT", 0.15, float)  # % of frame area
MOTION_HOLD = _env("MOTION_HOLD", 3.0, float)         # seconds without motion before event ends
SNAPSHOT_EVERY = _env("SNAPSHOT_EVERY", 30.0, float)  # while motion continues

WATCHDOG_SECONDS = _env("WATCHDOG_SECONDS", 90, int)


def log(*a):
    print(datetime.now().strftime("%F %T"), *a, flush=True)


# ------------------------------------------------------------------ shared state
class Shared:
    def __init__(self):
        self.lock = threading.Lock()
        self.raw = None
        self.raw_ts = 0.0
        self.boxes = []
        self.frames = 0
        self.last_frame_time = time.time()
        self.cond = threading.Condition()
        self.jpeg = None
        self.jpeg_id = 0
        self.viewers = 0
        self.motion = False
        self.recording = False
        # AI labels pushed in by an edge node (MaixDuino) via POST /labels.
        # Stored in the detector's own coordinate space plus the size it used,
        # so the live view can scale them to whatever the camera resolution is.
        self.ai = []            # [{"label","conf","x","y","w","h"}] detector coords
        self.ai_iw = 0
        self.ai_ih = 0
        self.ai_ts = 0.0        # when the last POST arrived
        self.ai_source = ""
        self.ai_posts = 0


S = Shared()
STOP = threading.Event()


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


def ai_boxes_for(frame):
    """Current AI labels scaled from the detector's frame size to this frame.

    Returns [] once the newest POST is older than AI_BOX_TTL, so a detector
    that stops sending does not leave boxes frozen on the live view.
    """
    with S.lock:
        if not S.ai or not S.ai_iw or not S.ai_ih:
            return []
        if time.time() - S.ai_ts > AI_BOX_TTL:
            return []
        items, iw, ih = list(S.ai), S.ai_iw, S.ai_ih
    fh, fw = frame.shape[0], frame.shape[1]
    sx, sy = fw / float(iw), fh / float(ih)
    out = []
    for d in items:
        out.append((int(d["x"] * sx), int(d["y"] * sy),
                    int(d["w"] * sx), int(d["h"] * sy),
                    d.get("label", "?"), float(d.get("conf", 0.0))))
    return out


def annotate(frame, boxes):
    out = frame.copy()
    for x, y, w, h in boxes:
        cv2.rectangle(out, (x, y), (x + w, y + h), (0, 0, 255), 2)
    if boxes:
        cv2.putText(out, "MOTION", (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2, cv2.LINE_AA)
    # AI labels from the edge node, drawn in green so they are distinct from
    # the red motion boxes.
    for x, y, w, h, label, conf in ai_boxes_for(frame):
        cv2.rectangle(out, (x, y), (x + w, y + h), (0, 220, 0), 2)
        text = "%s %.2f" % (label, conf)
        (tw, th), base = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2)
        ty = max(th + 4, y - 4)
        cv2.rectangle(out, (x, ty - th - 4), (x + tw + 6, ty + base), (0, 0, 0), -1)
        cv2.putText(out, text, (x + 3, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 220, 0), 2, cv2.LINE_AA)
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

    def detect(self, frame):
        h, w = frame.shape[:2]
        dw = DETECT_WIDTH
        dh = max(1, int(h * dw / w))
        small = cv2.resize(frame, (dw, dh), interpolation=cv2.INTER_AREA)
        gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        fg = self.bs.apply(gray)
        if self.warm > 0:
            self.warm -= 1
            return []
        _, fg = cv2.threshold(fg, 200, 255, cv2.THRESH_BINARY)  # drops shadow pixels (127)
        fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, self.k)
        fg = cv2.dilate(fg, self.k, iterations=2)
        if cv2.countNonZero(fg) > 0.4 * fg.size:  # auto-exposure / lights switched: ignore, let model adapt
            self.warm = 10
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


class Events:
    def __init__(self):
        self.active = False
        self.start = 0.0
        self.last_motion = 0.0
        self.last_snap = 0.0

    def _log_event(self, kind, **extra):
        try:
            STORAGE.mkdir(parents=True, exist_ok=True)
            rec = {"t": datetime.now().isoformat(timespec="seconds"), "event": kind, **extra}
            with open(STORAGE / "events.jsonl", "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as e:
            log("event log failed:", e)

    def _snapshot(self, frame, boxes, now):
        try:
            d = STORAGE / "snapshots"
            d.mkdir(parents=True, exist_ok=True)
            name = datetime.fromtimestamp(now).strftime("snap_%Y-%m-%d_%H-%M-%S.jpg")
            jpg = encode_jpeg(annotate(frame, boxes), 85)
            if jpg:
                (d / name).write_bytes(jpg)
            self.last_snap = now
        except OSError as e:
            log("snapshot failed:", e)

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


# ------------------------------------------------------------------ camera discovery
# CAM_URL may use a name (esp32cam.local, resolved by mDNS) so no fixed IP is needed.
# If the name stops resolving, scan the local subnet for a board that identifies itself.
CAM_SCAN = _env("CAM_SCAN", "1") == "1"
_cam_ip = None


CAM_ID = _env("CAM_ID", "")


def _is_cam(ip, port=80):
    """Camera identity check on port 80 (/info), which is never blocked by the video stream."""
    try:
        with urllib.request.urlopen(f"http://{ip}:{port}/info", timeout=1.2) as r:
            info = json.loads(r.read(400).decode(errors="replace"))
        return info.get("type") == "esp32cam" and (not CAM_ID or info.get("id") == CAM_ID)
    except Exception:
        return False


def _local_net():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    finally:
        s.close()
    return ipaddress.ip_network(ip + "/24", strict=False)


def current_cam_url():
    """URL to open now: the configured one if it resolves, else a discovered board."""
    global _cam_ip
    u = urlparse(CAM_URL)
    host, port = u.hostname, u.port or 80   # port = the stream port; identity is checked on port 80
    try:
        ip = socket.getaddrinfo(host, port, socket.AF_INET)[0][4][0]   # resolve here: ffmpeg's own mDNS lookup is flaky
        _cam_ip = None
        return urlunparse(u._replace(netloc=f"{ip}:{port}"))
    except OSError:
        pass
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


def pair_camera(url):
    """Tell the camera who we are, so http://<camera-ip>/ redirects to this Pi's live view."""
    host = urlparse(url).hostname
    try:
        with urllib.request.urlopen(f"http://{host}/pair?port={STREAM_PORT}", timeout=4) as r:
            log(f"paired with camera ({r.read(20).decode(errors='replace')})")
    except Exception as e:
        log(f"camera pairing skipped: {e}")


# ------------------------------------------------------------------ capture (the only camera client)
def capture_loop():
    motion = Motion()
    events = Events()
    last_pub = 0.0
    backoff = 1
    while not STOP.is_set():
        url = current_cam_url()
        pair_camera(url)   # the camera only streams to the Pi it is paired with
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        if not cap.isOpened():
            log(f"camera not reachable ({url}), retry in {backoff}s")
            cap.release()
            STOP.wait(backoff)
            backoff = min(backoff * 2, 30)
            continue
        log("camera connected")
        backoff = 1
        while not STOP.is_set():
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            now = time.time()
            boxes = motion.detect(frame)
            events.update(frame, boxes, now)
            with S.lock:
                S.raw, S.raw_ts, S.boxes = frame, now, boxes
                S.frames += 1
                S.last_frame_time = now
            if S.viewers > 0 and now - last_pub >= 1.0 / STREAM_FPS:
                last_pub = now
                jpg = encode_jpeg(annotate(frame, boxes), STREAM_QUALITY)
                if jpg:
                    with S.cond:
                        S.jpeg = jpg
                        S.jpeg_id += 1
                        S.cond.notify_all()
        cap.release()
        log("camera stream lost, reconnecting")
        STOP.wait(2)


# ------------------------------------------------------------------ recorder
class Recorder:
    def __init__(self):
        self.proc = None
        self.shape = None
        self.closed = False
        self.lock = threading.Lock()

    def _start(self, w, h):
        seg = STORAGE / "segments"
        seg.mkdir(parents=True, exist_ok=True)
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
               "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}",
               "-framerate", str(RECORD_FPS), "-i", "-", "-an"]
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
                self.proc.stdin.write(frame.tobytes())
            except (BrokenPipeError, OSError):
                log("ffmpeg pipe broke, restarting recorder")
                self._stop()

    def pause(self):
        """Stop recording but allow restart later (e.g. HDD unmounted)."""
        with self.lock:
            self._stop()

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


def writer_loop():
    period = 1.0 / RECORD_FPS
    nxt = time.monotonic()
    warned = False
    while not STOP.is_set():
        nxt += period
        d = nxt - time.monotonic()
        if d > 0:
            time.sleep(d)
        elif d < -2:
            nxt = time.monotonic()
        if REQUIRE_MOUNT and not os.path.ismount(REQUIRE_MOUNT):
            if not warned:
                log(f"{REQUIRE_MOUNT} is not mounted, NOT recording (protects the SD card)")
                warned = True
            REC.pause()
            S.recording = False
            continue
        warned = False
        with S.lock:
            frame, ts = S.raw, S.raw_ts
        if frame is None:
            continue
        f = frame.copy()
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
        elif path == "/health":
            with S.lock:
                age = round(time.time() - S.raw_ts, 1) if S.raw is not None else None
                body = {"frames": S.frames, "last_frame_age_s": age, "motion": S.motion,
                        "recording": S.recording, "viewers": S.viewers,
                        "ai_posts": S.ai_posts,
                        "ai_source": S.ai_source,
                        "ai_labels": [d.get("label") for d in S.ai],
                        "ai_age_s": round(time.time() - S.ai_ts, 1) if S.ai_ts else None}
            self._send(200, "application/json", json.dumps(body).encode())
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
            self._stream()
        else:
            self._send(404, "text/plain", b"not found")

    MAX_POST = 8192          # a label payload is a few hundred bytes; cap it hard
    MAX_ITEMS = 32

    def do_POST(self):
        if not self._authed():
            return
        path = self.path.split("?")[0]
        if path != "/labels":
            self._send(404, "text/plain", b"not found")
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n <= 0 or n > self.MAX_POST:
            self._send(413, "application/json", b'{"error":"bad content-length"}')
            return
        raw = self.rfile.read(n)
        try:
            msg = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError) as e:
            self._send(400, "application/json",
                       json.dumps({"error": "bad json", "detail": str(e)}).encode())
            return
        if not isinstance(msg, dict):
            self._send(400, "application/json", b'{"error":"expected a json object"}')
            return

        source = str(msg.get("camera") or msg.get("source") or "unknown")[:64]
        iw = int(msg.get("iw") or DETECT_WIDTH)
        ih = int(msg.get("ih") or 240)
        iw = max(16, min(4096, iw))
        ih = max(16, min(4096, ih))
        items = []
        for d in (msg.get("detections") or [])[:self.MAX_ITEMS]:
            if not isinstance(d, dict):
                continue
            try:
                items.append({"label": str(d.get("label", "?"))[:32],
                              "conf": max(0.0, min(1.0, float(d.get("conf", 0.0)))),
                              "x": int(d.get("x", 0)), "y": int(d.get("y", 0)),
                              "w": max(1, int(d.get("w", 1))), "h": max(1, int(d.get("h", 1)))})
            except (TypeError, ValueError):
                continue

        now = time.time()
        with S.lock:
            S.ai = items
            S.ai_iw, S.ai_ih = iw, ih
            S.ai_ts = now
            S.ai_source = source
            S.ai_posts += 1
            posts = S.ai_posts
        logged = log_ai_event(source, items) if items else False
        # wake the stream so a new annotated frame goes out immediately
        with S.cond:
            S.cond.notify_all()
        self._send(200, "application/json",
                   json.dumps({"ok": True, "accepted": len(items), "posts": posts,
                               "logged": logged}).encode())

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
                    if S.jpeg is None or S.jpeg_id == last:
                        continue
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
    for fn in (capture_loop, writer_loop, watchdog):
        threading.Thread(target=fn, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", STREAM_PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
