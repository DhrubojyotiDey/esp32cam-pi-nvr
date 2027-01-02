#!/usr/bin/env python3
"""An emulated camera reports to a pretended Pi and carries out its orders. Takes about 9 minutes.

Same arguments as ../test_wireless_update/run_test.py. The images folder needs checkin.bin, built from this folder.
"""
import json, socket, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "test_wireless_update"))
from emulator import *

got, order, mode, raw = [], None, "ok", b""
age = 3

class Pi(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"                       # as the real one
    def do_POST(self):
        global order
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if order and json.loads(body)["up_s"] < time.time() - order["n"] - 2: order = None      # started again since: done
        got.append((time.time(), self.path, self.headers.get("Content-Type"), body))
        if mode == "hang": time.sleep(8); return
        if mode == "raw": self.wfile.write(raw); self.close_connection = True; return
        b = json.dumps({"ok": True, "picture_age_s": age, **({"do": order} if order else {})} if mode == "ok" else {"error": mode}).encode()
        self.send_response(200 if mode == "ok" else int(mode))
        for k, v in {"Content-Type": "application/json", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Length": len(b)}.items(): self.send_header(k, str(v))
        self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass

srv, APP = None, 0
def pi(on):
    """Starts or stops the pretended Pi's program. Stopped = its port refuses connections."""
    global srv, APP
    if on and not srv:
        ThreadingHTTPServer.allow_reuse_address = True
        srv = ThreadingHTTPServer(("127.0.0.1", APP), Pi); srv.daemon_threads = True; APP = srv.server_port
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    elif not on and srv:
        srv.shutdown(); srv.server_close(); srv = None

def test(): return json.loads(http("/test"))
def last(): return json.loads(got[-1][3])
def wait(what, seconds=40):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if what(): return True
        except (IndexError, KeyError, ValueError): pass
        time.sleep(.2)
    return False
def gaps(seconds):
    got.clear(); time.sleep(seconds)
    return [round(b[0] - a[0], 1) for a, b in zip(got, got[1:])]
def do(cmd, **more):
    """Gives an order and waits until the camera says that it is done. Returns the check-in that says so."""
    global order
    n = int(time.time() * 1)
    while order and n <= order["n"]: n += 1
    order = {"n": n, "cmd": cmd, **more}
    return wait(lambda: last()["did"] == n, 60) and last()

try:
    pi(True)
    usb_upload("checkin", erase=True); power(True); http("/test")
    time.sleep(6); check("no check-in without a pairing", not got and test()["ok"] == 0)
    st, o = fw.ask("127.0.0.1", "GET", f"/pair?port=8080&app={APP}", None, {}, 10); check("paired, with the port for check-ins", st == 200 and o["pair"] == "you", o)
    check("the first check-in", wait(lambda: got), got[-1:])
    c = last(); check("what it says", got[-1][1:3] == ("/api/v2/checkin", "application/json") and c["id"] == "esp32cam-000000" and c["fw"] == "test-1" and c["channel"] == 2
                      and c["rssi"] == -50 and c["did"] == 0 and c["sent_age_s"] == -1 and c["streams"] == 0 and c["why"] == "" and "err" not in c and "trial" not in c, c)
    g = gaps(13); check("every 3 s in the first minute", len(g) >= 3 and all(2.8 <= x <= 3.6 for x in g), g)
    http("/pretend?frames=30"); http("/pretend?sent=1"); got.clear(); wait(lambda: got); c = last()
    check("numbers of the stream", 5 < c["fps_camera"] < 80 and c["send_wait"] > 20 and c["streams"] == 1 and 0 <= c["sent_age_s"] <= 4, c)
    time.sleep(max(0, 63 - test()["up_ms"] / 1000)); wait(lambda: False, 4)
    g = gaps(34); check("every 10 s afterwards", len(g) >= 2 and all(9.8 <= x <= 10.8 for x in g), g)
    age = None; wait(lambda: False, 11); g = gaps(13); check("every 3 s while the Pi has no pictures", len(g) >= 3 and all(x < 3.7 for x in g), g)
    age = 45; g = gaps(10); check("or only old ones", len(g) >= 2 and all(x < 3.7 for x in g), g)

    for _ in range(3):
        s = socket.create_connection(("127.0.0.1", PORT81)); s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.sendall(b"GET /stream HTTP/1.0\r\n\r\n"); time.sleep(4)
        r = json.loads(http("/cut")); check("a stream that nobody takes, waiting in send(), ends at once", r[0] > 500 and r[1] < 300 and 0 <= r[2] < 300, r); s.close()

    up = test()["up_ms"]; c = do("reconnect"); check("order: join again", c and c["channel"] == 2 and "err" not in c and test()["up_ms"] > up, c)
    c = do("use", ssid="Upstairs"); ok = wait(lambda: last()["channel"] == 11); t = json.loads(http("/wifi"))
    check("order: another network, and the check-in proves it", c and ok and t["network"] == "Upstairs" and wait(lambda: json.loads(http("/wifi"))["move"]["state"] == "ok"), (c, t["move"]))
    k = len(got); wait(lambda: len(got) > k); check("signal and channel are right from the first check-in on", all((x["channel"], x["rssi"]) in ((2, -50), (11, -60)) for x in (json.loads(g[3]) for g in got)))
    c = do("use", ssid="Nobody"); check("an order that can't be done says why", c and c.get("err") == "This network is not saved on the camera", c)
    c = do("auto"); check("order: choose by itself again", c and "err" not in c and json.loads(http("/wifi"))["auto"] is True, c)
    t = test(); check("stack left after all kinds of orders", t["stack"] > 1200, t["stack"])
    order = {"n": order["n"] + 100, "cmd": "restart"}; order["n"] = int(time.time()); k = len(got)
    ok = wait(lambda: len(got) > k and last()["up_s"] < 15, 60); c = last(); time.sleep(12); t = test()
    check("order: restart, once", ok and t["up_ms"] > 12000 and order is None and "asked by the Pi" not in t["why"], (c, t))

    http("/pretend?updating=1"); time.sleep(1); g = gaps(8); check("silent during an update", not g and not got, g); http("/pretend?updating=0")
    mode = "404"; got.clear(); wait(lambda: got); at = time.time(); t = test(); got.clear(); time.sleep(40)
    u = test(); check("an older Pi without check-ins: asks once a minute, and that is no loss of contact", not got and u["lost"] == 0 and u["net"] == t["net"], u)
    check("the minute", wait(lambda: got, 30) and 58 < time.time() - at < 64, time.time() - at); mode = "ok"
    check("and finds the newer one", wait(lambda: test()["ok"] > t["ok"], 70))

    pi(False); f = test()["failed"]; time.sleep(50); t = test(); check("the program is off, the computer is there: no loss of contact", t["failed"] > f and t["lost"] == 0, t)
    pi(True); got.clear(); check("back", wait(lambda: got, 15))
    mode = "hang"; time.sleep(45); t = test(); check("the program hangs: port 80 still answers at once, no loss of contact", t["lost"] == 0, t); mode = "raw"
    for raw in (b"", b"\r\n\r\n", b"HTTP/1.1 200 OK\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 99999999\r\n\r\n{\"ok\":tru", b"x" * 5000, b"HTTP/1.1 200 OK\r\n\r\n" + b'{"do":' * 900, b"HTTP/1.1"):
        k = len(got); wait(lambda: len(got) > k, 15)
    t = test(); check("damaged answers do no harm", t["lost"] == 0 and t["up_ms"] > 100000, t); mode = "ok"

    # Nobody there: an address of the emulated network that does not answer.
    free = test()["free"]
    check("stack and memory", test()["stack"] > 900 and free > 100000, test())
    order = None; pi(False); time.sleep(14); before = len(Path(logf.name).read_bytes())
    st, o = fw.ask("127.0.0.1", "GET", "/pair?port=8080", None, {"X-From": "10.0.2.99"}, 10); check("another Pi that then vanishes", st == 200, o)
    t0 = time.time(); log = lambda: Path(logf.name).read_bytes()[before:].decode(errors="replace")
    check("nobody there: joins again after half a minute", wait(lambda: "joining again" in log(), 60) and 20 < time.time() - t0 < 60, round(time.time() - t0))
    check("then the other network", wait(lambda: "trying another network" in log(), 90) and wait(lambda: test()["net"] == "Upstairs", 15), round(time.time() - t0))
    check("then it restarts", wait(lambda: "test-1 for testcam" in log(), 300) and 280 < time.time() - t0 < 400, round(time.time() - t0))
    check("and begins again", wait(lambda: log().count("joining again") == 2, 90), test())
    print("ALL PASSED")
finally:
    power(False)
