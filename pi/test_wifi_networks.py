"""Run: python3 pi/test_wifi_networks.py   (no board needed; the cameras here are pretend ones on 127.0.0.x)"""
import http.client
import io
import json
import os
import re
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
                  CAMERA_LOG=str(W / "camera.log"), BOARD_PORT=str(PORT), FIRMWARE_SEARCH_EVERY="0", STORAGE_DIR=str(W / "video"), CAM_ID="esp32cam-aaaaaa",
                  CAM_URL="http://127.0.0.11:81/stream")
sys.path.insert(0, str(Path(__file__).parent))
import cam_nvr
import camera_address
import fw_update as fw
import webapp
import wifi_networks as wifi
from pretend_camera import Camera

A, B, DOOR = "esp32cam-aaaaaa", "esp32cam-bbbbbb", "doorbell-1"
SECRET = "correct horse 9 & =%+"


def env(cid, host, push=0):
    (W / "conf" / f"{cid}.env").write_text(f"CAM_ID={cid}\nCAM_URL=http://{host}:81/stream\nSTREAM_PORT=8099\nPUSH_MODE={push}\n")


class Networks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env(A, "127.0.0.11"), env(B, "127.0.0.21"), env(DOOR, "", 1)
        wifi.EVERY_MOVE, wifi.SEARCH_AFTER, wifi.SEARCH_EVERY = 0.1, 0.5, 0.5
        fw._scan = cls.scan
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        wifi.PAGE_OPEN[0] = lambda: False
        wifi.start()

    @staticmethod
    def scan(cid):
        """The real search goes through the Pi's own network; here the addresses of the pretend cameras."""
        for host in ("127.0.0.12", "127.0.0.21"):
            if fw._is(cid, host, 1):
                fw._HOSTS[cid] = host
                return {}

    def setUp(self):
        air = {"Home": ("127.0.0.11", "homehome", -71), "Upstairs": ("127.0.0.12", SECRET, -48), "Neighbour": (None, "xxxxxxxx", -80), "Guest": ("127.0.0.13", "", -60)}
        self.a = Camera(A, PORT, air, "Home")
        self.b = Camera(B, PORT, {"Home": ("127.0.0.21", "homehome", -55)}, "Home", fw="motion-13")
        wifi._CAMS.clear(), fw._HOSTS.clear(), fw._LAST_SCAN.clear()
        for f in (W / "address").glob("*"):
            f.unlink()
        self.addCleanup(self.b.close)
        self.addCleanup(self.a.close)

    def call(self, cid, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=20)
        c.request("POST" if body else "GET", f"/api/v2/cameras/{cid}/wifi", json.dumps(body) if body else None, {"Content-Type": "application/json"})
        r = c.getresponse()
        text = r.read().decode()
        self.assertNotIn(SECRET[:12], text)
        self.assertNotIn('"pass": ', text)
        return r.status, json.loads(text)

    def wait(self, cid, good, most=30):
        end = time.time() + most
        while time.time() < end:
            x = self.call(cid)[1]
            if good(x):
                return x
            time.sleep(0.05)
        self.fail(f"not reached: {x}")

    def moved(self, cid=A):
        return self.wait(cid, lambda x: x["move"] and x["move"]["state"] != "running")

    def test_signal_and_networks_are_shown(self):
        x = self.wait(A, lambda x: not x["loading"])
        self.assertEqual((x["rssi"], x["network"], x["auto"], x["reached"]), (-71, "Home", True, True))
        self.assertEqual(x["saved"], [{"ssid": "Home", "last": "ok", "open": False}])
        self.assertEqual(webapp.camera_json(A, webapp.workers()[A])["rssi"], -71)

    def test_there_and_back_with_a_new_address(self):
        s, x = self.call(A, {"do": "add", "ssid": "Upstairs", "password": SECRET, "use": True})
        self.assertEqual((s, x["wifi"]["move"]["state"]), (200, "running"))
        self.assertEqual(self.call(A, {"do": "auto"})[0], 409)           # one thing at a time
        x = self.moved()
        self.assertEqual((x["move"]["state"], x["network"], x["fixed"], x["rssi"]), ("ok", "Upstairs", "Upstairs", -48))
        self.assertEqual(self.a.get("Upstairs")["pass"], SECRET)
        self.assertEqual(camera_address.get(A), "127.0.0.12")
        self.assertEqual(self.call(A, {"do": "use", "ssid": "Home"})[0], 200)
        x = self.moved()
        self.assertEqual((x["move"]["state"], x["network"]), ("ok", "Home"))
        self.assertTrue(self.call(A, {"do": "auto"})[1]["wifi"]["auto"])

    def test_failures_go_back_and_say_why(self):
        self.a.trial = 1
        for ssid, password, why in (("Upstairs", "wrong password", "password"), ("Nowhere", "12345678", "missing"), ("Neighbour", "xxxxxxxx", "no_pi")):
            self.assertEqual(self.call(A, {"do": "add", "ssid": ssid, "password": password, "use": True})[0], 200)
            x = self.moved()
            self.assertEqual((x["move"]["state"], x["move"]["why"], x["network"]), ("failed", why, "Home"))

    def test_an_answer_from_before_the_move_does_not_end_it(self):
        self.a.trial = 1
        self.call(A, {"do": "add", "ssid": "Upstairs", "password": "wrong password", "use": True})
        self.assertEqual(self.moved()["move"]["state"], "failed")
        self.call(A, {"do": "add", "ssid": "Upstairs", "password": SECRET})
        self.a.trial = 20
        c, real, asked, go = wifi._cam(A), wifi._ask_one, threading.Event(), threading.Event()

        def slow(cid, host):                       # the camera has answered, but the answer arrives late
            got = real(cid, host)
            if got and threading.current_thread().name == "late":
                asked.set()
                go.wait(5)
            return got
        wifi._ask_one = slow
        self.addCleanup(setattr, wifi, "_ask_one", real)
        while c["busy"].locked():
            time.sleep(0.01)
        late = threading.Thread(target=wifi.poll, args=(A, fw.cameras()[A]), name="late")
        late.start()
        self.addCleanup(go.set)
        self.assertTrue(asked.wait(5))
        self.assertEqual(self.call(A, {"do": "use", "ssid": "Upstairs"})[0], 200)
        go.set()
        late.join()
        self.assertEqual(self.moved()["move"]["state"], "ok")

    def test_saved_on_the_other_cameras_too(self):
        s, x = self.call(A, {"do": "add", "ssid": "Upstairs", "password": SECRET, "cameras": [B, A]})
        self.assertEqual((s, x["others"]), (200, {B: ""}))
        self.assertEqual([self.a.get("Upstairs")["pass"], self.b.get("Upstairs")["pass"]], [SECRET, SECRET])
        self.assertEqual((self.a.now, self.b.now), ("Home", "Home"))
        self.b.close()
        s, x = self.call(A, {"do": "add", "ssid": "Guest", "password": "", "cameras": [B]})
        self.assertEqual(s, 200)
        self.assertTrue(x["others"][B])

    def test_old_firmware_shows_its_signal_only(self):
        for cam, cid, version, needs in ((self.a, A, "s3-1.8", "s3-2.0"), (self.b, B, "motion-11", "motion-13")):
            cam.fw, cam.old = version, True
            x = self.wait(cid, lambda x: not x["loading"])
            self.assertEqual((x["needs"], x["rssi"], "saved" in x), (needs, cam.air["Home"][2], False))
            self.assertIn(needs, self.call(cid, {"do": "scan"})[1]["error"])

    def test_bad_requests(self):
        for body in ({"do": "add", "ssid": "x" * 33, "password": "12345678"}, {"do": "add", "ssid": "Upstairs", "password": "short"}, {"do": "add", "ssid": "a\nb", "password": ""},
                     {"do": "add", "ssid": "é" * 17, "password": "12345678"}, {"do": "add", "ssid": "", "password": ""}, {"do": "reboot"}, {"do": "use"},
                     {"do": "add", "ssid": "Upstairs", "password": SECRET, "cameras": ["nobody"]}, {"do": "add", "ssid": "Upstairs", "password": SECRET, "cameras": [[1]]}):
            self.assertEqual(self.call(A, body)[0], 400, body)
        self.assertEqual(self.call(DOOR, {"do": "scan"})[0], 400)
        self.assertEqual(self.call("esp32cam-cccccc")[0], 404)
        self.assertEqual(len(self.a.saved), 1)
        real, fw.running = fw.running, lambda: True
        self.addCleanup(lambda: setattr(fw, "running", real))
        self.assertEqual(self.call(A, {"do": "scan"})[0], 409)

    def test_another_device_at_the_old_address(self):
        fw._HOSTS[A] = "127.0.0.21"                                      # that is B
        self.assertEqual(self.wait(A, lambda x: not x["loading"])["network"], "Home")
        self.assertEqual(fw._HOSTS[A], "127.0.0.11")

    def test_nothing_is_asked_while_nobody_looks(self):
        time.sleep(1.2)
        self.assertEqual(self.a.requests, [])
        self.call(A)
        time.sleep(2.5)
        self.assertLessEqual(len(self.a.requests), 2)

    def test_no_name_and_no_password_in_the_log(self):
        self.call(A, {"do": "add", "ssid": "Upstairs", "password": SECRET, "use": True})
        self.moved()
        text = (W / "camera.log").read_text() + "".join(p.read_text() for p in W.rglob("*.json"))
        self.assertIn("changed its Wi-Fi network", text)
        self.assertFalse(re.search(r"Upstairs|correct", text))


