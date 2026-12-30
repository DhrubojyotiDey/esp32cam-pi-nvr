// Updating the firmware over Wi-Fi, from the Pi only. Shared by all our ESP32 cameras.
//
// The master copy is firmware/common/wireless_update.h. The Arduino IDE needs a copy inside each sketch folder:
// run tools/sync_wireless_update.sh after changing it.
//
// HOW IT STAYS SAFE
//   * The flash holds two copies of the firmware. An update goes to the copy that is not running.
//   * Key: the first time the Pi talks to the board it gives it a random key. After that the board installs only
//     files signed with that key (HMAC-SHA256 over a one-time number, the board type, the size and the file's SHA-256).
//   * The new version starts on trial. It is kept only when the camera delivers pictures AND the Pi has reached
//     this update service again. If it crashes, or that does not happen in time, the old version comes back.
//
// HTTP, on the board's control port:
//   GET  /update      state and a one-time number. "failed" = why the last update failed, also if an older version ran since
//   POST /update/key  body = 64 hex digits. Accepted only while the board has no key.
//   POST /update      body = the .bin file. Headers X-Update-Board, X-Update-Sha256, X-Update-Mac
//   POST /restart     restarts the board after 1.5 s. Only in firmware that sets "restart" below; GET /update then says
//                     can_restart. Touches neither the camera nor the stream, so it works while they hang.
//
// Needs a partition table with two app areas and a bootloader with rollback (CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE).
#pragma once
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_app_desc.h"
#include "esp_http_server.h"
#include "esp_ota_ops.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "nvs.h"
#include "psa/crypto.h"

#ifndef WU_TRIAL_MS
#define WU_TRIAL_MS (5 * 60 * 1000)     // a new version must prove itself within this time
#endif
#define WU_STR2(x) #x
#define WU_STR(x) WU_STR2(x)
// Put this in the firmware once. The Pi reads it from the .bin file to know which board the file is for.
#define WU_FILE_TAG(board, version) "ESPCAM-FIRMWARE|" board "|" version "|END"

struct WirelessUpdate {
  const char* board;                    // board type: only files for the same type are accepted
  const char* version;
  const char* id;                       // this camera, e.g. esp32cam-643200
  bool (*from_pi)(httpd_req_t*);        // is the caller the paired Pi?
  void (*stop_camera)(void);            // stop everything that uses the camera, the flash or much memory
  bool (*healthy)(void);                // true once the camera delivers pictures
  bool any_board = false;                       // only for the starter: takes files for every board type with the same chip
  void (*restart)(const char* why) = nullptr;   // restarts the board and remembers why; see POST /restart
  void (*trouble)(char* out, size_t n) = nullptr;       // why the Pi can't reach this board, "" = not known. For a trial that fails
};

static WirelessUpdate wu_cfg;
static char  wu_nonce[33];              // one-time number, empty = none handed out
static bool  wu_trial = false;          // running a new version that is not confirmed yet
static volatile bool wu_pi_seen = false, wu_busy = false, wu_restarting = false;
static char  wu_last[16] = "none";      // result of the last update: none, trial, ok, rolled_back
static char  wu_previous[32] = "";      // version that ran before the last update
static char  wu_failed[96] = "";        // why the last failed update failed

