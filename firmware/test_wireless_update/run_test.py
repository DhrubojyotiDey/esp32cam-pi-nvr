#!/usr/bin/env python3
"""Updates an emulated ESP32 with the real Pi module and the real camera code. Takes about 2 minutes.

  run_test.py --qemu qemu-system-xtensa --images DIR --bootloader BIN --partitions BIN --boot-app0 BIN

DIR holds v1.bin v2.bin v3-crash.bin v4-dark.bin v5-other.bin, built from this folder with the environment variables
T_VERSION, T_BOARD (testcam, othercam for v5) and T_MODE (0 0 1 2 0). Use the Arduino build's own bootloader and
partition table, so that the way back to the old version is tested as it is on the camera.
"""
import argparse, hashlib, hmac, os, socket, subprocess, sys, tempfile, threading, time, urllib.request
from pathlib import Path

a = argparse.ArgumentParser()
for n in ("qemu", "images", "bootloader", "partitions", "boot-app0"):
    a.add_argument("--" + n, required=True)
a.add_argument("--part", type=int, choices=(1, 2), help="run one half only; the halves can run at the same time")
a = a.parse_args()
W = Path(tempfile.mkdtemp()); IMG = Path(a.images); CID = "esp32cam-test01"
with socket.socket() as s:
    s.bind(("127.0.0.1", 0)); PORT = s.getsockname()[1]
(W / "conf").mkdir()
(W / "conf" / "c.env").write_text(f"CAM_ID={CID}\nCAM_URL=http://127.0.0.1:81/stream\nSTREAM_PORT=9999\n")
os.environ.update(CONF_DIR=str(W / "conf"), FIRMWARE_DIR=str(W / "fw"), BOARD_PORT=str(PORT), FIRMWARE_CHECK_EVERY="9999",
                  FIRMWARE_POLL_EVERY="1", FIRMWARE_RESULT_WAIT="60")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pi"))
import fw_update as fw

flash, logf, vm = W / "flash.bin", open(W / "serial.log", "wb"), None

def usb_upload(name, erase=False):
    img = bytearray(b"\xff" * (4 << 20)) if erase else bytearray(flash.read_bytes())
    for off, p in ((0x1000, a.bootloader), (0x8000, a.partitions), (0xE000, a.boot_app0), (0x10000, IMG / f"{name}.bin")):
        d = Path(p).read_bytes(); d += b"\xff" * (-len(d) % 4096)
        img[off:off + len(d)] = d
    flash.write_bytes(img)

def power(on):
    global vm
    old, vm = vm, None
    if old:
        old.kill(); old.wait()
    if on:
        vm = subprocess.Popen([a.qemu, "-machine", "esp32", "-nographic", "-no-reboot", "-drive", f"file={flash},if=mtd,format=raw",
                               "-global", "driver=timer.esp32.timg,property=wdt_disable,value=true",
                               "-nic", f"user,model=open_eth,hostfwd=tcp:127.0.0.1:{PORT}-:80"],
                              stdin=subprocess.DEVNULL, stdout=logf, stderr=logf)

def restarter():
    """The emulated network card is not reset by a restart of the chip and then crashes the start. So the emulator
    ends at each restart and is started again with the same flash."""
    while True:
        time.sleep(.1)
        me = vm
        if me and me.poll() is not None and me is vm:
            power(True)

def http(path, body=None):
    for _ in range(40):
        try:
            return urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=body), timeout=2).read().decode()
        except OSError:
            time.sleep(.5)
    raise SystemExit("the emulated camera does not answer, see " + logf.name)

def state():
    for _ in range(60):
        try:
            st, o = fw.ask("127.0.0.1", timeout=2)
            if o: return o
        except Exception: pass
        time.sleep(.5)
    raise SystemExit("the emulated camera does not answer, see " + logf.name)

def check(what, ok, more=""):
    print(("ok    " if ok else "FAIL  ") + what, more, flush=True)
    if not ok:
        power(False); print(Path(logf.name).read_bytes()[-3000:].decode(errors="replace")); sys.exit(1)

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
    threading.Thread(target=restarter, daemon=True).start()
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
