#!/usr/bin/env python3
"""Compares each damaged picture with the good one before it. Prints numbers only.

    python3 tools/compare_broken_jpeg.py <camera address> [pairs]     from s3-2.2 on: takes the next 8 (or so many) damaged
                                                                      pictures from the camera; none is written to disk
    python3 tools/compare_broken_jpeg.py broken/                      the *_bad.jpg and *_before.jpg of catch_broken_jpeg.py

Both pictures show nearly the same scene, so their numbers (DCT coefficients) can be laid side by side. Behind the place
where the damage begins, the ratio "bad to good" tells what happened in the camera:
  about 1, moved by some blocks          data was lost or belongs to another place
  about the same other value everywhere  the camera compressed more finely or coarsely from there on
  0, with nothing in common              the data makes no sense: bits were lost or changed
  1, but only the average is different   the picture itself became brighter or got another colour
"""
import glob, http.client, json, os, sys, time

import numpy as np

from map_broken_jpeg import Jpeg


def coefficients(j):
    """[MCU, block of the MCU, 64 in zigzag order] as far as the data makes sense, and the bit position behind each MCU.
    The first number of a block is its average, already summed up."""
    d, out, ends, pos = j.data, [], [], 0
    comps = [i for i, n in enumerate(j.per_comp) for _ in range(n)]
    last = [0] * len(j.per_comp)

    def bits(at, n):
        if not n:
            return 0
        v = int.from_bytes(d[at >> 3:(at >> 3) + 4], "big") >> 32 - (at & 7) - n & (1 << n) - 1
        return v if v >> n - 1 else v - (1 << n) + 1

    while len(out) < j.mcus:
        m = np.zeros((len(j.blocks), 64), np.int32)
        for b, (dc, ac) in enumerate(j.blocks):
            k = 0
            while k < 64:
                if pos >= j.n:
                    return np.array(out), ends, "data used up"
                q = pos >> 3
                e = j.tab[ac if k else dc][((d[q] << 16 | d[q + 1] << 8 | d[q + 2]) >> 8 - (pos & 7)) & 0xFFFF]
                if e is None:
                    return np.array(out), ends, "impossible code"
                n, v = e
                pos += n
                if not k:
                    last[comps[b]] += bits(pos, v)
                    m[b, 0] = last[comps[b]]
                    pos, k = pos + v, 1
                elif not v:
                    k = 64
                else:
                    k += v >> 4
                    if k > 63:
                        if v == 0xF0 and k == 64:
                            break
                        return np.array(out), ends, "impossible code"
                    if v & 15:
                        m[b, k] = bits(pos, v & 15)
                    pos, k = pos + (v & 15), k + 1
        out.append(m)
        ends.append(pos)
    return np.array(out), ends, f"full, {j.n - pos} bits left"