// ---- small helpers ----
static void wu_hex(const uint8_t* in, size_t n, char* out) {
  for (size_t i = 0; i < n; i++) snprintf(out + 2 * i, 3, "%02x", in[i]);
}
static bool wu_unhex(const char* in, uint8_t* out, size_t n) {
  if (strlen(in) != 2 * n) return false;
  for (size_t i = 0; i < 2 * n; i++) {
    const char c = in[i];
    const int v = c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10 : c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1;
    if (v < 0) return false;
    out[i / 2] = i & 1 ? out[i / 2] | v : v << 4;
  }
  return true;
}
static bool wu_equal(const uint8_t* a, const uint8_t* b, size_t n) {      // takes the same time for any difference
  uint8_t d = 0;
  for (size_t i = 0; i < n; i++) d |= a[i] ^ b[i];
  return d == 0;
}
static bool wu_sha(const uint8_t* a, size_t an, const uint8_t* b, size_t bn, uint8_t out[32]) {
  psa_hash_operation_t op = PSA_HASH_OPERATION_INIT;
  size_t len = 0;
  const bool ok = psa_hash_setup(&op, PSA_ALG_SHA_256) == PSA_SUCCESS && psa_hash_update(&op, a, an) == PSA_SUCCESS &&
                  psa_hash_update(&op, b, bn) == PSA_SUCCESS && psa_hash_finish(&op, out, 32, &len) == PSA_SUCCESS;
  if (!ok) psa_hash_abort(&op);
  return ok;
}
static bool wu_hmac(const uint8_t key[32], const char* text, uint8_t out[32]) {
  uint8_t pad[64], inner[32];
  for (int i = 0; i < 64; i++) pad[i] = (i < 32 ? key[i] : 0) ^ 0x36;
  if (!wu_sha(pad, 64, (const uint8_t*)text, strlen(text), inner)) return false;
  for (int i = 0; i < 64; i++) pad[i] ^= 0x36 ^ 0x5c;
  return wu_sha(pad, 64, inner, 32, out);
}

// ---- saved in NVS, namespace "update" ----
static bool wu_load_key(uint8_t key[32]) {
  nvs_handle_t h; size_t n = 32;
  if (nvs_open("update", NVS_READONLY, &h) != ESP_OK) return false;
  const bool ok = nvs_get_blob(h, "key", key, &n) == ESP_OK && n == 32;
  nvs_close(h);
  return ok;
}
static bool wu_save_key(const uint8_t key[32]) {
  nvs_handle_t h;
  if (nvs_open("update", NVS_READWRITE, &h) != ESP_OK) return false;
  const bool ok = nvs_set_blob(h, "key", key, 32) == ESP_OK && nvs_commit(h) == ESP_OK;
  nvs_close(h);
  return ok;
}
static void wu_save_result(const char* slot, const char* last, const char* previous) {
  nvs_handle_t h;
  if (nvs_open("update", NVS_READWRITE, &h) != ESP_OK) return;
  if (slot) nvs_set_str(h, "slot", slot); else nvs_erase_key(h, "slot");
  nvs_set_str(h, "last", last);
  if (previous) nvs_set_str(h, "previous", previous);
  nvs_commit(h);
  nvs_close(h);
}

static void wu_save_failed(const char* text) {        // NULL = a new attempt begins
  nvs_handle_t h;
  strlcpy(wu_failed, text ? text : "", sizeof(wu_failed));
  if (nvs_open("update", NVS_READWRITE, &h) != ESP_OK) return;
  if (text) nvs_set_str(h, "failed", wu_failed); else nvs_erase_key(h, "failed");
  nvs_commit(h);
  nvs_close(h);
}

// ---- called by the firmware ----
// Once at the start, after NVS is ready.
static void wu_begin(const WirelessUpdate& cfg) {
  wu_cfg = cfg;
  psa_crypto_init();
  const esp_partition_t* run = esp_ota_get_running_partition();
  esp_ota_img_states_t st;
  wu_trial = esp_ota_get_state_partition(run, &st) == ESP_OK && st == ESP_OTA_IMG_PENDING_VERIFY;
  char slot[17] = ""; size_t n = sizeof(slot);
  nvs_handle_t h;
  if (nvs_open("update", NVS_READONLY, &h) == ESP_OK) {
    if (nvs_get_str(h, "slot", slot, &n) != ESP_OK) slot[0] = 0;
    n = sizeof(wu_last);     if (nvs_get_str(h, "last", wu_last, &n) != ESP_OK) strlcpy(wu_last, "none", sizeof(wu_last));
    n = sizeof(wu_previous); if (nvs_get_str(h, "previous", wu_previous, &n) != ESP_OK) wu_previous[0] = 0;
    n = sizeof(wu_failed);   if (nvs_get_str(h, "failed", wu_failed, &n) != ESP_OK) wu_failed[0] = 0;
    nvs_close(h);
  }
  if (slot[0] && !wu_trial) {                          // an update was waiting for its result
    strlcpy(wu_last, strcmp(slot, run->label) ? "rolled_back" : "ok", sizeof(wu_last));
    wu_save_result(NULL, wu_last, NULL);
    if (!strcmp(wu_last, "rolled_back") && !wu_failed[0]) {       // the new version could not say why
      char text[64];
      snprintf(text, sizeof(text), "restarted during the trial, reset reason %d", (int)esp_reset_reason());
      wu_save_failed(text);
    }
  }
  printf("firmware %s for %s, running from %s%s, last update: %s\n", cfg.version, cfg.board, run->label,
         wu_trial ? " (on trial)" : "", wu_last);
}

