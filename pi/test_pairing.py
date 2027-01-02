#!/usr/bin/env python3
"""Tests how a camera and the Pi find and keep each other, with a pretended camera and the real hub: python3 pi/test_pairing.py"""
import json, os, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE, W = Path(__file__).resolve().parent, Path(tempfile.mkdtemp())


class Board:
    """kind: new (s3-2.5, motion-14), old (motion-13: "paired" as text) or none (s3-2.4: no /pair). owner: who it is paired with."""
    kind, owner, silent, delay, asked, settings = "new", None, False, 0, [], 0


class Port80(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def say(self, code, raw):
        raw = raw if isinstance(raw, bytes) else json.dumps(raw).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

    def do_GET(self):
        if Board.silent: return self.connection.close()
        path = self.path.split("?")[0]
        Board.asked.append(path)
        if path == "/info":
            time.sleep(Board.delay)
            try: return self.say(200, {"type": "esp32cam", "id": "cam-a", "ip": "10.9.9.9"})
            except OSError: return                   # whoever asked didn't wait
        if path == "/pair" and Board.kind != "none":
            if Board.owner == "other": return self.say(409, {"ok": False, "error": "paired with another Pi", "wait_s": 20})
            Board.owner = "pi"
            return self.say(200, {"ok": True, "pair": "you"} if Board.kind == "new" else b"paired")
        if path == "/settings":
            if Board.owner != "pi": return self.say(403, {"ok": False, "error": "only the paired Pi may do this"})
            Board.settings += 1
            return self.say(200, {"ok": True, "quality": 12})
        self.say(404, {})


def serve(handler):
    s = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_port


BOARD, HUB = serve(Port80), 18080 + os.getpid() % 1000
for d in ("conf", "address", "video"): (W / d).mkdir()
(W / "base.env").write_text("CAM_URL=http://x/stream\nRECORD_FPS=11\n")
(W / "arp").write_text("IP address       HW type     Flags       HW address            Mask     Device\n127.0.0.1        0x1         0x2         aa:bb:cc:dd:ee:ff     *        eth0\n")
os.environ.update(CONF_DIR=str(W / "conf"), CAMERAS_JSON=str(W / "none"), WEBAPP_STATE=str(W / "webapp.json"), ADDRESS_DIR=str(W / "address"), FW_DIR=str(W / "fw"), FIRMWARE_DIR=str(W / "firmware"),
                  CAM_ID="cam-a", CAM_URL="http://127.0.0.1:81/stream", CAM_SCAN="0", STORAGE_DIR=str(W / "video"), VIEW_DIR=str(W / "view"), REQUIRE_MOUNT="", BOARD_PORT=str(BOARD),
                  HUB_URL=f"http://127.0.0.1:{HUB}", HUB_DB=str(W / "hub.sqlite3"), HUB_PORT=str(HUB), BASE_ENV=str(W / "base.env"), STORAGE_ROOT=str(W / "video"),
                  RUN_USER=__import__("pwd").getpwuid(os.getuid()).pw_name, INFO_PORT=str(BOARD), DISCOVER_NOW=str(W / "discover-now"), ARP_FILE=str(W / "arp"), NO_SYSTEMD="1", SCAN_HOSTS="127.0.0.1")
sys.path.insert(0, str(HERE))
import camera_address, cam_discover, cam_nvr, fw_update, webapp

URL = "http://127.0.0.1:81/stream"
PAGE, RECORDER = serve(webapp.Handler), serve(cam_nvr.Handler)


def get(url, obj=None):
    req = urllib.request.Request(url, data=None if obj is None else json.dumps(obj).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class Pairing(unittest.TestCase):
    def setUp(self):
        Board.kind, Board.owner, Board.silent, Board.delay, Board.settings = "new", None, False, 0, 0
        Board.asked.clear()
        cam_nvr.PAIR.update(state=None, at=0.0, host=None)

    def test_what_the_camera_answers(self):
        for kind, owner, silent, state in (("new", None, False, "ok"), ("old", None, False, "ok"), ("new", "other", False, "refused"), ("none", None, False, "old"), ("new", None, True, "silent")):
            Board.kind, Board.owner, Board.silent = kind, owner, silent
            self.assertEqual(cam_nvr.pair_camera(URL), state)
            self.assertEqual(get(f"http://127.0.0.1:{RECORDER}/health")[1]["pairing"]["state"], state)

    def test_a_failed_pairing_is_repeated_while_the_stream_runs(self):
        retry, cam_nvr.PAIR_RETRY = cam_nvr.PAIR_RETRY, .2
        threading.Thread(target=cam_nvr.pair_loop, daemon=True).start()
        try:
            Board.owner = "other"
            cam_nvr.pair_camera(URL)
            time.sleep(.6)
            self.assertEqual(Board.asked.count("/pair"), 1, "no stream: the opening of the stream takes care of it")
            with cam_nvr.S.lock:
                cam_nvr.S.raw, cam_nvr.S.raw_ts = cam_nvr.np.zeros((2, 2, 3), "uint8"), time.time()
            time.sleep(.6)
            self.assertGreater(Board.asked.count("/pair"), 1)
            self.assertEqual(cam_nvr.PAIR["state"], "refused")
            Board.owner = None                       # the other device has gone
            time.sleep(.6)
            n = Board.asked.count("/pair")
            self.assertEqual((cam_nvr.PAIR["state"], Board.owner), ("ok", "pi"))
            time.sleep(.6)
            self.assertEqual(Board.asked.count("/pair"), n, "a good pairing is only checked every 10 minutes")
        finally:
            cam_nvr.STOP.set(); time.sleep(.3); cam_nvr.STOP.clear()
            cam_nvr.PAIR_RETRY = retry

    def test_a_refused_setting_pairs_again_and_is_sent_again(self):
        self.assertEqual(get(f"http://127.0.0.1:{RECORDER}/settings", {"quality": 12}), (200, {"ok": True, "quality": 12}))
        self.assertEqual((Board.asked, Board.settings), (["/settings", "/pair", "/settings"], 1))
        Board.owner = "other"
        self.assertEqual(get(f"http://127.0.0.1:{RECORDER}/settings", {"quality": 12})[0], 403)
        self.assertEqual(Board.settings, 1)


class Discovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = subprocess.Popen([sys.executable, str(HERE / "nvr_hub.py")], stdout=subprocess.DEVNULL)
        for _ in range(100):
            try: get(f"http://127.0.0.1:{HUB}/health"); return
            except OSError: time.sleep(.1)

    @classmethod
    def tearDownClass(cls):
        cls.hub.terminate()

    def setUp(self):
        Board.silent, Board.delay = False, 0
        for f in (*(W / "conf").iterdir(), *(W / "address").iterdir()): f.unlink()

    def test_1_allow_on_the_page(self):
        conf = W / "conf" / "cam-a.env"
        cam_discover.main()
        self.assertFalse(conf.exists())
        self.assertEqual([(x["camera"], x["ip"], x["status"]) for x in get(f"http://127.0.0.1:{PAGE}/api/v1/pair-requests")[1]], [("cam-a", "127.0.0.1", "pending")])
        self.assertEqual(get(f"http://127.0.0.1:{PAGE}/api/v1/pair-requests/cam-a", {"status": "rejected"})[0], 200)
        self.assertFalse(cam_discover.NOW.exists())
        cam_discover.main()
        self.assertFalse(conf.exists(), "refused")
        self.assertEqual(get(f"http://127.0.0.1:{PAGE}/api/v1/pair-requests/cam-a", {"status": "approved"})[0], 200)
        self.assertTrue(cam_discover.NOW.exists(), "the search starts at once")
        cam_discover.main()
        self.assertFalse(cam_discover.NOW.exists())
        text = conf.read_text()
        self.assertIn("CAM_URL=http://127.0.0.1:81/stream\n", text); self.assertIn("RECORD_FPS=11", text); self.assertNotIn("http://x/", text)
        self.assertEqual(webapp.workers()["cam-a"]["port"], cam_discover.FIRST_PORT)

    def test_2_a_known_camera_with_a_new_address(self):
        (W / "conf" / "cam-a.env").write_text("CAM_ID=cam-a\nSTREAM_PORT=8082\nCAM_URL=http://10.0.0.7:81/stream\n")
        camera_address.put("cam-a", "10.0.0.7")
        cam_discover.main()
        self.assertEqual(camera_address.get("cam-a"), "127.0.0.1")
        self.assertIn("10.0.0.7", (W / "conf" / "cam-a.env").read_text(), "its settings stay as they are")

    def test_3_a_slow_camera_gets_a_second_try(self):
        Board.delay = 1.5
        self.assertEqual([d["ip"] for d in cam_discover.search(["127.0.0.1"])], ["127.0.0.1"])
        arp, cam_discover.ARP = cam_discover.ARP, W / "nothing"
        self.assertEqual(cam_discover.search(["127.0.0.1"]), [], "nobody at home there: one second is enough")
        cam_discover.ARP = arp

    def test_4_a_camera_set_up_on_the_page_needs_no_permission(self):
        fw_update._HOSTS["cam-b"] = "127.0.0.2"
        webapp.set_up("cam-b", {"name": "Hall", "settings": {}})
        self.assertIn(("cam-b", "approved"), [(x["camera"], x["status"]) for x in get(f"http://127.0.0.1:{PAGE}/api/v1/pair-requests")[1]])
        self.assertTrue(cam_discover.NOW.exists())

    def test_5_a_port_in_use_is_left_alone(self):
        import socket
        with socket.socket() as s:
            s.bind(("0.0.0.0", 0)); s.listen()
            first, cam_discover.FIRST_PORT = cam_discover.FIRST_PORT, s.getsockname()[1]
            try: self.assertGreater(cam_discover.free_port(set()), cam_discover.FIRST_PORT)
            finally: cam_discover.FIRST_PORT = first


class Notices(unittest.TestCase):
    def test_dismissed_on_one_device_is_gone_on_all(self):
        page, a, b = f"http://127.0.0.1:{PAGE}/api/v2/dismissed", "person:cam-a:2026-12-30T21:04:11", "out:cam-a:1798650000:off"
        self.assertEqual(get(page, {"keys": [a, b]})[1]["keys"], [a, b])
        rev = get(f"http://127.0.0.1:{PAGE}/api/v2/cameras")[1]["dismissed"]
        self.assertEqual(get(page, {"keys": [a], "back": True})[1]["keys"], [b])
        self.assertNotEqual(get(f"http://127.0.0.1:{PAGE}/api/v2/cameras")[1]["dismissed"], rev)
        self.assertEqual(webapp.Dismissed(W / "dismissed.json").keys, [b], "kept over a restart")
        for bad in ([], "x", ["../x"], [1], ["a:" + "b" * 200], ["a:b"] * 201):
            self.assertEqual(get(page, {"keys": bad})[0], 400)
        get(page, {"keys": [f"person:c:{i}" for i in range(150)]}); get(page, {"keys": [f"person:d:{i}" for i in range(200)]}); get(page, {"keys": [f"person:e:{i}" for i in range(200)]})
        self.assertEqual(len(get(page)[1]["keys"]), 500)


if __name__ == "__main__":
    unittest.main()
