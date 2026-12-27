#!/usr/bin/env python3
"""Tries the Pi's person check on recordings: when would there have been an alert?

Run it on the Pi, at low priority:
    nice -n 19 python3 tools/person_check_recordings.py [--pi DIR] [--all] <recording> ...

It takes 8 pictures per second (--fps: MOTION_FPS of the camera), searches them for motion and lets the detector look at those that
pi/person_check.py asks for. Prints every look with a person in it (with --all also the others), the alerts, and how many
looks there were. No picture is kept. The recorder draws the motion boxes and the time into the recording, so the
detector finds it a little harder here than live; the strip with the time is covered.
"""
import argparse, os, subprocess, sys, tempfile, time
from pathlib import Path

W, H = 1024, 768


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--pi", default="/opt/esp32cam-nvr", help="folder with cam_nvr.py, nanodet.py and person_check.py")
    a.add_argument("--model", default="/opt/esp32cam-nvr/models/object_detection_nanodet_2022nov.onnx")
    a.add_argument("--conf", type=float, default=None)
    a.add_argument("--fps", type=float, default=8)
    a.add_argument("--all", action="store_true")
    a.add_argument("recordings", nargs="+")
    a = a.parse_args()
    FPS = a.fps
    # The recorder's own code finds the motion. It must not touch the recorder's folders.
    tmp = tempfile.mkdtemp()
    os.environ.update(STORAGE_DIR=tmp, VIEW_DIR=tmp, ADDRESS_DIR=tmp, CAM_ID="test", PERSON_CHECK="0")
    sys.path.insert(0, a.pi)
    import cam_nvr, nanodet, person_check
    model = nanodet.NanoDet(a.model)
    conf = person_check.PERSON_CONF if a.conf is None else a.conf
    total = [0, 0, 0, 0.0]
    for name in a.recordings:
        motion, check = cam_nvr.Motion(), person_check.PersonCheck(conf)
        looks = seen = alerts = n = moving = 0
        spent = 0.0
        p = subprocess.Popen(["ffmpeg", "-v", "error", "-threads", "1", "-i", name, "-vf", f"fps={FPS},scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        print(f"== {Path(name).name}", flush=True)
        while len(b := p.stdout.read(W * H * 3)) == W * H * 3:
            t, n = n / FPS, n + 1
            frame = cam_nvr.np.frombuffer(b, cam_nvr.np.uint8).reshape(H, W, 3).copy()
            frame[H - 40:, :320] = 0
            boxes = motion._search(frame) or ([(0, 0, W, H)] if motion.flood else [])
            moving += bool(boxes)
            if not check.wants(t, boxes, (W, H)):
                continue
            t0 = time.time()
            items = nanodet.detect(model, frame, .25, ["person"])
            spent += time.time() - t0
            looks += 1
            best = max(items, key=lambda d: d["conf"], default=None)
            alert = check.found(t, items, H)
            if best and best["conf"] >= conf or alert or a.all:
                seen += bool(best and best["conf"] >= conf)
                what = f"{best['conf']:.2f}  height {100 * best['h'] // H} %, at {100 * (best['x'] + best['w'] // 2) // W} % of the width" if best else "nobody"
                print(f"  {int(t // 60):2}:{t % 60:04.1f}  {what}{'   ALERT' if alert else ''}", flush=True)
            alerts += bool(alert)
        p.wait()
        print(f"   {n / FPS / 60:.1f} min, {moving / FPS:.0f} s with motion, {looks} looks, {seen} with a person, {alerts} alerts, "
              f"{1000 * spent / max(looks, 1):.0f} ms per look", flush=True)
        for i, v in enumerate((n / FPS / 60, looks, alerts, spent)):
            total[i] += v
    print(f"All: {total[0]:.0f} min, {total[1]} looks, {total[2]} alerts, detector busy {100 * total[3] / max(total[0] * 60, 1):.1f} % of the time")
    os._exit(0)          # cam_nvr's own threads


if __name__ == "__main__":
    main()
