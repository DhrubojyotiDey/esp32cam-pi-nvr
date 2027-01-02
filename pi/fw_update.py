#!/usr/bin/env python3
"""Firmware updates over Wi-Fi for the ESP32 cameras.

Used by webapp.py: call start() once, then pass every /api/v1/firmware* request to handle().
The other half is firmware/common/wireless_update.h on the cameras, which explains the protection.

Firmware files come from the Arduino IDE (Sketch > Export Compiled Binary) or ESP-IDF and are uploaded
on the page. "Update" sends one to one camera or to all cameras of that type, one after the other, and
stops at the first failure, so a bad version can never reach every camera. The recorder of the camera is paused while the
file is sent, which also leaves the camera's whole Wi-Fi link to it, and the job ends when the picture is back.

New versions come with the web app or from the owner's GitHub repository, which is looked through every few hours and when
somebody presses "Check for updates". versions.json keeps the version and the update history of every camera, see _note().

There is no password (the owner's decision, 2026-12-26): whoever is in the home network can add, delete and install firmware.
Other web sites can't, because their pages may not send these content types to the Pi.
"""
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import secrets
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import camera_address
import fw_build

CONF_DIR = Path(os.environ.get("CONF_DIR", "/etc/esp32cam-nvr.d"))
CAMERAS_JSON = Path(os.environ.get("CAMERAS_JSON", str(CONF_DIR / "cameras.json")))
DIR = Path(os.environ.get("FIRMWARE_DIR", "/var/lib/esp32cam-nvr/firmware"))
BUNDLED = Path(os.environ.get("FIRMWARE_BUNDLED", str(Path(__file__).resolve().parent / "firmware")))   # .bin files that come with the web app
BOARD_PORT = int(os.environ.get("BOARD_PORT", "80"))
CHECK_EVERY = float(os.environ.get("FIRMWARE_CHECK_EVERY", "60"))
LOG_FILE = Path(os.environ.get("CAMERA_LOG", str(DIR.parent / "camera-setup.log")))   # finding, pairing, setting up and updating cameras
RESUME_WAIT = float(os.environ.get("FIRMWARE_RESUME_WAIT", "60"))      # for the first picture after an update
SEARCH_EVERY = float(os.environ.get("FIRMWARE_SEARCH_EVERY", "21600"))   # looking for new versions on GitHub, seconds; 0 = never
HOLD = 120                                                            # the recorder starts again by itself after this time
BOARD_TRIAL = 300                                                     # WU_TRIAL_MS in wireless_update.h, in seconds
LOW_VOLTAGE = 9                                                       # ESP_RST_BROWNOUT, the reason for the last restart
RESULT_WAIT = float(os.environ.get("FIRMWARE_RESULT_WAIT", "480"))    # longer than the camera's own 5 minute trial
POLL_EVERY = float(os.environ.get("FIRMWARE_POLL_EVERY", "3"))
MAX_FILE = 8 << 20
ID_RE = re.compile(r"^[a-z0-9-]{3,40}$")
TAG_RE = re.compile(rb"ESPCAM-FIRMWARE\|([a-z0-9-]{3,39})\|([A-Za-z0-9._-]{1,31})\|END")
CHIPS = {0: "ESP32", 9: "ESP32-S3"}
STARTERS = {"starter-esp32": "ESP32", "starter-esp32s3": "ESP32-S3"}   # new boards, see setup_camera.py

_LOCK = threading.RLock()                                             # files on disk and the values below
_SEARCH_LOCK = threading.Lock()                                       # one search on GitHub at a time
_BOARD_LOCK = threading.Lock()                                        # one conversation with the cameras at a time
_STATE, _HOSTS = {}, {}
_JOB = {}
_LAST_SCAN = {}
ON_SETUP = []                                                         # called with (camera id, choices) after a new board was set up


_FILE_LOG = logging.getLogger("camera-setup")
_FILE_LOG.propagate = False


def record(*a):
    """Adds a line to the log file only. It never holds a Wi-Fi name, a password or an update key."""
    try:
        if not _FILE_LOG.handlers:
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            h = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1 << 20, backupCount=4, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
            _FILE_LOG.addHandler(h)
            _FILE_LOG.setLevel(logging.INFO)
        _FILE_LOG.info("%s", " ".join(str(x) for x in a).replace("\n", " "))
    except OSError as e:
        print("firmware: log file:", e, flush=True)


def log(*a):
    print("firmware:", *a, flush=True)
    record(*a)


def _pi_state():
    """The Pi's own condition, to tell its problems from those of a camera."""
    try:
        temp = f"{int(Path('/sys/class/thermal/thermal_zone0/temp').read_text()) / 1000:.0f} C"
    except (OSError, ValueError):
        temp = "temperature unknown"
    return f"Pi: load {os.getloadavg()[0]:.1f}, {temp}"


class Problem(Exception):
    """Something to show to the person. code = HTTP status."""
    def __init__(self, text, code=400):
        super().__init__(text)
        self.code = code


# ------------------------------------------------------------------ small files in DIR
def _read(name, default):
    try:
        return json.loads((DIR / name).read_text())
    except (OSError, ValueError):
        return default


