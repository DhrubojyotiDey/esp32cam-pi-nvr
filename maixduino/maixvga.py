# maixvga.py -- MaixDuino GC0328 at its maximum resolution (VGA 640x480) streamed to the Pi NVR.
#
# The K210 model is NOT loaded here: a VGA sensor needs ~1.5 MB of the 2.6 MB system heap and the
# 20-class YOLOv2 kmodel needs ~1.36 MB, so both cannot be resident (measured: ENOMEM). Labels for
# this stream are produced on the Pi (NanoDet) instead. See maixcam.py for the 320x240 + on-board
# K210 labels variant.
import gc, time, socket
import lcd, sensor

PI_HOST = '192.168.0.196'
HUB_PORT = 8080
CAM_ID = 'maixduino-gc0328'
W, H = 640, 480
JPEG_Q = 60
MAX_JPEG = 90000
AEC_TARGET = 0x30


def log(*a):
    print('MV', *a)


def wifi_up(timeout=25):
    import ujson
    from network_esp32 import wifi
    lcd.init(freq=15000000)       # the ESP32 shares the SPI bus with the LCD; required before reset
    if not wifi.isconnected():
        ok = False
        for mode in (True, False):
            if wifi.reset(force=True, is_hard=mode):
                ok = True
                break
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


def post(data, fid):
    s = socket.socket()
    try:
        s.settimeout(4)
        s.connect((PI_HOST, HUB_PORT))
        head = ('POST /api/v1/local-frame HTTP/1.0\r\nHost: ' + PI_HOST +
                '\r\nContent-Type: image/jpeg\r\nX-Camera-Id: ' + CAM_ID +
                '\r\nX-Image-Width: %d\r\nX-Image-Height: %d' % (W, H) +
                '\r\nX-Frame-Id: %d\r\nX-K210-Enabled: 0\r\nX-Detections: []' % fid +
                '\r\nContent-Length: %d\r\n\r\n' % len(data)).encode()
        s.send(head)
        pos = 0
        while pos < len(data):
            pos += s.send(data[pos:pos + 4096])
        return 200          # fire-and-forget
    except Exception as e:
        log('post err', e)
        return -1
    finally:
        s.close()


def run(max_frames=0, quality=JPEG_Q):
    ip = wifi_up()
    log('wifi', ip)
    if ip is None:
        raise OSError('no wifi')
    time.sleep(2)
    lcd.deinit()
    gc.collect()
    sensor.reset()
    sensor.set_pixformat(sensor.RGB565)
    sensor.set_framesize(sensor.VGA)
    try:
        sensor.__write_reg(0xfe, 0x00)
        sensor.__write_reg(0xd3, AEC_TARGET)
    except Exception as e:
        log('aec write failed', e)
    sensor.run(1)
    sensor.skip_frames(3)
    fid = fails = 0
    acc = [0, 0, 0, 0]
    big = 0
    t_win = time.ticks_ms()
    while True:
        t0 = time.ticks_ms()
        img = sensor.snapshot()
        t1 = time.ticks_ms()
        img.compress(quality=quality)
        data = img.to_bytes()
        t2 = time.ticks_ms()
        fid += 1
        if len(data) > MAX_JPEG:
            rc = -2
            big += 1
        else:
            rc = post(data, fid)
        t3 = time.ticks_ms()
        acc[3] += len(data)
        del data, img
        fails = fails + 1 if rc != 200 else 0
        acc[0] += time.ticks_diff(t1, t0); acc[1] += time.ticks_diff(t2, t1); acc[2] += time.ticks_diff(t3, t2)
        if fid % 10 == 0:
            dt = time.ticks_diff(time.ticks_ms(), t_win)
            log('fps %.2f cap %d jpeg %d net %d ms avg %d B big %d gc %dK' %
                (10000.0 / dt, acc[0] // 10, acc[1] // 10, acc[2] // 10, acc[3] // 10, big, gc.mem_free() // 1024))
            acc = [0, 0, 0, 0]
            t_win = time.ticks_ms()
            gc.collect()
        if fails >= 15:
            raise OSError('Pi unreachable')
        if max_frames and fid >= max_frames:
            return fid


def main():
    import machine
    while True:
        try:
            run()
        except Exception as e:
            log('fatal', e)
            time.sleep(2)
            machine.reset()
