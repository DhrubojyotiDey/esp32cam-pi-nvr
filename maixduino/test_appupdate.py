#!/usr/bin/env python3
"""Tests appupdate.py (the K210's camera-program updater) on a PC against a simulated maixlink-2 ESP32.

    python3 maixduino/test_appupdate.py

The ESP32 here answers APPGET chunks with data blocks on the "UART" exactly as k210app.c does, can drop or damage
blocks, and prints STAT lines in between. MaixPy modules are replaced by small stand-ins.
"""
import binascii, hashlib, json, os, struct, sys, tempfile, time, types, unittest, zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "esp32-maixlink" / "tools"))
import make_k210_bundle                                              # noqa: E402


class Reset(Exception):
    pass


class Timer:
    TIMER2, CHANNEL3, MODE_ONE_SHOT, MODE_PERIODIC, UNIT_S, UNIT_MS = 2, 3, 0, 1, 0, 1
    made = []

    def __init__(self, *a, **k):
        self.kw, self.stopped = k, False
        Timer.made.append(self)

    def stop(self):
        self.stopped = True

    def deinit(self):
        pass


class FakeUart:
    def __init__(self):
        self.data = bytearray()

    def any(self):
        return len(self.data)

    def read(self, n):
        d = bytes(self.data[:n]); del self.data[:n]; return d


UART = FakeUart()


def _install_fakes():
    m = types.ModuleType("machine")
    m.reset = lambda: (_ for _ in ()).throw(Reset())
    m.Timer = Timer
    m.UART = lambda *a, **k: UART
    m.UART.UART2 = 2
    fpioa = types.ModuleType("fpioa_manager")
    fpioa.fm = types.SimpleNamespace(register=lambda *a, **k: None, fpioa=types.SimpleNamespace(UART2_RX=1))
    t = types.ModuleType("utime")
    t.offset = 0                                   # tests move the clock forward with this
    t.ticks_ms = lambda: int(time.monotonic() * 1000) + t.offset
    t.ticks_diff = lambda a, b: a - b
    t.sleep_ms = lambda ms: None
    t.sleep_us = lambda us: None
    t.time = time.time
    sys.modules.update(machine=m, fpioa_manager=fpioa, ujson=json, ustruct=struct, uhashlib=hashlib, ubinascii=binascii)
    return t


FAKE_TIME = _install_fakes()


class Esp32:
    """maixlink-2 as seen from the K210: SPI chunks in, UART bytes out."""
    def __init__(self, bundle, drop=(), damage=()):
        self.bundle, self.drop, self.damage, self.infos, self.asked = bundle, set(drop), set(damage), [], []

    def chunk(self, b):
        assert b[:4] == b"MLK1" and len(b) % 4 == 0
        seq, flags, _, n, _, check = struct.unpack_from("<HBBHHI", b, 4)
        assert flags & 4, "APPGET/APPINFO must carry POLL so that firmware 1.0 ignores them"
        if flags & 0x20:
            p = b[16:16 + n]
            assert zlib.crc32(p) == check
            self.infos.append(p)
        if flags & 0x10:
            self.asked.append(check)
            UART.data += b"STAT spi_KBps 0.0 tcp_KBps 0.0 rec 5 drop 0 | link 1\n"       # text can come in between
            if check in self.drop:
                self.drop.discard(check); return
            d = self.bundle[check:check + 1024]
            c = zlib.crc32(d)
            if check in self.damage:
                self.damage.discard(check); d = bytes([d[0] ^ 1]) + d[1:]
            UART.data += b"\xa5MXB" + struct.pack("<IHI", check, len(d), c) + d

    def offer(self, bundle=None):
        b = bundle or self.bundle
        UART.data += b"APPOFFER %s %d\n" % (hashlib.sha256(b).hexdigest()[:32].encode(), len(b))


class Link:
    def __init__(self, esp):
        self.esp, self.out = esp, bytearray()
        link = self
        self.rdy = types.SimpleNamespace(value=lambda: 1)
        self.cs = types.SimpleNamespace(value=lambda v: link._cs(v))
        self.spi = types.SimpleNamespace(write=lambda b: link.out.extend(b))

    def _cs(self, v):
        if v == 1 and self.out:
            self.esp.chunk(bytes(self.out)); self.out = bytearray()