def _write(name, obj):
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = DIR / (name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, DIR / name)


# ------------------------------------------------------------------ firmware files
def inspect(data):
    """Board type, version and build of an ESP32 .bin file. Raises Problem when it cannot be installed over Wi-Fi."""
    hint = "In the Arduino IDE use Sketch > Export Compiled Binary and pick the file ending in .ino.bin"
    if len(data) < 1024 or data[0] != 0xE9 or struct.unpack_from("<I", data, 0x20)[0] != 0xABCD5432:
        raise Problem("This is not a firmware file for wireless updates. " + hint)
    if data[23] == 1 and hashlib.sha256(data[:-32]).digest() != data[-32:]:
        raise Problem("The file is damaged or incomplete. Export it again")
    tags = set(TAG_RE.findall(data))
    if not tags:
        raise Problem("This firmware has no wireless update support. After installing it, the camera could only be updated by USB")
    if len(tags) > 1:
        raise Problem("This firmware names more than one board type")
    board, version = (x.decode() for x in tags.pop())
    return {"board": board, "version": version, "build": data[0xB0:0xB8].hex(), "size": len(data),
            "chip": CHIPS.get(struct.unpack_from("<H", data, 12)[0], "unknown"), "sha256": hashlib.sha256(data).hexdigest()}


def files():
    """Newest first."""
    out = [f for f in _read("files.json", []) if (DIR / (f["id"] + ".bin")).is_file()]
    return sorted(out, key=lambda f: -f["added"])


def add_file(data):
    """Files stay until the person deletes them."""
    info = inspect(data)
    with _LOCK:
        DIR.mkdir(parents=True, exist_ok=True)
        info["id"] = info["sha256"][:16]
        info["added"] = time.time()
        tmp = DIR / (info["id"] + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, DIR / (info["id"] + ".bin"))
        _write("files.json", [info] + [f for f in files() if f["id"] != info["id"]])
    log(f"new file: {info['board']} {info['version']} ({info['size']} bytes)")
    return info


def import_bundled():
    """Offers the firmware that was installed with the web app. Each file once, so a deleted one stays deleted."""
    seen = _read("bundled.json", [])
    for p in sorted(BUNDLED.glob("*.bin")) if BUNDLED.is_dir() else []:
        try:
            data = p.read_bytes()
            fid = hashlib.sha256(data).hexdigest()[:16]
            if fid not in seen:
                add_file(data)
                seen.append(fid)
                _write("bundled.json", seen)
        except (OSError, Problem) as e:
            log(f"{p.name} not used: {e}")


def delete_file(fid):
    with _LOCK:
        if running() and _JOB["file"]["id"] == fid:
            raise Problem("This file is being installed right now", 409)
        rest = [f for f in files() if f["id"] != fid]
        if len(rest) == len(files()):
            raise Problem("File not found", 404)
        _write("files.json", rest)
        (DIR / (fid + ".bin")).unlink(missing_ok=True)


# ------------------------------------------------------------------ versions.json: what every camera runs and ran
KEEP = 30                                                             # entries per camera


def _versions():
    v = _read("versions.json", {})
    v = v if isinstance(v, dict) else {}
    return {"cameras": v.get("cameras", {}), "checked": v.get("checked", {})}


def _note(cid, version, board, build, how, text="", at=None):
    """Adds to a camera's history. how = update, setup, failed or seen (it runs another version than the Pi had noted,
    so it was not installed from here)."""
    with _LOCK:
        v = _versions()
        c = v["cameras"].setdefault(cid, {"history": []})
        at = at or time.time()
        if how != "failed":
            c.update(version=version, board=board, build=build, since=at)
        c["history"] = ([{"version": version, "at": at, "how": how, "text": text}] + c["history"])[:KEEP]
        try:
            _write("versions.json", v)
        except OSError as e:                                          # an update must not fail because of its history
            log(f"{cid}: history not saved: {e}")


def _seen(cid, st):
    """Notes a version that came by USB, or before the Pi kept this record."""
    if not st or not st.get("version") or st.get("trial") or st.get("board") in STARTERS:
        return
    if running() and cid in _JOB["cameras"]:                          # _run() notes that itself
        return
    old = _versions()["cameras"].get(cid, {})
    if old.get("version") == st["version"] and (not st.get("build") or old.get("build") in (st["build"], "")):
        if st.get("build") and not old.get("build"):                  # taken over from the log, which has no build
            with _LOCK:
                v = _versions()
                v["cameras"][cid].update(build=st["build"], board=st.get("board", ""))
                _write("versions.json", v)
        return
    last = (old.get("history") or [{}])[0]                            # an update that we gave up on, but that worked in the end?
    late = last.get("how") == "failed" and last["version"] == st["version"]
    _note(cid, st["version"], st.get("board", ""), st.get("build", ""), "update" if late else "seen")


