# ESP32-CAM + Raspberry Pi 4 NVR (with a MaixDuino AI experiment)

A home surveillance system built from cheap boards.

- **ESP32-CAM** boards stream MJPEG over Wi-Fi. You flash the *same* sketch on every board.
- A **Raspberry Pi 4** is the only client of every camera. It records 24 h video to a hard disk,
  draws motion boxes, and re-serves a live view to everyone else.
- A **Sipeed MaixDuino** (Kendryte K210) is an optional AI helper that runs a YOLO model on frames.
  Measured limits are documented honestly in [docs/maixduino.md](docs/maixduino.md).

```
 ESP32-CAM  :81/stream (only the Pi may connect)
     |
     v
 Raspberry Pi 4 -- cam_nvr.py (one service per camera)
     |-- ffmpeg libx264 -> HDD: 10-minute .ts segments -> nightly merge -> daily/YYYY-MM-DD.mkv
     |-- OpenCV MOG2 motion detection -> boxes on the live view, events.jsonl, snapshots
     `-- http://<pi-ip>:<port>/   live view for phones and PCs

 MaixDuino (optional) <-- GET /small.jpg (320x240) from the Pi --> YOLO labels
```

## Features

| Feature | How it works |
|---|---|
| Wi-Fi setup without editing code | Open captive portal `ESP32CAM-Setup`; pick your network from a scan list |
| One firmware for every board | Each board names itself `esp32cam-<mac>` from its MAC address; no fixed IPs |
| Pi finds cameras automatically | `cam_discover.py` scans the LAN every 2 min, makes a recorder service per camera |
| Camera finds the Pi | The Pi calls the camera's `/pair` and repeats it ([docs](docs/pi.md)); the camera then redirects browsers to the Pi page |
| Pi is the only stream client | Camera stream accepts the paired Pi only; port 80 redirects everyone else |
| 24-hour video files | 10-minute segments merged without re-encoding at 00:30 |
| Motion detection with boxes | OpenCV MOG2 on a downscaled frame; boxes only on the live view, recording stays clean |
| Safe on a small SD card | Recorder refuses to write if the HDD is not mounted |

Tested on: ESP32-CAM (AI-Thinker pinout, OV2640), Arduino-ESP32 3.3.12, Raspberry Pi 4 (4 GB, Debian 13),
a ZFS-formatted 2 TB HDD, MaixPy v0.6.3 on a MaixDuino. Resolution 1280x1024 (SXGA) at about 8 fps.

## Repository layout

| Path | What it is |
|---|---|
| `firmware/esp32cam_stream/esp32cam_stream.ino` | ESP32-CAM sketch (captive portal, stream, `/info`, `/snap`, `/pair`) |
| `pi/cam_nvr.py` | Recorder, motion detection, live view server (one process per camera) |
| `pi/cam_discover.py` | Finds new cameras and creates their service |
| `pi/merge_all.sh`, `pi/merge_daily.sh`, `pi/install_cleanup.sh` | Nightly 24 h merge and retention, and its repair ([docs](docs/pi.md#nightly-clean-up)) |
| `pi/*.service`, `pi/*.timer`, `pi/esp32cam-nvr.env`, `pi/install.sh` | systemd units, base config, installer |
| `maixduino/wifi_setup.py` | MaixDuino Wi-Fi setup (LCD plus serial prompts, saves and auto-connects) |
| `maixduino/det_test.py` | Detection benchmark: fetch from the Pi, decode, run YOLO, print timings |
| `docs/` | [Settings for flashing each board](docs/board-settings.md), architecture, firmware, Pi, MaixDuino, troubleshooting |
| `CLAUDE.md` | Context file for AI coding agents (Claude Code, Hermes) |

## Quick start

### 1. Flash a camera
**Settings for every board, the newest versions, and what to do when an upload fails: [docs/board-settings.md](docs/board-settings.md).**
New cameras get the starter (`firmware/camera_starter`) once by USB, and the Pi installs the rest over Wi-Fi: [docs/new-cameras.md](docs/new-cameras.md).
The steps below are for the older sketch `esp32cam_stream`, without the Pi's setup page.

1. Arduino IDE, install **esp32 by Espressif** (3.x). Board: **AI Thinker ESP32-CAM** (or *ESP32 Wrover Module*), PSRAM enabled.
2. Open `firmware/esp32cam_stream/esp32cam_stream.ino`. No secrets are in the file.
3. Boards without USB: connect an FTDI adapter (3.3 V, TX to U0R, RX to U0T, GND, 5 V) and short **IO0 to GND** while uploading.
   Remove the jumper afterwards and press reset.
4. Boards with a USB bridge and a BOOT button (for example the ESP32-S CAM-CH340 style): hold BOOT, tap RST, keep holding about 2 s, upload.
   If the Arduino menu has no *Upload Speed*, use **ESP32 Wrover Module** at 115200.

### 2. Connect it to Wi-Fi
1. Power the board. It opens the **open** network `ESP32CAM-Setup`. Join it with a phone.
2. The setup page opens by itself (or go to `http://192.168.4.1`). Pick your 2.4 GHz network, type the password, save.
3. The board tests the password, shows the IP it received, and reboots onto your Wi-Fi.
4. Serial Monitor (115200): send `f` to forget Wi-Fi and pairing.

Security note: the setup network is open on purpose (convenience). Only provision cameras at home, and
note that the Wi-Fi password travels over that open network during setup.

### 3. Install the Pi side
```
scp -r pi <user>@<pi-ip>:~/esp32cam-nvr-pi
ssh <user>@<pi-ip>
cd ~/esp32cam-nvr-pi && sudo ./install.sh
sudo nano /etc/esp32cam-nvr.env     # STORAGE_DIR and REQUIRE_MOUNT = your HDD
```
Within about two minutes `cam_discover.py` finds the camera, writes `/etc/esp32cam-nvr.d/<id>.env`
and starts `esp32cam-nvr@<id>.service`. Check:
```
systemctl list-units 'esp32cam-nvr@*'
curl -s localhost:<port>/health        # expect "recording": true
```
The first camera gets port 8082, the next 8083, and so on (set `STREAM_PORT` in the camera's env file to change it).

### 4. Watch and fetch footage
- Live view: `http://<pi-ip>:<port>/` (also `/snapshot.jpg`, `/health`, `/small.jpg?w=320&h=240&q=60`)
- Typing the **camera's** IP in a browser redirects to that page once it is paired.
- Footage: `<STORAGE_DIR>/<camera-id>/segments/*.ts` today, `daily/YYYY-MM-DD.mkv` for past days.

## Configuration
All settings are environment variables in `/etc/esp32cam-nvr.env` (shared) and
`/etc/esp32cam-nvr.d/<id>.env` (per camera, overrides). See [docs/pi.md](docs/pi.md) for every key.

## MaixDuino: what it can and cannot do (measured)
Benchmark, 20 frames, MaixPy 0.6.3, 320x240 input: **1.84 fps**. Fetch 120-400 ms, JPEG decode about 288 ms,
YOLOv2 inference **26 ms**. The AI accelerator is fast; getting frames into it is the bottleneck, because
MaixPy can only decode JPEG from a file path and the internal flash is slow and wears out.
Zero detections were seen in that run, but the scene was not controlled, so accuracy is **not** verified.
Details and recommended design: [docs/maixduino.md](docs/maixduino.md).

## Known limitations
- ESP32-CAM 1280x1024 is the practical maximum; it is not HD video and gets warm. Use a heatsink and a 5 V / 2 A supply.
- Single-client stream: while the Pi is connected, other connections to port 81 hang rather than redirect.
- No encryption or login on the camera. Keep everything on the LAN; do not port-forward.
- `install.sh` was assembled from a hand-deployed setup. The services were verified on the author's Pi, but
  the installer script itself has not been run end to end on a clean machine yet.
- Wi-Fi 2.4 GHz only.

## License
MIT, see [LICENSE](LICENSE).
