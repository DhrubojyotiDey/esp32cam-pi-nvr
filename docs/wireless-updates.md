# Firmware updates over Wi-Fi

Covers the ESP32-CAM (`firmware/esp32cam_motion`, from `motion-7`) and the ESP32-S3 camera (`firmware/s3-ov3660-bench`, from `s3-1.2`).
New boards are easier with the starter, see [new-cameras.md](new-cameras.md).
The MaixDuino's Wi-Fi chip and camera program update the same way from `maixlink-2`, see [maixduino-updates.md](maixduino-updates.md). Its K210 firmware stays USB-only.

## Once per camera, by USB
The first version with update support has to go in by USB, because it also changes the flash layout or the bootloader.
- **ESP32-CAM:** upload the sketch from the Arduino IDE with `wireless_update.h` and `partitions.csv` in the same folder. Partition scheme "Minimal SPIFFS (1.9MB APP with OTA)". Afterwards set up Wi-Fi again, as after every USB upload.
- **ESP32-S3:** delete `sdkconfig`, then `idf.py build flash` (this writes the bootloader too). Wi-Fi and settings are kept.

## Every time after that
1. Raise `FW_VERSION` in the source.
2. Arduino IDE: Sketch > Export Compiled Binary, take `esp32cam_motion.ino.bin` (not `merged`, `bootloader` or `partitions`). ESP-IDF: `build/s3_ov3660_bench.bin`.
3. Upload it on the Pi's Firmware page and choose one camera, or all cameras of that type.

The page tells about a newer version in the notifications (the bell), with an "Update firmware" button. The Pi then pauses that camera's recording, which also stops its video and leaves the Wi-Fi link to the file, sends the file, starts the recorder again, and calls the update done once the picture is back. The recorder ends a pause by itself after 2 minutes (`POST /hold`, only from the Pi itself).

New versions come with the web app, from "Add a .bin file", or from GitHub: every 6 hours (`FIRMWARE_SEARCH_EVERY`) the Pi looks for finished files newer than what it has, for boards that were set up on the page. It only fetches them; somebody has to press the button.

## Versions of each camera
A camera's Details show the version it runs and "Check for updates". That button asks the camera for its version and then looks on GitHub at once, also for boards that were not set up on the page and for a version whose file somebody deleted here.

Only a version newer than the camera's own is offered, there and in the notifications. The number in the name decides (`motion-10` is newer than `motion-9`), not the date of the file, so raise `FW_VERSION` with every change. The same version from another build and older versions are only in the list of stored versions, from where they can still be installed on purpose.

`/var/lib/esp32cam-nvr/firmware/` is the place for all of it:
- the `.bin` files with their list `files.json`
- `versions.json`: per camera the version it runs, since when, and its last 30 changes; per board type the last successful look on GitHub. When the file does not exist yet, it is filled from `camera-setup.log`.

Cameras are updated one after the other. The first failure stops the rest. The camera is offline for roughly a minute and keeps its Wi-Fi, pairing and settings.

Each update is logged in `/var/lib/esp32cam-nvr/camera-setup.log`, see new-cameras.md, "When it fails".

## What protects the cameras
- The new version goes into the unused half of the flash and starts on trial. It is kept once the camera delivers pictures and the Pi has reached it again. After a crash, a power cut or 5 minutes without that, the old version returns.
- The Pi gives each camera a random key at first contact. The camera installs only files signed with it (HMAC-SHA256 with a one-time number, board type, size and checksum).
- There is no password (owner's decision, 2026-12-26). Whoever is in the home network can add, delete and install firmware on the page. Pages of other web sites can't.
- Limits: the key travels unencrypted inside the home network. Whoever reaches an unpaired camera first after a USB upload could set its key; the page then says the camera accepts updates from another Pi.
- The keys are in `/var/lib/esp32cam-nvr/firmware/keys.json`. If the Pi's card is lost, a USB upload resets the key on the ESP32-CAM. The S3 keeps its key through a USB upload, so back this file up.

## Page API (`pi/fw_update.py`)
`start()` once, then `handle(method, path, headers, rfile) -> (status, content type, body)`. Errors are `{"ok": false, "error": "text to show"}`.

| Request | Body | Notes |
|---|---|---|
| `GET /api/v1/firmware` | | `cameras`, `files` (newest first), `job` |
| `POST .../check` | `{}` | asks all cameras now, returns the same as GET |
| `POST .../check` | `{"camera": id}` | asks this camera and GitHub, can take half a minute. Returns the same as GET plus `github` (false = GitHub did not answer). Errors: 404 unknown, 503 offline, 409 while an update runs, 400 when it can't be updated over Wi-Fi |
| `POST .../files` | the .bin, raw | `Content-Type: application/octet-stream` |
| `POST .../files/delete` | `{"file": id}` | |
| `POST .../update` | `{"file": id, "cameras": ["id"] or "all"}` | answers 202. "all" = the cameras this file is offered to |

- camera: `id, name, online, version, board, build, last, can_update, note, update, since, history, checked, stored`
  - `update` = `{file, version, newer}` or null. It is always newer than the camera's version, so `newer` is always true
  - `version` and `board` are the last known ones while the camera is offline; `since` = when it got this version, or null
  - `history` = `[{version, at, how, text}]`, newest first. `how`: `update`, `setup`, `failed`, or `seen` (it already ran this version when the Pi noticed, for example after a USB upload)
  - `checked` = last successful look on GitHub for this board type, or null
  - `stored` = `[{file, version, added, running}]`, all files on the Pi for this board type, highest version first
- file: `id, board, version, build, size, chip, sha256, added, made_for` (`made_for` = the hardware, empty for ready-made files). Files stay until somebody deletes them.
- `update.file` can be `build:<board>`: the camera runs firmware made for it and the Pi can build a newer version. `POST .../update` takes it like a file id.
- job: `state` running/done/failed, `file`, `started`, `finished`, `cameras: {id: {state, text, percent}}` with state waiting/searching/building/pausing/sending/restarting/checking/resuming/done/failed/skipped

## Tests
- `python3 pi/test_fw_update.py`: the Pi side against simulated cameras.
- `firmware/test_wireless_update/run_test.py`: the real camera code and the real Pi module on an emulated ESP32, with pairing and restart on request.
- `firmware/test_restart_log`: why and when a board restarted, over 41 starts of an emulated ESP32.
- After changing anything in `firmware/common/`: `tools/sync_wireless_update.sh`.
