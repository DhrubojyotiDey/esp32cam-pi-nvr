#!/usr/bin/env python3
"""Updates an emulated ESP32 with the real Pi module and the real camera code. Takes about 2 minutes.

  run_test.py --qemu qemu-system-xtensa --images DIR --bootloader BIN --partitions BIN --boot-app0 BIN

DIR holds v1.bin v2.bin v3-crash.bin v4-dark.bin v5-other.bin v6-nowifi.bin, built from this folder with the environment variables
T_VERSION, T_BOARD (testcam, othercam for v5) and T_MODE (0 0 1 2 0 3). Use the Arduino build's own bootloader and
partition table, so that the way back to the old version is tested as it is on the camera.
"""
import hashlib, hmac, socket, time
from emulator import *

(W / "conf" / "c.env").write_text(f"CAM_ID={CID}\nCAM_URL=http://127.0.0.1:81/stream\nSTREAM_PORT=9999\n")

def update(name):
    f = fw.add_file((IMG / f"{name}.bin").read_bytes())
    fw.refresh(); fw.start_update(f["id"], [CID])
    while fw.running(): time.sleep(.3)
    c = fw._JOB["cameras"][CID]
    return c["state"], c["text"]

def post(name, key=None, board="testcam", damage=False, nonce=None, cut=None):
    """A hand-made update request, to see what the camera itself refuses."""
    d = (IMG / f"{name}.bin").read_bytes(); sha = hashlib.sha256(d).hexdigest()
    key = key or bytes.fromhex(fw._read("keys.json", {})[CID]); nonce = nonce or state()["nonce"]
    mac = hmac.new(key, f"{nonce}|{board}|{len(d)}|{sha}".encode(), hashlib.sha256).hexdigest()
    if damage: d = d[:200000] + bytes([d[200000] ^ 1]) + d[200001:]
    h = {"X-Update-Board": board, "X-Update-Sha256": sha, "X-Update-Mac": mac}
    if cut:
        s = socket.create_connection(("127.0.0.1", PORT))
        s.sendall(f"POST /update HTTP/1.1\r\nHost: x\r\nContent-Length: {len(d)}\r\n".encode() +
                  "".join(f"{k}: {v}\r\n" for k, v in h.items()).encode() + b"\r\n" + d[:cut])
        time.sleep(1); s.close(); return
    try: st, o = fw.ask("127.0.0.1", "POST", "/update", d, h, 30)
    except Exception as e: return 0, repr(e)
    return st, (o or {}).get("error")

PI, OTHER = {}, {"X-From": "10.0.2.77"}                 # the test firmware believes this header

def pair(who, port="8080"):
    st, o = fw.ask("127.0.0.1", "GET", f"/pair?port={port}", None, who, 10)
    return st, o.get("wait_s", o.get("pair"))

def info(who):
    return http("/info", headers=who)

def ask_restart(headers={}):
    st, o = fw.ask("127.0.0.1", "POST", "/restart", b"", headers, 10)
    return st, (o or {}).get("error")

