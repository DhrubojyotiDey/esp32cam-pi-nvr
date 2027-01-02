# Raspberry Pi side

## Requirements
Debian/Raspberry Pi OS 64-bit, `ffmpeg`, `python3-opencv`, `python3-numpy` (installed by `install.sh`), a mounted data disk.
Recording 1280x1024 at 8 fps with libx264 veryfast uses about 90% of one Pi 4 core. Two or three cameras will saturate the CPU.
Options: `X264_PRESET=ultrafast`, `ENCODER=h264_v4l2m2m` (hardware encoder, bitrate `HW_BITRATE`), or lower `RECORD_FPS`.

## Services
| Unit | Role |
|---|---|
| `esp32cam-nvr@<id>.service` | Recorder and live view for one camera; reads `/etc/esp32cam-nvr.d/<id>.env` |
| `esp32cam-discover.timer` / `.service` | Discovery every 2 minutes |
| `esp32cam-discover.path` | The same at once, when a camera was allowed on the page (`discover-now` beside `webapp.json`) |
| `esp32cam-merge.timer` / `.service` | 00:30 daily merge and retention |

## Settings (env file keys)
| Key | Default | Meaning |
|---|---|---|
| `CAM_ID`, `CAM_URL` | auto | Written by discovery. Use a URL with an IP to pin a camera |
| `CAM_SCAN` | 1 | `0`: this recorder does not search the network itself; it still follows the camera to an address the web app has found |
| `STORAGE_DIR`, `REQUIRE_MOUNT` | `/mnt/hdd/cam`, `/mnt/hdd` | Output folder, and mount that must exist (empty disables) |
| `RECORD_FPS`, `SEGMENT_SECONDS` | 8, 600 | Recording rate and segment length |
| `ENCODER`, `X264_PRESET`, `X264_CRF`, `HW_BITRATE` | libx264, veryfast, 27, 2M | Encoder settings |
| `CV_THREADS` | 1 | OpenCV threads per recorder; more threads cost more processor time in total |
| `TIMESTAMP` | 1 | Burn a timestamp into the recording |
| `STREAM_PORT`, `STREAM_FPS`, `STREAM_QUALITY` | 8081, 8, 70 | Live view |
| `STREAM_USER`, `STREAM_PASS` | empty | Optional login for the live view |
| `MOTION_FPS` | 8 | Pictures per second searched for motion, so the frame rate of the video does not depend on it |
| `PERSON_CHECK` | 0 | 1 = while something moves, the Pi's own detector looks for a person and raises the alert ([person_check.py](../pi/person_check.py)). For cameras whose own detection is missing or weak: what the camera itself finds then only makes the Pi look at once, it raises no alert of its own. It runs at low priority: up to twice a second where the picture is usually still, every 3 s where something moves all the time |
| `PERSON_CONF` | 0.45 | How sure the Pi's detector must be for that |
| `DETECT_WIDTH`, `MOTION_SENS`, `MOTION_MIN_AREA_PCT`, `MOTION_HOLD`, `SNAPSHOT_EVERY` | 320, 32, 0.15, 3, 30 | Motion detection |
| `WATCHDOG_SECONDS` | 90 | Restart a stalled stream |
| `RETENTION_DAYS`, `SNAPSHOT_RETENTION_DAYS`, `MIN_FREE_GB` | 60, 30, 50 | Clean-up, see below |

Discovery (`cam_discover.py`) variables: `STORAGE_ROOT`, `RUN_USER`, `FIRST_PORT` (8082), `INFO_PORT` (80), `DRY_RUN=1` to print without writing.

## Nightly clean-up
`esp32cam-merge.timer` runs `merge_all.sh` at 00:30. For each camera it joins yesterday's segments into `daily/<day>.mkv` and
**deletes those segments**, then deletes daily files, unmerged segments and `segments/bad` older than `RETENTION_DAYS`,
snapshots older than `SNAPSHOT_RETENTION_DAYS`, and the oldest daily files while less than `MIN_FREE_GB` is free.
A day with more than one picture size (the camera was turned) stays in segments.

- What it would do, changing nothing: `/opt/esp32cam-nvr/merge_all.sh --list`.
- It fails with `status=217/USER` when the unit was copied by hand and still contains `__USER__`. `sudo pi/install_cleanup.sh`
  repairs it so that it only lists; `sudo pi/install_cleanup.sh --delete` lets it delete.
- On the owner's Pi it has never run (it fails that way) and is left like that: the owner decides on deletion (2026-12-27).

