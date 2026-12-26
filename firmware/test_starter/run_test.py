#!/usr/bin/env python3
"""Sets up a new emulated board with the real starter and the real Pi modules. Takes about 1 minute.

Same arguments as ../test_wireless_update/run_test.py. The images folder needs starter.bin (built from this folder) and,
built from ../test_wireless_update: cam-good, cam-dark (T_BOARD esp32cam-aithinker, T_MODE 0 and 2) and cam-s3
(T_BOARD esp32s3cam-n16r8).
"""
import io, json, os, sys, time
from pathlib import Path
os.environ.update(FIRMWARE_REPO="", BUILD_ROOT="/nonexistent")       # only the files given here: no search on GitHub, no build
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "test_wireless_update"))
from emulator import *
import setup_camera as setup

def call(method, path, obj=None):
    b = json.dumps(obj or {}).encode()
    st, ctype, out = setup.handle(method, "/api/v1/setup" + path, {"Content-Type": "application/json", "Content-Length": str(len(b))}, io.BytesIO(b))
    return st, json.loads(out) if ctype == "application/json" else out

def board(path):
    """Straight to the board, past the checks of the Pi."""
    st, o = fw.ask("127.0.0.1", "POST", path, timeout=20)
    return st, o.get("error") or o

def install(file, wiring=2, **more):
    r = call("POST", f"/{CID}/install", {"wiring": wiring, "firmware": files[file], **more})
    if r[0] != 202: return r
    while fw.running(): time.sleep(.3)
    c = call("GET", "")[1]["job"]["cameras"][CID]
    return c["state"], c["text"]

# The pretend camera answers when SDA is 25 and SCL 23, so these pins of no known board work. In the order of fw_build.PINS.
OWN = [-1, 15, 27, 25, 23, 19, 36, 18, 39, 5, 34, 35, 33, 22, 26, 21]
text = lambda pins: ",".join(map(str, pins))
def changed(i, v): return OWN[:i] + [v] + OWN[i + 1:]

try:
    usb_upload("starter", erase=True); power(True); http("/info")
    fw.start()
    r = call("POST", "/scan")[1]["boards"][0]
    check("the Pi finds the board", r["id"] == CID and not r["known"], r["facts"])
    check("it found the camera and its wiring by itself", r["camera"]["ok"] and r["wiring"]["value"] == 2 and r["camera"]["sensor"] == "OV3660", r["camera"])
    check("without firmware on the Pi it says so", not r["ready"] and "no camera firmware" in r["problem"], r["problem"])
    files = {n: fw.add_file((IMG / f"{n}.bin").read_bytes())["id"] for n in ("cam-s3", "cam-dark", "cam-good")}
    r = call("GET", "")[1]["boards"][0]
    check("only fitting firmware is offered", r["ready"] and {c["value"] for c in r["firmware"]["choices"]} == {files["cam-good"], files["cam-dark"]}, r["firmware"])
    check("the picture is shown", call("GET", f"/{CID}/snap.jpg")[1][:2] == b"\xff\xd8")
    check("the board shows its live picture at its own address", "<title>New camera</title>" in http("/") and http("/snap") != http("/snap"))

    r = call("POST", f"/{CID}/test", {"wiring": 0}); check("wrong wiring: no camera", not r[1]["ready"], r[1]["problem"])
    r = call("POST", f"/{CID}/test", {"wiring": 3}); check("wrong wiring: no picture", not r[1]["ready"], r[1]["problem"])
    r = install("cam-good", wiring=3); check("install refuses a wiring without a picture", r[0] == 400, r[1])
    r = install("cam-s3"); check("install refuses firmware for another chip", r[0] == 400, r[1])
    check("nothing was installed", state()["version"] == "starter-3" and state()["last"] == "none")

    for bad, words in ((text(OWN[:15]), "16 pin numbers"), (text(OWN + [1]), "16 pin numbers"), ("", "16 pin numbers"), ("1,,2", "16 pin numbers"),
                       (text(OWN) + ",", "16 pin numbers"), ("x" * 90, "16 pin numbers"), ("9" * 400, "unknown wiring"), (text(changed(2, -1)), "XCLK"),
                       (text(changed(5, 77)), "D7 = 77"), (text(changed(5, 99999999999)), "no such pin"), (text(changed(5, -2)), "no such pin"),
                       (text(changed(5, 24)), "no such pin"), (text(changed(12, 7)), "flash"), (text(changed(3, 34)), "only be an input"),
                       (text(changed(15, 16)), "extra memory")):
        st, o = board("/camera?pins=" + bad); check(f"entered pins: {bad[:44]}", st == 400 and words in o, (st, o))
    st, o = board("/camera?layout=9"); check("a wiring that is not in the list", st == 400, (st, o))
    st, o = board("/choose?pins=" + text(OWN)); check("entered pins can't be kept before their picture", st == 409, (st, o))
    st, o = board("/camera?pins=" + text(changed(3, 13))); c = o["camera"]
    check("entered pins without a camera", st == 200 and o["own_pins"] and not c["ok"] and c["layout"] == 5 and "No camera answers" in c["problem"], c)
    st, o = board("/choose?pins=" + text(changed(3, 13))); check("and they can't be kept", st == 409, (st, o))
    st, o = board("/camera?pins=" + text(OWN)); c = o["camera"]
    check("entered pins that work", st == 200 and c["ok"] and c["layout"] == 5 and c["pins"] == OWN and c["sensor"] == "OV3660", c)
    check("the picture with the entered pins", "icture" in http("/snap") and http("/snap") != http("/snap"))
    st, o = board("/choose?pins=" + text(changed(0, 32))); check("other pins than those of the picture can't be kept", st == 409, (st, o))
    st, o = board("/choose?layout=2"); check("nor another wiring", st == 409, (st, o))
    st, o = board("/choose?pins=" + text(OWN)); check("the entered pins are kept", st == 200, (st, o))
    power(False); power(True); http("/info")
    c = fw.ask("127.0.0.1", path="/hardware")[1]["camera"]; check("also after a restart", c["ok"] and c["pins"] == OWN, c)
    st, o = board("/camera?layout=2"); check("back to a known wiring", o["camera"]["ok"] and "pins" not in o["camera"], o["camera"])
    call("POST", "/scan")

    r = install("cam-dark"); s = state()
    check("firmware without a picture: the starter is back", r[0] == "failed" and s["version"] == "starter-3", r)
    check("the board can be set up again", call("POST", "/scan")[1]["boards"][0]["ready"])
    got = []; fw.ON_SETUP.append(lambda c, x: got.append((c, x)))
    r = install("cam-good", name="Garage", settings={"mirror": True}); s = state()
    check("install the right firmware", r[0] == "done" and s["board"] == "esp32cam-aithinker" and not s["trial"], (r, s["version"]))
    check("name and settings are handed over", got == [(CID, {"name": "Garage", "settings": {"mirror": True}})], got)
    check("the camera firmware gets the chosen wiring", http("/saved?ns=board&key=name") == "M5Stack camera")
    check("and the paired Pi", http("/saved?ns=pair&key=ip") == "10.0.2.2")
    check("the board has left the list of new boards", call("POST", "/scan")[1]["boards"] == [])
    print("ALL PASSED")
finally:
    power(False)