try:
    usb_upload("v1", erase=True); power(True)
    http("/saved", b"x"); http("/reboot", b"x"); time.sleep(3)
    check("a normal restart keeps the saved Wi-Fi", http("/saved") == "home")

    check("not paired yet", info(PI) == "none" and info(OTHER) == "none")
    r = pair(PI); check("the Pi pairs", r == (200, "you") and info(PI) == "you" and info(OTHER) == "other", r)
    r = pair(OTHER); check("nobody else can while it is there", r[0] == 409 and 1 <= r[1] <= 12 and info(PI) == "you", r)
    check("a stranger can't restart the camera", ask_restart(OTHER) == (403, "only the paired Pi may do this"))
    check("the Pi can", ask_restart(PI) == (200, None)); time.sleep(3)
    r = pair(OTHER); check("the pairing survives a restart, and the time counts from the start", r[0] == 409 and info(PI) == "you", r)
    time.sleep(7); info(PI); time.sleep(7); r = pair(OTHER); check("each request of the Pi counts", r[0] == 409, r)
    time.sleep(12.5); r = pair(OTHER); check("the Pi comes from another address after some silence", r == (200, "you") and info(PI) == "other", r)
    check("the new address may use everything, the old one nothing", fw.ask("127.0.0.1", "GET", "/update", None, OTHER)[0] == 200
          and fw.ask("127.0.0.1", "GET", "/update", None, PI)[0] == 403)
    time.sleep(12.5); r = pair(PI, "x"); check("and back again, without a port", r == (200, "you") and info(PI) == "you", r)
    check("the address is saved", http("/saved?ns=pair&key=ip") == "10.0.2.2", http("/saved?ns=pair&key=ip"))

    fw.start(); time.sleep(1); fw.refresh()
    s = state(); check("the camera got its key from the Pi", s["has_key"] and s["version"] == "v1", s)

    check("the camera says that it can restart when asked", s.get("can_restart") is True, s)
    check("a stranger can't restart it", ask_restart(OTHER) == (403, "only the paired Pi may do this"))
    time.sleep(3); check("and it did not restart", state()["uptime_s"] >= s["uptime_s"] + 3)
    r = [ask_restart(), ask_restart()]; check("the Pi restarts it, asking twice does no harm", r == [(200, None)] * 2, r)
    r = post("v2"); check("no update in the moment before the restart", r == (409, "the camera is restarting"), r)
    time.sleep(3); t = state(); check("restarted, same version, key and Wi-Fi kept", t["uptime_s"] < 10 and t["version"] == "v1" and t["last"] == "none"
                                      and t["has_key"] and http("/saved") == "home", t)

    if a.part != 2:
        r = update("v2"); s = state()
        check("update v1 -> v2", r[0] == "done" and s["version"] == "v2" and not s["trial"] and s["last"] == "ok", (r, s))
        check("the wireless update kept the saved Wi-Fi", http("/saved") == "home")
        r = update("v3-crash"); s = state()
        check("a version that crashes: back to v2", r[0] == "failed" and s["version"] == "v2" and s["last"] == "rolled_back"
              and s.get("failed", "").startswith("restarted during the trial, reset reason "), (r, s))
        r = update("v4-dark"); s = state()
        check("a version without pictures: back to v2", r[0] == "failed" and s["version"] == "v2", r)
        check("it says why", s.get("failed") == "v4: no pictures", s)
        r = update("v6-nowifi"); s = state()
        check("a version that gets no Wi-Fi: back to v2, and it says why", r[0] == "failed" and s["version"] == "v2"
              and s.get("failed") == "v6: no Wi-Fi, reason 201, -81 dBm", (r, s))
        check("the saved Wi-Fi is still there", http("/saved") == "home")

    if a.part != 1:
        if a.part: check("update to v2", update("v2")[0] == "done")
        r = update("v5-other"); check("the Pi refuses a file for another board", r[0] == "failed" and "othercam" in r[1], r)

        r = post("v1", key=b"\0" * 32); check("the camera refuses a wrong key", r == (403, "wrong key"), r)
        r = post("v5-other", board="othercam"); check("the camera refuses another board type", r[0] == 409, r)
        old = state()["nonce"]; state(); r = post("v1", nonce=old); check("the camera refuses an old one-time number", r[0] == 403, r)
        st, o = fw.ask("127.0.0.1", "POST", "/update/key", b"0" * 64); check("the key can't be replaced", st == 409, o)
        check("refusals did not disturb the camera", state()["version"] == "v2" and state()["uptime_s"] > 5)
        r = post("v1", damage=True); time.sleep(4); s = state()
        check("a damaged file is not installed", r[0] == 500 and s["version"] == "v2", r)
        post("v1", cut=150000); time.sleep(5); s = state()
        check("a broken connection leaves v2 running", s["version"] == "v2" and s["uptime_s"] < 20, s)

        r = post("v1"); time.sleep(.5); power(False); power(True); time.sleep(1)
        for _ in range(60):                             # not state(): its request is the proof that ends the trial
            try: n = ask_restart(); break
            except Exception: time.sleep(.5)
        check("starts the new version on trial, and no restart then: it would undo the update",
              r[0] == 200 and n == (409, "the last update is still on trial"), (r, n))
        power(False); power(True); s = state()
        check("power cut during the trial: back to v2", s["version"] == "v2" and s["last"] == "rolled_back", s)
        r = update("v1"); s = state(); check("installing an older version works, the old failure is forgotten", r[0] == "done" and s["version"] == "v1" and "failed" not in s, (r, s))
        check("the saved Wi-Fi survived everything", http("/saved") == "home")

        power(False); usb_upload("v2"); power(True)
        check("a USB upload still starts clean", http("/saved") == "" and not state()["has_key"])
        http("/saved", b"x"); http("/reboot", b"x"); time.sleep(3)
        check("and cleans only once", http("/saved") == "home")
    print("ALL PASSED")
finally:
    power(False)
