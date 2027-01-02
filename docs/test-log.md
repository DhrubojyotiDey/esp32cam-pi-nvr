# MaixDuino + Pi NVR — test log

All output in this file is pasted verbatim from the device, the Pi, or curl.
Nothing here is a paraphrase. Where a test could not be run, it says so and why.

Date: 2026-12-11. Board: MaixDuino (Sipeed M1 / Kendryte K210), MaixPy
`v0.6.2-89-gd8901fd22` (`sys.implementation` = `(0, 6, 3)`), console on COM15
at 115200. Pi: `192.168.0.196`, NVR live view on port 8081.

---

## Host tooling note

`pyserial` asserts DTR and RTS when it opens a port. On the MaixDuino those
lines drive the K210 ISP-boot and reset pins, so a plain
`serial.Serial("COM15", 115200)` holds the chip and the REPL looks completely
dead — zero bytes, no echo. The port must be opened with both lines
de-asserted:

```
ser = serial.Serial()
ser.port = "COM15"; ser.baudrate = 115200
ser.dtr = False; ser.rts = False
ser.open()
```

This cost one false "the board is bricked" diagnosis during this work.

---

## Ground truth (STEP 1)

```
MicroPython v0.6.2-89-gd8901fd22 on 2024-06-17; Sipeed_M1 with kendryte-k210
Type "help()" for more information.
>>>
print(sys.version); print(sys.implementation)
3.4.0
(name='micropython', version=(0, 6, 3))

print(os.listdir('/'))
['flash']

print('sd' in os.listdir('/'))
False

print(gc.mem_free())
510912

print(os.listdir('/flash'))
['freq.conf', 'main.py', '20class.py', 'config.json', 'network_espat.py', 'espat_upgrade.py', 'network_wiznet5k.py', 'network_esp32.py', 'wifi_setup.py', 'yolo20_demo.py', 'wifi.cfg', 'snap.jpg', 's.jpg', 'det_test.py', 'f.jpg']
```

No SD card. GC heap is `0x80300180-0x80380180 (524288)`; a clean soft reset
reads ~513 KB free.

---

## Frame ingest: what does NOT work (and why the obvious design fails)

MaixPy 0.6.3 has **no file-free way to get a raw RGB565 buffer into an Image.**
The trap is that the buffer constructors accept the argument and silently
ignore it:

```
b = bytearray(b'\x00\xf8' * 76800); print(len(b), 'free', gc.mem_free())
153600 free 206368

im = image.Image(b, size=(320,240)); print(im, 'free', gc.mem_free())
{"w":320, "h":240, "type"="rgb565", "size":153600} free 52416

print('px00', im.get_pixel(0,0), 'pxend', im.get_pixel(319,239))
px00 (0, 0, 0) pxend (0, 0, 0)

b[0]=0x1f; b[1]=0x00; print('zero_copy_check px00', im.get_pixel(0,0))
zero_copy_check px00 (0, 0, 0)
```

Whole-frame statistics confirm the image is zero everywhere, not just pixel 0:

```
print('stats of buffer image', c.get_statistics())
{"l_mean":0, "l_median":0, "l_mode":0, "l_stdev":0, "l_min":0, "l_max":0, "l_lq":0, "l_uq":0, "a_mean":0, ... "b_max":0, "b_lq":0, "b_uq":0}
```

Control test proving the readback itself works:

```
a = image.Image(size=(320,240)); a.set_pixel(0,0,(255,0,0)); print('roundtrip px00', a.get_pixel(0,0))
roundtrip px00 (255, 0, 0)
```

`replace()` / `set()` / `assign()` reject bytes outright:

```
im.replace(b)
TypeError: object 'bytearray' isn't a tuple or list
```

Per-pixel filling is not an alternative — measured:

```
2000 set_pixel ms 8375 extrapolated_full_frame_ms 321600
```

321600 ms = 5.4 minutes per frame.

**Firmware hard fault.** Probing `image.ImageReader(bytearray)` /
`image.ImageWriter(bytearray)` / `image.Image(bytearray)` crashed the
firmware outright:

```
W (304114278670) SYSCALL: sys_exit called by core 0 with 0x539
```

After this the REPL is dead and a DTR/RTS toggle does not recover it; the board
needs a physical reset. No flash writes were in flight, so it is a clean
recovery. Do not call these constructors with buffers.

---

## Decision A — RAM-backed VfsFat (ADOPTED)

`os` on this build exposes `VfsFat` and `mount`, so the per-frame temp JPEG can
live in RAM and never touch the wear-prone internal SPIFFS.

First attempt used per-byte Python loops in `readblocks`/`writeblocks` and was
useless — ~2465 ms per frame. Slice copies (native memcpy) fixed it. Measured
on-board, all timing taken inside one `run()` call so host serial latency
cannot contaminate it:

```
bench_a.run(10, '/flash/f.jpg')
src /flash/f.jpg bytes 4311 free 446720
f0 write=3 decode=43 pix2ai=8 ai=26 []
f1 write=3 decode=43 pix2ai=8 ai=27 []
f2 write=3 decode=43 pix2ai=9 ai=26 []
f3 write=4 decode=42 pix2ai=9 ai=26 []
f4 write=3 decode=43 pix2ai=8 ai=27 []
f5 write=3 decode=43 pix2ai=8 ai=27 []
f6 write=3 decode=43 pix2ai=9 ai=26 []
f7 write=4 decode=42 pix2ai=9 ai=26 []
f8 write=3 decode=43 pix2ai=8 ai=27 []
f9 write=3 decode=43 pix2ai=8 ai=27 []
BENCH_A frames=10 total=852ms fps=11.74 avg_write=3 avg_decode=42 avg_pix2ai=8 avg_ai=26 free=453600
```

**42 ms decode from the RAM disk vs ~288 ms from SPIFFS**, and 11.74 fps for
the full ingest+inference path with no network. Decision order stopped here;
B and C were not needed for ingest.

### JPEG size ceiling (found the hard way)

The decoder's memory scales with the *compressed* size. At ~448 KB free:

```
# 4999-byte JPEG
decoded_4999B {"w":320, "h":240, "type"="rgb565", "size":153600}

# 12727-byte JPEG, same dimensions, same free heap
MemoryError: Out of normal MicroPython Heap Memory! Please reduce the resolution of the image you are running this algorithm on to bypass this issue!

# 8762-byte JPEG
decoded_8762B {"w":320, "h":240, "type"="rgb565", "size":153600}
```

Keep the Pi's `/small.jpg` at `q=60`, which produces ~5 KB at 320x240. Above
roughly 9-10 KB the decode fails even though dimensions are correct.

