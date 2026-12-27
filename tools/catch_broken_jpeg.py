#!/usr/bin/env python3
"""Catches damaged pictures of an ESP32 camera, byte for byte as the camera sent them, and says what they look like.

Run it on the Pi:  python3 tools/catch_broken_jpeg.py <camera address> --minutes 5 --out /storage/cam/broken
It asks for /capture a few times per second next to the recorder, which keeps running. Only damaged pictures are kept,
each with the good one before it. The pictures show your home: don't put them in the public repository.

Four signs of damage:
  colour   far too much green, in the whole picture or in its lower half
  decoder  the JPEG decoder complains (data missing at the end, or left over)
  marker   a JPEG marker inside the picture data, where none can be
  repeat   a piece of the picture turns up again exactly 16 KB later. The camera's data passes through a ring of
           16 pieces of 1 KB in the chip; a piece that is copied too late has already been replaced by the one 16 further on
"""
import argparse, http.client, json, os, tempfile, time

import cv2
import numpy as np

RING, PIECE = 16, 1024


def scan_start(b):
    """Where the picture data begins, behind the JPEG's header."""
    i = 2
    while i + 4 <= len(b) and b[i] == 0xFF:
        n = int.from_bytes(b[i + 2:i + 4], "big")
        if b[i + 1] == 0xDA:
            return i + 2 + n
        i += 2 + n
    return -1


def repeats(b, distance):
    """Pieces that share at least 48 bytes in a row with the data `distance` pieces later: [(piece, bytes), ...]"""
    a = np.frombuffer(b, np.uint8)
    d = distance * PIECE
    if len(a) <= d:
        return []
    same = a[:-d] == a[d:]
    out = []
    for p in range(0, len(same), PIECE):
        s = np.concatenate(([0], same[p:p + PIECE].view(np.uint8), [0]))
        edge = np.flatnonzero(np.diff(s.astype(np.int8)))
        run = int((edge[1::2] - edge[::2]).max()) if len(edge) else 0
        if run >= 48 and len(set(b[p:p + PIECE])) > 32:      # flat areas repeat a few bytes by themselves
            out.append((p // PIECE, run))
    return out


def decode(b):
    """The picture at a quarter of its size, and what the decoder wrote to stderr about it."""
    old = os.dup(2)
    with tempfile.TemporaryFile() as f:
        os.dup2(f.fileno(), 2)
        try:
            img = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_REDUCED_COLOR_4)
        finally:
            os.dup2(old, 2)
            os.close(old)
        f.seek(0)
        return img, f.read().decode(errors="replace").strip()


def check(b):
    """What is wrong with this picture: {} if nothing was found."""
    bad = {}
    s = scan_start(b)
    if not b.startswith(b"\xff\xd8") or not b.endswith(b"\xff\xd9") or s < 0:
        return {"frame": "no start, header or end"}
    a = np.frombuffer(b, np.uint8)[s:-2]
    at = np.flatnonzero((a[:-1] == 0xFF) & (a[1:] != 0))
    if len(at):
        bad["marker"] = [[int(s + i), int(a[i + 1])] for i in at[:8]]
    r = repeats(b, RING)
    if r:
        bad["repeat"] = r
    img, said = decode(b)
    if said:
        bad["decoder"] = said[:200]
    if img is None:
        bad["decode"] = "failed"
        return bad
    rows = img.reshape(img.shape[0], -1, 3).mean(1)
    green = rows[:, 1] - (rows[:, 0] + rows[:, 2]) / 2
    if max(green.mean(), green[len(green) // 2:].mean()) > 12:
        bad["colour"] = round(float(green.max()), 1)
    return bad


def get(con, path):
    con.request("GET", path)
    r = con.getresponse()
    b = r.read()
    if r.status != 200:
        raise OSError(f"{path}: {r.status}")
    return b


def main():
    p = argparse.ArgumentParser(description="Catches damaged pictures of an ESP32 camera")
    p.add_argument("camera", help="address of the camera")
    p.add_argument("--path", default="/capture", help="/capture on the S3, /snap on the ESP32-CAM")
    p.add_argument("--minutes", type=float, default=5)
    p.add_argument("--rate", type=float, default=5, help="pictures per second")
    p.add_argument("--out", default="broken")
    p.add_argument("--most", type=int, default=12, help="stop after this many damaged pictures")
    o = p.parse_args()
    os.makedirs(o.out, exist_ok=True)
    con = http.client.HTTPConnection(o.camera, timeout=10)
    report = {"status_before": json.loads(get(con, "/status"))}
    seen = failed = other = 0
    last, found = None, []
    end = time.time() + o.minutes * 60
    while time.time() < end and len(found) < o.most:
        t = time.time()
        try:
            b = get(con, o.path)
        except (OSError, http.client.HTTPException):
            failed += 1
            con.close()
            time.sleep(1)
            continue
        if b != last:
            seen += 1
            other += bool(repeats(b, RING - 1) or repeats(b, RING + 1))   # for comparison: should stay 0
            bad = check(b)
            if bad:
                name = time.strftime("%H%M%S") + f"_{seen}"
                open(os.path.join(o.out, name + "_bad.jpg"), "wb").write(b)
                if last:
                    open(os.path.join(o.out, name + "_before.jpg"), "wb").write(last)
                found.append({"file": name + "_bad.jpg", "bytes": len(b), **bad})
                print(json.dumps(found[-1]), flush=True)
            else:
                last = b
        time.sleep(max(0, 1 / o.rate - (time.time() - t)))
    report["status_after"] = json.loads(get(con, "/status"))
    report.update(pictures=seen, damaged=len(found), failed_requests=failed, repeats_at_15_or_17=other, found=found)
    json.dump(report, open(os.path.join(o.out, "report.json"), "w"), indent=1)
    print(f"{len(found)} of {seen} pictures damaged, {failed} requests failed. Report: {o.out}/report.json")


if __name__ == "__main__":
    main()
