#!/usr/bin/env python3
"""Camera web app for the Pi NVR (port 8092).

Serves the page in web/ and gives it one settings model for every camera. Each setting is done by
the camera board when its firmware offers it (GET /settings lists it) and by the Pi otherwise, see
view.py. The app remembers what was asked for and sends it again when a camera comes back after a
restart or a new firmware upload.

The recorder workers (cam_nvr.py) and the hub (nvr_hub.py, port 8080) keep running without it.
"""
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import checkin
import fw_update
import wifi_networks
import reach
from notices import Dismissed
from outages import Outages
try:
    import setup_camera                        # the "Set up a new camera" wizard
except ImportError:
    setup_camera = None

PORT = int(os.environ.get("WEBAPP_PORT", "8092"))
HUB = os.environ.get("HUB_URL", "http://127.0.0.1:8080")
CONF_DIR = Path(os.environ.get("CONF_DIR", "/etc/esp32cam-nvr.d"))
CAMERAS_JSON = Path(os.environ.get("CAMERAS_JSON", str(CONF_DIR / "cameras.json")))
STATE_FILE = Path(os.environ.get("WEBAPP_STATE", "/var/lib/esp32cam-nvr/webapp.json"))
WEB_DIR = Path(os.environ.get("WEB_DIR", str(Path(__file__).resolve().parent / "web")))
STORAGE = os.environ.get("STORAGE_ROOT", "/storage")
ID_RE = re.compile(r"^[a-z0-9-]{3,40}$")

SLIDERS = ("brightness", "contrast", "saturation", "warmth", "tint", "sharpness", "denoise")
PI_SLIDERS = SLIDERS[:-1]                      # noise reduction is too slow on the Pi
SWITCHES = ("mirror", "flip")
NIGHT = ("off", "auto", "on")
NIGHT_TO_CAM = {"auto": 0, "on": 1, "off": 2}
STREAM_KEYS = {"quality": (10, 63), "fps": (1, 30)}
SIZES = ("QVGA", "CIF", "VGA", "SVGA", "XGA", "HD", "SXGA", "UXGA")
DEFAULT_VALUES = {**{k: 0 for k in SLIDERS}, "mirror": False, "flip": False, "rotate": 0, "night": "off"}
PICTURE_KEYS = SLIDERS
CAM_STEP = 50                                  # boards take -2..2, the page uses -100..100


def log(*a):
    print("webapp:", *a, flush=True)


# ------------------------------------------------------------------ cameras
def workers():
    """Cameras come from the recorder env files, the same source the hub uses."""
    out = {}
    names = {}
    try:
        for it in json.loads(CAMERAS_JSON.read_text()).get("cameras", []):
            names[str(it.get("id", ""))] = (str(it.get("name", ""))[:64], str(it.get("board_type", ""))[:32])
    except (OSError, ValueError, AttributeError):
        pass
    for f in CONF_DIR.glob("*.env"):
        env = {}
        try:
            for line in f.read_text().splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip("\"'")
        except OSError:
            continue
        cid = env.get("CAM_ID", f.stem)
        port = env.get("STREAM_PORT", "")
        if ID_RE.fullmatch(cid) and port.isdigit() and 0 < int(port) < 65536:
            name, board = names.get(cid, ("", ""))
            out[cid] = {"port": int(port), "push": env.get("PUSH_MODE") == "1", "name": name or cid, "board": board}
    return dict(sorted(out.items()))


class Unreachable(Exception):
    """The worker or camera did not answer; says nothing about what it supports."""


def call(url, body=None, timeout=4):
    """JSON request. Returns (status, dict)."""
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read(1 << 20)
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read(1 << 16)
    except OSError as e:
        raise Unreachable(str(getattr(e, "reason", e)))
    try:
        obj = json.loads(raw)
    except ValueError:
        obj = {}
    return status, obj


