#!/usr/bin/env python3
"""Sets up a new emulated board with the real starter and the real Pi modules. Takes about 1 minute.

Same arguments as ../test_wireless_update/run_test.py. The images folder needs starter.bin (built from this folder) and,
built from ../test_wireless_update: cam-good, cam-dark (T_BOARD esp32cam-aithinker, T_MODE 0 and 2) and cam-s3
(T_BOARD esp32s3cam-n16r8).
"""
import io, json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "test_wireless_update"))
from emulator import *
import setup_camera as setup

def call(method, path, obj=None, password="secret1"):
    b = json.dumps(obj or {}).encode()
    st, ctype, out = setup.handle(method, "/api/v1/setup" + path, {"Content-Type": "application/json", "Content-Length": str(len(b)),
                                                                  "X-Firmware-Password": password}, io.BytesIO(b))
    return st, json.loads(out) if ctype == "application/json" else out

def install(file, wiring=2, **more):
    r = call("POST", f"/{CID}/install", {"wiring": wiring, "firmware": files[file], **more})
    if r[0] != 202: return r
    while fw.running(): time.sleep(.3)
    c = call("GET", "")[1]["job"]["cameras"][CID]
    return c["state"], c["text"]

try:
    usb_upload("starter", erase=True); power(True); http("/info")
    fw.start(); fw.set_password("secret1", "")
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
    r = call("POST", f"/{CID}/install", {"wiring": 2, "firmware": files["cam-good"]}, password="wrong!"); check("install needs the password", r[0] == 403, r[1])
    check("nothing was installed", state()["version"] == "starter-2" and state()["last"] == "none")

    r = install("cam-dark"); s = state()
    check("firmware without a picture: the starter is back", r[0] == "failed" and s["version"] == "starter-2", r)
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
