"""The cameras report to the Pi, and take its orders with the answer (firmware from motion-16 and s3-2.7 on).

A camera knocks by itself every few seconds: POST /api/v2/checkin. So the Pi learns its address at once after a change, and an order
waits for a camera that can't be called right now. A camera without power or Wi-Fi can't knock either.

Orders: "reconnect" (close the streams, join the Wi-Fi again, report), "restart", "use" (change to a saved network), "auto" (choose
the network by itself). Each has a number that always grows, also after a restart of the Pi. The camera carries out a number once and
names the last one it did ("did"), with a reason in "err" when that wasn't possible.
"""
import threading
import time

import camera_address
import fw_update

FRESH = 30                 # seconds after which a camera no longer counts as reporting
KEEP = 180                 # seconds an order is kept
ASK_AGAIN = 10             # seconds between two looks at who is at an unknown address
SEEN = {}                  # camera -> its last report
ORDERS = {}                # camera -> {"n", "cmd", "ssid", "at", "given", "done", "err"}
_ASKED = {}                # (camera, address) -> when asked who is there
_LOCK = threading.Lock()
_last = [0]


def _known(cid, ip):
    return ip in (fw_update._HOSTS.get(cid), camera_address.get(cid))


def _who(cid, ip):
    """A report from a new address: anybody could say so. The camera itself has to answer there before it gets orders."""
    if fw_update._is(cid, ip, 4):
        fw_update._HOSTS[cid] = ip
        camera_address.put(cid, ip)
        fw_update.record(f"{cid}: reports from a new address, {ip}")


def _num(v, lo, hi):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi else None


def report(cid, ip, obj, picture_age):
    """One report of a camera. Returns the answer for it."""
    now, known, ask = time.monotonic(), _known(cid, ip), False
    answer = {"ok": True, "picture_age_s": None if picture_age is None else round(picture_age, 1)}
    with _LOCK:
        if not known:
            ask = now - _ASKED.get((cid, ip), -ASK_AGAIN) >= ASK_AGAIN
            if ask:
                _ASKED[cid, ip] = now
        else:
            up = _num(obj.get("up_s"), 0, 1 << 32)
            SEEN[cid] = {"at": now, "up_s": up, "fw": str(obj.get("fw") or "")[:32], "rssi": _num(obj.get("rssi"), -120, -1),
                         "why": str(obj.get("why") or "")[:60], "streams": _num(obj.get("streams"), 0, 9)}
            o = ORDERS.get(cid)
            if o and not o["done"]:
                if obj.get("did") == o["n"] or (o["given"] and up is not None and up < now - o["given"]):
                    o["done"] = now                # carried out, or the camera has started again since
                    o["err"] = str(obj.get("err") or "")[:120] if obj.get("did") == o["n"] else ""
                elif now - o["at"] > KEEP:
                    ORDERS.pop(cid)
                else:
                    o["given"] = o["given"] or now
                    answer["do"] = {"n": o["n"], "cmd": o["cmd"], **({"ssid": o["ssid"]} if o["ssid"] else {})}
    if ask:
        threading.Thread(target=_who, args=(cid, ip), daemon=True).start()
    return answer


def age(cid):
    """Seconds since the camera's last report, None when it has never reported."""
    s = SEEN.get(cid)
    return None if s is None else time.monotonic() - s["at"]


def listens(cid):
    a = age(cid)
    return a is not None and a < FRESH


def order(cid, cmd, ssid=None):
    """Leaves an order for the camera's next report. A new one replaces one that is still waiting."""
    with _LOCK:
        _last[0] = n = max(int(time.time()), _last[0] + 1)
        ORDERS[cid] = {"n": n, "cmd": cmd, "ssid": ssid, "at": time.monotonic(), "given": 0.0, "done": 0.0, "err": ""}
    return n


def done(cid, n):
    """Has the camera dealt with this order? None while it hasn't, otherwise "" or why it couldn't."""
    o = ORDERS.get(cid)
    return o["err"] if o and o["n"] == n and o["done"] else None


def cancel(cid, n):
    """Takes an order back that the camera hasn't been given yet."""
    with _LOCK:
        o = ORDERS.get(cid)
        if o and o["n"] == n and not o["given"]:
            ORDERS.pop(cid)
