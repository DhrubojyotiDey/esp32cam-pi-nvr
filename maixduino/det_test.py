# det_test.py -- MaixDuino first test: pull small frames from the Pi, run person/object detection, time it.
import socket, time, gc, os, image
import KPU as kpu

PI = ("192.168.0.196", 8081)   # EDIT: your Pi IP and the camera live-view port
URL = "/small.jpg?w=320&h=240&q=60"
TMP = "/sd/f.jpg" if "sd" in os.listdir("/") else "/flash/f.jpg"
CLASSES = ['aeroplane', 'bicycle', 'bird', 'boat', 'bottle', 'bus', 'car', 'cat', 'chair', 'cow', 'diningtable',
           'dog', 'horse', 'motorbike', 'person', 'pottedplant', 'sheep', 'sofa', 'train', 'tvmonitor']
ANCHOR = (1.889, 2.5245, 2.9465, 3.94056, 3.99987, 5.3658, 5.155437, 6.92275, 6.718375, 9.01025)


def fetch(host, port, path, limit_ms=6000):
    s = socket.socket()
    s.connect((host, port))
    s.send(("GET " + path + " HTTP/1.0\r\nHost: " + host + "\r\n\r\n").encode())
    d = b""
    need = None
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < limit_ms:
        try:
            c = s.recv(1024)
        except Exception:
            break
        if not c:
            break
        d += c
        if need is None:
            i = d.find(b"\r\n\r\n")
            if i >= 0:
                h = d[:i].lower()
                k = h.find(b"content-length:")
                need = i + 4 + int(h[k + 15:].split(b"\r\n")[0].strip())
        if need is not None and len(d) >= need:
            break
    s.close()
    i = d.find(b"\r\n\r\n")
    return d[i + 4:] if i >= 0 else d


def run(frames=20):
    task = kpu.load(0x500000)
    kpu.init_yolo2(task, 0.4, 0.3, 5, ANCHOR)
    stats = []
    seen = {}
    T0 = time.ticks_ms()
    for k in range(frames):
        gc.collect()
        a = time.ticks_ms()
        try:
            j = fetch(PI[0], PI[1], URL)
        except Exception as e:
            print("fetch error:", e)
            time.sleep(1)
            continue
        b = time.ticks_ms()
        f = open(TMP, "wb")
        f.write(j)
        f.close()
        im = image.Image(TMP)
        im.pix_to_ai()
        c = time.ticks_ms()
        code = kpu.run_yolo2(task, im)
        d = time.ticks_ms()
        im = None
        names = []
        if code:
            for o in code:
                n = CLASSES[o.classid()]
                names.append("%s %.2f" % (n, o.value()))
                seen[n] = seen.get(n, 0) + 1
        stats.append((time.ticks_diff(b, a), time.ticks_diff(c, b), time.ticks_diff(d, c)))
        print("frame", k, "fetch/decode/ai ms:", stats[-1], names)
    kpu.deinit(task)
    total = time.ticks_diff(time.ticks_ms(), T0)
    ok = len(stats)
    print("RESULT frames=%d total=%dms fps=%.2f seen=%s" % (ok, total, ok * 1000.0 / total if total else 0, seen))


if __name__ == "__main__":
    run()