class Test(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        sys.modules["time"] = FAKE_TIME
        sys.modules.pop("appupdate", None)
        sys.path.insert(0, str(HERE))
        import appupdate
        sys.modules["time"] = time
        self.u = appupdate
        appupdate._p = lambda n: str(self.d / n)
        appupdate.STATE, appupdate.DL, appupdate.MANUAL = str(self.d / "app_state.json"), str(self.d / "app.dl"), str(self.d / "app_manual")
        FAKE_TIME.offset = 0
        UART.data.clear(); Timer.made.clear()
        for n in ("maixcam.py", "maixlink.py"):
            (self.d / n).write_text("# old " + n + "\n")
        src = self.d / "src"; src.mkdir()
        (src / "maixcam.py").write_bytes(b"# new maixcam\r\n" + b"x = 1\n" * 3000)        # several blocks, CRLF on purpose
        (src / "maixlink.py").write_bytes(b"# new maixlink\n")
        self.bundle = make_k210_bundle.build(str(src))
        self.oid = hashlib.sha256(self.bundle).hexdigest()[:32]

    def run_offer(self, esp, link=None):
        link = link or Link(esp)
        esp.offer()
        with self.assertRaises(Reset):
            for _ in range(3):
                self.u.poll(link)
        return link

    def state(self):
        return json.loads((self.d / "app_state.json").read_text())

    def test_new_board_takes_the_program_and_keeps_the_old_one(self):
        self.u.boot()
        esp = Esp32(self.bundle)
        self.run_offer(esp)
        self.assertEqual((self.d / "maixcam.py").read_bytes(), b"# new maixcam\n" + b"x = 1\n" * 3000)   # whole file, LF only
        self.assertEqual((self.d / "maixlink.py").read_bytes(), b"# new maixlink\n")
        self.assertNotIn(b"\r\n", (self.d / "maixcam.py").read_bytes())
        self.assertEqual((self.d / "maixcam.py.bak").read_text(), "# old maixcam.py\n")
        st = self.state()
        self.assertEqual((st["id"], st["last"], st["starts"]), (self.oid, "trial", 0))
        self.assertEqual(esp.asked, list(range(0, len(self.bundle), 1024)))
        info = esp.infos[0]
        self.assertEqual((info[:4], info[4:20], info[20]), (b"MXI1", bytes(16), 0))      # nothing known before
        self.assertFalse((self.d / "app.dl").exists())

    def test_lost_and_damaged_blocks_are_asked_again(self):
        self.u.boot()
        esp = Esp32(self.bundle, drop={1024, 4096}, damage={2048})
        self.run_offer(esp)
        self.assertEqual(esp.asked.count(1024), 2)
        self.assertEqual(esp.asked.count(2048), 2)
        self.assertEqual(self.state()["id"], self.oid)

    def test_trial_ends_when_pictures_reach_the_pi(self):
        self.u.boot(); self.run_offer(Esp32(self.bundle))
        self.u.boot()                                                    # the restart after installing
        self.assertEqual(self.state()["starts"], 1)
        self.assertEqual(len(Timer.made), 1)
        esp = Esp32(self.bundle); link = Link(esp)
        UART.data += b"STAT spi_KBps 300.0 tcp_KBps 290.0 rec 100 drop 0 bad 0 reconn 1 heap 1 wifi x | link 1 queued 0\n"
        self.u.poll(link)
        self.assertEqual(self.state()["last"], "trial")
        UART.data += b"STAT spi_KBps 300.0 tcp_KBps 290.0 rec 140 drop 0 bad 0 reconn 1 heap 1 wifi x | link 1 queued 0\n"
        self.u.poll(link)
        self.assertEqual(self.state()["last"], "trial")                  # enough pictures, but not yet for 60 s
        FAKE_TIME.offset = self.u.CONFIRM_S * 1000 + 1000
        UART.data += b"STAT spi_KBps 300.0 tcp_KBps 290.0 rec 180 drop 0 bad 0 reconn 1 heap 1 wifi x | link 1 queued 0\n"
        self.u.poll(link)
        self.assertEqual(self.state()["last"], "ok")
        self.assertTrue(Timer.made[0].stopped)
        self.assertEqual(esp.infos[-1][20], 1)                           # told the ESP32: ok
        self.assertEqual(esp.infos[-1][4:20].hex(), self.oid)

    def test_no_pictures_on_two_starts_brings_the_old_program_back(self):
        self.u.boot(); self.run_offer(Esp32(self.bundle))
        self.u.boot(); self.u.boot()                                     # two starts that never proved themselves
        self.assertEqual(self.state()["last"], "trial")
        self.u.boot()
        st = self.state()
        self.assertEqual((st["last"], st["id"], st["rejected"]), ("rolled_back", "", [self.oid]))
        self.assertEqual((self.d / "maixcam.py").read_text(), "# old maixcam.py\n")
        esp = Esp32(self.bundle); esp.offer()                            # the same program again: not taken
        self.u.poll(Link(esp)); self.u.poll(Link(esp))
        self.assertEqual(esp.asked, [])
        self.assertEqual(esp.infos[-1][20], 3)

    def test_power_cut_while_swapping_is_finished_at_the_next_start(self):
        self.u.boot()
        esp = Esp32(self.bundle); link = Link(esp)
        swap = self.u._finish_swap

        def cut(files):                                                  # only the first file is swapped
            p = self.u._p(files[0]); os.rename(p, p + ".bak"); os.rename(p + ".new", p)
            raise Reset()
        self.u._finish_swap = cut
        esp.offer()
        with self.assertRaises(Reset):
            for _ in range(3): self.u.poll(link)
        self.u._finish_swap = swap
        self.assertEqual(self.state()["last"], "installing")
        self.u.boot()
        self.assertEqual((self.d / "maixlink.py").read_text(), "# new maixlink\n")
        self.assertEqual((self.d / "maixlink.py.bak").read_text(), "# old maixlink.py\n")
        self.assertEqual((self.state()["last"], self.state()["starts"]), ("trial", 1))

    def test_damaged_download_changes_nothing(self):
        self.u.boot()
        bad = bytearray(self.bundle); bad[-1] ^= 1
        esp = Esp32(bytes(bad)); link = Link(esp)
        UART.data += b"APPOFFER %s %d\n" % (self.oid.encode(), len(bad))   # id of the good one, bytes of a bad one
        for _ in range(3): self.u.poll(link)
        self.assertEqual((self.d / "maixcam.py").read_text(), "# old maixcam.py\n")
        self.assertFalse((self.d / "app.dl").exists())
        self.assertEqual(self.state()["last"] if (self.d / "app_state.json").exists() else "unknown", "unknown")

    def test_refuses_files_that_must_change_by_usb_only(self):
        for bad in ("boot.py", "appupdate.py", "wifi.cfg", "../x.py"):
            data = b"print(1)\n"
            b = b"MXA1" + struct.pack("<H", 1) + bytes([len(bad)]) + bad.encode() + struct.pack("<I", len(data)) \
                + hashlib.sha256(data).digest() + data
            self.u.boot()
            esp = Esp32(b); esp.offer(b)
            for _ in range(3): self.u.poll(Link(esp))
            self.assertEqual(len(esp.asked), 1, bad)                    # downloaded, then refused
            self.assertFalse((self.d / (bad + ".new")).exists(), bad)
            self.assertEqual((self.d / "maixcam.py").read_text(), "# old maixcam.py\n")

    def test_manual_flag_switches_offers_off(self):
        (self.d / "app_manual").write_text("1")
        self.u.boot()
        esp = Esp32(self.bundle); esp.offer()
        self.u.poll(Link(esp))
        self.assertEqual(esp.asked, [])

    def test_bundle_tool_leaves_out_the_usb_only_files(self):
        self.assertNotIn("boot.py", make_k210_bundle.BUNDLE)
        self.assertNotIn("appupdate.py", make_k210_bundle.BUNDLE)
        real = make_k210_bundle.build(str(HERE))
        self.assertEqual(real[:4], b"MXA1")
        names, o = [], 6
        for _ in range(struct.unpack_from("<H", real, 4)[0]):
            n = real[o]; names.append(real[o + 1:o + 1 + n].decode()); o += 1 + n + 4 + 32
        self.assertEqual(names, ["maixcam.py", "maixlink.py"])          # never boot.py, appupdate.py or the Wi-Fi file


    def test_a_broken_log_file_is_left_alone_after_two_failures(self):
        opened = []
        real = open
        def bad(p, *a, **k):
            if str(p).endswith("bootlog.txt"):
                opened.append(p); raise OSError(24)
            return real(p, *a, **k)
        import builtins
        builtins.open = bad
        try:
            for _ in range(10):
                self.u.log("x")
        finally:
            builtins.open = real
        self.assertEqual(len(opened), 2)

    def test_power_cut_inside_a_state_save_keeps_the_record(self):
        self.u.boot(); self.run_offer(Esp32(self.bundle))
        st = self.state()
        os.rename(self.d / "app_state.json", self.d / "app_state.json.tmp")   # removed, not yet renamed
        self.assertEqual(self.u._load()["id"], st["id"])
        self.u.boot()
        self.assertEqual(self.state()["last"], "trial")

    def test_trial_timer_brings_the_old_program_back_on_the_next_start(self):
        self.u.boot(); self.run_offer(Esp32(self.bundle))
        self.u.boot()
        kw = Timer.made[0].kw
        self.assertEqual((kw["mode"], kw["unit"]), (Timer.MODE_PERIODIC, Timer.UNIT_MS))
        ticks = self.u.TRIAL_S * 1000 // kw["period"]
        for _ in range(ticks - 1):
            kw["callback"](None)                                         # still inside the 10 minutes
        self.assertEqual(self.state()["last"], "trial")
        with self.assertRaises(Reset):
            kw["callback"](None)                                         # 10 minutes and no proof
        self.u.boot()
        self.assertEqual(self.state()["last"], "rolled_back")
        self.assertEqual((self.d / "maixcam.py").read_text(), "# old maixcam.py\n")


if __name__ == "__main__":
    unittest.main()
