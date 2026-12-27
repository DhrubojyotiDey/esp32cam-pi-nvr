#!/usr/bin/env python3
"""What makes the S3 send damaged pictures? Counts them with different settings, in turns, and puts everything back.

Run it on the Pi:  python3 tools/broken_by_setting.py <camera address> [condition ...]        (about 70 s per condition, three times)

  normal   as always
  quiet    detection only on every 300th picture, so the sensor's gain is hardly read either
  bus      like "quiet", but one register of the sensor is read and written back unchanged 5 times per second
  frozen   exposure, gain and white balance stay as they are, instead of following the light
  bars     the sensor's own colour bars instead of the scene. The recording shows them, too
  out8, out17, out25   the OV3660 hands its data over at 7.7, 16.7 or 25 MHz instead of 10
  clock45, clock40     the OV3660 works at 45 or 40 MHz instead of 50: a tenth or a fifth fewer pictures per second

Out and clock conditions are for the OV3660 at 20 MHz only; the camera is started afresh behind them (about a second).
Without conditions: normal, frozen and bars. (normal, quiet and bus made no difference on 2026-12-27: 1.6, 1.3 and 1.4 %.)
Person detection is as good as off during quiet, bus and bars. Nothing is saved on the camera and no picture is fetched:
from s3-2.1 on the camera counts the damaged pictures it drops (`bad` in /status). After 12 in a row it sends them all, and
then they can't be counted: a line says so instead of giving a number. Up to s3-2.2 that lasts until the camera restarts.
"""
import http.client, json, sys, time

BACK = "/set?save=0&every=3&aec=1&agc=1&awb=1&colorbar=0"
CONDITIONS = {"normal": "", "quiet": "&every=300", "bus": "&every=300", "frozen": "&aec=0&agc=0&awb=0", "bars": "&colorbar=1",
              # 0x3824: 100 MHz divided by this (the driver sets 10). 0x303B: times 1.67 MHz (the driver sets 30)
              "out8": "&reg=3824:1f:0d", "out17": "&reg=3824:1f:06", "out25": "&reg=3824:1f:04",
              "clock45": "&reg=303b:1f:1b", "clock40": "&reg=303b:1f:18"}
CLOCKS_BACK = ("/set?save=0&reg=3824:1f:0a", "/set?save=0&reg=303b:1f:1e")
SAME = "/set?save=0&reg=3a18:0:0"            # upper bits of the gain limit; mask 0 = keep them all


def get(address, path):
    con = http.client.HTTPConnection(address, timeout=10)
    try:
        con.request("GET", path)
        r = con.getresponse()
        b = r.read()
    finally:
        con.close()
    if r.status != 200:
        raise OSError(f"{path}: {r.status}")
    return b


def main():
    address = sys.argv[1]
    turns, seconds = 3, 65
    total = {}
    status = lambda: json.loads(get(address, "/status"))
    before = status()
    names = sys.argv[2:] or ["normal", "frozen", "bars"]
    if unknown := set(names) - CONDITIONS.keys():
        sys.exit(f"unknown: {', '.join(unknown)}")
    usual = {"every": 3, "aec": 1, "agc": 1, "awb": 1}
    if other := {k: before[k] for k, v in usual.items() if before[k] != v}:
        sys.exit(f"not as usual: {other}. Somebody is testing something")
    if "bad" not in before:
        sys.exit(f"{before['fw']} does not count damaged pictures, s3-2.1 or newer does")
    clocks = any("reg=" in CONDITIONS[name] for name in names)
    if clocks and (before["sensor"], before["xclk"]) != ("OV3660", 20):
        sys.exit("out and clock conditions are for an OV3660 at 20 MHz")
    back = (BACK, *(CLOCKS_BACK if clocks else ()))
    try:
        for turn in range(turns):
            for name in names:
                for path in back:
                    get(address, path)
                if CONDITIONS[name]:
                    time.sleep(3)                # let exposure and colours settle before they are frozen
                    get(address, "/set?save=0" + CONDITIONS[name])
                time.sleep(2)
                a, fail, end = status(), 0, time.time() + seconds
                while time.time() < end:
                    if name == "bus":
                        try:
                            get(address, SAME)
                        except (OSError, http.client.HTTPException):
                            fail += 1
                    time.sleep(.2)
                s = status()
                if s["uptime_s"] < a["uptime_s"]:
                    sys.exit("the camera restarted meanwhile")
                bad = s["bad"] - a["bad"]
                n = s["frames"] - a["frames"] + bad          # "frames" are the good ones
                if s.get("gave_up", 0) > a.get("gave_up", 0) or s["checked"] == a["checked"]:
                    print(f"{turn + 1} {name:7} no number: so many damaged that the camera stopped sorting them out", flush=True)
                    if "gave_up" not in s:
                        sys.exit("it does so until it restarts, so nothing can be counted any more")
                    total.setdefault(name, [0, 0])[1] = None
                    continue
                print(f"{turn + 1} {name:7} {bad:3} of {n} damaged = {100 * bad / max(n, 1):.1f} %, {fail} failed; every {s['every']}, "
                      f"fps_camera {s['fps_camera']}, light {s['light']}, gain {s['gain']}, picture {s['jpeg_kb']} KB, rssi {s['rssi']}", flush=True)
                sums = total.setdefault(name, [0, 0])
                if sums[1] is not None:
                    sums[0] += bad
                    sums[1] += n
    finally:
        for _ in range(10):
            try:
                for path in back:
                    get(address, path)
                if clocks:                       # the same quality once more: starts the camera with all the driver's values
                    get(address, f"/set?save=0&q={before['q']}")
                s = json.loads(get(address, "/status"))
                if all(s[k] == v for k, v in usual.items()):
                    print("everything is back as it was")
                    break
            except (OSError, ValueError, http.client.HTTPException):
                pass
            time.sleep(3)
        else:
            print("NOT PUT BACK: open", BACK, "on the camera, or restart it")
    for name, (bad, n) in total.items():
        print(f"{name}: " + ("too many" if n is None else f"{bad} of {n} = {100 * bad / max(n, 1):.1f} %"))


if __name__ == "__main__":
    main()
