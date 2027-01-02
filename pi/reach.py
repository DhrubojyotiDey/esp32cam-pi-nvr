"""Connecting a camera again and restarting it from the page, and what is known about one that is offline.

Restart connection: one thing after the other until there are pictures again, and the page shows each step: look for the camera,
open its stream again, have it join the Wi-Fi again (checkin.py), restart it. One that doesn't answer is waited for.
Restart: the board itself starts again (POST /restart, firmware that says "can_restart" in GET /update).
Neither reaches a board without power or Wi-Fi. So an offline camera is asked whether it still answers, and the page says so.
"""
import http.client
import threading
import time

import camera_address
import checkin
import fw_update

ASK_EVERY = 10             # seconds between two questions to an offline camera while the page is open
BACK_WITHIN = 90           # seconds a restart may take
ANSWERS = {}               # camera -> (does it answer?, when asked)
CAN = {}                   # camera -> can its firmware be restarted from here?
RESTART = {}               # camera -> {"at": when asked, "gone": have its pictures stopped since?}
FAILED = {}                # camera -> why the last restart didn't work
CONNECT = {}               # camera -> the last "Restart connection", see connect()
WAIT = {"away": 180, "stream": 15, "wifi": 45, "restart": BACK_WITHIN}      # seconds each step may take
SEARCH_EVERY = 40          # seconds between searches of the network for a camera that is waited for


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
    job, age, answers = CONNECT.get(cid), checkin.age(cid), ANSWERS.get(cid, (None, 0))[0]
    return {"answers": True if answers is False and checkin.listens(cid) else answers, "can_restart": can, "restarting": cid in RESTART,
            "restart_error": FAILED.get(cid), "report_age_s": None if age is None else round(age),
            "connect": job and {"state": job["state"], "steps": list(job["steps"]), "why": job["why"],
                                "ago": round(time.time() - job["end"]) if job["end"] else 0}}


# ------------------------------------------------------------------ Restart connection
class _Stop(Exception):
    """Ends the attempt: "" when there are pictures again, otherwise why not."""


def connect(cid, push, reconnect, age):
    """Starts an attempt in the background. reconnect() has the recorder open the stream again, age() is the age of the last picture."""
    if fw_update.updating(cid):
        raise fw_update.Problem("Its firmware is just being updated", 409)
    if CONNECT.get(cid, {}).get("state") == "running":
        raise fw_update.Problem("It is being connected already", 409)
    FAILED.pop(cid, None)
    job = CONNECT[cid] = {"state": "running", "steps": [], "why": "", "begin": time.time(), "end": 0.0}
    fw_update.record(f"{cid}: restart of the connection asked for on the page")
    threading.Thread(target=_connect, args=(cid, push, reconnect, age, job), daemon=True).start()


def _connect(cid, push, reconnect, age, job):
    try:
        _steps(cid, push, reconnect, age, job)
    except _Stop as e:
        job["why"] = str(e)
    except Exception as e:                         # the page must not show an attempt that never ends
        fw_update.log(f"{cid}: restart of the connection:", e)
        job["why"] = "error"
    job.update(end=time.time(), state="failed" if job["why"] else "ok")
    fw_update.record(f"{cid}: " + (f"not connected again ({job['why']})" if job["why"] else "connected again") +
                     f" after {job['end'] - job['begin']:.0f} s, steps: {', '.join(job['steps'])}")


def _steps(cid, push, reconnect, age, job):
    def step(name):
        job["steps"].append(name)
        return time.time()

    def pictures(since, seconds, meanwhile=lambda: False):
        """Waits for a picture that is newer than `since`. Ends early when meanwhile() is true."""
        while time.time() < since + seconds:
            a = age()
            if a is not None and time.time() - a > since + 1:
                raise _Stop("")
            if fw_update.updating(cid):
                raise _Stop("update")
            if meanwhile():
                return
            time.sleep(1)

    def there():
        if probe(cid) is not None or checkin.listens(cid):
            return True
        if not push and time.time() - searched[0] > SEARCH_EVERY:      # perhaps the router has given it another address
            searched[0] = time.time()
            camera_address.search_now(cid)
            fw_update._LAST_SCAN.pop(cid, None)
            return bool(fw_update._scan(cid)) and probe(cid) is not None
        return False

    searched = [0.0]
    begin = step("look")
    if not there():
        n = checkin.order(cid, "reconnect")        # it gets this with its first report
        begin, found = step("away"), []
        pictures(begin, WAIT["away"], lambda: found.append(there()) or found[-1])
        if not found or not found[-1]:
            checkin.cancel(cid, n)
            raise _Stop("away")
    if not push:
        begin = step("stream")
        reconnect()
        pictures(begin, WAIT["stream"])
    if checkin.listens(cid):
        begin, n = step("wifi"), checkin.order(cid, "reconnect")
        pictures(begin, WAIT["wifi"], lambda: checkin.done(cid, n) is not None)
        if checkin.done(cid, n) == "":             # it is back: the recorder needn't wait until its next try
            begin = time.time()
            reconnect()
            pictures(begin, WAIT["stream"])
    if probe(cid) is None and not checkin.listens(cid):
        raise _Stop("away")
    if not CAN.get(cid) and not checkin.listens(cid):
        raise _Stop("old")
    begin = step("restart")
    try:
        if cid not in RESTART:
            restart(cid)
    except fw_update.Problem:
        if not checkin.listens(cid):
            raise _Stop("refused") from None
        checkin.order(cid, "restart")              # it doesn't take the call, but it reports
    pictures(begin, WAIT["restart"])
    raise _Stop("silent")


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
