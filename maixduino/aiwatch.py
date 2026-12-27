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
PI_PORT = 8080
SMALL_PATH = '/small.jpg?w=320&h=240&q=60'
LABEL_PATH = '/labels'
CAM_ID = 'esp32cam-643200'

TMP = '/ram/f.jpg'
IW, IH = 320, 240

CLASSES = ['aeroplane', 'bicycle', 'bird', 'boat', 'bottle', 'bus', 'car', 'cat', 'chair', 'cow',
           'diningtable', 'dog', 'horse', 'motorbike', 'person', 'pottedplant', 'sheep', 'sofa',
           'train', 'tvmonitor']
# Sipeed MaixPy-v1 YOLOv2 20-class model at 0x500000 uses these anchors.
ANCHOR = (1.08, 1.19, 3.42, 4.41, 6.63, 11.38, 9.42, 5.11, 16.62, 10.52)

# YOLOv2 confidence threshold. Measured on real camera frames: an empty garden
# scene produced a false "person" at 0.429 while a true full-body person scored
# 0.962, so 0.4 (the MaixPy example default) is too permissive for this camera.
CONF_THR = 0.6
NMS_THR = 0.3

_task = None
_task_from_flash = False
USE_FLASH_KPU = True
_UI_LOGS = []
_UI_IP = 'connecting'


# --------------------------------------------------------------- wifi
_WIFI_STARTUP_WAITED = False
_WIFI_LCD_READY = False

def ui_init():
    """Initialize the onboard LCD once; Wi-Fi reset shares its SPI setup."""
    global _WIFI_LCD_READY
    if _WIFI_LCD_READY:
        return True
    try:
        import lcd
        lcd.init(freq=15000000)
        _WIFI_LCD_READY = True
        return True
    except Exception as e:
        print('lcd init error:', e)
        return False


def ui_log(*parts):
    """Write a short serial log line and retain it for the LCD terminal strip."""
    msg = ' '.join([str(x) for x in parts]).replace('\r', ' ').replace('\n', ' ')
    print(msg)
    _UI_LOGS.append(msg[:48])
    if len(_UI_LOGS) > 8:
        del _UI_LOGS[0]


def native_heap_free():
    """Return MaixPy's C-level heap bytes for image, LCD, and AI allocations."""
    try:
        import Maix
        return Maix.utils.heap_free()
    except Exception:
        return -1


def ui_terminal(title='MAIX K210 STARTUP'):
    """Show recent board log lines before a camera frame is available."""
    try:
        if not ui_init():
            return
        import lcd
        screen = image.Image()
        screen.draw_rectangle(0, 0, IW, IH, color=(8, 12, 20), fill=True)
        screen.draw_rectangle(0, 0, IW, 23, color=(0, 75, 125), fill=True)
        screen.draw_string(5, 4, title[:38], color=(255, 255, 255), scale=1)
        y = 30
        for line in _UI_LOGS[-11:]:
            screen.draw_string(5, y, line[:38], color=(210, 235, 245), scale=1)
            y += 18
            if y > 226:
                break
        lcd.display(screen)
    except Exception as e:
        print('lcd terminal error:', e)


def ui_show(frame, detections=None, status=''):
    """Display a camera frame with K210 boxes and a compact rolling log panel."""
    try:
        import lcd
        if detections:
            for d in detections:
                x = max(0, int(d.get('x', 0)))
                y = max(0, int(d.get('y', 0)))
                w = max(1, min(IW - x, int(d.get('w', 1))))
                h = max(1, min(IH - y, int(d.get('h', 1))))
                frame.draw_rectangle(x, y, w, h, color=(0, 255, 64), thickness=2)
                text = '%s %.2f' % (d.get('label', 'object'), d.get('conf', 0))
                tag_y = max(18, y - 13)
                tag_w = min(IW - x, max(48, len(text) * 7 + 4))
                frame.draw_rectangle(x, tag_y, tag_w, 13, color=(0, 90, 35), fill=True)
                frame.draw_string(x + 2, tag_y + 1, text[:42], color=(255, 255, 255), scale=1)
        frame.draw_rectangle(0, 0, IW, 18, color=(0, 0, 0), fill=True)
        frame.draw_string(3, 2, 'MAIX GC0328 LIVE | WIFI ' + _UI_IP[:18],
                          color=(100, 255, 150), scale=1)
        frame.draw_rectangle(0, 184, IW, 56, color=(0, 0, 0), fill=True)
        lines = _UI_LOGS[-2:]
        if status:
            lines = lines + [str(status)]
        for i, line in enumerate(lines[-3:]):
            frame.draw_string(3, 187 + i * 16, str(line)[:44],
                              color=(235, 240, 245), scale=1)
        lcd.display(frame)
    except Exception as e:
        print('lcd preview error:', e)

