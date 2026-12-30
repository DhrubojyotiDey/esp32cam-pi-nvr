# Architecture

## Components and responsibilities
| Component | Does | Does not |
|---|---|---|
| ESP32-CAM | Capture JPEG frames, serve MJPEG to the paired Pi, answer `/info`, `/snap`, `/pair`, redirect browsers | Store video, run AI, accept several stream clients |
| Raspberry Pi 4 | Pull the stream, record, detect motion, serve live view, merge daily files, discover cameras | Run the camera's Wi-Fi setup |
| MaixDuino | Optional: pull small frames, run YOLO | Handle full-size video |

## Pairing and discovery ("like Bluetooth")
1. Camera boots, joins Wi-Fi, announces mDNS `esp32cam-<mac>.local` (services `http` and `esp32cam`, port 81) and serves `GET /info` on port 80:
   `{"type":"esp32cam","id":"esp32cam-643200","ip":"<ip>","stream_port":81}`.
2. `cam_discover.py` (timer every 2 min) scans the Pi's /24 for `/info`. A camera without `/etc/esp32cam-nvr.d/<id>.env` gets one
   (`CAM_ID`, `CAM_URL=http://<id>.local:81/stream`, `STORAGE_DIR=<root>/<id>`, next free `STREAM_PORT`) and the unit is enabled.
3. Before opening the stream, `cam_nvr.py` calls `GET http://<cam>/pair?port=<STREAM_PORT>`. The camera stores the Pi's IP and
   port in NVS (namespace `pair`). From `motion-15` and `s3-2.6` on, another address is accepted only after the paired Pi was silent for
   60 s, see [firmware.md](firmware.md#restart-and-pairing).
4. After pairing: port 80 answers every other client with `302 http://<pi>:<port>/`; the stream on :81 is restricted to the Pi.
5. The Pi resolves `<id>.local` itself (ffmpeg's own mDNS is unreliable) and passes the IP to ffmpeg. If the name does not resolve,
   it scans the LAN for the same `CAM_ID`, so changed DHCP addresses are not a problem.

No IP is reserved anywhere. Forget everything with `f` on the camera's serial console.

## Data flow on the Pi
`cam_nvr.py` per camera: OpenCV reads the MJPEG stream; frames go to ffmpeg (libx264 veryfast, CRF 27, mpegts, 600 s segments)
with a timestamp overlay; a downscaled copy (320 px wide) feeds MOG2 background subtraction; boxes are drawn only on the
live-view copy. If the camera drops, the recorder writes "NO SIGNAL" frames so the daily file keeps wall-clock length.

Nightly (`merge_all.sh`, 00:30): concatenate yesterday's segments with `-c copy` into `daily/YYYY-MM-DD.mkv`, delete old data per retention,
keep unreadable segments under `segments/bad/`.

## Storage layout
```
<STORAGE_ROOT>/<camera-id>/
  segments/cam_YYYY-MM-DD_HH-MM-SS.ts
  daily/YYYY-MM-DD.mkv
  snapshots/*.jpg
  events.jsonl
```

## MaixDuino path
See [maixduino.md](maixduino.md). Preferred design: the MaixDuino sends only labels and boxes; the Pi keeps full-rate recording
and draws the labels itself. Pi fallback labelling (if no MaixDuino) is future work.
