# Surveillance project: ESP32-CAM + Pi 4 NVR + MaixDuino (handover, 2026-12-11)

Owner: Dhrubojyoti Dey (Kolkata). This file is agent context for Claude Code / Hermes. Human docs: README.md and docs/.

## Working rules (non-negotiable)
- Evidence over summaries. Never report "working" without a real file, image or log excerpt (curl output, `/snap` JPEG, `systemctl status`, health JSON). One test image or one run is not a success rate.
- Hermes has a record of fabricated "success" reports. If you are Hermes: attach evidence to every claim. If you are Claude Code: verify Hermes's claims yourself before building on them.
- Flag anything that could cost money (paid API calls, extra usage).
- Never put Wi-Fi or other credentials in files, logs or chat. Wi-Fi is typed by the owner. The MaixDuino stores its own in `/flash/wifi.cfg` (not backed up anywhere).
- Do not stop or kill processes you did not start.

## Architecture
```
ESP32-CAM(s) --MJPEG :81--> Pi 4 (cam_nvr.py) --> HDD /storage/cam/<id>/ (24h video)
                              |--> annotated live view  http://<pi>:<STREAM_PORT>/
MaixDuino (K210) --fetches /small.jpg--> runs YOLO --> (planned) posts labels to Pi
```
- The Pi is the only client of each camera and the only host of live view. Camera port 80 redirects browsers to the Pi page.
- Cameras self-name from the MAC: `esp32cam-xxxxxx`. No fixed IPs. Pairing is automatic: the Pi calls the camera's `/pair`.

## Pi 4 (pi@<pi-ip>, Debian 13, 4 GB, key login)
- Code: `/opt/esp32cam-nvr/` (`cam_nvr.py`, `cam_discover.py`, `merge_all.sh`, `merge_daily.sh`)
- Base config `/etc/esp32cam-nvr.env`; per camera `/etc/esp32cam-nvr.d/<id>.env`
- Services: `esp32cam-nvr@<id>.service` (template), `esp32cam-discover.timer` (every 2 min, scans /24 for `/info`, creates env files, enables instances), `esp32cam-merge.timer` (00:30, merges segments into a daily MKV). Legacy `esp32cam-nvr.service` is disabled.
- Camera 1: `esp32cam-643200`, STREAM_PORT 8081 (set by hand), storage `/storage/cam/esp32cam-643200`. Camera was at <cam-ip> (DHCP, may change).
- Recording: 1280x1024 @ ~8 fps, libx264 veryfast crf 27, 600 s MPEG-TS segments. MOG2 motion boxes on live view.
- Endpoints on STREAM_PORT: `/` live view, `/snapshot.jpg`, `/health`, `/small.jpg?w=320&h=240&q=60` (clean resized frame for the MaixDuino).
- Footage from before the migration: `/storage/cam/segments`.
- Storage: HDD is ZFS pool `storage` at /storage (1.8 TB, mostly free).

## Known issues / open items
1. **SD card ~77% full** (29 GB, ~6.6 GB free). Big users: `/home/pi/.hermes` 9.5 GB, `/opt/peershop` 0.9 GB (venv 867 MB), `~/.local` ~1 GB. Owner wants the HDD used fully. Moving Hermes needs Hermes stopped first; the owner has NOT yet approved this.
2. **Pi load**: ffmpeg encode uses about 90% of one core; load average 5–7. Adding cameras will hit the CPU limit.
3. Camera firmware: sketch `esp32cam_stream.ino` (Arduino-ESP32 3.3.12, AI-Thinker). The last build (stream restricted to the paired Pi) may not be flashed; verify by checking that `http://<cam>/` returns a 302 to the Pi page.
4. Only one camera is working. The second ESP32-CAM board is dead (no power, owner accepted this). Its camera module is kept. A swap test was proposed to compare the two OV2640 modules (TY-OV2640-V2.0 vs HW-297), not yet answered.
5. Possible later work: Pi event receiver for MaixDuino labels, a hub page listing all cameras, Telegram alerts, optional pairing key.

## MaixDuino (Sipeed K210) status
- Firmware: MaixPy v0.6.3 (reflashed fresh). Console COM15 at 115200 on the owner's Windows PC (USB). COM16 is silent.
- Wi-Fi: `wifi_setup.py` on `/flash` (LCD + serial prompts, saves `/flash/wifi.cfg`, auto-connects at boot). It has no AP mode, so no phone captive portal. IP was <maixduino-ip>.
- `/flash/boot.py` was renamed to `yolo20_demo.py` so the board boots to a REPL. Restorable.
- YOLOv2 20-class VOC model (includes `person`) at flash address 0x500000, input exactly 320x240.
- Constraints found: heap ~0.45 MB; JPEG decode only from a file path; no microSD installed; a 1280x1024 JPEG cannot be decoded (MemoryError), so the Pi serves a 320x240 copy.
- Hard-reset (`machine.reset()`) clears a jammed /flash (unclosed file handles gave ENOENT / SPIFFS -10007). Always `close()` files.
- **Measured test (`det_test.py`, 20 frames):** 1.84 fps. Fetch 120–400 ms, decode ~288 ms, AI 26 ms per frame. Zero detections, but the scene content was unknown, so detection accuracy is NOT verified. Re-run with a person in front of the camera.
- Conclusion so far: routing all video through the MaixDuino is not viable at ~2 fps. Recommended design: MaixDuino sends labels/boxes only, the Pi draws them and keeps full-rate recording. A microSD card may cut the decode time; the owner has not said whether they have one.

## Device access
- ESP32 / MaixDuino flashing is by USB from the owner's Windows PC. Pi-side agents cannot reach them and the boards must not go onto the Pi's USB ports: on 2026-12-27 the recordings disk dropped off there. Exception: wireless updates from the Pi (docs/wireless-updates.md, docs/maixduino-updates.md for the MaixDuino's Wi-Fi chip and camera program from maixlink-2), which the owner asked for.

## Suggested first checks for whoever takes over
1. `systemctl status esp32cam-nvr@esp32cam-643200` and `curl -s localhost:8081/health` (expect `recording: true`).
2. `ls -lh /storage/cam/esp32cam-643200 | tail` (new segments each 10 min).
3. `curl -s http://<cam-ip>/info` (expect JSON with id `esp32cam-643200`).
4. `df -h /` to track SD space.
