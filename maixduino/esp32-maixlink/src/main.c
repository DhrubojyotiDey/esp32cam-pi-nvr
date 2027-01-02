/* maixlink 1.0: MaixDuino ESP32 coprocessor as a transparent camera-frame pipe.
 *
 *   K210 --SPI slave DMA (MLK1 chunks)--> ring of complete MXF1 records
 *        --> ONE TCP stream: HTTP/1.0 POST /api/v1/local-stream to the Pi hub
 *   (env maixlink_udp: UDP datagrams to <hub>:19998 instead; test only)
 *
 * Wire format and status struct: maixlink_proto.h.
 *
 * Design
 * - SPI task (core 1) keeps 2 DMA receive buffers armed, validates each chunk
 *   and copies its payload into a byte ring made of 16 KiB segments (no large
 *   contiguous block needed). A record becomes visible to the sender only when
 *   its LAST chunk arrives and the MXF1 framing checks out.
 * - The SPI side never waits for the network: if a chunk does not fit, the
 *   oldest complete records not currently being sent are dropped (newest
 *   frame wins). If the only thing in the way is the record on the wire, the
 *   incoming record is dropped instead.
 * - Net task (core 0) sends records in order over one socket, drops records
 *   older than ML_MAX_AGE_MS, reconnects with backoff, and resets the socket
 *   if no byte moved for 10 s while records are waiting.
 * - UART0: STAT line every 2 s; commands "WIFI <ssid>\t<pass>", "HUB <ip>
 *   <port> <camid>", "HUB DEFAULT", "HUB?". The SSID/password are never
 *   printed or logged.
 * - maixlink-2 (2026-12-27): wireless updates from the paired Pi on port 80
 *   (ota.h, same interface as the ESP32 cameras) and the K210 camera program
 *   carried inside this firmware and handed to the K210 over UART0 (k210app.h).
 *   GET /info answers anyone with the id, version and camera-program state.
 * - maixlink-5 (2027-01-02): the board obeys the Pi (owner, 2027-01-02).
 *     POST /restart       paired Pi only: restarts in 1.5 s; 409 while an update arrives or is on trial.
 *     GET  /pair?port=N   the caller becomes the hub (pairing.h's rules: always from the hub itself, from
 *                         another address only after 60 s without the hub). The camera id stays.
 *     GET/POST /wifi      several saved networks (firmware/common/wifi_networks.h through wn_glue.cpp).
 *     Check-in: POST http://<hub>:8092/api/v2/checkin every 10 s (60 s while the Pi answers 403/404); the
 *     answer may carry {"do":{"n":..,"cmd":"reconnect"|"restart"}}, each n done once.
 *     On its own: 30 s without the hub while Wi-Fi is up -> join again; 5 min -> restart, then 10, 20, 40,
 *     60 min between restarts, never giving up.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <ctype.h>
#include <errno.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/spi_slave.h"
#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp_vfs_dev.h"
#include "esp_ota_ops.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "esp_rom_crc.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "lwip/sockets.h"
#include "maixlink_proto.h"
#include "esp_system.h"
#include "soc/gpio_reg.h"
#include "esp_http_server.h"
#include "lwip/inet.h"
#include "ota.h"
#include "k210app.h"
#include "wn_glue.h"
#include "ml_time.h"
#include "esp_attr.h"

/* Wireless updates (2026-12-27). Raise the number with every change: the Pi offers only higher numbers. */
#define FW_BOARD   "maixduino"
#define FW_VERSION "maixlink-6"
static const char fw_tag[] = OTA_FILE_TAG(FW_BOARD, FW_VERSION);
static volatile int64_t last_fwd_us;

/* ---- restart diary (2026-12-20): why does the feed stagger on a charger? ----
 * NVS namespace "diag": "boots" (u32) and "hist", the last 16 boots. Each record holds this
 * boot's reset reason and strap pins, plus how the previous run ended: its uptime, frames
 * forwarded and whether Wi-Fi/TCP were up, from "cur", which is saved every 15 s for the first
 * 3 min and then every 60 s. Read it with the UART command "DIAG?". No Wi-Fi details stored. */
typedef struct { uint8_t reason, flags; uint16_t strap; uint32_t boot_no, prev_up_s, prev_fwd; } diag_rec_t;
typedef struct { uint32_t up_s, fwd; uint8_t wifi, tcp; } diag_cur_t;
#define DIAG_N 16
static uint32_t diag_boot_no;
static void diag_print(void);
static void diag_boot(void);

#ifndef MAIXLINK_UDP
#define MAIXLINK_UDP 0
#endif

/* ---- compile-time defaults (hub overridable from NVS via "HUB ...") ---- */
#define DEF_HUB_HOST "192.168.0.196"
#define DEF_HUB_PORT 8080
#define DEF_CAM_ID   "maixduino-gc0328"

#define PIN_MOSI 14
#define PIN_MISO 23
#define PIN_SCLK 18
#define PIN_CS   5
#define PIN_RDY  25

#define NRX            2          /* armed DMA receive buffers */
#define SEG            16384      /* ring segment size */
#define MAX_SEGS       8          /* ring <= 128 KiB */
#define MIN_SEGS       3          /* ring >= 48 KiB */
#define HEAP_RESERVE   (96 * 1024) /* left for Wi-Fi/lwIP after the ring */
#define MAXRECS        16
#define ML_MAX_AGE_MS  1500       /* older records are not worth sending */
#define WD_NO_PROGRESS_US (10 * 1000000LL)
#define CONNECT_TIMEOUT_MS 3000

/* ------------------------------------------------------------- state */
static uint8_t *rxb[NRX];
static uint8_t *txb;                    /* shared MISO buffer: status + zeros */
static uint8_t *seg[MAX_SEGS];
static int nseg;
static uint64_t ring_size;

typedef struct { uint64_t start; uint32_t len; int64_t t_us; } rec_t;
static rec_t rq[MAXRECS];
static int rq_head, rq_count, rq_inflight;  /* guarded by ring_mux */
static uint64_t tail;                       /* guarded by ring_mux */
static portMUX_TYPE ring_mux = portMUX_INITIALIZER_UNLOCKED;

/* SPI-task-only reassembly state */
static uint64_t wpos, rec_start;
static int rec_open;
static uint16_t expect_seq, last_seq;

static TaskHandle_t net_task_h;

/* counters: each written by one task only */
static volatile uint64_t spi_bytes, net_bytes;
static volatile uint32_t c_forwarded, c_drop_spi, c_drop_net, c_bad, c_reconn, c_wd, c_polls;
static volatile uint16_t last_error;
static volatile int wifi_up, link_up, have_creds;
static volatile int hub_dirty;            /* reconnect after HUB change */
static char ipstr[20] = "none";
static uint16_t status_seq;

static struct { char host[64]; uint16_t port; char camid[48]; } hub;
static portMUX_TYPE hub_mux = portMUX_INITIALIZER_UNLOCKED;   /* hub.host/port change from the HTTP task */
static volatile uint32_t hub_heard_s;      /* uptime in s when the hub was last reached; 0 = not yet */

static uint32_t up_s(void) { return (uint32_t)(esp_timer_get_time() / 1000000); }
static void hub_get(char *host, size_t n, uint16_t *port)
{
    taskENTER_CRITICAL(&hub_mux);
    strlcpy(host, hub.host, n);
    if (port) *port = hub.port;
    taskEXIT_CRITICAL(&hub_mux);
}
static void hub_heard(void) { hub_heard_s = ml_stamp(up_s()); mlw_pi_seen(); }

