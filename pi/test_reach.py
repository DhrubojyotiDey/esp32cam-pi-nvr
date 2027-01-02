#!/usr/bin/env python3
"""Tests "Restart connection" and "Restart camera" with a pretended camera: python3 pi/test_reach.py"""
import http.client, json, os, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE, W = Path(__file__).resolve().parent, Path(tempfile.mkdtemp())


class Board:
    """The camera: port 80 and the stream."""
    can_restart, answers, updating, started, streams, sends = True, True, False, 0.0, 0, True


class Port80(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def say(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

    def do_GET(self):
        if not Board.answers: return self.connection.close()
        if self.path == "/update":
            return self.say(200, {"id": "cam-a", "nonce": "1", "version": "motion-14", "board": "b", "uptime_s": int(time.time() - Board.started),
                                  **({"can_restart": True} if Board.can_restart else {})})
        self.say(200, {"id": "cam-a", "fw": "motion-13"})

    def do_POST(self):
        if self.path != "/restart": return self.say(404, {})
        if Board.updating: return self.say(409, {"ok": False, "error": "an update is running"})
        Board.started = time.time()
        self.say(200, {"ok": True})


class Stream(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        Board.streams += 1
        self.send_response(200); self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=f"); self.end_headers()
        try:
            while Board.sends:
                self.wfile.write(b"--f\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%s\r\n" % (len(JPG), JPG))
                time.sleep(.05)
        except OSError:
            pass


def serve(handler):
    s = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_port


BOARD, STREAM = serve(Port80), serve(Stream)
RECORDER = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)      # gets the recorder's own handler below
(W / "conf").mkdir()
(W / "conf" / "cam-a.env").write_text(f"CAM_ID=cam-a\nSTREAM_PORT={RECORDER.server_port}\nCAM_URL=http://127.0.0.1:81/stream\n")
os.environ.update(CONF_DIR=str(W / "conf"), CAMERAS_JSON=str(W / "none"), WEBAPP_STATE=str(W / "webapp.json"), ADDRESS_DIR=str(W / "address"), FW_DIR=str(W / "fw"),
                  CAM_ID="cam-a", CAM_URL=f"http://127.0.0.1:{STREAM}/stream", CAM_SCAN="0", STORAGE_DIR=str(W / "video"), VIEW_DIR=str(W / "view"), REQUIRE_MOUNT="")
sys.path.insert(0, str(HERE))
import cv2, numpy as np
import camera_address, cam_nvr, checkin, fw_update, reach, webapp

JPG = cv2.imencode(".jpg", np.full((240, 320, 3), 90, np.uint8))[1].tobytes()
fw_update.BOARD_PORT = BOARD
fw_update.record = lambda *a: None
cam_nvr.pair_camera = lambda url: None
CURRENT = cam_nvr.current_cam_url


def until(what, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return True
        time.sleep(.05)
    return False


def post(path, obj):
    c = http.client.HTTPConnection("127.0.0.1", PAGE, timeout=20)
    c.request("POST", path, json.dumps(obj), {"Content-Type": "application/json"})
    r = c.getresponse()
    return r.status, json.loads(r.read())


PAGE = serve(webapp.Handler)


class Connection(unittest.TestCase):
    def setUp(self):
        reach.CONNECT.clear(), checkin.SEEN.clear()

    def test_the_page_makes_the_recorder_open_the_stream_again(self):
        RECORDER.RequestHandlerClass = cam_nvr.Handler
        threading.Thread(target=RECORDER.serve_forever, daemon=True).start()
        threading.Thread(target=cam_nvr.capture_loop, daemon=True).start()
        self.assertTrue(until(lambda: cam_nvr.S.frames > 20))
        self.assertEqual(Board.streams, 1)
        code, r = post("/api/v2/cameras/cam-a/connect", {})
        self.assertEqual((code, r["camera"]["connect"]["state"]), (200, "running"))
        n = cam_nvr.S.frames
        self.assertTrue(until(lambda: Board.streams == 2 and cam_nvr.S.frames > n + 5, 10))
        self.assertTrue(until(lambda: reach.state("cam-a")["connect"]["state"] == "ok", 10))
        self.assertEqual(reach.state("cam-a")["connect"]["steps"], ["look", "stream"])
        Board.sends = False                                    # the camera goes away; the recorder waits longer and longer
        time.sleep(1)
        opened, cam_nvr.CAM_URL = [], "http://127.0.0.1:9/stream"
        look, cam_nvr.current_cam_url = cam_nvr.current_cam_url, lambda look=False: opened.append(time.monotonic()) or cam_nvr.CAM_URL
        self.assertTrue(until(lambda: len(opened) >= 4, 30))   # now it waits for 8 seconds
        time.sleep(.5)
        n, t = len(opened), time.monotonic()
        post("/api/v2/cameras/cam-a/refresh", {})              # the name that pages opened before this version use
        self.assertTrue(until(lambda: len(opened) > n, 3), "looks at once")
        fw_update.updating, kept = lambda cid: "sending", fw_update.updating
        self.assertTrue(until(lambda: reach.state("cam-a")["connect"]["state"] == "failed", 5), "an update ends the attempt")
        fw_update.updating = kept
        cam_nvr.STOP.set()
        cam_nvr.current_cam_url = look

    def test_a_camera_with_a_new_address(self):
        Board.answers = True
        who, cam_nvr._who_answers, cam_nvr._cam_ip = cam_nvr._who_answers, lambda ip: who(ip, BOARD), "127.0.0.9"
        search, scan = cam_nvr._search, fw_update._scan
        cam_nvr._search = lambda: self.fail("CAM_SCAN=0: the recorder doesn't search itself")
        fw_update._scan = lambda cid: camera_address.put(cid, "127.0.0.1") or {"id": cid}
        cams, fw_update.cameras = fw_update.cameras, lambda: {"cam-a": {"name": "a", "push": False, "host": "127.0.0.9", "port": "1"}}
        fw_update._HOSTS.clear()
        try:
            camera_address.put("cam-a", "127.0.0.9")               # where it was
            self.assertEqual(cam_nvr._fixed_address("127.0.0.9", True), "127.0.0.9")
            told = []
            reach.connect("cam-a", False, lambda: told.append(camera_address.get("cam-a")), lambda: 0 if told else 99)
            self.assertTrue(until(lambda: reach.state("cam-a")["connect"]["state"] == "ok", 10))
            self.assertEqual(told, ["127.0.0.1"], "found first, then the recorder is told")
            self.assertEqual(cam_nvr._fixed_address("127.0.0.9", True), "127.0.0.1")
        finally:
            cam_nvr._who_answers, cam_nvr._search, fw_update._scan, fw_update.cameras = who, search, scan, cams

    def test_a_name_that_does_not_resolve(self):
        is_cam, look, url = cam_nvr._is_cam, cam_nvr.socket.getaddrinfo, cam_nvr.CAM_URL
        cam_nvr.CAM_URL = "http://cam-a.local:81/stream"

        def fails(*a): raise OSError("no such name")
        try:
            cam_nvr.socket.getaddrinfo = lambda *a: [(0, 0, 0, "", ("10.0.0.7", 81))]
            self.assertEqual(CURRENT(True), "http://10.0.0.7:81/stream")
            self.assertEqual(camera_address.get("cam-a"), "10.0.0.7")
            cam_nvr.socket.getaddrinfo, cam_nvr._is_cam = fails, lambda ip: ip == "10.0.0.7"
            self.assertEqual(CURRENT(True), "http://10.0.0.7:81/stream", "the noted address")
            cam_nvr._is_cam = lambda ip: False
            self.assertEqual(CURRENT(True), cam_nvr.CAM_URL)
        finally:
            cam_nvr._is_cam, cam_nvr.socket.getaddrinfo, cam_nvr.CAM_URL = is_cam, look, url
            camera_address.put("cam-a", "127.0.0.1")

    def test_only_the_pi_itself_may_ask_the_recorder(self):
        class Asked:
            client_address, sent = ("192.168.0.5", 1), []
            def _send(self, *a): self.sent.append(a[0])
        before = cam_nvr.REOPEN[0]
        cam_nvr.Handler._reconnect(Asked())
        self.assertEqual((Asked.sent, cam_nvr.REOPEN[0]), ([403], before))


class Restart(unittest.TestCase):
    def setUp(self):
        Board.can_restart, Board.answers, Board.updating, Board.started = True, True, False, time.time() - 500
        reach.RESTART.clear(), reach.FAILED.clear(), reach.ANSWERS.clear(), reach.CAN.clear(), fw_update._STATE.clear()
        camera_address.put("cam-a", "127.0.0.1")
        self.now, reach.time = time.time(), type("T", (), {"time": staticmethod(lambda: self.now)})

    def tearDown(self):
        reach.time = time

    def test_restart(self):
        code, r = post("/api/v2/cameras/cam-a/restart", {})
        self.assertEqual((code, r["camera"]["restarting"]), (200, True))
        self.assertEqual(post("/api/v2/cameras/cam-a/restart", {})[0], 409)
        for after, age in ((1, .1), (5, 4), (12, 11), (20, 19)):
            self.now += after - (self.now - reach.RESTART["cam-a"]["at"])
            reach.look("cam-a", age < 10, age)
            self.assertTrue(reach.state("cam-a")["restarting"])
        reach.look("cam-a", True, .2)
        self.assertEqual({k: reach.state("cam-a")[k] for k in ("restarting", "restart_error")}, {"restarting": False, "restart_error": None})

    def test_a_restart_that_nobody_saw(self):
        post("/api/v2/cameras/cam-a/restart", {})
        self.now += 26
        reach.look("cam-a", True, .1)
        self.assertEqual(reach.state("cam-a")["restart_error"], None, "the camera's own uptime tells it")
        post("/api/v2/cameras/cam-a/restart", {})
        Board.started -= 500
        self.now += 26
        reach.look("cam-a", True, .1)
        self.assertEqual(reach.state("cam-a")["restart_error"], "The camera did not restart")

    def test_no_pictures_afterwards(self):
        post("/api/v2/cameras/cam-a/restart", {})
        for _ in range(5):
            self.now += 20
            reach.look("cam-a", False, 60)
        self.assertEqual((reach.state("cam-a")["restarting"], reach.state("cam-a")["restart_error"]), (False, "No pictures yet after the restart"))

    def test_what_cannot_be_restarted(self):
        Board.updating = True
        self.assertEqual(post("/api/v2/cameras/cam-a/restart", {}), (502, {"error": "an update is running"}))
        Board.updating, Board.can_restart = False, False
        self.assertIn("firmware can't", post("/api/v2/cameras/cam-a/restart", {})[1]["error"])
        Board.answers = False
        self.assertIn("no power or no Wi-Fi", post("/api/v2/cameras/cam-a/restart", {})[1]["error"])
        self.assertFalse(reach.RESTART)

    def test_an_offline_camera_is_asked_now_and_then(self):
        reach.look("cam-a", False, 60)
        self.assertEqual((reach.state("cam-a")["answers"], reach.state("cam-a")["can_restart"]), (True, True))
        Board.answers = False
        reach.look("cam-a", False, 62)
        self.assertTrue(reach.state("cam-a")["answers"], "not at every look")
        self.now += 11
        reach.look("cam-a", False, 73)
        self.assertIs(reach.state("cam-a")["answers"], False)
        reach.look("cam-a", True, .1)
        self.assertIsNone(reach.state("cam-a")["answers"])


if __name__ == "__main__":
    unittest.main()
