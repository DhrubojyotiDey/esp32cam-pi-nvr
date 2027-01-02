"""A pretend camera with saved Wi-Fi networks, for test_wifi_networks.py, test_checkin.py and for trying the page without a board.
It answers like firmware/common/wifi_networks.h, at one local address per network. With knock() it also reports to the Pi."""
import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs


class Camera:
    def __init__(self, cid, port, air, network, fw="s3-2.0", join=0.2, trial=20):
        """air: {network: (address, password, signal)}. A network without an address is one where the Pi can't reach it."""
        self.id, self.port, self.air, self.fw, self.join, self.trial = cid, port, air, fw, join, trial
        self.saved = [{"ssid": network, "pass": air[network][1], "last": "ok"}]
        self.now, self.fixed, self.scan_until, self.found_at = network, "", 0, 0
        self.move = {"state": "none", "why": "new", "auto": False, "to": ""}
        self.old = fw in ("s3-1.8", "motion-11")
        self.requests, self.servers, self.orders = [], [], []
        self.can_restart, self.started, self.did, self.err, self.open = True, time.time() - 1000, 0, "", True
        self.rejoined = self.restarted = lambda: None      # what a test does when that has happened
        for ssid, (host, _, _) in air.items():
            if host:
                self.serve(ssid, host)

    def serve(self, ssid, host):
        cam = self

        class Web(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def say(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                if cam.now != ssid:                 # the camera is not at this address
                    self.close_connection = True
                    return self.connection.close()
                cam.requests.append((self.command, self.path, time.time()))
                if cam.move["state"] == "checking":
                    cam.reached.set()
                if self.path == "/info":
                    return self.say(200, {"type": "esp32cam", "id": cam.id, "fw": cam.fw})
                if self.path == "/update" and not cam.old:
                    return self.say(200, {"id": cam.id, "nonce": "1", "version": cam.fw, "board": "esp32s3cam", "can_restart": cam.can_restart, "uptime_s": int(time.time() - cam.started)})
                if self.path == "/restart" and self.command == "POST" and cam.can_restart:
                    self.say(200, {"ok": True})
                    return cam.obey("restart")
                if self.path == "/status":
                    return self.say(200, {"id": cam.id, "fw": cam.fw, "rssi": cam.air[ssid][2]})
                if self.path != "/wifi" or cam.old:
                    return self.say(404 if cam.fw.startswith("s3") else 302, {})
                if self.command == "GET":
                    return self.say(200, cam.state())
                error = cam.command({k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()})
                self.say(409 if error else 200, {"ok": False, "error": error} if error else {"ok": True})
            do_GET = do_POST = answer
        s = ThreadingHTTPServer((host, self.port), Web)
        s.daemon_threads = True
        self.servers.append(s)
        threading.Thread(target=s.serve_forever, args=(0.05,), daemon=True).start()

    def knock(self, pi, every=0.3):
        """Reports to the Pi from now on, like firmware from motion-16 and s3-2.7 on."""
        def loop():
            while self.open:
                try:
                    self.report(pi)
                except (OSError, http.client.HTTPException, ValueError, KeyError):
                    pass
                time.sleep(every)
        threading.Thread(target=loop, daemon=True).start()

    def report(self, pi):
        host = self.now and self.air[self.now][0]
        if not host:
            return
        c = http.client.HTTPConnection(pi, timeout=4, source_address=(host, 0))
        c.request("POST", "/api/v2/checkin", json.dumps({"id": self.id, "fw": self.fw, "up_s": int(time.time() - self.started), "rssi": self.air[self.now][2],
                                                         "did": self.did, **({"err": self.err} if self.err else {})}), {"Content-Type": "application/json"})
        do = json.loads(c.getresponse().read()).get("do")
        c.close()
        if do and do["n"] != self.did:
            self.did, self.err = do["n"], ""
            if do["cmd"] in ("use", "auto"):
                self.err = (self.command({"do": do["cmd"], "ssid": do.get("ssid")}) if do["cmd"] == "auto" or self.get(do.get("ssid")) else "This network is not saved on the camera") or ""
            else:
                self.obey(do["cmd"])

    def obey(self, cmd):
        """Gone for a moment, then back."""
        def work():
            was, self.now = self.now, None
            time.sleep(self.join)
            if cmd == "restart":
                self.started = time.time()
            self.now = was
            (self.restarted if cmd == "restart" else self.rejoined)()
        self.orders.append(cmd)
        threading.Thread(target=work, daemon=True).start()

    def close(self):
        self.open = False
        for s in self.servers:
            s.shutdown()
            s.server_close()

    def state(self):
        scanning = time.time() < self.scan_until
        return {"id": self.id, "online": True, "rssi": self.air[self.now][2], "channel": 11, "max": 5, "auto": not self.fixed, "network": self.now,
                "fixed": self.fixed, "move": self.move, "saved": [{"ssid": n["ssid"], "last": n["last"], "open": not n["pass"]} for n in self.saved],
                "scanning": scanning, "scan_age_s": int(time.time() - self.found_at) if self.found_at else -1,
                "found": [{"ssid": s, "rssi": r, "open": not p} for s, (_, p, r) in self.air.items() if r] if self.found_at and not scanning else []}

    def get(self, ssid):
        return next((n for n in self.saved if n["ssid"] == ssid), None)

    def command(self, f):
        n = self.get(f.get("ssid"))
        if f["do"] == "scan":
            self.scan_until = self.found_at = time.time() + 1
        elif f["do"] == "auto":
            self.fixed = ""
        elif f["do"] == "forget":
            if not n or n["ssid"] == self.now:
                return "The camera is using this network. Switch to another one first"
            self.saved.remove(n)
        elif f["do"] == "add":
            if len(self.saved) >= 5 and not n:
                return "The camera has no room for another network. Delete one first"
            if n:
                self.saved.remove(n)
            n = {"ssid": f["ssid"], "pass": f["pass"], "last": "new"}
            self.saved.append(n)
        if f["do"] == "use" or f.get("use") == "1":
            self.fixed = n["ssid"]
            self.move = {"state": "joining", "why": "new", "auto": False, "to": n["ssid"]}
            threading.Thread(target=self.go, args=(n,), daemon=True).start()

    def go(self, n):
        was, (host, password, _) = self.now, self.air.get(n["ssid"], (None, None, 0))
        time.sleep(0.2)
        self.now = None                             # off the air
        time.sleep(self.join)
        why = "missing" if password is None else "password" if password != n["pass"] else "no_pi"
        if why == "no_pi":
            self.move["state"], self.reached = "checking", threading.Event()
            self.now = n["ssid"]
            if self.reached.wait(self.trial):
                why = "ok"
        n["last"] = why
        if why != "ok":
            self.now, self.fixed = was, ""
        self.move = {**self.move, "state": "ok" if why == "ok" else "failed", "why": why}
