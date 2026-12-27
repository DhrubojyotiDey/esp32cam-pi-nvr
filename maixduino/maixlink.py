# maixlink.py -- K210 side of the "maixlink" SPI transport to the MaixDuino's ESP32.
#
# MaixPy v0.6.3 / MicroPython 1.x: ustruct, no f-strings, no typing.
#
# The K210 (SPI master) hands complete MXF1 frame records to the ESP32 (SPI slave, DMA),
# which keeps ONE long-lived TCP POST /api/v1/local-stream open to the Pi hub and forwards
# whole records (newest wins when backed up). TRANSPORT 'spi' only works with the maixlink
# ESP32 firmware (maixduino/esp32-maixlink/); the stock Sipeed firmware speaks another protocol.
#
# Wiring (as in the link-speed test: 2.58 MB/s SPI, 1.57 MB/s end to end at 30 MHz):
#   K210 pin 27 SCK, 28 MOSI, 26 MISO (SPI1, mode 0, MSB first)  -> ESP32 18 / 14 / 23
#   K210 pin 25 CS   (GPIOHS21, driven by software)              -> ESP32 5
#   K210 pin 9  RDY  (GPIOHS20, input, high = slave armed)       <- ESP32 25
#   K210 pin 8  EN   (GPIOHS22, output, ESP32 EN/reset, high = run)
#
# ---------------------------------------------------------------------------------------
# WIRE PROTOCOL: matches maixduino/esp32-maixlink/src/maixlink_proto.h (firmware 1.0).
# That header is the source of truth; this is a copy for reading convenience.
# SPI-header integers are LITTLE endian. The MXF1 record inside keeps BIG endian lengths.
#
# MOSI chunk header (16 bytes), then payload, then pad to a multiple of 4:
#   0  4  magic  b'MLK1'
#   4  2  seq    u16, +1 per DATA transaction (POLL does not count), wraps
#   6  1  flags  bit0 FIRST, bit1 LAST, bit2 POLL (status only), bit3 SUM32
#   7  1  rsv    0
#   8  2  len    payload bytes in this transaction, 0..16368
#  10  2  rsv    0
#  12  4  check  CRC-32 (zlib / ubinascii.crc32) of the payload, or with SUM32 the
#                byte sum of the payload mod 2^32
# Transaction length N: multiple of 4, 16 <= N <= 16384. This module always clocks at
# least 32 bytes so the whole status struct comes back on MISO.
#
# MISO status (first 32 bytes of every transaction; typically 1-2 transactions old):
#   0  4  magic b'MLS1'      4 1 fw_major   5 1 fw_minor
#   6  1  flags bit0 wifi_up, bit1 link_up (TCP POST open), bit2 udp_build, bit3 record_open
#   7  1  rec_slots (free record descriptors, 0..16)
#   8  2  ring_free_kb       10 2 last_seq (last valid DATA chunk)
#  12  4  forwarded          16 4 dropped          20 4 bad
#  24  2  last_error (sticky, ERRORS below)        26 2 status_seq
#  28  4  status_sum = sum of bytes 0..27 mod 2^32 (discard the struct if wrong)
#
# Master sequence: wait RDY high (timeout) -> CS low -> write_readinto(first 32 bytes) ->
# write(rest of payload, pad) -> CS high -> wait >= 20 us before looking at RDY again
# (the slave keeps 2 buffers armed, so RDY is often high again at once).
# ---------------------------------------------------------------------------------------
import time, ustruct, ujson, gc

try:
    import ubinascii
    _crc32 = ubinascii.crc32
except Exception:
    _crc32 = None

HDR = 16
ST_LEN = 32
TRANS_MAX = 16384
MAGIC_TX = b'MLK1'
MAGIC_ST = b'MLS1'
F_FIRST = 1
F_LAST = 2
F_POLL = 4
F_SUM32 = 8

S_WIFI = 1
S_LINK = 2
S_UDP = 4
S_RECOPEN = 8