# ------------------------------------------------------------------ settings model
class Store:
    """What the owner asked for, per camera, plus the controls each board last reported."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        try:
            self.data = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def cam(self, cid):
        return self.data.setdefault(cid, {"values": {}, "board_keys": {}, "name": ""})

    def save(self):
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1))
            os.replace(tmp, self.path)


STORE = Store(STATE_FILE)
LOCKS = {}
LOCKS_GUARD = threading.Lock()
ERRORS = {}                                    # cid -> {key: message}
BOARD = {}                                     # cid -> last /settings reply of the board


def cam_lock(cid):
    with LOCKS_GUARD:
        return LOCKS.setdefault(cid, threading.Lock())


def check(key, value, board_keys):
    """Validate one value from the page."""
    if key in SLIDERS:
        if key not in PI_SLIDERS and key not in board_keys:
            raise ValueError("this camera has no such control")
        return max(-100, min(100, int(value)))
    if key in SWITCHES:
        return bool(value)
    if key == "rotate":
        if int(value) not in (0, 90, 180, 270):
            raise ValueError("rotation must be 0, 90, 180 or 270")
        return int(value)
    if key == "night":
        if value not in NIGHT or (value == "auto" and "night" not in board_keys):
            raise ValueError("this camera has no such night mode")
        return value
    if key in STREAM_KEYS and key in board_keys:
        lo, hi = STREAM_KEYS[key]
        return max(lo, min(hi, int(value)))
    if key == "framesize" and key in board_keys and value in SIZES:
        return value
    raise ValueError("this camera has no such control")


def split(values, board_keys):
    """Divide the wanted values into (board settings, Pi settings).

    Mirror and flip are meant as the viewer sees them, after rotation. The board works before the
    rotation, so a quarter turn swaps the two, and half a turn is both of them together.
    """
    board, pi = {}, {k: 0 for k in PI_SLIDERS}
    v = {**DEFAULT_VALUES, **values}
    for k in SLIDERS:
        if k in board_keys:
            board[k] = int(v[k] / CAM_STEP + (0.5 if v[k] >= 0 else -0.5))
        elif k in PI_SLIDERS:
            pi[k] = v[k]
    h, f, r = v["mirror"], v["flip"], v["rotate"]
    if r in (90, 270):
        h, f = f, h
    if "hmirror" in board_keys and "vflip" in board_keys:
        if r == 180:
            h, f, r = not h, not f, 0
        board["hmirror"], board["vflip"] = int(h), int(f)
        h = f = False
    pi.update(hmirror=int(h), vflip=int(f), rotate=r, night=0)
    if "night" in board_keys:
        board["night"] = NIGHT_TO_CAM[v["night"]]
    else:
        pi["night"] = int(v["night"] == "on")
    for k in ("framesize", "quality", "fps"):
        if k in board_keys and k in values:
            board[k] = values[k]
    return board, pi


def adopt(board):
    """First contact: start from what the camera is doing now instead of overwriting it."""
    values = {k: max(-100, min(100, int(board[k]) * CAM_STEP)) for k in SLIDERS if k in board}
    if "hmirror" in board:
        values["mirror"] = bool(board["hmirror"])
    if "vflip" in board:
        values["flip"] = bool(board["vflip"])
    if "night" in board:
        values["night"] = {0: "auto", 1: "on", 2: "off"}.get(board["night"], "off")
    return values


def read_board(cid, w):
    """The board's own settings, {} if its firmware has none. Raises Unreachable when unknown."""
    if w["push"]:
        return {}
    status, obj = call(worker(w, "/settings"))
    if status == 200:
        return {k: v for k, v in obj.items() if k not in ("ok", "restarting")}
    if status == 404:
        return {}
    raise Unreachable(obj.get("error") or f"camera answered {status}")


def worker(w, path):
    return f"http://127.0.0.1:{w['port']}{path}"


def sync(cid, w):
    """Make the board and the Pi match the wanted values. Returns {key: error}."""
    with cam_lock(cid):
        errors = {}
        rec = STORE.cam(cid)
        try:
            board = read_board(cid, w)
            BOARD[cid] = board
            keys = {k: True for k in board}
            if keys and not rec.get("adopted"):
                with STORE.lock:
                    rec["values"] = {**adopt(board), **rec["values"]}
                    rec["adopted"] = True
                    rec["board_keys"] = keys
                STORE.save()
            elif keys != rec["board_keys"]:
                rec["board_keys"] = keys
                STORE.save()
        except Unreachable as e:
            board = None
            errors["camera"] = f"camera not reachable, the change is sent when it is back ({e})"[:200]
        want, pi = split(rec["values"], rec["board_keys"])
        if board is not None:
            diff = {k: v for k, v in want.items() if board.get(k) != v}
            if diff:
                try:
                    status, obj = call(worker(w, "/settings"), diff, 6)
                    if status == 200 and obj.get("ok", True):
                        BOARD[cid] = board = {**board, **{k: v for k, v in obj.items() if k in board}}
                        for k in diff:
                            if board.get(k) != diff[k]:
                                errors[k] = "the camera did not take this value"
                    else:
                        for k in diff:
                            errors[k] = str(obj.get("error") or f"the camera answered {status}")[:200]
                except Unreachable as e:
                    errors["camera"] = str(e)[:200]
        # The board's black and white night picture must stay grey: colour changes on the Pi would tint it.
        if want.get("night") == NIGHT_TO_CAM["on"] or want.get("night") == NIGHT_TO_CAM["auto"] and (board or BOARD.get(cid, {})).get("night_on"):
            pi.update(warmth=0, tint=0, saturation=0)
        try:
            status, now = call(worker(w, "/view"))
            if status != 200:
                raise Unreachable("the recorder on the Pi is too old for picture changes")
            if any(now.get(k) != v for k, v in pi.items()):
                status, now = call(worker(w, "/view"), pi)
                if status != 200:
                    errors["pi"] = str(now.get("error", status))[:200]
        except Unreachable as e:
            errors["pi"] = f"recorder not reachable ({e})"[:200]
        ERRORS[cid] = errors
        return errors


