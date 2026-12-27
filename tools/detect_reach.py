#!/usr/bin/env python3
"""How small may a person be for the S3's own detection? Sends stored pictures to the board and prints what it sees.

Needs s3-2.1 or newer. Run it on the Pi the camera is paired with; other machines are refused:
    python3 tools/detect_reach.py <camera address> <empty scene.jpg> <picture with a person.jpg> ...

Each picture is sent as it is, then made smaller and put into the empty scene, which is what a person further away looks
like. For every size it also sends only the quarter of the picture (half as wide and high) around the person: that shows
whether looking at enlarged parts would reach further. Nothing is saved or reported, on the board or here.
"""
import http.client, json, sys

import cv2

SIZES = (100, 80, 65, 50, 40, 30, 25, 20)


def ask(address, picture):
    """What the board sees in a picture: [(score, [left, top, right, bottom])], best first."""
    for quality in (90, 80, 65):
        body = cv2.imencode(".jpg", picture, [cv2.IMWRITE_JPEG_QUALITY, quality])[1].tobytes()
        if len(body) <= 400 * 1024:
            break
    con = http.client.HTTPConnection(address, timeout=20)
    try:
        con.request("POST", "/detect", body, {"Content-Type": "image/jpeg"})
        r = con.getresponse()
        a = json.loads(r.read())
    finally:
        con.close()
    if not a.get("ok"):
        raise SystemExit(f"the camera answers {r.status}: {a.get('error')}")
    return sorted(((b["score"], b["box"]) for b in a["boxes"]), reverse=True)


def smaller(picture, empty, percent, cx):
    """The picture at a smaller size in the empty scene, standing on its lower edge. Also gives the new centre of cx."""
    h, w = empty.shape[:2]
    sw, sh = w * percent // 100, h * percent // 100
    x = min(max(cx - cx * percent // 100, 0), w - sw)
    out = empty.copy()
    out[h - sh:, x:x + sw] = cv2.resize(picture, (sw, sh), interpolation=cv2.INTER_AREA)
    return out, x + cx * percent // 100, h - sh // 2


def part(picture, cx, cy):
    h, w = picture.shape[:2]
    x, y = min(max(cx - w // 4, 0), w // 2), min(max(cy - h // 4, 0), h // 2)
    return picture[y:y + h // 2, x:x + w // 2]


def main():
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    address, empty = sys.argv[1], cv2.imread(sys.argv[2])
    if empty is None:
        sys.exit(f"{sys.argv[2]} can't be read")
    h, w = empty.shape[:2]
    best = ask(address, empty)
    print(f"empty scene {w}x{h}: best {best[0][0] if best else 0:.2f}")
    print("picture                  size  person's height   whole   enlarged part")
    for name in sys.argv[3:]:
        picture = cv2.imread(name)
        if picture is None or picture.shape != empty.shape:
            print(f"{name}: can't be read, or has another size than the empty scene")
            continue
        found = ask(address, picture)
        if not found:
            print(f"{name[-24:]:24} the board sees nobody in it, not even with a score of 0.20")
            continue
        left, top, right, bottom = found[0][1]
        for percent in SIZES:
            p, cx, cy = smaller(picture, empty, percent, (left + right) // 2)
            whole, near = ask(address, p), ask(address, part(p, cx, cy))
            print(f"{name[-24:]:24} {percent:3} %      {(bottom - top) * percent // h:3} %        {whole[0][0] if whole else 0:.2f}"
                  f"    {near[0][0] if near else 0:.2f}", flush=True)


if __name__ == "__main__":
    main()