ERRORS = ('none', 'bad_magic', 'bad_len', 'bad_check', 'bad_seq', 'bad_record', 'too_big', 'ring_full',
          'connect', 'send', 'watchdog', 'wifi_down', 'hub_closed', 'stale', 'short')

_TX_FMT = '<HBBHHI'             # header bytes 4..15 (magic preset once; avoids the 's' format)
_ST_FMT = '<BBBBHHIIIHHI'       # status bytes 4..31


LOG_HOOK = None      # maixcam sets this to copy link events into /flash/bootlog.txt

def log(*a):
    print('ML', *a)
    if LOG_HOOK:
        LOG_HOOK('ML ' + ' '.join(str(x) for x in a))


def _wifi_en_pin(default=8):
    try:
        f = open('/flash/config.json')
        p = int(ujson.loads(f.read())['board_info']['WIFI_EN'])
        f.close()
        return p
    except Exception:
        return default


class Link:
    """SPI master side of maixlink. Per-transaction buffers are preallocated."""

    def __init__(self, baud=30000000, xfer=16384, crc=True, rdy_timeout_ms=200, gap_us=25,
                 sck=27, mosi=28, miso=26, cs_pin=25, rdy_pin=9, en_pin=None, skip_when_full=False):
        self.baud = baud
        xfer = min(xfer, TRANS_MAX) & ~3
        self.xfer = max(xfer, 64)                # transaction size incl. the 16-byte header
        self.cap = self.xfer - HDR               # payload bytes per transaction
        # CRC-32 in C if this MaixPy build has ubinascii.crc32, else SUM32 (sum() in C, slower)
        self.use_crc = bool(crc) and _crc32 is not None
        # Full duplex (status on MISO) froze the K210 and ESP32 at 30 MHz on 2026-12-20,
        # and the status bits came back shifted by 3; send-only is the default until fixed.
        self.duplex = False
        self.rdy_timeout_ms = rdy_timeout_ms
        self.gap_us = gap_us
        self.pins = (sck, mosi, miso, cs_pin, rdy_pin, _wifi_en_pin() if en_pin is None else en_pin)
        self.skip_when_full = skip_when_full
        self.skipped = False
        self.spi = None
        self.cs = self.rdy = self.en = None
        self.txh = bytearray(ST_LEN)            # 16-byte header + first 16 payload bytes
        self.rxh = bytearray(ST_LEN)            # status struct
        self.mxh = bytearray(12)                # b'MXF1' + >II meta_len jpeg_len
        self.mxh_mv = memoryview(self.mxh)
        for i in range(4):
            self.txh[i] = MAGIC_TX[i]
            self.mxh[i] = b'MXF1'[i]
        self.pad = memoryview(bytearray(4))
        self.seq = 0
        self.st_valid = False
        self.st_major = self.st_minor = self.st_flags = self.st_slots = 0
        self.st_ring_kb = self.st_last_seq = self.st_fwd = self.st_drop = self.st_bad = 0
        self.st_err = self.st_sseq = 0
        self.reset_counters()

    def reset_counters(self):
        self.n_rec = 0          # records fully clocked out
        self.n_rec_fail = 0     # records aborted (RDY timeout)
        self.n_rec_skip = 0     # records not sent (skip_when_full)
        self.n_xfer = 0
        self.n_bytes = 0        # payload bytes clocked out
        self.n_rdy_to = 0       # RDY never went high within rdy_timeout_ms
        self.n_st_bad = 0       # status magic/sum wrong (torn read, MISO errors, wrong firmware)
        self.us_spi = 0         # time inside transactions incl. the RDY wait
        self.us_wait = 0        # time waiting for RDY
        self.base = (self.st_fwd, self.st_drop, self.st_bad)   # ESP32 counters at reset
        self.t0 = time.ticks_ms()

    # ---- hardware -------------------------------------------------------------------
    def _spi_new(self):
        from machine import SPI
        sck, mosi, miso = self.pins[0], self.pins[1], self.pins[2]
        if self.spi:
            try:
                self.spi.deinit()
            except Exception:
                pass
        self.spi = SPI(SPI.SPI1, mode=SPI.MODE_MASTER, baudrate=self.baud, polarity=0, phase=0, bits=8,
                       firstbit=SPI.MSB, sck=sck, mosi=mosi, miso=miso)

    def spi_speed_ok(self, tries=5):
        """About half the boots on 2026-12-20 got an SPI clock ~150x too slow (a 6 KB write took ~266 ms).
        Time a 4 KB write with CS high (the ESP32 ignores it); re-create the SPI until it runs at speed."""
        buf = bytearray(4096)
        for i in range(tries):
            t = time.ticks_us()
            self.spi.write(buf)
            us = time.ticks_diff(time.ticks_us(), t)
            if us < 8000:                       # 4 KB at 30 MHz is ~1.1 ms
                if i:
                    log('spi speed fixed after %d re-inits (%d us per 4 KB)' % (i, us))
                return True
            log('spi slow: %d us per 4 KB, re-init %d' % (us, i + 1))
            self._spi_new()
            time.sleep_ms(20)
        return False

    def open(self, pulse=False):
        from machine import SPI
        from Maix import GPIO
        from fpioa_manager import fm
        sck, mosi, miso, cs_pin, rdy_pin, en_pin = self.pins
        fm.register(cs_pin, fm.fpioa.GPIOHS21, force=True)
        self.cs = GPIO(GPIO.GPIOHS21, GPIO.OUT)
        self.cs.value(1)
        fm.register(rdy_pin, fm.fpioa.GPIOHS20, force=True)
        self.rdy = GPIO(GPIO.GPIOHS20, GPIO.IN)
        fm.register(en_pin, fm.fpioa.GPIOHS22, force=True)
        self.en = GPIO(GPIO.GPIOHS22, GPIO.OUT)
        self.en.value(1)
        if pulse:
            self.esp32_reset()
        self._spi_new()
        log('open', self.spi, 'xfer', self.xfer, 'check', 'crc32' if self.use_crc else 'sum32', 'en', en_pin)
        return self

    def close(self):
        if self.spi:
            try:
                self.spi.deinit()
            except Exception:
                pass
        self.spi = None

    def esp32_reset(self, low_ms=250, settle_ms=1000, wait_wifi_ms=0):
        """Long EN pulse (as esp32_pulse() in maixcam.py). Optionally wait until the ESP32 reports wifi_up."""
        if self.en is None:
            from Maix import GPIO
            from fpioa_manager import fm
            fm.register(self.pins[5], fm.fpioa.GPIOHS22, force=True)
            self.en = GPIO(GPIO.GPIOHS22, GPIO.OUT)
        self.en.value(0)
        time.sleep_ms(low_ms)
        self.en.value(1)
        time.sleep_ms(settle_ms)                # READY stays low ~100-300 ms after EN high
        log('esp32 EN pulse on pin', self.pins[5])
        if wait_wifi_ms and self.spi:
            t = time.ticks_ms()
            while time.ticks_diff(time.ticks_ms(), t) < wait_wifi_ms:
                if self.poll() and self.st_flags & S_WIFI:
                    return True
                time.sleep_ms(200)
            return False
        return True

    def ensure(self, wait_ms=15000):
        """Wait for the ESP32 to answer with wifi_up. If it does not answer at all within 3 s, or
        Wi-Fi is still down after wait_ms, pulse EN once and wait again. Returns True when up."""
        if not self.duplex:   # no status in send-only mode: READY high = slave armed
            for attempt in (0, 1):
                t = time.ticks_ms()
                while time.ticks_diff(time.ticks_ms(), t) < wait_ms:
                    if self.rdy.value():
                        return True
                    time.sleep_ms(50)
                if attempt == 0:
                    log('esp32 READY never high, EN reset')
                    self.esp32_reset()
            return False
        for attempt in (0, 1):
            t = time.ticks_ms()
            seen = False
            while time.ticks_diff(time.ticks_ms(), t) < wait_ms:
                if self.poll():
                    seen = True
                    if self.st_flags & S_WIFI:
                        return True
                elif not seen and time.ticks_diff(time.ticks_ms(), t) > 3000:
                    break                        # not answering: the stuck-after-power-cycle case
                time.sleep_ms(200)
            if attempt == 0:
                log('esp32 not ready (answering %s), EN reset' % seen)
                self.esp32_reset()
        return False

    # ---- one transaction ------------------------------------------------------------
    def _xfer(self, flags, pieces, plen, check):
        """pieces: memoryviews whose lengths add up to plen. Returns False on RDY timeout."""
        rdy = self.rdy
        t0 = time.ticks_us()
        lim = self.rdy_timeout_ms * 1000
        while rdy.value() == 0:
            if time.ticks_diff(time.ticks_us(), t0) > lim:
                self.n_rdy_to += 1
                return False
        t1 = time.ticks_us()
        txh = self.txh
        poll = flags & F_POLL
        ustruct.pack_into(_TX_FMT, txh, 4, 0 if poll else self.seq, flags, 0, plen, 0, check)
        # The first 16 payload bytes go into txh[16:32], so one full-duplex call returns all
        # 32 status bytes. Only these 16 bytes are copied per transaction.
        j = HDR
        pi = 0
        po = 0
        np = len(pieces)
        while j < ST_LEN and pi < np:
            p = pieces[pi]
            lp = len(p)
            while j < ST_LEN and po < lp:
                txh[j] = p[po]
                j += 1
                po += 1
            if po >= lp:
                pi += 1
                po = 0
        while j < ST_LEN:
            txh[j] = 0
            j += 1
        spi = self.spi
        self.cs.value(0)
        if self.duplex:
            spi.write_readinto(txh, self.rxh)
        else:
            spi.write(txh)      # send-only (measured stable); no status back
        if pi < np:
            if po:
                spi.write(pieces[pi][po:])
                pi += 1
            while pi < np:
                spi.write(pieces[pi])
                pi += 1
        if plen > HDR:
            r = (HDR + plen) & 3
            if r:
                spi.write(self.pad[:4 - r])
        self.cs.value(1)
        t2 = time.ticks_us()
        if self.duplex:
            self._parse()
        if not poll:
            self.seq = (self.seq + 1) & 0xFFFF
            self.n_bytes += plen
        self.n_xfer += 1
        self.us_wait += time.ticks_diff(t1, t0)
        self.us_spi += time.ticks_diff(t2, t0)
        d = self.gap_us - time.ticks_diff(time.ticks_us(), t2)
        if d > 0:
            time.sleep_us(d)
        return True

    def _parse(self):
        rx = self.rxh
        s = 0
        for i in range(28):
            s += rx[i]
        if (rx[0] != 0x4D or rx[1] != 0x4C or rx[2] != 0x53 or rx[3] != 0x31 or    # b'MLS1'
                s != (rx[28] | (rx[29] << 8) | (rx[30] << 16) | (rx[31] << 24))):
            self.n_st_bad += 1
            self.st_valid = False
            return False
        (self.st_major, self.st_minor, self.st_flags, self.st_slots, self.st_ring_kb, self.st_last_seq,
         self.st_fwd, self.st_drop, self.st_bad, self.st_err, self.st_sseq, _s) = ustruct.unpack_from(_ST_FMT, rx, 4)
        self.st_valid = True
        return True

    # ---- public API -----------------------------------------------------------------
    def poll(self):
        """Status-only transaction (32 bytes). True if a valid status came back."""
        if not self._xfer(F_POLL, (), 0, 0):
            return False
        return self.st_valid

    def status(self, poll=True):
        """Parsed ESP32 status as a dict. poll=False returns what the last transaction carried."""
        if poll:
            self.poll()
            self.poll()                          # status is 1-2 transactions old: second read is fresher
        e = self.st_err
        return {'valid': self.st_valid, 'version': '%d.%d' % (self.st_major, self.st_minor),
                'wifi_up': bool(self.st_flags & S_WIFI), 'tcp_up': bool(self.st_flags & S_LINK),
                'udp_build': bool(self.st_flags & S_UDP), 'record_open': bool(self.st_flags & S_RECOPEN),
                'free_slots': self.st_slots, 'ring_free_kb': self.st_ring_kb, 'last_seq': self.st_last_seq,
                'forwarded': self.st_fwd, 'dropped': self.st_drop, 'bad': self.st_bad,
                'last_error': e, 'last_error_name': ERRORS[e] if e < len(ERRORS) else str(e),
                'status_seq': self.st_sseq}

    def counters(self):
        dt = time.ticks_diff(time.ticks_ms(), self.t0) or 1
        b = self.base
        return {'rec': self.n_rec, 'rec_fail': self.n_rec_fail, 'rec_skip': self.n_rec_skip,
                'xfer': self.n_xfer, 'bytes': self.n_bytes, 'rdy_to': self.n_rdy_to, 'st_bad': self.n_st_bad,
                'spi_ms': self.us_spi // 1000, 'wait_ms': self.us_wait // 1000, 'ms': dt,
                'KBps': round(self.n_bytes * 1000.0 / 1024 / dt, 1),
                'esp_fwd': self.st_fwd - b[0], 'esp_drop': self.st_drop - b[1], 'esp_bad': self.st_bad - b[2],
                'esp_slots': self.st_slots, 'esp_ring_kb': self.st_ring_kb, 'esp_flags': self.st_flags,
                'esp_err': self.st_err}

    def send_record(self, meta, jpeg, meta_bytes=None):
        """Build b'MXF1' + >II + meta JSON + JPEG and clock it out in chunks.

        No record-sized copies: the 12-byte MXF1 header is a preallocated buffer, meta and JPEG
        are sent from memoryviews of the caller's objects, each transaction is several
        spi.write() calls in one CS-low window (only 16 payload bytes per transaction are copied,
        into the 32-byte full-duplex buffer). Returns True if every chunk was clocked out;
        delivery shows up later in the ESP32 counters (forwarded / dropped / bad).
        """
        self.skipped = False
        if meta_bytes is None:
            meta_bytes = ujson.dumps(meta).encode() if meta is not None else b''
        ml = len(meta_bytes)
        jl = len(jpeg)
        total = 12 + ml + jl
        if self.skip_when_full and self.st_valid and (self.st_slots == 0 or self.st_ring_kb * 1024 < total):
            self.n_rec_skip += 1
            self.skipped = True
            self.poll()                          # refresh so a draining queue is noticed
            return False
        ustruct.pack_into('>II', self.mxh, 4, ml, jl)
        segs = (self.mxh_mv, memoryview(meta_bytes), memoryview(jpeg))
        cap = self.cap
        use_crc = self.use_crc
        base = 0 if use_crc else F_SUM32
        si = 0
        so = 0
        off = 0
        while off < total:
            n = total - off
            if n > cap:
                n = cap
            pieces = []
            need = n
            c = 0
            while need:
                seg = segs[si]
                avail = len(seg) - so
                if avail <= 0:
                    si += 1
                    so = 0
                    continue
                k = avail if avail < need else need
                p = seg[so:so + k]
                pieces.append(p)
                if use_crc:
                    c = _crc32(p, c)
                else:
                    c += sum(p)
                so += k
                need -= k
            f = base
            if off == 0:
                f |= F_FIRST
            if off + n >= total:
                f |= F_LAST
            if not self._xfer(f, pieces, n, c & 0xFFFFFFFF):
                self.n_rec_fail += 1             # the next record starts with FIRST; ESP32 drops the partial one
                return False
            off += n
        self.n_rec += 1
        return True