def _from_log():
    """Fills an empty versions.json with the updates in the log file, which is older than it."""
    if isinstance(_read("versions.json", None), dict):
        return
    job = {}
    for name in (LOG_FILE.with_name(LOG_FILE.name + ".1"), LOG_FILE):
        try:
            lines = name.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (.*)", line)
            if not m:
                continue
            if n := re.match(r"--- (setup|update) of (.+) to (\S+) \(([a-z0-9-]+)\)", m[2]):
                job = {"how": n[1], "cameras": n[2].split(", "), "version": n[3], "board": n[4], "runs": {}}
            elif n := re.match(r"([a-z0-9-]+): \d+ s after sending: answers with ([^\s,]+),", m[2]):
                job.get("runs", {})[n[1]] = n[2]                      # firmware from GitHub can be newer than the planned one
            elif (n := re.match(r"([a-z0-9-]+): (done|failed)\b ?(.*)", m[2])) and n[1] in job.get("cameras", ()):
                if n[3] != "Already had this version":
                    done = n[2] == "done"
                    _note(n[1], done and job["runs"].get(n[1]) or job["version"], job["board"], "", job["how"] if done else "failed", n[3],
                          time.mktime(time.strptime(m[1], "%Y-%m-%d %H:%M:%S")))


# ------------------------------------------------------------------ talking to a camera
def cameras():
    """The recorder env files, like the web app and the hub. Cameras that push their pictures have no server."""
    names = {}
    try:
        names = {str(c.get("id")): str(c.get("name", "")) for c in json.loads(CAMERAS_JSON.read_text())["cameras"]}
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        pass
    out = {}
    for f in sorted(CONF_DIR.glob("*.env")):
        env = {}
        try:
            for line in f.read_text().splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip("\"'")
        except OSError:
            continue
        cid = env.get("CAM_ID", f.stem)
        if ID_RE.fullmatch(cid) and env.get("STREAM_PORT"):     # doorbell.env and the like are not cameras
            out[cid] = {"name": names.get(cid) or cid, "push": env.get("PUSH_MODE") == "1",
                        "host": urlsplit(env.get("CAM_URL", "")).hostname, "port": env["STREAM_PORT"]}
    return out


def ask(host, method="GET", path="/update", body=None, headers=None, timeout=5, progress=None):
    """One request, never following redirects (older firmware answers unknown pages with one)."""
    c = http.client.HTTPConnection(host, BOARD_PORT, timeout=timeout)
    try:
        c.putrequest(method, path)
        for k, v in {**(headers or {}), "Content-Length": str(len(body or b"")), "Connection": "close"}.items():
            c.putheader(k, v)
        c.endheaders()
        broken = None
        try:
            for i in range(0, len(body or b""), 8192):
                c.send(body[i:i + 8192])
                if progress:
                    progress(min(i + 8192, len(body)))
        except OSError as e:
            broken = e                                 # the camera may have said why before it hung up
        try:
            r = c.getresponse()
            raw = r.read(1 << 16)
        except (OSError, http.client.HTTPException) as e:
            raise broken or e
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        return r.status, obj if isinstance(obj, dict) else None
    finally:
        c.close()


def _is(cid, host, timeout=5):
    """The update state when `host` is this camera, {} when it is but its firmware has no update service, else None."""
    try:
        status, obj = ask(host, timeout=timeout)
        if status == 200 and obj and "nonce" in obj:
            return obj if obj.get("id") == cid else None
        status, obj = ask(host, path="/info", timeout=timeout)
        if status == 200 and obj and obj.get("id"):
            return {"version": obj.get("fw", "")} if obj["id"] == cid else None
        return {}                                      # something answers, but it does not say who it is
    except (OSError, http.client.HTTPException):
        return None


def _scan(cid):
    """Looks for a camera whose address has changed. At most every 2 minutes per camera."""
    if time.time() - _LAST_SCAN.get(cid, 0) < 120 or not camera_address.may_search(cid, 40):      # a recorder may have just done it
        return None
    _LAST_SCAN[cid] = time.time()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        net = ipaddress.ip_network(s.getsockname()[0] + "/24", strict=False)
    except OSError:
        return None
    finally:
        s.close()
    with ThreadPoolExecutor(32) as ex:
        for host, st in ex.map(lambda h: (h, _is(cid, h, 1)), [str(h) for h in net.hosts()]):
            if st:
                _HOSTS[cid] = host
                camera_address.put(cid, host)
                return st
    return None


def wireless_seen(cid):
    """A push camera (the MaixDuino) that once reported firmware with update support (maixlink-2 or newer).
    When such a camera is silent it is offline, not USB-only."""
    noted = _versions()["cameras"].get(cid, {})
    v = noted.get("version", "")
    return noted.get("board") == "maixduino" and v.startswith("maixlink-") and fw_build.number(v) >= [2]


def look(cid, cam, scan=True):
    """Current state of a camera, None when it does not answer."""
    hosts = (_HOSTS.get(cid), camera_address.get(cid), cam["host"], cid + ".local")
    if cam.get("push"):                                # its address comes from the hub, which notes where its pictures come from;
        scan = False                                   # no .local lookup either (an unknown name costs ~5 s under _BOARD_LOCK)
        hosts = hosts[:2]
    unnamed = None
    for host in dict.fromkeys(h for h in hosts if h):
        st = _is(cid, host)
        if st:
            _HOSTS[cid] = host
            return st
        if st == {} and unnamed is None:
            unnamed = st
    return unnamed if unnamed is not None else (_scan(cid) if scan else None)


