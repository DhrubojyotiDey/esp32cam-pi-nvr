# k210_bench.py -- DRAFT, not yet run on the board. Bench helpers for the experiments in
# notes/k210-optimisation-research.md. Copy to /flash and use from the REPL:
#   import k210_bench as b; b.sensor_ceiling(); b.jpeg_matrix(); b.yolo_time()
# Every number it prints is a measurement of this board; nothing here is an estimate.
# It does not touch flash except reading the KPU model at 0x500000 (read-only), and does not
# change freq.conf or the GC heap size (those are separate, deliberate REPL steps).
import gc, time, sensor


def cam(size=sensor.QVGA, fmt=sensor.RGB565, dual=True, freq=24000000):
    sensor.reset(freq=freq, dual_buff=dual)
    sensor.set_pixformat(fmt)
    sensor.set_framesize(size)
    sensor.run(1)
    sensor.skip_frames(10)


def sensor_ceiling(n=100, **kw):
    """E0: how fast does the GC0328 deliver frames with no other work? Upper bound for every plan."""
    cam(**kw)
    t = time.ticks_us()
    for i in range(n):
        sensor.snapshot()
    dt = time.ticks_diff(time.ticks_us(), t)
    print('E0 snapshot-only fps %.2f (%d frames, %d us/frame)' % (n * 1e6 / dt, n, dt // n))


def jpeg_matrix(qs=(30, 35, 36, 50, 59, 60, 75, 90), n=20, gray=False):
    """E1: compress() time and size per quality. q<=35 -> 4:2:0, 36..59 -> 4:2:2, >=60 -> 4:4:4
    (thresholds from MaixPy jpeg.c). In-place compress destroys the frame, so snapshot each time."""
    cam(fmt=sensor.GRAYSCALE if gray else sensor.RGB565)
    for q in qs:
        tot = size = 0
        for i in range(n):
            img = sensor.snapshot()
            t = time.ticks_us()
            img.compress(quality=q)
            tot += time.ticks_diff(time.ticks_us(), t)
            size += img.size()
        gc.collect()
        print('E1 gray=%d q=%d compress %.2f ms size %d B' % (gray, q, tot / n / 1000, size // n))


def compressed_vs_compress(q=50, n=20):
    """E1b: compressed() keeps the frame (for YOLO afterwards) but copies the JPEG into the GC heap."""
    cam()
    img = sensor.snapshot()
    t = time.ticks_us()
    for i in range(n):
        j = img.compressed(quality=q)
        del j
    print('E1b compressed() %.2f ms' % (time.ticks_diff(time.ticks_us(), t) / n / 1000))
    gc.collect()


def yolo_time(n=20):
    """E2/E4 helper: run_yolo2 time at the current KPU clock (Maix.freq.get_kpu())."""
    import KPU as kpu
    from Maix import freq
    anchor = (1.889, 2.5245, 2.9465, 3.94056, 3.99987, 5.3658, 5.155437, 6.92275, 6.718375, 9.01025)
    cam()
    task = kpu.load(0x500000)
    kpu.init_yolo2(task, 0.6, 0.3, 5, anchor)
    tot = 0
    for i in range(n):
        img = sensor.snapshot()
        t = time.ticks_us()
        kpu.run_yolo2(task, img)
        tot += time.ticks_diff(time.ticks_us(), t)
    kpu.deinit(task)
    print('yolo %.2f ms cpu %d MHz kpu %d MHz' % (tot / n / 1000, freq.get_cpu(), freq.get_kpu()))
    gc.collect()


def mem():
    """Free memory snapshot: GC heap (MicroPython objects) and the top of the C heap (frame buffers,
    fb_alloc, KPU model). heap_free() counts only never-used heap above the break, not holes."""
    from Maix import utils
    gc.collect()
    print('gc_free %d K  gc_heap_size %d K  sys_heap_top_free %d K' %
          (gc.mem_free() // 1024, utils.gc_heap_size() // 1024, utils.heap_free() // 1024))
