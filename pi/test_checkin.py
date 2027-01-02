#!/usr/bin/env python3
"""The cameras report to the Pi and take its orders: python3 pi/test_checkin.py   (pretend cameras on 127.0.0.x, no board needed)"""
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

W = Path(tempfile.mkdtemp())
(W / "conf").mkdir()
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    PORT = s.getsockname()[1]
os.environ.update(CONF_DIR=str(W / "conf"), FIRMWARE_DIR=str(W / "fw"), FIRMWARE_BUNDLED=str(W / "none"), WEBAPP_STATE=str(W / "webapp.json"), ADDRESS_DIR=str(W / "address"),
                  CAMERA_LOG=str(W / "camera.log"), BOARD_PORT=str(PORT), FIRMWARE_SEARCH_EVERY="0", STORAGE_DIR=str(W / "video"))
sys.path.insert(0, str(Path(__file__).parent))
import camera_address
import checkin
import fw_update as fw
import reach
import webapp
import wifi_networks as wifi
from pretend_camera import Camera

A, B, C, DOOR = "esp32cam-aaaaaa", "esp32cam-bbbbbb", "esp32cam-cccccc", "doorbell-1"
PASS = "correct horse 9"


def until(what, most=20):
    end = time.time() + most
    while time.time() < end:
        if what():
            return True
        time.sleep(0.05)
    return False


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        wifi.EVERY_MOVE, wifi.SEARCH_AFTER, wifi.SEARCH_EVERY = 0.1, 0.5, 0.5
        fw._scan = lambda cid: None                # the camera's own report must be enough
        if not any(t.name == "wifi" for t in threading.enumerate()):
            threading.Thread(target=wifi._loop, name="wifi", daemon=True).start()

    def setUp(self):
        for f in [*(W / "conf").glob("*"), *(W / "address").glob("*")]:
            f.unlink()
        for d in (wifi._CAMS, wifi._ALL, fw._HOSTS, fw._STATE, fw._LAST_SCAN, checkin.SEEN, checkin.ORDERS, checkin._ASKED, reach.CONNECT, reach.ANSWERS, reach.CAN, reach.RESTART, reach.FAILED):
            d.clear()
        self.env(A, "127.0.0.11")
        self.cams = []

    def env(self, cid, host, push=0):
        (W / "conf" / f"{cid}.env").write_text(f"CAM_ID={cid}\nCAM_URL=http://{host}:81/stream\nSTREAM_PORT=8099\nPUSH_MODE={push}\n")

    def camera(self, cid, air, now, **more):
        cam = Camera(cid, PORT, air, now, **more)
        self.cams.append(cam)
        self.addCleanup(cam.close)
        return cam

    def post(self, path, body, source="127.0.0.1", kind="application/json"):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=20, source_address=(source, 0))
        c.request("POST", path, json.dumps(body), {"Content-Type": kind})
        r = c.getresponse()
        return r.status, json.loads(r.read())


class Reports(Base):
    def test_who_may_report(self):
        cam = self.camera(A, {"Home": ("127.0.0.12", "homehome", -60)}, "Home")
        self.assertEqual(self.post("/api/v2/checkin", {"id": "nobody"})[0], 404)
        self.assertEqual(self.post("/api/v2/checkin", {"id": A}, kind="text/plain")[0], 400)
        checkin.order(A, "reconnect")
        for source in ("127.0.0.66", "127.0.0.12"):                      # nobody is at .66; the camera is at .12, which the Pi doesn't know yet
            code, r = self.post("/api/v2/checkin", {"id": A, "up_s": 50, "did": 0}, source)
            self.assertEqual((code, r["ok"], "do" in r), (200, True, False))
        self.assertTrue(until(lambda: camera_address.get(A) == "127.0.0.12"), "the camera was asked there")
        self.assertEqual(self.post("/api/v2/checkin", {"id": A, "up_s": 53, "did": 0}, "127.0.0.12")[1]["do"]["cmd"], "reconnect")
        self.assertNotIn("do", self.post("/api/v2/checkin", {"id": A, "up_s": 53, "did": 0}, "127.0.0.66")[1])
        self.assertTrue(cam.requests)

    def test_an_order_is_given_until_it_is_done(self):
        fw._HOSTS[A] = "127.0.0.11"
        say = lambda up, did, **more: checkin.report(A, "127.0.0.11", {"up_s": up, "did": did, **more}, 3.14)
        self.assertEqual(say(10, 0), {"ok": True, "picture_age_s": 3.1})
        n = checkin.order(A, "use", "Upstairs")
        self.assertEqual(say(20, 0)["do"], {"n": n, "cmd": "use", "ssid": "Upstairs"})
        self.assertEqual(say(30, 0)["do"]["n"], n, "the answer may have been lost")
        self.assertIsNone(checkin.done(A, n))
        self.assertNotIn("do", say(40, n, err="This network is not saved on the camera"))
        self.assertEqual(checkin.done(A, n), "This network is not saved on the camera")
        self.assertGreater(checkin.order(A, "restart"), n)
        say(50, n)
        checkin.ORDERS[A]["given"] -= 20
        self.assertNotIn("do", say(9, 0), "it has started again since")
        self.assertEqual(checkin.done(A, checkin.ORDERS[A]["n"]), "")
        n = checkin.order(A, "reconnect")
        checkin.cancel(A, n)
        self.assertNotIn("do", say(60, 0))
        checkin.order(A, "reconnect")
        checkin.ORDERS[A]["at"] -= checkin.KEEP + 1
        self.assertNotIn("do", say(70, 0), "too old")

    def test_odd_reports(self):
        fw._HOSTS[A] = "127.0.0.11"
        for body in ({}, {"up_s": "x", "rssi": True, "fw": ["a"], "why": {"a": 1}, "did": None}, {"up_s": -1, "rssi": 99, "streams": 1e99}):
            self.assertTrue(checkin.report(A, "127.0.0.11", body, None)["ok"])
            self.assertEqual((checkin.SEEN[A]["up_s"], checkin.SEEN[A]["rssi"], checkin.SEEN[A]["streams"]), (None, None, None))
        self.assertEqual(reach.state(A)["report_age_s"], 0)


