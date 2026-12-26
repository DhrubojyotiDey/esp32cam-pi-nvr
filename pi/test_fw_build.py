#!/usr/bin/env python3
"""Tests fw_build.py, and how fw_update.py uses it: python3 pi/test_fw_build.py
GitHub, the compilers and the camera are pretended. A real build: install_builder.sh, then the wizard."""
import base64, json, os, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

T = Path(tempfile.mkdtemp())
os.environ.update(BUILD_ROOT=str(T / "tools"), BUILD_QUEUE=str(T / "queue"), BUILD_DIRECT="1", FIRMWARE_REPO="me/cams", FIRMWARE_BRANCHES="work")
sys.path.insert(0, str(Path(__file__).parent))
import fw_build as fb
from test_fw_update import W, Cam, call, fw, image

MB = 1 << 20
S3 = {"family": "ESP32-S3", "flash": 16 * MB, "psram": 8 * MB - 999, "max_size": 0x640000}
CAM = {"family": "ESP32", "flash": 4 * MB, "psram": 4 * MB - 9999, "max_size": 0x1E0000}
AI = "AI-Thinker ESP32-CAM"
HUB = {"tree": {}, "release": {}, "asked": []}                    # branch -> {path: bytes}; file name -> bytes


class GitHub(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        p, here = self.path.split("?")[0], f"http://127.0.0.1:{self.server.server_port}"
        HUB["asked"].append(p)
        out = None
        if p == "/repos/me/cams": out = {"default_branch": "main"}
        elif p == "/repos/me/cams/releases":
            out = [{"assets": [{"name": n, "browser_download_url": f"{here}/file/{n}"} for n in HUB["release"]]}]
        elif p.startswith("/repos/me/cams/git/trees/"):
            b = p.rsplit("/", 1)[1]
            if b in HUB["tree"]: out = {"tree": [{"type": "blob", "path": n, "url": f"{here}/blob/{b}/{n}"} for n in HUB["tree"][b]]}
        elif p.startswith("/blob/"):
            _, _, b, n = p.split("/", 3); out = {"content": base64.encodebytes(HUB["tree"][b][n]).decode()}
        data = HUB["release"].get(p[6:]) if p.startswith("/file/") else json.dumps(out).encode() if out else None
        self.send_response(200 if data else 404); self.end_headers(); self.wfile.write(data or b"{}")


hub = ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
threading.Thread(target=hub.serve_forever, daemon=True).start()
fb.GITHUB = f"http://127.0.0.1:{hub.server_port}"


class Plans(unittest.TestCase):
    def test_the_same_hardware_always_gets_the_same_name(self):
        for hw, wiring, board in ((S3, "ESP32-S3 camera board", "esp32s3-16m-o8-7f005e"), (CAM, AI, "esp32-cam-6ecca0"),
                                  ({**CAM, "flash": 8 * MB, "psram": 8 * MB}, AI, "esp32-cam-6ecca0"),
                                  ({**S3, "flash": 8 * MB, "psram": 2 * MB, "max_size": 0x3E0000}, "ESP32-S3-CAM-LCD", "esp32s3-8m-q2-8d623c")):
            p = fb.plan(hw, wiring)
            self.assertEqual(p["board"], board)
            self.assertRegex(p["board"], fw.ID_RE)
        self.assertFalse(p["detect"])
        self.assertIn("without person detection", p["text"])

    def test_boards_that_cannot_run_it(self):
        for hw, why in (({**CAM, "psram": 0}, "PSRAM"), ({**S3, "max_size": 0x1E0000}, "room"), ({**S3, "family": "ESP32-C3"}, "C3")):
            with self.assertRaisesRegex(fb.Failed, why):
                fb.plan(hw, "ESP32-S3 camera board" if "S3" in hw["family"] else AI)

    def test_newer(self):
        self.assertGreater(fb.number("motion-10"), fb.number("motion-9"))
        self.assertGreater(fb.number("s3-1.10"), fb.number("s3-1.9"))

    def test_the_file_for_the_compiler(self):
        own = dict(zip(fb.PINS, (-1, -1, 21, 26, 27, 35, 34, 39, 36, 19, 18, 5, 4, 25, 23, 22)))
        p = fb.plan(CAM, fb.OWN, own)
        b = fb.Build("k", p)
        b.files(b.folder, T / "copy")
        text = (T / "copy" / "build_config.h").read_text()
        self.assertIn(f'#define BUILD_BOARD  "{p["board"]}"', text)
        self.assertIn('#define BUILD_WIRING {"Own pins", -1, -1, 21, 26, 27, 35, 34, 39, 36, 19, 18, 5, 4, 25, 23, 22}', text)
        dates = {f: f.stat().st_mtime_ns for f in (T / "copy").iterdir()}
        (T / "copy" / "left-over.h").write_text("x")
        fb.Build("k", fb.plan(CAM, AI)).files(b.folder, T / "copy")
        self.assertEqual({f.name for f in (T / "copy").iterdir() if dates.get(f) != f.stat().st_mtime_ns}, {"build_config.h"})


class Getting(unittest.TestCase):
    """A new board that asks for firmware made for it."""
    def setUp(self):
        for d in (W / "fw", T / "queue"):
            for f in d.glob("*") if d.is_dir() else []: f.unlink()
        fw._JOB.clear(); fw._STATE.clear(); fw._HOSTS.clear()
        HUB.update(tree={"main": {}}, release={}, asked=[])
        self.p = fb.plan(CAM, AI)
        self.v = fb.version("ESP32")
        self.states, step = [], fw._step

        def note(cid, state, text="", percent=None):
            if not self.states or self.states[-1] != state: self.states.append(state)
            step(cid, state, text, percent)
        fw._step = note
        self.addCleanup(lambda: setattr(fw, "_step", step))
        self.builder(None)
        self.cam = Cam("cam-n", "127.0.0.1", board="starter-esp32")
        self.addCleanup(self.cam.close)

    def builder(self, make, ready=True):
        """make(key) plays the service: it returns the .bin, or raises Failed."""
        self.built = []

        def start(*a, **k):
            r = fb._read(fb.QUEUE / "request.json"); (fb.QUEUE / "request.json").unlink()
            self.built.append(r["key"])

            def work():
                st = {"key": r["key"], "state": "running", "text": "", "percent": 40, "time": time.time()}
                fb._write(fb.QUEUE / "status.json", st); time.sleep(1.2)
                try:
                    (fb.QUEUE / (r["key"] + ".bin")).write_bytes(make(r["key"])); st["state"] = "done"
                except fb.Failed as e: st.update(state="failed", text=str(e))
                fb._write(fb.QUEUE / "status.json", {**st, "time": time.time()})
            threading.Thread(target=work, daemon=True).start()
        fb.subprocess.Popen, kept = start, (fb.subprocess.Popen, fb.ready)
        fb.ready = lambda: ready
        self.addCleanup(lambda: (setattr(fb.subprocess, "Popen", kept[0]), setattr(fb, "ready", kept[1])))

    def bin(self, version=None, board=None):
        d = bytearray(image(board or self.p["board"], version or self.v)); d[12] = 0      # chip: ESP32
        return bytes(d[:-32]) + fw.hashlib.sha256(d[:-32]).digest()

    def go(self):
        fw.start_setup(self.p, "cam-n", {"name": "Gate", "push": False, "host": "127.0.0.1"}, {"name": "Gate", "settings": {}})
        t = time.time()
        while fw.running() and time.time() - t < 20: time.sleep(.02)
        return fw.overview()["job"]["cameras"]["cam-n"]

    def test_builds_when_there_is_none_and_keeps_it(self):
        self.builder(lambda key: self.bin())
        r = self.go()
        self.assertEqual((r["state"], r["name"], self.cam.version), ("done", "Gate", self.v), r)
        self.assertEqual(self.states[:4], ["searching", "building", "sending", "restarting"])
        self.assertEqual(self.built, [f"esp32-cam-6ecca0_{self.v}"])
        self.assertEqual([f["made_for"] for f in fw.overview()["files"]], ["ESP32, " + AI])
        self.cam.version, self.cam.build, self.cam.board, self.states[:] = "s", "22" * 8, "starter-esp32", []
        self.cam.boot = time.time() - 100
        self.assertEqual(self.go()["state"], "done")                             # the second board: straight from the Pi
        self.assertEqual((self.states[0], len(self.built)), ("sending", 1))

    def test_takes_the_newest_from_github(self):
        n = "esp32-cam-6ecca0_"
        HUB["tree"] = {"main": {"a/" + n + "motion-1.bin": self.bin("motion-1"), "x/other_motion-99.bin": b"x"},
                       "work": {"b/" + n + "motion-20.bin": self.bin("motion-20")}}
        HUB["release"] = {n + "motion-100.bin": self.bin("motion-100")}
        self.assertEqual((self.go()["state"], self.cam.version, self.built), ("done", "motion-100", []))

    def test_builds_when_github_has_only_old_wrong_or_broken_files(self):
        n = "esp32-cam-6ecca0_"
        self.builder(lambda key: self.bin())
        for files in ({n + "motion-1.bin": self.bin("motion-1")}, {n + "motion-50.bin": self.bin("motion-50", "esp32-cam-000000")},
                      {n + "motion-50.bin": self.bin("motion-50")[:-9]}):
            for f in (W / "fw").glob("*"): f.unlink()
            fw._write("keys.json", {"cam-n": self.cam.key.hex()} if self.cam.key else {})
            HUB["tree"], self.built[:], self.cam.build, self.cam.boot = {"main": files}, [], "22" * 8, time.time() - 100
            self.assertEqual((self.go()["state"], len(self.built)), ("done", 1), files.keys())

    def test_failures_leave_the_board_alone(self):
        def fail(key): raise fb.Failed("The Pi could not build the firmware")
        self.builder(fail)
        r = self.go()
        self.assertEqual((r["state"], r["text"], self.cam.got), ("failed", "The Pi could not build the firmware", []))
        self.builder(None, ready=False)
        self.assertIn("build tools are not installed", self.go()["text"])

    def test_goes_on_after_the_web_app_restarted(self):
        self.builder(lambda key: self.bin())
        fw._begin(["cam-n"], fw._planned(self.p), extra={"cam-n": {"name": "", "push": False, "host": "127.0.0.1"}}, setup={"name": "", "settings": {}})
        t = time.time()
        saved = {}
        while saved.get("cameras", {}).get("cam-n", {}).get("state") != "building" and time.time() - t < 5:
            time.sleep(.01); saved = fw._read("job.json", {})
        while fw.running(): time.sleep(.02)
        self.assertEqual(saved["cameras"]["cam-n"]["state"], "building")
        self.cam.build, self.cam.version, self.cam.boot = "22" * 8, "s", time.time() - 100; fw._write("job.json", saved)
        fw.start(); time.sleep(.1)
        while fw.running(): time.sleep(.02)
        self.assertEqual((fw._JOB["state"], self.cam.version), ("done", self.v))

    def test_an_installed_camera_can_get_the_next_version(self):
        self.builder(lambda key: self.bin())
        self.go()
        self.cam.board = self.p["board"]; kept = fb.version; fb.version = lambda family: "motion-77"
        self.addCleanup(lambda: setattr(fb, "version", kept))
        fw.refresh()
        up = fw.overview()["cameras"][0]["update"]
        self.assertEqual(up, {"file": "build:esp32-cam-6ecca0", "version": "motion-77"})
        self.builder(lambda key: self.bin("motion-77"))
        self.assertEqual(call("POST", "/password", {"password": "secret1"})[0], 200)
        self.assertEqual(call("POST", "/update", {"file": up["file"], "cameras": ["cam-n"]})[0], 202)
        while fw.running(): time.sleep(.02)
        self.assertEqual((fw._JOB["state"], self.cam.version, self.built), ("done", "motion-77", ["esp32-cam-6ecca0_motion-77"]))


if __name__ == "__main__":
    unittest.main()