/* Why the last restart happened, kept over software restarts and watchdogs (not over power-up or EN). */
#define WHY_MAGIC 0x57485931u
static RTC_NOINIT_ATTR uint32_t why_magic, quiet_restarts, short_runs;
static RTC_NOINIT_ATTR char why_next[20];
static char why_boot[20];
static void ml_restart(const char *why)
{
    strlcpy(why_next, why, sizeof why_next);
    why_magic = WHY_MAGIC;
    printf("RESTART %s\n", why);
    vTaskDelay(pdMS_TO_TICKS(100));
    esp_restart();
}
/* Net against a firmware that keeps restarting itself (maixlink-5, 2027-01-02): after SHORT_RUNS_MAX software
 * restarts in a row, each within SHORT_RUN_S, start the other app slot once, if it holds a valid version.
 * EN pulses from the K210 and power-ups clear RTC memory, so only the firmware's own restarts count. */
#define SHORT_RUN_S    60
#define SHORT_RUNS_MAX 5
static void short_run_check(void)
{
    if (short_runs < SHORT_RUNS_MAX) return;
    short_runs = 0;
    const esp_partition_t *run = esp_ota_get_running_partition(), *other = esp_ota_get_next_update_partition(NULL);
    esp_app_desc_t d;
    esp_ota_img_states_t st = ESP_OTA_IMG_UNDEFINED;
    if (!other || other == run || esp_ota_get_partition_description(other, &d) != ESP_OK) return;
    esp_ota_get_state_partition(other, &st);
    if (st == ESP_OTA_IMG_INVALID || st == ESP_OTA_IMG_ABORTED) return;
    printf("RESTART LOOP: %d short runs, starting %s (%s) instead\n", SHORT_RUNS_MAX, other->label, d.version);
    if (esp_ota_set_boot_partition(other) == ESP_OK) ml_restart("restart loop");
}
static void why_boot_init(void)
{
    const esp_reset_reason_t r = esp_reset_reason();
    const bool soft = r == ESP_RST_SW || r == ESP_RST_PANIC || r == ESP_RST_INT_WDT || r == ESP_RST_TASK_WDT || r == ESP_RST_WDT;
    if (!soft || why_magic != WHY_MAGIC) { quiet_restarts = 0; short_runs = 0; }
    else short_runs++;                    /* cleared by ctl_task after SHORT_RUN_S of running */
    if (r == ESP_RST_SW && why_magic == WHY_MAGIC && why_next[0]) strlcpy(why_boot, why_next, sizeof why_boot);
    else strlcpy(why_boot, r == ESP_RST_POWERON ? "power" : r == ESP_RST_EXT ? "pin" : r == ESP_RST_SW ? "software" :
                           r == ESP_RST_PANIC ? "crash" : r == ESP_RST_BROWNOUT ? "brownout" : r == ESP_RST_DEEPSLEEP ? "sleep" :
                           (r == ESP_RST_INT_WDT || r == ESP_RST_TASK_WDT || r == ESP_RST_WDT) ? "watchdog" : "unknown",
                 sizeof why_boot);
    why_next[0] = 0;
    why_magic = WHY_MAGIC;
}

static inline void set_err(int e) { last_error = (uint16_t)e; }

/* ---------------------------------------------------------- ring helpers */
static void ring_copy_in(uint64_t pos, const uint8_t *src, uint32_t n)
{
    while (n) {
        uint32_t idx = (uint32_t)(pos % ring_size);
        uint32_t s = idx / SEG, o = idx % SEG, k = SEG - o;
        if (k > n) k = n;
        memcpy(seg[s] + o, src, k);
        pos += k; src += k; n -= k;
    }
}

static void ring_copy_out(uint64_t pos, uint8_t *dst, uint32_t n)
{
    while (n) {
        uint32_t idx = (uint32_t)(pos % ring_size);
        uint32_t s = idx / SEG, o = idx % SEG, k = SEG - o;
        if (k > n) k = n;
        memcpy(dst, seg[s] + o, k);
        pos += k; dst += k; n -= k;
    }
}

/* Make room for n more bytes at wpos by dropping oldest records that are not
 * on the wire. Returns 1 if the room exists. SPI task only. */
static int ring_reserve(uint32_t n)
{
    int ok = 1;
    taskENTER_CRITICAL(&ring_mux);
    while (wpos + n - tail > ring_size) {
        if (rq_count == 0 || rq_inflight) { ok = 0; break; }
        rec_t *r = &rq[rq_head];
        tail = r->start + r->len;
        rq_head = (rq_head + 1) % MAXRECS;
        rq_count--;
        c_drop_spi++;
    }
    taskEXIT_CRITICAL(&ring_mux);
    return ok;
}

static int ring_commit(uint64_t start, uint32_t len)
{
    int ok = 1;
    taskENTER_CRITICAL(&ring_mux);
    if (rq_count == MAXRECS) {
        if (rq_inflight) ok = 0;
        else {  /* drop oldest to free a descriptor */
            rec_t *r = &rq[rq_head];
            tail = r->start + r->len;
            rq_head = (rq_head + 1) % MAXRECS;
            rq_count--;
            c_drop_spi++;
        }
    }
    if (ok) {
        rec_t *r = &rq[(rq_head + rq_count) % MAXRECS];
        r->start = start; r->len = len; r->t_us = esp_timer_get_time();
        rq_count++;
    }
    taskEXIT_CRITICAL(&ring_mux);
    return ok;
}

/* Net task: take the oldest record and pin it. */
static int ring_take(rec_t *out)
{
    int ok = 0;
    taskENTER_CRITICAL(&ring_mux);
    if (rq_count) { *out = rq[rq_head]; rq_inflight = 1; ok = 1; }
    taskEXIT_CRITICAL(&ring_mux);
    return ok;
}

/* Net task: release the pinned record (sent or dropped). */
static void ring_release(void)
{
    taskENTER_CRITICAL(&ring_mux);
    if (rq_count && rq_inflight) {
        rec_t *r = &rq[rq_head];
        tail = r->start + r->len;
        rq_head = (rq_head + 1) % MAXRECS;
        rq_count--;
    }
    rq_inflight = 0;
    taskEXIT_CRITICAL(&ring_mux);
}

/* ------------------------------------------------------------- SPI side */
static void IRAM_ATTR rdy_hi(spi_slave_transaction_t *t) { gpio_set_level(PIN_RDY, 1); }
static void IRAM_ATTR rdy_lo(spi_slave_transaction_t *t) { gpio_set_level(PIN_RDY, 0); }

static void status_update(void)
{
    ml_status_t st;
    memset(&st, 0, sizeof st);
    memcpy(st.magic, "MLS1", 4);
    st.fw_major = ML_FW_MAJOR;
    st.fw_minor = ML_FW_MINOR;
    st.flags = (wifi_up ? ML_S_WIFI : 0) | (link_up ? ML_S_LINK : 0) |
               (MAIXLINK_UDP ? ML_S_UDP : 0) | (rec_open ? ML_S_RECOPEN : 0);
    uint64_t t;
    int cnt;
    taskENTER_CRITICAL(&ring_mux);
    t = tail; cnt = rq_count;
    taskEXIT_CRITICAL(&ring_mux);
    uint64_t fr = ring_size - (wpos - t);
    st.rec_slots = (uint8_t)(MAXRECS - cnt);
    st.ring_free_kb = (uint16_t)(fr / 1024);
    st.last_seq = last_seq;
    st.forwarded = c_forwarded;
    st.dropped = c_drop_spi + c_drop_net;
    st.bad = c_bad;
    st.last_error = last_error;
    st.status_seq = ++status_seq;
    const uint8_t *p = (const uint8_t *)&st;
    uint32_t sum = 0;
    for (int i = 0; i < 28; i++) sum += p[i];
    st.status_sum = sum;
    memcpy(txb, &st, sizeof st);
}

