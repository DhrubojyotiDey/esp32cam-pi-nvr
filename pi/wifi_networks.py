"""Signal strength and saved Wi-Fi networks of the cameras, for the web app.

The networks and their passwords are kept by the camera itself (firmware/common/wifi_networks.h, from motion-13 and s3-2.0).
The Pi passes a password on once and forgets it: it is not stored, not logged and can't be read back from the camera.
Cameras are asked rarely, and only while somebody looks at the page. During a move the Pi looks for the camera all the
time, because a camera keeps a new network only after the Pi has reached it there.
"""
import http.client
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

import camera_address
import checkin
import fw_update as fw

EVERY, EVERY_OPEN, EVERY_MOVE = 30, 10, 2          # seconds between questions: page open, Wi-Fi window open, camera moving
MOVE_MOST = 240                                    # joining, the camera's own 120 s trial and the way back
SEARCH_AFTER, SEARCH_EVERY = 20, 40                # a camera may get a new address with its new network
STALE = 100                                        # an older signal strength is not shown
FIRST_VERSION = {"s3": "s3-2.0", "maixlink": "maixlink-5", "motion": "motion-13"}

_LOCK = threading.Lock()
_CAMS = {}                                         # cid -> what is known, see _new()
_ALL = {}                                          # the last change of all cameras, see move_all()
_WAKE = threading.Event()
PAGE_OPEN = [lambda: False]                        # set by the web app


def _new():
    return {"asked": 0.0, "seen": 0.0, "data": None, "rssi": None, "version": "", "old": False, "problem": "", "watched": 0.0, "move": None,
            "busy": threading.Lock()}


def _cam(cid):
    with _LOCK:
        return _CAMS.setdefault(cid, _new())


def _needs(version):
    return FIRST_VERSION[next((k for k in FIRST_VERSION if version.startswith(k)), "motion")]


def able(cid, cam):
    """Can this camera be asked at all? The MaixDuino sends its pictures by itself, and only newer firmware of it takes questions."""
    return not cam["push"] or fw.wireless_seen(cid)


# ------------------------------------------------------------------ asking a camera
def _hosts(cid, cam):
    last = () if cam["push"] else (cam["host"], cid + ".local")        # looking up an unknown name takes 5 s
    return list(dict.fromkeys(h for h in (fw._HOSTS.get(cid), camera_address.get(cid), *last) if h))


def _ask_one(cid, host):
    """What the camera at `host` says about its Wi-Fi, None when it is another device or does not answer."""
    try:
        status, obj = fw.ask(host, path="/wifi", timeout=3)
        if status == 200 and obj and "saved" in obj:
            return {"data": obj, "rssi": obj.get("rssi") or None, "old": False, "problem": ""} if obj.get("id") == cid else None
        info = fw.ask(host, path="/info", timeout=3)[1] or {}
        if info.get("id") != cid:
            return None
        out = {"data": None, "rssi": None, "version": str(info.get("fw", "")), "old": status != 403, "problem": ""}
        if status == 403:
            out["problem"] = "This camera is paired with another Pi"
        rssi = (fw.ask(host, path="/status", timeout=3)[1] or {}).get("rssi")
        if isinstance(rssi, int) and -120 < rssi < 0:
            out["rssi"] = rssi
        return out
    except (OSError, http.client.HTTPException):
        return None


def poll(cid, cam):
    """Asks one camera, at the addresses where it may be."""
    c = _cam(cid)
    if not c["busy"].acquire(blocking=False):
        return
    try:
        got, m = None, c["move"]                   # before asking: an answer from before a move says nothing about it
        for host in _hosts(cid, cam):
            got = _ask_one(cid, host)
            if got:
                fw._HOSTS[cid] = host
                camera_address.put(cid, host)
                break
        now = time.time()
        c["asked"] = now
        if got:
            c.update(got, seen=now)
        if m and not m["end"]:
            _follow(cid, c, m, got, now)
    finally:
        c["busy"].release()


def _follow(cid, c, m, got, now):
    """One look at a camera that is changing its network."""
    said = ((got or {}).get("data") or {}).get("move") or {}
    if said.get("state") in ("ok", "failed"):
        m.update(end=now, ok=said["state"] == "ok", why=said.get("why", "failed"))
        fw.record(f"{cid}: " + ("changed its Wi-Fi network" if m["ok"] else f"stayed on its old Wi-Fi network ({m['why']})")
                  + f", {now - m['begin']:.0f} s, signal {c['rssi']} dBm")
    elif now - m["begin"] > MOVE_MOST:
        m.update(end=now, ok=False, why="lost")
        fw.record(f"{cid}: has not come back after a change of its Wi-Fi network")
    elif not got and now - m["begin"] > SEARCH_AFTER and now - m["searched"] > SEARCH_EVERY:
        m["searched"] = now
        fw._LAST_SCAN.pop(cid, None)
        fw._scan(cid)