def change(cid, w, patch):
    rec = STORE.cam(cid)
    cleaned, bad = {}, {}
    for k, v in patch.items():
        try:
            cleaned[k] = check(k, v, rec["board_keys"])
        except (ValueError, TypeError) as e:
            bad[str(k)[:32]] = str(e)
    if cleaned:
        with STORE.lock:
            rec["values"].update(cleaned)
        STORE.save()
        bad.update(sync(cid, w))
        # A value the board refused must not be sent again for ever: go back to what it has.
        for k in cleaned:
            if k in bad and k in ("framesize", "quality", "fps"):
                with STORE.lock:
                    rec["values"].pop(k, None)
                STORE.save()
    return bad


def set_up(cid, wish):
    """A new camera was set up on the page: keep its name and first settings until it reports for the first time.
    What its firmware can do is not known yet, so only the values are checked; split() leaves out the rest."""
    values = {}
    every = {k: True for k in (*SLIDERS, *STREAM_KEYS, "framesize", "night")}
    settings = wish.get("settings")
    for k, v in (settings if isinstance(settings, dict) else {}).items():
        try:
            values[k] = check(k, v, every)
        except (ValueError, TypeError) as e:
            log(f"{cid}: setup value {str(k)[:32]} left out: {e}")
    with STORE.lock:
        rec = STORE.cam(cid)
        rec["values"].update(values)
        rec["name"] = str(wish.get("name") or "").strip()[:40] or rec.get("name", "")
        rec["removed"] = False
    STORE.save()
    allow(cid)


def discover_now():
    """Has cam_discover.py run at once instead of within two minutes, see esp32cam-discover.path."""
    try:
        STATE_FILE.with_name("discover-now").touch()
    except OSError as e:
        log("discovery not started, it comes by itself within two minutes:", e)


def allow(cid):
    """Whoever set a camera up on the page needn't allow it once more in the notifications."""
    try:
        for path, obj in (("", {"camera": cid, "ip": fw_update._HOSTS.get(cid, ""), "type": "esp32cam"}), (f"/{cid}", {"status": "approved"})):
            status, answer = call(HUB + "/api/v1/pair-requests" + path, obj)
            if status not in (200, 202):
                raise Unreachable(str(answer.get("error") or status))
        fw_update.record(f"{cid}: allowed, because it was set up on the page")
        discover_now()
    except Unreachable as e:
        log(f"{cid}: has to be allowed in the notifications, the hub did not take it: {e}")


def is_removed(cid):
    """Taken off the page by the owner. Its recorder and recordings are not touched."""
    return bool(STORE.cam(cid).get("removed"))


def controls(rec):
    """What the page should show, and who does the work."""
    keys = rec["board_keys"]
    out = {}
    for k in SLIDERS:
        if k in keys:
            out[k] = {"by": "camera", "min": 0 if k == "denoise" else -100, "max": 100, "step": CAM_STEP}
        elif k in PI_SLIDERS:
            out[k] = {"by": "pi", "min": -100, "max": 100, "step": 5}
    on_board = "hmirror" in keys and "vflip" in keys
    for k in SWITCHES:
        out[k] = {"by": "camera" if on_board else "pi"}
    out["rotate"] = {"by": "pi"}
    out["night"] = {"by": "camera" if "night" in keys else "pi", "auto": "night" in keys}
    for k, (lo, hi) in STREAM_KEYS.items():
        if k in keys:
            out[k] = {"by": "camera", "min": lo, "max": hi, "step": 1}
    if "framesize" in keys:
        out["framesize"] = {"by": "camera", "options": SIZES}
    return out


