# Adding a new camera

One small **starter** goes onto a new board once by USB. Everything after that happens over Wi-Fi from the Pi page.

1. Upload the starter for the board's chip by USB (see below). This erases everything the board remembered.
2. On a phone, join the Wi-Fi `ESP32CAM-Setup` and choose your Wi-Fi. The page then shows the board's address on your router.
3. Until the Pi takes over, the live picture is at that address, for everybody in the home network.
4. On the Pi page: "Add camera assets". It shows what the board found out about itself. Everything can be changed; then "Update firmware".
5. The board installs the camera firmware, keeps its Wi-Fi, and shows up as a camera.

If the camera firmware gets no picture or can't reach the Pi, the starter comes back by itself and you can choose again.

## Which boards
| Chip | Starter | Camera firmware needs |
|---|---|---|
| ESP32 | `firmware/starter_esp32` | 4 MB flash, PSRAM |
| ESP32-S3 | `firmware/starter_esp32s3` | 16 MB flash, 8 MB octal PSRAM (N16R8) |

A board can report its chip, flash, PSRAM and camera module, but not how the camera is wired. The starter tries the wirings in `camera_module.h` until one delivers a picture. Only two have run on a real board: "AI-Thinker ESP32-CAM" and "ESP32-S3 camera board". Smaller S3 boards are recognised, but there is no camera firmware for them yet; the page says why.

## Upload from the Arduino IDE
Keep all files of the starter folder together.
- **ESP32:** board "AI Thinker ESP32-CAM" or "ESP32 Wrover Module", partition scheme "Minimal SPIFFS (1.9MB APP with OTA/128KB SPIFFS)".
- **ESP32-S3:** board "ESP32S3 Dev Module", flash size 16MB, PSRAM "OPI PSRAM", partition scheme "16M Flash (3MB APP/9.9MB FATFS)".

## What protects the board
- On the open setup network the board only takes the Wi-Fi details; it accepts no firmware and no pairing there.
- The first Pi that installs something becomes the board's Pi. From then on only that Pi can change it.
- Installing needs the firmware password. Firmware is offered only if chip, flash and PSRAM fit. A wiring is accepted only after it has delivered a picture.
- Before a Pi has paired, anybody in the home network could do so. Set new boards up right away.

## Page API (`pi/setup_camera.py`)
`handle()` works like the one in `fw_update.py`. Errors are `{"ok": false, "error": "text to show"}`.

| Request | Body | Notes |
|---|---|---|
| `GET /api/v1/setup` | | `password_set`, `job` (as in wireless-updates.md), `boards` |
| `POST /api/v1/setup/scan` | `{}` | looks for boards with the starter, also ones the Pi already knows. Same answer as GET |
| `POST /api/v1/setup/{id}/test` | `{"wiring": n}` | takes a picture with this wiring, returns the board |
| `GET /api/v1/setup/{id}/snap.jpg` | | a fresh picture |
| `POST /api/v1/setup/{id}/install` | `{"wiring", "firmware", "name", "settings"}` | needs `X-Firmware-Password`, answers 202 |

- board: `id, address, known, starter, facts [{label, value}], camera {ok, sensor, makes_jpeg, problem, picture}, wiring {value, choices [{value, label, tried}]}, firmware {value, choices}, ready, problem`
- After a successful install, and only then, each function in `fw_update.ON_SETUP` is called with `(id, {"name", "settings"})`.
- `.bin` files in `/opt/esp32cam-nvr/firmware/` are offered without uploading them first.

## Tests
- `python3 pi/test_setup_camera.py`: the Pi side with pretend boards.
- `firmware/test_starter/run_test.py`: the real starter and the real Pi modules on an emulated ESP32, from the first scan to the installed camera firmware. The emulator has no Wi-Fi and no camera, so those need a real board.
- The starter's setup page is `firmware/common/setup_page.h`. After changing anything in `firmware/common`: `tools/sync_wireless_update.sh`.
