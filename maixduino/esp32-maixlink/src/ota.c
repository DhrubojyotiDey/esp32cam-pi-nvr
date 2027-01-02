/* See ota.h. Keep the protocol in step with firmware/common/wireless_update.h and pi/fw_update.py. */
#include "ota.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_app_desc.h"
#include "esp_ota_ops.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "nvs.h"
#include "mbedtls/sha256.h"

static ota_cfg_t cfg;
static char nonce[33];                    /* one-time number, empty = none handed out */
static bool trial;                        /* running a new version that is not confirmed yet */
static volatile bool pi_seen, busy;
static char last[16] = "none";            /* result of the last update */
static char previous[32] = "";            /* version that ran before the last update */

bool ota_busy(void) { return busy; }
bool ota_on_trial(void) { return trial; }
const char *ota_last(void) { return trial ? "trial" : last; }

/* ---- small helpers ---- */
static void hex(const uint8_t *in, size_t n, char *out)
{
    for (size_t i = 0; i < n; i++) snprintf(out + 2 * i, 3, "%02x", in[i]);
}

static bool unhex(const char *in, uint8_t *out, size_t n)
{
    if (strlen(in) != 2 * n) return false;
    for (size_t i = 0; i < 2 * n; i++) {
        const char c = in[i];
        const int v = c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10 : c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1;
        if (v < 0) return false;
        out[i / 2] = (i & 1) ? (out[i / 2] | v) : (uint8_t)(v << 4);
    }
    return true;
}

static bool equal(const uint8_t *a, const uint8_t *b, size_t n)   /* same time for any difference */
{
    uint8_t d = 0;
    for (size_t i = 0; i < n; i++) d |= a[i] ^ b[i];
    return d == 0;
}

static void sha2(const uint8_t *a, size_t an, const uint8_t *b, size_t bn, uint8_t out[32])
{
    mbedtls_sha256_context c;
    mbedtls_sha256_init(&c);
    mbedtls_sha256_starts(&c, 0);
    mbedtls_sha256_update(&c, a, an);
    mbedtls_sha256_update(&c, b, bn);
    mbedtls_sha256_finish(&c, out);
    mbedtls_sha256_free(&c);
}

static void hmac(const uint8_t key[32], const char *text, uint8_t out[32])
{
    uint8_t pad[64], inner[32];
    for (int i = 0; i < 64; i++) pad[i] = (i < 32 ? key[i] : 0) ^ 0x36;
    sha2(pad, 64, (const uint8_t *)text, strlen(text), inner);
    for (int i = 0; i < 64; i++) pad[i] ^= 0x36 ^ 0x5c;
    sha2(pad, 64, inner, 32, out);
}

/* ---- saved in NVS, namespace "update" ---- */
static bool load_key(uint8_t key[32])
{
    nvs_handle_t h; size_t n = 32;
    if (nvs_open("update", NVS_READONLY, &h) != ESP_OK) return false;
    const bool ok = nvs_get_blob(h, "key", key, &n) == ESP_OK && n == 32;
    nvs_close(h);
    return ok;
}

static bool save_key(const uint8_t key[32])
{
    nvs_handle_t h;
    if (nvs_open("update", NVS_READWRITE, &h) != ESP_OK) return false;
    const bool ok = nvs_set_blob(h, "key", key, 32) == ESP_OK && nvs_commit(h) == ESP_OK;
    nvs_close(h);
    return ok;
}

static void save_result(const char *slot, const char *res, const char *prev)
{
    nvs_handle_t h;
    if (nvs_open("update", NVS_READWRITE, &h) != ESP_OK) return;
    if (slot) nvs_set_str(h, "slot", slot); else nvs_erase_key(h, "slot");
    nvs_set_str(h, "last", res);
    if (prev) nvs_set_str(h, "previous", prev);
    nvs_commit(h);
    nvs_close(h);
}

