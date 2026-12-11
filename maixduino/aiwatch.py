# aiwatch.py -- MaixDuino YOLOv2 detector that reports to the Pi NVR.
#
# Frame sources:
#   'pi'     -- fetch /small.jpg from the Pi NVR into a RAM-disk file and decode
#               it (MaixPy can only decode from a file path, and this board has
#               no SD card; the RAM disk keeps the per-frame write off the
#               wear-prone internal flash).
#   'sensor' -- use the board's own GC0328 camera, no fetch and no decode.
#
# Detections are POSTed to the Pi as small JSON. Every socket is closed on
# every path, including errors.

import gc
import time
import socket
import ujson
import image
import KPU as kpu
import ramdisk

PI_HOST = '192.168.0.196'
PI_PORT = 8081
SMALL_PATH = '/small.jpg?w=320&h=240&q=60'
LABEL_PATH = '/labels'
CAM_ID = 'esp32cam-643200'

TMP = '/ram/f.jpg'
IW, IH = 320, 240

CLASSES = ['aeroplane', 'bicycle', 'bird', 'boat', 'bottle', 'bus', 'car', 'cat', 'chair', 'cow',
           'diningtable', 'dog', 'horse', 'motorbike', 'person', 'pottedplant', 'sheep', 'sofa',
           'train', 'tvmonitor']
ANCHOR = (1.889, 2.5245, 2.9465, 3.94056, 3.99987, 5.3658, 5.155437, 6.92275, 6.718375, 9.01025)

# YOLOv2 confidence threshold. Measured on real camera frames: an empty garden
# scene produced a false "person" at 0.429 while a true full-body person scored
# 0.962, so 0.4 (the MaixPy example default) is too permissive for this camera.
CONF_THR = 0.6
NMS_THR = 0.3

_task = None


# --------------------------------------------------------------- wifi
def wifi_up(timeout=20):
    """Connect using the credentials already saved in /flash/wifi.cfg.

    The config file is read but never printed or returned, so credentials
    cannot leak into logs.
    """
    from network_esp32 import wifi
    if wifi.isconnected():
        return wifi.ifconfig()[0]
    try:
        f = open('/flash/wifi.cfg')
        cfg = ujson.loads(f.read())
        f.close()
    except Exception as e:
        print('wifi cfg unreadable:', e)
        return None
    try:
        # On the MaixDuino the ESP32 Wi-Fi coprocessor shares the SPI bus with
        # the LCD; without lcd.init() first, wifi.reset() fails with
        # "Get version fail" and every socket raises "no available NIC".
        import lcd
        lcd.init(freq=15000000)
    except Exception as e:
        print('lcd init skipped:', e)
    try:
        wifi.reset()
    except Exception as e:
        print('wifi reset error:', e)
        return None
    t0 = time.ticks_ms()
    try:
        wifi.connect(cfg['ssid'], cfg['pw'])
    except Exception as e:
        print('wifi connect error:', e)
        return None
    del cfg
    gc.collect()
    while time.ticks_diff(time.ticks_ms(), t0) < timeout * 1000:
        if wifi.isconnected():
            return wifi.ifconfig()[0]
        time.sleep(0.5)
    return None


# --------------------------------------------------------------- net helpers
def fetch_to(path_out, host=PI_HOST, port=PI_PORT, url=SMALL_PATH, limit_ms=6000):
    """GET a JPEG and stream it straight to a file. Returns bytes written."""
    s = socket.socket()
    fh = None
    try:
        s.connect((host, port))
        s.send(('GET ' + url + ' HTTP/1.0\r\nHost: ' + host + '\r\n\r\n').encode())
        buf = b''
        need = None
        got = 0
        t0 = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), t0) < limit_ms:
            try:
                c = s.recv(1024)
            except Exception:
                break
            if not c:
                break
            if fh is None:
                buf += c
                i = buf.find(b'\r\n\r\n')
                if i < 0:
                    continue
                head = buf[:i].lower()
                if b'200' not in head.split(b'\r\n')[0]:
                    return -1
                k = head.find(b'content-length:')
                if k < 0:
                    return -2
                need = int(head[k + 15:].split(b'\r\n')[0].strip())
                fh = open(path_out, 'wb')
                body = buf[i + 4:]
                buf = b''
                if body:
                    fh.write(body)
                    got += len(body)
            else:
                fh.write(c)
                got += len(c)
            if need is not None and got >= need:
                break
        return got
    finally:
        if fh is not None:
            fh.close()
        s.close()


def post_labels(items, host=PI_HOST, port=PI_PORT, timeout_ms=4000):
    """POST detections as JSON. Returns the HTTP status code, or -1 on error."""
    body = ujson.dumps({'camera': CAM_ID, 'ts': time.ticks_ms(),
                        'iw': IW, 'ih': IH, 'detections': items})
    req = ('POST ' + LABEL_PATH + ' HTTP/1.0\r\nHost: ' + host +
           '\r\nContent-Type: application/json\r\nContent-Length: ' +
           str(len(body)) + '\r\n\r\n' + body)
    s = socket.socket()
    try:
        s.connect((host, port))
        s.send(req.encode())
        t0 = time.ticks_ms()
        resp = b''
        while time.ticks_diff(time.ticks_ms(), t0) < timeout_ms:
            try:
                c = s.recv(256)
            except Exception:
                break
            if not c:
                break
            resp += c
            if b'\r\n\r\n' in resp:
                break
        if not resp:
            return -1
        first = resp.split(b'\r\n')[0].split(b' ')
        return int(first[1]) if len(first) > 1 else -1
    except Exception:
        return -1
    finally:
        s.close()


