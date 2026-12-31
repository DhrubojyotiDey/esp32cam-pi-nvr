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
from person_check import PersonCheck

hub.init_db()
MOVE = [(100, 100, 50, 50)]


def person(conf=.5, x=90, y=50, w=100, h=300, label="person"):
    return [{"label": label, "conf": conf, "x": x, "y": y, "w": w, "h": h}]


SIZE = (1024, 768)


class Rules(unittest.TestCase):
    def test_looks_only_while_something_moves(self):
        c = PersonCheck()
        self.assertFalse(c.wants(0, [], SIZE))
        self.assertTrue(c.wants(1, MOVE, SIZE))
        self.assertFalse(c.wants(1.2, MOVE, SIZE), "at most two looks per second")
        self.assertTrue(c.wants(1.6, [], SIZE), "somebody who stops moving")
        self.assertFalse(c.wants(5, [], SIZE))

    def test_two_looks_make_an_alert_and_then_it_is_quiet(self):
        c = PersonCheck()
        c.wants(1, MOVE, SIZE)
        self.assertIsNone(c.found(1, person(.5), 768, "a"))
        c.wants(2, MOVE, SIZE)
        self.assertEqual(c.found(2, person(.47), 768, "b"), (.5, "a"))
        self.assertFalse(c.wants(30, MOVE, SIZE))
        self.assertTrue(c.wants(63, MOVE, SIZE))

    def test_what_does_not_count(self):
        for items in ([], person(.44), person(h=80), person(x=600, y=400), person(label="dog")):
            c = PersonCheck()
            for t in (1, 2, 3, 4):
                c.wants(t, MOVE, SIZE)
                self.assertIsNone(c.found(t, items, 768), items)
        c = PersonCheck()                                  # too far apart
        for t in (1, 9, 17):
            c.wants(t, MOVE, SIZE)
            self.assertIsNone(c.found(t, person(), 768))

    def watch(self, c, begin, seconds, boxes, items=()):
        """8 pictures per second. boxes, items: functions of the time. Returns the times of the looks and of the alert."""
        looks = []
        for i in range(int(seconds * 8)):
            t = begin + i / 8
            if c.wants(t, boxes(t), SIZE):
                looks.append(t)
                if c.found(t, items(t) if items else [], 768):
                    return looks, t
        return looks, None

    def test_a_tree_gets_few_looks_and_a_visitor_quick_ones(self):
        c = PersonCheck()
        tree = lambda t: [(700, 100, 200, 300)] if t % 6 < 2 else []         # now and then, a third of the time
        looks, _ = self.watch(c, 0, 600, tree)
        self.assertLessEqual(len([t for t in looks if t > 200]), 400 / 3 + 1, "at most one look in 3 seconds")
        came = lambda t: tree(t) + [(100, 400, 60, 170)]
        looks, alert = self.watch(c, 600, 30, came, lambda t: person(x=95, y=390, w=70, h=180) if t > 601 else [])
        self.assertTrue(alert and alert - 601 < 1.2, (looks, alert))

    def half_a_second(self, start, picture):
        """Somebody is recognised for half a second only (recording of 2026-12-31, 08:49). start: in which picture first."""
        c, alert, due = PersonCheck(), None, None
        sure = lambda t: person(.55 if 5 + start / 8 <= t <= 5.5 + start / 8 else .37)
        for i in range(120):
            t = i / 8
            looks = [(t, None)] if c.wants(t, MOVE, SIZE, picture(t)) else []
            if due and t >= due:                           # the look at the first picture is over
                due = None
                while n := c.next_near():
                    alert = alert or c.found(n[0], sure(n[0]), 768)
            for at, _ in looks:
                alert = alert or c.found(at, sure(at), 768)
                due = at + .625 if c.near and not due else due
        return alert

    def test_somebody_recognised_for_half_a_second_only(self):
        rng = np.random.default_rng(1)
        clothes = np.kron(rng.integers(0, 120, (14, 5), np.uint8), np.ones((20, 20), np.uint8))[..., None]
        def walking(t):
            f = rng.integers(20, 30, (768, 1024, 3), np.uint8); x = 90 + int(t * 80) % 60
            f[60:340, x:x + 100] += clothes
            return f
        for start in range(8):                             # the look can fall on any of these pictures
            self.assertTrue(self.half_a_second(start, walking), start)

    def test_a_thing_that_looks_like_a_person(self):
        rng = np.random.default_rng(1)
        def still(t):                                      # noise, and the light changes a little
            f = rng.integers(20, 30, (768, 1024, 3), np.uint8); f[60:340, 100:140] += 60
            return f + np.uint8(int(t * 8) % 2 * 10)
        found = [bool(self.half_a_second(start, still)) for start in range(8)]
        self.assertLessEqual(sum(found), 2, "only two usual looks count, not the pictures next to each other")

    def test_a_thing_is_learned_and_a_visitor_in_its_place_counts(self):
        def look(c, t, conf, x=90):
            c.wants(t, MOVE, SIZE)
            return c.found(t, person(conf, x=x), 768)
        c = PersonCheck()
        for t in range(0, 600, 60):                        # a coat on its hook, recognised now and then
            self.assertIsNone(look(c, t, .5))
        self.assertIsNone(look(c, 700, .5)); self.assertIsNone(look(c, 704, .55, x=95), "the coat")
        self.assertIsNone(look(c, 760, .72)); self.assertTrue(look(c, 762, .7), "somebody in front of it")
        c = PersonCheck()
        for t in range(0, 600, 60): look(c, t, .5, x=60)
        self.assertIsNone(look(c, 700, .5, x=130)); self.assertTrue(look(c, 704, .5, x=130), "somebody beside it")
        c = PersonCheck()                                  # the place where somebody sat for ten minutes (25 December, 18:14)
        for t in range(0, 600, 10): look(c, t, .86)
        self.assertIsNone(look(c, 700, .81)); self.assertTrue(look(c, 701, .8), "the next visitor")
        c = PersonCheck()                                  # somebody who stays: again after the quiet minute
        self.assertIsNone(look(c, 0, .5)); self.assertTrue(look(c, 1, .5))
        self.assertIsNone(look(c, 70, .5)); self.assertTrue(look(c, 71, .5))
        for t in range(9000, 9600, 60): look(c, t, .5)
        self.assertIsNone(look(c, 14000, .5)); self.assertTrue(look(c, 14001, .5), "forgotten after an hour")

    def test_a_visitor_who_is_not_recognised_at_once(self):
        c = PersonCheck()                                  # as in the recording of 2026-12-27: 10 s from the first move to the first find
        self.watch(c, 0, 600, lambda t: [(700, 100, 200, 300)] if t % 6 < 2 else [])
        looks, alert = self.watch(c, 600, 30, lambda t: [(420, 550, 70, 180)], lambda t: person(x=420, y=550, w=70, h=170) if t > 610 else [])
        self.assertTrue(alert and alert - 610 < 1.2, (looks, alert))

    def test_a_visitor_in_front_of_the_tree(self):
        c = PersonCheck()
        tree = lambda t: [(700, 100, 200, 300)] if t % 6 < 2 else []
        self.watch(c, 0, 600, tree)
        looks, alert = self.watch(c, 600, 30, lambda t: [(700, 100, 200, 300)], lambda t: person(x=750, y=150))
        self.assertTrue(alert and alert - 600 < 5, (looks, alert))

    def test_the_cameras_own_find_makes_it_look_at_once(self):
        tree = lambda t: [(700, 100, 200, 300)]
        times = []
        for hint in (False, True):
            c = PersonCheck(); self.watch(c, 0, 600, tree)
            c.looked = 600
            if hint: c.hint(600)
            times.append(self.watch(c, 600, 4, tree)[0][0])
        self.assertEqual(times, [603, 600.5])

    def test_no_more_than_a_few_quick_looks_at_changing_places(self):
        c = PersonCheck()                                  # rain, or a light that goes on and off
        looks, _ = self.watch(c, 0, 600, lambda t: [(int(t * 7919) % 900, int(t * 104729) % 600, 100, 100)])
        self.assertLess(len(looks), 600 * .55)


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
        self.assertGreaterEqual(cam_nvr.PI_AI.person_alerts, 1); self.assertEqual(hub.DOORBELL.recent(), [])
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

    def test_the_boards_own_finds_raise_no_alert_here(self):
        told = []
        observe, hub.DOORBELL.observe = hub.DOORBELL.observe, lambda *a: told.append(a[0])
        model, hub.MODEL_PATH = hub.MODEL_PATH, W / "model"
        conf = W / "conf" / "cam-a.env"; before = conf.read_text()
        try:
            hub.esp32_doorbell("cam-a", person(.9)); self.assertEqual(told, ["cam-a"], "without PERSON_CHECK, the board decides")
            conf.write_text(before + "PERSON_CHECK=1\n")
            hub.esp32_doorbell("cam-a", person(.9)); self.assertEqual(len(told), 1)
            hub.MODEL_PATH = W / "none"
            hub.esp32_doorbell("cam-a", person(.9)); self.assertEqual(len(told), 2, "the Pi can't look without its model")
        finally:
            hub.DOORBELL.observe, hub.MODEL_PATH = observe, model; conf.write_text(before)
        cam_nvr.PI_AI.person.hinted = 0
        cam_nvr.PI_AI.hint(person(label="dog")); self.assertEqual(cam_nvr.PI_AI.person.hinted, 0)
        cam_nvr.PI_AI.hint(person()); self.assertGreater(cam_nvr.PI_AI.person.hinted, 0)

    def test_unknown_camera(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(cam_nvr.HUB_URL + "/api/v1/person", b"x", {"X-Camera-Id": "nobody"}))
        self.assertEqual(e.exception.code, 400)


