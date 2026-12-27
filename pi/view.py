"""Per-camera picture changes made on the Pi: mirror, rotate, colour, sharpness and night.

Used by cam_nvr.py for everything a camera board cannot do itself. The result is what gets
recorded, streamed and searched for motion, so every consumer sees the same picture.
A neutral View returns the frame untouched and costs nothing.
"""
import json
import os
from pathlib import Path

import cv2
import numpy as np

# Sliders run from -100 to 100; 0 changes nothing.
SLIDERS = ("brightness", "contrast", "saturation", "warmth", "tint", "sharpness")
ROTATIONS = (0, 90, 180, 270)
DEFAULTS = {**{k: 0 for k in SLIDERS}, "hmirror": 0, "vflip": 0, "rotate": 0, "night": 0}

_ROT = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}


def clean(values, base=None):
    """Return a full settings dict; unknown keys are ignored, bad values raise ValueError."""
    out = dict(base or DEFAULTS)
    for k in DEFAULTS:
        if k not in values:
            continue
        try:
            v = int(values[k])
        except (TypeError, ValueError):
            raise ValueError(f"{k} must be a whole number")
        if k == "rotate":
            if v not in ROTATIONS:
                raise ValueError("rotate must be 0, 90, 180 or 270")
        elif k in SLIDERS:
            v = max(-100, min(100, v))
        else:
            v = 1 if v else 0
        out[k] = v
    return out


def colour_matrix(v):
    """3x4 BGR matrix for brightness, contrast, saturation, warmth and tint, or None if neutral."""
    if not any(v[k] for k in ("brightness", "contrast", "saturation", "warmth", "tint")):
        return None
    b, c, s, w, t = (v[k] / 100.0 for k in ("brightness", "contrast", "saturation", "warmth", "tint"))
    luma = np.array([0.114, 0.587, 0.299])
    sat = (1 + s) * np.eye(3) - s * np.tile(luma, (3, 1))
    gains = np.diag([1 - 0.25 * w + 0.07 * t, 1 - 0.2 * t, 1 + 0.25 * w + 0.07 * t])
    gain = 1 + 0.5 * c
    m = gain * gains @ sat
    offset = np.full((3, 1), 128 * (1 - gain) + 60 * b)
    return np.hstack([m, offset]).astype(np.float32)


class View:
    def __init__(self, values=None):
        self.values = clean(values or {})
        v = self.values
        self.matrix = colour_matrix(v)
        self.colour_lut = None
        if self.matrix is not None and not v["saturation"]:
            # Without saturation no colour depends on another one, so a table gives the same result much faster.
            y = np.rint(np.arange(256)[:, None] * np.diag(self.matrix[:, :3]) + self.matrix[:, 3])
            self.colour_lut = np.clip(y, 0, 255).astype(np.uint8).reshape(1, 256, 3)
        self.night_lut = None
        if v["night"]:
            x = np.arange(256) / 255.0
            y = 255 * x ** 0.55                       # lifts the dark parts most
            gain = 1 + 0.5 * v["contrast"] / 100.0
            y = (y - 128) * gain + 128 + 60 * v["brightness"] / 100.0
            self.night_lut = np.clip(y, 0, 255).astype(np.uint8)

    def apply(self, frame):
        v = self.values
        if v["hmirror"] and v["vflip"]:
            frame = cv2.flip(frame, -1)
        elif v["hmirror"]:
            frame = cv2.flip(frame, 1)
        elif v["vflip"]:
            frame = cv2.flip(frame, 0)
        if v["rotate"]:
            frame = cv2.rotate(frame, _ROT[v["rotate"]])
        if self.night_lut is not None:
            frame = cv2.cvtColor(cv2.LUT(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), self.night_lut), cv2.COLOR_GRAY2BGR)
        elif self.colour_lut is not None:
            frame = cv2.LUT(frame, self.colour_lut)
        elif self.matrix is not None:
            frame = cv2.transform(frame, self.matrix)
        s = v["sharpness"] / 100.0
        if s > 0:
            frame = cv2.addWeighted(frame, 1 + 1.2 * s, cv2.GaussianBlur(frame, (3, 3), 0), -1.2 * s, 0)
        elif s < 0:
            frame = cv2.addWeighted(frame, 1 + s, cv2.GaussianBlur(frame, (5, 5), 0), -s, 0)
        return frame

    def map_box(self, x, y, w, h, iw, ih):
        """Move a box found in the camera's own picture (iw x ih) to the changed picture.

        Returns x, y, w, h and the new picture size.
        """
        v = self.values
        if v["hmirror"]:
            x = iw - x - w
        if v["vflip"]:
            y = ih - y - h
        r = v["rotate"]
        if r == 90:
            return ih - y - h, x, h, w, ih, iw
        if r == 180:
            return iw - x - w, ih - y - h, w, h, iw, ih
        if r == 270:
            return y, iw - x - w, h, w, ih, iw
        return x, y, w, h, iw, ih

    @classmethod
    def load(cls, path):
        try:
            return cls(json.loads(Path(path).read_text()))
        except (OSError, ValueError, AttributeError):
            return cls()

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.values))
        os.replace(tmp, path)