class Connect(Base):
    """What the button does. The recorder is a pretended one: `picture` is when the last picture came."""
    def setUp(self):
        super().setUp()
        self.kept = dict(reach.WAIT)
        self.addCleanup(lambda: reach.WAIT.update(self.kept))
        reach.WAIT.update(away=6, stream=3, wifi=4, restart=6)
        self.picture, self.opened = time.time() - 500, 0

    def run_it(self, push=False, open_helps=True, most=40):
        def reconnect():
            self.opened += 1
            if open_helps is True or open_helps == self.opened:
                self.pictures()
        reach.connect(A, push, reconnect, lambda: time.time() - self.picture)
        self.assertTrue(until(lambda: reach.CONNECT[A]["state"] != "running", most))
        x = reach.state(A)["connect"]
        return x["state"], x["steps"], x["why"]

    def pictures(self):
        self.picture = time.time() + 1.5           # the first one comes a moment later

    def test_opening_the_stream_is_enough(self):
        self.camera(A, {"Home": ("127.0.0.11", "homehome", -60)}, "Home")
        self.assertEqual(self.run_it(), ("ok", ["look", "stream"], ""))

    def test_the_camera_joins_again(self):
        cam = self.camera(A, {"Home": ("127.0.0.11", "homehome", -60)}, "Home")
        cam.knock(f"127.0.0.1:{self.srv.server_port}")
        self.assertTrue(until(lambda: checkin.listens(A)))
        self.assertEqual(self.run_it(open_helps=2), ("ok", ["look", "stream", "wifi"], ""))
        self.assertEqual(cam.orders, ["reconnect"])

    def test_the_camera_restarts(self):
        cam = self.camera(A, {"Home": ("127.0.0.11", "homehome", -60)}, "Home")
        cam.restarted = self.pictures
        self.assertEqual(self.run_it(open_helps=False), ("ok", ["look", "stream", "restart"], ""))
        self.assertEqual(cam.orders, ["restart"])

    def test_nothing_helps(self):
        cam = self.camera(A, {"Home": ("127.0.0.11", "homehome", -60)}, "Home")
        self.assertEqual(self.run_it(open_helps=False), ("failed", ["look", "stream", "restart"], "silent"))
        cam.can_restart = False
        reach.CAN.clear(), reach.RESTART.clear()
        self.assertEqual(self.run_it(open_helps=False), ("failed", ["look", "stream"], "old"))

    def test_waits_for_a_camera_that_comes_later_with_another_address(self):
        def later():
            time.sleep(3)
            self.camera(A, {"Home": ("127.0.0.15", "homehome", -60)}, "Home").knock(f"127.0.0.1:{self.srv.server_port}")
        threading.Thread(target=later, daemon=True).start()
        self.assertEqual(self.run_it(), ("ok", ["look", "away", "stream"], ""))
        self.assertEqual(camera_address.get(A), "127.0.0.15")

    def test_no_power(self):
        self.assertEqual(self.run_it(), ("failed", ["look", "away"], "away"))
        self.assertEqual((self.opened, checkin.ORDERS), (0, {}))

    def test_a_camera_that_sends_by_itself(self):
        self.env(A, "", 1)
        fw._HOSTS[A] = "127.0.0.11"
        cam = self.camera(A, {"Home": ("127.0.0.11", "homehome", -60)}, "Home")
        cam.rejoined = self.pictures
        cam.knock(f"127.0.0.1:{self.srv.server_port}")
        self.assertTrue(until(lambda: checkin.listens(A)))
        self.assertEqual(self.run_it(push=True), ("ok", ["look", "wifi"], ""))

    def test_one_attempt_at_a_time(self):
        reach.CONNECT[A] = {"state": "running", "steps": ["look"], "why": "", "begin": time.time(), "end": 0.0}
        self.assertEqual(self.post(f"/api/v2/cameras/{A}/connect", {})[0], 409)


