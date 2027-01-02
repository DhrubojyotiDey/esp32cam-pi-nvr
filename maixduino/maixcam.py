# maixcam.py -- MaixDuino GC0328 camera + on-board YOLOv2 labels, streamed to the Pi NVR.
#
# Pi has priority: the LCD preview is OFF (the K210 spends every cycle on capture, YOLO, JPEG
# and the network). lcd.init() is still required: the ESP32 Wi-Fi coprocessor shares the SPI
# bus with the LCD, and wifi.reset() fails with "Get version fail" without it.
#
# Frame path:  sensor.snapshot() (320x240) -> kpu.run_yolo2() on the same frame ->
#              img.compress() in place -> POST /api/v1/local-frame on the Pi hub with the labels
#              in X-Detections. The Pi draws the boxes on its live view and records the frame.
#
# Why 320x240 and not 640x480: the 20-class YOLOv2 kmodel takes about 1.36 MB of the 2.6 MB
# system heap and a VGA sensor needs about 1.5 MB, so both do not fit (measured). The model
# input is 320x240 anyway.
import gc, os, time, socket, ujson, ustruct
import lcd, sensor
import KPU as kpu

PI_HOST = '192.168.0.196'
HUB_PORT = 8080
CAM_ID = 'maixduino-gc0328'
W, H = 320, 240
# Frame size. None = native QVGA (full field of view). A (w, h) tuple = centre crop of the sensor's VGA
# output, so it narrows the view; w and h must be multiples of 8. Measured 2026-12-20: full VGA tops out
# at ~13 fps (JPEG alone ~71 ms), so crops are the only way above 320x240 at 15 fps or more.
WINDOW = (640, 480)   # owner's choice 2026-12-20: full view at full detail, 11.9 fps at the Pi (q30).
                      # (512, 384) = middle 80% crop at 16.1 fps; None = full view 320x240 at ~22.5 fps.
WINDOW_Q = 30         # JPEG quality used with a crop (q40 at 512x384 drops to 14.6 fps)
WDT_MS = 8000     # K210 watchdog for the main loop; 0 = off
JPEG_Q = 50
YOLO_EVERY = 3     # run the K210 on every Nth frame; boxes from the last inference are re-sent in between
DUAL_BUFF = True   # sensor double buffering: capture overlaps YOLO/JPEG/network. Needs the MaixPy v0.6.3
                   # *minimum* firmware: on the full build JPEG compress runs Out of Memory (measured).
                   # 3-min runs on minimum fw, 2026-12-19: yolo/3 18.2 fps, yolo/2 15.2 fps (was 11.8).
FAST_JPEG = True   # 2026-12-26: custom MaixPy build adds a faster dual-core 4:2:0 encoder, selected with
                   # compress(quality=100+q). Stock firmware rejects q>100: the app then falls back by itself.
AUTO_LEVELS = True # 2026-12-26: with FAST_JPEG, stretch contrast from the previous frame's histogram (fixes the
                   # whitish/hazy picture; gain <= 3x, adapts day and night). compress(quality=200+q).
LCD_EVERY = 0      # 0 = LCD preview off; N = show every Nth frame (keeps lcd initialised, ~170 KB heap)
ADAPT_Q = False    # adapt JPEG quality to the link speed (was needed with one TCP connection per frame)
USE_STREAM = True  # one long-lived POST /api/v1/local-stream instead of a new connection per frame
THREADED = False   # send each frame from a second thread while the next one is captured
TRANSPORT = 'spi'  # 'spi'  = maixlink ESP32 firmware (esp32-maixlink/): MXF1 records over SPI, the
                   #          ESP32 holds the POST to the hub (maixlink.py). Default since 2026-12-20.
                   # 'wifi' = stock Sipeed ESP32 firmware + network_esp32 sockets.
                   # Must match the firmware flashed on the ESP32.
SPI_BAUD = 30000000
SPI_XFER = 16384   # SPI transaction size incl. the 16-byte maixlink chunk header (<= 16384)
SPI_CRC = True
SENSOR_FREQ = 24000000
MAX_JPEG = 60000
CONF = 0.5          # 2026-12-25: 0.6 -> 0.5 for all 20 classes (doorbell person alerts keep 0.6 on the Pi).
# was: CONF = 0.6  # 0.4 produced a false "person" on an empty scene (measured earlier)
NMS = 0.3
# Distant people (2026-12-26): YOLO's 320x240 input is the 640x480 frame halved, so a person far away
# is only ~10-20 px tall there. Every other YOLO run instead looks at a 320x240 crop at full detail
# (2x zoom). The crops cycle along the middle band of the picture, where far-away people appear.
# Boxes from the last full-view run and the last crop run are shown together.
TILES = ((320, 100), (160, 120), (320, 100), (0, 120))   # (x, y) of 320x240 crops in the 640x480 frame;
                   # the right side (lane and doorway, as the camera points on 2026-12-26) gets every other crop
