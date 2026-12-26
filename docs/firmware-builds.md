# Firmware made for each board

When a new board is set up with "Made for this board" (the first choice in the wizard), the Pi takes what the starter detected (chip, flash, PSRAM) and the wiring that delivered a picture, and gets a firmware for exactly that:

1. **Already on the Pi**: a second board of the same kind uses the same file.
2. **From GitHub**: a file `<board type>_<version>.bin` in any folder of the main branch, of the branches in `FIRMWARE_BRANCHES`, or among the files of a release of `FIRMWARE_REPO`. The newest version wins; one that is older than the source on the Pi is ignored. Only public repositories, no sign-in.
3. **Built on the Pi** from the source that was installed with the web app (`/opt/esp32cam-nvr/source`).

Whatever way it came, the file stays under "Camera firmware" on the page until somebody deletes it there.

The board type names the hardware: `esp32s3-16m-o8-7f005e` is an ESP32-S3 with 16 MB flash and 8 MB octal PSRAM; the last part stands for the 16 camera pins. On the ESP32 one build fits every flash and PSRAM size, so it is only `esp32-cam-<pins>`. The camera module is not part of it: every firmware supports all modules and detects the module at each start, so it can be changed later. Name, rotation and picture settings are not built in either; the camera stores them.

The firmware on the board accepts later updates only for its own board type. When the source on the Pi gets a newer version, "Camera firmware" offers it for these cameras too, and builds it when asked.

## Finished files on GitHub
`firmware/finished/` holds finished builds. To add one, copy the .bin from the Pi (`/var/lib/esp32cam-nvr/firmware/<id>.bin`; `files.json` there lists board type and version) and name it `<board type>_<version>.bin`. Files with other names are not found.

## The builder
- Tools: `pi/install_builder.sh`, once, as user pi. Everything is in `/storage/esp-build` on the hard disk (about 4 GB, plus 0.3 GB per kind of S3 board). Delete that folder and the Pi can't build any more; everything else keeps working.
- `esp32cam-build.path` starts `esp32cam-build.service` when the web app writes a request. The service gets only the processor time that the recorders leave over, and would be the first to end if the memory got short. It goes on when the web app restarts.
- One build at a time. Boards that differ only in the wiring share a build folder, so later builds are much shorter.
- Log of the last build of each kind: `/storage/esp-build/work/*/build.log`. Service: `journalctl -u esp32cam-build`.
- Versions are fixed in `install_builder.sh`: Arduino core 3.3.12 for the ESP32, ESP-IDF v6.0 for the S3, and the commits of Espressif's camera, JPEG and detection code. Change them together with the firmware.

## In the firmware
`build_config.h`, written for each build, sets `BUILD_BOARD` (board type), `BUILD_WIRING` (the only wiring it uses) and on the S3 `BUILD_DETECT` (person detection). Without that file the sources build the ready-made versions, as before.

Tests: `python3 pi/test_fw_build.py` (GitHub, compiler and camera are pretended).
