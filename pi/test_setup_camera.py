"""Run: python3 -m unittest pi/test_setup_camera.py   (no board needed; the boards here are pretend answers)"""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

W = Path(tempfile.mkdtemp())
(W / "conf").mkdir()
os.environ.update(CONF_DIR=str(W / "conf"), FIRMWARE_DIR=str(W / "fw"), FIRMWARE_BUNDLED=str(W / "bundled"), SETUP_HOSTS="a,b,c")
sys.path.insert(0, str(Path(__file__).parent))
import fw_update as fw
import setup_camera as setup

MB = 1 << 20
CAM = {"ok": True, "layout": 0, "sensor": "OV3660", "pid": 1, "makes_jpeg": True, "width": 800, "height": 600, "problem": ""}


def hw(cid, family="ESP32", flash=4, psram=4, slot=1966080, **cam):
    return {"id": cid, "family": family, "chip": family, "revision": 1, "cores": 2, "mhz": 240, "flash": flash * MB, "psram": psram * MB,
            "max_size": slot, "rssi": -60, "starter": "starter-1", "camera": {**CAM, **cam},
            "layouts": ["AI-Thinker ESP32-CAM", "ESP-WROVER-KIT"] if family == "ESP32" else ["ESP32-S3 camera board", "ESP32-S3-CAM-LCD"]}