static void abandon_record(void)
{
    if (rec_open) { wpos = rec_start; rec_open = 0; }
}

static void bad_chunk(int err)
{
    c_bad++;
    set_err(err);
    abandon_record();
}

static void handle_chunk(const uint8_t *b, int n)
{
    if (n < ML_HDR_LEN) { if (n > 0) bad_chunk(ML_ERR_SHORT); return; }
    ml_chunk_hdr_t h;
    memcpy(&h, b, sizeof h);
    if (memcmp(h.magic, "MLK1", 4) != 0) { bad_chunk(ML_ERR_BAD_MAGIC); return; }
    if (h.flags & ML_F_APPGET) { k210app_request(h.check); return; }
    if (h.flags & ML_F_APPINFO) {
        if (h.len <= 64 && h.len <= n - ML_HDR_LEN && esp_rom_crc32_le(0, b + ML_HDR_LEN, h.len) == h.check)
            k210app_info(b + ML_HDR_LEN, h.len);
        return;
    }
    if (h.flags & ML_F_POLL) { c_polls++; return; }
    if (h.len > ML_PAYLOAD_MAX || h.len > n - ML_HDR_LEN) { bad_chunk(ML_ERR_BAD_LEN); return; }
    const uint8_t *pl = b + ML_HDR_LEN;
    uint32_t chk;
    if (h.flags & ML_F_SUM32) {
        chk = 0;
        for (int i = 0; i < h.len; i++) chk += pl[i];
    } else {
        chk = esp_rom_crc32_le(0, pl, h.len);   /* == zlib.crc32 */
    }
    if (chk != h.check) { bad_chunk(ML_ERR_BAD_CHECK); return; }

    if (h.flags & ML_F_FIRST) {
        if (rec_open) { abandon_record(); c_bad++; set_err(ML_ERR_BAD_SEQ); }
        rec_open = 1;
        rec_start = wpos;
    } else if (!rec_open || h.seq != expect_seq) {
        bad_chunk(ML_ERR_BAD_SEQ);
        return;
    }
    last_seq = h.seq;
    expect_seq = (uint16_t)(h.seq + 1);

    if (wpos - rec_start + h.len > ring_size) { bad_chunk(ML_ERR_TOO_BIG); return; }
    if (!ring_reserve(h.len)) {
        abandon_record();
        c_drop_spi++;
        set_err(ML_ERR_RING_FULL);
        return;
    }
    ring_copy_in(wpos, pl, h.len);
    wpos += h.len;

    if (h.flags & ML_F_LAST) {
        uint32_t len = (uint32_t)(wpos - rec_start);
        uint8_t hd[12];
        int ok = len >= 12;
        if (ok) {
            ring_copy_out(rec_start, hd, 12);
            uint32_t ml = ((uint32_t)hd[4] << 24) | (hd[5] << 16) | (hd[6] << 8) | hd[7];
            uint32_t jl = ((uint32_t)hd[8] << 24) | (hd[9] << 16) | (hd[10] << 8) | hd[11];
            ok = memcmp(hd, "MXF1", 4) == 0 && ml <= 8192 && jl <= 200 * 1024 &&
                 12 + ml + jl == len;
        }
        if (!ok) { bad_chunk(ML_ERR_BAD_RECORD); return; }
        rec_open = 0;
        if (!ring_commit(rec_start, len)) {
            wpos = rec_start;
            c_drop_spi++;
            set_err(ML_ERR_RING_FULL);
            return;
        }
        if (net_task_h) xTaskNotifyGive(net_task_h);
    }
}

static void spi_task(void *arg)
{
    static spi_slave_transaction_t t[NRX];
    status_update();
    for (int i = 0; i < NRX; i++) {
        memset(&t[i], 0, sizeof t[i]);
        t[i].length = ML_TRANS_MAX * 8;
        t[i].rx_buffer = rxb[i];
        t[i].tx_buffer = txb;
        ESP_ERROR_CHECK(spi_slave_queue_trans(VSPI_HOST, &t[i], portMAX_DELAY));
    }
    while (1) {
        spi_slave_transaction_t *r;
        if (spi_slave_get_trans_result(VSPI_HOST, &r, portMAX_DELAY) != ESP_OK) continue;
        int n = (int)(r->trans_len / 8);
        spi_bytes += n;
        handle_chunk(r->rx_buffer, n);
        status_update();
        r->trans_len = 0;
        spi_slave_queue_trans(VSPI_HOST, r, portMAX_DELAY);
    }
}

/* ------------------------------------------------------------- net side */
static int64_t last_progress;

static int hub_connect(int type)
{
    struct sockaddr_in a = { .sin_family = AF_INET };
    char host[64]; uint16_t port;
    hub_get(host, sizeof host, &port);
    if (inet_pton(AF_INET, host, &a.sin_addr) != 1) return -1;
#if MAIXLINK_UDP
    a.sin_port = htons(ML_UDP_PORT);
#else
    a.sin_port = htons(port);
#endif
    int s = socket(AF_INET, type, 0);
    if (s < 0) return -1;
    if (type == SOCK_DGRAM) {
        if (connect(s, (struct sockaddr *)&a, sizeof a) != 0) { close(s); return -1; }
        return s;
    }
    int one = 1;
    setsockopt(s, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    setsockopt(s, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof one);
    int fl = fcntl(s, F_GETFL, 0);
    fcntl(s, F_SETFL, fl | O_NONBLOCK);
    int r = connect(s, (struct sockaddr *)&a, sizeof a);
    if (r != 0 && errno != EINPROGRESS) { close(s); return -1; }
    if (r != 0) {
        fd_set w; FD_ZERO(&w); FD_SET(s, &w);
        struct timeval tv = { .tv_sec = CONNECT_TIMEOUT_MS / 1000, .tv_usec = (CONNECT_TIMEOUT_MS % 1000) * 1000 };
        if (select(s + 1, NULL, &w, NULL, &tv) <= 0) { close(s); return -1; }
        int err = 0; socklen_t el = sizeof err;
        getsockopt(s, SOL_SOCKET, SO_ERROR, &err, &el);
        if (err) { close(s); return -1; }
    }
    fcntl(s, F_SETFL, fl & ~O_NONBLOCK);
    struct timeval to = { .tv_sec = 1, .tv_usec = 0 };   /* send() wakes every 1 s for the watchdog */
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &to, sizeof to);
    return s;
}

#if !MAIXLINK_UDP
/* Send all n bytes; 0 on success. Gives up after 10 s without progress. */
static int send_all(int s, const uint8_t *p, int n)
{
    while (n > 0) {
        int w = send(s, p, n, 0);
        if (w > 0) {
            p += w; n -= w; net_bytes += w;
            last_progress = esp_timer_get_time();
            continue;
        }
        if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            if (!wifi_up) { set_err(ML_ERR_WIFI_DOWN); return -1; }
            if (esp_timer_get_time() - last_progress > WD_NO_PROGRESS_US) {
                c_wd++; set_err(ML_ERR_WATCHDOG); return -1;
            }
            continue;
        }
        set_err(ML_ERR_SEND);
        return -1;
    }
    return 0;
}