class AllCameras(Base):
    def setUp(self):
        super().setUp()
        self.env(B, "127.0.0.21"), self.env(C, "127.0.0.31"), self.env(DOOR, "", 1)
        mk = lambda n: {"Home": (f"127.0.0.{n}1", "homehome", -70), "Upstairs": (f"127.0.0.{n}2", PASS, -50)}
        self.a, self.b, self.c = (self.camera(cid, mk(n), "Home") for cid, n in ((A, 1), (B, 2), (C, 3)))
        for cam in self.cams:
            cam.saved.append({"ssid": "Upstairs", "pass": PASS, "last": "new"})
            cam.knock(f"127.0.0.1:{self.srv.server_port}")

    def wifi(self, body):
        return self.post(f"/api/v2/cameras/{B}/wifi", body)

    def finished(self):
        self.assertTrue(until(lambda: wifi._ALL["end"], 60))
        return [(x["id"], x["state"], x["why"]) for x in wifi._ALL["cameras"]]

    def test_all_change_one_after_the_other(self):
        code, r = self.wifi({"do": "use", "ssid": "Upstairs", "all": True})
        self.assertEqual((code, r["wifi"]["all"]["running"], len(r["wifi"]["all"]["cameras"])), (200, True, 3))
        self.assertEqual(self.wifi({"do": "use", "ssid": "Home", "all": True})[0], 409)
        self.assertEqual(self.finished(), [(B, "ok", ""), (A, "ok", ""), (C, "ok", "")])
        self.assertEqual([c.now for c in self.cams], ["Upstairs"] * 3)
        self.assertEqual([camera_address.get(x) for x in (A, B, C)], ["127.0.0.12", "127.0.0.22", "127.0.0.32"])
        self.assertEqual(self.wifi({"do": "auto", "all": True})[1]["others"], {A: "", B: "", C: ""})
        self.assertEqual([c.fixed for c in self.cams], ["", "", ""])
        self.assertNotIn("Upstairs", (W / "camera.log").read_text())

    def test_stops_at_the_first_that_does_not_get_there(self):
        self.a.air["Upstairs"] = ("127.0.0.12", "another password", -50)
        self.wifi({"do": "use", "ssid": "Upstairs", "all": True})
        self.assertEqual(self.finished(), [(B, "ok", ""), (A, "failed", "password"), (C, "skipped", "stopped")])
        self.assertEqual([c.now for c in self.cams], ["Home", "Upstairs", "Home"])

    def test_the_maixduino(self):
        """It sends its pictures by itself. From maixlink-5 on it changes its network like the others."""
        door = self.camera(DOOR, {"Home": ("127.0.0.41", "homehome", -66), "Upstairs": ("127.0.0.42", PASS, -50)}, "Home", fw="maixlink-4")
        door.old = True
        fw._HOSTS[DOOR] = "127.0.0.41"
        w = webapp.workers()
        self.assertFalse(webapp.camera_json(DOOR, w[DOOR])["wifi"])
        self.assertIn("USB", self.post(f"/api/v2/cameras/{DOOR}/wifi", {"do": "auto"})[1]["error"])
        real, fw.wireless_seen = fw.wireless_seen, lambda cid: cid == DOOR
        self.addCleanup(lambda: setattr(fw, "wireless_seen", real))
        self.assertTrue(webapp.camera_json(DOOR, w[DOOR])["wifi"])
        self.assertIn("maixlink-5", self.post(f"/api/v2/cameras/{DOOR}/wifi", {"do": "auto"})[1]["error"])
        door.fw, door.old = "maixlink-5", False
        wifi._CAMS.clear()
        door.saved.append({"ssid": "Upstairs", "pass": PASS, "last": "new"})
        door.knock(f"127.0.0.1:{self.srv.server_port}")
        self.assertTrue(until(lambda: checkin.listens(DOOR)))
        self.assertEqual(webapp.camera_json(DOOR, w[DOOR])["rssi"], -66)
        self.wifi({"do": "use", "ssid": "Upstairs", "all": True})
        self.assertEqual(self.finished(), [(B, "ok", ""), (DOOR, "ok", ""), (A, "ok", ""), (C, "ok", "")])
        self.assertEqual(door.now, "Upstairs")

    def test_cameras_that_cannot_change(self):
        self.a.saved.pop()
        self.c.close()
        checkin.SEEN.clear()
        self.wifi({"do": "use", "ssid": "Upstairs", "all": True})
        self.assertEqual(self.finished(), [(B, "ok", ""), (A, "skipped", "unsaved"), (C, "skipped", "away")])
        real, fw.running = fw.running, lambda: True
        self.addCleanup(lambda: setattr(fw, "running", real))
        self.assertEqual(self.wifi({"do": "use", "ssid": "Home", "all": True})[0], 409)


if __name__ == "__main__":
    unittest.main()