def read(d):
    j = Jpeg(d)
    i, tables, order, h = 2, b"", [], {}
    while d[i + 1] != 0xDA:
        n = d[i + 2] << 8 | d[i + 3]
        p = d[i + 4:i + 2 + n]
        if d[i + 1] == 0xDB:
            tables += p
        if d[i + 1] == 0xC0:
            order = [(p[7 + 3 * c] >> 4) * (p[7 + 3 * c] & 15) for c in range(p[5])]
            h = -(-(p[3] << 8 | p[4]) // (8 * max(p[7 + 3 * c] >> 4 for c in range(p[5]))))
        i += 2 + n
    j.per_comp, j.across = order, h
    return d, j, tables


def alike(b, g):
    """Ratio bad to good and how closely they go together (1 = the same but for the ratio)"""
    b, g = b.ravel().astype(float), g.ravel().astype(float)
    s = (b * g).sum()
    return s / max((g * g).sum(), 1), s / max(((b * b).sum() * (g * g).sum()) ** .5, 1)


def from_folder(folder):
    for bad in sorted(glob.glob(os.path.join(folder, "*_bad.jpg"))):
        good = bad.replace("_bad.jpg", "_before.jpg")
        if os.path.exists(good):
            yield os.path.basename(bad)[:-8], open(bad, "rb").read(), open(good, "rb").read()


def from_camera(address, pairs):
    def get(path):
        con = http.client.HTTPConnection(address, timeout=10)
        try:
            con.request("GET", path)
            r = con.getresponse()
            return r.status, r.getheader("X-Bad"), r.read()
        finally:
            con.close()

    seen = json.loads(get("/status")[2])["bad"]
    end = time.time() + 60 * pairs
    while pairs and time.time() < end:
        time.sleep(.5)
        try:
            s = json.loads(get("/status")[2])
            if s["bad"] == seen:
                continue
            seen = s["bad"]
            (_, a, bad), (ok, b, good) = get("/capture?bad=1"), get("/capture?before=1")
        except (OSError, ValueError, http.client.HTTPException):
            continue
        if ok == 200 and a and a == b:               # else another one came in between
            seen, pairs = int(a), pairs - 1
            yield f"no. {a} (held back only for their size so far: {s['bad_size']}, light {s['light']}, gain {s['gain']})", bad, good


def main():
    where = sys.argv[1]
    for name, bad, good in from_folder(where) if os.path.isdir(where) else from_camera(where, int((sys.argv + [8])[2])):
        try:
            (db, jb, tb), (dg, jg, tg) = read(bad), read(good)
            b, eb, wb = coefficients(jb)
            g, eg, wg = coefficients(jg)
        except (IndexError, KeyError, ValueError) as e:
            print(f"\n{name}: can't be read: {e!r}")
            continue
        n, w = min(len(b), len(g)), jb.across
        ny = jb.per_comp[0]
        print(f"\n{name}: bad {len(db)} bytes, {len(b)} of {jb.mcus} MCUs ({wb}); good {len(dg)} bytes, {len(g)} MCUs ({wg}); "
              f"{w} MCUs per row; header {'the same' if db[:jb.start] == dg[:jg.start] else 'different'}, tables {'the same' if tb == tg else 'different'}")
        print("  row  bits bad/good | fine detail Y: ratio, alike | best shift in MCUs, alike there | average Y bad good | Cb | Cr | largest number")
        cb = ny + (jb.per_comp[1] if len(jb.per_comp) > 1 else 0) - 1
        for r in range(0, n // w):
            a, z = r * w, (r + 1) * w
            bits = lambda e: e[z - 1] - (e[a - 1] if a else 0)
            k, c = alike(b[a:z, :ny, 1:10], g[a:z, :ny, 1:10])
            best = max(((alike(b[a + max(0, -s - a):z, :ny, 1:10][:len(g[a + s:z + s])], g[a + s:z + s, :ny, 1:10])[1], s)
                        for s in range(-min(a, 2 * w), 2 * w + 1) if z + s <= len(g)), default=(0, 0))
            mean = lambda x, i: x[a:z, i, 0].mean()
            print(f"  {r:3} {bits(eb):6}/{bits(eg):<6} | {k:5.2f} {c:5.2f} | {best[1]:4} {best[0]:5.2f} | {mean(b, 0):6.0f} {mean(g, 0):6.0f} | "
                  f"{mean(b, cb):5.0f} {mean(g, cb):5.0f} | {mean(b, -1):5.0f} {mean(g, -1):5.0f} | {np.abs(b[a:z]).max()}")
        # The place of the change, to 8 MCUs: where detail, amount of data and averages split best into "before" and "after"
        e = np.array([alike(b[i:i + 8, :ny, 1:10], g[i:i + 8, :ny, 1:10])[0] for i in range(0, n - 8, 8)])
        t = np.array([alike(b[i:i + 8, ny:, 1:6], g[i:i + 8, ny:, 1:6])[0] for i in range(0, n - 8, 8)])
        size = lambda x: np.log(np.diff(np.array([0] + x)[:n:8])[:len(e)] + 1.)
        f = [np.clip(e, -1, 4), size(eb) - size(eg)] + [(b[:n, i, 0] - g[:n, i, 0])[:8 * len(e)].reshape(-1, 8).mean(1) for i in (0, cb, -1)]
        f = [x / (x.std() + 1e-6) for x in f]
        cut = min(range(2, len(e) - 2), key=lambda i: sum(((x[:i] - np.median(x[:i])) ** 2).sum() + ((x[i:] - np.median(x[i:])) ** 2).sum() for x in f))
        m = cut * 8
        print(f"  change at about MCU {m} (row {m // w}, {m % w} from the left), byte {jb.raw[min(eb[m] >> 3, len(jb.raw) - 1)]}: "
              f"ratio before {np.median(e[:cut]):.2f}, after {np.median(e[cut:]):.2f}; colour before {np.median(t[:cut]):.2f}, after {np.median(t[cut:]):.2f}")
        parts = []
        for lo, hi in ((1, 3), (3, 6), (6, 10), (10, 15), (15, 28)):
            k, c = alike(b[m:n, :ny, lo:hi], g[m:n, :ny, lo:hi])
            parts.append(f"{lo}-{hi - 1}: {k:.2f} ({c:.2f})")
        print("  behind it, ratio (alike) by fineness, Y:", ", ".join(parts))
        for i, what in ((0, "Y"), (cb, "Cb"), (len(jb.blocks) - 1, "Cr")):
            if m + 50 < n:
                x, y = g[m:n, i, 0].astype(float), b[m:n, i, 0].astype(float)
                s, o = np.polyfit(x, y, 1)
                print(f"  behind it, average of {what}: bad = {s:.2f} * good {o:+.0f} (alike {np.corrcoef(x, y)[0, 1]:.2f}); just before: bad {b[m - 1, i, 0]}, good {g[m - 1, i, 0]}")


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
