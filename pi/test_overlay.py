"""Unit test for the AI label overlay: scaling from the detector's 320x240
space to the camera frame, green box drawing, and TTL expiry."""
import sys, time
sys.path.insert(0, "/tmp")
import numpy as np
import cam_nvr_test as c

frame = np.zeros((1024, 1280, 3), np.uint8)

# a box at 40,30 size 80x150 in 320x240 space -> x4 in 1280x1024 space
det = [{"label": "person", "conf": 0.72, "x": 40, "y": 30, "w": 80, "h": 150}]
with c.S.lock:
    c.S.ai = det
    c.S.ai_iw, c.S.ai_ih = 320, 240
    c.S.ai_ts = time.time()
    c.S.ai_source = "unittest"

scaled = c.ai_boxes_for(frame)
print("scaled_boxes", scaled)
assert scaled[0][0] == 160 and scaled[0][1] == 128, "x,y scaling wrong"
assert scaled[0][2] == 320 and scaled[0][3] == 640, "w,h scaling wrong"
print("SCALING_OK expected x=160 y=128 w=320 h=640")

out = c.annotate(frame, [])
green = int(((out[:, :, 1] > 180) & (out[:, :, 0] < 80) & (out[:, :, 2] < 80)).sum())
print("green_pixels_drawn", green)
assert green > 500, "no green AI box drawn"
print("DRAW_OK")

# TTL expiry: age the POST past AI_BOX_TTL and the boxes must disappear
with c.S.lock:
    c.S.ai_ts = time.time() - (c.AI_BOX_TTL + 1)
print("after_ttl_boxes", c.ai_boxes_for(frame))
assert c.ai_boxes_for(frame) == [], "stale boxes not expired"
out2 = c.annotate(frame, [])
green2 = int(((out2[:, :, 1] > 180) & (out2[:, :, 0] < 80) & (out2[:, :, 2] < 80)).sum())
print("green_pixels_after_ttl", green2)
assert green2 == 0, "green pixels still drawn after TTL"
print("TTL_OK")
print("ALL_OVERLAY_TESTS_PASSED")
