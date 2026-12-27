#!/usr/bin/env python3
"""Does the frame rate depend on motion? Reads only; run it on the Pi.

  fps_report.py past [hours]     from the recordings and the motion events in them
  fps_report.py past 10:20 10:40 the same for a part of today
  fps_report.py live [seconds]   asks the recorders and the cameras once a second, and watches one stream like a browser does

Recordings carry the time each picture arrived (since the recorder of 2026-12-26 17:54), so the past can be measured too.
"""
import bisect
import json
import subprocess
import sys
import threading
import time
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean, median

CONF = Path("/etc/esp32cam-nvr.d")


def cameras():
    for f in sorted(CONF.glob("*.env")):
        env = dict(x.strip().split("=", 1) for x in f.read_text().splitlines() if "=" in x and not x.lstrip().startswith("#"))
        if env.get("STREAM_PORT"):
            yield env.get("CAM_ID", f.stem), env


def row(name, v):
    v = sorted(v)
    pick = lambda q: v[min(len(v) - 1, int(q * len(v)))]
    return f"    {name:<22}{len(v):>7} s   mean {mean(v):5.1f}   middle {median(v):5.1f}   slowest 10 % below {pick(.1):3d}   fastest 10 % above {pick(.9):3d}" if v else f"    {name:<22}      none"


