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
        self.failed = None      # what a board from s3-2.6 on says about its failed trial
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
                               "uptime_s": int(time.time() - cam.boot), "nonce": cam.nonce, **({"failed": cam.failed} if cam.failed else {})})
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

    def test_board_says_why(self):
        for failed, says in (("v2: no Wi-Fi, reason 201, -81 dBm", "could not join the Wi-Fi (signal -81 dBm), so the camera went back to v1. Move"),
                             ("v2: no Wi-Fi, reason 201, not in range", "not in range, so the camera went back to v1"),
                             ("v2: no pictures", "ribbon cable"), ("v2: the Pi did not reach this board", "did not reach it"),
                             ("restarted during the trial, reset reason 4", "restarted by itself"), ({"x": 1}, "restarted by itself")):
            with self.subTest(failed=failed):
                a = self.cam("cam-a", "127.0.0.1", "bad"); a.failed = failed
                fw.refresh(); f = call("POST", "/files", raw=image())[1]["file"]
                call("POST", "/update", {"file": f["id"], "cameras": "all"}); job = self.finish()
                self.assertIn(says, job["cameras"]["cam-a"]["text"])
                self.tearDown(); self.setUp()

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

    # ---- versions: what is offered, the history, "Check for updates"
    def one(self, cid="cam-a"):
        return next(c for c in call("GET", "")[1]["cameras"] if c["id"] == cid)

    def add(self, version, build=None):
        d = image(version=version)
        if build:
            d = bytearray(d[:-32]); d[0xB0:0xD0] = hashlib.sha256(build).digest(); d = bytes(d) + hashlib.sha256(d).digest()
        return call("POST", "/files", raw=d)[1]["file"]["id"]

    def github(self, answer):
        """Replaces the search. answer = (version, file), None (nothing newer) or text of an error"""
        asked, old = [], fw.fw_build.search
        def search(p, log, above):
            asked.append(above)
            if isinstance(answer, str): log(answer); return None
            return answer if answer and fw.fw_build.number(answer[0]) > fw.fw_build.number(above) else None
        fw.fw_build.search = search; self.addCleanup(setattr, fw.fw_build, "search", old); return asked

    def test_only_newer_versions_are_offered(self):
        a = self.cam("cam-a", "127.0.0.1"); a.version, a.build = "v10", image(version="v10")[0xB0:0xB8].hex(); fw.refresh()
        same, other, older = self.add("v10"), self.add("v10", b"other"), self.add("v9")
        c = self.one(); self.assertIsNone(c["update"])
        self.assertEqual({x["file"]: x["running"] for x in c["stored"]}, {same: True, other: False, older: False})
        self.assertEqual(c["stored"][-1]["version"], "v9")
        self.assertEqual(call("POST", "/update", {"file": older, "cameras": "all"})[0], 409)
        new = self.add("v11"); self.add("v2")                                          # added later, but older
        c = self.one(); self.assertEqual(c["update"], {"file": new, "version": "v11", "newer": True})
        self.assertEqual([x["version"] for x in c["stored"]], ["v11", "v10", "v10", "v9", "v2"])
        self.assertEqual(call("POST", "/update", {"file": older, "cameras": ["cam-a"]})[0], 202)      # going back on purpose
        self.finish(); self.assertEqual((a.version, self.one()["version"]), ("v9", "v9"))

    def test_history(self):
        a = self.cam("cam-a", "127.0.0.1"); fw.refresh(); fw.refresh()
        f = self.add("v2"); call("POST", "/update", {"file": f, "cameras": ["cam-a"]}); self.finish(); fw.refresh()
        a.behaviour = "bad"; f = self.add("v3"); call("POST", "/update", {"file": f, "cameras": ["cam-a"]}); self.finish(); fw.refresh()
        what = lambda: [(h["version"], h["how"]) for h in self.one()["history"]]
        self.assertEqual(what(), [("v3", "failed"), ("v2", "update"), ("v1", "seen")])
        c = self.one(); self.assertEqual((c["version"], c["since"]), ("v2", c["history"][1]["at"])); self.assertTrue(c["history"][0]["text"])
        a.version, a.build = "v5", "55" * 8; fw.refresh()                              # by USB
        a.trial, a.version, a.boot = 1, "v6", time.time() + .3; time.sleep(.35); fw.refresh()       # not kept yet
        self.assertEqual(what()[0], ("v5", "seen")); a.trial, a.version = 0, "v5"
        fw._STATE.clear(); fw.start(); fw.refresh()
        self.assertEqual(what(), [("v5", "seen"), ("v3", "failed"), ("v2", "update"), ("v1", "seen")])
        a.boot = time.time() + 99; fw.refresh(); c = self.one()
        self.assertEqual((c["online"], c["version"], c["board"], c["update"]), (False, "v5", "cam", None)); self.assertTrue(c["since"])

    def test_history_of_late_and_interrupted_updates(self):
        a = self.cam("cam-a", "127.0.0.1"); fw.refresh()
        fw._note("cam-a", "v2", "cam", "", "failed", "The camera did not come back"); a.version, a.build = "v2", "22" * 8; fw.refresh()
        self.assertEqual(self.one()["history"][0]["how"], "update")
        fw._write("job.json", {"state": "running", "started": 1, "finished": None, "file": {"id": "x", "board": "cam", "version": "v3"},
                               "cameras": {"cam-a": {"state": "sending", "text": "", "percent": 5}}})
        fw.start(); h = self.one()["history"][0]
        self.assertEqual((h["version"], h["how"]), ("v3", "failed")); self.assertIn("restarted", h["text"])
        (fw.DIR / "versions.json").write_text("[]"); fw.refresh(); self.assertEqual(self.one()["history"][0]["version"], "v2")
        (fw.DIR / "versions.json").write_text('{"cam'); fw.refresh(); self.assertEqual(self.one()["version"], "v2")

    def test_history_from_the_log(self):
        old, fw.LOG_FILE = fw.LOG_FILE, W / "old.log"; self.addCleanup(setattr, fw, "LOG_FILE", old)
        fw.LOG_FILE.write_text("""2026-12-27 08:20:00 --- setup of cam-a to v1 (cam). Pi: load 3.0, 60 C
2026-12-27 08:20:09 cam-a: 6 s after sending: answers with v1.1, on trial: True, last update: trial, up for 3 s
2026-12-27 08:20:20 cam-a: resuming 
2026-12-27 08:20:22 cam-a: done 
2026-12-27 08:20:22 --- done after 22 s. Pi: load 3.0, 60 C
2026-12-27 09:00:00 --- update of cam-a, cam-b, cam-c to v2 (cam). Pi: load 3.0, 60 C
2026-12-27 09:01:00 cam-a: done 
2026-12-27 09:01:01 cam-b: sending 
2026-12-27 09:01:30 cam-b: failed The connection broke while sending
2026-12-27 09:01:30 --- failed after 90 s. Pi: load 3.0, 60 C
2026-12-27 09:05:00 --- update of cam-a to v2 (cam). Pi: load 3.0, 60 C
2026-12-27 09:05:09 cam-a: done Already had this version
""")
        fw._from_log(); v = fw._versions()["cameras"]
        self.assertEqual([(h["version"], h["how"]) for h in v["cam-a"]["history"]], [("v2", "update"), ("v1.1", "setup")])
        self.assertEqual((v["cam-b"]["history"][0]["how"], v["cam-b"].get("version"), "cam-c" in v), ("failed", None, False))
        self.assertEqual(v["cam-a"]["since"], time.mktime((2026, 12, 27, 9, 1, 0, 0, 0, -1)))
        a = self.cam("cam-a", "127.0.0.1"); a.version = "v2"; fw.refresh(); fw._from_log()       # the same version: nothing new to note
        self.assertEqual((len(self.one()["history"]), fw._versions()["cameras"]["cam-a"]["build"]), (2, a.build))

    def test_check_for_updates(self):
        a = self.cam("cam-a", "127.0.0.1"); check = lambda cid="cam-a": call("POST", "/check", {"camera": cid})
        self.github(None); st, out = check()
        self.assertEqual((st, out["github"], out["cameras"][0]["update"]), (200, True, None)); at = out["cameras"][0]["checked"]; self.assertTrue(at)
        self.github("GitHub /git/trees/main?recursive=1: <urlopen error timed out>"); st, out = check()
        self.assertEqual((st, out["github"], out["cameras"][0]["checked"]), (200, False, at))
        self.github("GitHub /git/trees/gone?recursive=1: HTTP Error 404: Not Found"); self.assertTrue(check()[1]["github"])
        self.github(("v3", image(version="v3"))); up = check()[1]["cameras"][0]["update"]; self.assertEqual(up["version"], "v3")
        call("POST", "/files/delete", {"file": up["file"]}); fw._write("plans.json", {"cam": {"board": "cam", "family": "x"}})
        real = fw.fw_build.version; fw.fw_build.version = lambda f: "v1"; self.addCleanup(setattr, fw.fw_build, "version", real)
        fw.look_for_new(); self.assertIsNone(self.one()["update"])                       # deleted stays deleted
        self.assertEqual(check()[1]["cameras"][0]["update"]["version"], "v3")            # until somebody asks
        a.boot = time.time() + 99; st, out = check(); self.assertEqual(st, 503); self.assertIn("offline", out["error"])
        self.assertEqual((check("nope")[0], check(["cam-a"])[0]), (404, 404))
        fw._JOB.update(state="running", cameras={"cam-a": {"state": "sending"}}, file={"id": "x"}); self.assertEqual(check()[0], 409); fw._JOB.clear()

    def test_check_of_cameras_without_wireless_updates(self):
        asked = self.github(None); self.cam("cam-d", "127.0.0.4", "old"); push = W / "conf" / "push.env"
        push.write_text("CAM_ID=push\nPUSH_MODE=1\nSTREAM_PORT=9001\n"); self.addCleanup(push.unlink)
        self.cam("cam-n", "127.0.0.5", board="starter-esp32")
        for cid, word in (("cam-d", "USB"), ("push", "USB"), ("cam-n", "Add camera assets")):
            st, out = call("POST", "/check", {"camera": cid}); self.assertEqual(st, 400); self.assertIn(word, out["error"])
        self.assertEqual(asked, []); self.assertEqual(self.one("cam-n")["history"], [])

    def test_maixduino_pushes_its_pictures_and_still_takes_updates(self):
        """The MaixDuino has no stream server for the recorder, but from maixlink-2 on its ESP32 answers /update.
        It is asked only once the hub has noted where its pictures come from (camera_address), never by a search."""
        import camera_address
        camera_address.DIR = W / "addr"
        m = self.cam("maixduino-gc0328", "127.0.0.6", board="maixduino")
        f = W / "conf" / "maixduino-gc0328.env"
        f.write_text("CAM_ID=maixduino-gc0328\nPUSH_MODE=1\nSTREAM_PORT=9002\n")
        fw.refresh()
        self.assertIn("USB", self.one("maixduino-gc0328")["note"])          # address not known yet
        self.assertEqual(call("POST", "/check", {"camera": "maixduino-gc0328"})[0], 400)
        camera_address.put("maixduino-gc0328", "127.0.0.6")
        fw.refresh()
        page = self.one("maixduino-gc0328")
        self.assertTrue(page["can_update"], page["note"])
        self.assertIsNotNone(m.key)                                          # paired for updates
        fid = call("POST", "/files", raw=image("maixduino", "maixlink-3"))[1]["file"]["id"]
        self.assertEqual(self.one("maixduino-gc0328")["update"]["version"], "maixlink-3")
        self.assertEqual(call("POST", "/update", {"file": fid, "cameras": ["maixduino-gc0328"]})[0], 202)
        job = self.finish()
        self.assertEqual(job["cameras"]["maixduino-gc0328"]["state"], "done", job)
        self.assertEqual(m.version, "maixlink-3")
        (W / "addr" / "maixduino-gc0328").unlink()
        fw._HOSTS.clear()
        fw.refresh()
        self.assertEqual(self.one("maixduino-gc0328")["note"], "Offline")   # it ran maixlink-3: silent means off, not USB-only

    def maixduino(self):
        import camera_address
        camera_address.DIR = W / "addr"
        self.addCleanup(lambda: [p.unlink() for p in (W / "addr").glob("*")])   # the next test starts with no address known
        m = self.cam("maixduino-gc0328", "127.0.0.6", board="maixduino")
        (W / "conf" / "maixduino-gc0328.env").write_text("CAM_ID=maixduino-gc0328\nPUSH_MODE=1\nSTREAM_PORT=9002\n")
        return m, camera_address

    def test_maixduino_with_wireless_updates_is_offline_not_usb_only(self):
        """Once it reported maixlink-2, a silent MaixDuino is "Offline" (503 on check), not "USB only"."""
        m, addr = self.maixduino()
        m.version = "maixlink-2"
        addr.put("maixduino-gc0328", "127.0.0.6")
        fw.refresh()
        self.assertTrue(self.one("maixduino-gc0328")["can_update"])
        addr.put("maixduino-gc0328", "127.0.0.250")                          # switched off: nothing answers there
        fw._HOSTS.clear()
        fw.refresh()
        self.assertEqual(self.one("maixduino-gc0328")["note"], "Offline")
        self.assertEqual(call("POST", "/check", {"camera": "maixduino-gc0328"})[0], 503)
        (W / "addr" / "maixduino-gc0328").unlink()                          # the hub forgot its address too
        fw.refresh()
        self.assertEqual(self.one("maixduino-gc0328")["note"], "Offline")
        self.assertEqual(call("POST", "/check", {"camera": "maixduino-gc0328"})[0], 503)

    def test_maixduino_failure_names_its_camera_program_not_the_power(self):
        m, addr = self.maixduino()
        addr.put("maixduino-gc0328", "127.0.0.6")
        fw.refresh()
        m.behaviour = "bad"                                                  # back to the old version at once
        fid = call("POST", "/files", raw=image("maixduino", "maixlink-3"))[1]["file"]["id"]
        call("POST", "/update", {"file": fid, "cameras": ["maixduino-gc0328"]})
        c = self.finish()["cameras"]["maixduino-gc0328"]
        self.assertEqual(c["state"], "failed", c)
        self.assertIn("camera program", c["text"])
        self.assertNotIn("power", c["text"])

    def test_maixduino_is_never_looked_up_by_name(self):
        """A push camera is asked only at the addresses the Pi knows, never at its env host or <id>.local."""
        m, addr = self.maixduino()
        asked = []
        real = fw._is
        fw._is = lambda cid, host, **k: (asked.append(host), real(cid, host, **k))[1]
        try:
            fw.refresh()
            addr.put("maixduino-gc0328", "127.0.0.6")
            fw.refresh()
        finally:
            fw._is = real
        self.assertEqual(set(asked), {"127.0.0.6"})


if __name__ == "__main__":
    unittest.main()