static int send_record_tcp(int s, const rec_t *r)
{
    uint64_t pos = r->start;
    uint32_t n = r->len;
    while (n) {
        uint32_t idx = (uint32_t)(pos % ring_size);
        uint32_t sg = idx / SEG, o = idx % SEG, k = SEG - o;
        if (k > n) k = n;
        if (send_all(s, seg[sg] + o, (int)k)) return -1;
        pos += k; n -= k;
    }
    return 0;
}

/* The hub only answers when it ends the stream: any data or EOF means closed. */
static int hub_closed(int s)
{
    uint8_t b[64];
    int r = recv(s, b, sizeof b, MSG_DONTWAIT);
    if (r == 0 || r > 0) return 1;
    return !(errno == EAGAIN || errno == EWOULDBLOCK);
}
#else
static uint8_t udp_pkt[16 + ML_UDP_DATA];
static uint32_t udp_rec_no;

static int send_record_udp(int s, const rec_t *r)
{
    uint32_t cnt = (r->len + ML_UDP_DATA - 1) / ML_UDP_DATA;
    uint32_t rn = udp_rec_no++;
    for (uint32_t i = 0; i < cnt; i++) {
        uint32_t off = i * ML_UDP_DATA, k = r->len - off;
        if (k > ML_UDP_DATA) k = ML_UDP_DATA;
        memcpy(udp_pkt, "MXU1", 4);
        udp_pkt[4] = rn >> 24; udp_pkt[5] = rn >> 16; udp_pkt[6] = rn >> 8; udp_pkt[7] = rn;
        udp_pkt[8] = i >> 8; udp_pkt[9] = i;
        udp_pkt[10] = cnt >> 8; udp_pkt[11] = cnt;
        udp_pkt[12] = r->len >> 24; udp_pkt[13] = r->len >> 16; udp_pkt[14] = r->len >> 8; udp_pkt[15] = r->len;
        ring_copy_out(r->start + off, udp_pkt + 16, k);
        int tries = 0;
        while (send(s, udp_pkt, 16 + k, 0) < 0) {
            if (errno != ENOMEM && errno != EAGAIN) { set_err(ML_ERR_SEND); return -1; }
            if (++tries > 200 || !wifi_up) { set_err(ML_ERR_SEND); return -1; }
            vTaskDelay(1);   /* Wi-Fi TX buffers full: let them drain */
        }
        net_bytes += 16 + k;
        last_progress = esp_timer_get_time();
    }
    return 0;
}
#endif

static void net_task(void *arg)
{
    int s = -1;
    int backoff = 250;
    while (1) {
        if (ota_busy()) {                    /* an update is arriving: leave the Wi-Fi link to it */
            if (s >= 0) { close(s); s = -1; link_up = 0; }
            vTaskDelay(pdMS_TO_TICKS(200));
            continue;
        }
        if (!wifi_up || hub_dirty) {
            if (s >= 0) { close(s); s = -1; link_up = 0; if (!wifi_up) set_err(ML_ERR_WIFI_DOWN); }
            hub_dirty = 0;
            if (!wifi_up) { ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(200)); continue; }
        }
        if (s < 0) {
#if MAIXLINK_UDP
            s = hub_connect(SOCK_DGRAM);
#else
            s = hub_connect(SOCK_STREAM);
            if (s >= 0) {
                char h[256];
                int n = snprintf(h, sizeof h,
                                 "POST /api/v1/local-stream HTTP/1.0\r\nHost: %s\r\nX-Camera-Id: %s\r\n"
                                 "Content-Type: application/x-maix-frames\r\n\r\n", hub.host, hub.camid);
                last_progress = esp_timer_get_time();
                if (send_all(s, (const uint8_t *)h, n)) { close(s); s = -1; }
            }
#endif
            if (s < 0) {
                set_err(ML_ERR_CONNECT);
                vTaskDelay(pdMS_TO_TICKS(backoff));
                backoff = backoff * 2 > 5000 ? 5000 : backoff * 2;
                continue;
            }
            c_reconn++;
            backoff = 250;
            link_up = 1;
#if !MAIXLINK_UDP
            hub_heard();                      /* the hub took the connection */
#endif
            last_progress = esp_timer_get_time();
        }

        rec_t r;
        if (!ring_take(&r)) {
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(100));
#if !MAIXLINK_UDP
            if (hub_closed(s)) { set_err(ML_ERR_HUB_CLOSED); close(s); s = -1; link_up = 0; }
#endif
            continue;
        }
        if (esp_timer_get_time() - r.t_us > ML_MAX_AGE_MS * 1000LL) {
            ring_release();
            c_drop_net++;
            set_err(ML_ERR_STALE);
            continue;
        }
        last_progress = esp_timer_get_time();
#if MAIXLINK_UDP
        int fail = send_record_udp(s, &r);
#else
        int fail = send_record_tcp(s, &r);
#endif
        ring_release();
#if !MAIXLINK_UDP
        if (!fail && hub_heard_s != ml_stamp(up_s())) hub_heard();
#endif
        if (fail) {
            c_drop_net++;
            close(s); s = -1; link_up = 0;
            continue;
        }
        c_forwarded++;
        last_fwd_us = esp_timer_get_time();
    }
}

/* ----------------------------------------------------------- Wi-Fi / NVS */
static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    /* maixlink-5: joining and trying again is done by wifi_networks.h (wn_glue.cpp), not here. */
    if (base == WIFI_EVENT && id == WIFI_EVENT_SCAN_DONE) {
        mlw_scan_done();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        if (wifi_up) printf("WIFI_DOWN\n");
        wifi_up = 0;
        strcpy(ipstr, "none");
        if (net_task_h) xTaskNotifyGive(net_task_h);
        mlw_on_lost(((wifi_event_sta_disconnected_t *)data)->reason);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        snprintf(ipstr, sizeof ipstr, IPSTR, IP2STR(&e->ip_info.ip));
        wifi_up = 1;
        printf("WIFI_UP %s\n", ipstr);
        mlw_on_ip();
        if (net_task_h) xTaskNotifyGive(net_task_h);
    }
}

static void load_hub_defaults(void)
{
    strlcpy(hub.host, DEF_HUB_HOST, sizeof hub.host);
    hub.port = DEF_HUB_PORT;
    strlcpy(hub.camid, DEF_CAM_ID, sizeof hub.camid);
}
static void load_hub(void)
{
    load_hub_defaults();
    nvs_handle_t h;
    if (nvs_open("maixlink", NVS_READONLY, &h) != ESP_OK) return;
    char host[64], cam[48]; size_t hl = sizeof host, cl = sizeof cam; uint16_t port;
    if (nvs_get_str(h, "host", host, &hl) == ESP_OK &&
        nvs_get_u16(h, "port", &port) == ESP_OK &&
        nvs_get_str(h, "camid", cam, &cl) == ESP_OK) {
        strlcpy(hub.host, host, sizeof hub.host);
        hub.port = port;
        strlcpy(hub.camid, cam, sizeof hub.camid);
    }
    nvs_close(h);
}

static int valid_camid(const char *c)
{
    if (!*c || strlen(c) >= sizeof hub.camid) return 0;
    for (; *c; c++) if (!isalnum((unsigned char)*c) && *c != '-' && *c != '_' && *c != '.') return 0;
    return 1;
}

