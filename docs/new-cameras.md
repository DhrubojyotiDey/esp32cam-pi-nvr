# Adding a new camera

One small **starter** goes onto a new board once by USB. Everything after that happens over Wi-Fi from the Pi page.

1. Upload the starter for the board's chip by USB (see below). This erases everything the board remembered.
2. On a phone, join the Wi-Fi `ESP32CAM-Setup` and choose your Wi-Fi. The page then shows the board's address on your router. "Finish setup" copies it, checks that the camera is still on the router, and closes the setup network; the phone then closes the window by itself.
3. Until the Pi takes over, the live picture is at that address, for everybody in the home network.
4. On the Pi page: "Add camera assets". It shows what the board found out about itself. Everything can be changed; then "Update firmware".
5. The board installs the camera firmware, keeps its Wi-Fi, and shows up as a camera.

If the camera firmware gets no picture or can't reach the Pi, the starter comes back by itself and you can choose again.

## Upload from the Arduino IDE
The same folder, `firmware/camera_starter`, is for every board. Keep all its files together. Set these under Tools and leave the rest as it is:

| Your board | Board | Partition Scheme | Flash Size | PSRAM |
|---|---|---|---|---|
| ESP32-CAM and other ESP32 cameras | ESP32 Wrover Module | Minimal SPIFFS (1.9MB APP with OTA/128KB SPIFFS) | not shown | not shown |
| ESP32-S3 cameras (N16R8) | ESP32S3 Dev Module | Minimal SPIFFS (1.9MB APP with OTA/128KB SPIFFS) | 16MB (128Mb) | OPI PSRAM |

With a wrong setting the upload stops, and a red line says what to choose. How to connect each board is at the top of `camera_starter.ino`.

If the Wi-Fi `ESP32CAM-Setup` does not appear within a minute after the upload: press RESET. On an S3 with less than 16 MB flash the starter does not start with these settings.

## Which boards
The camera firmware needs an ESP32 with 4 MB flash and PSRAM, or an ESP32-S3 with 16 MB flash and 8 MB octal PSRAM (N16R8). There is none for smaller S3 boards yet.

A board can report its chip, flash, PSRAM and camera module, but not how the camera is wired. The starter tries the wirings in `camera_module.h` until one delivers a picture. Only two have run on a real board: "AI-Thinker ESP32-CAM" and "ESP32-S3 camera board".

The S3 camera firmware is too big for "Minimal SPIFFS". At its first start on an S3 the starter therefore enlarges the two firmware areas to 6.25 MB each and restarts. If the power fails in that instant, upload it again.

## What protects the board
- On the open setup network the board only takes the Wi-Fi details; it accepts no firmware and no pairing there.
- The first Pi that installs something becomes the board's Pi. From then on only that Pi can change it.
- Setting up a new board needs no password. Adding a firmware file and updating a camera that is already set up do.
- Firmware is offered only if chip, flash and PSRAM fit. A wiring is accepted only after it has delivered a picture.
- Before a Pi has paired, anybody in the home network could do so. Set new boards up right away.

## Page API (`pi/setup_camera.py`)
`handle()` works like the one in `fw_update.py`. Errors are `{"ok": false, "error": "text to show"}`.

| Request | Body | Notes |
|---|---|---|
| `GET /api/v1/setup` | | `password_set`, `job` (as in wireless-updates.md), `boards` |
| `POST /api/v1/setup/scan` | `{}` | looks for boards with the starter, also ones the Pi already knows. Same answer as GET |
| `POST /api/v1/setup/{id}/test` | `{"wiring": n}` | takes a picture with this wiring, returns the board |
| `GET /api/v1/setup/{id}/snap.jpg` | | a fresh picture |
| `POST /api/v1/setup/{id}/install` | `{"wiring", "firmware", "name", "settings"}` | answers 202 |

- board: `id, address, known, starter, facts [{label, value}], camera {ok, sensor, makes_jpeg, problem, picture}, wiring {value, choices [{value, label, tried}]}, firmware {value, choices}, ready, problem`
- After a successful install, and only then, each function in `fw_update.ON_SETUP` is called with `(id, {"name", "settings"})`.
- `.bin` files in `/opt/esp32cam-nvr/firmware/` are offered without uploading them first. The web app brings one for each supported board (`pi/firmware/`), so the wizard only has to pick the one that fits. When a camera firmware changes, put the new .bin there.

## Tests
- `python3 pi/test_setup_camera.py`: the Pi side with pretend boards.
- `firmware/test_starter/run_test.py`: the real starter and the real Pi modules on an emulated ESP32, from the first scan to the installed camera firmware. The emulator has no Wi-Fi and no camera, so those need a real board.
- `firmware/test_starter/test_portal_page.js` and `test_finish_page.js`: the setup page in a browser, with a pretend board.
- After changing anything in `firmware/common` or the Wi-Fi code of the ESP32-CAM sketch: `tools/sync_wireless_update.sh`.