class LinkStream:
    """Drop-in replacement for maixcam.Stream: same send(data, items, fid, ai_ms, ran).

    Returns 200 when the record was clocked out, 202 when skipped on purpose (skip_when_full),
    -1 on failure. After `reset_after` consecutive failures (RDY never high) it pulses ESP32 EN.
    """

    def __init__(self, link, w, h, reset_after=8):
        self.link = link
        self.w = w
        self.h = h
        self.fails = 0
        self.reset_after = reset_after
        self.resets = 0

    def open(self):
        pass

    def close(self):
        pass

    def send(self, data, items, fid, ai_ms, ran):
        m = ujson.dumps({'X-Frame-Id': fid, 'X-K210-Frame-Id': fid, 'X-K210-Ran': 1 if ran else 0,
                         'X-K210-Inference-Ms': ai_ms, 'X-Image-Width': self.w, 'X-Image-Height': self.h,
                         'X-Detections': items}).encode()
        try:
            ok = self.link.send_record(None, data, m)
        except Exception as e:
            log('send err', e)
            ok = False
        if ok:
            self.fails = 0
            return 200
        if self.link.skipped:
            return 202
        self.fails += 1
        if self.fails >= self.reset_after:
            log('esp32 not taking records, EN reset')
            self.link.esp32_reset()
            self.resets += 1
            self.fails = 0
        return -1