class Recorder(unittest.TestCase):
    """The recorder follows a camera whose address changed."""
    def setUp(self):
        self.there, self.searches, self.kept = {}, [], (cam_nvr._who_answers, cam_nvr._search)
        cam_nvr._who_answers = lambda ip: self.there.get(ip, False)
        cam_nvr._search = lambda: self.searches.append(1) or next((ip for ip, ok in self.there.items() if ok), None)
        cam_nvr._cam_ip = None
        for f in (W / "address").glob("*"):
            f.unlink()

    def tearDown(self):
        cam_nvr._who_answers, cam_nvr._search = self.kept
        cam_nvr.HOLD["until"] = 0

    def at(self, look=True):
        return re.search(r"//([0-9.]+):81/stream", cam_nvr.current_cam_url(look))[1]

    def test_stays_when_the_camera_is_there_or_slow(self):
        for state in (True, None):
            self.there = {"127.0.0.11": state}
            self.assertEqual((self.at(), self.searches), ("127.0.0.11", []))

    def test_finds_a_new_address_and_remembers_it(self):
        self.there = {"127.0.0.12": True}
        self.assertEqual((self.at(), self.at(False)), ("127.0.0.12", "127.0.0.12"))
        cam_nvr._cam_ip = None                                           # as after a restart
        self.assertEqual((self.at(), len(self.searches)), ("127.0.0.12", 1))
        self.there = {"127.0.0.11": True}                                # back at the first address: no search needed
        self.assertEqual((self.at(), len(self.searches)), ("127.0.0.11", 1))

    def test_a_camera_that_is_off_is_not_searched_for_all_the_time(self):
        for _ in range(4):
            self.assertEqual(self.at(), "127.0.0.11")
        self.assertEqual(len(self.searches), 1)
        self.assertFalse(camera_address.may_search(A, 40))               # the web app shares the limit

    def test_the_pause_grows_while_a_camera_stays_away(self):
        now, mark, pauses = time.time(), W / "address" / f"{A}.searched", []
        for _ in range(8):
            pause = next(s for s in range(0, 400, 10) if (mark.exists() and os.utime(mark, (now - s - 1, now - s - 1))) or camera_address.may_search(A, 40))
            pauses.append(pause)
        self.assertEqual(pauses, [0, 40, 40, 80, 160, 300, 300, 300])
        camera_address.put(A, "127.0.0.12")
        os.utime(mark, (now - 41, now - 41))
        self.assertTrue(camera_address.may_search(A, 40))

    def test_no_search_while_firmware_is_sent(self):
        cam_nvr.HOLD["until"] = time.monotonic() + 60
        self.at()
        self.assertEqual(self.searches, [])

    def test_who_answers(self):
        who = self.kept[0]
        cam = Camera(A, PORT, {"Home": ("127.0.0.11", "homehome", -71)}, "Home")
        self.addCleanup(cam.close)
        self.assertIs(who("127.0.0.11", PORT), True)
        cam.id = B
        self.assertIs(who("127.0.0.11", PORT), False)
        self.assertIs(who("127.0.0.99", PORT), False)
        with socket.create_server(("127.0.0.98", PORT)):                 # takes the call and says nothing
            self.assertIsNone(who("127.0.0.98", PORT))


if __name__ == "__main__":
    unittest.main()