def wifi_up(timeout=20):
    """Connect with the saved credentials, retrying the MaixDuino ESP32 SPI reset.

    The first hard-SPI `wifi.reset()` can report "Get version fail" even when
    the coprocessor recovers on a subsequent reset. Never log the saved SSID
    or password.
    """
    global _WIFI_STARTUP_WAITED, _UI_IP
    from network_esp32 import wifi
    if not _WIFI_STARTUP_WAITED:
        time.sleep(3)
        _WIFI_STARTUP_WAITED = True
    ui_init()
    try:
        if wifi.isconnected():
            ip = wifi.ifconfig()[0]
            if ip and ip != '0.0.0.0':
                _UI_IP = ip
                return ip
    except Exception:
        pass
    try:
        f = open('/flash/wifi.cfg')
        cfg = ujson.loads(f.read())
        f.close()
    except Exception as e:
        print('wifi cfg unreadable:', e)
        return None

    started = time.ticks_ms()
    attempt = 0
    while time.ticks_diff(time.ticks_ms(), started) < timeout * 1000:
        attempt += 1
        hard_spi = (attempt % 2) == 1
        try:
            ui_log('Wi-Fi reset mode', 'hard' if hard_spi else 'soft', attempt)
            ready = wifi.reset(force=True, reply=5, is_hard=hard_spi)
            if not ready:
                ui_log('Wi-Fi coprocessor reset failed', attempt)
                ui_terminal('WIFI RESET RETRY')
                time.sleep(0.75)
                continue
            ui_log('Wi-Fi coprocessor ready', attempt)
            wifi.connect(cfg['ssid'], cfg['pw'])
        except Exception as e:
            ui_log('Wi-Fi reset/connect error:', e)
            ui_terminal('WIFI CONNECT ERROR')
            time.sleep(0.5)
            continue

        join_started = time.ticks_ms()
        while (time.ticks_diff(time.ticks_ms(), started) < timeout * 1000 and
               time.ticks_diff(time.ticks_ms(), join_started) < 4000):
            try:
                if wifi.isconnected():
                    ip = wifi.ifconfig()[0]
                    if ip and ip != '0.0.0.0':
                        del cfg
                        gc.collect()
                        _UI_IP = ip
                        ui_log('Wi-Fi connected', ip)
                        ui_terminal('WIFI CONNECTED')
                        return ip
            except Exception as e:
                ui_log('Wi-Fi status error:', e)
                break
            time.sleep(0.5)
        ui_log('Wi-Fi join timeout; reset retry')
        ui_terminal('WIFI JOIN RETRY')
        time.sleep(0.5)

    del cfg
    gc.collect()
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


def fetch_next_frame(path_out=TMP, limit_ms=7000):
    """Ask the Pi fair scheduler for the next selected 320x240 JPEG."""
    s=socket.socket();fh=None
    try:
        try:s.settimeout(3)
        except Exception:pass
        s.connect((PI_HOST,PI_PORT))
        s.send(("GET /api/v1/k210/next-frame HTTP/1.0\r\nHost: "+PI_HOST+"\r\n\r\n").encode())
        buf=b"";head=None;need=0;got=0;t0=time.ticks_ms();meta={}
        while time.ticks_diff(time.ticks_ms(),t0)<limit_ms:
            part=s.recv(1024)
            if not part:break
            if head is None:
                buf+=part;i=buf.find(b"\r\n\r\n")
                if i<0:continue
                lines=buf[:i].split(b"\r\n");status=lines[0].split(b" ")
                if len(status)<2 or status[1]!=b"200":return None
                h={}
                for line in lines[1:]:
                    j=line.find(b":")
                    if j>0:h[line[:j].strip().lower()]=line[j+1:].strip()
                need=int(h.get(b"content-length",b"0"))
                if need<=0 or need>65536:return None
                meta={"camera":h.get(b"x-camera-id",b"").decode(),
                      "token":h.get(b"x-frame-token",b"").decode(),
                      "queue_wait_ms":int(h.get(b"x-queue-wait-ms",b"0"))}
                fh=open(path_out,"wb");body=buf[i+4:];buf=b"";head=True
                if body:fh.write(body);got=len(body)
            else:
                fh.write(part);got+=len(part)
            if head and got>=need:break
        if head and got==need:
            return {"camera":meta["camera"],"token":meta["token"],"queue_wait_ms":meta["queue_wait_ms"],"bytes":got}
        return None
    except Exception as e:
        print("K210 frame fetch:",e);return None
    finally:
        if fh is not None:fh.close()
        s.close()