def give_key(cid, st):
    """The first Pi that talks to a freshly flashed camera becomes the only one that can update it."""
    if "nonce" not in st or st.get("has_key"):
        return
    with _LOCK:
        keys = _read("keys.json", {})
        if cid not in keys:
            keys[cid] = secrets.token_hex(32)
            _write("keys.json", keys)                  # saved first, so it can't get lost
    status, obj = ask(_HOSTS[cid], "POST", "/update/key", keys[cid].encode())
    if status != 200:
        raise Problem((obj or {}).get("error") or f"the camera answered {status}", 502)
    st["has_key"] = True
    log(f"{cid}: paired for updates")


def refresh(only=None):
    """Reads every camera's version. Also what lets a new version on trial know that the Pi can reach it."""
    with _BOARD_LOCK:
        for cid, cam in cameras().items():
            if only and cid != only:
                continue
            # A camera that pushes its pictures (the MaixDuino) is asked only once the hub knows its address.
            st = None if cam["push"] and not camera_address.get(cid) else look(cid, cam)
            try:
                if st:
                    give_key(cid, st)
            except (OSError, http.client.HTTPException, Problem) as e:
                log(f"{cid}: could not hand over the update key: {e}")
            _STATE[cid] = {"seen": time.time(), "st": st}
            _seen(cid, st)


# ------------------------------------------------------------------ firmware made for one board, see fw_build.py
def finished(p):
    """The newest file here that is made for this plan and not older than what a build would give, or None."""
    least = fw_build.number(fw_build.version(p["family"]))
    fit = [f for f in files() if f["board"] == p["board"] and fw_build.number(f["version"]) >= least]
    return max(fit, key=lambda f: fw_build.number(f["version"]), default=None)


def _obtain(cid, p):
    """The firmware for a plan: one that is here, else a finished one from GitHub, else built now."""
    f = finished(p)
    if f:
        return f
    _step(cid, "searching", "In your GitHub repository")
    got = fw_build.search(p, log)
    if got:
        try:
            if inspect(got[1])["board"] == p["board"]:
                return add_file(got[1])
            log("the file from GitHub is for another board")
        except Problem as e:
            log(f"the file from GitHub can't be used: {e}")
    if not fw_build.ready():
        raise Problem("There is no finished firmware for this board, and the Pi can't build one, because its build tools are not installed")
    begin, whole = time.time(), fw_build.minutes(p) * 60

    def progress(text, percent):
        gone = time.time() - begin
        left = gone * (100 - percent) / percent if percent and gone > 60 else max(60, whole - gone)
        _step(cid, "building", text or f"About {max(1, round(left / 60))} min left", percent)
    try:
        return add_file(fw_build.build(p, progress))
    except fw_build.Failed as e:
        raise Problem(str(e))


def _plans():
    return _read("plans.json", {})


# ------------------------------------------------------------------ updating
def running():
    return _JOB.get("state") == "running"


def making():
    """Is the job still getting its firmware? The cameras are not touched yet then."""
    return running() and _JOB["file"]["id"] is None


def _step(cid, state, text="", percent=None):
    with _LOCK:
        c = _JOB["cameras"][cid]
        changed = c["state"] != state
        if not changed and percent is not None and percent // 25 > (c["percent"] or 0) // 25:
            record(f"{cid}: {state} {percent} %")
        c.update(state=state, text=text, percent=percent)
        if changed:
            log(f"{cid}: {state} {text}")
            _write("job.json", _JOB)


def _recorder(cam, path, body=None):
    """The answer of this camera's recorder on the Pi, or None. A new board has no recorder yet."""
    if not str(cam.get("port", "")).isdigit():
        return None
    c = http.client.HTTPConnection("127.0.0.1", int(cam["port"]), timeout=12)
    try:
        c.request("POST" if body else "GET", path, json.dumps(body) if body else None, {"Content-Type": "application/json"})
        r = c.getresponse()
        obj = json.loads(r.read(1 << 16))
        return obj if r.status == 200 and isinstance(obj, dict) else None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        c.close()


def _pause(cid, cam):
    """Pauses the recording. Without it the update still works, as the recorder just loses the camera for a while."""
    if not str(cam.get("port", "")).isdigit():
        return False
    _step(cid, "pausing")
    got = _recorder(cam, "/hold", {"seconds": HOLD})
    if not got:
        log(f"{cid}: its recorder could not be paused, going on without that")
    return bool(got)


def _back(cid, cam):
    """Waits for a new picture. Returns what to tell the person when none came."""
    _step(cid, "resuming")
    end = time.time() + RESUME_WAIT
    while time.time() < end:
        h = _recorder(cam, "/health") or {}
        if h.get("recording") and not h.get("paused") and (h.get("last_frame_age_s") if h.get("last_frame_age_s") is not None else 99) < 3:
            return ""
        time.sleep(min(1, POLL_EVERY))
    return "The new version is running, but there is no picture on the Pi yet"