def past(since, until):
    print(f"{datetime.fromtimestamp(since):%d %b %H:%M:%S} to {datetime.fromtimestamp(until):%H:%M:%S}")
    for cid, env in cameras():
        root = Path(env.get("STORAGE_DIR", f"/storage/cam/{cid}"))
        print(f"\n== {cid}   record {env.get('RECORD_FPS')} stream {env.get('STREAM_FPS')} motion {env.get('MOTION_ENABLED', '1')}")
        starts, ends, seen = [], [], []
        log = root / "events.jsonl"
        for line in log.open(errors="replace") if log.exists() else []:
            try:
                e = json.loads(line)
                t = datetime.fromisoformat(e["t"]).timestamp()
            except (ValueError, KeyError):
                continue
            if t < since - 600 or t > until + 600:
                continue
            if e.get("event") == "motion_start": starts.append(t)
            if e.get("event") == "motion_end": ends.append((t - e.get("seconds", 0), t))
            if e.get("event") == "ai_detect" and e.get("n"): seen.append(t)
        ends.sort(); seen.sort(); first = [a for a, _ in ends]

        def moving(t):
            i = bisect.bisect_right(first, t) - 1
            return i >= 0 and t <= ends[i][1]
        fps, size = {}, {}
        for f in sorted((root / "segments").glob("cam_*.ts")):
            if f.stat().st_mtime < since:
                continue
            t0 = datetime.strptime(f.stem, "cam_%Y-%m-%d_%H-%M-%S").timestamp()
            out = subprocess.run(["nice", "ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts_time,size", "-of", "csv=p=0", str(f)],
                                 capture_output=True, text=True).stdout.split()
            pk = [x.split(",") for x in out]
            pk = sorted((float(p[0]), int(p[1])) for p in pk if len(p) > 1 and p[0] != "N/A")
            if len(pk) < 20:
                continue
            n, b = defaultdict(int), defaultdict(int)
            for p, s in pk:
                k = int(t0 + p - pk[0][0]); n[k] += 1; b[k] += s
            for k in range(int(t0) + 1, max(n)):              # seconds without a picture count as 0
                if since <= k < until:
                    fps[k], size[k] = n[k], b[k]
        if not fps:
            print("    no recordings"); continue
        live = {t: v for t, v in fps.items() if v > 1}        # 1 a second is the repeated picture of a lost camera
        print(f"    seconds with at most 1 picture: {len(fps) - len(live)}")
        print(row("all", live.values()))
        if ends:
            print(row("motion", [v for t, v in live.items() if moving(t)])); print(row("nothing moves", [v for t, v in live.items() if not moving(t)]))
        pairs = []
        for h in sorted({t // 3600 for t in live}):
            a = [v for t, v in live.items() if t // 3600 == h and moving(t)]; c = [v for t, v in live.items() if t // 3600 == h and not moving(t)]
            pairs.append(f"    {datetime.fromtimestamp(h * 3600):%d %H}h  motion {mean(a) if a else 0:5.1f} ({len(a):4d} s)   still {mean(c) if c else 0:5.1f} ({len(c):4d} s)"
                         f"   recorded kB/s {mean(size[t] for t in live if t // 3600 == h) / 1024:6.0f}")
        print("  by hour (the light changes, so compare inside one hour)"); print("\n".join(pairs))
        if until - since <= 3600:
            print("  minute by minute: mean fps, slowest second, seconds with motion, recorded kB/s")
            for m in sorted({t // 60 for t in fps}):
                s = [t for t in fps if t // 60 == m]
                print(f"    {datetime.fromtimestamp(m * 60):%H:%M}  {mean(fps[t] for t in s):5.1f}  {min(fps[t] for t in s):3d}  {sum(moving(t) for t in s):3d}  {mean(size[t] for t in s) / 1024:6.0f}")
        for name, at in (("motion starts", starts), ("an AI detection", seen)):
            alone = [t for i, t in enumerate(at) if i == 0 or t - at[i - 1] > 30]
            if alone:
                curve = [[live[int(t) + d] for t in alone if int(t) + d in live] for d in range(-20, 21, 4)]
                print(f"  around {name} ({len(alone)} times, 30 s quiet before)\n    " + "  ".join(f"{d:+d}s {mean(v) if v else 0:.1f}" for d, v in zip(range(-20, 21, 4), curve)))


def get(url, timeout=2):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def watch(port, seconds, out):
    """Counts the pictures a browser would get."""
    end = time.time() + seconds
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/stream", timeout=10) as r:
            while time.time() < end:
                line = r.readline()
                if line.lower().startswith(b"content-length:"):
                    n = int(line.split(b":")[1]); r.readline(); r.read(n); out.append(time.time())
    except OSError as e:
        print("stream:", e)


def live(seconds):
    cams, rows, shown = list(cameras()), defaultdict(list), {}
    for cid, env in cams:
        threading.Thread(target=watch, args=(env["STREAM_PORT"], seconds, shown.setdefault(cid, [])), daemon=True).start()
    end, i = time.time() + seconds, 0
    while time.time() < end:
        t = time.time()
        for cid, env in cams:
            h = get(f"http://127.0.0.1:{env['STREAM_PORT']}/health")
            b = get("http://" + env["CAM_URL"].split("//")[1].split(":")[0] + "/status") if i % 5 == 0 and env["CAM_URL"].startswith("http") else None
            if h:
                rows[cid].append((t, h["frames"], h["motion"], b))
        i += 1
        time.sleep(max(0, 1 - (time.time() - t)))
    for cid, env in cams:
        r = rows[cid]; got = {True: [0, 0], False: [0, 0]}
        for a, b in zip(r, r[1:]):
            if a[2] == b[2]: got[a[2]][0] += b[1] - a[1]; got[a[2]][1] += b[0] - a[0]
        print(f"\n== {cid}: arrived with motion {got[True][0] / max(1, got[True][1]):.1f} fps ({got[True][1]:.0f} s), still {got[False][0] / max(1, got[False][1]):.1f} fps ({got[False][1]:.0f} s);"
              f" a browser got {len(shown[cid]) / seconds:.1f} fps")
        for t, frames, motion, b in r:
            if b:
                print("   ", datetime.fromtimestamp(t).strftime("%H:%M:%S"), "motion" if motion else "still ",
                      {k: b.get(k) for k in ("fps_camera", "fps_sent", "jpeg_kb", "night", "gain", "light", "rssi", "aec_value", "dropped") if k in b})


if __name__ == "__main__":
    mode, args = (sys.argv + ["past"])[1], sys.argv[2:]
    if mode == "live":
        live(float(args[0]) if args else 300)
    elif len(args) == 2:
        past(*(datetime.combine(datetime.now(), datetime.strptime(a, "%H:%M").time()).timestamp() for a in args))
    else:
        past(time.time() - float(args[0] if args else 15) * 3600, time.time())