# ------------------------------------------------------------------ status
HEALTH = {}
LAST_ASKED = [0.0]


def poll_health(item):
    cid, w = item
    try:
        _, h = call(worker(w, "/health"), timeout=2)
    except Unreachable:
        h = {}
    HEALTH[cid] = h
    return h


def is_online(h):
    age = h.get("last_frame_age_s")
    return age is not None and age < 10


def camera_json(cid, w):
    rec, h = STORE.cam(cid), HEALTH.get(cid, {})
    board = BOARD.get(cid, {})
    values = {**DEFAULT_VALUES, **{k: board[k] for k in ("framesize", "quality", "fps") if k in board}, **rec["values"]}
    ctl = controls(rec)
    if board.get("sensor") == "OV2640":            # the firmware can't tell from this module how dark it is, so automatic night never starts
        ctl["night"]["auto"] = False
        values["night"] = "off" if values.get("night") == "auto" else values.get("night")
    return {"id": cid, "name": rec.get("name") or w["name"], "board": board.get("board") or w["board"], "push": w["push"],
            "sensor": board.get("sensor") or ("GC0328" if w["push"] else ""),
            "updating": fw_update.updating(cid), "online": is_online(h), "recording": bool(h.get("recording")) and is_online(h), "motion": bool(h.get("motion")),
            "rssi": wifi_networks.signal(cid), "wifi": wifi_networks.able(cid, w), **reach.state(cid),
            "pairing": h.get("pairing"), "fps": h.get("capture_fps", 0), "viewers": h.get("viewers"), "frame_age_s": h.get("last_frame_age_s"),
            "width": h.get("width"), "height": h.get("height"),
            "night_now": board.get("night_on"),        # real state when automatic; None: the firmware does not tell (before motion-10, s3-1.6)
            "engines": h.get("engines", {}), "pi_inference_ms": h.get("pi_inference_ms"), "view_ms": h.get("view_ms"),
            "values": {k: v for k, v in values.items() if k in ctl}, "controls": ctl, "errors": ERRORS.get(cid, {})}


_cpu = [None, 0.0]


def system_json():
    out = {"load": round(os.getloadavg()[0], 2), "cores": os.cpu_count()}
    try:
        t = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
        idle, total = t[3] + t[4], sum(t)
        if _cpu[0] and total > _cpu[0][1]:
            _cpu[1] = round(100 * (1 - (idle - _cpu[0][0]) / (total - _cpu[0][1])))
        _cpu[0] = (idle, total)
        out["cpu_pct"] = _cpu[1]
        out["temp_c"] = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        d = shutil.disk_usage(STORAGE)
        out["disk_free_gb"], out["disk_total_gb"] = d.free // 10 ** 9, d.total // 10 ** 9
    except OSError:
        pass
    return out


SYSTEM = {}
OUTAGES = Outages(STATE_FILE.with_name("outages.json"))
DISMISSED = Dismissed(STATE_FILE.with_name("dismissed.json"))


SAVING = "recordings"      # stands for all cameras in the list of outages: a disk that has gone away is one outage, not one per camera


def look_for_outages():
    seen, saved = {}, True
    for cid in workers():
        h = HEALTH.get(cid, {})
        paused = bool(h.get("paused") or fw_update.updating(cid))
        if not is_removed(cid):
            seen[cid] = (h.get("last_frame_age_s"), paused)
        if h.get("last_frame_age_s") is not None and not paused and not h.get("recording"):
            saved = False
    seen[SAVING] = (0 if saved else None, False)
    for e in OUTAGES.look(seen):
        if e["camera"] == SAVING:
            log("recordings are saved again" if e["to"] else "recordings are not being saved")
        else:
            log(e["camera"], "sends pictures again" if e["to"] else "sends no pictures")


def health_loop():
    while True:
        busy = time.time() - LAST_ASKED[0] < 15       # somebody has the page open
        try:
            with ThreadPoolExecutor(4) as ex:
                list(ex.map(poll_health, workers().items()))
            look_for_outages()
            SYSTEM.update(system_json())
        except Exception as e:
            log("status loop:", e)
        time.sleep(2 if busy else 15)


