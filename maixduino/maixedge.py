# maixedge.py -- mode A: Maixduino as an edge-AI sensor.
# YOLO runs on EVERY frame; results leave the board as one small UDP datagram per frame.
# A 320x240 JPEG goes to the Pi hub only on an event (new label, or EVENT_GAP_MS while something
# is in view) and as a slow heartbeat so the Pi live view never goes stale.
# Reuses wifi_up/post/constants from maixcam.py (must be on /flash). Fallback: maixcam.main().
import gc, time, socket, ujson
import lcd, sensor
import KPU as kpu
import maixcam as mc

SINK = ('192.168.0.196', 8095)
EVENT_GAP_MS = 1500
HEARTBEAT_MS = 10000
JPEG_Q = 60


def run(max_frames=0):
    ip = mc.wifi_up()
    mc.log('wifi', ip)
    if ip is None:
        raise OSError('no wifi')
    time.sleep(2)
    lcd.deinit()
    gc.collect()
    task = kpu.load(0x500000)
    kpu.init_yolo2(task, mc.CONF, mc.NMS, 5, mc.ANCHOR)
    sensor.reset()
    sensor.set_pixformat(sensor.RGB565)
    sensor.set_framesize(sensor.QVGA)
    try:
        sensor.__write_reg(0xfe, 0x00)
        sensor.__write_reg(0xd3, mc.AEC_TARGET)
    except Exception as e:
        mc.log('aec write failed', e)
    sensor.run(1)
    sensor.skip_frames(3)
    us = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    fid = 0
    labels_prev = set()
    t_img = time.ticks_ms()
    t_win = time.ticks_ms()
    acc_cap = acc_yolo = acc_tx = 0
    nbytes = nimg = 0
    seen = {}
    while True:
        t0 = time.ticks_ms()
        img = sensor.snapshot()
        t1 = time.ticks_ms()
        try:
            res = kpu.run_yolo2(task, img)
        except Exception as e:
            mc.log('yolo err', e)
            res = None
        t2 = time.ticks_ms()
        fid += 1
        det = []
        labels = set()
        if res:
            for r in res[:12]:
                x, y, w, h = r.rect()
                lab = mc.CLASSES[r.classid()]
                labels.add(lab)
                seen[lab] = seen.get(lab, 0) + 1
                det.append([lab, int(r.value() * 100), x, y, w, h])
        msg = ujson.dumps({'f': fid, 't': t2, 'ai': time.ticks_diff(t2, t1), 'd': det})
        try:
            us.sendto(msg, SINK)
            nbytes += len(msg)
        except Exception as e:
            mc.log('udp err', e)
        now = time.ticks_ms()
        new = bool(labels - labels_prev)
        due = (labels and time.ticks_diff(now, t_img) > EVENT_GAP_MS) or time.ticks_diff(now, t_img) > HEARTBEAT_MS
        if new or due:
            img.compress(quality=JPEG_Q)
            data = img.to_bytes()
            if len(data) <= mc.MAX_JPEG:
                mc.post(data, [{'label': d[0], 'conf': d[1] / 100.0, 'x': d[2], 'y': d[3], 'w': d[4], 'h': d[5]} for d in det], fid, time.ticks_diff(t2, t1))
                nbytes += len(data)
                nimg += 1
            del data
            t_img = time.ticks_ms()
        labels_prev = labels
        del img
        t3 = time.ticks_ms()
        acc_cap += time.ticks_diff(t1, t0); acc_yolo += time.ticks_diff(t2, t1); acc_tx += time.ticks_diff(t3, t2)
        if fid % 100 == 0:
            dt = time.ticks_diff(t3, t_win)
            mc.log('EDGE fps %.1f cap %d yolo %d tx %d ms | %d B/s | imgs %d | seen %s | gc %dK' %
                   (100000.0 / dt, acc_cap // 100, acc_yolo // 100, acc_tx // 100, nbytes * 1000 // dt, nimg, seen, gc.mem_free() // 1024))
            acc_cap = acc_yolo = acc_tx = 0
            nbytes = nimg = 0
            seen = {}
            t_win = time.ticks_ms()
            gc.collect()
        if max_frames and fid >= max_frames:
            return fid
