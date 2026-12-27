#!/usr/bin/env python3
"""What makes the S3 send damaged pictures? Counts them under three conditions, in turns, and puts everything back.

Run it on the Pi:  python3 tools/broken_by_setting.py <camera address>        (about 10 minutes)

  normal   as always: person detection on every 3rd picture, and once a second the sensor's gain is read
  quiet    detection only on every 300th picture, so the gain is read only about every 11 seconds as well
  bus      like "quiet", but one register of the sensor is read and written back unchanged 5 times per second

Person detection is as good as off during the last two. Nothing is saved on the camera and no picture is fetched: from
s3-2.1 on the camera counts the damaged pictures it drops (`bad` in /status).
"""
import http.client, json, sys, time

NORMAL, QUIET = "/set?save=0&every=3", "/set?save=0&every=300"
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
    if before["every"] != 3:
        sys.exit(f"every is {before['every']}, not 3: somebody is testing something")
    if "bad" not in before:
        sys.exit(f"{before['fw']} does not count damaged pictures, s3-2.1 or newer does")
    try:
        for turn in range(turns):
            for name in ("normal", "quiet", "bus"):
                get(address, NORMAL if name == "normal" else QUIET)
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
                print(f"{turn + 1} {name:7} {bad:3} of {n} damaged = {100 * bad / max(n, 1):.1f} %, {fail} failed; every {s['every']}, "
                      f"det {s['det']}, fps_camera {s['fps_camera']}, det_fps {s['det_fps']}, rssi {s['rssi']}", flush=True)
                sums = total.setdefault(name, [0, 0])
                sums[0] += bad
                sums[1] += n
    finally:
        for _ in range(10):
            try:
                get(address, NORMAL)
                if json.loads(get(address, "/status"))["every"] == 3:
                    print("detection is back on every 3rd picture")
                    break
            except (OSError, ValueError, http.client.HTTPException):
                pass
            time.sleep(3)
        else:
            print("NOT PUT BACK: open", NORMAL, "on the camera, or restart it")
    for name, (bad, n) in total.items():
        print(f"{name}: {bad} of {n} = {100 * bad / max(n, 1):.1f} %")


if __name__ == "__main__":
    main()