TILE_EVERY = 2     # 1 of every N YOLO runs is a crop; 0 = full view only
# Software white balance (2026-12-25): the GC0328's own AWB left a green cast under the room lamp
# (R/G 0.85, B/G 0.80). With it off, the app nudges the red/blue gains every 30 frames so the scene
# averages neutral (grey world). Measured: R/G 0.99, B/G 1.00 with 0% clipping.
WB_SOFT = True
SENSOR_TUNE = {'contrast': -1, 'saturation': 2}   # 2026-12-25: contrast 2 clipped 67% of the picture to white and lost colour; -1/sat 2 = 0% clipped, saturation 8 -> 48
# was: SENSOR_TUNE = {'contrast': 2}   # -2..2; contrast 2 doubled picture contrast (stddev 32 -> 76) on 2026-12-20
AEC_TARGET = 0x30   # back from 0x40 on 2026-12-25 with the colour fix; was   # GC0328 auto-exposure target (0x30 before 2026-12-20; 0x40 brightens after the contrast boost)
CLASSES = ['aeroplane', 'bicycle', 'bird', 'boat', 'bottle', 'bus', 'car', 'cat', 'chair', 'cow',
           'diningtable', 'dog', 'horse', 'motorbike', 'person', 'pottedplant', 'sheep', 'sofa',
           'train', 'tvmonitor']
ANCHOR = (1.889, 2.5245, 2.9465, 3.94056, 3.99987, 5.3658, 5.155437, 6.92275, 6.718375, 9.01025)


def log(*a):
    print('MC', *a)


# Boot log on the board's flash, for tests away from the PC (charger): one line per boot and per link
# event, read back over serial afterwards. Kept under ~6 KB. Added 2026-12-20 for the unplug test.
BOOTLOG = '/flash/bootlog.txt'
BOOT_NO = 0


BLOG_FAILS = 0


