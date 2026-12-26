#!/usr/bin/env python3
"""The "Setup new camera asset" wizard: finds boards that run the starter, shows what they detected, lets the person
change it, and installs the matching camera firmware.

webapp.py passes every /api/v1/setup* request to handle(). The other half is firmware/camera_starter/starter.h. Installing,
progress and the update key are those of fw_update.py; the progress is the "job" in the answers here.

No password here: a new board takes its first firmware from anybody in the home network anyway, and the files on the Pi
came with the web app or were added with the password.

A wrong choice can't do harm: firmware is only offered when chip, flash and memory fit, a wiring is only accepted
after the camera has delivered a picture with it, and if the firmware still gets no picture the starter comes back.
"""
import http.client
import json
import os
import socket
import threading
import time
import ipaddress
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import fw_update as fw
from fw_update import Problem

HUB_PORT = int(os.environ.get("HUB_PORT", "8080"))
MB = 1 << 20
# What each camera firmware needs. Without the memory it does not start; a smaller flash can't hold it.
NEEDS = {"esp32cam-aithinker": {"family": "ESP32", "flash": 4 * MB, "psram": 2 * MB},
         "esp32s3cam-n16r8": {"family": "ESP32-S3", "flash": 16 * MB, "psram": 8 * MB}}
TRIED = {"AI-Thinker ESP32-CAM", "ESP32-S3 camera board"}         # wirings that ran on a real board

_FOUND = {}                                                       # id -> {"host", "hw", "seen"}
_LOCK = threading.Lock()                                          # one conversation with the boards at a time


def _hosts():
    if os.environ.get("SETUP_HOSTS"):
        return os.environ["SETUP_HOSTS"].split(",")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return [str(h) for h in ipaddress.ip_network(s.getsockname()[0] + "/24", strict=False).hosts()]
    except OSError:
        return []
    finally:
        s.close()


def _ask(host, method="GET", path="/hardware", timeout=5):
    try:
        status, obj = fw.ask(host, method, path, timeout=timeout)
    except (OSError, http.client.HTTPException):
        raise Problem("The board does not answer. Check its power and look again", 502)
    if status != 200 or not obj:
        raise Problem((obj or {}).get("error") or f"The board answered {status}", 502)
    return obj


def _probe(host):
    try:
        status, obj = fw.ask(host, path="/info", timeout=1.5)
        if status == 200 and obj and obj.get("type") == "esp32-starter" and fw.ID_RE.fullmatch(str(obj.get("id"))):
            hw = _ask(host)
            if hw.get("id") == obj["id"]:
                return obj["id"], {"host": host, "hw": hw, "seen": time.time()}
    except (OSError, http.client.HTTPException, Problem):
        pass
    return None


def scan():
    with _LOCK:
        with ThreadPoolExecutor(48) as ex:
            found = dict(x for x in ex.map(_probe, _hosts()) if x)
        _FOUND.clear()
        _FOUND.update(found)


def _board(cid):
    b = _FOUND.get(cid)
    if not b:
        raise Problem("This board is not there any more. Look again", 404)
    return b


def _misfit(hw, f):
    """Why this firmware file can't run on the board, or None."""
    need = NEEDS.get(f["board"])
    if not need or need["family"] != hw["family"] or f["chip"] != hw["family"]:
        return "is for another chip"
    if hw["flash"] < need["flash"]:
        return f"needs {need['flash'] // MB} MB flash, this board has {hw['flash'] // MB} MB"
    if f["size"] > hw["max_size"]:
        return "does not fit, because the starter was uploaded with other settings. Upload it again with the settings from its guide"
    if hw["psram"] < need["psram"] * 0.9:                         # the chip reports a little less than the full size
        return f"needs {need['psram'] // MB} MB extra memory (PSRAM), this board has {round(hw['psram'] / MB)} MB"
    return None


def describe(cid, b):
    """Everything the wizard shows for one board."""
    hw, cam = b["hw"], b["hw"]["camera"]
    same_chip = [f for f in fw.files() if f["board"] in NEEDS and NEEDS[f["board"]]["family"] == hw["family"]]
    fits = [f for f in same_chip if not _misfit(hw, f)]
    problem = ""
    if not fits:
        problem = (f"The {hw['family']} camera firmware {_misfit(hw, same_chip[0])}" if same_chip
                   else f"There is no camera firmware for the {hw['family']} on the Pi yet")
    elif not cam["ok"]:
        problem = cam["problem"]
    return {
        "id": cid, "address": b["host"], "known": cid in fw.cameras(), "starter": hw["starter"],
        "facts": [{"label": "Chip", "value": f"{hw['chip']}, {hw['cores']} cores, {hw['mhz']} MHz"},
                  {"label": "Flash", "value": f"{hw['flash'] // MB} MB"},
                  {"label": "Extra memory (PSRAM)", "value": f"{round(hw['psram'] / MB)} MB" if hw["psram"] else "none found"},
                  {"label": "Wi-Fi signal", "value": f"{hw['rssi']} dBm"},
                  {"label": "Camera module", "value": cam["sensor"] or "not found"}],
        "camera": {"ok": cam["ok"], "sensor": cam["sensor"], "makes_jpeg": cam["makes_jpeg"], "problem": cam["problem"],
                   "picture": f"/api/v1/setup/{cid}/snap.jpg?t={int(b['seen'] * 1000)}" if cam["ok"] else None},
        "wiring": {"value": cam["layout"],
                   "choices": [{"value": i, "label": n, "tried": n in TRIED} for i, n in enumerate(hw["layouts"])]},
        "firmware": {"value": fits[0]["id"] if fits else None,
                     "choices": [{"value": f["id"], "label": f"{f['version']} ({f['board']})"} for f in fits]},
        "ready": not problem, "problem": problem}


