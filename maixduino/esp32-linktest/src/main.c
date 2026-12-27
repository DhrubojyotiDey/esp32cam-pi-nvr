/* MaixDuino ESP32 coprocessor link-speed test (throwaway, 2026-12-20).
 *
 * SPI slave with DMA on the pins the stock Sipeed ESP32_SPI firmware uses
 * (VSPI: MOSI 14, MISO 23, SCLK 18, CS 5, READY 25). The K210 (master) sends
 * test frames; this firmware checks every byte and, if the frame asks for it,
 * forwards the payload over one TCP connection to a sink on the Pi.
 *
 * Frame (from the K210): u32 seq, u32 len, u32 flags (bit0 = forward to Pi),
 * u32 0, then payload byte i = (seq + i) & 0xff.
 *
 * Wi-Fi: credentials are read once from UART0 as "WIFI <ssid>\t<pass>\n"
 * (sent by provision.py, no echo), stored in NVS and never printed.
 */
#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "driver/spi_slave.h"
#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "lwip/sockets.h"

#define PIN_MOSI 14
#define PIN_MISO 23
#define PIN_SCLK 18
#define PIN_CS   5
#define PIN_RDY  25
#define SINK_IP   "192.168.0.196"
#define SINK_PORT 19999
#define TBUF  16384
#define NBUF  4

static uint8_t *bufs[NBUF];
typedef struct { int idx; int len; } item_t;
static QueueHandle_t freeq, fullq;
static volatile uint64_t spi_bytes, tcp_bytes, frames, bad_frames, short_frames, tcp_errs;
static volatile int wifi_up;
static char ipstr[20] = "none";

static void IRAM_ATTR rdy_hi(spi_slave_transaction_t *t) { gpio_set_level(PIN_RDY, 1); }
static void IRAM_ATTR rdy_lo(spi_slave_transaction_t *t) { gpio_set_level(PIN_RDY, 0); }

static void spi_task(void *arg)
{
    spi_slave_transaction_t t;
    while (1) {
        int idx;
        xQueueReceive(freeq, &idx, portMAX_DELAY);
        memset(&t, 0, sizeof t);
        t.length = TBUF * 8;
        t.rx_buffer = bufs[idx];
        t.tx_buffer = NULL;
        if (spi_slave_transmit(VSPI_HOST, &t, portMAX_DELAY) != ESP_OK) {
            xQueueSend(freeq, &idx, 0);
            continue;
        }
        int n = t.trans_len / 8;
        spi_bytes += n;
        frames++;
        uint8_t *b = bufs[idx];
        if (n < 16) { short_frames++; xQueueSend(freeq, &idx, 0); continue; }
        uint32_t seq, len, flags;
        memcpy(&seq, b, 4); memcpy(&len, b + 4, 4); memcpy(&flags, b + 8, 4);
        if (len + 16 > (uint32_t)n) { short_frames++; xQueueSend(freeq, &idx, 0); continue; }
        int bad = 0;
        for (uint32_t i = 0; i < len; i++)
            if (b[16 + i] != (uint8_t)(seq + i)) { bad = 1; break; }
        if (bad) bad_frames++;
        if ((flags & 1) && wifi_up) {
            item_t it = { idx, (int)(len + 16) };
            xQueueSend(fullq, &it, portMAX_DELAY);
        } else {
            xQueueSend(freeq, &idx, 0);
        }
    }
}

static int sink_connect(void)
{
    struct sockaddr_in a = { .sin_family = AF_INET, .sin_port = htons(SINK_PORT) };
    inet_pton(AF_INET, SINK_IP, &a.sin_addr);
    int s = socket(AF_INET, SOCK_STREAM, 0);
    if (s < 0) return -1;
    int one = 1;
    setsockopt(s, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    if (connect(s, (struct sockaddr *)&a, sizeof a) != 0) { close(s); return -1; }
    return s;
}

static void tcp_task(void *arg)
{
    int s = -1;
    item_t it;
    while (1) {
        xQueueReceive(fullq, &it, portMAX_DELAY);
        if (s < 0) s = sink_connect();
        if (s >= 0) {
            int off = 0;
            while (off < it.len) {
                int w = send(s, bufs[it.idx] + off, it.len - off, 0);
                if (w <= 0) { tcp_errs++; close(s); s = -1; break; }
                off += w;
            }
            if (s >= 0) tcp_bytes += it.len;
        } else {
            tcp_errs++;
        }
        xQueueSend(freeq, &it.idx, 0);
    }
}

static void stat_task(void *arg)
{
    uint64_t ls = 0, lt = 0, t0 = esp_timer_get_time();
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(2000));
        uint64_t now = esp_timer_get_time();
        double dt = (now - t0) / 1e6; t0 = now;
        uint64_t s = spi_bytes, t = tcp_bytes;
        printf("STAT spi_KBps %.1f tcp_KBps %.1f frames %llu bad %llu short %llu tcp_errs %llu wifi %s heap %u\n",
               (s - ls) / 1024.0 / dt, (t - lt) / 1024.0 / dt, frames, bad_frames, short_frames, tcp_errs,
               ipstr, (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT));
        ls = s; lt = t;
    }
}

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && (id == WIFI_EVENT_STA_START || id == WIFI_EVENT_STA_DISCONNECTED)) {
        wifi_up = 0;
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        snprintf(ipstr, sizeof ipstr, IPSTR, IP2STR(&e->ip_info.ip));
        wifi_up = 1;
        printf("WIFI_UP %s\n", ipstr);
    }
}