def _send(cid, cam, info, data):
    st = look(cid, cam)
    if st is None:
        raise Problem("The camera is offline")
    if "nonce" not in st:
        raise Problem("Upload firmware with wireless update support once by USB first")
    if st["board"] != info["board"] and STARTERS.get(st["board"], "-") != info["chip"]:
        raise Problem(f"This file is for {info['board']}, the camera is {st['board']}")
    if st["trial"]:
        raise Problem("The camera is still testing its last update. Try again in a few minutes")
    if st["build"] == info["build"]:
        return st, False
    if info["size"] > st["max_size"]:
        raise Problem("The camera has no room for this. Upload the current firmware once by USB, which also sets up the space")
    give_key(cid, st)
    key = _read("keys.json", {}).get(cid)
    if not key:
        raise Problem("The camera accepts updates from another Pi only. Upload the firmware once by USB to reset that")
    text = f"{st['nonce']}|{info['board']}|{info['size']}|{info['sha256']}"
    held = [time.time()]

    def progress(n):
        _step(cid, "sending", "", int(100 * n / info["size"]))
        if cam.get("held") and time.time() - held[0] > HOLD / 4:       # a slow link: keep the recorder paused
            held[0] = time.time()
            _recorder(cam, "/hold", {"seconds": HOLD})
    mac = hmac.new(bytes.fromhex(key), text.encode(), hashlib.sha256).hexdigest()
    status, obj = ask(_HOSTS[cid], "POST", "/update", data, timeout=60, headers={
        "Content-Type": "application/octet-stream", "X-Update-Board": info["board"],
        "X-Update-Sha256": info["sha256"], "X-Update-Mac": mac},
        progress=progress)
    if status != 200:
        raise Problem("The camera refused the update: " + ((obj or {}).get("error") or f"answer {status}"))
    return st, True


def _low_voltage(cid, st):
    """Did the board restart because of low voltage? Starters before starter-4 can't tell."""
    try:
        _, obj = ask(_HOSTS[cid], path="/hardware" if st["board"] in STARTERS else "/info")
        why = (obj or {}).get("reset_reason")
    except (OSError, http.client.HTTPException):
        why = None
    record(f"{cid}: reason for its last restart: {why if why is not None else 'not told'}{' (low voltage)' * (why == LOW_VOLTAGE)}")
    return why == LOW_VOLTAGE


def _told(st):
    """What the board itself says about its failed trial ("failed" in GET /update, from motion-15 and s3-2.6 on), or None.
    Written by the version that failed, for example "motion-16: no Wi-Fi, reason 201, -81 dBm"."""
    text = st.get("failed")
    if not isinstance(text, str):
        return None
    if m := re.search(r": no Wi-Fi, reason \d+, (-\d+ dBm|not in range)$", text):
        return ("The new firmware could not join the Wi-Fi " + ("because the network was not in range" if m[1] == "not in range" else f"(signal {m[1]})"),
                "Move the camera closer to the router, then try again")
    if text.endswith(": no pictures"):
        return "The new firmware got no pictures from the camera module", "Check that the module's ribbon cable sits firmly, then try again"
    if text.endswith(": the Pi did not reach this board"):
        return "The new firmware was in the Wi-Fi, but the Pi did not reach it", "Try again"
    return None


def _result(cid, cam, info, sent):
    """Waits until the camera has decided. It needs our requests for that, see wu_poll() in wireless_update.h.
    sent = when the file went out; an answer from a camera that has been up longer than that is from before its restart."""
    wait = RESULT_WAIT * 2 if cam.get("push") else RESULT_WAIT    # the MaixDuino's K210 also takes its program and restarts
    end, st, before = time.time() + wait, None, ""
    while time.time() < end:
        time.sleep(POLL_EVERY)
        with _BOARD_LOCK:
            st = look(cid, cam, scan=False)
            if st is None and time.time() > end - wait + 60:
                st = look(cid, cam)
            _STATE[cid] = {"seen": time.time(), "st": st}
        now = "no answer" if not st or "nonce" not in st else f"answers with {st['version']}, on trial: {st['trial']}, last update: {st.get('last')}"
        if now != before:
            record(f"{cid}: {time.time() - sent:.0f} s after sending: {now}" + (f", up for {st['uptime_s']} s" if now != "no answer" else ""))
            before = now
        if not st or "nonce" not in st:
            continue
        if st["build"] == info["build"]:
            if not st["trial"]:
                return
            _step(cid, "checking", "The new version is running and being tested")
        elif st["uptime_s"] < time.time() - sent:
            back = "the starter" if st["board"] in STARTERS else st["version"]
            if cam.get("push") and not _low_voltage(cid, st):       # the MaixDuino: its K210 decides as well
                raise Problem(f"The new firmware arrived, but the camera program on the board's main chip did not start in time, "
                              f"so it went back to {back}")
            if _low_voltage(cid, st):
                raise Problem(f"The board's supply voltage dropped too low while the new firmware was starting, so it went back to {back}. "
                              "Use a 5 V, 2 A supply and a short cable, then try again")
            if isinstance(st.get("failed"), str):
                record(f"{cid}: the board says why: {st['failed'][:95]!r}")
            if told := _told(st):
                raise Problem(f"{told[0]}, so the camera went back to {back}. {told[1]}")
            if time.time() - sent < BOARD_TRIAL - 30:         # it did not even use its trial time
                raise Problem(f"The new firmware arrived, but the board restarted by itself while starting it, so it went back to {back}. "
                              "The usual cause is weak power: use a 5 V, 2 A supply and a short cable, then try again")
            if st["board"] in STARTERS:
                raise Problem("The camera firmware did not get a picture or could not reach the Pi, so the board went back to the starter")
            raise Problem(f"The new version did not work, so the camera went back to {st['version']}")
    raise Problem("The camera did not come back" if st is None else "The camera did not confirm the new version")