---

## T1 — board boots to REPL, Wi-Fi auto-connects — **PARTIAL PASS / FAIL**

Boot to REPL: **PASS**, banner above, reproduced after a `machine.reset()`.

Wi-Fi: **FAIL — hardware, not software.** The ESP32 Wi-Fi coprocessor does not
answer over SPI. `lcd.init(freq=15000000)` first (which is what the working
`wifi_setup.py` does, because the ESP32 shares the SPI bus with the LCD) does
not help, and neither does a full `machine.reset()`:

```
from network_esp32 import wifi; print('RESET_RC', wifi.reset(force=True, is_hard=True))
Use Hareware SPI for other maixduino
[esp32_spi] use hard spi(1)
hard spi
esp32 set hard spi clk:9159090
Get version fail
RESET_RC False

print('NIC', wifi.nic, 'CONN', wifi.isconnected() if wifi.nic else None)
NIC None CONN None
```

Retried twice in one session and once after a hard reset — same result every
time. `wifi.nic` is `None`, so every socket raises `OSError: no available NIC`.

**A USB power cycle did not fix it.** After the owner unplugged and replugged
the board, the heap came back clean (`free 512288`) and the REPL banner was
normal, but the ESP32 still did not answer — and crucially the owner's own
known-good `wifi_setup.py`, the code path that provisioned this board
successfully in the past, fails identically:

```
scan failed: 'NoneType' object has no attribute 'scan'

Networks found:
scan failed: 'NoneType' object has no attribute 'scan'
...
print('NIC', wifi.nic)
NIC None
print('CONN', wifi.isconnected() if wifi.nic else 'no nic')
CONN no nic
print('IP', wifi.ifconfig()[0] if wifi.nic else 'none')
IP none
```

(`wifi_setup.run()` loops in its own retry/setup loop when the scan fails,
which is why an unattended call to it appears to hang. It was interrupted with
Ctrl-C; `/flash/wifi.cfg` was never written, because it only saves after a
successful connect.)