def post_detections(camera,token,items,inference_ms,queue_wait_ms=0,host=PI_HOST,port=PI_PORT):
    """Return this inference result to the central NVR."""
    body=ujson.dumps({"camera":camera,"engine":"k210","token":token,"iw":IW,"ih":IH,
                      "inference_ms":inference_ms,"queue_wait_ms":queue_wait_ms,"detections":items})
    req=("POST /api/v1/detections HTTP/1.0\r\nHost: "+host+
         "\r\nContent-Type: application/json\r\nContent-Length: "+str(len(body))+
         "\r\n\r\n"+body)
    s=socket.socket()
    try:
        try:s.settimeout(4)
        except Exception:pass
        s.connect((host,port));s.send(req.encode());resp=s.recv(256)
        first=resp.split(b"\r\n")[0].split(b" ")
        return int(first[1]) if len(first)>1 else -1
    except Exception:return -1
    finally:s.close()

_LOCAL_K210_CONFIG = {"enabled": True, "confidence": CONF_THR, "classes": [], "overlay": True}
_LOCAL_K210_CONFIG_AT = None

def local_k210_settings(force=False):
    """Read the local camera K210 toggle and filters from the Pi hub."""
    global _LOCAL_K210_CONFIG, _LOCAL_K210_CONFIG_AT
    now = time.ticks_ms()
    if (_LOCAL_K210_CONFIG_AT is not None and not force and
            time.ticks_diff(now, _LOCAL_K210_CONFIG_AT) < 5000):
        return dict(_LOCAL_K210_CONFIG)
    sock = socket.socket()
    try:
        try: sock.settimeout(1)
        except Exception: pass
        sock.connect((PI_HOST, PI_PORT))
        sock.send(("GET /api/v1/cameras/maixduino-gc0328/ai HTTP/1.0\r\nHost: " +
                   PI_HOST + "\r\n\r\n").encode())
        data = b""
        started = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), started) < 1500 and len(data) < 4096:
            part = sock.recv(512)
            if not part: break
            data += part
            sep = data.find(b"\r\n\r\n")
            if sep >= 0:
                headers = data[:sep].lower()
                body = data[sep+4:]
                key = b"content-length:"
                pos = headers.find(key)
                if pos >= 0:
                    need = int(headers[pos+len(key):].split(b"\r\n",1)[0].strip())
                    if len(body) >= need: break
        sep = data.find(b"\r\n\r\n")
        if sep < 0 or b" 200 " not in data[:sep]:
            raise OSError("hub AI settings unavailable")
        cfg = ujson.loads(data[sep+4:])
        _LOCAL_K210_CONFIG = {
            "enabled": bool(cfg.get("enabled", False)),
            "confidence": max(0, min(1, float(cfg.get("confidence", CONF_THR)))),
            "classes": cfg.get("classes") or [],
            "overlay": bool(cfg.get("overlay", True))
        }
    except Exception as e:
        print("local K210 settings:", e)
    finally:
        _LOCAL_K210_CONFIG_AT = now
        sock.close()
    return dict(_LOCAL_K210_CONFIG)

# --------------------------------------------------------------- detector
def _load_task():
    global _task, _task_from_flash, USE_FLASH_KPU
    if _task is None:
        if USE_FLASH_KPU:
            try:
                _task = kpu.load_flash(0x500000, 0, 0, 40000000)
                _task_from_flash = True
                kpu.init_yolo2(_task, CONF_THR, NMS_THR, 5, ANCHOR)
                print("KPU model loaded from flash, single-buffer mode")
            except Exception as flash_error:
                print("KPU load_flash unavailable; falling back to kpu.load:", flash_error)
                if _task is not None:
                    try: kpu.deinit(_task)
                    except Exception: pass
                    _task = None
                _task_from_flash = False
                USE_FLASH_KPU = False
        if _task is None:
            _task = kpu.load(0x500000)
            _task_from_flash = False
            kpu.init_yolo2(_task, CONF_THR, NMS_THR, 5, ANCHOR)
    return _task


def free_task():
    """Release the KPU model.

    Must be called when a run ends. A soft reset clears Python state but does
    NOT free the KPU allocation, so leaking it makes the next kpu.load fail
    with 'load error:2006, ERR_NO_MEM: memory not enough' until a hard reset.
    """
    global _task, _task_from_flash
    if _task is not None:
        try:
            kpu.deinit(_task)
        except Exception as e:
            print('kpu deinit error:', e)
        _task = None
        _task_from_flash = False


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
