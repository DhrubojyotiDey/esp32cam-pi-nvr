#!/usr/bin/env python3
"""Tests fw_update.py against simulated cameras: python3 pi/test_fw_update.py"""
import hashlib, hmac, io, json, os, struct, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

W = Path(tempfile.mkdtemp())
(W / "conf").mkdir()
os.environ.update(CONF_DIR=str(W / "conf"), FIRMWARE_DIR=str(W / "fw"), FIRMWARE_CHECK_EVERY="9999",
                  FIRMWARE_POLL_EVERY="0.05", FIRMWARE_RESULT_WAIT="12", FIRMWARE_RESUME_WAIT="2", FIRMWARE_SEARCH_EVERY="0")
import fw_update as fw


def image(board="cam", version="v2", tag=True):
    d = bytearray(4096)
    d[0], d[23] = 0xE9, 1
    struct.pack_into("<I", d, 0x20, 0xABCD5432)
    d[0xB0:0xD0] = hashlib.sha256(f"{board}{version}".encode()).digest()
    if tag:
        t = f"ESPCAM-FIRMWARE|{board}|{version}|END\0".encode(); d[1000:1000 + len(t)] = t
    return bytes(d) + hashlib.sha256(d).digest()


class Cam:
    """behaviour: good, bad (goes back), weak (goes back because of low voltage), silent (never returns), old (no update service, redirects like the old sketch)"""
    def __init__(self, cid, ip, behaviour="good", board="cam"):
        self.cid, self.behaviour, self.board = cid, behaviour, board
        self.version, self.build, self.key, self.last, self.trial = "v1", "11" * 8, None, "none", 0
        self.boot, self.nonce, self.got = time.time() - 100, "", []
        cam = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def out(self, code, obj, **h):
                b = json.dumps(obj).encode(); self.send_response(code)
                for k, v in h.items(): self.send_header(k, v)
                self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            def do_GET(self):
                if cam.behaviour == "old":
                    if self.path == "/info": return self.out(200, {"type": "esp32cam", "id": cam.cid, "fw": "motion-6c"})
                    return self.out(302, {}, Location="http://127.0.0.1:1/")
                if cam.boot > time.time(): return self.connection.close()
                if self.path == "/info": return self.out(200, {"id": cam.cid, "reset_reason": 9 if cam.behaviour == "weak" else 3})
                cam.nonce = os.urandom(16).hex()
                if cam.trial and time.time() > cam.boot + .2: cam.trial, cam.last = 0, "ok"
                self.out(200, {"id": cam.cid, "board": cam.board, "version": cam.version, "build": cam.build, "max_size": 1 << 20,
                               "has_key": cam.key is not None, "trial": bool(cam.trial), "last": cam.last,
                               "uptime_s": int(time.time() - cam.boot), "nonce": cam.nonce})
            def do_POST(self):
                b = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/update/key":
                    if cam.key: return self.out(409, {"error": "this board already has a key"})
                    cam.key = bytes.fromhex(b.decode()); return self.out(200, {"ok": True})
                text = f"{cam.nonce}|{self.headers['X-Update-Board']}|{len(b)}|{self.headers['X-Update-Sha256']}"
                good = hmac.new(cam.key, text.encode(), hashlib.sha256).hexdigest() == self.headers["X-Update-Mac"]
                if not good or hashlib.sha256(b).hexdigest() != self.headers["X-Update-Sha256"]:
                    return self.out(403, {"ok": False, "error": "wrong key"})
                self.out(200, {"ok": True}); cam.got.append(b)
                threading.Timer(.15, cam.restart, (b,)).start()
        self.srv = ThreadingHTTPServer((ip, PORT), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        (W / "conf" / f"{cid}.env").write_text(f"CAM_ID={cid}\nCAM_URL=http://{ip}:81/stream\nSTREAM_PORT=9000\n")

    def restart(self, b):
        self.boot = time.time() + (99 if self.behaviour == "silent" else .2)
        if self.behaviour in ("bad", "weak"): self.last = "rolled_back"
        else: self.version, self.build, self.trial = fw.TAG_RE.search(b)[2].decode(), b[0xB0:0xB8].hex(), 1

    def close(self):
        self.srv.shutdown(); self.srv.server_close(); (W / "conf" / f"{self.cid}.env").unlink()


class Recorder:
    """The recorder of cam-a. picture = does it get one again after the update?"""
    def __init__(self, cam, picture=True):
        self.calls, self.paused, rec = [], False, self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def out(self, obj):
                b = json.dumps(obj).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            def do_GET(self): self.out({"recording": picture and not rec.paused, "paused": rec.paused, "last_frame_age_s": .1})
            def do_POST(self):
                s = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["seconds"]
                rec.calls.append((s > 0, len(cam.got))); rec.paused = s > 0; self.out({"ok": True})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        f = W / "conf" / f"{cam.cid}.env"; f.write_text(f.read_text().replace("9000", str(self.srv.server_port)))


import socket
with socket.socket() as s:
    s.bind(("127.0.0.1", 0)); PORT = fw.BOARD_PORT = s.getsockname()[1]
fw._scan = lambda cid: None


def call(method, path, obj=None, raw=None, headers=None):
    headers = headers if headers is not None else {"Content-Type": "application/json" if raw is None else "application/octet-stream"}
    b = raw if raw is not None else json.dumps(obj or {}).encode()
    st, _, out = fw.handle(method, "/api/v1/firmware" + path, {**headers, "Content-Length": str(len(b))}, io.BytesIO(b))
    return st, json.loads(out)


class Test(unittest.TestCase):
    def setUp(self):
        for f in (W / "fw").glob("*"): f.unlink()
        fw._JOB.clear(); fw._STATE.clear(); fw._HOSTS.clear(); self.cams = []

    def tearDown(self):
        for c in self.cams: c.close()

    def cam(self, *a, **k):
        self.cams.append(Cam(*a, **k)); return self.cams[-1]

    def finish(self):
        t = time.time()
        while fw.running() and time.time() - t < 20: time.sleep(.02)
        self.assertFalse(fw.running()); return call("GET", "")[1]["job"]

    def test_update_all(self):
        a, b = self.cam("cam-a", "127.0.0.1"), self.cam("cam-b", "127.0.0.2")
        other, old = self.cam("cam-c", "127.0.0.3", board="s3"), self.cam("cam-d", "127.0.0.4", "old")
        fw.refresh()
        f = call("POST", "/files", raw=image())[1]["file"]
        page = {c["id"]: c for c in call("GET", "")[1]["cameras"]}
        self.assertEqual(page["cam-a"]["update"], {"file": f["id"], "version": "v2", "newer": True})
        self.assertIsNone(page["cam-c"]["update"])
        self.assertIn("USB", page["cam-d"]["note"]); self.assertEqual(page["cam-d"]["version"], "motion-6c")
        self.assertEqual(call("POST", "/update", {"file": f["id"], "cameras": "all"})[0], 202)
        self.assertEqual(call("POST", "/update", {"file": f["id"], "cameras": "all"})[0], 409)
        job = self.finish()
        self.assertEqual({k: v["state"] for k, v in job["cameras"].items()}, {"cam-a": "done", "cam-b": "done"})
        self.assertEqual((a.version, b.version, other.version, len(old.got)), ("v2", "v2", "v1", 0))
        self.assertEqual(call("POST", "/update", {"file": f["id"], "cameras": "all"})[0], 409)     # nothing left to do

    def test_stops_at_first_failure(self):
        a, b = self.cam("cam-a", "127.0.0.1", "bad"), self.cam("cam-b", "127.0.0.2")
        fw.refresh(); f = call("POST", "/files", raw=image())[1]["file"]
        call("POST", "/update", {"file": f["id"], "cameras": "all"}); job = self.finish()
        self.assertEqual((job["state"], job["cameras"]["cam-a"]["state"], job["cameras"]["cam-b"]["state"]), ("failed", "failed", "skipped"))
        self.assertIn("went back to v1", job["cameras"]["cam-a"]["text"]); self.assertEqual(b.got, [])

    def test_low_voltage_is_named_and_logged(self):
        self.cam("cam-a", "127.0.0.1", "weak"); fw.refresh(); f = call("POST", "/files", raw=image())[1]["file"]
        call("POST", "/update", {"file": f["id"], "cameras": ["cam-a"]}); job = self.finish()
        self.assertIn("voltage dropped too low", job["cameras"]["cam-a"]["text"])
        lines = fw.LOG_FILE.read_text().split("--- update of cam-a to v2")[-1]
        for words in ("cam-a: sending", "s after sending: answers with v1", "last restart: 9 (low voltage)", "cam-a: failed", "--- failed after"):
            self.assertIn(words, lines)
        self.assertNotIn(json.loads((fw.DIR / "keys.json").read_text())["cam-a"], fw.LOG_FILE.read_text())

    def steps(self, behaviour="good", picture=True):
        a = self.cam("cam-a", "127.0.0.1", behaviour); r = Recorder(a, picture); fw.refresh()
        f = call("POST", "/files", raw=image())[1]["file"]; seen, step = [], fw._step
        fw._step = lambda cid, state, *x: (seen.append(state) if state not in seen else None, step(cid, state, *x))
        try: call("POST", "/update", {"file": f["id"], "cameras": ["cam-a"]}); job = self.finish()
        finally: fw._step = step; r.srv.shutdown(); r.srv.server_close()
        return r, seen, job["cameras"]["cam-a"]

    def test_recording_pauses_only_while_sending(self):
        r, seen, c = self.steps()
        self.assertEqual(seen[:3] + seen[-2:], ["pausing", "sending", "restarting", "resuming", "done"])
        self.assertEqual(r.calls, [(True, 0), (False, 1)]); self.assertEqual(c["text"], "")

    def test_recording_goes_on_after_a_failure(self):
        r, seen, c = self.steps("bad")
        self.assertEqual((c["state"], r.paused, r.calls[-1][0]), ("failed", False, False))

    def test_says_when_the_picture_is_missing(self):
        self.assertIn("no picture", self.steps(picture=False)[2]["text"])

    def test_new_version_from_github(self):
        self.cam("cam-a", "127.0.0.1"); fw.refresh(); fw._write("plans.json", {"cam": {"board": "cam", "family": "x"}})
        asked, old = [], fw.fw_build.search
        def search(p, log, above):
            asked.append(above); return ("v3", image(version="v3")) if above == "v1" else None
        fw.fw_build.search = search
        try: fw.look_for_new(); fw.look_for_new()
        finally: fw.fw_build.search = old
        self.assertEqual(asked, ["v1", "v3"])
        real = fw.fw_build.version; fw.fw_build.version = lambda f: "v1"
        try: up = call("GET", "")[1]["cameras"][0]["update"]
        finally: fw.fw_build.version = real
        self.assertEqual((up["version"], up["newer"]), ("v3", True))

    def test_camera_never_returns(self):
        self.cam("cam-a", "127.0.0.1", "silent"); fw.refresh(); f = call("POST", "/files", raw=image())[1]["file"]
        call("POST", "/update", {"file": f["id"], "cameras": ["cam-a"]}); job = self.finish()
        self.assertEqual(job["cameras"]["cam-a"]["text"], "The camera did not come back")

    def test_key_of_another_pi(self):
        a = self.cam("cam-a", "127.0.0.1"); a.key = b"x" * 32; fw.refresh()
        f = call("POST", "/files", raw=image())[1]["file"]
        self.assertFalse(call("GET", "")[1]["cameras"][0]["can_update"])
        call("POST", "/update", {"file": f["id"], "cameras": ["cam-a"]}); job = self.finish()
        self.assertIn("another Pi", job["cameras"]["cam-a"]["text"]); self.assertEqual(a.got, [])

    def test_pi_restart_while_waiting(self):
        a = self.cam("cam-a", "127.0.0.1"); fw.refresh(); info = fw.add_file(image())
        a.got.append(image()); a.restart(image())
        fw._write("job.json", {"state": "running", "started": time.time(), "finished": None, "file": info,
                               "cameras": {"cam-a": {"state": "restarting", "text": "", "percent": None}}})
        fw.start(); self.assertEqual(self.finish()["cameras"]["cam-a"]["state"], "done")
        fw._write("job.json", {**fw._JOB, "state": "running", "cameras": {"cam-a": {"state": "sending", "text": "", "percent": 5}}})
        fw.start(); self.assertIn("Pi restarted", self.finish()["cameras"]["cam-a"]["text"])

    def test_bad_files(self):
        for d, word in ((b"\xff" * 5000, "not a firmware"), (image()[:-40] + b"\0" * 40, "damaged"), (image(tag=False), "no wireless")):
            st, o = call("POST", "/files", raw=d); self.assertEqual(st, 400); self.assertIn(word, o["error"])
        self.assertEqual(call("POST", "/files", raw=b"")[0], 413)
        self.assertEqual(call("GET", "")[1]["files"], [])

    def test_other_web_sites_are_refused(self):
        """A form or script of another site can only send these types without asking the Pi first."""
        for t in ("text/plain", "multipart/form-data; boundary=x", "application/x-www-form-urlencoded", ""):
            self.assertEqual(call("POST", "/files", raw=image(), headers={"Content-Type": t})[0], 415, t)
            for path in ("/files/delete", "/update"):
                self.assertGreaterEqual(call("POST", path, {}, headers={"Content-Type": t})[0], 400, t)
        self.assertEqual(call("GET", "")[1]["files"], [])

    def test_file_list(self):
        ids = [call("POST", "/files", raw=image(version=f"v{i}"))[1]["file"]["id"] for i in range(7)]
        self.assertEqual([f["id"] for f in call("GET", "")[1]["files"]], ids[::-1])      # all stay until the person deletes them
        self.assertEqual(call("POST", "/files/delete", {"file": "../../x"})[0], 404)
        self.assertEqual(call("POST", "/files/delete", {"file": ids[6]})[0], 200)
        self.assertEqual(len(list((W / "fw").glob("*.bin"))), 6)


if __name__ == "__main__":
    unittest.main()