/* The trial's own record: the slot on trial and how often it has started. */
static void trial_set(const char *slot, uint8_t boots)
{
    nvs_handle_t h;
    if (nvs_open("update", NVS_READWRITE, &h) != ESP_OK) return;
    if (slot) { nvs_set_str(h, "tslot", slot); nvs_set_u8(h, "tboots", boots); }
    else { nvs_erase_key(h, "tslot"); nvs_erase_key(h, "tboots"); }
    nvs_commit(h);
    nvs_close(h);
}

static void go_back(const char *why)
{
    const esp_partition_t *other = esp_ota_get_next_update_partition(NULL);
    printf("UPDATE %s, going back to the old version\n", why);
    trial_set(NULL, 0);
    trial = false;
    if (other && esp_ota_set_boot_partition(other) == ESP_OK) {
        vTaskDelay(pdMS_TO_TICKS(200));
        esp_restart();
    }
    printf("UPDATE nothing to go back to, keeping this version\n");
}

/* ---- called by the firmware ---- */
void ota_begin(const ota_cfg_t *c)
{
    cfg = *c;
    const esp_partition_t *run = esp_ota_get_running_partition();
    esp_ota_img_states_t st;
    char slot[17] = "", tslot[17] = ""; size_t n = sizeof slot;
    uint8_t tboots = 0;
    nvs_handle_t h;
    if (nvs_open("update", NVS_READONLY, &h) == ESP_OK) {
        if (nvs_get_str(h, "slot", slot, &n) != ESP_OK) slot[0] = 0;
        n = sizeof last;     if (nvs_get_str(h, "last", last, &n) != ESP_OK) strlcpy(last, "none", sizeof last);
        n = sizeof previous; if (nvs_get_str(h, "previous", previous, &n) != ESP_OK) previous[0] = 0;
        n = sizeof tslot;    if (nvs_get_str(h, "tslot", tslot, &n) != ESP_OK) tslot[0] = 0;
        nvs_get_u8(h, "tboots", &tboots);
        nvs_close(h);
    }
    if (esp_ota_get_state_partition(run, &st) == ESP_OK && st == ESP_OTA_IMG_PENDING_VERIFY) {
        /* First start of a new version. It got this far, so the bootloader need not watch it any more:
         * a restart by the K210 must not count as a failure. The trial goes on in our own record. */
        esp_ota_mark_app_valid_cancel_rollback();
        trial_set(run->label, 1);
        trial = true;
    } else if (tslot[0] && !strcmp(tslot, run->label)) {
        trial = true;
        if (++tboots > OTA_TRIAL_BOOTS) {
            printf("FIRMWARE %s for %s, running from %s, started %u times without proof\n", cfg.version, cfg.board,
                   run->label, tboots - 1);
            go_back("too many starts on trial");
        } else {
            trial_set(run->label, tboots);
        }
    } else if (tslot[0]) {
        trial_set(NULL, 0);
    }
    if (slot[0] && !trial) {                              /* an update was waiting for its result */
        strlcpy(last, strcmp(slot, run->label) ? "rolled_back" : "ok", sizeof last);
        save_result(NULL, last, NULL);
    }
    printf("FIRMWARE %s for %s, running from %s%s, last update: %s\n", cfg.version, cfg.board, run->label,
           trial ? " (on trial)" : "", last);
}

void ota_poll(void)
{
    if (!trial || busy) return;
    if (pi_seen && cfg.healthy()) {
        trial_set(NULL, 0);
        trial = false;
        strlcpy(last, "ok", sizeof last);
        save_result(NULL, "ok", NULL);
        printf("UPDATE version %s works, keeping it\n", cfg.version);
    } else if (esp_timer_get_time() / 1000 > OTA_TRIAL_MS) {
        go_back(pi_seen ? "no pictures or the K210 did not take the camera program" : "the Pi did not reach this board");
    }
}

