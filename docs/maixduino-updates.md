# MaixDuino updates over Wi-Fi

From `maixlink-2`. Two parts can be updated over Wi-Fi. The other two stay USB-only.

| Part | Over Wi-Fi | Falls back by itself |
|---|---|---|
| ESP32 Wi-Fi chip (`maixlink` firmware) | yes, same as the ESP32 cameras ([wireless-updates.md](wireless-updates.md)) | yes: two slots, 5-minute trial |
| K210 camera program (`maixcam.py`, `maixlink.py`) | yes, carried inside the ESP32 firmware | yes: the old files are kept, and come back after 2 failed starts |
| K210 firmware (MaixPy) | no: the K210 can't keep a second copy, so a power cut would leave a board that only USB can fix | no |
| Detection model (0x500000) | no, not needed so far | no |
| `boot.py`, `appupdate.py`, `/flash/wifi.cfg` | never | |

## How it works
- The Pi sends a new `maixlink` firmware to the ESP32 exactly as it does for the cameras: `GET /update`, `POST /update` with the board name `maixduino`, signed with the camera's key, accepted only from the Pi (`hub.host` in the ESP32's settings).
- The firmware runs on trial for 5 minutes. It is kept when the link to the K210 is up, a picture reached the Pi in the last 10 s, and the K210 reports that it runs the camera program carried in this firmware. Otherwise the ESP32 goes back to the old firmware.
- The camera program travels in the firmware (`k210_app.bin`, made at build time by `tools/make_k210_bundle.py`). So one update changes both chips, and a fallback of the ESP32 also brings back the matching K210 program.
- The SPI link only carries data from the K210, because two-way transfers froze both chips (12-20). So the ESP32 sends the program on its serial line (UART0 TX, which the K210 reads on IO6), and the K210 asks for each 1 KB block, and reports what it runs, over SPI.
- The K210 (`appupdate.py`) checks every block (CRC-32) and every file (SHA-256) before it changes anything. It writes `name.new` files, keeps the old ones as `name.bak`, and records each step in `/flash/app_state.json`. A power cut at any point leaves either the old or the new program, never a mix.
- The new program is on trial until the ESP32 reports frames forwarded. After 2 starts without that, or 10 minutes, the K210 restores the `.bak` files and refuses that version.
- `/flash/app_manual` (empty file) switches the K210 side off.
- `GET http://<maixduino>/info` shows the firmware, the slot (`app0`/`app1`), the last reset reason, and what the K210 reports.

## Once, by USB
The first `maixlink-2` needs USB, because it changes the ESP32's flash layout and adds `appupdate.py` and a new `boot.py` to the K210. Wi-Fi settings and the restart diary are kept (the settings area stays where it was).
1. Back up the ESP32 without its settings area (0x9000-0xF000 holds the Wi-Fi password, and the flash doesn't touch it):
   `esptool --chip esp32 -p <ESP32 port> read_flash 0 0x9000 esp32_before_0000.bin` and `esptool ... read_flash 0xF000 0x3F1000 esp32_before_F000.bin`. Copy the K210's `/flash` files except `wifi.cfg`.
2. Hold the K210 in reset, then write the four files in `maixduino/esp32-maixlink/release/maixlink-2/` (checksums in `SHA256SUMS`):
   `esptool --chip esp32 -p <ESP32 port> -b 115200 write_flash --flash_mode dio --flash_size 4MB 0x1000 bootloader.bin 0x8000 partition-table.bin 0x10000 ota_data_initial.bin 0x20000 esp32_maixlink.bin`
3. Put `boot.py`, `appupdate.py`, `maixcam.py` and `maixlink.py` from `maixduino/` on the K210's `/flash`.
4. Press RESET. On its first start the K210 may take the same program once more from the ESP32 (about a minute); that is expected.

Way back: `esptool ... write_flash 0 esp32_before_0000.bin 0xF000 esp32_before_F000.bin` (the settings area stays as it is), and put the old `/flash` files back.

## Building
`idf.py build` with ESP-IDF 5.2.1 (as used for the cloud build: `IDF_COMPONENT_MANAGER=0 idf.py -DEXTRA_COMPONENT_DIRS=$PWD/src build`), or `pio run -e maixlink`. Raise `FW_VERSION` in `src/main.c` with every change. Tests: `python3 maixduino/test_appupdate.py`, `python3 pi/test_hub_address.py` (K210 side against a simulated ESP32) and `python3 pi/test_fw_update.py`.

## First wireless update, 2026-12-27
maixlink-3 reached the board and started on trial (22:45 IST). Then the K210 restarted while taking the camera program (no "installed" line; probably its 8 s watchdog during the file writes). Its restart pulses the ESP32's EN, and the bootloader counted that as a failed trial and went back to maixlink-2, as designed.
Fixed in maixlink-4: the ESP32 keeps its trial across up to 8 starts (its own record in NVS), so a K210 restart is no longer a failure. `appupdate.py` now feeds the watchdog while writing files and logs the download progress. Because `appupdate.py` changes only by USB, copy it to the board once before the next wireless update.

## maixlink-5: the board obeys the Pi (2027-01-02)

ESP32 part only, so it goes out over Wi-Fi like maixlink-4. The camera program inside is unchanged (aa861cf4), so the K210 installs nothing. File: `firmware/finished/maixduino_maixlink-5.bin` (on main and on the web app branch only once the board has power again, because the Pi offers what is there), sha256 in `maixduino/esp32-maixlink/release/maixlink-5/SHA256SUMS`.

| What | How |
|---|---|
| Restart | `POST /restart` from the paired Pi: `{"ok":true}`, restarts 1.5 s later. 409 while an update arrives or is on trial. `GET /update` says `"can_restart":true`. |
| Pairing | `GET /pair?port=N`: the caller and port N (the hub's port, 8080) become the hub, saved to NVS only when they change and used at once. Always accepted from the present hub; from another address only after 60 s without the hub, else 409 `{"ok":false,"error":"paired with another Pi","wait_s":N}`. The camera id stays. `/info` says `"pair":"you"` or `"other"`. The serial `HUB` command still works. |
| Check-in | `POST http://<hub>:8092/api/v2/checkin` every 10 s with id, fw, up_s, rssi, channel, why, did. An answer `{"do":{"n":7,"cmd":"reconnect"|"restart"}}` is carried out once per n (n is kept in NVS). 403/404: asks again every 60 s. |
| On its own | 30 s without the hub while Wi-Fi is up: joins the Wi-Fi again (then every 2.5 min). 5 min: restarts, then after 10, 20, 40 and 60 min, never giving up. Not during an update or its trial. |
| Wi-Fi networks | Up to 5, with `GET/POST /wifi` as on the other cameras (`firmware/common/wifi_networks.h`, through `wn_glue.cpp`). The network set by provision.py or the serial `WIFI` command is in the list. The K210's `/flash/wifi.cfg` is not used: in maixlink mode only the ESP32 joins Wi-Fi. |

"why" is the reason for the last start: power, asked, no pi, no wifi, new wifi, crash, watchdog, brownout, software. A restart by the K210 (EN pulse) shows as power.

Tested so far: it builds (ESP-IDF 5.2.1) and starts in QEMU up to the Wi-Fi radio, as maixlink-4 did. QEMU has no Wi-Fi, so the new parts are NOT tested yet; the first test is on the board. If it cannot reach the Pi, its trial goes back to maixlink-4 by itself within 5 minutes.
