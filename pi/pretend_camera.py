"""A pretend camera with saved Wi-Fi networks, for test_wifi_networks.py and for trying the page without a board.
It answers like firmware/common/wifi_networks.h, at one local address per network."""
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
        self.requests, self.servers = [], []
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

    def close(self):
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
