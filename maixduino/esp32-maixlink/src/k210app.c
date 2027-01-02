/* See k210app.h. */
#include "k210app.h"
#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/uart.h"
#include "esp_rom_crc.h"
#include "esp_timer.h"
#include "mbedtls/sha256.h"

extern const uint8_t bundle_start[] asm("_binary_k210_app_bin_start");
extern const uint8_t bundle_end[]   asm("_binary_k210_app_bin_end");

static uint8_t bundle_id[16];
static char bundle_hex[33];
static uint32_t bundle_len;
static bool bundle_ok;

static uint8_t k_id[16];                 /* what the K210 says it runs */
static volatile uint8_t k_state;         /* 0 unknown, 1 ok, 2 trial, 3 rolled back */
static volatile int64_t k_seen_us;       /* last APPINFO, 0 = never */
static volatile uint32_t want_off;
static volatile int64_t busy_until_us;
static volatile uint32_t n_blocks;
static TaskHandle_t sender;

static const char *state_name(int s)
{
    return s == 1 ? "ok" : s == 2 ? "trial" : s == 3 ? "rolled_back" : "unknown";
}

static void send_task(void *arg)
{
    static uint8_t blk[14 + K210APP_BLOCK];   /* header + one block */
    while (1) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        const uint32_t off = want_off;
        if (!bundle_ok || off >= bundle_len) continue;
        busy_until_us = esp_timer_get_time() + 3000000;
        const uint32_t n = bundle_len - off < K210APP_BLOCK ? bundle_len - off : K210APP_BLOCK;
        const uint32_t crc = esp_rom_crc32_le(0, bundle_start + off, n);   /* == zlib.crc32 */
        uint8_t *hdr = blk;
        hdr[0] = 0xA5; hdr[1] = 'M'; hdr[2] = 'X'; hdr[3] = 'B';
        memcpy(hdr + 4, &off, 4);
        hdr[8] = n & 0xff; hdr[9] = n >> 8;
        memcpy(hdr + 10, &crc, 4);
        memcpy(blk + 14, bundle_start + off, n);
        /* One write: the driver holds its TX lock for the whole block, and printf goes through the same
         * driver (main.c switches the console to it), so no log line can land inside a block. */
        uart_write_bytes(UART_NUM_0, blk, 14 + n);
        uart_wait_tx_done(UART_NUM_0, pdMS_TO_TICKS(500));
        n_blocks++;
    }
}

void k210app_begin(void)
{
    bundle_len = (uint32_t)(bundle_end - bundle_start);
    if (bundle_len >= 6 && !memcmp(bundle_start, "MXA1", 4)) {
        uint8_t h[32];
        mbedtls_sha256_context c;
        mbedtls_sha256_init(&c);
        mbedtls_sha256_starts(&c, 0);
        mbedtls_sha256_update(&c, bundle_start, bundle_len);
        mbedtls_sha256_finish(&c, h);
        mbedtls_sha256_free(&c);
        memcpy(bundle_id, h, 16);
        for (int i = 0; i < 16; i++) snprintf(bundle_hex + 2 * i, 3, "%02x", bundle_id[i]);
        bundle_ok = true;
    }
    printf("K210APP %s %lu bytes\n", bundle_ok ? bundle_hex : "none", (unsigned long)bundle_len);
    xTaskCreatePinnedToCore(send_task, "k210app", 2560, NULL, 5, &sender, 0);
}

void k210app_request(uint32_t offset)
{
    want_off = offset;
    busy_until_us = esp_timer_get_time() + 3000000;
    if (sender) xTaskNotifyGive(sender);
}

void k210app_info(const uint8_t *p, int n)
{
    if (n < 21 || memcmp(p, "MXI1", 4)) return;
    memcpy(k_id, p + 4, 16);
    k_state = p[20];
    k_seen_us = esp_timer_get_time();
}

bool k210app_matches(void)
{
    if (!bundle_ok) return true;              /* nothing to hand over: only the pictures count */
    return k_seen_us && esp_timer_get_time() - k_seen_us < 120000000LL && k_state == 1 && !memcmp(k_id, bundle_id, 16);
}

bool k210app_uart_busy(void) { return esp_timer_get_time() < busy_until_us; }

void k210app_tick(void)
{
    static int64_t last;
    const int64_t now = esp_timer_get_time();
    if (!bundle_ok || k210app_uart_busy() || now - last < 5000000) return;
    if (k_seen_us && !memcmp(k_id, bundle_id, 16)) return;     /* it has this program (confirmed or on trial) */
    last = now;
    printf("APPOFFER %s %lu\n", bundle_hex, (unsigned long)bundle_len);
}

void k210app_json(char *out, size_t n)
{
    char k[33] = "";
    if (k_seen_us) for (int i = 0; i < 16; i++) snprintf(k + 2 * i, 3, "%02x", k_id[i]);
    snprintf(out, n, "{\"carried\":\"%s\",\"size\":%lu,\"k210\":\"%s\",\"k210_state\":\"%s\",\"k210_seen_s\":%d,\"blocks_sent\":%lu}",
             bundle_ok ? bundle_hex : "", (unsigned long)bundle_len, k, state_name(k_state),
             k_seen_us ? (int)((esp_timer_get_time() - k_seen_us) / 1000000) : -1, (unsigned long)n_blocks);
}