# ------------------------------------------------------------------ for the page
def signal(cid):
    """Signal strength in dBm for the camera list, None when unknown."""
    c = _cam(cid)
    return c["rssi"] if time.time() - c["seen"] < STALE else checkin.SEEN[cid]["rssi"] if checkin.listens(cid) else None


def view(cid, cam):
    """Everything the Wi-Fi window shows. There is never a password in it."""
    c, now = _cam(cid), time.time()
    first = now - c["watched"] > 15
    c["watched"] = now
    if first:
        _WAKE.set()
    d, m = c["data"] or {}, c["move"]
    out = {"push": cam["push"], "loading": not c["asked"], "reached": now - c["seen"] < STALE and c["seen"] >= c["asked"] - 1,
           "rssi": signal(cid), "problem": c["problem"], "needs": "", "move": None}
    if c["old"]:
        out["needs"] = _needs(c["version"])
        out["version"] = c["version"]
    for k in ("network", "channel", "auto", "fixed", "max", "saved", "found", "scanning", "scan_age_s"):
        if k in d:
            out[k] = d[k]
    if m:
        out["move"] = {"to": m["to"], "state": "running" if not m["end"] else "ok" if m["ok"] else "failed", "why": m["why"],
                       "seconds": round((m["end"] or now) - m["begin"]), "ago": round(now - m["end"]) if m["end"] else 0}
    if _ALL:
        out["all"] = {"to": _ALL["to"], "running": not _ALL["end"], "ago": round(now - _ALL["end"]) if _ALL["end"] else 0,
                      "cameras": [dict(x) for x in _ALL["cameras"]]}
    return out


def _text(value, least, most, problem):
    if not isinstance(value, str) or not least <= len(value.encode()) <= most or any(ord(x) < 32 or ord(x) == 127 for x in value):
        raise fw.Problem(problem)
    return value


def _send(cid, cam, form):
    """Gives a camera one instruction. Raises Problem with a text for the person."""
    if not able(cid, cam):
        raise fw.Problem("This camera's Wi-Fi can only be changed over USB")
    if fw.running():
        raise fw.Problem("Wait until the firmware update has finished", 409)
    c = _cam(cid)
    if c["move"] and not c["move"]["end"]:
        raise fw.Problem("The camera is changing its network. Wait until it has finished", 409)
    if time.time() - c["seen"] > 5:                # its address may have changed since
        poll(cid, cam)
    if c["old"]:
        raise fw.Problem(f"This camera needs firmware {_needs(c['version'])} or newer for this", 409)
    host = fw._HOSTS.get(cid)
    knocks = form["do"] in ("use", "auto") and not cam["push"] and checkin.listens(cid)     # then it can take the order with its next report
    if not knocks and (not host or not c["data"] or time.time() - c["seen"] > EVERY + 5):
        raise fw.Problem("The camera does not answer right now", 502)
    try:
        status, obj = fw.ask(host, "POST", "/wifi", urlencode(form).encode(), {"Content-Type": "application/x-www-form-urlencoded"}, 6)
    except (OSError, http.client.HTTPException):
        if not knocks:
            raise fw.Problem("The camera did not answer. Try again", 502) from None
        checkin.order(cid, form["do"], form.get("ssid"))
        status, obj = 200, {}
    if status != 200:
        raise fw.Problem((obj or {}).get("error") or f"The camera answered {status}", 409)
    if form["do"] == "use" or form.get("use"):
        c["move"] = {"to": form["ssid"], "begin": time.time(), "end": 0.0, "ok": False, "why": "", "searched": 0.0}
    fw.record(f"{cid}: Wi-Fi: " + {"add": "network saved" + (" and asked to change to it" if form.get("use") else ""), "use": "asked to change to a saved network",
                                   "auto": "chooses its network by itself", "forget": "network deleted", "scan": "looks for networks"}[form["do"]])


def command(cid, cams, obj):
    """An instruction from the page. Returns {other camera: problem or ""} for a network that is saved on more than one."""
    do = obj.get("do")
    if do not in ("add", "use", "auto", "forget", "scan"):
        raise fw.Problem("Unknown request")
    if do in ("use", "auto") and obj.get("all") is True:
        return use_everywhere(cid, cams, do, obj)
    form, others = {"do": do}, {}
    if do in ("add", "use", "forget"):
        form["ssid"] = _text(obj.get("ssid"), 1, 32, "The name of a network has 1 to 32 characters")
    if do == "add":
        form["pass"] = _text(obj.get("password", ""), 0, 63, "A Wi-Fi password has 8 to 63 characters")
        if 0 < len(form["pass"].encode()) < 8:
            raise fw.Problem("A Wi-Fi password has 8 to 63 characters")
        more = obj.get("cameras") or []
        if not isinstance(more, list) or any(x not in cams for x in more if isinstance(x, str)) or not all(isinstance(x, str) for x in more):
            raise fw.Problem("Unknown camera")
        for other in dict.fromkeys(x for x in more if x != cid):   # before the move, while everything is still in reach
            try:
                _send(other, cams[other], dict(form))
                others[other] = ""
            except fw.Problem as e:
                others[other] = str(e)
        if obj.get("use") is True:
            form["use"] = "1"
    _send(cid, cams[cid], form)
    if do == "scan":                               # the answer is ready in a few seconds
        _cam(cid)["asked"] = time.time() - EVERY_OPEN + 4
    elif not form.get("use") and do != "use":
        poll(cid, cams[cid])
    _WAKE.set()
    return others


