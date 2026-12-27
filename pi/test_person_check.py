#!/usr/bin/env python3
"""Tests the person check of the Pi, from the moving picture to the alert with its photo: python3 pi/test_person_check.py"""
import os, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE, W = Path(__file__).resolve().parent, Path(tempfile.mkdtemp())
(W / "conf").mkdir()
(W / "conf" / "cam-a.env").write_text("CAM_ID=cam-a\nSTREAM_PORT=1\n")
(W / "doorbell.env").write_text(f"DOORBELL_CAMERAS=cam-a\nSNAP_ROOT={W}\n")
(W / "model").write_text("")
os.environ.update(CONF_DIR=str(W / "conf"), CAMERAS_JSON=str(W / "none"), HUB_DB=str(W / "hub.sqlite3"), ALERT_DIR=str(W / "alerts"),
                  DOORBELL_ENV=str(W / "doorbell.env"), STORAGE_DIR=str(W / "video"), CAM_ID="cam-a", VIEW_DIR=str(W / "view"),
                  PERSON_CHECK="1", NANODET_MODEL=str(W / "model"))
sys.path.insert(0, str(HERE))
import cv2, numpy as np
import cam_nvr, nanodet, nvr_hub as hub
from person_check import PersonCheck, PATIENCE

hub.init_db()
MOVE = [(100, 100, 50, 50)]


def person(conf=.5, x=90, y=50, w=100, h=300, label="person"):
    return [{"label": label, "conf": conf, "x": x, "y": y, "w": w, "h": h}]


class Rules(unittest.TestCase):
    def test_looks_only_while_something_moves(self):
        c = PersonCheck()
        self.assertFalse(c.wants(0, []))
        self.assertTrue(c.wants(1, MOVE))
        self.assertFalse(c.wants(1.2, MOVE), "at most two looks per second")
        self.assertTrue(c.wants(1.6, []), "somebody who stops moving")
        self.assertFalse(c.wants(5, []))

    def test_two_looks_make_an_alert_and_then_it_is_quiet(self):
        c = PersonCheck()
        c.wants(1, MOVE)
        self.assertIsNone(c.found(1, person(.5), 768, "a"))
        c.wants(2, MOVE)
        self.assertEqual(c.found(2, person(.47), 768, "b"), (.5, "a"))
        self.assertFalse(c.wants(30, MOVE))
        self.assertTrue(c.wants(63, MOVE))

    def test_what_does_not_count(self):
        for items in ([], person(.44), person(h=100), person(x=600, y=400), person(label="dog")):
            c = PersonCheck()
            for t in (1, 2, 3, 4):
                c.wants(t, MOVE)
                self.assertIsNone(c.found(t, items, 768), items)
        c = PersonCheck()                                  # too far apart
        for t in (1, 6, 11):
            c.wants(t, MOVE)
            self.assertIsNone(c.found(t, person(), 768))

    def test_fewer_looks_at_something_that_keeps_moving(self):
        c, looks = PersonCheck(), 0
        for i in range(8 * 60):
            if c.wants(i / 8, MOVE):
                looks += 1
                c.found(i / 8, [], 768)
        self.assertTrue(PATIENCE + 20 <= looks <= PATIENCE + 30, looks)


class FromPictureToAlert(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        threading.Thread(target=cls.web.serve_forever, daemon=True).start()
        cam_nvr.HUB_URL = f"http://127.0.0.1:{cls.web.server_port}"
        nanodet.NanoDet = lambda path: None
        cls.seen = person(.52)
        nanodet.detect = lambda model, frame, conf, classes: [d for d in cls.seen if d["conf"] >= conf]

    @classmethod
    def tearDownClass(cls):
        cls.web.shutdown()

    def run_camera(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            cam_nvr.PI_AI.offer(np.full((768, 1024, 3), 90, np.uint8), MOVE)
            time.sleep(.05)

    def test_alert_with_photo(self):
        d = cam_nvr.PI_AI.person
        hub_url, cam_nvr.HUB_URL = cam_nvr.HUB_URL, "http://127.0.0.1:9"      # the hub is just restarting
        self.run_camera(1.2)
        self.assertEqual((cam_nvr.PI_AI.person_alerts, hub.DOORBELL.recent()), (1, []))
        self.assertEqual(d.told, float("-inf"), "an alert that got lost is sent again")
        cam_nvr.HUB_URL = hub_url
        self.run_camera(2.5)
        alerts = hub.DOORBELL.recent()
        self.assertEqual([(a["camera"], a["conf"]) for a in alerts], [("cam-a", .52)])
        photo = cv2.imread(str(hub.DOORBELL.photo_path("cam-a", alerts[0]["photo"])))
        self.assertEqual(photo.shape, (768, 1024, 3))
        self.assertGreater(int(photo[200, 90, 1]) - int(photo[200, 90, 2]), 80, "the person is framed")
        self.assertFalse(hub.DOORBELL.person("cam-a", .9, b""), "quiet for a minute, whoever saw the person")
        self.assertFalse(hub.DOORBELL.person("cam-b", .9, b""))

    def test_unknown_camera(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(cam_nvr.HUB_URL + "/api/v1/person", b"x", {"X-Camera-Id": "nobody"}))
        self.assertEqual(e.exception.code, 400)


class Flood(unittest.TestCase):
    def test_somebody_right_in_front_of_the_camera(self):
        m, empty = cam_nvr.Motion(), np.full((768, 1024, 3), 90, np.uint8)
        for _ in range(40):
            m._search(empty)
        self.assertEqual((m._search(empty), m.flood), ([], False))
        near = empty.copy(); near[:, 200:900] = 220
        self.assertEqual((m._search(near), m.flood), ([], True))


if __name__ == "__main__":
    unittest.main()