# --------------------------------------------------------------- detector
def _load_task():
    global _task
    if _task is None:
        _task = kpu.load(0x500000)
        kpu.init_yolo2(_task, CONF_THR, NMS_THR, 5, ANCHOR)
    return _task


def free_task():
    """Release the KPU model.

    Must be called when a run ends. A soft reset clears Python state but does
    NOT free the KPU allocation, so leaking it makes the next kpu.load fail
    with 'load error:2006, ERR_NO_MEM: memory not enough' until a hard reset.
    """
    global _task
    if _task is not None:
        try:
            kpu.deinit(_task)
        except Exception as e:
            print('kpu deinit error:', e)
        _task = None


def _dets(code):
    items = []
    if code:
        for o in code:
            items.append({'label': CLASSES[o.classid()], 'conf': round(o.value(), 3),
                          'x': o.x(), 'y': o.y(), 'w': o.w(), 'h': o.h()})
    return items


def detect_file(path, reps=1, verbose=True):
    """Run YOLO on an image file already on the board. Used for static tests.

    Returns (detections_of_last_rep, person_hit_count).
    """
    task = _load_task()
    hits = 0
    items = []
    for i in range(reps):
        im = image.Image(path)
        im.pix_to_ai()
        t0 = time.ticks_ms()
        code = kpu.run_yolo2(task, im)
        ms = time.ticks_diff(time.ticks_ms(), t0)
        items = _dets(code)
        labels = [d['label'] for d in items]
        if 'person' in labels:
            hits += 1
        if verbose:
            print('rep%d ai_ms=%d %s' % (i, ms, items))
        im = None
        gc.collect()
    print('DETECT_FILE %s reps=%d person_hits=%d' % (path, reps, hits))
    free_task()
    return items, hits


def _run(frames=60, source='pi', post=True, report_every=100, quiet=False):
    """Main loop. Prints one line per frame plus a RESULT summary."""
    ramdisk.mount()
    ip = wifi_up()
    print('wifi ip', ip, 'source', source, 'free', gc.mem_free())
    if ip is None and (source == 'pi' or post):
        print('ABORT: no wifi')
        return None

    task = _load_task()
    sensor = None
    if source == 'sensor':
        import sensor as _s
        sensor = _s
        sensor.reset()
        sensor.set_pixformat(sensor.RGB565)
        sensor.set_framesize(sensor.QVGA)       # 320x240, what the model needs
        sensor.run(1)
        sensor.skip_frames(10)

    ok = fetch_err = post_err = 0
    f_tot = d_tot = a_tot = p_tot = 0
    person_frames = 0
    seen = {}
    T0 = time.ticks_ms()
    for i in range(frames):
        a = time.ticks_ms()
        if source == 'sensor':
            im = sensor.snapshot()
            b = c = time.ticks_ms()
        else:
            n = fetch_to(TMP)
            b = time.ticks_ms()
            if n <= 0:
                fetch_err += 1
                print('f%d fetch failed rc=%d' % (i, n))
                time.sleep(0.5)
                continue
            im = image.Image(TMP)
            c = time.ticks_ms()
        im.pix_to_ai()
        d = time.ticks_ms()
        code = kpu.run_yolo2(task, im)
        e = time.ticks_ms()
        items = _dets(code)
        labels = [x['label'] for x in items]
        for nm in labels:
            seen[nm] = seen.get(nm, 0) + 1
        if 'person' in labels:
            person_frames += 1
        rc = None
        if post:
            rc = post_labels(items)
            if rc != 200:
                post_err += 1
        f_tot += time.ticks_diff(b, a)
        d_tot += time.ticks_diff(c, b)
        p_tot += time.ticks_diff(d, c)
        a_tot += time.ticks_diff(e, d)
        ok += 1
        if not quiet:
            print('f%d fetch=%d decode=%d pix2ai=%d ai=%d post=%s %s' % (
                i, time.ticks_diff(b, a), time.ticks_diff(c, b), time.ticks_diff(d, c),
                time.ticks_diff(e, d), rc, labels))
        if source != 'sensor':
            im = None
        if report_every and (i + 1) % report_every == 0:
            gc.collect()
            print('HEAP i=%d free=%d ok=%d fetch_err=%d post_err=%d elapsed_s=%d' % (
                i + 1, gc.mem_free(), ok, fetch_err, post_err,
                time.ticks_diff(time.ticks_ms(), T0) // 1000))
        gc.collect()
    total = time.ticks_diff(time.ticks_ms(), T0)
    print('RESULT source=%s frames=%d ok=%d total=%dms fps=%.2f avg_fetch=%d avg_decode=%d '
          'avg_pix2ai=%d avg_ai=%d fetch_err=%d post_err=%d person_frames=%d seen=%s free=%d' % (
              source, frames, ok, total, (ok * 1000.0 / total) if total else 0,
              f_tot // max(1, ok), d_tot // max(1, ok), p_tot // max(1, ok), a_tot // max(1, ok),
              fetch_err, post_err, person_frames, seen, gc.mem_free()))
    return {'ok': ok, 'fps': (ok * 1000.0 / total) if total else 0,
            'person_frames': person_frames, 'fetch_err': fetch_err, 'post_err': post_err}


def run(frames=60, source='pi', post=True, report_every=100, quiet=False):
    """Run the detector, always releasing the KPU model afterwards.

    The model MUST be freed even on an exception or a KeyboardInterrupt, or the
    next kpu.load fails with ERR_NO_MEM until the board is hard reset.
    """
    try:
        return _run(frames=frames, source=source, post=post,
                    report_every=report_every, quiet=quiet)
    finally:
        free_task()
        gc.collect()
        print('task freed, free=%d' % gc.mem_free())
