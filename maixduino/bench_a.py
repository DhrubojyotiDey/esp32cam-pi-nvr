# bench_a.py -- Decision A benchmark: RAM-disk frame ingest + YOLOv2.
# All timing is taken ON THE BOARD inside one run() call, so host serial
# latency cannot contaminate the numbers.

import os, gc, time, image
import KPU as kpu
import ramdisk

TMP = '/ram/f.jpg'
CLASSES = ['aeroplane', 'bicycle', 'bird', 'boat', 'bottle', 'bus', 'car', 'cat', 'chair', 'cow',
           'diningtable', 'dog', 'horse', 'motorbike', 'person', 'pottedplant', 'sheep', 'sofa',
           'train', 'tvmonitor']
ANCHOR = (1.889, 2.5245, 2.9465, 3.94056, 3.99987, 5.3658, 5.155437, 6.92275, 6.718375, 9.01025)


def run(frames=10, src='/flash/s.jpg'):
    ramdisk.mount()
    f = open(src, 'rb')
    jpg = f.read()
    f.close()
    print('src', src, 'bytes', len(jpg), 'free', gc.mem_free())

    task = kpu.load(0x500000)
    kpu.init_yolo2(task, 0.4, 0.3, 5, ANCHOR)

    w_tot = d_tot = p_tot = a_tot = 0
    T0 = time.ticks_ms()
    for i in range(frames):
        a = time.ticks_ms()
        fh = open(TMP, 'wb')
        fh.write(jpg)
        fh.close()
        b = time.ticks_ms()
        im = image.Image(TMP)
        c = time.ticks_ms()
        im.pix_to_ai()
        d = time.ticks_ms()
        code = kpu.run_yolo2(task, im)
        e = time.ticks_ms()
        names = []
        if code:
            for o in code:
                names.append(CLASSES[o.classid()])
        w_tot += time.ticks_diff(b, a)
        d_tot += time.ticks_diff(c, b)
        p_tot += time.ticks_diff(d, c)
        a_tot += time.ticks_diff(e, d)
        print('f%d write=%d decode=%d pix2ai=%d ai=%d %s' % (
            i, time.ticks_diff(b, a), time.ticks_diff(c, b),
            time.ticks_diff(d, c), time.ticks_diff(e, d), names))
        im = None
        gc.collect()
    total = time.ticks_diff(time.ticks_ms(), T0)
    kpu.deinit(task)
    print('BENCH_A frames=%d total=%dms fps=%.2f avg_write=%d avg_decode=%d avg_pix2ai=%d avg_ai=%d free=%d' % (
        frames, total, frames * 1000.0 / total if total else 0,
        w_tot // frames, d_tot // frames, p_tot // frames, a_tot // frames, gc.mem_free()))