def reach_loop():
    while True:
        for cid in workers():
            h = HEALTH.get(cid, {})
            if cid in reach.RESTART or time.time() - LAST_ASKED[0] < 15 and not is_removed(cid):
                try:
                    reach.look(cid, is_online(h), h.get("last_frame_age_s"))
                except Exception as e:
                    log(cid, "asking whether it answers failed:", e)
        time.sleep(2)


def sync_loop():
    while True:
        for cid, w in workers().items():
            if is_removed(cid) or fw_update.updating(cid):
                continue
            try:
                before = ERRORS.get(cid)
                errors = sync(cid, w)
                if errors != before:
                    log(cid, "settings:", errors or "in step")
            except Exception as e:
                log(cid, "sync failed:", e)
        time.sleep(30)


# ------------------------------------------------------------------ web server
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".svg": "image/svg+xml", ".png": "image/png", ".webmanifest": "application/manifest+json"}
CAM_GET = re.compile(r"^/cam/([a-z0-9-]{3,40})/(stream|preview\.jpg|snapshot\.jpg|recordings(?:/.*)?|board-status)$")
HUB_GET = re.compile(r"^/api/v1/(cameras|engines|pair-requests|doorbell/alerts|doorbell/photo/[a-z0-9-]+/[A-Za-z0-9_.-]+)$")
FIRMWARE = re.compile(r"^/api/v1/(firmware|setup)(?:/|$)")
WIFI = re.compile(r"^/api/v2/cameras/([a-z0-9-]{3,40})/wifi$")
HUB_SET = re.compile(r"^/api/v1/(cameras/[a-z0-9-]+/ai|pair-requests/[a-z0-9-]+)$")


