"""Refresh and restart of a camera from the page, and what is known about one that is offline.

Refresh: the recorder closes the camera's stream and opens it again, and looks for the camera at another address too.
Restart: the board itself starts again (POST /restart, firmware that says "can_restart" in GET /update).
Neither reaches a board without power or Wi-Fi. So an offline camera is asked whether it still answers, and the page says so.
"""
import http.client
import time

import camera_address
import fw_update

ASK_EVERY = 10             # seconds between two questions to an offline camera while the page is open
BACK_WITHIN = 90           # seconds a restart may take
ANSWERS = {}               # camera -> (does it answer?, when asked)
CAN = {}                   # camera -> can its firmware be restarted from here?
RESTART = {}               # camera -> {"at": when asked, "gone": have its pictures stopped since?}
FAILED = {}                # camera -> why the last restart didn't work


def probe(cid):
    """Asks the camera itself, at the addresses known. None when it doesn't answer."""
    cam = fw_update.cameras().get(cid)
    found = None
    if cam:
        for host in dict.fromkeys(h for h in (camera_address.get(cid), fw_update._HOSTS.get(cid), cam["host"]) if h):
            st = fw_update._is(cid, host, 2)
            if st:                             # {}: something answers there, but it is not known to be this camera
                found = {**st, "host": host}
                break
    ANSWERS[cid] = (found is not None, time.time())
    if found:
        CAN[cid] = found.get("can_restart") is True
    return found


def look(cid, online, age):
    """Called after every round of status questions."""
    now = time.time()
    r = RESTART.get(cid)
    if r:
        gone = age is None or age > 3
        r["gone"] |= gone
        if r["gone"] and not gone and now - r["at"] > 3:
            RESTART.pop(cid)
        elif now - r["at"] > (BACK_WITHIN if r["gone"] else 25):
            RESTART.pop(cid)
            up = None if r["gone"] else (probe(cid) or {}).get("uptime_s")       # the gap may have been too short to be seen
            if r["gone"] or up is None or up > now - r["at"] + 3:
                FAILED[cid] = "No pictures yet after the restart" if r["gone"] else "The camera did not restart"
    if online:
        ANSWERS.pop(cid, None)
    elif not r and not fw_update.updating(cid) and now - ANSWERS.get(cid, (0, 0))[1] > ASK_EVERY:
        probe(cid)


def state(cid):
    st = (fw_update._STATE.get(cid) or {}).get("st")
    can = st.get("can_restart") is True if st and "nonce" in st else CAN.get(cid, False)
    return {"answers": ANSWERS.get(cid, (None, 0))[0], "can_restart": can, "restarting": cid in RESTART, "restart_error": FAILED.get(cid)}


def refresh(cid, push, reconnect):
    """reconnect() tells the recorder. A camera that sends its pictures by itself opens its connection again by itself."""
    FAILED.pop(cid, None)
    there = probe(cid)
    if not push:
        if not there:                          # perhaps the router has given it another address
            camera_address.search_now(cid)
            fw_update._LAST_SCAN.pop(cid, None)
            if fw_update._scan(cid):
                there = probe(cid)
        reconnect()
    return there is not None


def restart(cid):
    if fw_update.updating(cid):
        raise fw_update.Problem("Its firmware is just being updated", 409)
    if cid in RESTART:
        raise fw_update.Problem("It is restarting already", 409)
    st = probe(cid)
    if not st:
        raise fw_update.Problem("The camera doesn't answer. It has no power or no Wi-Fi, so it can't be restarted from here", 409)
    if not CAN[cid]:
        raise fw_update.Problem("Its firmware can't be restarted from here yet", 409)
    try:
        code, obj = fw_update.ask(st["host"], "POST", "/restart", timeout=15)      # it answers one request at a time
    except (OSError, http.client.HTTPException):
        raise fw_update.Problem("The camera didn't take the request", 502)
    if code != 200:
        raise fw_update.Problem((obj or {}).get("error") or f"The camera answered {code}", 502)
    FAILED.pop(cid, None)
    RESTART[cid] = {"at": time.time(), "gone": False}
    fw_update.record(f"{cid}: restart asked for on the page")