def _run(cids, info, resume=None):
    ok = True
    try:
        if info.get("plan"):
            try:
                info = _obtain(cids[0], info["plan"])
            except Problem as e:
                _step(cids[0], "failed", str(e))
                cids, ok = [], False
            else:
                with _LOCK:
                    _JOB["file"] = info
        data = b"" if resume or not cids else (DIR / (info["id"] + ".bin")).read_bytes()
        cams = {**cameras(), **_JOB.get("extra", {})}
        for cid in cids:
            held = False
            try:
                if cid not in cams:
                    raise Problem("The camera is no longer set up on the Pi")
                sent = True
                if resume != cid:
                    held = cams[cid]["held"] = _pause(cid, cams[cid])
                    _step(cid, "sending", "", 0)
                    try:
                        with _BOARD_LOCK:
                            _, sent = _send(cid, cams[cid], info, data)
                    except (OSError, http.client.HTTPException) as e:
                        log(f"{cid}: {e!r}")
                        raise Problem("The connection broke while sending. The camera keeps its old version")
                    finally:
                        if held:                       # the board only keeps a version that works together with the recorder
                            _recorder(cams[cid], "/hold", {"seconds": 0})
                if sent:
                    since = _JOB["started"] if resume == cid else time.time()
                    _step(cid, "restarting")
                    _result(cid, cams[cid], info, since)
                missing = _back(cid, cams[cid]) if held or resume == cid and _recorder(cams[cid], "/health") else ""
                if sent:
                    _note(cid, info["version"], info["board"], info["build"], "setup" if _JOB.get("setup") else "update", missing)
                _step(cid, "done", missing or ("" if sent else "Already had this version"))
            except Problem as e:
                _note(cid, info["version"], info["board"], info["build"], "failed", str(e))
                _step(cid, "failed", str(e))
                ok = False
                break
    except Exception as e:                             # never leave the page showing a job that has died
        log(f"update stopped: {e!r}")
        ok = False
    if ok and _JOB.get("setup"):
        for fn in ON_SETUP:
            try:
                fn(cids[0], _JOB["setup"])
            except Exception as e:
                log(f"{cids[0]}: could not store the choices: {e!r}")
    with _LOCK:
        for c in _JOB["cameras"].values():
            if c["state"] not in ("done", "failed"):
                c.update(state="skipped", text="Not updated", percent=None)
        _JOB.update(state="done" if ok else "failed", finished=time.time())
        record(f"--- {_JOB['state']} after {_JOB['finished'] - _JOB['started']:.0f} s. {_pi_state()}")
        _write("job.json", _JOB)


def start_setup(fid, cid, cam, choices):
    """Installs camera firmware on a new board that still runs the starter. fid can also be a plan of fw_build.py:
    then the firmware for it is found or built first."""
    with _LOCK:
        if running():
            raise Problem("An update is already running", 409)
        if isinstance(fid, dict):
            _write("plans.json", {**_plans(), fid["board"]: fid})          # for later updates of this camera
            info = _planned(fid)
        else:
            info = next((f for f in files() if f["id"] == fid), None)
        if not info:
            raise Problem("File not found", 404)
        _begin([cid], info, extra={cid: cam}, setup=choices)


def _planned(p):
    return {"id": None, "board": p["board"], "version": fw_build.version(p["family"]), "build": "", "plan": p}


def _begin(cids, info, **more):
    _JOB.clear()
    _JOB.update(state="running", started=time.time(), finished=None, file=info,
                cameras={c: {"state": "waiting", "text": "", "percent": None} for c in cids}, **more)
    if more.get("setup"):
        _JOB["cameras"][cids[0]]["name"] = more["setup"].get("name") or ""
    _write("job.json", _JOB)
    record(f"--- {'setup' if more.get('setup') else 'update'} of {', '.join(cids)} to {info['version']} ({info['board']}). {_pi_state()}")
    threading.Thread(target=_run, args=(cids, info), daemon=True).start()


def start_update(fid, want):
    with _LOCK:
        if running():
            raise Problem("An update is already running", 409)
        p = _plans().get(fid[6:]) if fid.startswith("build:") else None
        info = _planned(p) if p else next((f for f in files() if f["id"] == fid), None)
        if not info:
            raise Problem("File not found", 404)
        known = {c["id"]: c for c in overview()["cameras"]}
        if want == "all":
            cids = [c for c, x in known.items() if x["update"] and x["update"]["file"] == fid]         # never puts an older version on a camera
            if not cids:
                raise Problem("No connected camera needs this file", 409)
        else:
            if not isinstance(want, list) or not want or not all(isinstance(c, str) and c in known for c in want):
                raise Problem("Camera not found", 404)
            cids = list(dict.fromkeys(want))
        _begin(cids, info)