/* ---- HTTP ---- */
static esp_err_t reply(httpd_req_t *req, const char *status, const char *error)
{
    char j[160];
    if (error) snprintf(j, sizeof j, "{\"ok\":false,\"error\":\"%s\"}", error); else strcpy(j, "{\"ok\":true}");
    httpd_resp_set_status(req, status);
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_hdr(req, "Connection", "close");
    return httpd_resp_send(req, j, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t state_handler(httpd_req_t *req)
{
    if (!cfg.from_pi(req)) return reply(req, "403 Forbidden", "only the paired Pi may do this");
    pi_seen = true;
    uint8_t r[16], key[32];
    esp_fill_random(r, sizeof r);
    hex(r, sizeof r, nonce);
    const esp_partition_t *next = esp_ota_get_next_update_partition(NULL);
    if (next == esp_ota_get_running_partition()) next = NULL;
    char j[480], build[17];
    hex(esp_app_get_description()->app_elf_sha256, 8, build);   /* tells two builds of the same version apart */
    snprintf(j, sizeof j,
             "{\"id\":\"%s\",\"board\":\"%s\",\"version\":\"%s\",\"build\":\"%s\",\"max_size\":%u,\"has_key\":%s,\"trial\":%s,"
             "\"last\":\"%s\",\"previous\":\"%s\",\"uptime_s\":%u,\"can_restart\":true,\"nonce\":\"%s\"}",
             cfg.id, cfg.board, cfg.version, build, next ? (unsigned)next->size : 0u, load_key(key) ? "true" : "false",
             trial ? "true" : "false", trial ? "trial" : last, previous,
             (unsigned)(esp_timer_get_time() / 1000000), nonce);
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, j, HTTPD_RESP_USE_STRLEN);
}

/* Receives exactly n bytes. Gives up after 30 s without any data. */
static bool recv_all(httpd_req_t *req, char *buf, size_t n)
{
    size_t got = 0; int64_t t = esp_timer_get_time();
    while (got < n) {
        const int k = httpd_req_recv(req, buf + got, n - got);
        if (k > 0) { got += k; t = esp_timer_get_time(); }
        else if (k != HTTPD_SOCK_ERR_TIMEOUT || esp_timer_get_time() - t > 30000000) return false;
    }
    return true;
}

static esp_err_t key_handler(httpd_req_t *req)
{
    if (!cfg.from_pi(req)) return reply(req, "403 Forbidden", "only the paired Pi may do this");
    uint8_t key[32]; char h[65] = "";
    if (load_key(key)) return reply(req, "409 Conflict", "this board already has a key");
    if (req->content_len != 64 || !recv_all(req, h, 64) || !unhex(h, key, 32)) return reply(req, "400 Bad Request", "bad key");
    if (!save_key(key)) return reply(req, "500 Internal Server Error", "could not save the key");
    printf("UPDATE key received from the Pi\n");
    return reply(req, "200 OK", NULL);
}

static void restart_cb(void *arg) { esp_restart(); }
static void restart_soon(void)                            /* leaves time for the answer to reach the Pi */
{
    esp_timer_handle_t t;
    esp_timer_create_args_t a = { .callback = restart_cb, .name = "ota_restart" };
    if (esp_timer_create(&a, &t) != ESP_OK || esp_timer_start_once(t, 1500000) != ESP_OK) esp_restart();
}

/* Returns NULL when the new version is in place, otherwise what went wrong. */
static const char *install(httpd_req_t *req, const esp_partition_t *to, const uint8_t want[32])
{
    const size_t CHUNK = 4096;
    char *buf = malloc(CHUNK);
    if (!buf) return "not enough memory";
    esp_ota_handle_t ota = 0;
    if (esp_ota_begin(to, OTA_WITH_SEQUENTIAL_WRITES, &ota) != ESP_OK) { free(buf); return "could not prepare the flash"; }
    mbedtls_sha256_context hash;
    mbedtls_sha256_init(&hash);
    mbedtls_sha256_starts(&hash, 0);
    const char *err = NULL;
    size_t left = req->content_len;
    while (!err && left) {
        const size_t n = left < CHUNK ? left : CHUNK;
        if (!recv_all(req, buf, n)) err = "the file did not arrive completely";
        else {
            mbedtls_sha256_update(&hash, (const uint8_t *)buf, n);
            if (esp_ota_write(ota, buf, n) != ESP_OK) err = "writing to the flash failed";
        }
        left -= n;
    }
    free(buf);
    uint8_t got[32];
    mbedtls_sha256_finish(&hash, got);
    mbedtls_sha256_free(&hash);
    if (!err && !equal(got, want, 32)) err = "the file was damaged on the way";
    if (err) { esp_ota_abort(ota); return err; }
    if (esp_ota_end(ota) != ESP_OK) return "this is not valid firmware for this chip";
    /* Written first: if the switch then fails, the next start reports it as rolled back, which is true. */
    save_result(to->label, "trial", cfg.version);
    if (esp_ota_set_boot_partition(to) != ESP_OK) return "could not switch to the new version";
    return NULL;
}

static esp_err_t update_handler(httpd_req_t *req)
{
    if (!cfg.from_pi(req)) return reply(req, "403 Forbidden", "only the paired Pi may do this");
    char once[33], board[40] = "", sha_hex[65] = "", mac_hex[65] = "", text[200];
    strlcpy(once, nonce, sizeof once);
    nonce[0] = 0;                                         /* each number works once, right or wrong */
    uint8_t key[32], sha[32], mac[32], right[32];
    if (!once[0]) return reply(req, "409 Conflict", "ask for a new one-time number first");
    if (!load_key(key)) return reply(req, "409 Conflict", "this board has no key yet");
    if (httpd_req_get_hdr_value_str(req, "X-Update-Board", board, sizeof board) != ESP_OK ||
        httpd_req_get_hdr_value_str(req, "X-Update-Sha256", sha_hex, sizeof sha_hex) != ESP_OK || !unhex(sha_hex, sha, 32) ||
        httpd_req_get_hdr_value_str(req, "X-Update-Mac", mac_hex, sizeof mac_hex) != ESP_OK || !unhex(mac_hex, mac, 32))
        return reply(req, "400 Bad Request", "missing or bad headers");
    snprintf(text, sizeof text, "%s|%s|%u|%s", once, board, (unsigned)req->content_len, sha_hex);
    hmac(key, text, right);
    if (!equal(mac, right, 32)) return reply(req, "403 Forbidden", "wrong key");
    if (strcmp(board, cfg.board)) return reply(req, "409 Conflict", "this file is for another board");
    if (trial) return reply(req, "409 Conflict", "the last update is still on trial");
    const esp_partition_t *to = esp_ota_get_next_update_partition(NULL);
    if (!to || to == esp_ota_get_running_partition()) return reply(req, "409 Conflict", "no second firmware area: flash once by USB");
    if (req->content_len < 1024 || req->content_len > to->size) return reply(req, "413 Content Too Large", "the file does not fit");

    printf("UPDATE receiving %u bytes\n", (unsigned)req->content_len);
    busy = true;
    cfg.stop_camera();
    const char *err = install(req, to, sha);
    printf("UPDATE %s, restarting\n", err ? err : "installed");
    const esp_err_t e = reply(req, err ? "500 Internal Server Error" : "200 OK", err);
    restart_soon();                                       /* also after a failure: forwarding was stopped */
    return err ? ESP_FAIL : e;
}

void ota_register(httpd_handle_t server)
{
    static const httpd_uri_t uris[] = {
        { .uri = "/update",     .method = HTTP_GET,  .handler = state_handler },
        { .uri = "/update",     .method = HTTP_POST, .handler = update_handler },
        { .uri = "/update/key", .method = HTTP_POST, .handler = key_handler },
    };
    for (size_t i = 0; i < sizeof uris / sizeof uris[0]; i++) httpd_register_uri_handler(server, &uris[i]);
}