static void handle_line(char *line)
{
    char *tab = strchr(line, '\t');
    if (!strncmp(line, "WIFI ", 5) && tab) {
        *tab = 0;
        const char *ssid = line + 5, *pass = tab + 1;
        if (!*ssid || strlen(ssid) > 32 || strlen(pass) > 64) { printf("WIFI_BAD\n"); return; }
        nvs_handle_t h;
        if (nvs_open("wifi", NVS_READWRITE, &h) == ESP_OK) {
            nvs_set_str(h, "ssid", ssid); nvs_set_str(h, "pass", pass);
            nvs_commit(h); nvs_close(h);
        }
        /* It joins the saved networks at the next start (wifi_networks.h reads NVS "wifi" into its list). */
        printf("WIFI_SAVED\n");
        ml_restart("new wifi");
    } else if (!strcmp(line, "DIAG?")) {
        diag_print();
    } else if (!strcmp(line, "HUB?")) {
        printf("HUB %s %u %s\n", hub.host, hub.port, hub.camid);
    } else if (!strcmp(line, "HUB DEFAULT")) {
        nvs_handle_t h;
        if (nvs_open("maixlink", NVS_READWRITE, &h) == ESP_OK) { nvs_erase_all(h); nvs_commit(h); nvs_close(h); }
        taskENTER_CRITICAL(&hub_mux);
        load_hub_defaults();
        taskEXIT_CRITICAL(&hub_mux);
        hub_dirty = 1;
        printf("HUB_SAVED %s %u %s\n", hub.host, hub.port, hub.camid);
    } else if (!strncmp(line, "HUB ", 4)) {
        char host[64], cam[48]; unsigned port; struct in_addr ia;
        if (sscanf(line + 4, "%63s %u %47s", host, &port, cam) != 3 || port == 0 || port > 65535 ||
            inet_pton(AF_INET, host, &ia) != 1 || !valid_camid(cam)) {
            printf("HUB_BAD (use: HUB <ipv4> <port> <camid>)\n");
            return;
        }
        nvs_handle_t h;
        if (nvs_open("maixlink", NVS_READWRITE, &h) == ESP_OK) {
            nvs_set_str(h, "host", host); nvs_set_u16(h, "port", (uint16_t)port); nvs_set_str(h, "camid", cam);
            nvs_commit(h); nvs_close(h);
        }
        taskENTER_CRITICAL(&hub_mux);
        strlcpy(hub.host, host, sizeof hub.host);
        hub.port = (uint16_t)port;
        strlcpy(hub.camid, cam, sizeof hub.camid);
        taskEXIT_CRITICAL(&hub_mux);
        hub_dirty = 1;
        printf("HUB_SAVED %s %u %s\n", hub.host, hub.port, hub.camid);
    }
}

/* Reads command lines from UART0. Nothing is echoed; lines are wiped. */
static void uart_task(void *arg)
{
    char line[200]; int n = 0;
    int64_t last_ask = 0;
    while (1) {
        if (!have_creds && esp_timer_get_time() - last_ask > 5000000) {
            printf("NEED_WIFI\n");
            last_ask = esp_timer_get_time();
        }
        uint8_t c;
        if (uart_read_bytes(UART_NUM_0, &c, 1, pdMS_TO_TICKS(500)) != 1) continue;
        if (c == '\n' || c == '\r') {
            line[n] = 0;
            if (n) handle_line(line);
            memset(line, 0, sizeof line);
            n = 0;
        } else if (n < (int)sizeof line - 1) {
            line[n++] = (char)c;
        }
    }
}

static void diag_save_cur(void);
static void stat_task(void *arg)
{
    uint64_t ls = 0, ln = 0;
    int ticks = 0;
    int64_t t0 = esp_timer_get_time();
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(2000));
        int64_t now = esp_timer_get_time();
        double dt = (now - t0) / 1e6; t0 = now;
        uint64_t s = spi_bytes, nb = net_bytes;
        int cnt;
        uint64_t t;
        taskENTER_CRITICAL(&ring_mux);
        cnt = rq_count; t = tail;
        taskEXIT_CRITICAL(&ring_mux);
        uint64_t used = wpos - t;
        if (!k210app_uart_busy())            /* else a camera-program block is on UART0 */
        printf("STAT spi_KBps %.1f %s_KBps %.1f rec %lu drop %lu bad %lu reconn %lu heap %u wifi %s"
               " | link %d queued %d ring %lu/%luK wd %lu polls %lu err %u\n",
               (s - ls) / 1024.0 / dt, MAIXLINK_UDP ? "udp" : "tcp", (nb - ln) / 1024.0 / dt,
               (unsigned long)c_forwarded, (unsigned long)(c_drop_spi + c_drop_net), (unsigned long)c_bad,
               (unsigned long)c_reconn, (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT), ipstr,
               link_up, cnt, (unsigned long)(used / 1024), (unsigned long)(ring_size / 1024),
               (unsigned long)c_wd, (unsigned long)c_polls, last_error);
        ls = s; ln = nb;
        ticks++;
        if ((ticks <= 90 && ticks % 7 == 0) || ticks % 30 == 0) diag_save_cur();
    }
}

static const char *reason_name(int r)
{
    switch (r) {
    case ESP_RST_POWERON: return "poweron/EN"; case ESP_RST_EXT: return "ext";
    case ESP_RST_SW: return "sw"; case ESP_RST_PANIC: return "panic";
    case ESP_RST_INT_WDT: return "int_wdt"; case ESP_RST_TASK_WDT: return "task_wdt";
    case ESP_RST_WDT: return "wdt"; case ESP_RST_DEEPSLEEP: return "deepsleep";
    case ESP_RST_BROWNOUT: return "brownout"; case ESP_RST_SDIO: return "sdio";
    default: return "unknown";
    }
}