# ------------------------------------------------------------------ all cameras at once
def use_everywhere(cid, cams, do, obj):
    """Every camera changes to one saved network, or chooses by itself again. The camera whose window is open comes first."""
    if _ALL and not _ALL["end"]:
        raise fw.Problem("The cameras are changing their network. Wait until they have finished", 409)
    which = [x for x in dict.fromkeys([cid, *cams]) if able(x, cams[x])]
    if do == "auto":
        others = {}
        for x in which:
            try:
                _send(x, cams[x], {"do": "auto"})
                poll(x, cams[x])
                others[x] = ""
            except fw.Problem as e:
                others[x] = str(e)
        return others
    ssid = _text(obj.get("ssid"), 1, 32, "The name of a network has 1 to 32 characters")
    if fw.running():
        raise fw.Problem("Wait until the firmware update has finished", 409)
    _ALL.clear()
    _ALL.update(to=ssid, end=0.0, cameras=[{"id": x, "state": "waiting", "why": ""} for x in which])
    fw.record(f"all cameras: asked to change to a saved network, {len(which)} of them")
    threading.Thread(target=_move_all, args=(cams, ssid, _ALL["cameras"]), daemon=True).start()
    return {}


def _reached(cid, cam):
    """Is the camera there right now? Two tries, because it answers one request at a time."""
    for _ in range(2):
        poll(cid, cam)
        if time.time() - _cam(cid)["seen"] < 5:
            return True
        time.sleep(1)
    return False


def _move_all(cams, ssid, steps):
    """One camera after the other, and no further than the first one that doesn't get there."""
    try:
        with ThreadPoolExecutor(4) as ex:
            reached = list(ex.map(lambda s: _reached(s["id"], cams[s["id"]]), steps))
        for s, there in zip(steps, reached):       # all are looked at before the first one moves
            c = _cam(s["id"])
            saved = {n.get("ssid") for n in (c["data"] or {}).get("saved", [])}
            if c["old"] or not there or not c["data"]:
                s.update(state="skipped", why="old" if c["old"] else "away")
            elif c["data"].get("network") == ssid and not c["data"].get("auto"):
                s["state"] = "ok"
            elif ssid not in saved:
                s.update(state="skipped", why="unsaved")
        for s in steps:
            if s["state"] != "waiting":
                continue
            s["state"] = "running"
            try:
                _send(s["id"], cams[s["id"]], {"do": "use", "ssid": ssid})
            except fw.Problem as e:
                s.update(state="failed", why=str(e))
                break
            m = _cam(s["id"])["move"]
            while not m["end"]:                    # _follow() ends it after MOVE_MOST at the latest
                time.sleep(0.5)
            s.update(state="ok" if m["ok"] else "failed", why=m["why"] if not m["ok"] else "")
            if not m["ok"]:
                break
    except Exception as e:
        fw.log("change of all cameras:", e)
    for s in steps:
        if s["state"] in ("waiting", "running"):
            s.update(state="skipped", why="stopped")
    _ALL["end"] = time.time()
    fw.record("all cameras: " + ", ".join(f"{s['id']} {s['state']}" for s in steps))


# ------------------------------------------------------------------ in the background
def _due(cid, now, page):
    c = _cam(cid)
    if c["move"] and not c["move"]["end"]:
        return now - c["asked"] >= EVERY_MOVE
    if now - c["watched"] < 15:
        return now - c["asked"] >= EVERY_OPEN or bool(c["data"] and c["data"].get("scanning") and now - c["asked"] >= 3)
    return page and now - c["asked"] >= EVERY


def _loop():
    pool = ThreadPoolExecutor(4)
    while True:
        try:
            now, page = time.time(), PAGE_OPEN[0]()
            for cid, cam in fw.cameras().items():
                if able(cid, cam) and not fw.updating(cid) and _due(cid, now, page) and not _cam(cid)["busy"].locked():
                    pool.submit(poll, cid, cam)
        except Exception as e:
            fw.log("Wi-Fi loop:", e)
        _WAKE.wait(1)
        _WAKE.clear()


def start():
    threading.Thread(target=_loop, daemon=True).start()