# ------------------------------------------------------------------ for the page
def overview():
    have, out, plans, known = files(), [], _plans(), _versions()
    num = fw_build.number
    for cid, cam in cameras().items():
        rec = _STATE.get(cid) or {}
        st = rec.get("st")
        c = {"id": cid, "name": cam["name"], "online": bool(rec) and st is not None, "version": (st or {}).get("version", ""),
             "board": (st or {}).get("board", ""), "build": (st or {}).get("build", ""), "last": (st or {}).get("last", ""),
             "can_update": False, "update": None, "note": ""}
        noted = known["cameras"].get(cid, {})
        if not c["board"] and c["version"] in ("", noted.get("version")):                  # offline: what it ran last
            c.update({k: noted.get(k, "") for k in ("version", "board", "build")})
        mine = [f for f in have if c["board"] and f["board"] == c["board"]]
        newest = max(mine, key=lambda f: (num(f["version"]), f["added"]), default=None)
        c.update(since=noted.get("since") if noted.get("version") == c["version"] else None, history=noted.get("history", []),
                 checked=known["checked"].get(c["board"]),
                 stored=[{"file": f["id"], "version": f["version"], "added": f["added"],
                          "running": f["build"] == c["build"] if c["build"] else f["version"] == c["version"]}
                         for f in sorted(mine, key=lambda f: num(f["version"]), reverse=True)])
        if cam["push"] and not st and wireless_seen(cid):
            c["note"] = "Offline"                      # it ran maixlink-2 or newer before: no need for the cable
        elif cam["push"] and (not st or "nonce" not in st):
            # The MaixDuino from maixlink-2 on answers like the other cameras (maixduino/esp32-maixlink/src/ota.h)
            c["note"] = "This camera can only be updated by USB"
        elif not rec:
            c["note"] = "Not checked yet"
        elif st is None:
            c["note"] = "Offline"
        elif "nonce" not in st:
            c["note"] = "Needs one USB upload of firmware with wireless update support"
        elif st["board"] in STARTERS:
            c["note"] = "New board. Use \"Add camera assets\""
        elif not st["max_size"]:
            c["note"] = "Needs one USB upload to make room for wireless updates"
        elif st["has_key"] and cid not in _read("keys.json", {}):
            c["note"] = "Accepts updates from another Pi only. Upload the firmware once by USB to reset that"
        else:
            c["can_update"] = True
            p = plans.get(c["board"])
            # Only what is newer than the camera's own version is an update. All others are in "stored".
            if p and not finished(p) and num(fw_build.version(p["family"])) > num(c["version"]):
                c["update"] = {"file": "build:" + c["board"], "version": fw_build.version(p["family"]), "newer": True}
            elif newest and num(newest["version"]) > num(c["version"]):
                c["update"] = {"file": newest["id"], "version": newest["version"], "newer": True}
        out.append(c)
    with _LOCK:
        job = json.loads(json.dumps(_JOB)) or None
    for f in have:
        f["made_for"] = plans.get(f["board"], {}).get("text", "")
    return {"cameras": out, "files": have, "job": job}


def _get(headers, name):
    return headers.get(name) or ""


def _json(headers, rfile):
    if _get(headers, "Content-Type").split(";")[0].strip() != "application/json":
        raise Problem("Send JSON")
    n = _length(headers, 16384)
    try:
        obj = json.loads(rfile.read(n))
    except ValueError:
        obj = None
    if not isinstance(obj, dict):
        raise Problem("Expected a JSON object")
    return obj


def _length(headers, most):
    n = _get(headers, "Content-Length")
    if not n.isdigit() or not 0 < int(n) <= most:
        raise Problem("The file is too large" if n.isdigit() and int(n) > most else "Nothing was sent", 413)
    return int(n)


def handle(method, path, headers, rfile):
    """(status, content type, body) for a request to /api/v1/firmware*. After an error the caller must close the
    connection, because the request may not have been read to its end."""
    try:
        status, out = _route(method, urlsplit(path).path.rstrip("/"), headers, rfile)
    except Problem as e:
        status, out = e.code, {"ok": False, "error": str(e)}
    return status, "application/json", json.dumps(out).encode()


def _route(method, path, headers, rfile):
    sub = path[len("/api/v1/firmware"):]
    if method == "GET" and sub == "":
        return 200, overview()
    if method != "POST" or sub not in ("/files", "/files/delete", "/update", "/check"):
        raise Problem("Not found", 404)
    if sub == "/check":
        cid = _json(headers, rfile).get("camera")
        if cid is None:
            if not running():
                refresh()
            return 200, overview()
        return 200, {**check(cid), **overview()}
    if sub == "/files":
        # A browser asks the Pi before a page of another web site may send this type, and the Pi doesn't allow it.
        if _get(headers, "Content-Type").split(";")[0].strip() != "application/octet-stream":
            raise Problem("Send the file as application/octet-stream", 415)
        n = _length(headers, MAX_FILE)
        data = rfile.read(n)
        if len(data) != n:
            raise Problem("The upload was cut off")
        return 200, {"ok": True, "file": add_file(data)}
    obj = _json(headers, rfile)
    if sub == "/files/delete":
        delete_file(str(obj.get("file")))
        return 200, {"ok": True}
    start_update(str(obj.get("file")), obj.get("cameras"))
    return 202, {"ok": True, "job": overview()["job"]}