/* Reads "WIFI <ssid>\t<pass>\n" from UART0 into NVS. Nothing is echoed or logged. */
static void provision(char *ssid, size_t sl, char *pass, size_t pl)
{
    uart_driver_install(UART_NUM_0, 1024, 0, 0, NULL, 0);
    char line[200]; int n = 0;
    printf("NEED_WIFI\n");
    while (1) {
        uint8_t c;
        if (uart_read_bytes(UART_NUM_0, &c, 1, pdMS_TO_TICKS(5000)) != 1) { printf("NEED_WIFI\n"); continue; }
        if (c == '\n' || c == '\r') {
            line[n] = 0;
            char *tab = strchr(line, '\t');
            if (n > 5 && !strncmp(line, "WIFI ", 5) && tab) {
                *tab = 0;
                strlcpy(ssid, line + 5, sl); strlcpy(pass, tab + 1, pl);
                memset(line, 0, sizeof line);
                nvs_handle_t h;
                nvs_open("wifi", NVS_READWRITE, &h);
                nvs_set_str(h, "ssid", ssid); nvs_set_str(h, "pass", pass);
                nvs_commit(h); nvs_close(h);
                printf("WIFI_SAVED\n");
                return;
            }
            n = 0; memset(line, 0, sizeof line);
        } else if (n < (int)sizeof line - 1) {
            line[n++] = c;
        }
    }
}

void app_main(void)
{
    if (nvs_flash_init() != ESP_OK) { nvs_flash_erase(); nvs_flash_init(); }
    gpio_config_t g = { .pin_bit_mask = 1ULL << PIN_RDY, .mode = GPIO_MODE_OUTPUT };
    gpio_config(&g);
    gpio_set_level(PIN_RDY, 0);

    for (int i = 0; i < NBUF; i++) {
        bufs[i] = heap_caps_malloc(TBUF, MALLOC_CAP_DMA);
    }
    freeq = xQueueCreate(NBUF, sizeof(int));
    fullq = xQueueCreate(NBUF, sizeof(item_t));
    for (int i = 0; i < NBUF; i++) xQueueSend(freeq, &i, 0);

    spi_bus_config_t bus = { .mosi_io_num = PIN_MOSI, .miso_io_num = PIN_MISO, .sclk_io_num = PIN_SCLK,
                             .quadwp_io_num = -1, .quadhd_io_num = -1, .max_transfer_sz = TBUF };
    spi_slave_interface_config_t sl = { .mode = 0, .spics_io_num = PIN_CS, .queue_size = 1,
                                        .post_setup_cb = rdy_hi, .post_trans_cb = rdy_lo };
    gpio_set_pull_mode(PIN_MOSI, GPIO_PULLUP_ONLY);
    gpio_set_pull_mode(PIN_SCLK, GPIO_PULLDOWN_ONLY);
    gpio_set_pull_mode(PIN_CS, GPIO_PULLUP_ONLY);
    ESP_ERROR_CHECK(spi_slave_initialize(VSPI_HOST, &bus, &sl, SPI_DMA_CH_AUTO));
    printf("LINKTEST spi slave ready (mosi %d sclk %d cs %d rdy %d, buf %d)\n", PIN_MOSI, PIN_SCLK, PIN_CS, PIN_RDY, TBUF);
    xTaskCreatePinnedToCore(spi_task, "spi", 4096, NULL, 10, NULL, 1);
    xTaskCreatePinnedToCore(stat_task, "stat", 4096, NULL, 3, NULL, 0);

    /* Wi-Fi: first reuse the station config the stock firmware left in the Wi-Fi
     * driver's own NVS store (entered by the owner, kept on the chip); else our own
     * namespace; else ask on UART0. The SSID and password are never printed. */
    esp_netif_init();
    esp_event_loop_create_default();
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    esp_wifi_init(&cfg);
    esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_event, NULL);
    esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_event, NULL);
    esp_wifi_set_mode(WIFI_MODE_STA);
    wifi_config_t wc = {0};
    esp_wifi_get_config(WIFI_IF_STA, &wc);
    if (wc.sta.ssid[0]) {
        printf("WIFI_FROM_DRIVER_NVS\n");
    } else {
        char ssid[33] = {0}, pass[65] = {0};
        size_t sl1 = sizeof ssid, pl1 = sizeof pass;
        nvs_handle_t h;
        int have = 0;
        if (nvs_open("wifi", NVS_READONLY, &h) == ESP_OK) {
            have = nvs_get_str(h, "ssid", ssid, &sl1) == ESP_OK && nvs_get_str(h, "pass", pass, &pl1) == ESP_OK;
            nvs_close(h);
        }
        if (!have) provision(ssid, sizeof ssid, pass, sizeof pass);
        strlcpy((char *)wc.sta.ssid, ssid, sizeof wc.sta.ssid);
        strlcpy((char *)wc.sta.password, pass, sizeof wc.sta.password);
        memset(pass, 0, sizeof pass);
        esp_wifi_set_storage(WIFI_STORAGE_RAM);
        esp_wifi_set_config(WIFI_IF_STA, &wc);
    }
    memset(&wc, 0, sizeof wc);
    esp_wifi_set_ps(WIFI_PS_NONE);
    esp_wifi_start();
    xTaskCreatePinnedToCore(tcp_task, "tcp", 4096, NULL, 8, NULL, 0);
}
