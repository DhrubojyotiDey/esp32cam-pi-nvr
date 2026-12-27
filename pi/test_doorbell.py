#!/usr/bin/env python3
"""Unit tests for doorbell.py. Run: python3 pi/test_doorbell.py"""
import http.server, json, os, sys, tempfile, threading, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import doorbell

P = lambda c: [{"label": "person", "conf": c, "x": 1, "y": 1, "w": 5, "h": 9}]


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def make(tmp, extra="", sender=None, clock=None):
    env = os.path.join(tmp, "doorbell.env")
    with open(env, "w") as f:
        f.write("DOORBELL_CAMERAS=cam1\nSNAP_ROOT=%s\n%s" % (tmp, extra))
    sent = []
    def s(title, msg, photo):
        sent.append((title, msg, photo)); return True
    return doorbell.Doorbell(env, sender=sender or s, clock=clock or Clock()), sent


def wait_for(cond, t=2.0):
    end = time.time() + t
    while time.time() < end:
        if cond(): return True
        time.sleep(0.01)
    return False


class T(unittest.TestCase):
    def test_needs_three_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = Clock(); d, sent = make(tmp, clock=c)
            self.assertFalse(d.observe("cam1", P(0.9), b"\xff\xd8x"))
            c.t += 0.5; self.assertFalse(d.observe("cam1", P(0.9), b"\xff\xd8x"))
            c.t += 0.5; self.assertTrue(d.observe("cam1", json.dumps(P(0.9)), b"\xff\xd8x"))
            self.assertTrue(wait_for(lambda: len(d.recent()) == 1))
            self.assertEqual(sent, [])  # no NTFY_URL: nothing leaves the Pi
            a = d.recent()[0]
            self.assertEqual((a["id"], a["camera"], a["conf"]), (1, "cam1", 0.9))
            self.assertIsNotNone(d.photo_path("cam1", a["photo"]))
            self.assertEqual(d.recent(since=1), [])
            self.assertIsNone(d.photo_path("cam1", "../doorbell.env"))
            self.assertIsNone(d.photo_path("other", a["photo"]))
            self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(tmp, "cam1", "events.jsonl"))))
            self.assertTrue(os.listdir(os.path.join(tmp, "cam1", "doorbell")))

    def test_alerts_survive_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, _ = make(tmp, "CONFIRM_FRAMES=1\n")
            d.observe("cam1", P(0.9), b"\xff\xd8x")
            log = os.path.join(tmp, "cam1", "events.jsonl")
            self.assertTrue(wait_for(lambda: os.path.exists(log) and os.path.getsize(log)))
            with open(log, "a") as f: f.write('{"t": "2026-12-27T10:00:00", "event": "motion_start"}\n{"event": "doorbell_alert", "t"\n')
            again, _ = make(tmp, "CONFIRM_FRAMES=1\n")
            self.assertEqual(again.recent(), d.recent())
            self.assertIsNotNone(again.photo_path("cam1", again.recent()[0]["photo"]))
            again.observe("cam1", P(0.8), b"\xff\xd8x")
            self.assertTrue(wait_for(lambda: [a["id"] for a in again.recent()] == [1, 2]))

    def test_attach_photo_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, sent = make(tmp, "CONFIRM_FRAMES=1\nNTFY_URL=http://x/t\nATTACH_PHOTO=1\nLIVE_URL=http://pi.lan:8091/\n")
            self.assertTrue(d.observe("cam1", P(0.9), b"\xff\xd8x"))
            self.assertTrue(wait_for(lambda: len(sent) == 1))
            self.assertEqual(sent[0][2], b"\xff\xd8x")
            self.assertIn("http://pi.lan:8091/", sent[0][1])

    def test_low_conf_and_other_labels_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = Clock(); d, sent = make(tmp, clock=c)
            for _ in range(10):
                c.t += 0.2
                self.assertFalse(d.observe("cam1", P(0.5)))
                self.assertFalse(d.observe("cam1", [{"label": "dog", "conf": 0.99}]))
            self.assertEqual(sent, [])

    def test_window_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = Clock(); d, _ = make(tmp, clock=c)
            for _ in range(5):
                self.assertFalse(d.observe("cam1", P(0.9))); c.t += 2.0

    def test_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = Clock(); d, sent = make(tmp, "COOLDOWN_S=60\n", clock=c)
            fired = 0
            for _ in range(100):  # 50 s of a person in frame at 2 fps
                fired += d.observe("cam1", P(0.9)); c.t += 0.5
            self.assertEqual(fired, 1)
            c.t += 15
            for _ in range(3):
                fired += d.observe("cam1", P(0.9)); c.t += 0.5
            self.assertEqual(fired, 2)

    def test_other_camera_and_garbage(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, sent = make(tmp)
            self.assertFalse(d.observe("esp32cam-643200", P(0.99)))
            self.assertFalse(d.observe("cam1", "not json"))
            self.assertFalse(d.observe("cam1", {"label": "person"}))
            self.assertFalse(d.observe("cam1", [None, 5, {"label": "person", "conf": "x"}]))

    def test_sender_failure_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            def boom(*a): raise OSError("network down")
            c = Clock(); d, _ = make(tmp, "CONFIRM_FRAMES=1\nNTFY_URL=http://x/t\n", sender=boom, clock=c)
            self.assertTrue(d.observe("cam1", P(0.9)))
            self.assertTrue(wait_for(lambda: d.status()["send_errors"] == 1))
            self.assertIn("network down", d.status()["last_error"])

    def test_ntfy_put_with_photo(self):
        got = {}
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def _h(self):
                n = int(self.headers.get("Content-Length", 0))
                got.update(method=self.command, path=self.path, body=self.rfile.read(n),
                           title=self.headers.get("Title"), message=self.headers.get("Message"),
                           filename=self.headers.get("Filename"), auth=self.headers.get("Authorization"))
                self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
            do_PUT = do_POST = _h
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env = os.path.join(tmp, "e.env")
                open(env, "w").write("NTFY_URL=http://127.0.0.1:%d/topic123\nNTFY_TOKEN=tk\n" % srv.server_port)
                d = doorbell.Doorbell(env)
                self.assertTrue(d.send_ntfy("Person at the door", "cam saw a person", b"JPEGDATA"))
                self.assertEqual((got["method"], got["path"], got["body"]), ("PUT", "/topic123", b"JPEGDATA"))
                self.assertEqual((got["title"], got["filename"], got["auth"]), ("Person at the door", "door.jpg", "Bearer tk"))
                self.assertEqual(got["message"], "cam saw a person")
                self.assertTrue(d.send_ntfy("t", "text only"))
                self.assertEqual((got["method"], got["body"]), ("POST", b"text only"))
        finally:
            srv.shutdown()

    def test_unconfigured_send_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = doorbell.Doorbell(os.path.join(tmp, "missing.env"))
            with self.assertRaises(RuntimeError): d.send_ntfy("t", "m")
            self.assertFalse(d.status()["push_configured"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