class Setup(unittest.TestCase):
    def setUp(self):
        self.boards, self.asked, self.started = {}, [], []
        self.files = [{"id": "f1", "board": "esp32cam-aithinker", "chip": "ESP32", "version": "motion-8", "size": 1300000},
                      {"id": "f2", "board": "esp32s3cam-n16r8", "chip": "ESP32-S3", "version": "s3-1.4", "size": 1300000},
                      {"id": "f3", "board": "something-else", "chip": "ESP32", "version": "x", "size": 1000}]
        self.kept = fw.ask, fw.files, fw.start_setup, fw.running
        fw.ask, fw.files = self.ask, lambda: self.files
        fw.start_setup = lambda *a: self.started.append(a)
        setup._FOUND.clear()

    def tearDown(self):
        fw.ask, fw.files, fw.start_setup, fw.running = self.kept

    def ask(self, host, method="GET", path="/update", *a, **k):
        self.asked.append((host, method, path))
        b = self.boards.get(host)
        if not b:
            raise OSError("nobody there")
        if path == "/info":
            return 200, {"type": b.get("type", "esp32-starter"), "id": b["id"]}
        if path.startswith("/camera"):
            n = int(path.split("=")[1])
            b["camera"] = {**CAM, "layout": n} if n == b.get("real", 0) else {**CAM, "ok": False, "layout": n, "problem": "No camera answers"}
        return 200, json.loads(json.dumps(b))

    def call(self, method, path="", obj=None):
        b = json.dumps(obj or {}).encode()
        s, _, out = setup.handle(method, "/api/v1/setup" + path, {"Content-Type": "application/json", "Content-Length": str(len(b))}, io.BytesIO(b))
        return s, json.loads(out)

    def scan(self, **boards):
        self.boards = boards
        return {b["id"]: b for b in self.call("POST", "/scan")[1]["boards"]}

    def test_only_starters_are_listed(self):
        r = self.scan(a=hw("esp32cam-aaaaaa"), b={**hw("esp32cam-bbbbbb"), "type": "esp32cam"})
        self.assertEqual(list(r), ["esp32cam-aaaaaa"])

    def test_a_board_the_pi_already_knows_is_listed(self):
        env = W / "conf" / "esp32cam-aaaaaa.env"
        env.write_text("CAM_ID=esp32cam-aaaaaa\nCAM_URL=http://a:81/stream\nSTREAM_PORT=8081\n")
        self.addCleanup(env.unlink)
        r = self.scan(a=hw("esp32cam-aaaaaa"))
        self.assertTrue(r["esp32cam-aaaaaa"]["known"] and r["esp32cam-aaaaaa"]["ready"])

    def test_each_chip_gets_its_own_firmware(self):
        r = self.scan(a=hw("esp32cam-aaaaaa"), b=hw("esp32cam-bbbbbb", "ESP32-S3", 16, 8, 6553600))
        self.assertEqual([c["value"] for c in r["esp32cam-aaaaaa"]["firmware"]["choices"]], ["f1"])
        self.assertEqual([c["value"] for c in r["esp32cam-bbbbbb"]["firmware"]["choices"]], ["f2"])

    def test_boards_that_are_too_small_say_why(self):
        r = self.scan(a=hw("esp32cam-aaaaaa", psram=0), b=hw("esp32cam-bbbbbb", "ESP32-S3", 8, 8, 3000000),
                      c=hw("esp32cam-cccccc", "ESP32-S3", 16, 2, 6553600))
        for b, words in (("aaaaaa", "2 MB extra memory"), ("bbbbbb", "16 MB flash, this board has 8 MB"), ("cccccc", "8 MB extra memory")):
            b = r["esp32cam-" + b]
            self.assertFalse(b["ready"])
            self.assertIn(words, b["problem"])

    def install(self, **more):
        return self.call("POST", "/esp32cam-aaaaaa/install", {"wiring": 0, "firmware": "f1", **more})

    def test_install(self):
        self.scan(a=hw("esp32cam-aaaaaa"))
        s, _ = self.install(name="  Gate ", settings={"rotate": 90})
        self.assertEqual(s, 202)
        self.assertEqual(self.started[0][0:2], ("f1", "esp32cam-aaaaaa"))
        self.assertEqual(self.started[0][3], {"name": "Gate", "settings": {"rotate": 90}})
        self.assertIn(("a", "POST", "/choose?layout=0"), self.asked)

    def test_install_refuses_what_does_not_fit(self):
        self.scan(a=hw("esp32cam-aaaaaa"))
        for bad in ({"firmware": "f2"}, {"firmware": "f3"}, {"firmware": "nope"}, {"wiring": 1}, {"wiring": 9}, {"wiring": True}, {"settings": "x"}):
            s, r = self.install(**bad)
            self.assertEqual((s, self.started), (400, []), (bad, r))
        self.assertNotIn("/choose", str(self.asked))

    def test_the_firmware_that_comes_with_the_web_app(self):
        """The Pi brings a fitting file for each supported board: nothing to download, no password."""
        fw.files, bundled = self.kept[1], fw.BUNDLED
        fw.BUNDLED = Path(__file__).parent / "firmware"
        try:
            fw.import_bundled()
        finally:
            fw.BUNDLED = bundled
        r = self.scan(a=hw("esp32cam-aaaaaa"), b=hw("esp32cam-bbbbbb", "ESP32-S3", 16, 8, 6553600))
        for cid, board in (("esp32cam-aaaaaa", "esp32cam-aithinker"), ("esp32cam-bbbbbb", "esp32s3cam-n16r8")):
            self.assertTrue(r[cid]["ready"], r[cid]["problem"])
            self.assertIn(board, r[cid]["firmware"]["choices"][0]["label"])
            s, _ = self.call("POST", f"/{cid}/install", {"wiring": 0, "firmware": r[cid]["firmware"]["value"]})
            self.assertEqual((s, self.started[-1][1]), (202, cid))
        self.assertFalse(fw.overview()["password_set"])

    def test_another_board_at_the_same_address(self):
        self.scan(a=hw("esp32cam-aaaaaa"))
        self.boards["a"] = hw("esp32cam-dddddd")
        self.assertEqual(self.install()[0], 409)
        self.assertEqual(self.started, [])

    def test_board_gone_or_busy(self):
        self.scan(a=hw("esp32cam-aaaaaa"))
        self.boards = {}
        self.assertEqual(self.install()[0], 502)
        fw.running = lambda: True
        self.assertEqual(self.call("POST", "/scan")[0], 409)


if __name__ == "__main__":
    unittest.main()