# ---- on-board benchmark used by tools/linkbench.py ----------------------------------
def _real_jpeg(q=50, framesize='QVGA'):
    import sensor
    sensor.reset()
    sensor.set_pixformat(sensor.RGB565)
    sensor.set_framesize(getattr(sensor, framesize))
    sensor.run(1)
    sensor.skip_frames(5)
    img = sensor.snapshot()
    img.compress(quality=q)
    d = img.to_bytes()
    del img
    gc.collect()
    return d


def bench(seconds=20, rec_size=0, baud=30000000, xfer=16384, crc=True, jpeg_q=50, report_ms=2000,
          fps_cap=0, pulse=False, framesize='QVGA', skip_when_full=False):
    """Send one real camera JPEG over and over for `seconds` (back to back, or at fps_cap).

    The maixlink firmware has no "do not forward" mode, so every record reaches the Pi hub and is
    recorded: a real JPEG is used so the hub/worker accept it. rec_size > JPEG size pads the JPEG
    with zero bytes after its end marker (decoders stop at EOI; verify hub 'rejected' stays 0).
    Prints 'LB {json}' every report_ms and one final 'LBRESULT {json}'.
    """
    gc.collect()
    data = _real_jpeg(jpeg_q, framesize)
    if rec_size and rec_size > len(data):
        data = data + bytes(rec_size - len(data))
    w, h = (640, 480) if framesize == 'VGA' else (320, 240)
    lk = Link(baud=baud, xfer=xfer, crc=crc, skip_when_full=skip_when_full).open(pulse=pulse)
    st = LinkStream(lk, w, h)
    lk.status()
    lk.reset_counters()
    t_end = time.ticks_add(time.ticks_ms(), seconds * 1000)
    t_rep = time.ticks_ms()
    period = (1000 // fps_cap) if fps_cap else 0
    fid = 0
    min_free = gc.mem_free()
    while time.ticks_diff(t_end, time.ticks_ms()) > 0:
        tf = time.ticks_ms()
        fid += 1
        st.send(data, [], fid, 0, 0)
        if period:
            d = period - time.ticks_diff(time.ticks_ms(), tf)
            if d > 0:
                time.sleep_ms(d)
        if time.ticks_diff(time.ticks_ms(), t_rep) >= report_ms:
            t_rep = time.ticks_ms()
            mf = gc.mem_free()
            if mf < min_free:
                min_free = mf
            c = lk.counters()
            c['gc'] = mf
            print('LB ' + ujson.dumps(c))
    ms = time.ticks_diff(time.ticks_ms(), lk.t0) or 1
    n = lk.n_rec
    time.sleep_ms(1500)                          # let the ESP32 drain, then read final counters
    lk.status()
    c = lk.counters()
    c['ms'] = ms
    c['KBps'] = round(lk.n_bytes * 1000.0 / 1024 / ms, 1)
    c['fps'] = round(n * 1000.0 / ms, 2)
    c['rec_bytes'] = len(data)
    c['gc_min'] = min_free
    c['check'] = 'crc32' if lk.use_crc else 'sum32'
    c['spi'] = str(lk.spi)
    c['resets'] = st.resets
    c['fw'] = '%d.%d' % (lk.st_major, lk.st_minor)
    print('LBRESULT ' + ujson.dumps(c))
    lk.close()
    return c
