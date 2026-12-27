"""Tests for view.py and the way webapp.py divides settings between board and Pi. Run: python3 test_webapp.py"""
import itertools
import os
import tempfile

import cv2
import numpy as np

os.environ["WEBAPP_STATE"] = os.path.join(tempfile.mkdtemp(), "state.json")
import webapp
from view import View, clean

frame = np.random.default_rng(1).integers(0, 255, (48, 64, 3), np.uint8)
TURN = {0: None, 90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}


def wanted(img, mirror, flip, rotate):
    img = img if rotate == 0 else cv2.rotate(img, TURN[rotate])
    img = cv2.flip(img, 1) if mirror else img
    return cv2.flip(img, 0) if flip else img


def test_orientation_is_the_same_wherever_it_is_done():
    for keys in ({}, {"hmirror": True, "vflip": True}):
        for m, f, r in itertools.product((False, True), (False, True), TURN):
            board, pi = webapp.split({"mirror": m, "flip": f, "rotate": r}, keys)
            img = View({k: board.get(k, 0) for k in ("hmirror", "vflip")}).apply(frame)
            assert np.array_equal(View(pi).apply(img), wanted(frame, m, f, r)), (keys, m, f, r)


def test_boxes_follow_the_picture():
    img = np.zeros((48, 64, 3), np.uint8)
    img[10:18, 5:25] = 255
    for h, v, r in itertools.product((0, 1), (0, 1), TURN):
        view = View({"hmirror": h, "vflip": v, "rotate": r})
        out = view.apply(img)
        x, y, w, hh, W, H = view.map_box(5, 10, 20, 8, 64, 48)
        assert out.shape[:2] == (H, W) and out[y:y + hh, x:x + w].all() and out.any(axis=2).sum() == w * hh


def test_neutral_view_is_free_and_values_are_checked():
    assert View().apply(frame) is frame
    assert clean({"brightness": 900, "other": 1})["brightness"] == 100
    for bad in ({"rotate": 45}, {"contrast": "x"}):
        try:
            clean(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_colour_table_gives_the_same_picture():
    for v in ({"warmth": 50}, {"brightness": -40, "contrast": 60, "tint": -30}, {"saturation": 20, "warmth": 50}):
        view = View(v)
        assert (view.colour_lut is None) == ("saturation" in v)
        assert np.abs(view.apply(frame).astype(int) - cv2.transform(frame, view.matrix)).max() <= 1, v


def test_board_does_what_it_can():
    board, pi = webapp.split({"contrast": -100, "warmth": 30, "night": "on"}, {"contrast": True, "night": True})
    assert board["contrast"] == -2 and board["night"] == 1 and pi["contrast"] == 0 and pi["warmth"] == 30 and pi["night"] == 0


def test_night_picture_of_the_board_is_not_tinted():
    w = {"port": 1, "push": False}
    for night, now, warm in (("on", True, 0), ("auto", True, 0), ("auto", False, 50), ("off", False, 50)):
        board, view, real = {"night": webapp.NIGHT_TO_CAM[night], "night_on": now}, {}, webapp.call

        def call(url, body=None, timeout=4):
            target = view if url.endswith("/view") else board
            target.update(body or {})
            return 200, dict(target)
        webapp.STORE.cam("cam-n").update(values={"night": night, "warmth": 50}, adopted=True, board_keys={"night": True, "night_on": True})
        webapp.call = call
        try:
            assert not webapp.sync("cam-n", w), webapp.ERRORS
        finally:
            webapp.call = real
        assert view["warmth"] == warm, (night, now, view)


for name, fn in list(globals().items()):
    if name.startswith("test_"):
        fn()
        print("ok", name)
