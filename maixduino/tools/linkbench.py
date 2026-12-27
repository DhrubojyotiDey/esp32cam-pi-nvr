#!/usr/bin/env python3
"""linkbench.py -- host harness for the MaixDuino K210 <-> ESP32 "maixlink" experiments.

For each test variant it:
  (a) runs MaixPy code on the K210 through the raw REPL on COM15 (optionally after a DTR reset),
  (b) concurrently reads the ESP32's STAT lines from COM16 (115200, read-only unless a variant
      explicitly asks to send a line or pulse the ESP32's reset line),
  (c) optionally samples the Pi camera worker's /health over ssh (frames, capture_fps),
  (d) prints a results table and appends one JSON line per variant to a results file.

Variants: a JSON list of dicts, given with --variants FILE, --variants-json '[...]', or one
--variant '{...}' per variant (repeatable). Print an example with --example.

Variant keys (all optional except name):
  name        label for the table
  mode        'synthetic' (maixlink.bench: one real camera JPEG re-sent as fast as possible or at
                           fps_cap; no YOLO. Every record IS forwarded to the hub and recorded,
                           because the maixlink firmware has no "do not forward" mode; default)
              'camera'    (maixcam.run with the maixcam-maixlink.patch applied)
              'code'      (run the 'code' string as-is; print 'LBRESULT {json}' to report)
  seconds     synthetic: run time; camera: converted to max_frames via 'frames' if given
  frames      camera: max_frames for maixcam.run
  baud, xfer, crc, rec_size, jpeg_q, fps_cap, framesize, skip_when_full -> maixlink.bench(...)
              (rec_size pads the JPEG after its end marker to emulate bigger frames)
  baud, xfer, jpeg_q, yolo_every, threaded, transport, dual          -> maixcam.run(...)
  set         {"module.NAME": value} assignments executed before the run (e.g. maixcam.MAX_JPEG)
  esp_pulse   synthetic: pulse ESP32 EN from the K210 before the run
  reset       DTR-reset the K210 before this variant (overrides --reset)
  timeout     seconds to wait for the run to finish (default seconds + 60)
  events      [{"at": s, "do": "note", "text": "..."}            print a line for a human operator
               {"at": s, "do": "esp_uart_reset"}                 pulse COM16 RTS (ESP32 EN via USB bridge)
               {"at": s, "do": "esp_send", "text": "HUB?"}]      send one line to the ESP32 UART
              (never send Wi-Fi credentials this way: the owner provisions Wi-Fi with provision.py)
  code        mode 'code' only

Nothing secret is printed or stored. The ESP32 must run the maixlink firmware (maixduino/esp32-maixlink) for 'synthetic' and
transport 'spi'. The K210 must already hold maixlink.py in /flash
(use --put maixduino/maixlink.py to upload it first; --put is an explicit opt-in).

Examples (from the repo root, Windows):
  python maixduino/tools/linkbench.py --example > %TEMP%\\lb.json
  python maixduino/tools/linkbench.py --variants %TEMP%\\lb.json --pi --reset
  python maixduino/tools/linkbench.py --variant "{\\"name\\":\\"30M-16K\\",\\"baud\\":30000000,\\"xfer\\":16384}"
  python maixduino/tools/linkbench.py --dry-run --variants %TEMP%\\lb.json     (print generated code only)
"""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import serial
except ImportError:  # pragma: no cover - dry-run still works
    serial = None

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RESULTS = Path(__file__).resolve().parent / "linkbench-results.jsonl"
PI_HEALTH_CMD = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "pi@192.168.0.196",
                 "curl -s -m4 localhost:8091/health"]

EXAMPLE = [
    {"name": "spi20-16k", "mode": "synthetic", "seconds": 20, "baud": 20000000, "xfer": 16384, "fps_cap": 30},
    {"name": "spi30-16k", "mode": "synthetic", "seconds": 20, "baud": 30000000, "xfer": 16384, "fps_cap": 30},
    {"name": "spi30-4k", "mode": "synthetic", "seconds": 20, "baud": 30000000, "xfer": 4096, "fps_cap": 30},
    {"name": "spi30-sum32", "mode": "synthetic", "seconds": 20, "baud": 30000000, "xfer": 16384, "crc": False,
     "fps_cap": 30},
    {"name": "spi30-free", "mode": "synthetic", "seconds": 20, "baud": 30000000, "xfer": 16384},
    {"name": "cam-spi-y3", "mode": "camera", "frames": 600, "transport": "spi", "yolo_every": 3, "jpeg_q": 50},
    {"name": "cam-wifi-y3", "mode": "camera", "frames": 600, "transport": "wifi", "yolo_every": 3, "jpeg_q": 50},
]

