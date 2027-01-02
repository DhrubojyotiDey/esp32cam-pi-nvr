# Settings for flashing each board

What to set for a USB upload, board by board, and which version is the newest. Last checked: 2026-12-27.

| Board | Tool | Goes on by USB | Later updates |
|---|---|---|---|
| [Generic ESP32-CAM](#generic-esp32-cam) | Arduino IDE | `firmware/camera_starter` | over Wi-Fi from the Pi page |
| [ESP32-S3 camera](#esp32-s3-camera) | Arduino IDE | `firmware/camera_starter` | over Wi-Fi from the Pi page |
| [MaixDuino](#maixduino) | `kflash`, `esptool` | MaixPy and `maixlink` | USB; from `maixlink-2` also Wi-Fi for the ESP32 and the camera program ([maixduino-updates.md](maixduino-updates.md)) |

The two camera boards use the same folder. The **starter** goes on once by USB; the Pi then installs the camera firmware ("Add camera assets", see [new-cameras.md](new-cameras.md)). You need USB again only to start a board from scratch.

**Uploading the starter by USB erases the camera's Wi-Fi, its pairing with the Pi and its settings.** Uploading the sketch `esp32cam_motion` by USB does the same. Updates over Wi-Fi keep them. So does flashing the S3 camera firmware directly with ESP-IDF, see [wireless-updates.md](wireless-updates.md).

## Newest versions

| Board | Camera firmware | Installed by |
|---|---|---|
| Generic ESP32-CAM | `motion-15`; `motion-16` is built and offered once `s3-2.7` has passed on the S3 (never offer `motion-14`) | Pi page: Page settings > Camera firmware |
| ESP32-S3 camera | `s3-2.7` | Pi page: Page settings > Camera firmware |
| MaixDuino | K210: `maixpy_fastjpeg_v11` by USB; ESP32: `maixlink-4` (on the board since 2026-12-27; never offer maixlink-3; never offer `maixlink-5` again: it restarts in a loop, 2027-01-02) | Pi page, see [maixduino-updates.md](maixduino-updates.md); the rest by USB, see [below](#maixduino) |
| Both cameras, first upload by USB | the starter; its number is `FW_VERSION` in [starter.h](../firmware/camera_starter/starter.h) | Arduino IDE |

A camera that already runs its camera firmware does not need a newer starter: the starter is only used until the setup is finished. To see what a camera runs, open `http://<camera address>/info` and look at `fw`, or see Camera firmware on the Pi page.

## Before the first upload
1. Arduino IDE > Boards Manager: install **esp32 by Espressif Systems**, version 3.3.x (3.3.12 is the one used here).
2. Open `camera_starter.ino` with all the other files of its folder next to it. If you copy the files to a folder with another name, give the `.ino` file the name of that folder.
3. Set the values below under **Tools** and leave everything else as it is. With the wrong kind of board, partition scheme, flash size or PSRAM the upload stops, and a red line says what to choose. It can't compare the choice with the chip on your board: an allowed value that is wrong for your S3 (for example 16MB on an N8R8) is uploaded anyway, see [If an upload fails](#if-an-upload-fails).

## Generic ESP32-CAM
AI-Thinker layout, ESP32 with 4 MB flash and PSRAM. On 2026-12-26 our board got the starter by USB, and the Pi then installed `motion-8` over Wi-Fi. It runs `motion-10` since 2026-12-27, installed over Wi-Fi.

The frame rate depends on the camera module: above 800x600 an OV2640 takes at most 12.5 pictures/s, an OV3660 25. Over Wi-Fi 8 to 12 of them reached the Pi at 1024x768.

| Tools menu | Value |
|---|---|
| Board | **ESP32 Wrover Module** |
| Upload Speed | **115200** (the default is 921600; on our board an upload already failed at 460800) |
| Partition Scheme | **Minimal SPIFFS (1.9MB APP with OTA/128KB SPIFFS)** |
| Flash Mode | QIO (default) |
| Flash Frequency | 80MHz (default) |
| Erase All Flash Before Sketch Upload | Disabled (default) |
| Flash Size, PSRAM | not shown for this board; both are right by themselves |

"AI Thinker ESP32-CAM" is the same chip, but its menu has no Upload Speed.

Connecting:
- **On its USB base (ESP32-CAM-MB):** click Upload. If it stays at "Connecting...", hold IO0 on the base, press RST on the camera board, let go of IO0, and upload again.
- **With a USB serial adapter:** 5V to 5V, GND to GND, TX to U0R, RX to U0T, and IO0 to GND. The signals must be 3.3 V. Press RST, upload, then remove the IO0 wire and press RST.
- Use a good 5 V 2 A supply and a short cable. This board restarts when its voltage drops.

## ESP32-S3 camera
The usual kind is N16R8: 16 MB flash, 8 MB PSRAM. It is printed on the chip's metal cover or in the shop's description. On 2026-12-27 our board got the starter by USB, and the Pi then recognised it as `esp32s3-16m-o8-7f005e` (16 MB flash, 8 MB PSRAM) and installed `s3-1.6` over Wi-Fi. Its stream reached the Pi at 25 fps.

| Tools menu | Value |
|---|---|
| Board | **ESP32S3 Dev Module** |
| Flash Size | **16MB (128Mb)** |
| PSRAM | **OPI PSRAM** |
| Partition Scheme | **Minimal SPIFFS (1.9MB APP with OTA/128KB SPIFFS)** |
| Upload Speed | 921600 (default); 115200 if the upload breaks off |
| USB CDC On Boot | Disabled (default) |
| USB Mode | Hardware CDC and JTAG (default) |
| Upload Mode | UART0 / Hardware CDC (default) |
| Flash Mode | QIO 80MHz (default) |
| CPU Frequency | 240MHz (WiFi) (default) |
| Erase All Flash Before Sketch Upload | Disabled. Enabled wipes everything, for example before the first upload over other firmware. Set it back afterwards |

Other S3 boards, only tested in the emulator or not at all:

| Printed on the chip | Flash Size | PSRAM |
|---|---|---|
| N8R8 | 8MB (64Mb) | OPI PSRAM |
| N16R2 | 16MB (128Mb) | QSPI PSRAM |
| N8R2 | 8MB (64Mb) | QSPI PSRAM |

"Minimal SPIFFS" is right here too, although the S3's own firmware is larger: at its first start the starter enlarges the two firmware areas. Keep the board powered until the Wi-Fi `ESP32CAM-Setup` appears.

Connecting: with two USB sockets, use the one marked UART or COM. Click Upload. If it does not connect, hold BOOT, press RESET, let go of BOOT, choose the port again and upload. Press RESET afterwards.

## MaixDuino
**Never put the starter on this board.** It also has an ESP32, but only as the Wi-Fi chip for its main processor (K210). Neither chip is flashed from the Arduino IDE. The board shows up as two serial ports; the first is the K210, the second the ESP32.

| Chip | Port | Tool | Settings |
|---|---|---|---|
| K210 (camera, detection) | first | `kflash` | board `maixduino`, 1500000 baud, address 0 |
| ESP32 (Wi-Fi) | second | PlatformIO | project `maixduino/esp32-maixlink`, environment `maixlink`: platform `espressif32@6.6.0`, board `esp32dev`, 4 MB flash |

- **K210:** `python kflash.py -p COM15 -b 1500000 -B maixduino maixpy_fastjpeg_v11.bin`. Write at address 0 only (the default): the detection model is at 0x500000 and must stay. To go back, use the same command with the stock `maixpy_v0.6.3_2_gd8901fd22_minimum.bin`. How it is built: [maixpy-fastjpeg/README.md](../firmware/maixpy-fastjpeg/README.md).
- **ESP32:** the exact upload command used on our board was not written down, so check it before relying on this page. Wi-Fi is typed in with `provision.py` in the project folder, and is not in any file. To go back: write the full 4 MB backup of the stock firmware at address 0, while the K210 is held in reset.
- The program itself is `boot.py`, `maixcam.py` and `maixlink.py` from `maixduino/`, in the board's `/flash` folder. All three are needed: without `maixlink.py` the board restarts again and again. From `maixlink-2` also `appupdate.py`; the first `maixlink-2` goes in by USB as described in [maixduino-updates.md](maixduino-updates.md).
- Programs that open the ports must keep DTR and RTS off, or the board is held in reset. If the board stays silent after plugging it in, press RESET.

## If an upload fails

| What you see | What to do |
|---|---|
| Stops after "Changing baud rate" | Upload Speed 115200 |
| Stays at "Connecting..." | Hold IO0 (ESP32-CAM) or BOOT (S3) while pressing RESET, then upload again |
| "WRONG SETTING" in red | Choose what the line says |
| No `ESP32CAM-Setup` within a minute | Press RESET. On an S3 also check that Flash Size is not larger than the chip's |
| The page says there is no extra memory | S3: wrong PSRAM kind, see the tables above |
