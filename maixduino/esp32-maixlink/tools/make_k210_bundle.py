#!/usr/bin/env python3
"""Packs the K210 camera program into src/k210_app.bin, which the maixlink firmware carries (k210app.h).

    python3 make_k210_bundle.py <maixduino dir> <out file>      (CMake runs this at configure time)
    also a PlatformIO pre-script (platformio.ini extra_scripts)

Layout, little endian:
    b'MXA1' | u16 number of files | per file: u8 name length, name, u32 size, 32-byte SHA-256 | the files' bytes in order
The bundle's id is the first 16 bytes of the SHA-256 of all of it. The K210 checks every file and the id.

Only the files in BUNDLE go in. boot.py and appupdate.py are never sent over the air: they are what brings
the board back when a new camera program fails, so they change only by USB. The Wi-Fi settings file stays on
the board and is never read here.
"""
import hashlib
import os
import struct
import sys

BUNDLE = ("maixcam.py", "maixlink.py")      # keep in step with K210_FILES in src/CMakeLists.txt
NEVER = ("boot.py", "appupdate.py", "wifi.cfg")


def build(src_dir):
    head, body = [b"MXA1", struct.pack("<H", len(BUNDLE))], []
    for name in BUNDLE:
        assert name not in NEVER and "/" not in name and len(name) < 32, name
        with open(os.path.join(src_dir, name), "rb") as f:
            data = f.read().replace(b"\r\n", b"\n")         # same bytes whether checked out on Windows or Linux
        head.append(struct.pack("<B", len(name)) + name.encode() + struct.pack("<I", len(data)) + hashlib.sha256(data).digest())
        body.append(data)
    return b"".join(head + body)


def write(src_dir, out):
    data = build(src_dir)
    old = open(out, "rb").read() if os.path.exists(out) else None
    if old != data:                                          # unchanged file: no needless rebuild
        with open(out, "wb") as f:
            f.write(data)
    print("k210 camera program: %d bytes, id %s" % (len(data), hashlib.sha256(data).hexdigest()[:32]))
    return data


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    write(sys.argv[1], sys.argv[2])
else:                                                        # PlatformIO pre-script
    try:
        Import("env")                                        # noqa: F821  (SCons)
        _here = env.subst("$PROJECT_DIR")                    # noqa: F821
        write(os.path.join(_here, ".."), os.path.join(_here, "src", "k210_app.bin"))
    except NameError:
        pass