def blog(msg):
    global BLOG_FAILS
    if BLOG_FAILS >= 2:                   # damaged file: each failed open keeps a handle here (OSError 24, 2026-12-27)
        return
    try:
        try:
            mode = 'a'
            if os.stat(BOOTLOG)[6] > 6000:
                with open(BOOTLOG) as f:
                    keep = f.read()[-3000:]
                with open(BOOTLOG, 'w') as f:
                    f.write(keep)
            mode = 'a'
        except OSError:
            mode = 'w'                    # SPIFFS here refuses 'a' on a missing file
        with open(BOOTLOG, mode) as f:
            f.write('b%d t%d %s\n' % (BOOT_NO, time.ticks_ms() // 1000, msg))
        BLOG_FAILS = 0
    except Exception as e:
        BLOG_FAILS += 1
        print('MC bootlog err', e)


def boot_start():
    global BOOT_NO
    try:
        with open('/flash/bootcount') as f:
            BOOT_NO = int(f.read() or 0) + 1
    except Exception:
        BOOT_NO = 1
    try:
        with open('/flash/bootcount', 'w') as f:
            f.write(str(BOOT_NO))
    except Exception:
        pass
    try:
        import machine
        cause = machine.reset_cause()
    except Exception:
        cause = '?'
    blog('boot cause %s' % cause)


def esp32_pulse(low_ms=250, settle_ms=2000):
    """Hold the ESP32 coprocessor's EN line low, release it, and wait for it to boot.

    At power-up the ESP32 sometimes boots into a state where it never answers the SPI
    version request ("Get version fail"); the short reset inside network.ESP32_SPI() does
    not clear it, but a long EN pulse does (measured 2026-12-19 by resetting EN from the
    PC: Wi-Fi came straight back). The EN pin number comes from /flash/config.json.
    """
    from Maix import GPIO
    from fpioa_manager import fm
    pin = 8
    try:
        f = open('/flash/config.json')
        pin = int(ujson.loads(f.read())['board_info']['WIFI_EN'])
        f.close()
    except Exception as e:
        log('config.json WIFI_EN not read, using 8:', e)
    fm.register(pin, fm.fpioa.GPIOHS11, force=True)
    en = GPIO(GPIO.GPIOHS11, GPIO.OUT)
    en.value(0)
    time.sleep_ms(low_ms)
    en.value(1)
    time.sleep_ms(settle_ms)
    log('esp32 EN pulse on pin', pin)


def wifi_up(timeout=25, tries=3):
    """Connect with the credentials saved by wifi_setup.py. Nothing secret is printed."""
    from network_esp32 import wifi
    lcd.init(freq=15000000)
    if not wifi.isconnected():
        ok = False
        for attempt in range(tries):
            esp32_pulse()
            # Software SPI first: on this board the hardware-SPI link sends ~10x slower
            # (measured 2026-12-19: 150 ms vs 13 ms per 3.7 KB frame on the same stream).
            for mode in (False, True):
                if wifi.reset(force=True, is_hard=mode):
                    ok = True
                    break
            if ok:
                break
            log('esp32 not answering, attempt', attempt + 1, 'of', tries)
        if not ok:
            return None
        f = open('/flash/wifi.cfg')
        cfg = ujson.loads(f.read())
        f.close()
        wifi.connect(cfg['ssid'], cfg['pw'])
        del cfg
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < timeout * 1000:
        if wifi.isconnected():
            return wifi.ifconfig()[0]
        time.sleep_ms(300)
    return None


def post(data, items, fid, ai_ms, ran):
    """One short HTTP/1.0 POST per frame (the hub closes the connection after each reply)."""
    s = socket.socket()
    try:
        s.settimeout(4)
        s.connect((PI_HOST, HUB_PORT))
        head = ('POST /api/v1/local-frame HTTP/1.0\r\nHost: ' + PI_HOST +
                '\r\nContent-Type: image/jpeg\r\nX-Camera-Id: ' + CAM_ID +
                '\r\nX-Image-Width: %d\r\nX-Image-Height: %d' % (W, H) +
                '\r\nX-Frame-Id: %d\r\nX-K210-Frame-Id: %d\r\nX-K210-Enabled: 1' % (fid, fid) +
                '\r\nX-K210-Inference-Ms: %d\r\nX-K210-Ran: %d' % (ai_ms, 1 if ran else 0) +
                '\r\nX-Detections: ' + ujson.dumps(items) +
                '\r\nContent-Length: %d\r\n\r\n' % len(data)).encode()
        s.send(head)
        pos = 0
        while pos < len(data):
            pos += s.send(data[pos:pos + 4096])
        return 200          # fire-and-forget: do not wait for the Pi to decode/draw/record the frame
    except Exception as e:
        log('post err', e)
        return -1
    finally:
        s.close()

class Stream:
    """One long-lived POST to the hub carrying every frame, like the ESP32-CAM's single
    MJPEG connection. A new TCP connection per frame cost ~130 ms on this board (the
    ESP32 coprocessor's connect/close); one open connection costs ~14 ms per 3.7 KB frame.
    Frame: b'MXF1' + uint32 meta_len + uint32 jpeg_len (big endian) + meta JSON + JPEG."""

    def __init__(self):
        self.s = None

    def open(self):
        s = socket.socket()
        s.settimeout(4)
        s.connect((PI_HOST, HUB_PORT))
        s.send(('POST /api/v1/local-stream HTTP/1.0\r\nHost: %s\r\nX-Camera-Id: %s\r\n'
                'Content-Type: application/x-maix-frames\r\n\r\n' % (PI_HOST, CAM_ID)).encode())
        self.s = s
        log('stream open')

    def close(self):
        if self.s:
            try:
                self.s.close()
            except Exception:
                pass
        self.s = None

    def send(self, data, items, fid, ai_ms, ran):
        try:
            if self.s is None:
                self.open()
            m = ujson.dumps({'X-Frame-Id': fid, 'X-K210-Frame-Id': fid, 'X-K210-Ran': 1 if ran else 0,
                             'X-K210-Inference-Ms': ai_ms, 'X-Image-Width': W, 'X-Image-Height': H,
                             'X-Detections': items}).encode()
            buf = b'MXF1' + ustruct.pack('>II', len(m), len(data)) + m + data
            pos = 0
            while pos < len(buf):
                n = self.s.send(buf[pos:pos + 4096])
                if not n:
                    raise OSError('send returned 0')
                pos += n
            return 200
        except Exception as e:
            log('stream err', e)
            self.close()
            return -1


class Sender:
    """Hands each JPEG to a second thread so the network send overlaps the next capture."""

    def __init__(self, st):
        import _thread
        self.st = st
        self.job = None
        self.rc = 200
        self.busy_ms = 0
        _thread.start_new_thread(self.loop, ())

    def loop(self):
        while True:
            j = self.job
            if j is None:
                time.sleep_ms(1)
                continue
            self.rc = self.st.send(*j)
            self.job = None

    def put(self, *args):
        t = time.ticks_ms()
        while self.job is not None:   # one frame in flight: wait, never drop (the Pi records them)
            time.sleep_ms(1)
        self.busy_ms += time.ticks_diff(time.ticks_ms(), t)
        rc = self.rc
        self.job = args
        return rc


def wb_init():
    sensor.__write_reg(0xfe, 0x00)
    g = [sensor.__read_reg(r) for r in (0x77, 0x78, 0x79)]
    sensor.__write_reg(0x42, sensor.__read_reg(0x42) & ~0x02)     # GC0328 AWB off; gains below
    return g


def wb_step(img, g, W, H):
    R = G = B = 0
    for y in range(12, H, 40):
        for x in range(12, W, 40):
            r, gg, b = img.get_pixel(x, y)
            m = max(r, gg, b)
            if 24 < m < 245:
                R += r; G += gg; B += b
    if G < 2000:
        return
    changed = False
    for i, v in ((0, R), (2, B)):
        ratio = v / G
        step = 3 if abs(ratio - 1) > 0.08 else 1
        if ratio < 0.97 and g[i] < 255:
            g[i] = min(255, g[i] + step); changed = True
        elif ratio > 1.03 and g[i] > 16:
            g[i] = max(16, g[i] - step); changed = True
    if changed:
        sensor.__write_reg(0xfe, 0x00)
        sensor.__write_reg(0x77, g[0])
        sensor.__write_reg(0x79, g[2])


def run(max_frames=0, yolo_every=None, dual=None, lcd_every=None, jpeg_q=None, adapt=None, stream=None,
        threaded=None, sensor_freq=None, transport=None, spi_baud=None, spi_xfer=None, window=None):
    global W, H
    window = WINDOW if window is None else (window or None)
    transport = TRANSPORT if transport is None else transport
    threaded = THREADED if threaded is None else threaded
    sensor_freq = SENSOR_FREQ if sensor_freq is None else sensor_freq
    yolo_every = YOLO_EVERY if yolo_every is None else yolo_every
    dual = DUAL_BUFF if dual is None else dual
    lcd_every = LCD_EVERY if lcd_every is None else lcd_every
    adapt = ADAPT_Q if adapt is None else adapt
    stream = USE_STREAM if stream is None else stream
    link = None
    if transport == 'spi':
        link = True     # opened after the camera starts: sensor.reset knocks the ESP32 into a
                        # watchdog reset (seen 2026-12-20), so the link must come up after it
        if lcd_every:
            lcd.init(freq=15000000)
        else:
            lcd.deinit()    # same heap reason as the wifi path below
    else:
        ip = wifi_up()
        log('wifi', ip)
        if ip is None:
            raise OSError('no wifi')
        time.sleep(2)
        if not lcd_every:
            lcd.deinit()    # frees about 170 KB of heap; without it JPEG compress fails after YOLO ran
    gc.collect()
    task = kpu.load(0x500000)
    kpu.init_yolo2(task, CONF, NMS, 5, ANCHOR)
    sensor.reset(freq=sensor_freq, dual_buff=dual)
    sensor.set_pixformat(sensor.RGB565)
    if window:
        sensor.set_framesize(sensor.VGA)
        sensor.set_windowing(window)
        W, H = window
    else:
        sensor.set_framesize(sensor.QVGA)
        W, H = 320, 240
    sx, sy = W / 320.0, H / 240.0
    try:
        sensor.__write_reg(0xfe, 0x00)
        sensor.__write_reg(0xd3, AEC_TARGET)
        if SENSOR_TUNE:
            for k, v in SENSOR_TUNE.items():
                getattr(sensor, 'set_' + k)(v)
    except Exception as e:
        log('aec write failed', e)
    sensor.run(1)
    sensor.skip_frames(3)
    wbg = None
    if WB_SOFT:
        try:
            sensor.skip_frames(20)        # let the sensor's AWB settle first, then take over
            wbg = wb_init()
        except Exception as e:
            log('wb init failed', e)
    if link:
        import maixlink
        link = maixlink.Link(baud=spi_baud or SPI_BAUD, xfer=spi_xfer or SPI_XFER, crc=SPI_CRC).open()
        # Camera start sometimes crashes the ESP32 a moment later, and a K210 caught mid-transfer then
        # stalls with no frames (seen 2 of ~12 starts). Give it time, then restart it cleanly once.
        time.sleep_ms(1500)
        link.esp32_reset()
        link.spi_speed_ok()
        # 2026-12-25: never give up on the Wi-Fi chip. Before, two failed tries ended in machine.reset(),
        # and on 24 Dec the board was then found idle at the console. Now it retries every 30 s and logs
        # each try in /flash/bootlog.txt, so a charger test shows whether the chip ever comes up.
        tries = 0
        while not link.ensure():
            tries += 1
            log('Wi-Fi chip not ready, try %d, next in 30 s' % tries)
            blog('wifi chip not ready, try %d, next in 30 s' % tries)
            time.sleep(30)
            link.esp32_reset()
            link.spi_speed_ok()
        if tries:
            blog('wifi chip up after %d retries' % tries)
        log('maixlink up')
        blog('link up')
    fid = 0
    last = []
    q = (WINDOW_Q if window else JPEG_Q) if jpeg_q is None else jpeg_q
    fastq = FAST_JPEG
    ema = 100.0
    if link:
        import maixlink
        st = maixlink.LinkStream(link, W, H)
    else:
        st = Stream() if stream else None
    sender = Sender(st) if (st and threaded) else None
    log('cfg size %dx%d %s' % (W, H, 'crop' if window and window != (640, 480) else 'full view'), 'yolo_every', yolo_every, 'dual', dual, 'lcd_every', lcd_every, 'q', q, 'adapt', adapt, 'stream', stream,
        'threaded', threaded, 'xclk', sensor_freq)
    fails = 0
    # Hardware watchdog: about 1 start in 6 stalls inside a C call before the first frame (seen
    # 2026-12-20, cause not yet found). If the loop stops feeding it for 8 s the K210 restarts and
    # boot.py starts the camera again. Only armed here, so the REPL and push tools are unaffected.
    wdt = None
    if WDT_MS:
        import machine
        wdt = machine.WDT(id=1, timeout=WDT_MS)
    t_win = time.ticks_ms()
    acc = [0, 0, 0, 0, 0]
    slow_resets = 0
    seen = {}
    yolo_n = 0
    items_full, items_tile = [], []
    # 2026-12-27: camera-program updates from the ESP32 (appupdate.py, which only changes by USB).
    upd = None
    if link:
        try:
            import appupdate
            upd = appupdate
        except ImportError:
            pass
    feed = wdt.feed if wdt else None
    while True:
        t0 = time.ticks_ms()
        if wdt:
            wdt.feed()
        if upd and fid % 5 == 0 and (sender is None or sender.job is None):   # never while the sender thread uses SPI
            try:
                upd.poll(link, feed)
            except Exception as e:
                log('appupdate', e)
        img = sensor.snapshot()
        t1 = time.ticks_ms()
        try:
            ran = fid % yolo_every == 0
            tile = None
            if ran and window == (640, 480) and TILE_EVERY and TILES:
                if yolo_n % TILE_EVERY == TILE_EVERY - 1:
                    tile = TILES[(yolo_n // TILE_EVERY) % len(TILES)]
                yolo_n += 1
            if not ran:
                res = None
            elif window and tile is not None:
                gc.collect()
                small = img.cut(tile[0], tile[1], 320, 240)   # full-detail crop (img.copy(roi) crashes MaixPy)
                small.pix_to_ai()
                res = kpu.run_yolo2(task, small)
                del small
            elif window:
                gc.collect()
                small = img.resize(320, 240)     # YOLO input is 320x240; boxes are scaled back below
                small.pix_to_ai()
                res = kpu.run_yolo2(task, small)
                del small
            else:
                res = kpu.run_yolo2(task, img)
        except Exception as e:
            log('yolo err', e)
            res = None
            ran = False
        t2 = time.ticks_ms()
        items = []
        if res:
            for r in res[:12]:
                x, y, w, h = r.rect()
                if tile is not None:
                    x, y = x + tile[0], y + tile[1]
                elif window:
                    x, y, w, h = int(x * sx), int(y * sy), int(w * sx), int(h * sy)
                lab = CLASSES[r.classid()]
                key = lab + ('@zoom' if tile is not None else '')   # log shows which view found it
                seen[key] = seen.get(key, 0) + 1
                items.append({'label': lab, 'conf': round(r.value(), 2), 'x': x, 'y': y, 'w': w, 'h': h})
        if ran:                      # keep the last full-view and last crop results, show both
            if tile is not None:
                items_tile = items
            else:
                items_full = items
            items = items_full + [d for d in items_tile if not any(
                f['label'] == d['label'] and abs(f['x'] - d['x']) < 24 and abs(f['y'] - d['y']) < 24 for f in items_full)]
            last = items
        else:
            items = last
        if wbg and fid % 30 == 0:
            try:
                wb_step(img, wbg, W, H)
            except Exception as e:
                log('wb err', e); wbg = None
        tl = time.ticks_ms()
        if lcd_every and fid % lcd_every == 0:
            lcd.display(img)
        tl2 = time.ticks_ms()
        if fastq:
            try:
                img.compress(quality=(200 if AUTO_LEVELS else 100) + q)
            except Exception as e:      # stock firmware: quality must be 1..100
                log('fast JPEG unavailable, using stock encoder:', e)
                fastq = False
                img.compress(quality=q)
        else:
            img.compress(quality=q)
        data = img.to_bytes()
        t3 = time.ticks_ms()
        fid += 1
        if len(data) > MAX_JPEG:
            rc = -2
        else:
            ai = time.ticks_diff(t2, t1) if ran else 0
            if sender:
                rc = sender.put(data, items, fid, ai, ran)
            else:
                rc = st.send(data, items, fid, ai, ran) if st else post(data, items, fid, ai, ran)
        t4 = time.ticks_ms()
        ema = (ema * 3 + time.ticks_diff(t4, t3)) / 4      # adapt JPEG quality to the Wi-Fi link speed
        if adapt and ema > 120 and q > 30:
            q -= 5
        elif adapt and ema < 60 and q < 85:
            q += 5
        del data, img
        fails = fails + 1 if rc not in (200, 202) else 0
        if fid == 1 or fid == 100:
            blog('frame %d sent rc %s' % (fid, rc))
        acc[0] += time.ticks_diff(t1, t0); acc[1] += time.ticks_diff(t2, t1)
        acc[2] += time.ticks_diff(t3, t2) - time.ticks_diff(tl2, tl); acc[3] += time.ticks_diff(t4, t3)
        acc[4] += time.ticks_diff(tl2, tl)
        if fid % 20 == 0:
            dt = time.ticks_diff(time.ticks_ms(), t_win)
            log('fps %.2f q %d cap %d yolo %d jpeg %d lcd %d net %d ms | seen %s | gc %dK' %
                (20000.0 / dt, q, acc[0] // 20, acc[1] // 20, acc[2] // 20, acc[4] // 20, acc[3] // 20, seen,
                 gc.mem_free() // 1024))
            if link:
                c = link.counters()
                log('link rec %d fail %d xfer %d rdy_to %d wait %d spi %d ms | esp fwd %d drop %d bad %d slots %d ring %dK flags %d err %d' %
                    (c['rec'], c['rec_fail'], c['xfer'], c['rdy_to'], c['wait_ms'], c['spi_ms'], c['esp_fwd'], c['esp_drop'], c['esp_bad'],
                     c['esp_slots'], c['esp_ring_kb'], c['esp_flags'], c['esp_err']))
                # Some boots get a K210 SPI clock far too slow (~240 ms per frame instead of ~2 ms, seen
                # 2026-12-20); restarting the ESP32 does not help, re-creating the SPI does.
                if acc[3] // 20 > 60 and slow_resets < 6:
                    slow_resets += 1
                    log('slow link (%d ms per frame), SPI check %d' % (acc[3] // 20, slow_resets))
                    if wdt:
                        wdt.feed()
                    link.spi_speed_ok()
                elif acc[3] // 20 <= 60:
                    slow_resets = 0
            acc = [0, 0, 0, 0, 0]
            seen = {}
            t_win = time.ticks_ms()
            gc.collect()
        if fails >= 15:
            raise OSError('Pi unreachable, rebooting')
        if max_frames and fid >= max_frames:
            if st:
                st.close()
            if link:
                link.close()
            kpu.deinit(task)
            return fid


def main():
    import machine
    boot_start()
    try:
        import maixlink
        maixlink.LOG_HOOK = blog
    except Exception:
        pass
    while True:
        try:
            run()
        except Exception as e:
            log('fatal', e)
            blog('fatal %r' % (e,))
            time.sleep(2)
            machine.reset()