static void diag_save_cur(void)
{
    diag_cur_t c = { (uint32_t)(esp_timer_get_time() / 1000000), (uint32_t)c_forwarded,
                     ipstr[0] && strcmp(ipstr, "none") != 0, (uint8_t)link_up };
    nvs_handle_t h;
    if (nvs_open("diag", NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_blob(h, "cur", &c, sizeof c); nvs_commit(h); nvs_close(h);
    }
}

static void diag_boot(void)
{
    diag_rec_t hist[DIAG_N] = {0};
    diag_cur_t cur = {0};
    size_t hl = sizeof hist, cl = sizeof cur;
    nvs_handle_t h;
    if (nvs_open("diag", NVS_READWRITE, &h) != ESP_OK) return;
    nvs_get_u32(h, "boots", &diag_boot_no);
    diag_boot_no++;
    if (nvs_get_blob(h, "hist", hist, &hl) != ESP_OK) memset(hist, 0, sizeof hist);
    if (nvs_get_blob(h, "cur", &cur, &cl) != ESP_OK) memset(&cur, 0, sizeof cur);
    memmove(&hist[1], &hist[0], sizeof hist[0] * (DIAG_N - 1));
    hist[0].boot_no = diag_boot_no;
    hist[0].reason = (uint8_t)esp_reset_reason();
    hist[0].strap = (uint16_t)REG_READ(GPIO_STRAP_REG);
    hist[0].prev_up_s = cur.up_s;
    hist[0].prev_fwd = cur.fwd;
    hist[0].flags = (cur.wifi ? 1 : 0) | (cur.tcp ? 2 : 0);
    nvs_set_u32(h, "boots", diag_boot_no);
    nvs_set_blob(h, "hist", hist, sizeof hist);
    memset(&cur, 0, sizeof cur);
    nvs_set_blob(h, "cur", &cur, sizeof cur);
    nvs_commit(h);
    nvs_close(h);
    printf("DIAG boot %lu reason %s strap 0x%02x | previous run: up %lus fwd %lu wifi %d tcp %d\n",
           (unsigned long)diag_boot_no, reason_name(hist[0].reason), hist[0].strap & 0xff,
           (unsigned long)hist[0].prev_up_s, (unsigned long)hist[0].prev_fwd, hist[0].flags & 1, (hist[0].flags >> 1) & 1);
}

static void diag_print(void)
{
    diag_rec_t hist[DIAG_N] = {0};
    size_t hl = sizeof hist;
    nvs_handle_t h;
    if (nvs_open("diag", NVS_READONLY, &h) != ESP_OK) { printf("DIAG none\n"); return; }
    nvs_get_blob(h, "hist", hist, &hl);
    nvs_close(h);
    for (int i = DIAG_N - 1; i >= 0; i--) {
        if (!hist[i].boot_no) continue;
        printf("DIAG #%lu reason %s strap 0x%02x | previous run up %lus fwd %lu wifi %d tcp %d\n",
               (unsigned long)hist[i].boot_no, reason_name(hist[i].reason), hist[i].strap & 0xff,
               (unsigned long)hist[i].prev_up_s, (unsigned long)hist[i].prev_fwd,
               hist[i].flags & 1, (hist[i].flags >> 1) & 1);
    }
    printf("DIAG END\n");
}

/* ------------------------------------------------------- wireless updates */
static bool from_pi(httpd_req_t *req)
{
    struct sockaddr_in6 a; socklen_t l = sizeof a;
    if (getpeername(httpd_req_to_sockfd(req), (struct sockaddr *)&a, &l) != 0) return false;
    uint32_t ip;
    if (a.sin6_family == AF_INET) ip = ((struct sockaddr_in *)&a)->sin_addr.s_addr;
    else if (a.sin6_family == AF_INET6) memcpy(&ip, &a.sin6_addr.un.u32_addr[3], 4);   /* IPv4-mapped */
    else return false;
    struct in_addr pi;
    char host[64];
    hub_get(host, sizeof host, NULL);
    const bool yes = inet_pton(AF_INET, host, &pi) == 1 && pi.s_addr == ip;
    if (yes) hub_heard();
    return yes;
}

static void stop_camera(void) { /* net_task sees ota_busy() and closes the stream to the hub */ }

static bool healthy(void)
{
    return link_up && last_fwd_us && esp_timer_get_time() - last_fwd_us < 10000000LL && k210app_matches();
}

/* The caller's IPv4 address as text. */
static bool peer_ip(httpd_req_t *req, char *out, size_t n)
{
    struct sockaddr_in6 a; socklen_t l = sizeof a;
    if (getpeername(httpd_req_to_sockfd(req), (struct sockaddr *)&a, &l) != 0) return false;
    const uint8_t *b = a.sin6_family == AF_INET6 ? (const uint8_t *)&a.sin6_addr + 12
                                                 : (const uint8_t *)&((struct sockaddr_in *)&a)->sin_addr;
    snprintf(out, n, "%u.%u.%u.%u", b[0], b[1], b[2], b[3]);
    return true;
}
static const char *pair_for(httpd_req_t *req)      /* you / other, as seen by the caller (a hub is always set) */
{
    char me[16] = "", host[64];
    hub_get(host, sizeof host, NULL);
    return peer_ip(req, me, sizeof me) && !strcmp(me, host) ? "you" : "other";
}

static esp_err_t json_reply(httpd_req_t *req, const char *status, const char *j)
{
    httpd_resp_set_status(req, status);
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, j, HTTPD_RESP_USE_STRLEN);
}

#define PAIR_SILENT_S 60
/* GET /pair?port=N: the caller becomes the hub, with its port N. The camera id stays as it is. */
static esp_err_t pair_handler(httpd_req_t *req)
{
    char q[48] = "", v[8] = "", who[16] = "", host[64];
    uint16_t port;
    if (httpd_req_get_url_query_str(req, q, sizeof q) != ESP_OK || httpd_query_key_value(q, "port", v, sizeof v) != ESP_OK)
        return json_reply(req, "400 Bad Request", "{\"ok\":false,\"error\":\"port missing\"}");
    char *end; const long p = strtol(v, &end, 10);
    if (*end || p < 1 || p > 65535 || !peer_ip(req, who, sizeof who))
        return json_reply(req, "400 Bad Request", "{\"ok\":false,\"error\":\"bad port\"}");
    hub_get(host, sizeof host, &port);
    if (strcmp(who, host)) {
        const uint32_t now = up_s(), silent = ml_since(now, hub_heard_s);
        if (silent < PAIR_SILENT_S) {
            char j[120];
            snprintf(j, sizeof j, "{\"ok\":false,\"error\":\"paired with another Pi\",\"wait_s\":%u}", (unsigned)(PAIR_SILENT_S - silent));
            return json_reply(req, "409 Conflict", j);
        }
    }
    if (strcmp(who, host) || port != p) {          /* saved only when it changed */
        nvs_handle_t h;
        if (nvs_open("maixlink", NVS_READWRITE, &h) == ESP_OK) {
            nvs_set_str(h, "host", who); nvs_set_u16(h, "port", (uint16_t)p); nvs_set_str(h, "camid", hub.camid);
            nvs_commit(h); nvs_close(h);
        }
        taskENTER_CRITICAL(&hub_mux);
        strlcpy(hub.host, who, sizeof hub.host);
        hub.port = (uint16_t)p;
        taskEXIT_CRITICAL(&hub_mux);
        hub_dirty = 1;
        printf("HUB_SAVED %s %u %s (paired)\n", who, (unsigned)p, hub.camid);
    }
    hub_heard();
    return json_reply(req, "200 OK", "{\"ok\":true,\"pair\":\"you\"}");
}

static void restart_later(void *why) { ml_restart((const char *)why); }
static esp_err_t restart_handler(httpd_req_t *req)
{
    if (!from_pi(req)) return json_reply(req, "403 Forbidden", "{\"ok\":false,\"error\":\"only the paired Pi may do this\"}");
    if (ota_busy() || ota_on_trial())
        return json_reply(req, "409 Conflict", "{\"ok\":false,\"error\":\"an update is being received or tested\"}");
    static esp_timer_handle_t t;
    if (!t) {
        const esp_timer_create_args_t a = { .callback = restart_later, .arg = (void *)"asked", .name = "restart" };
        if (esp_timer_create(&a, &t) != ESP_OK) t = NULL;
    }
    if (!t) return json_reply(req, "500 Internal Server Error", "{\"ok\":false,\"error\":\"not enough memory\"}");
    esp_timer_stop(t);
    esp_timer_start_once(t, 1500000);
    return json_reply(req, "200 OK", "{\"ok\":true}");
}

static esp_err_t info_handler(httpd_req_t *req)
{
    char k[200], j[560];
    const esp_partition_t *run = esp_ota_get_running_partition();
    k210app_json(k, sizeof k);
    snprintf(j, sizeof j, "{\"id\":\"%s\",\"board\":\"%s\",\"fw\":\"%s\",\"reset_reason\":%d,\"uptime_s\":%u,\"ip\":\"%s\","
             "\"link_up\":%d,\"forwarded\":%lu,\"slot\":\"%s\",\"update\":\"%s\",\"pair\":\"%s\",\"why\":\"%s\","
             "\"networks\":%d,\"camera_program\":%s}",
             hub.camid, FW_BOARD, FW_VERSION, (int)esp_reset_reason(), (unsigned)(esp_timer_get_time() / 1000000), ipstr,
             link_up, (unsigned long)c_forwarded, run ? run->label : "?", ota_last(), pair_for(req), why_boot, mlw_count(), k);
    return json_reply(req, "200 OK", j);
}

