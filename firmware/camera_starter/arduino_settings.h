// Stops the upload with a clear message when the Arduino IDE's settings don't fit, because a board with wrong settings
// can't take the camera firmware later. Know what you are doing? Put  #define ANY_SETTINGS  above the #include in the
// .ino file.
#pragma once
#include "sdkconfig.h"

#if !defined(CONFIG_IDF_TARGET_ESP32) && !defined(CONFIG_IDF_TARGET_ESP32S3)
#error Wrong setting. Tools > Board: choose "ESP32 Wrover Module" for an ESP32-CAM, or "ESP32S3 Dev Module" for an ESP32-S3 camera board.
#endif

#if defined(ARDUINO_FQBN) && !defined(ANY_SETTINGS)
constexpr bool setting_has(const char* all, const char* want) {
  for (; *all; all++) {
    int i = 0;
    while (want[i] && all[i] == want[i]) i++;
    if (!want[i]) return true;
  }
  return false;
}
static_assert(setting_has(ARDUINO_FQBN, "PartitionScheme=min_spiffs"),
              "WRONG SETTING. Tools > Partition Scheme: choose \"Minimal SPIFFS (1.9MB APP with OTA/128KB SPIFFS)\"");
#if CONFIG_IDF_TARGET_ESP32S3
static_assert(setting_has(ARDUINO_FQBN, "FlashSize=16M") || setting_has(ARDUINO_FQBN, "FlashSize=8M"),
              "WRONG SETTING. Tools > Flash Size: choose \"16MB (128Mb)\", or \"8MB (64Mb)\" when the chip's name has N8, like N8R8");
static_assert(setting_has(ARDUINO_FQBN, "PSRAM=opi") || setting_has(ARDUINO_FQBN, "PSRAM=enabled"),
              "WRONG SETTING. Tools > PSRAM: choose \"OPI PSRAM\", or \"QSPI PSRAM\" when the chip's name has R2, like N16R2");
#elif !defined(BOARD_HAS_PSRAM)
static_assert(false, "WRONG SETTING. Tools > PSRAM: choose \"Enabled\". Without that menu, Tools > Board: \"ESP32 Wrover Module\"");
#endif
#endif
