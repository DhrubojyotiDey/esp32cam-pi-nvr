#!/usr/bin/env python3
"""Processor time the recorder needs per picture, for 1, 2 and 4 OpenCV threads.

Run it on the Pi from the folder with cam_nvr.py:  nice -n 10 python3 cpu_per_picture.py picture.jpg [rotate] [warmth]
It reads one picture and touches neither the cameras nor the recordings.
"""
import os
import sys
import tempfile
import time

here = tempfile.mkdtemp()
os.environ.update(CAM_URL="http://127.0.0.1/", STORAGE_DIR=here, VIEW_DIR=here)
sys.path.insert(0, os.environ.get("NVR_DIR", os.getcwd()))
import cam_nvr as nvr  # noqa: E402
import cv2  # noqa: E402
import numpy as np  # noqa: E402
from view import View  # noqa: E402

jpg = np.fromfile(sys.argv[1], np.uint8)
view = View({"rotate": int((sys.argv + [0, 0])[2] or 0), "warmth": int((sys.argv + [0, 0, 0])[3] or 0)})
turn = View({"rotate": view.values["rotate"]})
picture = cv2.imdecode(jpg, 1)
nvr.MOTION_FPS = 0                            # measure every search
motion = nvr.Motion()
steps = {
    "decode": lambda: cv2.imdecode(jpg, 1),
    "rotate only": lambda: turn.apply(picture),
    "colour by matrix (old)": lambda: cv2.transform(picture, view.matrix) if view.matrix is not None else None,
    "colour by table (new)": lambda: cv2.LUT(picture, view.colour_lut) if view.colour_lut is not None else None,
    "picture settings": lambda: view.apply(picture),
    "motion": lambda: motion.detect(picture),
    "copy for recording": lambda: nvr.annotate(picture, []),
    "convert for the encoder": lambda: cv2.cvtColor(picture, cv2.COLOR_BGR2YUV_I420).tobytes(),
    "live view picture": lambda: nvr.encode_jpeg(picture, nvr.STREAM_QUALITY),
    "home page picture": lambda: nvr.encode_jpeg(cv2.resize(picture, (640, 480)), 75),
}
print(f"{'ms per picture: processor / clock':34s}" + "".join(f"{n:>9d} threads" for n in (1, 2, 4)))
total = {1: [0, 0], 2: [0, 0], 4: [0, 0]}
for name, step in steps.items():
    line = f"{name:34s}"
    for n in total:
        cv2.setNumThreads(n)
        for _ in range(3):                    # the first runs after a change start threads
            step()
        time.sleep(0.3)
        cpu = clock = 0
        for _ in range(15):
            c, t = time.process_time(), time.perf_counter()
            step()
            clock += time.perf_counter() - t
            time.sleep(0.02)              # as between two pictures; threads that wait actively count here
            cpu += time.process_time() - c
        if name in ("rotate only", "colour by matrix (old)", "colour by table (new)"):
            line += f"{cpu / 15 * 1000:9.1f}/{clock / 15 * 1000:7.1f}"      # parts of "picture settings", not in the sum
            continue
        cpu, clock = cpu / 15 * 1000, clock / 15 * 1000
        total[n][0] += cpu
        total[n][1] += clock
        line += f"{cpu:9.1f}/{clock:7.1f}"
    print(line)
print(f"{'all':34s}" + "".join(f"{c:9.1f}/{t:7.1f}" for c, t in total.values()))