SYNTH_KEYS = ("seconds", "rec_size", "baud", "xfer", "crc", "jpeg_q", "fps_cap", "framesize", "skip_when_full")
CAM_KEYS = {"frames": "max_frames", "yolo_every": "yolo_every", "jpeg_q": "jpeg_q", "threaded": "threaded",
            "transport": "transport", "baud": "spi_baud", "xfer": "spi_xfer", "dual": "dual"}


def log(*a):
    print("[%s]" % time.strftime("%H:%M:%S"), *a, flush=True)


# --------------------------------------------------------------------------------- code
def py_lit(v):
    """Python literal that MicroPython accepts (json true/false/null -> True/False/None)."""
    if isinstance(v, bool):
        return "True" if v else "False"
    if v is None:
        return "None"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return repr(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(py_lit(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join("%s: %s" % (py_lit(k), py_lit(x)) for k, x in v.items()) + "}"
    raise ValueError("unsupported value %r" % (v,))


def build_code(v):
    mode = v.get("mode", "synthetic")
    lines = ["import gc, time, ujson"]
    mods = sorted({k.split(".", 1)[0] for k in v.get("set", {})})
    for m in mods:
        lines.append("import %s" % m)
    for k, val in v.get("set", {}).items():
        if not re.match(r"^[A-Za-z_][\w]*\.[A-Za-z_][\w]*$", k):
            raise ValueError("bad 'set' key %r" % k)
        lines.append("%s = %s" % (k, py_lit(val)))
    lines.append("gc.collect()")
    if mode == "synthetic":
        args = ["%s=%s" % (k, py_lit(v[k])) for k in SYNTH_KEYS if k in v]
        if v.get("esp_pulse"):
            args.append("pulse=True")
        lines.append("import maixlink")
        lines.append("maixlink.bench(%s)" % ", ".join(args))
    elif mode == "camera":
        args = ["%s=%s" % (CAM_KEYS[k], py_lit(v[k])) for k in CAM_KEYS if k in v]
        if "frames" not in v:
            args.append("max_frames=%d" % int(v.get("seconds", 60) * 15))
        lines += ["import maixcam",
                  "_t = time.ticks_ms()",
                  "_n = maixcam.run(%s)" % ", ".join(args),
                  "_ms = time.ticks_diff(time.ticks_ms(), _t)",
                  "print('LBRESULT ' + ujson.dumps({'frames': _n, 'ms': _ms, 'fps': round(_n * 1000.0 / _ms, 2),"
                  " 'gc': gc.mem_free()}))"]
    elif mode == "code":
        lines.append(v["code"])
    else:
        raise ValueError("unknown mode %r" % mode)
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------ K210 raw REPL
class K210:
    def __init__(self, port):
        self.ser = serial.Serial()
        self.ser.port = port
        self.ser.baudrate = 115200
        self.ser.timeout = 0.1
        self.ser.dtr = False          # set BEFORE open: these lines drive the K210's EN/BOOT
        self.ser.rts = False
        self.ser.open()

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def read_until(self, token, timeout):
        end = time.monotonic() + timeout
        data = bytearray()
        while time.monotonic() < end:
            part = self.ser.read(256)
            if part:
                data.extend(part)
                if token in data:
                    return bytes(data)
        raise TimeoutError("K210: timed out waiting for %r (got %r)" % (token, bytes(data[-200:])))

    def reset(self):
        """DTR pulse (Sipeed MaixDuino reset sequence; BOOT untouched), then wait for 'Ctrl-C now'."""
        s = self.ser
        s.dtr = False
        s.rts = False
        time.sleep(0.1)
        s.dtr = True
        time.sleep(0.1)
        s.dtr = False
        try:
            self.read_until(b"Ctrl-C now", 6)
        except TimeoutError:
            log("K210: no 'Ctrl-C now' banner after reset; interrupting anyway")

    def enter_raw(self, timeout=20):
        """Ctrl-C until a prompt appears (stops main.py/maixcam), then Ctrl-A for the raw REPL."""
        s = self.ser
        deadline = time.monotonic() + timeout
        seen = bytearray()
        nxt = 0.0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if now >= nxt:
                s.write(b"\r\x03\x03\x02")    # Ctrl-C stops the app; Ctrl-B leaves a stale raw REPL
                s.flush()
                nxt = now + 0.15
            part = s.read(256)
            if part:
                seen.extend(part)
                del seen[:-1024]
                if b">>>" in seen or seen.endswith(b"\r\n>"):
                    s.write(b"\x01")
                    s.flush()
                    try:
                        self.read_until(b"raw REPL; CTRL-B to exit\r\n>", 3)
                        return
                    except TimeoutError:
                        seen.clear()
        raise TimeoutError("K210: raw REPL not reached")

    def put_file(self, local, remote):
        data = Path(local).read_bytes()
        self.exec_quiet("f=open(%r,'wb')" % remote)
        for i in range(0, len(data), 300):
            enc = base64.b64encode(data[i:i + 300]).decode("ascii")
            self.exec_quiet("import ubinascii; f.write(ubinascii.a2b_base64('%s'))" % enc)
        self.exec_quiet("f.close()")
        out = self.exec_quiet("import os; print('SIZE', os.stat(%r)[6])" % remote)
        if ("SIZE %d" % len(data)) not in out:
            raise RuntimeError("upload size mismatch for %s: %s" % (remote, out))
        log("uploaded", local, "->", remote, len(data), "bytes")

    def _send_code(self, code):
        b = code.encode("utf-8")
        for i in range(0, len(b), 128):     # small chunks: the K210 UART RX buffer is small
            self.ser.write(b[i:i + 128])
            self.ser.flush()
            time.sleep(0.01)
        self.ser.write(b"\x04")
        self.ser.flush()
        got = self.read_until(b"OK", 5)
        return got[got.index(b"OK") + 2:]     # bytes already read past 'OK' belong to stdout

    def exec_quiet(self, code, timeout=10):
        self.ser.reset_input_buffer()
        out = self._send_code(code)
        if b"\x04>" not in out:
            out += self.read_until(b"\x04>", timeout)
        txt = out.decode("utf-8", "replace")
        if "Traceback" in txt:
            raise RuntimeError(txt)
        return txt

    def exec_stream(self, code, timeout, on_line):
        """Run code; call on_line(text) for each stdout line while it runs. Returns (stdout, stderr)."""
        self.ser.reset_input_buffer()
        pending = self._send_code(code)
        end = time.monotonic() + timeout
        buf = bytearray()
        stdout = None
        line = bytearray()
        while time.monotonic() < end:
            part = pending or self.ser.read(512)
            pending = b""
            if not part:
                continue
            for ch in part:
                if stdout is None:
                    if ch == 4:
                        stdout = bytes(buf)
                        buf = bytearray()
                        if line:
                            on_line(line.decode("utf-8", "replace"))
                            line = bytearray()
                        continue
                    buf.append(ch)
                    if ch == 10:
                        on_line(line.decode("utf-8", "replace").rstrip("\r"))
                        line = bytearray()
                    else:
                        line.append(ch)
                else:
                    buf.append(ch)
            if stdout is not None and buf.endswith(b"\x04>"):
                return stdout.decode("utf-8", "replace"), buf[:-2].decode("utf-8", "replace")
        # timeout: interrupt the run and get back to the raw prompt
        self.ser.write(b"\x03\x03")
        self.ser.flush()
        try:
            self.read_until(b"\x04>", 5)
        except TimeoutError:
            pass
        raise TimeoutError("K210 run exceeded %d s" % timeout)


# ------------------------------------------------------------------------------ ESP32 reader
class EspReader(threading.Thread):
    def __init__(self, port):
        super().__init__(daemon=True)
        self.ser = serial.Serial()
        self.ser.port = port
        self.ser.baudrate = 115200
        self.ser.timeout = 0.2
        self.ser.dtr = False
        self.ser.rts = False
        self.ser.open()
        self.lines = []          # (t, text)
        self.lock = threading.Lock()
        self.stop = False

    def run(self):
        buf = bytearray()
        while not self.stop:
            try:
                part = self.ser.read(512)
            except Exception as e:  # unplugged during a power-cycle test
                with self.lock:
                    self.lines.append((time.time(), "LINKBENCH_SERIAL_ERROR %s" % e))
                time.sleep(1)
                try:
                    self.ser.close()
                    self.ser.open()
                except Exception:
                    pass
                continue
            if not part:
                continue
            buf.extend(part)
            while b"\n" in buf:
                ln, _, rest = bytes(buf).partition(b"\n")
                buf = bytearray(rest)
                with self.lock:
                    self.lines.append((time.time(), ln.decode("utf-8", "replace").rstrip("\r")))

    def since(self, t0, t1=None):
        with self.lock:
            return [(t, l) for t, l in self.lines if t >= t0 and (t1 is None or t <= t1)]

    def send_line(self, text):
        self.ser.write(text.encode("utf-8") + b"\n")
        self.ser.flush()

    def pulse_reset(self, ms=250):
        """Usual USB-UART auto-reset wiring: RTS asserted pulls EN low. DTR stays low (no download mode)."""
        self.ser.dtr = False
        self.ser.rts = True
        time.sleep(ms / 1000.0)
        self.ser.rts = False


def parse_stat(text):
    """'STAT k v k v ...' -> dict (numbers converted). Unknown formats are kept as raw text."""
    toks = [t for t in text.split()[1:] if t != "|"]
    d = {}
    for i in range(0, len(toks) - 1, 2):
        k, v = toks[i], toks[i + 1]
        try:
            d[k] = float(v) if "." in v else int(v)
        except ValueError:
            d[k] = v
    return d


def summarize_esp(lines):
    stats = [parse_stat(l) for _, l in lines if l.startswith("STAT")]
    events = [l for _, l in lines if not l.startswith("STAT")][-30:]
    boots = sum(1 for _, l in lines if l.startswith(("rst:", "ets ", "MAIXLINK ")))
    mean = {}
    for k in {k for s in stats for k in s}:
        vals = [s[k] for s in stats if isinstance(s.get(k), (int, float))]
        if vals:
            mean[k] = round(sum(vals) / len(vals), 2)
    return {"n_stat": len(stats), "mean": mean, "last": stats[-1] if stats else None,
            "boots": boots, "events": events}


# ------------------------------------------------------------------------------ Pi sampler
class PiSampler(threading.Thread):
    def __init__(self, every):
        super().__init__(daemon=True)
        self.every = every
        self.samples = []        # (t, frames, capture_fps, raw-or-error)
        self.stop = False

    def run(self):
        while not self.stop:
            t = time.time()
            try:
                out = subprocess.run(PI_HEALTH_CMD, capture_output=True, text=True, timeout=15).stdout
                h = json.loads(out)
                self.samples.append((t, h.get("frames"), h.get("capture_fps"), None))
            except Exception as e:
                self.samples.append((t, None, None, type(e).__name__))
            time.sleep(max(0.5, self.every - (time.time() - t)))

    def window(self, t0, t1):
        s = [x for x in self.samples if t0 <= x[0] <= t1 and x[1] is not None]
        res = {"n": len(s), "errors": sum(1 for x in self.samples if t0 <= x[0] <= t1 and x[3])}
        if len(s) >= 2 and isinstance(s[0][1], (int, float)):
            dt = s[-1][0] - s[0][0]
            res["frames_delta"] = s[-1][1] - s[0][1]
            res["recorded_fps"] = round(res["frames_delta"] / dt, 2) if dt > 0 else None
        fps = [x[2] for x in s if isinstance(x[2], (int, float))]
        if fps:
            res["capture_fps_mean"] = round(sum(fps) / len(fps), 2)
            res["capture_fps_min"] = min(fps)
        return res


# ------------------------------------------------------------------------------ runner
MC_RE = re.compile(r"MC fps ([\d.]+) q (\d+) cap (\d+) yolo (\d+) jpeg (\d+) lcd (\d+) net (\d+) ms.*gc (\d+)K")


def run_variant(k210, esp, pi, v, args):
    name = v.get("name", "unnamed")
    code = build_code(v)
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "variant": v, "result": None, "lb": [], "mc": [],
           "k210_log": [], "error": None}
    timeout = v.get("timeout", v.get("seconds", 60) + 60)
    if v.get("mode") == "camera" and "frames" in v and "timeout" not in v:
        timeout = int(v["frames"]) / 3 + 90           # >= 3 fps worst case
    do_reset = v.get("reset", args.reset)
    log("=== variant", name, "(timeout %d s)" % timeout)
    t0 = time.time()
    timers = []
    for ev in v.get("events", []):
        def fire(ev=ev):
            what = ev.get("do")
            log("EVENT", what, ev.get("text", ""))
            rec["k210_log"].append("EVENT %s at %.1f s" % (what, time.time() - t0))
            if what == "esp_uart_reset" and esp:
                esp.pulse_reset()
            elif what == "esp_send" and esp:
                esp.send_line(ev.get("text", ""))
        tm = threading.Timer(float(ev.get("at", 0)), fire)
        timers.append(tm)

    def on_line(text):
        if text.startswith("LBRESULT "):
            try:
                rec["result"] = json.loads(text[9:])
            except ValueError:
                rec["k210_log"].append(text)
        elif text.startswith("LB "):
            try:
                rec["lb"].append(json.loads(text[3:]))
            except ValueError:
                pass
            if args.verbose:
                log("K210", text)
        else:
            m = MC_RE.search(text)
            if m:
                rec["mc"].append([float(x) for x in m.groups()])
            rec["k210_log"].append(text)
            if args.verbose or "rror" in text or "Traceback" in text or text.startswith(("ML", "MC")):
                log("K210", text)

    try:
        if do_reset:
            k210.reset()
        k210.enter_raw()
        for tm in timers:
            tm.start()
        t0 = time.time()
        out, err = k210.exec_stream(code, timeout, on_line)
        if err.strip():
            rec["error"] = err.strip()[-800:]
            log("K210 error:", rec["error"])
    except Exception as e:
        rec["error"] = "%s: %s" % (type(e).__name__, e)
        log("variant failed:", rec["error"])
    finally:
        for tm in timers:
            tm.cancel()
    t1 = time.time()
    rec["duration_s"] = round(t1 - t0, 1)
    rec["k210_log"] = rec["k210_log"][-60:]
    if rec["mc"]:
        cols = list(zip(*rec["mc"]))
        rec["mc_mean"] = {k: round(sum(c) / len(c), 2) for k, c in
                          zip(("fps", "q", "cap", "yolo", "jpeg", "lcd", "net", "gcK"), cols)}
        rec["mc_mean"]["fps_min"] = min(cols[0])
        rec["mc_mean"]["gcK_min"] = min(cols[7])
    if esp:
        time.sleep(2.5)                                # catch the STAT line that covers the end
        rec["esp"] = summarize_esp(esp.since(t0, time.time()))
    if pi:
        rec["pi"] = pi.window(t0, time.time())
    return rec


def row(rec):
    v, r = rec["variant"], rec.get("result") or {}
    mc = rec.get("mc_mean") or {}
    esp = (rec.get("esp") or {}).get("mean", {})
    pi = rec.get("pi") or {}
    fps = r.get("fps", mc.get("fps"))
    gcmin = r.get("gc_min", (mc.get("gcK_min") or 0) * 1024 or r.get("gc"))
    return [v.get("name", "?"), v.get("mode", "synthetic"), fps, mc.get("fps_min"), r.get("KBps"), r.get("rec"),
            r.get("rec_fail"), r.get("st_bad"), r.get("esp_bad"), r.get("esp_fwd"), r.get("esp_drop"),
            esp.get("spi_KBps"), esp.get("tcp_KBps"), pi.get("recorded_fps"), pi.get("capture_fps_mean"),
            (gcmin // 1024) if isinstance(gcmin, int) else gcmin, "ERR" if rec.get("error") else "ok"]


HEAD = ["variant", "mode", "fps", "fps_min", "K210_KBps", "rec", "fail", "st_bad", "esp_bad", "esp_fwd", "esp_drop",
        "esp_spiKBps", "esp_tcpKBps", "pi_rec_fps", "pi_cap_fps", "gc_minK", "status"]


def print_table(recs):
    rows = [HEAD] + [["-" if c is None else str(c) for c in row(r)] for r in recs]
    w = [max(len(r[i]) for r in rows) for i in range(len(HEAD))]
    for i, r in enumerate(rows):
        print("  ".join(c.ljust(w[j]) for j, c in enumerate(r)))
        if i == 0:
            print("  ".join("-" * x for x in w))


def load_variants(args):
    vs = []
    if args.variants:
        vs += json.loads(Path(args.variants).read_text(encoding="utf-8"))
    if args.variants_json:
        vs += json.loads(args.variants_json)
    for s in args.variant or []:
        vs.append(json.loads(s))
    for i, v in enumerate(vs):
        if not isinstance(v, dict):
            raise SystemExit("variant %d is not an object" % i)
        v.setdefault("name", "v%d" % i)
    return vs


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variants", help="JSON file with a list of variant dicts")
    ap.add_argument("--variants-json", help="JSON list of variant dicts on the command line")
    ap.add_argument("--variant", action="append", help="one variant dict as JSON (repeatable)")
    ap.add_argument("--example", action="store_true", help="print an example variants list and exit")
    ap.add_argument("--k210", default="COM15", help="K210 MaixPy console (default COM15)")
    ap.add_argument("--esp", default="COM16", help="ESP32 UART for STAT lines (default COM16)")
    ap.add_argument("--no-esp", action="store_true", help="do not open the ESP32 port")
    ap.add_argument("--pi", action="store_true", help="sample the Pi worker /health over ssh")
    ap.add_argument("--pi-every", type=float, default=5.0, help="Pi sample period, s (default 5)")
    ap.add_argument("--reset", action="store_true", help="DTR-reset the K210 before every variant")
    ap.add_argument("--put", action="append", default=[], metavar="FILE",
                    help="upload FILE to /flash/<name> on the K210 before the runs (explicit opt-in)")
    ap.add_argument("--settle", type=float, default=3.0, help="pause between variants, s")
    ap.add_argument("--results", default=str(DEFAULT_RESULTS), help="JSON-lines results file (appended)")
    ap.add_argument("--dry-run", action="store_true", help="print the MaixPy code per variant; touch nothing")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if args.example:
        print(json.dumps(EXAMPLE, indent=1))
        return
    variants = load_variants(args)
    if not variants:
        ap.error("no variants given (use --variants, --variants-json, --variant or --example)")
    if args.dry_run:
        for v in variants:
            print("# ---", v["name"])
            print(build_code(v))
        return
    if serial is None:
        raise SystemExit("pyserial is required: pip install pyserial")

    esp = pi = k210 = None
    recs = []
    try:
        if not args.no_esp:
            try:
                esp = EspReader(args.esp)
                esp.start()
                log("ESP32 reader on", args.esp)
            except Exception as e:
                log("ESP32 port not opened (%s); continuing without STAT lines" % e)
                esp = None
        if args.pi:
            pi = PiSampler(args.pi_every)
            pi.start()
        k210 = K210(args.k210)
        if args.put:
            k210.enter_raw()
            for f in args.put:
                k210.put_file(f, "/flash/" + os.path.basename(f))
        for v in variants:
            rec = run_variant(k210, esp, pi, v, args)
            recs.append(rec)
            with open(args.results, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
            time.sleep(args.settle)
    except KeyboardInterrupt:
        log("interrupted")
    finally:
        if pi:
            pi.stop = True
        if esp:
            esp.stop = True
            time.sleep(0.3)
            try:
                esp.ser.close()
            except Exception:
                pass
        if k210:
            try:
                k210.ser.write(b"\x02")      # leave the raw REPL (friendly prompt)
            except Exception:
                pass
            k210.close()
    if recs:
        print()
        print_table(recs)
        print("\nresults appended to", args.results)


if __name__ == "__main__":
    main()
