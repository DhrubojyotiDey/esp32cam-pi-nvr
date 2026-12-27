#!/usr/bin/env python3
"""The "Setup new camera asset" wizard: finds boards that run the starter, shows what they detected, lets the person
change it, and installs the matching camera firmware.

webapp.py passes every /api/v1/setup* request to handle(). The other half is firmware/camera_starter/starter.h. Installing,
progress and the update key are those of fw_update.py; the progress is the "job" in the answers here.

The firmware is normally one made for exactly this board: found on the Pi or in the GitHub repository, or built by the
Pi, see fw_build.py. The ready-made files that fit can be chosen too.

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

import fw_build
import fw_update as fw
from fw_update import Problem

HUB_PORT = int(os.environ.get("HUB_PORT", "8080"))
MB = 1 << 20
# What each camera firmware needs. Without the memory it does not start; a smaller flash can't hold it.
NEEDS = {"esp32cam-aithinker": {"family": "ESP32", "flash": 4 * MB, "psram": 2 * MB},
         "esp32s3cam-n16r8": {"family": "ESP32-S3", "flash": 16 * MB, "psram": 8 * MB}}
TRIED = {"AI-Thinker ESP32-CAM", "ESP32-S3 camera board"}         # wirings that ran on a real board
PIN_NAMES = {"pwdn": "PWDN (power down)", "reset": "RESET", "xclk": "XCLK (clock)", "sda": "SDA (SIOD)", "scl": "SCL (SIOC)",
             "vsync": "VSYNC", "href": "HREF", "pclk": "PCLK", **{f"d{i}": f"D{i} (Y{i + 2})" for i in range(8)}}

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
        _FOUND.clear()                                            # only what this search finds is listed
        with ThreadPoolExecutor(48) as ex:
            found = dict(x for x in ex.map(_probe, _hosts()) if x)
        _FOUND.update(found)
        fw.record(f"search: {len(found)} new board{'s' * (len(found) != 1)}")
        for cid, b in found.items():
            fw.record(f"{cid}: found at {b['host']}, {_about(b['hw'])}")


def _about(hw):
    cam, why = hw["camera"], hw.get("reset_reason")
    return (f"{hw['starter']}, {hw['chip']}, flash {hw['flash'] // MB} MB, PSRAM {round(hw['psram'] / MB)} MB, Wi-Fi {hw['rssi']} dBm, "
            f"camera {cam['sensor'] or 'none'}, wiring {_wiring(hw)[0] or 'none'}" + (f", problem: {cam['problem']}" if cam["problem"] else "")
            + (f", reason for its last restart: {why}{' (low voltage)' * (why == fw.LOW_VOLTAGE)}" if why is not None else ""))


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


def _wiring(hw):
    """(name, pins) of the wiring that was tested last; pins only when the person entered them."""
    n = hw["camera"]["layout"]
    if n is None:
        return None, None
    return (hw["layouts"][n], None) if n < len(hw["layouts"]) else (fw_build.OWN, hw["camera"].get("pins"))


def _made(hw):
    """The choice "made for this board": (plan, what will happen) or (None, why not)."""
    name, pins = _wiring(hw)
    try:
        if not hw["camera"]["ok"]:
            raise fw_build.Failed(hw["camera"]["problem"])
        p = fw_build.plan(hw, name, dict(zip(fw_build.PINS, pins)) if pins else None)
    except fw_build.Failed as e:
        return None, str(e)
    f = fw.finished(p)
    if f:
        return p, f"Version {f['version']} for this board is already on the Pi."
    if not fw_build.ready():
        return p, "The Pi looks for it in your GitHub repository. It can't build one, because its build tools are not installed."
    n = fw_build.minutes(p)
    return p, f"The Pi looks for a finished one in your GitHub repository first. If there is none, it builds it, which takes about {n} minute{'s' * (n > 1)}."


def describe(cid, b):
    """Everything the wizard shows for one board."""
    hw, cam = b["hw"], b["hw"]["camera"]
    same_chip = [f for f in fw.files() if f["board"] in NEEDS and NEEDS[f["board"]]["family"] == hw["family"]]
    fits = [f for f in same_chip if not _misfit(hw, f)]
    problem = ""
    p, note = _made(hw)
    choices = [{"value": f["id"], "label": f"{f['version']} ({f['board']})", "note": "Ready-made for all boards of this kind."} for f in fits]
    if p and (fw_build.ready() or fw.finished(p) or fw_build.REPO and not fits):
        choices.insert(0, {"value": "build", "label": "Made for this board", "note": note})
    if not choices and cam["ok"] and not p:
        problem = note
    elif not choices and cam["ok"]:
        problem = (f"The {hw['family']} camera firmware {_misfit(hw, same_chip[0])}" if same_chip
                   else f"There is no camera firmware for the {hw['family']} on the Pi yet")
    elif not cam["ok"]:
        problem = cam["problem"]
    known = fw_build.wirings(hw["family"]) if hw["family"] in fw_build.KINDS else {}
    now, own = _wiring(hw)
    pins = dict(zip(fw_build.PINS, own)) if own else known.get(now) or next(iter(known.values()), {})
    wirings = [{"value": i, "label": n, "tried": n in TRIED} for i, n in enumerate(hw["layouts"])]
    if hw.get("own_pins"):                                        # starters before starter-3 can't test them
        wirings.append({"value": "custom", "label": "Enter the pins myself"})
    return {
        "id": cid, "address": b["host"], "known": cid in fw.cameras(), "starter": hw["starter"],
        "facts": [{"label": "Chip", "value": f"{hw['chip']}, {hw['cores']} cores, {hw['mhz']} MHz"},
                  {"label": "Flash", "value": f"{hw['flash'] // MB} MB"},
                  {"label": "Extra memory (PSRAM)", "value": f"{round(hw['psram'] / MB)} MB" if hw["psram"] else "none found"},
                  {"label": "Wi-Fi signal", "value": f"{hw['rssi']} dBm"},
                  {"label": "Camera module", "value": cam["sensor"] or "not found"},
                  *([{"label": "Power", "value": "the voltage dropped too low, use a 5 V, 2 A supply"}] if hw.get("reset_reason") == fw.LOW_VOLTAGE else [])],
        "camera": {"ok": cam["ok"], "sensor": cam["sensor"], "makes_jpeg": cam["makes_jpeg"], "problem": cam["problem"],
                   "picture": f"/api/v1/setup/{cid}/snap.jpg?t={int(b['seen'] * 1000)}" if cam["ok"] else None},
        "wiring": {"value": "custom" if now == fw_build.OWN else cam["layout"], "choices": wirings,
                   "pins": [{"name": k, "label": PIN_NAMES[k], "value": pins[k]} for k in fw_build.PINS if k in pins]},
        "firmware": {"value": choices[0]["value"] if choices else None, "choices": choices},
        "ready": not problem, "problem": problem}


def overview():
    o = fw.overview()
    return {"job": o["job"], "boards": [describe(c, b) for c, b in sorted(_FOUND.items())]}


def _refuse_while_busy():
    if fw.running():
        raise Problem("An update is running. Wait until it has finished", 409)


def _query(b, layout, pins):
    """The wiring as the starter wants it: a number from its list, or 16 pins."""
    hw = b["hw"]
    if layout == "custom" and hw.get("own_pins"):
        try:
            ok = fw_build.check_pins(hw, pins)
        except fw_build.Failed as e:
            raise Problem(str(e))
        return "pins=" + ",".join(str(ok[k]) for k in fw_build.PINS)
    if isinstance(layout, bool) or not isinstance(layout, int) or not 0 <= layout < len(hw["layouts"]):
        raise Problem("Choose a wiring from the list")
    return f"layout={layout}"


def _is_set(hw, query):
    """Has the board delivered a picture with this wiring?"""
    cam = hw["camera"]
    if not cam["ok"]:
        return False
    return query in (f"layout={cam['layout']}", "pins=" + ",".join(str(x) for x in cam.get("pins") or []))


def test_wiring(cid, layout, pins=None):
    """Asks the board to take a picture with this wiring."""
    _refuse_while_busy()
    b = _board(cid)
    query = _query(b, layout, pins)
    with _LOCK:
        hw = _ask(b["host"], "POST", f"/camera?{query}", timeout=60)
        if hw.get("id") != cid:
            raise Problem("Another board answers at this address now. Look again", 409)
        b.update(hw=hw, seen=time.time())
    fw.record(f"{cid}: wiring test {query}: {'picture received' if hw['camera']['ok'] else hw['camera']['problem']}")
    return describe(cid, b)


def install(cid, obj):
    _refuse_while_busy()
    b = _board(cid)
    layout, name, settings = obj.get("wiring"), str(obj.get("name") or "").strip()[:40], obj.get("settings") or {}
    if not isinstance(settings, dict):
        raise Problem("Bad settings")
    make = obj.get("firmware") == "build"
    f = next((f for f in fw.files() if f["id"] == obj.get("firmware")), None)
    if not f and not make:
        raise Problem("Choose a firmware from the list")
    query = _query(b, layout, obj.get("pins"))
    if layout == "custom" and not make:
        raise Problem("The ready-made firmware does not know your pins. Choose \"Made for this board\"")
    with _LOCK:
        hw = _ask(b["host"])                                      # the board may have restarted since the page was opened
        if hw.get("id") != cid:
            raise Problem("Another board answers at this address now. Look again", 409)
        b.update(hw=hw)
    why = None if make else _misfit(hw, f)
    if why:
        raise Problem(f"{f['version']} {why}")
    if not _is_set(hw, query):
        d = test_wiring(cid, layout, obj.get("pins"))
        if not d["camera"]["ok"]:
            raise Problem(f"{'Your pins' if layout == 'custom' else hw['layouts'][layout]}: {d['camera']['problem']}")
    if make:
        f, why = _made(b["hw"])
        if not f:
            raise Problem(why)
        f = {"id": f}
    with _LOCK:
        _ask(b["host"], path=f"/pair?port={HUB_PORT}")
        fw.record(f"{cid}: paired with this Pi, {_about(b['hw'])}")
        _ask(b["host"], "POST", f"/choose?{query}")
    fw.log(f"{cid}: setup with {'firmware made for it' if make else f['version']}, {query}, {hw['starter']}")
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
            return _json(200, test_wiring(parts[0], obj.get("wiring"), obj.get("pins")))
        if len(parts) == 2 and parts[1] == "install":
            install(parts[0], obj)
            return _json(202, overview())
        raise Problem("Not found", 404)
    except Problem as e:
        if method == "POST":
            fw.record(f"setup page: {path}: {e}")
        return _json(e.code, {"ok": False, "error": str(e)})


def _json(status, obj):
    return status, "application/json", json.dumps(obj).encode()


fw.ON_SETUP.append(_installed)