/* ---------------------------------------------------- check-in with the Pi */
#define CHECKIN_PORT   8092
#define CHECKIN_EVERY_S 10
#define CHECKIN_NONE_S 60          /* the Pi has no check-in yet (403/404) */
#define QUIET_REJOIN_S 30          /* no hub for so long while Wi-Fi is up: join the Wi-Fi again */
#define QUIET_RESTART_S 300        /* ... and restart; doubled for each such restart in a row, up to an hour */
#define QUIET_MAX_S    3600
static uint32_t cmd_done;          /* the last command number carried out (NVS maixlink/did) */
static volatile uint32_t rejoins;

static void rejoin(void)           /* leave the Wi-Fi: wifi_networks.h joins again; the stream opens again */
{
    rejoins++;
    printf("REJOIN\n");
    hub_dirty = 1;
    esp_wifi_disconnect();
}

/* One check-in. Returns the HTTP status, 0 if the Pi was not reached. Fills cmd/n when the answer carries a command. */
static int checkin(char *cmd, size_t cmdn, uint32_t *n)
{
    char host[64]; uint16_t port;
    hub_get(host, sizeof host, &port);
    struct sockaddr_in a = { .sin_family = AF_INET, .sin_port = htons(CHECKIN_PORT) };
    if (inet_pton(AF_INET, host, &a.sin_addr) != 1) return 0;
    int rssi = 0, ch = 0;
    mlw_link(&rssi, &ch);
    char body[240], req[420];
    const int bl = snprintf(body, sizeof body,
                            "{\"id\":\"%s\",\"fw\":\"%s\",\"up_s\":%u,\"rssi\":%d,\"channel\":%d,\"why\":\"%s\",\"did\":%u,"
                            "\"board\":\"%s\",\"link_up\":%d,\"forwarded\":%lu}",
                            hub.camid, FW_VERSION, (unsigned)up_s(), rssi, ch, why_boot, (unsigned)cmd_done, FW_BOARD,
                            link_up, (unsigned long)c_forwarded);
    const int rl = snprintf(req, sizeof req, "POST /api/v2/checkin HTTP/1.0\r\nHost: %s:%d\r\nContent-Type: application/json\r\n"
                            "Content-Length: %d\r\n\r\n%s", host, CHECKIN_PORT, bl, body);
    int s = socket(AF_INET, SOCK_STREAM, 0);
    if (s < 0) return 0;
    struct timeval to = { .tv_sec = 3, .tv_usec = 0 };
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &to, sizeof to);
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &to, sizeof to);
    int status = 0;
    if (connect(s, (struct sockaddr *)&a, sizeof a) == 0 && send(s, req, rl, 0) == rl) {
        static char ans[768];
        int got = 0, k;
        while (got < (int)sizeof ans - 1 && (k = recv(s, ans + got, sizeof ans - 1 - got, 0)) > 0) got += k;
        ans[got] = 0;
        if (got > 12 && !strncmp(ans, "HTTP/1.", 7)) status = atoi(ans + 9);
        const char *b = strstr(ans, "\r\n\r\n");
        const char *d = b ? strstr(b, "\"do\"") : NULL;
        if (status == 200 && d) {
            const char *pn = strstr(d, "\"n\""), *pc = strstr(d, "\"cmd\"");
            if (pn && pc) {
                pn = strchr(pn + 3, ':'); pc = strchr(pc + 5, '"');
                if (pn && pc) {
                    *n = (uint32_t)strtoul(pn + 1, NULL, 10);
                    size_t i = 0;
                    for (pc++; *pc && *pc != '"' && i + 1 < cmdn; pc++) cmd[i++] = *pc;
                    cmd[i] = 0;
                }
            }
        }
    }
    close(s);
    return status;
}

static void ctl_task(void *arg)
{
    nvs_handle_t h;
    if (nvs_open("maixlink", NVS_READONLY, &h) == ESP_OK) { nvs_get_u32(h, "did", &cmd_done); nvs_close(h); }
    uint32_t next_checkin = 5, rejoined_at = 0;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(1000));
        uint32_t now = up_s();
        if (wifi_up && now >= next_checkin && !ota_busy()) {
            char cmd[16] = ""; uint32_t n = 0;
            const int st = checkin(cmd, sizeof cmd, &n);
            if (st) hub_heard();                          /* any answer: the Pi is there */
            next_checkin = up_s() + (st == 403 || st == 404 ? CHECKIN_NONE_S : CHECKIN_EVERY_S);
            if (cmd[0] && n && n != cmd_done) {
                cmd_done = n;
                if (nvs_open("maixlink", NVS_READWRITE, &h) == ESP_OK) { nvs_set_u32(h, "did", n); nvs_commit(h); nvs_close(h); }
                printf("PI_SAYS %u %s\n", (unsigned)n, cmd);
                if (!strcmp(cmd, "restart") && !ota_busy() && !ota_on_trial()) { vTaskDelay(pdMS_TO_TICKS(1500)); ml_restart("asked"); }
                else if (!strcmp(cmd, "reconnect")) { rejoin(); rejoined_at = up_s(); next_checkin = rejoined_at + 5; }
            }
        }
        /* Coming back by itself. Not while an update arrives or is tested (ota.c has its own limits), and not without
         * any saved network (then only the serial WIFI command can help). */
        now = up_s();                                  /* the check-in above can take seconds */
        if (short_runs && now >= SHORT_RUN_S) short_runs = 0;
        if (ota_busy() || ota_on_trial() || !mlw_count()) { hub_heard_s = ml_stamp(now); continue; }
        const uint32_t heard = hub_heard_s, quiet = ml_since(now, heard);
        if (heard && quiet < QUIET_REJOIN_S) { quiet_restarts = 0; rejoined_at = 0; continue; }
        if (wifi_up && quiet >= QUIET_REJOIN_S && (!rejoined_at || ml_since(now, rejoined_at) >= 5 * QUIET_REJOIN_S)) {
            rejoin(); rejoined_at = now;                 /* then every 2.5 min while it stays quiet */
        }
        uint32_t limit = QUIET_RESTART_S;
        for (uint32_t i = 0; i < quiet_restarts && limit < QUIET_MAX_S; i++) limit *= 2;
        if (limit > QUIET_MAX_S) limit = QUIET_MAX_S;
        if (limit < mlw_patience_ms() / 1000) limit = mlw_patience_ms() / 1000;   /* let it try every saved network first */
        if (quiet >= limit) {
            quiet_restarts++;
            ml_restart(wifi_up ? "no pi" : "no wifi");
        }
    }
}

static void upd_task(void *arg)
{
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(1000));
        ota_poll();
        k210app_tick();
    }
}

