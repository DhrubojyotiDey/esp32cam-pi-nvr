#!/usr/bin/env python3
"""Updates an emulated ESP32 with the real Pi module and the real camera code. Takes about 2 minutes.

  run_test.py --qemu qemu-system-xtensa --images DIR --bootloader BIN --partitions BIN --boot-app0 BIN

DIR holds v1.bin v2.bin v3-crash.bin v4-dark.bin v5-other.bin, built from this folder with the environment variables
T_VERSION, T_BOARD (testcam, othercam for v5) and T_MODE (0 0 1 2 0). Use the Arduino build's own bootloader and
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

try:
    usb_upload("v1", erase=True); power(True)
    http("/saved", b"x"); http("/reboot", b"x"); time.sleep(3)
    check("a normal restart keeps the saved Wi-Fi", http("/saved") == "home")
    fw.start(); time.sleep(1); fw.refresh()
    s = state(); check("the camera got its key from the Pi", s["has_key"] and s["version"] == "v1", s)

    if a.part != 2:
        r = update("v2"); s = state()
        check("update v1 -> v2", r[0] == "done" and s["version"] == "v2" and not s["trial"] and s["last"] == "ok", (r, s))
        check("the wireless update kept the saved Wi-Fi", http("/saved") == "home")
        r = update("v3-crash"); s = state()
        check("a version that crashes: back to v2", r[0] == "failed" and s["version"] == "v2" and s["last"] == "rolled_back", r)
        r = update("v4-dark"); s = state()
        check("a version without pictures: back to v2", r[0] == "failed" and s["version"] == "v2", r)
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
        s = state(); check("starts the new version on trial", r[0] == 200 and s["version"] == "v1" and s["trial"], s)
        power(False); power(True); s = state()
        check("power cut during the trial: back to v2", s["version"] == "v2" and s["last"] == "rolled_back", s)
        r = update("v1"); s = state(); check("installing an older version works", r[0] == "done" and s["version"] == "v1", r)
        check("the saved Wi-Fi survived everything", http("/saved") == "home")

        power(False); usb_upload("v2"); power(True)
        check("a USB upload still starts clean", http("/saved") == "" and not state()["has_key"])
        http("/saved", b"x"); http("/reboot", b"x"); time.sleep(3)
        check("and cleans only once", http("/saved") == "home")
    print("ALL PASSED")
finally:
    power(False)