def overview():
    o = fw.overview()
    return {"password_set": o["password_set"], "job": o["job"], "boards": [describe(c, b) for c, b in sorted(_FOUND.items())]}


def _refuse_while_busy():
    if fw.running():
        raise Problem("An update is running. Wait until it has finished", 409)


def test_wiring(cid, layout):
    """Asks the board to take a picture with this wiring."""
    _refuse_while_busy()
    b = _board(cid)
    if isinstance(layout, bool) or not isinstance(layout, int) or not 0 <= layout < len(b["hw"]["layouts"]):
        raise Problem("Choose a wiring from the list")
    with _LOCK:
        hw = _ask(b["host"], "POST", f"/camera?layout={layout}", timeout=60)
        if hw.get("id") != cid:
            raise Problem("Another board answers at this address now. Look again", 409)
        b.update(hw=hw, seen=time.time())
    return describe(cid, b)


def install(cid, obj):
    _refuse_while_busy()
    b = _board(cid)
    layout, name, settings = obj.get("wiring"), str(obj.get("name") or "").strip()[:40], obj.get("settings") or {}
    if not isinstance(settings, dict):
        raise Problem("Bad settings")
    f = next((f for f in fw.files() if f["id"] == obj.get("firmware")), None)
    if not f:
        raise Problem("Choose a firmware from the list")
    with _LOCK:
        hw = _ask(b["host"])                                      # the board may have restarted since the page was opened
        if hw.get("id") != cid:
            raise Problem("Another board answers at this address now. Look again", 409)
        b.update(hw=hw)
    why = _misfit(hw, f)
    if why:
        raise Problem(f"{f['version']} {why}")
    if not hw["camera"]["ok"] or hw["camera"]["layout"] != layout:
        d = test_wiring(cid, layout)
        if not d["camera"]["ok"]:
            raise Problem(f"{hw['layouts'][layout]}: {d['camera']['problem']}")
    with _LOCK:
        _ask(b["host"], path=f"/pair?port={HUB_PORT}")
        _ask(b["host"], "POST", f"/choose?layout={layout}")
    fw._HOSTS[cid] = b["host"]
    fw.start_setup(f["id"], cid, {"name": name or cid, "push": False, "host": b["host"]}, {"name": name, "settings": settings})


def _installed(cid, choices):
    _FOUND.pop(cid, None)


def handle(method, path, headers, rfile):
    """(status, content type, body), like fw_update.handle()."""
    try:
        parts = urlsplit(path).path.rstrip("/")[len("/api/v1/setup"):].strip("/").split("/")
        if method == "GET" and parts == [""]:
            return _json(200, overview())
        if method == "GET" and len(parts) == 2 and parts[1] == "snap.jpg":
            b = _board(parts[0])
            c = http.client.HTTPConnection(b["host"], fw.BOARD_PORT, timeout=8)
            try:
                c.request("GET", "/snap")
                r = c.getresponse()
                if r.status != 200:
                    raise Problem("No picture", 404)
                return 200, "image/jpeg", r.read(2 * MB)
            except (OSError, http.client.HTTPException):
                raise Problem("The board does not answer", 502)
            finally:
                c.close()
        if method != "POST":
            raise Problem("Not found", 404)
        obj = fw._json(headers, rfile)
        if parts == ["scan"]:
            _refuse_while_busy()
            scan()
            return _json(200, overview())
        if len(parts) == 2 and parts[1] == "test":
            return _json(200, test_wiring(parts[0], obj.get("wiring")))
        if len(parts) == 2 and parts[1] == "install":
            install(parts[0], obj)
            return _json(202, overview())
        raise Problem("Not found", 404)
    except Problem as e:
        return _json(e.code, {"ok": False, "error": str(e)})


def _json(status, obj):
    return status, "application/json", json.dumps(obj).encode()


fw.ON_SETUP.append(_installed)