class Handler(BaseHTTPRequestHandler):
    server_version = "camera-web"
    timeout = 30                                   # drops viewers that vanished without closing

    def log_message(self, *a):
        pass

    def reply(self, code, data, ctype="application/json", cache="no-store"):
        if isinstance(data, (dict, list)):
            data = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def body(self):
        # Demanding JSON keeps other web sites from changing settings through a visitor's browser.
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            raise ValueError("send JSON")
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= 16384:
            raise ValueError("bad request size")
        obj = json.loads(self.rfile.read(n))
        if not isinstance(obj, dict):
            raise ValueError("expected a JSON object")
        return obj

    def firmware(self, module):
        if module is None:
            self.close_connection = True
            return self.reply(501, {"error": "Setting up new cameras is not installed on the Pi yet"})
        status, ctype, data = module.handle(self.command, self.path, self.headers, self.rfile)
        if status >= 400:                          # the upload may not have been read to its end
            self.close_connection = True
        return self.reply(status, data, ctype)

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        p = u.path
        if self.command == "GET" and (m := FIRMWARE.match(p)):
            return self.firmware(fw_update if m[1] == "firmware" else setup_camera)
        if p == "/api/v2/cameras":
            LAST_ASKED[0] = time.time()
            return self.reply(200, {"cameras": [camera_json(c, w) for c, w in workers().items() if not is_removed(c)],
                                    "removed": [{"id": c, "name": STORE.cam(c).get("name") or w["name"],
                                                 "online": is_online(h), "recording": bool(h.get("recording"))}
                                                for c, w in workers().items() if is_removed(c) for h in [HEALTH.get(c, {})]],
                                    "outages": OUTAGES.recent({SAVING} | {c for c in workers() if not is_removed(c)}),
                                    "dismissed": DISMISSED.rev, "system": SYSTEM})
        if p == "/api/v2/dismissed":
            return self.reply(200, DISMISSED.view())
        if m := WIFI.match(p):
            cam = fw_update.cameras().get(m[1])
            return self.reply(200, wifi_networks.view(m[1], cam)) if cam else self.reply(404, {"error": "camera not found"})
        m = CAM_GET.match(p)
        if m:
            w = workers().get(m[1])
            if not w:
                return self.reply(404, {"error": "camera not found"})
            return self.relay(worker(w, "/" + m[2] + ("?" + u.query if u.query else "")))
        if HUB_GET.match(p):
            return self.relay(HUB + p + ("?" + u.query if u.query else ""))
        return self.static(p)

    do_HEAD = do_GET

    def do_POST(self):
        p = urllib.parse.urlsplit(self.path).path
        if m := FIRMWARE.match(p):
            return self.firmware(fw_update if m[1] == "firmware" else setup_camera)
        try:
            obj = self.body()
            m = re.match(r"^/api/v2/cameras/([a-z0-9-]{3,40})/(settings|name|removed|refresh|connect|restart)$", p)
            if m:
                w = workers().get(m[1])
                if not w:
                    return self.reply(404, {"error": "camera not found"})
                errors = {}
                if m[2] == "name":
                    with STORE.lock:
                        STORE.cam(m[1])["name"] = str(obj.get("name", "")).strip()[:40]
                    STORE.save()
                elif m[2] == "removed":
                    with STORE.lock:
                        STORE.cam(m[1])["removed"] = obj.get("removed") is True
                    STORE.save()
                    log(m[1], "removed from the page" if is_removed(m[1]) else "back on the page")
                    fw_update.record(f"{m[1]}: {'removed from the page' if is_removed(m[1]) else 'back on the page'}")
                elif m[2] in ("connect", "refresh"):       # "refresh": a page opened before this version
                    reach.connect(m[1], w["push"], lambda: call(worker(w, "/reconnect"), {}), lambda: poll_health((m[1], w)).get("last_frame_age_s"))
                elif m[2] == "restart":
                    reach.restart(m[1])
                else:
                    errors = change(m[1], w, obj)
                return self.reply(200, {"ok": not errors, "errors": errors, "camera": camera_json(m[1], w)})
            if m := WIFI.match(p):
                cams = fw_update.cameras()
                if m[1] not in cams:
                    return self.reply(404, {"error": "camera not found"})
                others = wifi_networks.command(m[1], cams, obj)
                return self.reply(200, {"ok": True, "others": others, "wifi": wifi_networks.view(m[1], cams[m[1]])})
            if p == "/api/v2/checkin":                     # from the cameras themselves, see checkin.py
                cid = str(obj.get("id") or "")
                if cid not in workers():
                    return self.reply(404, {"error": "camera not found"})
                return self.reply(200, checkin.report(cid, self.client_address[0], obj, HEALTH.get(cid, {}).get("last_frame_age_s")))
            if p == "/api/v2/dismissed":
                DISMISSED.change(obj.get("keys"), obj.get("back") is True)
                return self.reply(200, {"ok": True, **DISMISSED.view()})
            if HUB_SET.match(p):
                status, out = self.to_hub(p, obj)
                if status == 200 and out.get("status") == "approved":
                    fw_update.record(f"{out.get('camera')}: allowed on the page")
                    discover_now()
                return self.reply(status, out)
            return self.reply(404, {"error": "not found"})
        except fw_update.Problem as e:
            return self.reply(e.code, {"error": str(e)})
        except Unreachable as e:
            return self.reply(502, {"error": str(e)})
        except (ValueError, TypeError) as e:
            return self.reply(400, {"error": str(e)})

    def to_hub(self, path, obj):
        """The hub wants PUT for detection settings and POST for camera approval."""
        method = "PUT" if path.endswith("/ai") else "POST"
        req = urllib.request.Request(HUB + path, data=json.dumps(obj).encode(), method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=6) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, {"error": e.read(500).decode(errors="replace")}
        except OSError as e:
            raise Unreachable(f"the hub does not answer ({e})")

    def relay(self, url):
        headers = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
        try:
            up = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10)
        except urllib.error.HTTPError as e:
            up = e
        except OSError as e:
            return self.reply(503, {"error": f"not reachable: {e}"})
        with up:
            self.send_response(up.status if hasattr(up, "status") else up.code)
            for k in ("Content-Type", "Content-Length", "Content-Disposition", "Content-Range", "Accept-Ranges"):
                if up.headers.get(k):
                    self.send_header(k, up.headers[k])
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                while True:
                    part = up.read1(65536)
                    if not part:
                        break
                    self.wfile.write(part)
            except OSError:                        # viewer left, or the camera went quiet
                self.close_connection = True

    def static(self, p):
        p = "/index.html" if p == "/" else p
        path = (WEB_DIR / p.lstrip("/")).resolve()
        if WEB_DIR.resolve() not in path.parents or not path.is_file() or path.suffix not in TYPES:
            return self.reply(404, b"not found", "text/plain")
        return self.reply(200, path.read_bytes(), TYPES[path.suffix], "no-cache")


def main():
    if hasattr(fw_update, "ON_SETUP"):
        fw_update.ON_SETUP.append(set_up)
    fw_update.start()
    wifi_networks.PAGE_OPEN[0] = lambda: time.time() - LAST_ASKED[0] < 15
    wifi_networks.start()
    for fn in (health_loop, sync_loop, reach_loop):
        threading.Thread(target=fn, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    log(f"listening on port {PORT}, {len(workers())} cameras")
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