This is a hardware-level failure of the ESP32 coprocessor, not a software
problem in this project's code: `lcd.init()` first, `force=True`,
`is_hard=True`, a soft reset, a `machine.reset()`, and a full USB power cycle
have all been tried. Remaining avenues are a different USB port or a powered
hub (the ESP32's current draw), and reflashing the ESP32 SPI firmware with
`/flash/espat_upgrade.py` — the latter is firmware flashing and was **not**
done, as it needs the owner's explicit approval. **Blocked on the owner.**

---

## T2 — fps over >= 60 frames — **PASS (sensor path), BLOCKED (Pi path)**

Board camera (GC0328) as the source, 60 frames:

```
wifi ip None source sensor free 449696
HEAP i=20 free=449824 ok=20 fetch_err=0 post_err=0 elapsed_s=2
HEAP i=40 free=449824 ok=40 fetch_err=0 post_err=0 elapsed_s=4
HEAP i=60 free=449824 ok=60 fetch_err=0 post_err=0 elapsed_s=6
RESULT source=sensor frames=60 ok=60 total=6024ms fps=9.96 avg_fetch=65 avg_decode=0 avg_pix2ai=7 avg_ai=26 fetch_err=0 post_err=0 person_frames=0 seen={} free=449696
```

9.96 fps, zero decode cost, heap flat. The sensor snapshot costs 65 ms, which
is now the bottleneck rather than inference (26 ms).

The Pi-fetch path cannot be measured end-to-end until Wi-Fi works; its local
components are measured above (write 3 ms + decode 42 ms + pix2ai 8 ms +
ai 26 ms = 79 ms, i.e. 11.74 fps before network fetch).

---

## T3 — label POST received by the Pi — **PASS (over the network from the Pi), BLOCKED (from the board)**

Against the **live** service on 8081 after deploying the new `cam_nvr.py`:

```
curl -s -X POST http://127.0.0.1:8081/labels -H "Content-Type: application/json" \
  -d '{"camera":"deploy-check","iw":320,"ih":240,"detections":[{"label":"person","conf":0.9,"x":10,"y":10,"w":50,"h":90}]}'
{"ok": true, "accepted": 1, "posts": 1, "logged": true}

curl -s http://127.0.0.1:8081/health
{"frames": 0, "last_frame_age_s": null, "motion": false, "recording": false, "viewers": 0, "ai_posts": 1, "ai_source": "deploy-check", "ai_labels": ["person"], "ai_age_s": 0.0}

tail -2 /storage/cam/esp32cam-643200/events.jsonl
{"t": "2026-12-11T16:06:09", "event": "motion_end", "seconds": 6.4}
{"t": "2026-12-11T17:13:02", "event": "ai_detect", "source": "deploy-check", "labels": ["person"], "n": 1, "top": 0.9}
```

Error handling, against the isolated test instance:

```
--- malformed json ---
{"error": "bad json", "detail": "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"}
--- wrong path ---
404
--- oversized ---
413
```

Overlay unit test (`pi/test_overlay.py`) — scaling 320x240 -> 1280x1024,
drawing, and TTL expiry:

```
scaled_boxes [(160, 128, 320, 640, 'person', 0.72)]
SCALING_OK expected x=160 y=128 w=320 h=640
green_pixels_drawn 6132
DRAW_OK
after_ttl_boxes []
green_pixels_after_ttl 0
TTL_OK
ALL_OVERLAY_TESTS_PASSED
```

The POST from the **board** is unverified because the board has no working
Wi-Fi (T1). The sender code path is written but the only evidence so far is
`post_labels` returning `-1` with `NIC None`.

---

## T4 — detection accuracy — **PASS as a STATIC test; live test not run**

> This is a **static test**, not a live result. No human stood in front of a
> camera for it. The positive sample is a public-domain photograph
> (Wikimedia Commons, *Man Standing.jpg*, CC BY-SA 3.0) letterboxed to
> 320x240; the negative samples are real frames from this project's own
> ESP32-CAM, visually checked to contain no person.

Positive sample, ground truth = one man, full body, ~90% of frame height:

```
rep0 ai_ms=26 [{'w': 61, 'label': 'person', 'h': 186, 'conf': 0.962, 'y': 50, 'x': 167}]
rep1 ai_ms=27 [{'w': 61, 'label': 'person', 'h': 186, 'conf': 0.962, 'y': 50, 'x': 167}]
rep2 ai_ms=27 [{'w': 61, 'label': 'person', 'h': 186, 'conf': 0.962, 'y': 50, 'x': 167}]
rep3 ai_ms=27 [{'w': 61, 'label': 'person', 'h': 186, 'conf': 0.962, 'y': 50, 'x': 167}]
rep4 ai_ms=27 [{'w': 61, 'label': 'person', 'h': 186, 'conf': 0.962, 'y': 50, 'x': 167}]
DETECT_FILE /ram/p.jpg reps=5 person_hits=5
```

5/5 frames detected `person` at 0.962. This is the first confirmed detection
on this board; the previously documented 20-frame run found nothing.

Negative samples, real ESP32-CAM snapshots with no person in them, at the
MaixPy example threshold of 0.4:

```
t0 rep0 ai_ms=27 []
t0 rep1 ai_ms=26 []
t0 DETECT_FILE /ram/n.jpg reps=2 person_hits=0
t3 rep0 ai_ms=27 [{'w': 95, 'label': 'person', 'h': 150, 'conf': 0.429, 'y': 54, 'x': 4}]
t3 rep1 ai_ms=27 [{'w': 95, 'label': 'person', 'h': 150, 'conf': 0.429, 'y': 54, 'x': 4}]
t3 DETECT_FILE /ram/n.jpg reps=2 person_hits=2
```

`t3` is an empty garden scene — **a false positive at 0.429**. The threshold
was therefore raised from 0.4 to 0.6 (`aiwatch.CONF_THR`) and both samples
re-run:

```
person_q40 thr 0.6
person_q40 rep0 ai_ms=26 [{'w': 61, 'label': 'person', 'h': 186, 'conf': 0.962, 'y': 50, 'x': 167}]
person_q40 rep1 ai_ms=26 [{'w': 61, 'label': 'person', 'h': 186, 'conf': 0.962, 'y': 50, 'x': 167}]
person_q40 DETECT_FILE /ram/n.jpg reps=2 person_hits=2
t3 thr 0.6
t3 rep0 ai_ms=27 []
t3 rep1 ai_ms=27 []
t3 DETECT_FILE /ram/n.jpg reps=2 person_hits=0
```

True positive kept at 0.962, false positive eliminated. Sample size is small
(1 positive, 2 negatives) — this sets the threshold, it does not establish an
accuracy rate.

---

## T5 — 20-minute soak — **PASS**

12000 frames from the board camera, 1203 s (20.05 min), with `gc.mem_free()` printed every 500
frames. First and last checkpoints plus the summary:

```
HEAP i=500 free=447936 ok=500 fetch_err=0 post_err=0 elapsed_s=50
HEAP i=1000 free=447936 ok=1000 fetch_err=0 post_err=0 elapsed_s=100
HEAP i=2000 free=447936 ok=2000 fetch_err=0 post_err=0 elapsed_s=200
...
HEAP i=11000 free=447936 ok=11000 fetch_err=0 post_err=0 elapsed_s=1102
HEAP i=11500 free=447936 ok=11500 fetch_err=0 post_err=0 elapsed_s=1152
HEAP i=12000 free=447936 ok=12000 fetch_err=0 post_err=0 elapsed_s=1203
RESULT source=sensor frames=12000 ok=12000 total=1203075ms fps=9.97 avg_fetch=65 avg_decode=0 avg_pix2ai=7 avg_ai=26 fetch_err=0 post_err=0 person_frames=0 seen={} free=447808
task freed, free=449984
```

`free` is **identical (447936) at all 24 checkpoints** — no heap leak over 12000 frames. 12000/12000
frames succeeded, zero errors, and the board stayed up for the whole run. Sustained 9.97 fps.

Recorder services were untouched throughout and were still healthy afterwards:

```
curl -s http://127.0.0.1:8081/health
{"frames": 20604, "last_frame_age_s": 0.2, "motion": false, "recording": true, "viewers": 1, "ai_posts": 0, "ai_source": "", "ai_labels": [], "ai_age_s": null}

systemctl is-active esp32cam-nvr@esp32cam-643200.service
active
systemctl is-active esp32cam-discover.timer esp32cam-merge.timer
active
active
```

### Two soak attempts failed first, for the same cause

Attempt 1 and 2 both died at startup:

```
ValueError: [MAIXPY]kpu: load error:2006, ERR_NO_MEM: memory not enough
```

`run()` never released the KPU model. Within one session that makes the second `run()` fail; across
a soft reset it still fails, because a soft reboot clears Python state but does not reclaim the KPU
allocation. Fixed by freeing the task in a `finally` block, verified by two consecutive `run()`
calls in one session:

```
RESULT source=sensor frames=20 ok=20 total=2014ms fps=9.93 ... free=443552
task freed, free=444800
RESULT source=sensor frames=20 ok=20 total=2014ms fps=9.93 ... free=443328
task freed, free=444576
```

A **hard** reset (`machine.reset()`) is still required before a model-loading run if a previous
session loaded the model, so the soak was launched that way.

---

## T6 — Wi-Fi drop and recovery — **NOT RUN**

Cannot be run: the board has no working Wi-Fi to drop (T1).

---

## Pi deployment record

```
ROLLBACK_SAVED /opt/esp32cam-nvr/cam_nvr.py.rollback-20261211-171233
INSTALLED
38026cb32ba4a7888bb2b5b5e723a646  /tmp/cam_nvr_test.py
38026cb32ba4a7888bb2b5b5e723a646  /opt/esp32cam-nvr/cam_nvr.py
```

One service restarted, health checked after:

```
systemctl is-active esp32cam-nvr@esp32cam-643200.service
active

curl -s http://127.0.0.1:8081/health
{"frames": 0, "last_frame_age_s": null, "motion": false, "recording": false, "viewers": 0, "ai_posts": 0, "ai_source": "", "ai_labels": [], "ai_age_s": null}
```

`frames: 0` at that moment was a transient mDNS flap of the recorder, not an effect of this change
and not a dead camera — see the correction below.

## Correction: the camera is fine; the recorder flaps

An earlier revision of this log claimed the ESP32-CAM was off the network. **That was wrong, and
both halves of the mistake are worth recording.**

The subnet sweep that "found nothing" launched 253 concurrent `curl` processes on the Pi with 2 s
timeouts; the Pi could not service them and every probe timed out. That is a self-inflicted false
negative, not evidence. A sequential probe with a 10 s timeout answers immediately:

```
curl -s -m 10 -i http://192.168.0.129/info
HTTP/1.1 200 OK
Content-Type: application/json
Content-Length: 80

{"type":"esp32cam","id":"esp32cam-643200","ip":"192.168.0.129","stream_port":81}

ping -c 2 -W 2 192.168.0.129
2 packets transmitted, 2 received, 0% packet loss, time 1002ms
rtt min/avg/max/mdev = 2.331/2.357/2.383/0.026 ms
```

The `frames: 0` reading was real but **transient** — it fell inside one of the recorder's mDNS
flaps, not a dead camera. The recorder is recording normally:

```
curl -s http://127.0.0.1:8081/health
{"frames": 18140, "last_frame_age_s": 0.0, "motion": false, "recording": true, "viewers": 1, "ai_posts": 0, "ai_source": "", "ai_labels": [], "ai_age_s": null}

getent hosts esp32cam-643200.local
192.168.0.129   esp32cam-643200.local

ls -t /storage/cam/esp32cam-643200/segments | head -3
cam_2026-12-11_18-20-01.ts
cam_2026-12-11_18-10-01.ts
cam_2026-12-11_18-00-01.ts
```

What *is* a genuine defect is the flap rate — the service restarted **421 times today**:

```
journalctl -u esp32cam-nvr@esp32cam-643200.service --since today | grep -c "Started esp32cam-nvr"
421
```

Each flap costs ~90-100 s of recording while `esp32cam-643200.local` fails to resolve and the
watchdog exits the process. `CAM_SCAN=0` in `/etc/esp32cam-nvr.d/esp32cam-643200.env` also disables
the subnet-scan fallback, so the service cannot self-heal onto a new address. Pinning the camera's
IP (or resolving the name in Python and handing ffmpeg a literal address) would remove the flapping;
that change has not been made and is not part of this work.

## The frame feed the board consumes

```
curl -s -m 10 "http://127.0.0.1:8081/small.jpg?w=320&h=240&q=60" -o /tmp/sm.jpg -w "http=%{http_code} bytes=%{size_download}\n"
http=200 bytes=4503

python3 -c 'import cv2; print("dims", cv2.imread("/tmp/sm.jpg").shape)'
dims (240, 320, 3)
```

4503 bytes at exactly 320x240 — within the ~9 KB compressed-size ceiling the K210 JPEG decoder
imposes, and the right dimensions for the model.


## 2026-12-25 ESP32-S3 (esp32cam-580978) with the new OV3660 module

- Original flash backed up: `C:\Users\mohar\Documents\Arduino\s3-backup\s3_full_16MB_{1,2}.bin` (16 MB, two reads,
  SHA-256 836ca664...879d both). Restore: `esptool --chip esp32s3 -p COM18 write_flash 0 s3_full_16MB_1.bin`.
- New firmware `firmware/s3-ov3660-bench` (ESP-IDF v6.0): JPEG from the OV3660, MJPEG on :81/stream, settings saved
  in NVS "s3bench". Defaults: 1024x768 q12, xclk 20 MHz, saturation +2, contrast +1, exposure -2, person detection
  every 3rd frame.
- Pi fps sweep (30 s each, q12, xclk 20): QVGA 27, VGA 27, SVGA 18-22, XGA 27, HD 17, SXGA 10, UXGA 6, QXGA 2-4.
  24 MHz xclk: larger frames, SXGA/UXGA failed.
- Detection while streaming XGA: face (MSR+MNP) 40 ms, 4-5/s; person (pico) 140 ms, 3/s; Pi stayed 25-27 fps.
  Owner in view 1 min each: person 166/193 runs (86%), scores 0.71-0.94; face 3/286 (1%): faces at 1-2 m are too
  small after the model's 160x120 resize.
- Pi worker `/etc/esp32cam-nvr.d/esp32cam-580978.env` (backup `.bak-20261225-8fps`): RECORD_FPS 8->25,
  STREAM_FPS 12->25, X264_PRESET veryfast->ultrafast. With veryfast the encoder could not keep up (Pi received 8-17 fps);
  with ultrafast the Pi received 27.2 fps over 2 min, and segment cam_2026-12-25_17-45-08.ts is 1024x768, 25 fps,
  7300 frames in 292 s, 52 MB (about 0.6 GB/h). Pi CPU 44% idle afterwards, 60 C, no throttling.

### 2026-12-25 S3 person detections as Pi doorbell alerts
- Board posts each person detection to `http://<paired hub>/api/v1/detections` (engine "esp32").
- Pi hub: `pi/hub_patch_esp32_doorbell.py` applied to `/opt/esp32cam-nvr/nvr_hub.py` (backup
  `nvr_hub.py.bak-20261225-s3alerts`); new `/etc/esp32cam-nvr.d/doorbell.env` with
  `DOORBELL_CAMERAS=maixduino-gc0328,esp32cam-580978`. Same rule: 3 person frames in 3 s, 60 s cooldown.
- After the hub restart both camera snapshots returned 200 and the dashboard loaded.
- First real alert: 18:02:14, esp32cam-580978, confidence 0.82, photo
  `/storage/cam/esp32cam-580978/doorbell/person_2026-12-25_18-02-14.jpg` (1024x768, box drawn).
  89 posts OK, 0 failed. Stream afterwards: board 28.4 fps, Pi 24.9 fps over 60 s.
- Undo: restore the hub backup and delete doorbell.env, restart esp32cam-nvr-hub.

## 2026-12-27 ESP32-S3: slow times, and `s3-1.7`

Measured on the Pi with `s3-1.6` on the camera, 10:56:58 to 10:57:28 IST, during a slow time that lasted more than 10 minutes:

| | ESP32-S3 (580978) | ESP32-CAM (643200) at the same time |
|---|---|---|
| Ping min/avg/max | 52/248/402 ms, 0 % lost | 10 ms average |
| Pictures taken / sent per second | 27-28 / 1.4-3.1 | |
| Speed of the stream | 87-119 kB/s (about 800 in good times) | |
| Free internal memory | 18-27 KB | |
| Wi-Fi level | -57/-58 dBm (-36 to -45 in good times) | |

The router answered in 0.4 ms, so the Pi and the router were not the cause. What was: not known. `s3-1.7` removes one suspect (Wi-Fi's send buffers) and reports the others.

Emulator (QEMU, ESP32-S3 with a wired network, so nothing about Wi-Fi): the stream code of `s3-1.6` and `s3-1.7` in a small test program, 1024x768 pictures of 32.8 KB, each one byte longer than the one before.

```
new 1600 pictures all right, every last-packet size, 132 fps, 4435 kB/s
new ffmpeg 60 pictures 0
new reader stuck: given up after 24 s {'clients': 0, ...}
new next reader works
new closes for an update
new no crash in the log
old 1600 pictures all right, every last-packet size, 142 fps, 4759 kB/s
packets sent that were not full: old 7.6 %, new 4.4 %
```

Changing `packets` during a stream (32, 8, 44, 20, 43, 9, 32): each time the connection's allowance was exactly that many packets 0.8 s later.
The number of pictures per second in the emulator says nothing about the camera.

### 2026-12-27 `motion-10` and `s3-1.7` on the cameras

`/info` of both, about 11:38 IST, before the S3's update (address left out):

```
{"type":"esp32cam","id":"esp32cam-643200","ip":"<cam-ip>","stream_port":81,"board":"AI-Thinker ESP32-CAM","sensor":"OV2640","fw":"motion-10"}
{"type":"esp32cam","id":"esp32cam-580978","stream_port":81,"board":"ESP32-S3 camera board","sensor":"OV3660","fw":"s3-1.6"}
```

The S3 got `s3-1.7` over Wi-Fi from the Pi at 11:42 IST, 70 s in all, and confirmed it. From its `/status`, 1024x768:

| Time | `fps_camera` | `fps_sent` | `send_kBps` | `send_wait` | `free_heap` | `min_heap` | `max_block` | `rssi` | `wifi`, `channel` |
|---|---|---|---|---|---|---|---|---|---|
| 11:41:10, `s3-1.6`, up 6764 s | 26.8 | 2.3 | | | | | | -58 | |
| 11:42:49, `s3-1.7`, up 18 s | 21.2 | 12.4 | 534 | 86 | 68679 | 32043 | 31744 | -60 | `n 20 MHz`, 11 |
| a little later | | 6.8 | 292 | 94 | 68679 | | | | |

Over 60 s the Pi received 10.4 pictures/s; `fps_sent` was 7.7 to 14.4 and `fps_camera` 19.7 to 25.0. Ping 8/131/901 ms, nothing lost.

- Memory is not short any more. Sending still waits for Wi-Fi about 90 % of the time, so the radio connection is the limit now.
- How much came from `s3-1.7` and how much from the restart is not known: the camera was not restarted with `s3-1.6` for comparison.
- `fps_camera` was lower than before (20-25 instead of 27). `s3-1.7` does not cause that: after the start at 11:54 it was 26.7, with 18.1 pictures/s sent, 823 kB/s and -53 dBm.

About 11:48 the S3 left the network ("no route to host") and came back about 11:54:10 with a fresh start. The owner had unplugged it for a moment (told later, without a time), so this was most likely no fault of the firmware.

### 2026-12-27 `s3-1.8`: coming back by itself, in the emulator
The parts of `main.cpp` for the stream and for coming back, in a small test program (QEMU, ESP32-S3 with a wired network, which stands in for Wi-Fi). Not run on a camera.

| Case | Result |
|---|---|
| Wi-Fi lost and not found again | 2 more attempts to connect, restart after 63 s, then `restart_why` "no Wi-Fi", `reset_reason` 3 |
| The same during the trial of an update | no restart in 80 s |
| Wi-Fi looks connected, but nothing gets through | restart after 64 s, "connection stuck"; the stream was back 2 s after the network |
| Nothing gets through for 40 s | no restart; the same stream program works again after 8 s |
| `video` switched on and off during a stream | the packets change from TOS 0x00 to 0x80 and back |

On the S3 since 12:26 IST: sent over Wi-Fi in 73 s and confirmed 8 s later. About 26 pictures/s reach the Pi. `/status` at 12:34: `uptime_s` 420, `rssi` -39, `wifi_down` 0, `reset_reason` 3, `restart_why` empty, `free_heap` 47899, `min_heap` 32043, `max_block` 31744, `det_err` 3 of 1062 runs. Six readings 1 s apart gave `free_heap` 47899 or 65583: the JPEG decoder of the person detection holds the difference while it works. At about 600 s `det_err` was 6, roughly 0.6 % of the runs; these pictures are skipped. It has not lost its connection there yet, so the restart itself is not proven on the board.

### 2026-12-27 OV2640: brightness and contrast without effect (`motion-10`)
On the camera, brightness and contrast at both ends changed nothing: average brightness 66, spread 33 each time. Night mode made the picture brighter (68 to 97).

Espressif's `ov2640.c` with our `cam_apply()`, compiled on a PC with a pretend camera. `on` is the byte that says what counts: 04 = brightness and contrast, 02 = saturation, 18 = black and white.

```
                motion-10                                  motion-11
normal          on=02  48 48 80 80 20 20 20 06             on=06  48 48 80 80 20 20 20 06
brightness -2   on=02  48 48 80 80 20 20 20 06             on=06  48 48 80 80 20 20 00 06
brightness +2   on=02  48 48 80 80 20 20 20 06             on=06  48 48 80 80 20 20 40 06
contrast -2     on=02  48 48 80 80 20 18 34 06             on=06  48 48 80 80 20 18 34 06
contrast +2     on=02  48 48 80 80 20 28 0c 06             on=06  48 48 80 80 20 28 0c 06
night           on=18  48 48 80 80 20 20 20 06             on=1c  48 48 80 80 20 20 20 06
```

On the camera with `motion-11` (since 12:37 IST), measured on `/snap` with the page's sliders at -100, 0 and +100; `picture_regs` changed as in the table:

| | -100 | 0 | +100 |
|---|---|---|---|
| Brightness: average of the picture | 34.2 | 63.7 | 95.1 |
| Contrast: spread | 25.0 | 33.6 | 41.4 |
| Contrast: average | 76 | 63.7 | 52 |

So with `motion-10` brightness and contrast were never switched on, and brightness was also overwritten by contrast. Black and white was already right in `motion-10`: at night the camera's own picture (`/snap`) had colour 0.0. The Pi's picture was tinted because the Pi added the warmth chosen on its page.

### 2026-12-27 S3 with a better signal (`s3-1.7`)
After the owner moved the camera: -43 dBm, 21.2 of 23.2 pictures/s sent, 1056 kB/s, `send_wait` 76, ping 13 ms on average and 90 at most, with 32 packets. At -60 dBm it had been 7 to 14 pictures/s and 131 ms.

`/settings?packets=` compared there, one minute each, -41 to -43 dBm, no ping lost, 68 KB of internal memory free throughout:

| `packets` | `fps_camera` | `fps_sent` | `send_kBps` | `send_wait` | Ping average / most, ms |
|---|---|---|---|---|---|
| 32 | 23.2 | 21.2 | 1056 | 76 | 13 / 90 |
| 44 | 25.3 | 22.3 | 1100 | 58 | 14 / 124 |
| 16 | 26.8 | 18.4 | 910 | 91 | 9 / 59 |
| 32 again | 26.6 | 23.5 | 1156 | 81 | 12 / 82 |

16 is slower, and 44 lies between the two runs with 32. So 32 stays the default. One minute each with a good signal; nothing is known about 44 with a weak one.

### 2026-12-27 `motion-13` and `s3-2.0`: several Wi-Fi networks, without a camera
**Nothing of this has run on a real camera or a real router yet.** Both firmwares and the starter for the ESP32-CAM compile; the starter for the S3 was not compiled again (only a comment in it changed).

| Test | Result |
|---|---|
| `firmware/test_wifi_networks`: the network code on a PC with a pretend radio, 28 situations (wrong password, network gone, no Pi, weak signal, lost connection, forgetting, full list, 49 days; from the review: the Pi off for a while, a password refused for a minute, a network without the Pi or without addresses, short losses) | all passed |
| `pi/test_wifi_networks.py`: web app and recorder with pretend cameras, 15 tests (there and back with a new address, three kinds of failure, saving on two cameras, older firmware, no password in answers or the log) | all passed |
| The page in Chromium at 1280x850 and 390x844, light and dark, with pretend cameras: look for networks, wrong password, then the right one | works, no script errors |

Still to do on the cameras: a second network there and back, a wrong password, a network without the Pi, and whether looking around disturbs the stream.

### 2026-12-27 Damaged pictures of the S3 (`s3-1.8`), and `s3-2.1`
`tools/catch_broken_jpeg.py` on the Pi fetched 406 pictures from `/capture` in 90 s; 12 were damaged (lower part bright yellow-green, or shifted). `tools/map_broken_jpeg.py` took them apart. In most, the picture is complete, but from some point on its data is 1.5 to 1.7 times as dense while the header still names the old compression. One held two whole pictures. The network is not the cause, the pictures leave the camera's memory like that. `s3-1.8` writes nothing to the camera while running, but reads its gain about once a second; `tools/broken_by_setting.py` will show whether that sets it off (not run yet).

`firmware/test_jpeg_check/run_test.py`, the new check on a PC with 102 good pictures and artificial damage:
```
whole pictures: 102 of 102 pass
progressive or no JPEG at all: unknown, not damaged
one bit changed: 646 of 1000 found
1 byte lost: 909 of 1000 found
32 bytes lost: 1000 of 1000 found
1 KB lost: 1000 of 1000 found
cut off early: 1000 of 1000 found
two pictures in one: 998 of 999 found
piece 16 KB too new: 996 of 1000 found
changed to finer compression half-way: size 1.4 1.5 1.6 1.7 1.8 1.9 2.0 2.1 times the usual; 0 of 23 look whole
stream: 53 of 53 damaged pictures held back, 0 good ones, 70 of 1050 checked
a camera whose pictures never pass: the check switches itself off after 12
random nonsense: 1200 pictures, never outside the data
time on this PC: 617 us per picture (35 KB)
OK
```
`s3-2.1`: both files compile, and `fw_update.inspect()` reads the right board, version and chip. **The watchdog has not been seen working yet:** the QEMU emulator does not have it (a small program with the same `watchdog.c` and a limit of 6 s hung in the emulator without a reset). It is set up with the same calls as ESP-IDF's own in `esp_restart()`. To be tried on the camera with `/set?try_watchdog=1&save=0`. The check of the pictures, `POST /detect` and the history of starts have not run on a camera either.

### 2026-12-27 Person detection of the S3 (`s3-2.1`), and the Pi's person check
`tools/detect_reach.py` sent six pictures of the morning's recordings, each with a person large in view, to the board's `/detect`. The board reports a person from a score of 0.70 on:

| Picture | Whole picture | 512x384 part around the person |
|---|---|---|
| 10:40:26 | 0.33 | 0.66 |
| 10:40:58 | 0.56 | 0.52 |
| 11:45:31, 11:45:32 | nothing, not even 0.20 | not tried |
| 12:05:47 | 0.29 | 0.33 |
| 12:06:17 | 0.39 | 0.29 |
| empty scene | 0.32 | |

So it would have reported none of them, and a lower limit would not help. The pictures had been compressed twice, and people were close and cut off by the edge. NanoDet on the Pi gave the same pictures 0.38 to 0.59. Whether the board's model gets its picture in the right form is still being checked.

### 2026-12-27 `s3-2.1` on the camera, and what `s3-2.2` changes
- Installed from the page at 15:08 IST (81 s). In the first 47 s 27 of 1,204 pictures were dropped as damaged, later 232 of about 11,250 (2.1 %); the recorder logged one damaged picture since. 24 pictures/s sent.
- About 100 pictures sent to `POST /detect`, up to 400 KB each, took the least free internal memory (`min_heap`) from 31,855 to 7,463 bytes: up to 64 KB per connection could be on the way. `s3-2.2` allows 16 KB. A wireless update receives the same way.
- Person detection on the board, limit 0.70: a person standing still, 0.22 to 0.27 of the picture's height, got 0.58 to 0.68 (`det_best`), an empty scene 0.23 to 0.49. People close to the camera and cut off by its edge got 0.3 to 0.66 or nothing. Espressif's own code prepares the picture for the model in the same way (order of colours, squeezed to 224x224, no border), so this is what the model can do.

`s3-2.2` also keeps the last dropped picture and the good one before it (`/capture?bad=1`, `/capture?before=1`), and counts those held back only for their size (`bad_size`). Both files compile, and `fw_update.inspect()` reads the right board, version and chip; not run on a camera yet.

### 2026-12-27 evening: damaged pictures under three conditions, bell notice, clean-up list
**S3 on `s3-2.1`, `tools/broken_by_setting.py`,** three turns of about 65 s per condition, in the dark, RSSI -40 to -42, no restart:

| Condition | Damaged |
|---|---|
| normal | 76 of 4798 = 1.6 % |
| quiet: person detection nearly off, gain read about 6 times instead of once a second | 65 of 4881 = 1.3 % |
| bus | 68 of 4888 = 1.4 % |

Single turns range from 1.1 to 1.7 % in every condition, so none of them is the cause.

**Bell notice when a camera stops (`pi/outages.py`), installed on the Pi at 19:21 IST.** With a pretend camera: the notice came 122 s after the camera stopped, once, and changed to "is back" 26 s after its return. On the Pi, where the MaixDuino has been off since 15:58:
```
19:22:05 outages: []
19:24:20 one entry: maixduino-gc0328, from 19:22:01, "to": null; still exactly one at 19:25:44
```
The recorders were not restarted. Pi idle 39 % before and 40 % after.

**Nightly clean-up, `merge_all.sh --list 2026-12-26` on the Pi, nothing changed:** all three cameras answered "has more than one picture size, keeping its segments unmerged", and there was no "would delete" line. The oldest recording and snapshot are from 10 December, so the first snapshots would go on 11 January (older than 30 full days) and the first unmerged recordings on 10 February (60). The `merge_daily.sh` on the Pi is the version of 10 December without the check for picture sizes: it would have joined 26 December into a file that does not play properly and deleted the segments. So the unit must not be repaired by hand; use `install_cleanup.sh`, which also brings the current scripts.

### 2026-12-27 The watchdog of `s3-2.1` on the board, and 30 minutes to compare with
`/set?try_watchdog=1&save=0`, IST:
```
19:54:17 command given; uptime 4008, starts 2, reset_reason 1
19:56:47 last picture (after 150 s)
19:57:02 /status answers: uptime 13, reset_reason 7, starts 3, last_starts "7 after 4155s,1 after ?,3 after ?"
19:57:03 first picture in the recorder, by itself; 19:57:33 21.3 fps, min_heap 31855
```
30 minutes undisturbed in the dark, 19:22:17 to 19:52:18, -40 dBm: 852 of 43,966 pictures dropped as damaged (1.9 %), no "mjpeg error" in the recorder's log. `fps_camera` 23.9 and 23.1, `fps_sent` 21.8 and 22.5, recorder 22.0 pictures/s on average, `min_heap` 31855.

### 2026-12-27 evening: what damages the S3's pictures, with `s3-2.2`
Installed at 20:00:50 IST, 76 s from start to done. 57 KB padded to 200 KB sent to `/detect`: `min_heap` 31855 before and after, so the smaller receive window works.

**Eight damaged pictures beside the good ones before them** (`tools/compare_broken_jpeg.py`): from some row between 13 and 80 on nothing matches any more, the data is twice as dense, and the averages stay wrong to the last row. All eight still hold one whole picture (6,143 or 6,144 of 6,144 blocks, with the data ending there). So nothing is lost on the way: the chip's compressor loses step with the picture.

**`tools/broken_by_setting.py`,** three turns each: normal 108 of 4785 = 2.3 %, exposure and white balance held still 73 of 4885 = 1.5 %, the chip's own colour bars 16 of 5192 = 0.3 % (their pictures are half as large).

**Clocks of the OV3660,** changed while it was running, counted on the Pi with `JpegCheck.check()` on about 40 % of all pictures, 60 s each:

| Condition | Damaged | Camera's pictures per second |
|---|---|---|
| normal: chip 50 MHz, data handed over at 10 MHz | 50 of 1777 = 2.8 % | 23.6 to 25.1 |
| data at 16.7 MHz | 112 of 1217 = 9.2 % | 27.4 to 27.6 |
| data at 7.7 MHz | 54 of 1687 = 3.2 % | 24.1 to 24.7 |
| chip 40 MHz, data at 8 MHz | 0 of 1217 | 19.7 to 20.1 |

A first run of the same test on the camera's own counters was useless: 12 damaged pictures in a row had switched the check off, and it stayed off. 8 of 182 damaged pictures were less than 1/8 larger than usual, which the camera's check lets through.

**Silence.** At 20:46:45 IST, as the clock was switched to 40 MHz for the sixth time, the S3 vanished: no picture, no ping, no ARP answer, also not after 10 minutes, though the watchdog should have reset it after 150 s. Both cameras had been slow for a moment at 20:45:00. After it was plugged in again at 21:01 it counted one start more, not several. It had been running from a power bank that may switch itself off, which most likely explains it.

**`s3-2.3`** compiles for both boards, `fw_update.inspect()` reads board, version and chip, and the tests of the check for damaged pictures pass. Its question to the web server was tried in the emulator: 500 of 500 answered within 20 ms, and with a request that hangs for 40 s it reported 35 s without an answer and 0 again afterwards. Not run on a camera yet.

### 2026-12-27 night: clock and line of the OV3660, with `s3-2.3`
On the S3 since 22:10:10 IST with 40 MHz and 1840 steps per line: 13.6 to 13.9 pictures per second instead of about 24, 1 of 1,088 damaged. The chip reported 1,094 picture starts, so it skipped every second picture itself. Then with `/set?save=0&clock=..&line=..`, in the dark, the camera chip started again each time:

| Clock, line | Pictures per second | Recorder | Damaged by the camera's check | Counted on the Pi |
|---|---|---|---|---|
| 40, 2300 | 20.7 (19.8 to 21.4) | 20.0 | 0 of 2521 | - |
| 40, 2150 | 21.1 (19.6 to 22.6) | 19.6 | 0 of 1935 | - |
| 45, 2150 | 22.7 (20.7 to 24.4) | 21.1 | 2 of 2776 | 0 of 383 |
| 42, 2150 | not usable, night mode was switched on in between | | 2 | 0 of 341 |

`min_heap` 31855, `gave_up` 0 throughout. `last_starts` proved itself: when the owner unplugged the board at 23:00 it read ">2730s" afterwards.

`s3-2.4` starts with 45 and 2150. It compiles for both boards, `fw_update.inspect()` reads board, version and chip, and the tests pass. Before the update the same values ran for 10 more minutes in night mode on `s3-2.3`: 0 of 5,316 damaged by the camera's check, 0 of 3,944 counted on the Pi.

**`s3-2.4` on the S3** since 23:42:27 IST, installed from the page in 51 s. On 28 December, at another place in the house, it ran 3 h 39 min without a restart: 1 of 115,412 pictures damaged, `gave_up` 0, `min_heap` 31855. The camera made 8.8 pictures per second (night mode), but only about 1 reached the Pi: `rssi` -65, 51 KB/s, `send_wait` 99, against about 600 KB/s at -41 the evening before. So the connection there was the limit. The rate by day at a good place is still to be measured with this version.

### 2026-12-30: restart on request and pairing, in the emulator
For `motion-14` and `s3-2.5`; both cameras were unplugged, so nothing ran on a real board. `firmware/test_wireless_update/run_test.py`, both halves, last lines `ALL PASSED`. New in it, with 12 s of silence instead of 60:

```
ok    not paired yet
ok    the Pi pairs (200, 'you')
ok    nobody else can while it is there (409, 12)
ok    a stranger can't restart the camera
ok    the Pi can
ok    the pairing survives a restart, and the time counts from the start (409, 6)
ok    each request of the Pi counts (409, 5)
ok    the Pi comes from another address after some silence (200, 'you')
ok    the new address may use everything, the old one nothing
ok    and back again, without a port (200, 'you')
ok    the address is saved 10.0.2.2
ok    the Pi restarts it, asking twice does no harm [(200, None), (200, None)]
ok    no update in the moment before the restart (409, 'the camera is restarting')
ok    starts the new version on trial, and no restart then: it would undo the update ((200, None), (409, 'the last update is still on trial'))
```

`firmware/test_restart_log` over 41 starts: `ALL PASSED`, for example `last '3 asked by the Pi after 1234s,1 after ?'`. The emulator has no Wi-Fi and no camera: how long a real camera is away, and that a running stream counts as hearing from the Pi, is still to be seen on the boards.

### 2026-12-31: `motion-14` on the ESP32-CAM, taken back by the board itself
Started from the page at 04:42:38 IST. File sent 04:43:02, restarting 04:43:04, then no answer: no ping, and four searches of the network found nothing. `motion-13` answered again from 04:48:38 on. `GET /update` at 04:50:39: version `motion-13`, last `rolled_back`, uptime 131 s. `/status`: `reset_reason` 3, `rssi` -81.

A crash would have brought the old version back after seconds, and a hang would have needed the plug. 20 s of trying plus 5 minutes of setup network fit to the second, so it most likely missed its one attempt to join. Nobody looked for the setup network, so this is concluded, not seen. In the emulator the real `motion-14` program went through 8 starts up to the search for the camera without a crash, like `motion-13`.

For `motion-15` and `s3-2.6`, in the emulator (`firmware/test_wireless_update`, both halves `ALL PASSED`):

```
ok    a version without pictures: back to v2
ok    it says why                                                   "failed":"v4: no pictures"
ok    a version that gets no Wi-Fi: back to v2, and it says why     "failed":"v6: no Wi-Fi, reason 201, -81 dBm"
ok    power cut during the trial: back to v2                        "failed":"restarted during the trial, reset reason ..."
ok    installing an older version works, the old failure is forgotten
```

`firmware/test_wifi_networks` passes too. The longer attempts themselves need a real board: the emulator has no Wi-Fi.

### 2026-12-31: `s3-2.6` and `motion-15` on the cameras
Both installed from the page and kept. Measured on the Pi, times in IST:

| | S3, `s3-2.6` | ESP32-CAM, `motion-15` |
|---|---|---|
| Update | 20:34:15 to 20:35:07 | file sent in 26 s, confirmed 23:46:18, 28 s without pictures |
| "Restart camera" on the page, until the first new picture | 16.7 s | 16.7 s |
| `restart_why` after it | `asked by the Pi` | `asked by the Pi` |
| `/info` as seen by the Pi | `"pair":"you"`, also after the restart | the same |
| Wi-Fi | -49 dBm | -74 dBm |
| Pictures per second, camera and sent | 17 to 19 sent in the evening, 8.6 in night mode | 12.5 and 1.1 to 1.8 |
| Damaged pictures | 1 of 1,365, then 0 of 531 | - |

The S3 with `s3-2.4` at the same place by day, 06:49: camera 26.4, sent 22.5, recorder 21.9 pictures per second, 954 KB/s, 21 damaged of 85,286.

The first start of `s3-2.6` after `s3-2.4` noted "3 after 4294965105s": it read the check value of the run time (all bits inverted), because the two lay the other way round in the older version. It was 2190 s. This can only happen at that change.

The ESP32-CAM is held back by its Wi-Fi: with the other two cameras switched off, all 12.5 pictures per second arrived. That a second address is refused with 409 while the Pi is there was only tested in the emulator.

### 2026-12-31: person alerts of the S3, and new rules for the Pi's check
The alerts of 28 December, by the colour of the box in the saved photo:

| Camera | Alerts | Confirmed by the Pi's detector (0.45 or more) |
|---|---|---|
| S3, its own detector (0.70 to 0.89) | 258 | 0; two of 20 photos looked at show part of a person |
| S3, the Pi's check | 4 | 1 |
| MaixDuino, its own detector (0.60 to 0.84) | 231 | 0; no person in 20 of 20 photos, all of them dark |

On 31 December (the S3 had power from 04:51 to 11:07 and from 19:58) three visits were found in the recordings, all of people who were partly hidden. None gave an alert, and there was no false one. At 08:49 the detector was sure for half a second only.

The new rules in `pi/person_check.py` on the same recordings (`tools/person_check_recordings.py`, 4 and 8 pictures per second, looks moved by 0 to 3 pictures):

| Recording | Old rules | New rules |
|---|---|---|
| Visit of 31 December, 08:49 | 1 of 6 runs alert | every run |
| Visit of 27 December, 15:17 | every run | every run |
| Night of 31 December, 04:50 to 05:50, a thing that reaches 0.65 | no alert in the runs made | no alert in 4 runs |
| 25 December, 18:14, where people had been sitting before | alert | alert at the same times |
| Visit of 31 December, 10:39, head hidden | no alert | no alert: 0.42 at most |

Two earlier versions of the rules gave a false alert at night. Looking at neighbouring pictures alone is weak proof, because noise changes up to 26 % of the box of a still thing (a visitor 43 to 67 %, one visitor only 7 to 30 %). Hence the limit of 35 % and the learning of things. Not installed yet at the time of writing.

### 2027-01-02: `s3-2.7` and `motion-16`, check-ins and orders (emulator and pretend home, NOT yet on a board)
- `firmware/test_wifi_networks`, a pretend home with several Wi-Fi boxes: ALL PASSED. A box that takes the connection but passes nothing on: the camera is on the other one after 93 s, without a restart. The Pi off for 24 hours, with one, two and three saved networks: 49 restarts, the first after 5 minutes, then 10, 20 and 30 minutes apart; every network has its turn; contact again within 75 s when the Pi is back.
- `firmware/test_checkin`, the real request code in the QEMU emulator against a pretended Pi: ALL PASSED. A report every 3 s in the first minute and while there are no pictures, otherwise every 10.1 s; each order carried out once, also the restart; a stream that hangs ends within 16 ms; silent during an update; an older Pi (404) asked once a minute; damaged answers do no harm. Pi gone: joins again after 29 s, the other network after 90 s, restart after 303 s, then from the beginning. The most stack used was 2,744 of 4,608 bytes.
- `firmware/test_wireless_update`, both halves, and `firmware/test_restart_log` (now also the number of the last order, over 41 starts): ALL PASSED.
- The ESP32-CAM's real program starts in the emulator up to the camera search. Its Wi-Fi and the S3's program can't run there.
- Free internal memory on the boards before the update (Pi, 18:43 to 18:45 IST, streams running): ESP32-CAM 43,488 to 59,024, lowest 28,968; S3 43,515 to 61,203, lowest 31,855. The first build of `motion-16` had a task of its own for the check-ins and would have taken about 7 KB of that, so it was changed.
