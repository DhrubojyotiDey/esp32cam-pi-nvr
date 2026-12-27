// CAMERA STARTER: the same files for every ESP32 and ESP32-S3 camera board.
//
// Upload it once by USB. It finds the camera, asks for your Wi-Fi, and the Pi then installs the right camera firmware
// over Wi-Fi ("Add camera assets" on the Pi page). Everything the board remembered before is erased.
//
// 1. Arduino IDE, "esp32 by Espressif Systems" 3.3.x. Set these under Tools and leave the rest as it is:
//
//      Your board                          Board                 Partition Scheme     Flash Size        PSRAM
//      ESP32-CAM and other ESP32 cameras   ESP32 Wrover Module   Minimal SPIFFS (*)   (not shown)       (not shown)
//      ESP32-S3 cameras (N16R8)            ESP32S3 Dev Module    Minimal SPIFFS (*)   16MB (128Mb)      OPI PSRAM
//
//      (*) "Minimal SPIFFS (1.9MB APP with OTA/128KB SPIFFS)"
//      Most ESP32-S3 camera boards are N16R8. It is printed on the chip's metal cover or in the shop's description.
//      Other kinds: N8... has Flash Size 8MB (64Mb), and ...R2 has PSRAM "QSPI PSRAM". So N8R2 needs both.
//      A wrong setting stops with a red line that says what to choose. If an upload breaks off, set
//      Upload Speed to 115200.
//
// 2. Plug the board in, choose its port under Tools > Port, and click Upload:
//      ESP32-CAM on its USB base (ESP32-CAM-MB)   Just upload. If it stays at "Connecting...", hold IO0 on the base,
//                                                 press RST on the camera board, let go of IO0, and upload again.
//      ESP32-CAM with a USB serial adapter        Adapter 5V to 5V, GND to GND, TX to U0R, RX to U0T, and IO0 to GND.
//                                                 The adapter's signals must be 3.3 V. Press RST, upload, then
//                                                 remove the IO0 wire and press RST.
//      ESP32-S3 boards                            Just upload. If it does not connect, hold BOOT, press RESET, let go
//                                                 of BOOT, choose the port again and upload. Press RESET afterwards.
//
// 3. On your phone, join the Wi-Fi "ESP32CAM-Setup" and follow the page.
//
// Keep all files of this folder together. How it works: starter.h
#include "starter.h"
