"""An emulated ESP32 that keeps its flash over restarts. Used by both run_test.py files."""
import argparse, os, socket, subprocess, sys, tempfile, threading, time, urllib.request
from pathlib import Path

CID = "esp32cam-000000"                                            # the emulator's MAC address
W = Path(tempfile.mkdtemp())
with socket.socket() as s:
    s.bind(("127.0.0.1", 0)); PORT = s.getsockname()[1]
with socket.socket() as s:
    s.bind(("127.0.0.1", 0)); PORT81 = s.getsockname()[1]
(W / "conf").mkdir()
os.environ.update(CONF_DIR=str(W / "conf"), FIRMWARE_DIR=str(W / "fw"), FIRMWARE_BUNDLED=str(W / "none"), BOARD_PORT=str(PORT),
                  FIRMWARE_CHECK_EVERY="9999", FIRMWARE_POLL_EVERY="1", FIRMWARE_RESULT_WAIT="60", SETUP_HOSTS="127.0.0.1")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pi"))
import fw_update as fw

a = argparse.ArgumentParser()
for n in ("qemu", "images", "bootloader", "partitions", "boot-app0"):
    a.add_argument("--" + n, required=True)
a.add_argument("--part", type=int, choices=(1, 2), help="run one half only; the halves can run at the same time")
a = a.parse_args()
IMG = Path(a.images)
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
        vm = subprocess.Popen([a.qemu, "-machine", "esp32", "-m", "4M", "-nographic", "-no-reboot", "-drive", f"file={flash},if=mtd,format=raw",
                               "-global", "driver=timer.esp32.timg,property=wdt_disable,value=true",
                               "-nic", f"user,model=open_eth,hostfwd=tcp:127.0.0.1:{PORT}-:80,hostfwd=tcp:127.0.0.1:{PORT81}-:81"],
                              stdin=subprocess.DEVNULL, stdout=logf, stderr=logf)

def _restarter():
    """The emulated network card is not reset by a restart of the chip and then crashes the start. So the emulator
    ends at each restart and is started again with the same flash."""
    while True:
        time.sleep(.1)
        me = vm
        if me and me.poll() is not None and me is vm:
            power(True)

threading.Thread(target=_restarter, daemon=True).start()

def http(path, body=None, headers={}):
    for _ in range(40):
        try:
            return urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=body, headers=headers), timeout=2).read().decode(errors="replace")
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