class Capture(unittest.TestCase):
    def test_motion_is_searched_but_not_shown_when_it_is_switched_off(self):
        offered, shown, kept = [], [], (cam_nvr.PI_AI.offer, cam_nvr.Events.update, cam_nvr.MOTION_ENABLED, cam_nvr.cv2.VideoCapture, cam_nvr.pair_camera, cam_nvr.current_cam_url)

        class Camera:
            n = 0
            def __init__(self, *a): pass
            def isOpened(self): return True
            def release(self): pass
            def read(self):
                Camera.n += 1
                time.sleep(.005)
                f = np.full((768, 1024, 3), 90, np.uint8)
                if Camera.n > 60: f[200:600, 300 + Camera.n:400 + Camera.n] = 220
                if Camera.n == 90: raise EOFError
                return True, f
        cam_nvr.PI_AI.offer = lambda frame, boxes=(): offered.append(list(boxes))
        cam_nvr.Events.update = lambda self, frame, boxes, now: shown.append(list(boxes))
        cam_nvr.MOTION_ENABLED, cam_nvr.cv2.VideoCapture = False, Camera
        cam_nvr.pair_camera, cam_nvr.current_cam_url = lambda url: None, lambda look=True: "http://x/"
        fps, cam_nvr.MOTION_FPS = cam_nvr.MOTION_FPS, 0
        try:
            with self.assertRaises(EOFError):
                cam_nvr.capture_loop()
        finally:
            cam_nvr.PI_AI.offer, cam_nvr.Events.update, cam_nvr.MOTION_ENABLED, cam_nvr.cv2.VideoCapture, cam_nvr.pair_camera, cam_nvr.current_cam_url = kept
            cam_nvr.MOTION_FPS = fps
        self.assertFalse(any(offered[:60]))
        self.assertTrue(any(offered[60:]))
        self.assertFalse(any(shown))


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