static void updates_start(void)
{
    ota_cfg_t c = { .board = FW_BOARD, .version = FW_VERSION, .id = hub.camid,
                    .from_pi = from_pi, .stop_camera = stop_camera, .healthy = healthy };
    ota_begin(&c);
    k210app_begin();
    httpd_config_t hc = HTTPD_DEFAULT_CONFIG();
    hc.server_port = 80;
    hc.ctrl_port = 32769;
    hc.max_uri_handlers = 10;
    hc.max_open_sockets = 3;
    hc.lru_purge_enable = true;
    hc.core_id = 0;
    httpd_handle_t srv = NULL;
    if (httpd_start(&srv, &hc) == ESP_OK) {
        ota_register(srv);
        const httpd_uri_t uris[] = {
            { .uri = "/info", .method = HTTP_GET, .handler = info_handler },
            { .uri = "/pair", .method = HTTP_GET, .handler = pair_handler },
            { .uri = "/restart", .method = HTTP_POST, .handler = restart_handler },
        };
        for (int i = 0; i < 3; i++) httpd_register_uri_handler(srv, &uris[i]);
        mlw_register(srv, from_pi);
    } else {
        printf("HTTP server did not start: no wireless updates\n");
    }
    printf("%s\n", fw_tag);
}

static void wifi_task(void *arg)    /* wifi_networks.h: joins, tries again, moves between the saved networks */
{
    while (1) {
        mlw_tick((uint32_t)(esp_timer_get_time() / 1000));
        vTaskDelay(pdMS_TO_TICKS(250));
    }
}

/* ------------------------------------------------------------------ main */
void app_main(void)
{
    /* READY low first: the K210 must not clock data before the slave is armed. */
    gpio_config_t g = { .pin_bit_mask = 1ULL << PIN_RDY, .mode = GPIO_MODE_OUTPUT };
    gpio_config(&g);
    gpio_set_level(PIN_RDY, 0);

    if (nvs_flash_init() != ESP_OK) { nvs_flash_erase(); nvs_flash_init(); }
    load_hub();
    why_boot_init();
    short_run_check();
    diag_boot();

    for (int i = 0; i < NRX; i++) rxb[i] = heap_caps_malloc(ML_TRANS_MAX, MALLOC_CAP_DMA);
    txb = heap_caps_calloc(1, ML_TRANS_MAX, MALLOC_CAP_DMA);
    if (!rxb[0] || !rxb[1] || !txb) { printf("FATAL no DMA memory\n"); abort(); }

    spi_bus_config_t bus = { .mosi_io_num = PIN_MOSI, .miso_io_num = PIN_MISO, .sclk_io_num = PIN_SCLK,
                             .quadwp_io_num = -1, .quadhd_io_num = -1, .max_transfer_sz = ML_TRANS_MAX };
    spi_slave_interface_config_t sl = { .mode = 0, .spics_io_num = PIN_CS, .queue_size = NRX,
                                        .post_setup_cb = rdy_hi, .post_trans_cb = rdy_lo };
    gpio_set_pull_mode(PIN_MOSI, GPIO_PULLUP_ONLY);
    gpio_set_pull_mode(PIN_SCLK, GPIO_PULLDOWN_ONLY);
    gpio_set_pull_mode(PIN_CS, GPIO_PULLUP_ONLY);
    ESP_ERROR_CHECK(spi_slave_initialize(VSPI_HOST, &bus, &sl, SPI_DMA_CH_AUTO));

    /* Wi-Fi driver init (static buffers) before the ring, so the ring takes
     * what is left minus a reserve for runtime Wi-Fi/lwIP allocations. */
    esp_netif_init();
    esp_event_loop_create_default();
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    updates_start();                  /* before the ring, so the HTTP server gets its memory */

    for (nseg = 0; nseg < MAX_SEGS; nseg++) {
        if (nseg >= MIN_SEGS && heap_caps_get_free_size(MALLOC_CAP_8BIT) < HEAP_RESERVE + SEG) break;
        seg[nseg] = heap_caps_malloc(SEG, MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL);
        if (!seg[nseg]) break;
    }
    if (nseg < 2) { printf("FATAL ring alloc\n"); abort(); }
    ring_size = (uint64_t)nseg * SEG;

    xTaskCreatePinnedToCore(spi_task, "spi", 4096, NULL, 12, NULL, 1);
    printf("MAIXLINK %d.%d %s %s spi ready (mosi %d miso %d sclk %d cs %d rdy %d) RING %lu heap %u\n",
           ML_FW_MAJOR, ML_FW_MINOR, FW_VERSION, MAIXLINK_UDP ? "udp" : "tcp", PIN_MOSI, PIN_MISO, PIN_SCLK, PIN_CS,
           PIN_RDY, (unsigned long)ring_size, (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT));
    printf("HUB %s %u %s\n", hub.host, MAIXLINK_UDP ? ML_UDP_PORT : hub.port, hub.camid);

    uart_driver_install(UART_NUM_0, 1024, 0, 0, NULL, 0);
    esp_vfs_dev_uart_use_driver(UART_NUM_0);   /* printf through the driver too, so a log line never splits a K210 block */

    esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_event, NULL);
    esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_event, NULL);
    esp_wifi_set_mode(WIFI_MODE_STA);

    /* Credentials (maixlink-5): wifi_networks.h keeps up to 5 networks in NVS "wifinets" and reads NVS "wifi"
     * (provision.py, the WIFI command) into that list. A station config left in the Wi-Fi driver's own NVS by the
     * stock firmware is moved to NVS "wifi" once, if there is nothing else. Never printed. */
    esp_wifi_set_storage(WIFI_STORAGE_RAM);
    {
        char ssid[33] = {0};
        size_t sl1 = sizeof ssid;
        nvs_handle_t h;
        bool ours = false;
        if (nvs_open("wifi", NVS_READONLY, &h) == ESP_OK) {
            ours = nvs_get_str(h, "ssid", ssid, &sl1) == ESP_OK && ssid[0];
            nvs_close(h);
        }
        wifi_config_t wc = {0};
        if (!ours && esp_wifi_get_config(WIFI_IF_STA, &wc) == ESP_OK && wc.sta.ssid[0] &&
            nvs_open("wifi", NVS_READWRITE, &h) == ESP_OK) {
            char ps[65] = {0};
            memcpy(ssid, wc.sta.ssid, 32); ssid[32] = 0;
            memcpy(ps, wc.sta.password, 64);
            nvs_set_str(h, "ssid", ssid); nvs_set_str(h, "pass", ps);
            nvs_commit(h); nvs_close(h);
            memset(ps, 0, sizeof ps);
            printf("WIFI_FROM_DRIVER_NVS\n");
        }
        memset(&wc, 0, sizeof wc);
    }
    mlw_begin(hub.camid, ota_on_trial);
    have_creds = mlw_count() > 0;
    printf(have_creds ? "WIFI_FROM_NVS %d\n" : "NEED_WIFI\n", mlw_count());
    esp_wifi_set_protocol(WIFI_IF_STA, WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N);
    esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW_HT40);   /* used only if the AP runs HT40 */
    esp_wifi_set_ps(WIFI_PS_NONE);
    esp_wifi_start();

    xTaskCreatePinnedToCore(net_task, "net", 4096, NULL, 10, &net_task_h, 0);
    xTaskCreatePinnedToCore(uart_task, "uart", 3072, NULL, 4, NULL, 0);
    xTaskCreatePinnedToCore(stat_task, "stat", 3072, NULL, 3, NULL, 0);
    xTaskCreatePinnedToCore(upd_task, "upd", 3072, NULL, 3, NULL, 0);
    xTaskCreatePinnedToCore(wifi_task, "wifi", 4096, NULL, 5, NULL, 0);
    xTaskCreatePinnedToCore(ctl_task, "ctl", 4096, NULL, 3, NULL, 0);
}