## Live-view endpoints
`/` page, `/stream` annotated MJPEG, `/snapshot.jpg`, `/health` JSON, `/small.jpg?w=320&h=240&q=60` clean resized frame.

## Troubleshooting
- `recording: false` in `/health`: `journalctl -u esp32cam-nvr@<id> -n 50`.
- "Failed to resolve hostname": mDNS flakiness; the recorder falls back to scanning for the camera ID.
- Port refused after adding cameras: ports are assigned in order; check the `STREAM_PORT` in the camera's env file.
- Nothing recorded and no error: `REQUIRE_MOUNT` points at an unmounted disk (by design).
- Only edit a camera env file by hand if you also restart its unit; discovery never overwrites an existing file.

## Camera web app (port 8092)

`http://<pi-ip>:8092/` is the phone and desktop page. It runs beside the hub and does not replace it.

- `pi/webapp.py` serves `pi/web/` and keeps one set of wanted settings per camera in `/var/lib/esp32cam-nvr/webapp.json`. A setting goes to the board when the board's `GET /settings` lists it, and to the recorder's `POST /view` otherwise. It is sent again when a camera returns after a restart or upload.
- `pi/wifi_networks.py` reads the signal strength and changes the Wi-Fi of a camera, see [wifi-networks.md](wifi-networks.md). `pi/camera_address.py` remembers where each camera was found; the recorders use it too, so a camera with a new address keeps recording.
- `pi/outages.py` tells in the notifications (the bell) when a camera has sent no pictures for 2 minutes, and when it is back: one entry per outage, none while its firmware is updated. The entries are in `outages.json` beside `webapp.json`.
- The notifications are in four groups: new cameras, firmware, camera status and people. Each has a cross, and on a touch screen it can be swiped away; the last ones can be brought back. `pi/notices.py` remembers on the Pi (`dismissed.json`) what was dismissed, so it is gone on every device. Nothing else is deleted by that. A running update can't be dismissed. A camera that waits for "Allow" comes back the next day.
- `pi/reach.py` is behind "Restart connection" and "Restart camera", on an offline camera's card and picture and under Details. Restart connection goes step by step until there are pictures again: find the camera, have the recorder open the stream again (`POST /reconnect`, only from the Pi), have the camera join the Wi-Fi again, restart it. Restart camera sends `POST /restart` to the board; it works with firmware that says `can_restart` in `GET /update`. `pi/checkin.py` takes the cameras' reports and gives them their orders. See [check-in.md](check-in.md). A camera without power can't be reached by any button.
- A camera may get another address from the router. The page's own search writes the new one to `/var/lib/esp32cam-nvr/address/<id>`, and the recorder follows it, also with `CAM_SCAN=0`. Until 30 December 2026 it didn't: the S3 camera ran at a new address for a day and nothing was recorded.
- Pairing: a camera takes its settings, updates and restarts only from the Pi it is paired with (the ESP32-CAM its stream too), and knows that Pi by address.
  - The recorder calls the camera's `/pair` before each opening of the stream, every 10 minutes while it runs, every 30 seconds after a failure, and when a setting is refused with 403; the setting is then sent once more. Details on the page shows the state: paired, paired with another device, no answer, or firmware that can't be paired again (S3 before s3-2.5).
  - `pi/cam_discover.py` also notes the address of cameras it knows, so a recorder finds its camera within two minutes after the router has moved it. A device that is there but didn't answer within a second gets a second try of 5 seconds, for cameras with a weak signal.
  - A camera that was set up on the page is allowed at once. "Allow" starts the search immediately. A camera refused by mistake can be allowed under "Add camera assets".
- "Recording" on the page means that the file really grows: `cam_nvr.py` looks every 5 seconds how far ffmpeg has got, and after 45 seconds without a new byte the camera counts as not recording. After 2 minutes the bell says that recordings are not being saved, once for all cameras. The live view goes on without the disk. On 27 December 2026 the disk dropped off the USB, and the page went on saying "Rec".
- Only the recordings disk goes on the Pi's USB ports. On 27 December 2026 the disk dropped off 11 minutes after a camera board was plugged in beside it; the port's power is the likely cause.
- `pi/view.py` does the Pi's share: mirror, rotate, colour, sharpness and night. Recordings, motion and detection boxes all use the changed picture.
- Install or update: `sudo ./install_webapp.sh`. It makes a backup, checks that the cameras come back and undoes itself if they don't.
- A day with more than one picture size (a camera was turned) is not merged into one daily file.
