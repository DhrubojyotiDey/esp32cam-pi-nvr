/* Firmware updates over Wi-Fi for the MaixDuino's ESP32 (maixlink), from the paired Pi only.
 *
 * This is a C port of firmware/common/wireless_update.h (the shared C++ version of the ESP32 cameras),
 * with the same HTTP interface, key handling and signature, so the Pi's fw_update.py treats this board
 * like any other camera. Hashes use mbedtls instead of PSA because maixlink builds with ESP-IDF 5.2.
 *
 * HTTP on port 80:
 *   GET  /update      state and a one-time number
 *   POST /update/key  body = 64 hex digits. Accepted only while the board has no key.
 *   POST /update      body = the .bin file. Headers X-Update-Board, X-Update-Sha256, X-Update-Mac
 *
 * The new version goes into the unused app slot and starts on trial. It is kept once ota_cfg.healthy()
 * is true (pictures reach the Pi and the K210 runs the camera program this firmware carries) and the
 * Pi has asked for /update again. After a crash, a power cut or OTA_TRIAL_MS without that, the
 * bootloader goes back to the old version (CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE).
 */
#pragma once
#include <stdbool.h>
#include "esp_http_server.h"

#define OTA_TRIAL_MS (5 * 60 * 1000)
/* Put this in the firmware once. The Pi reads it from the .bin file to know the board type and version. */
#define OTA_FILE_TAG(board, version) "ESPCAM-FIRMWARE|" board "|" version "|END"

typedef struct {
    const char *board;              /* board type: only files for the same type are accepted */
    const char *version;
    const char *id;                 /* camera id, e.g. maixduino-gc0328 */
    bool (*from_pi)(httpd_req_t *); /* is the caller the paired Pi? */
    void (*stop_camera)(void);      /* stop forwarding frames, leave the Wi-Fi link to the file */
    bool (*healthy)(void);          /* true once the new version does its job */
} ota_cfg_t;

void ota_begin(const ota_cfg_t *cfg);      /* once at the start, after NVS is ready */
void ota_poll(void);                       /* about once a second: ends the trial of a new version */
void ota_register(httpd_handle_t server);  /* adds the 3 handlers */
bool ota_busy(void);                       /* an update is being received */
bool ota_on_trial(void);
const char *ota_last(void);                /* none, trial, ok, rolled_back */
