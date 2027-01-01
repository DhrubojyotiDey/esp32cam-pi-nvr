#!/usr/bin/env python3
"""Tests firmware/common/jpeg_check.h on a PC: whole pictures of every kind must pass, damaged ones must be found.
Needs g++, numpy and Pillow. python3 firmware/test_jpeg_check/run_test.py [folder with camera pictures]"""
import glob, io, os, random, struct, subprocess, sys, tempfile

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "../../tools"))
from map_broken_jpeg import Jpeg  # noqa: E402

random.seed(1)
rng = np.random.default_rng(1)
WHOLE, DAMAGED, UNKNOWN = "012"


def build(out, *flags):
    subprocess.run(["g++", "-std=c++17", "-Wall", "-Wextra", *flags, "-o", out, os.path.join(HERE, "check.cpp")], check=True)


def run(exe, pictures, *args):
    data = b"".join(struct.pack("<I", len(p)) + p for p in pictures)
    r = subprocess.run([exe, *args], input=data, capture_output=True)
    assert r.returncode == 0, r.stderr.decode()[-2000:]
    return r.stdout.decode().strip()


def scene(w, h, noise=10):
    """Looks a little like a room: smooth light, edges, a white and a dark area, noise."""
    y, x = np.mgrid[0:h, 0:w]
    a, b = rng.uniform(0, 6, 2)
    f = np.stack([120 + 60 * np.sin(x / 170 + a), 115 + 50 * np.sin(x / 200 + y / 140), 110 + 55 * np.cos(x / 90 - b)], -1)
    f[h // 8:h // 3, w // 2:w * 3 // 4] = 255
    f[h // 2:h * 3 // 4, w // 8:w // 3] = 10
    f += np.repeat(np.repeat(rng.normal(0, noise, (h // 8 + 1, w // 8 + 1, 3)), 8, 0), 8, 1)[:h, :w]
    f += rng.normal(0, noise / 3, f.shape)
    return Image.fromarray(np.clip(f, 0, 255).astype(np.uint8))


def jpeg(img, **k):
    b = io.BytesIO()
    img.save(b, "JPEG", **k)
    return b.getvalue()


def start(p):
    i = 2
    while p[i + 1] != 0xDA:
        i += 2 + (p[i + 2] << 8 | p[i + 3])
    return i + 2 + (p[i + 2] << 8 | p[i + 3])


def flip(p):
    b = bytearray(p)
    b[random.randrange(start(p), len(p) - 2)] ^= 1 << random.randrange(8)
    return bytes(b)


def lose(p, n):
    i = random.randrange(start(p), len(p) - 2 - n)
    return p[:i] + p[i + n:]


def newer_piece(p):
    """A piece of the picture replaced by the one 16 KB later, as when it is fetched too late from the chip's ring."""
    n = random.randrange(1, len(p) // 1024 - 17)
    m = random.randrange(64, 1025)
    return p[:n * 1024] + p[(n + 16) * 1024:(n + 16) * 1024 + m] + p[n * 1024 + m:]


def two_in_one(p, others=[]):
    """The start of one picture and the end of the next one, as the camera driver made it on the S3 (2026-12-27)."""
    others.append(p)
    q = random.choice(others)
    p += bytes(-len(p) % 1024)
    a, b = random.randrange(1, len(p) // 1024 + 1), random.randrange(0, len(q) // 1024 - 1)
    return p[:a * 1024] + q[b * 1024:]


def finer_from(part, noise=10):
    """A picture that changes to a finer compression at this part of its height while the header stays as it was, as
    the OV3660 made them (2026-12-27)."""
    img = scene(1024, 768, noise)
    a, b = (Jpeg(jpeg(img, quality=q, subsampling=1)) for q in (60, 82))
    m, bits, n = int(a.mcus * part), 0, 0
    for j, first, last in ((a, 0, m), (b, m, a.mcus)):
        at = [0]
        for _ in range(last):
            at.append(j.mcu(at[-1]))
        k = at[last] - at[first]
        bits = bits << k | (j.bits >> 8 * len(j.data) - at[last]) & (1 << k) - 1
        n += k
    fill = -n % 8
    data = (bits << fill | (1 << fill) - 1).to_bytes((n + fill) // 8, "big").replace(b"\xff", b"\xff\0")
    return a.d[:a.start] + data + b"\xff\xd9"


def main():
    with tempfile.TemporaryDirectory() as d:
        exe, safe = os.path.join(d, "check"), os.path.join(d, "check_safe")
        build(exe, "-O2")
        build(safe, "-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover")

        good = []
        for w, h in ((1024, 768), (640, 480), (320, 240), (800, 600), (1600, 1200), (333, 251)):
            for sub in (0, 1, 2):
                for q in (25, 60, 80, 95):
                    good.append(jpeg(scene(w, h), quality=q, subsampling=sub))
            good.append(jpeg(scene(w, h), quality=70, optimize=True))
            good.append(jpeg(scene(w, h).convert("L"), quality=70))
            good.append(jpeg(scene(w, h), quality=70, restart_marker_blocks=17))
            good.append(jpeg(Image.new("RGB", (w, h), (9, 9, 9)), quality=70))
            good.append(jpeg(Image.fromarray(rng.integers(0, 256, (h, w, 3), np.uint8)), quality=98))
        r = run(safe, good)
        assert r == WHOLE * len(good), r
        print(f"whole pictures: {len(good)} of {len(good)} pass")

        if len(sys.argv) > 1:
            own = [open(f, "rb").read() for f in sorted(glob.glob(os.path.join(sys.argv[1], "*.jpg")))]
            r = run(safe, own)
            print("camera pictures:", ", ".join(f"{r.count(k)} {n}" for k, n in zip("012", ("whole", "damaged", "unknown"))))

        assert run(safe, [jpeg(scene(320, 240), quality=70, progressive=True), b"", b"\xff\xd8", b"x" * 100]) == UNKNOWN * 4
        print("progressive or no JPEG at all: unknown, not damaged")

        base = [jpeg(scene(1024, 768), quality=60, subsampling=1) for _ in range(20)]
        for name, f, least in (("one bit changed", flip, .60), ("1 byte lost", lambda p: lose(p, 1), .85),
                               ("32 bytes lost", lambda p: lose(p, 32), .95), ("1 KB lost", lambda p: lose(p, 1024), .99),
                               ("cut off early", lambda p: p[:random.randrange(start(p), len(p) - 40)] + b"\xff\xd9", .99),
                               ("two pictures in one", two_in_one, .99), ("piece 16 KB too new", newer_piece, .95)):
            # One wrong bit often changes a single spot only, which nobody sees and the check doesn't look for.
            bad = [f(random.choice(base)) for _ in range(1000)]
            bad = [b for b in bad if b not in base]       # nothing changed by chance
            found = run(exe, bad).count(DAMAGED)
            print(f"{name}: {found} of {len(bad)} found")
            assert found >= least * len(bad), name

        # As on the camera: a stream with damaged pictures in between, then a change of the scene that doubles the size
        shots = [random.choice(base) for _ in range(1000)]
        joined = {i for i in range(1, 1000) if random.random() < .03}      # 3 in 100, as on 2026-12-27
        for i in joined:
            a, b = random.choice(base), random.choice(base)
            shots[i] = a[:random.randrange(16, 34) * 1024] + b[random.randrange(1, 9) * 1024:]
        finer = {random.randrange(2, 1000): finer_from(p) for p in [.05, .1, .2, .3, .4, .5, .6, .65] * 3}
        print("changed to finer compression half-way: size", *sorted({f"{len(f) / 36e3:.1f}" for f in finer.values()}), "times the usual;",
              run(safe, finer.values()).count(WHOLE), f"of {len(finer)} look whole")
        for i, f in finer.items():
            shots[i] = f
        joined |= finer.keys()
        shots += [jpeg(scene(1024, 768, 25), quality=80, subsampling=1)] * 50
        joined.add(1000)                        # the first after the change of the scene: held back until the next confirms it
        r, checked = run(safe, shots, "filter").split()
        held = {i for i, c in enumerate(r) if c == "1"}
        print(f"stream: {len(held & joined)} of {len(joined)} damaged pictures held back, {len(held - joined)} good ones, "
              f"{checked} of {len(shots)} checked")
        assert len(held & joined) >= .95 * len(joined) and not held - joined
        torn = [b[:20000] + b"\xff\xd9" for b in base]
        r = run(safe, torn * 5 + base * 2 + torn[:1] + base, "filter").split()[0]
        assert r == "1" * 12 + "0" * 128 + "1" + "0" * 20, r
        print("a camera whose pictures never pass: everything is sent after 12. When they are good again, so is the check")

        # Nonsense must not make it read or write outside: the sanitizers would stop it.
        wild = []
        for p in (good[4], good[40], jpeg(scene(320, 240), quality=70, restart_marker_blocks=9)):
            for _ in range(400):
                b = bytearray(p[:random.choice((len(p), 700, 2000))])
                for _ in range(random.choice((1, 5, 50))):
                    b[random.randrange(min(len(b), random.choice((700, len(b)))))] = random.randrange(256)
                wild.append(bytes(b))
        run(safe, wild)
        print(f"random nonsense: {len(wild)} pictures, never outside the data")
        print("time on this PC:", run(exe, base, "50"), f"({sum(map(len, base)) // len(base) // 1024} KB)")
    print("OK")


if __name__ == "__main__":
    main()