def updating(cid):
    """The step this camera's update is at, or None."""
    c = _JOB.get("cameras", {}).get(cid) if running() and not making() else None
    return c["state"] if c and c["state"] not in ("waiting", "done", "failed", "skipped") else None


def _fetch_newer(board, again=False):
    """Fetches the newest finished firmware for a board type from GitHub if it is newer than all we have. A version is
    fetched once, so a deleted one stays deleted, except with again. False when GitHub could not be asked."""
    wrong = []

    def note(text):
        if not (text.startswith("GitHub /git/trees/") and "404" in text):      # a branch that is gone is no reason to doubt the rest
            wrong.append(text)
        log(text)
    with _SEARCH_LOCK:
        seen = _read("github.json", {})
        have = [f["version"] for f in files() if f["board"] == board] + (seen.get(board, []) if not again else []) \
            + [s["st"]["version"] for s in list(_STATE.values()) if (s.get("st") or {}).get("board") == board]
        got = fw_build.search(_plans().get(board) or {"board": board}, note, above=max(have, key=fw_build.number, default="0"))
        if got:
            seen[board] = list(dict.fromkeys(seen.get(board, []) + [got[0]]))
            try:
                if inspect(got[1])["board"] == board:
                    add_file(got[1])
            except Problem as e:
                log(f"{board} {got[0]} from GitHub can't be used: {e}")
            _write("github.json", seen)
        if got or not wrong:
            with _LOCK:
                v = _versions()
                v["checked"][board] = time.time()
                _write("versions.json", v)
        return bool(got or not wrong)


def look_for_new():
    """Looks for newer firmware for the connected cameras. Nothing is installed by this."""
    for board in sorted({(s.get("st") or {}).get("board", "") for s in list(_STATE.values())} & set(_plans())):
        _fetch_newer(board)


def check(cid):
    """"Check for updates" of one camera: asks it for its version, then GitHub for a newer one."""
    cam = cameras().get(cid) if isinstance(cid, str) else None
    if not cam:
        raise Problem("Camera not found", 404)
    offline = Problem("The camera is offline, so its version can't be checked now", 503)
    if cam["push"] and not camera_address.get(cid):
        raise offline if wireless_seen(cid) else Problem("This camera can only be updated by USB")
    if running():
        raise Problem("An update is running. Check again when it has finished", 409)
    refresh(cid)
    st = (_STATE.get(cid) or {}).get("st")
    if st is None and cam["push"] and not wireless_seen(cid):   # its pictures arrive, but nothing answers updates there
        raise Problem("This camera can only be updated by USB")
    if st is None:
        raise offline
    c = next(c for c in overview()["cameras"] if c["id"] == cid)
    if not c["can_update"]:
        raise Problem(c["note"])
    record(f"{cid}: somebody checks for updates, it runs {st['version']}")
    return {"github": _fetch_newer(st["board"], again=True)}


def _search_loop():
    time.sleep(min(120, SEARCH_EVERY))                 # until the cameras have answered
    while True:
        try:
            if not running():
                look_for_new()
        except Exception as e:
            log(f"search for new versions failed: {e!r}")
        time.sleep(SEARCH_EVERY)


def _loop():
    while True:
        try:
            if not running() or making():
                refresh()
        except Exception as e:
            log(f"check failed: {e!r}")
        time.sleep(CHECK_EVERY)


def start():
    """Starts the background check. Picks up an update that was running when the Pi or the service restarted."""
    DIR.mkdir(parents=True, exist_ok=True)
    import_bundled()
    _from_log()
    old = _read("job.json", {})
    _JOB.clear()
    _JOB.update(old)
    if running():
        waiting = [c for c, x in _JOB["cameras"].items() if x["state"] in ("restarting", "checking", "resuming")]
        if making():
            _step(next(iter(_JOB["cameras"])), "waiting")
            threading.Thread(target=_run, args=(list(_JOB["cameras"]), _JOB["file"]), daemon=True).start()
        elif waiting:
            threading.Thread(target=_run, args=(waiting, _JOB["file"], waiting[0]), daemon=True).start()
        else:
            for cid, c in _JOB["cameras"].items():
                if c["state"] not in ("done", "failed"):
                    if c["state"] in ("pausing", "sending"):
                        _note(cid, _JOB["file"]["version"], _JOB["file"]["board"], "", "failed", "The Pi restarted during the update")
                    c.update(state="failed", text="The Pi restarted during the update. The camera keeps its old version", percent=None)
            _JOB.update(state="failed", finished=time.time())
            _write("job.json", _JOB)
    threading.Thread(target=_loop, daemon=True).start()
    if SEARCH_EVERY > 0:
        threading.Thread(target=_search_loop, daemon=True).start()