// About once a second while running normally. Ends the trial of a new version.
static void wu_poll() {
  if (!wu_trial || wu_busy) return;
  if (wu_pi_seen && wu_cfg.healthy()) {
    if (esp_ota_mark_app_valid_cancel_rollback() != ESP_OK) return;
    wu_trial = false;
    strlcpy(wu_last, "ok", sizeof(wu_last));
    wu_save_result(NULL, "ok", NULL);
    printf("update: version %s works, keeping it\n", wu_cfg.version);
  } else if (esp_timer_get_time() / 1000 > WU_TRIAL_MS) {
    char why[64] = "", text[96];
    if (wu_pi_seen) strcpy(why, "no pictures");
    else if (wu_cfg.trouble) wu_cfg.trouble(why, sizeof(why));
    snprintf(text, sizeof(text), "%s: %s", wu_cfg.version, why[0] ? why : "the Pi did not reach this board");
    printf("update: %s, going back to the old version\n", text);
    wu_save_failed(text);
    esp_ota_mark_app_invalid_rollback_and_reboot();     // returns only when there is nothing to go back to
    wu_trial = false;
  }
}

// ---- HTTP ----
static esp_err_t wu_reply(httpd_req_t* req, const char* status, const char* error) {
  char j[160];
  if (error) snprintf(j, sizeof(j), "{\"ok\":false,\"error\":\"%s\"}", error); else strcpy(j, "{\"ok\":true}");
  httpd_resp_set_status(req, status);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Connection", "close");
  return httpd_resp_send(req, j, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t wu_state_handler(httpd_req_t* req) {
  if (!wu_cfg.from_pi(req)) return wu_reply(req, "403 Forbidden", "only the paired Pi may do this");
  wu_pi_seen = true;
  uint8_t r[16], key[32];
  esp_fill_random(r, sizeof(r));
  wu_hex(r, sizeof(r), wu_nonce);
  const esp_partition_t* next = esp_ota_get_next_update_partition(NULL);
  if (next == esp_ota_get_running_partition()) next = NULL;
  char j[640], build[17], failed[112] = "";
  if (wu_failed[0]) snprintf(failed, sizeof(failed), ",\"failed\":\"%s\"", wu_failed);
  wu_hex(esp_app_get_description()->app_elf_sha256, 8, build);     // tells two builds of the same version apart
  snprintf(j, sizeof(j),
           "{\"id\":\"%s\",\"board\":\"%s\",\"version\":\"%s\",\"build\":\"%s\",\"max_size\":%u,\"has_key\":%s,\"trial\":%s,\"last\":\"%s\","
           "\"previous\":\"%s\",\"uptime_s\":%u%s%s,\"nonce\":\"%s\"}",
           wu_cfg.id, wu_cfg.board, wu_cfg.version, build, next ? (unsigned)next->size : 0u, wu_load_key(key) ? "true" : "false",
           wu_trial ? "true" : "false", wu_trial ? "trial" : wu_last, wu_previous,
           (unsigned)(esp_timer_get_time() / 1000000), wu_cfg.restart ? ",\"can_restart\":true" : "", failed, wu_nonce);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, j, HTTPD_RESP_USE_STRLEN);
}

// Receives exactly n bytes. Gives up after 30 s without any data.
static bool wu_recv(httpd_req_t* req, char* buf, size_t n) {
  size_t got = 0; int64_t last = esp_timer_get_time();
  while (got < n) {
    const int k = httpd_req_recv(req, buf + got, n - got);
    if (k > 0) { got += k; last = esp_timer_get_time(); }
    else if (k != HTTPD_SOCK_ERR_TIMEOUT || esp_timer_get_time() - last > 30000000) return false;
  }
  return true;
}

static esp_err_t wu_key_handler(httpd_req_t* req) {
  if (!wu_cfg.from_pi(req)) return wu_reply(req, "403 Forbidden", "only the paired Pi may do this");
  uint8_t key[32]; char hex[65] = "";
  if (wu_load_key(key)) return wu_reply(req, "409 Conflict", "this board already has a key");
  if (req->content_len != 64 || !wu_recv(req, hex, 64) || !wu_unhex(hex, key, 32)) return wu_reply(req, "400 Bad Request", "bad key");
  if (!wu_save_key(key)) return wu_reply(req, "500 Internal Server Error", "could not save the key");
  printf("update: key received from the Pi\n");
  return wu_reply(req, "200 OK", NULL);
}

static void wu_restart_cb(void* why) {
  if (wu_cfg.restart) wu_cfg.restart((const char*)why);
  esp_restart();
}
static void wu_restart_soon(const char* why) {        // leaves time for the answer to reach the Pi
  wu_restarting = true;
  esp_timer_handle_t t; esp_timer_create_args_t a = {};
  a.callback = wu_restart_cb; a.arg = (void*)why; a.name = "wu_restart";
  if (esp_timer_create(&a, &t) != ESP_OK || esp_timer_start_once(t, 1500000) != ESP_OK) wu_restart_cb((void*)why);
}

static esp_err_t wu_restart_handler(httpd_req_t* req) {
  if (!wu_cfg.from_pi(req)) return wu_reply(req, "403 Forbidden", "only the paired Pi may do this");
  if (wu_busy) return wu_reply(req, "409 Conflict", "an update is running");
  if (wu_trial) return wu_reply(req, "409 Conflict", "the last update is still on trial");      // a restart now would undo it
  const esp_err_t e = wu_reply(req, "200 OK", NULL);
  if (!wu_restarting) wu_restart_soon("asked by the Pi");
  return e;
}

// Returns NULL when the new version is in place, otherwise what went wrong.
static const char* wu_install(httpd_req_t* req, const esp_partition_t* to, const uint8_t want[32]) {
  const size_t CHUNK = 4096;
  char* buf = (char*)malloc(CHUNK);
  if (!buf) return "not enough memory";
  esp_ota_handle_t ota = 0;
  if (esp_ota_begin(to, OTA_WITH_SEQUENTIAL_WRITES, &ota) != ESP_OK) { free(buf); return "could not prepare the flash"; }
  psa_hash_operation_t hash = PSA_HASH_OPERATION_INIT;
  const char* err = psa_hash_setup(&hash, PSA_ALG_SHA_256) == PSA_SUCCESS ? NULL : "checksum failed";
  size_t left = req->content_len;
  while (!err && left) {
    const size_t n = left < CHUNK ? left : CHUNK;
    if (!wu_recv(req, buf, n)) err = "the file did not arrive completely";
    else if (psa_hash_update(&hash, (const uint8_t*)buf, n) != PSA_SUCCESS) err = "checksum failed";
    else if (esp_ota_write(ota, buf, n) != ESP_OK) err = "writing to the flash failed";
    left -= n;
  }
  free(buf);
  uint8_t got[32]; size_t len = 0;
  if (!err && (psa_hash_finish(&hash, got, 32, &len) != PSA_SUCCESS || !wu_equal(got, want, 32))) err = "the file was damaged on the way";
  if (err) { psa_hash_abort(&hash); esp_ota_abort(ota); return err; }
  if (esp_ota_end(ota) != ESP_OK) return "this is not valid firmware for this chip";
  wu_save_failed(NULL);
  // Written first: if the switch then fails, the next start reports it as rolled back, which is true.
  wu_save_result(to->label, "trial", wu_cfg.version);
  if (esp_ota_set_boot_partition(to) != ESP_OK) return "could not switch to the new version";
  return NULL;
}

static esp_err_t wu_update_handler(httpd_req_t* req) {
  if (!wu_cfg.from_pi(req)) return wu_reply(req, "403 Forbidden", "only the paired Pi may do this");
  char nonce[33], board[40] = "", sha_hex[65] = "", mac_hex[65] = "", text[200];
  strlcpy(nonce, wu_nonce, sizeof(nonce));
  wu_nonce[0] = 0;                                    // each number works once, right or wrong
  uint8_t key[32], sha[32], mac[32], right[32];
  if (!nonce[0]) return wu_reply(req, "409 Conflict", "ask for a new one-time number first");
  if (!wu_load_key(key)) return wu_reply(req, "409 Conflict", "this board has no key yet");
  if (httpd_req_get_hdr_value_str(req, "X-Update-Board", board, sizeof(board)) != ESP_OK ||
      httpd_req_get_hdr_value_str(req, "X-Update-Sha256", sha_hex, sizeof(sha_hex)) != ESP_OK || !wu_unhex(sha_hex, sha, 32) ||
      httpd_req_get_hdr_value_str(req, "X-Update-Mac", mac_hex, sizeof(mac_hex)) != ESP_OK || !wu_unhex(mac_hex, mac, 32))
    return wu_reply(req, "400 Bad Request", "missing or bad headers");
  snprintf(text, sizeof(text), "%s|%s|%u|%s", nonce, board, (unsigned)req->content_len, sha_hex);
  if (!wu_hmac(key, text, right) || !wu_equal(mac, right, 32)) return wu_reply(req, "403 Forbidden", "wrong key");
  if (!wu_cfg.any_board && strcmp(board, wu_cfg.board)) return wu_reply(req, "409 Conflict", "this file is for another board");
  if (wu_trial) return wu_reply(req, "409 Conflict", "the last update is still on trial");
  if (wu_restarting) return wu_reply(req, "409 Conflict", "the camera is restarting");
  const esp_partition_t* to = esp_ota_get_next_update_partition(NULL);
  if (!to || to == esp_ota_get_running_partition()) return wu_reply(req, "409 Conflict", "no second firmware area: flash once by USB");
  if (req->content_len < 1024 || req->content_len > to->size) return wu_reply(req, "413 Content Too Large", "the file does not fit");

  printf("update: receiving %u bytes\n", (unsigned)req->content_len);
  wu_busy = true;
  wu_cfg.stop_camera();
  const char* err = wu_install(req, to, sha);
  printf("update: %s, restarting\n", err ? err : "installed");
  const esp_err_t e = wu_reply(req, err ? "500 Internal Server Error" : "200 OK", err);
  wu_restart_soon(err ? "update failed" : "update");    // also after a failure: the camera was stopped
  return err ? ESP_FAIL : e;
}

// Register before any wildcard address. Uses 4 handlers.
static void wu_register(httpd_handle_t server) {
  static const httpd_uri_t uris[] = {
    {"/update",     HTTP_GET,  wu_state_handler,  NULL},
    {"/update",     HTTP_POST, wu_update_handler, NULL},
    {"/update/key", HTTP_POST, wu_key_handler,    NULL}};
  for (const httpd_uri_t& u : uris) httpd_register_uri_handler(server, &u);
  static const httpd_uri_t restart = {"/restart", HTTP_POST, wu_restart_handler, NULL};
  if (wu_cfg.restart) httpd_register_uri_handler(server, &restart);
}
