"""The hub notes where a push camera's pictures come from (camera_address), so fw_update.py can reach its ESP32.
It does so only after a picture was accepted, not for anyone who merely names the camera."""
import http.client, json, struct, tempfile, threading, unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import camera_address
import nvr_hub

CID = "maixduino-gc0328"


class HubAddress(unittest.TestCase):
    def setUp(self):
        camera_address.DIR = Path(tempfile.mkdtemp())
        self.real = nvr_hub.workers, nvr_hub.ingest_frame
        nvr_hub.workers = lambda: {CID: {}}
        self.accept = True
        nvr_hub.ingest_frame = lambda cid, meta, raw: (200 if self.accept else 400, {})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), nvr_hub.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        nvr_hub.workers, nvr_hub.ingest_frame = self.real
        self.srv.shutdown(); self.srv.server_close()

    def stream(self, frames=1):
        meta = json.dumps({"X-Frame-Id": 1}).encode()
        body = b"".join(nvr_hub.STREAM_MAGIC + struct.pack(">II", len(meta), 4) + meta + b"\xff\xd8\xff\xd9"
                        for _ in range(frames))
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.request("POST", "/api/v1/local-stream", body=body, headers={"X-Camera-Id": CID})
        try:
            c.getresponse().read()
        except (http.client.HTTPException, OSError):
            pass                                          # the hub closes the stream when the body ends
        c.close()

    def wait(self):
        for _ in range(100):
            if camera_address.get(CID):
                return camera_address.get(CID)
            threading.Event().wait(0.05)
        return camera_address.get(CID)

    def test_address_is_noted_after_a_good_picture(self):
        self.stream()
        self.assertEqual(self.wait(), "127.0.0.1")

    def test_naming_the_camera_alone_notes_nothing(self):
        self.accept = False                               # pictures that the hub rejects
        self.stream(2)
        self.stream(0)                                    # and a stream with no picture at all
        self.assertIsNone(self.wait())


if __name__ == "__main__":
    unittest.main()
