// ESP32-S3 N16R8 + OV3660 bench firmware (2026-12-25).
//
// - Board wiring and camera module are detected at start, see camera_module.h. Modules without JPEG (GC2145 ...)
//   are read as YUV and compressed here.
// - Camera: JPEG straight from the OV3660's own encoder (the NVR build used the GC2145 path:
//   RGB565 capture plus software JPEG, which is what made it slow).
// - :81/stream  MJPEG, the URL the Pi worker esp32cam-580978 already pulls, so the Pi's own
//   capture_fps is the "fps on the Pi" figure. One part is sent per new camera frame.
// - :80/status  JSON counters.  :80/set?k=v...  change settings (see set_handler).  :80/capture  JPEG.
// - :80/settings, /info, /ai  the same names as on the ESP32-CAM; the Pi page uses these. Changes only from the Pi.
// - Night mode: black and white with more light gain, automatic when the picture gets dark.
// - Optional detection on core 1: Espressif esp-dl human_face_detect (MSR+MNP) or pedestrian_detect
//   (pico) on a scaled-down decode of every Nth frame. Results appear in /status, boxes in frame pixels.
// - :80/update  new firmware over Wi-Fi from the Pi, see wireless_update.h. Wi-Fi and settings are kept.
// - :80/wifi  saved Wi-Fi networks and moving between them, see wifi_networks.h. Names and passwords are never printed.
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <list>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "esp_http_server.h"
#include "esp_camera.h"
#include "esp_jpeg_dec.h"
#include "esp_jpeg_enc.h"
#include "esp_http_client.h"
#include "lwip/sockets.h"
#include "lwip/api.h"
#include "lwip/tcp.h"
extern "C" {                              // these two lack it
#include "lwip/priv/sockets_priv.h"
#include "lwip/priv/tcpip_priv.h"
}
#include "esp_mac.h"
#include "esp_system.h"
#include "ping/ping_sock.h"
#include "wireless_update.h"
#include "camera_module.h"
#include "jpeg_check.h"
#include "wifi_networks.h"

#ifdef BUILD_BOARD                       // built by the Pi for one board, see camera_module.h
#define FW_BOARD   BUILD_BOARD
#else
#define FW_BOARD   "esp32s3cam-n16r8"   // wireless updates are accepted only for the same board type
#endif
#define FW_VERSION "s3-2.4"
#ifndef BUILD_DETECT
#define BUILD_DETECT 1                   // 0 = without face and person detection, for boards with little memory
#endif
#if BUILD_DETECT
#include "human_face_detect.hpp"
#include "pedestrian_detect.hpp"
#endif

static const char *TAG = "bench";

// ---- settings (changed with /set) ----
static framesize_t g_fs = FRAMESIZE_XGA;   // 1024x768: 27 fps on the Pi (2026-12-25 sweep)
static int g_q = 12;
static int g_xclk_mhz = 20;
// OV3660 only: its clock in MHz, and the length of a line in steps of that clock. The driver's 50 and 2300 damage about
// 2 % of the pictures: the chip's compressor loses step. At 45 it was 2 of 2776, at 40 none (2026-12-27). A line needs at
// least 1024 points x 2 bytes = 2048 steps, or the compressor falls behind and every second picture is missing (seen
// at 1840). Not saved; see sensor_clock.
static int g_clock = 45, g_line = 2150;
static int g_out = 10;                       // OV3660: twice its clock divided by this is the clock its data comes with
static int g_fb = 3;
static int g_det = BUILD_DETECT ? 2 : 0;     // 0 off, 1 face, 2 person
static int g_every = 3;   // run detection on every Nth new frame
static int g_dscale = 2;  // decode scale for detection: 1, 2, 4, 8
static int g_score = 70;  // how sure the detection must be to report a person, in percent; 70 is the library's own limit
#define LOW_SCORE 20      // what /detect and det_best still show
static int g_sat = 2, g_con = 1, g_ae = -2;   // base picture, on top of which g_look works
static CamLook g_look = {};                   // brightness ... vflip from /settings
static int g_night_mode = 0;                  // 0 automatic, 1 on, 2 off
static int g_fps = 25;                        // upper limit of the stream
static int g_packets = TCP_SND_BUF / TCP_MSS; // packets a stream may have under way, see set_send_packets
static int g_video = 0;                       // 1: the stream goes in Wi-Fi's video class, which gets air time sooner
// Pi hub address: the pairing entry the NVR firmware saved (NVS "pair": ip, port). Person detections are
// POSTed to http://<ip>:<port>/api/v1/detections so the hub's doorbell alerts can use them.
static char g_hub_ip[40] = "";
static int g_hub_port = 8080;
static char g_id[24];                         // esp32cam-xxxxxx, from the MAC address
static char g_post_body[768];
static TaskHandle_t g_post_task = nullptr;
static uint32_t c_post_ok = 0, c_post_fail = 0;   // colour tuning chosen on 2026-12-25

struct Saved { const char *key; int *value; };
static const Saved SAVED[] = {
    {"q", &g_q}, {"xclk", &g_xclk_mhz}, {"det", &g_det}, {"every", &g_every}, {"dscale", &g_dscale}, {"score", &g_score},
    {"sat", &g_sat}, {"con", &g_con}, {"ae", &g_ae}, {"night", &g_night_mode}, {"fps", &g_fps}, {"packets", &g_packets}, {"video", &g_video},
    {"l_bri", &g_look.brightness}, {"l_con", &g_look.contrast}, {"l_sat", &g_look.saturation},
    {"l_sharp", &g_look.sharpness}, {"l_noise", &g_look.denoise}, {"l_hm", &g_look.hmirror}, {"l_vf", &g_look.vflip},
};
// Settings survive restarts in NVS namespace "s3bench" (Wi-Fi stays in "wifi").
static void settings_load(void)
{
    nvs_handle_t h;
    if (nvs_open("pair", NVS_READONLY, &h) == ESP_OK) {
        size_t l = sizeof g_hub_ip; int32_t pv;
        if (nvs_get_str(h, "ip", g_hub_ip, &l) != ESP_OK) g_hub_ip[0] = 0;
        if (nvs_get_i32(h, "port", &pv) == ESP_OK && pv > 0) g_hub_port = pv;
        nvs_close(h);
    }
    if (nvs_open("s3bench", NVS_READONLY, &h) != ESP_OK) return;
    int32_t v;
    if (nvs_get_i32(h, "fs", &v) == ESP_OK) g_fs = (framesize_t)v;
    for (const Saved &e : SAVED) if (nvs_get_i32(h, e.key, &v) == ESP_OK) *e.value = v;
    if (!BUILD_DETECT) g_det = 0;
    nvs_close(h);
}
static void settings_save(void)
{
    nvs_handle_t h;
    if (nvs_open("s3bench", NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_i32(h, "fs", g_fs);
    for (const Saved &e : SAVED) nvs_set_i32(h, e.key, *e.value);
    nvs_commit(h); nvs_close(h);
}
static int g_bgr = 0;     // treat decoder output as BGR instead of RGB

// ---- shared newest frame (copied out of the camera buffer) ----
static SemaphoreHandle_t g_mux;
static uint8_t *g_jpg[2];
static size_t g_jpg_cap = 0, g_jpg_len[2];
static int g_cur = -1;
static uint32_t g_seq = 0;
static uint16_t g_w, g_h;
static volatile bool g_reinit = false;
static volatile bool g_cam_ok = false;

// ---- counters ----
static uint32_t c_cap = 0, c_sent = 0, c_det_runs = 0, c_det_hits = 0, c_cap_fail = 0, c_det_err = 0;
static uint32_t c_last_bytes = 0;
static float last_det_ms = 0, last_decode_ms = 0;
static char g_det_json[512] = "[]";
static int g_clients = 0;

// ---- wireless update: the camera and detection stop for good, the board restarts afterwards ----
static volatile bool g_updating = false, g_cap_parked = false, g_det_parked = false;
static void park_for_update(volatile bool *flag)
{
    if (!g_updating) return;
    *flag = true;
    vTaskSuspend(nullptr);
}
static void stop_for_update(void)
{
    g_updating = true;
    for (int i = 0; i < 800 && !(g_cap_parked && g_det_parked && !g_clients); i++) vTaskDelay(pdMS_TO_TICKS(10));
    if (g_cap_parked && g_cam_ok) esp_camera_deinit();
}
static SemaphoreHandle_t g_sensor_mux;        // one task at a time talks to the camera's registers
static CamModule g_module;                    // what the detected camera can do
static const CamBoard *g_board = nullptr;     // the wiring that worked
static const char *g_sensor = "none";
static CamNight g_night;
static int g_day_ceiling = 0, g_light = 0;
static bool g_raw = false;                    // camera without JPEG: compressed here
static jpeg_enc_handle_t g_enc = nullptr;
static uint8_t *g_enc_buf = nullptr;
static int g_enc_cap = 0;

static bool camera_works(void) { return c_cap >= 20; }
// The Pi's address was saved by the first firmware's pairing. Without one, everybody counts as the Pi until the
// first update key has been handed over.
static bool from_pi(httpd_req_t *req)
{
    if (!g_hub_ip[0]) return true;
    struct sockaddr_in6 a; socklen_t n = sizeof a;
    if (getpeername(httpd_req_to_sockfd(req), (struct sockaddr *)&a, &n)) return false;
    char ip[16];
    const uint8_t *b = a.sin6_family == AF_INET6 ? (const uint8_t *)&a.sin6_addr + 12
                                                 : (const uint8_t *)&((struct sockaddr_in *)&a)->sin_addr;
    snprintf(ip, sizeof ip, "%u.%u.%u.%u", b[0], b[1], b[2], b[3]);
    if (strcmp(ip, g_hub_ip)) return false;
    wn_pi_seen();
    return true;
}

static const char *fs_name(framesize_t f)
{
    switch (f) {
    case FRAMESIZE_QVGA: return "QVGA"; case FRAMESIZE_CIF: return "CIF"; case FRAMESIZE_HVGA: return "HVGA";
    case FRAMESIZE_VGA: return "VGA"; case FRAMESIZE_SVGA: return "SVGA"; case FRAMESIZE_XGA: return "XGA";
    case FRAMESIZE_HD: return "HD"; case FRAMESIZE_SXGA: return "SXGA"; case FRAMESIZE_UXGA: return "UXGA";
    case FRAMESIZE_FHD: return "FHD"; case FRAMESIZE_QXGA: return "QXGA"; default: return "?";
    }
}
static framesize_t fs_from(const char *s)
{
    const framesize_t all[] = { FRAMESIZE_QVGA, FRAMESIZE_CIF, FRAMESIZE_HVGA, FRAMESIZE_VGA, FRAMESIZE_SVGA,
                                FRAMESIZE_XGA, FRAMESIZE_HD, FRAMESIZE_SXGA, FRAMESIZE_UXGA, FRAMESIZE_FHD,
                                FRAMESIZE_QXGA };
    for (framesize_t f : all) if (!strcasecmp(s, fs_name(f))) return f;
    return g_fs;
}

// Sends all picture settings to the sensor.
static void apply_look(void)
{
    CamModule m = g_module;
    if (m.pid == OV3660_PID) { m.contrast = g_con; m.saturation = g_sat; m.ae_day = g_ae; }   // tuned with /set
    xSemaphoreTake(g_sensor_mux, portMAX_DELAY);
    sensor_t *s = esp_camera_sensor_get();     // null while the camera restarts
    if (s) cam_apply(s, m, g_look, g_night.on, &g_day_ceiling);
    xSemaphoreGive(g_sensor_mux);
}

static void encoder_stop(void)
{
    if (g_enc) { jpeg_enc_close(g_enc); g_enc = nullptr; }
    heap_caps_free(g_enc_buf); g_enc_buf = nullptr;
}

static bool encoder_start(int w, int h)
{
    jpeg_enc_config_t e = DEFAULT_JPEG_ENC_CONFIG();
    e.width = w; e.height = h;
    e.quality = cam_limit(100 - g_q, 40, 90);  // our scale: 10 = best, 63 = worst
    if (jpeg_enc_open(&e, &g_enc) != JPEG_ERR_OK) { g_enc = nullptr; return false; }
    g_enc_cap = w * h;
    g_enc_buf = (uint8_t *)heap_caps_aligned_alloc(16, g_enc_cap, MALLOC_CAP_SPIRAM);
    return g_enc_buf != nullptr;
}

// Right after the driver has set up the OV3660 for JPEG. Never change this while pictures are being taken: on 2026-12-27
// the board stopped answering when the clock was changed for the sixth time.
static void sensor_clock(void)
{
    sensor_t *s = esp_camera_sensor_get();
    if (!s || s->id.PID != OV3660_PID || !s->set_pll || !s->set_reg) return;
    // clock = crystal * multiplier / 12 with these dividers, which are the driver's own
    s->set_pll(s, 0, cam_limit(g_clock * 12 / g_xclk_mhz, 12, 30), 1, 0, 3, 0, 1, g_out);
    if (!s->status.binning) return;              // above 1024x768 all columns are read: that needs the driver's line
    s->set_reg(s, 0x380C, 0xFF, g_line >> 8);
    s->set_reg(s, 0x380D, 0xFF, g_line & 0xFF);
}

static bool cam_try(const CamBoard &board, bool raw)
{
    camera_config_t c = {};
    cam_set_pins(&c, board);
    c.xclk_freq_hz = g_xclk_mhz * 1000000;
    c.ledc_timer = LEDC_TIMER_0; c.ledc_channel = LEDC_CHANNEL_0;
    c.pixel_format = raw ? PIXFORMAT_YUV422 : PIXFORMAT_JPEG;
    c.frame_size = raw && g_fs > FRAMESIZE_VGA ? FRAMESIZE_VGA : g_fs;   // bigger raw pictures are too slow to compress
    c.jpeg_quality = g_q;
    c.fb_count = raw ? 2 : g_fb;
    c.fb_location = CAMERA_FB_IN_PSRAM;
    c.grab_mode = CAMERA_GRAB_LATEST;
    esp_err_t e = esp_camera_init(&c);
    if (e != ESP_OK) { ESP_LOGW(TAG, "%s, %s: %s", board.name, raw ? "raw" : "JPEG", esp_err_to_name(e)); return false; }
    if (!raw) sensor_clock();
    // Prove that it really delivers pictures.
    camera_fb_t *fb = nullptr;
    for (int i = 0; i < 2 && !fb; i++) fb = esp_camera_fb_get();
    bool ok = fb && fb->len;
    if (ok && raw) ok = encoder_start(fb->width, fb->height);
    if (fb) esp_camera_fb_return(fb);
    if (!ok) { encoder_stop(); esp_camera_deinit(); }
    return ok;
}

static bool cam_start(void)
{
    int n;
    const CamBoard *boards = cam_boards(&n);
    bool ok = false;
    // A wiring that has worked is kept: a loose camera must not make us drive the pins of another board.
    for (int t = 0; g_board && t < 2 && !ok; t++) {
        const bool raw = t ? !g_raw : g_raw;
        if ((ok = cam_try(*g_board, raw))) g_raw = raw;
    }
    // The wiring that worked last time, or the one chosen while setting up the camera, comes first.
    char known[40] = "";
    nvs_handle_t nh;
    if (!g_board && nvs_open("board", NVS_READONLY, &nh) == ESP_OK) {
        size_t l = sizeof known;
        if (nvs_get_str(nh, "name", known, &l) != ESP_OK) known[0] = 0;
        nvs_close(nh);
    }
    const bool searched = !g_board;
    for (int i = 0; i < n && !g_board; i++)
        for (int raw = 0; raw < 2 && !g_board && !strcmp(known, boards[i].name); raw++)
            if (cam_try(boards[i], raw)) { g_board = &boards[i]; g_raw = raw; ok = true; }
    for (int i = 0; i < n && !g_board; i++)
        for (int raw = 0; raw < 2 && !g_board; raw++)
            if (cam_try(boards[i], raw)) { g_board = &boards[i]; g_raw = raw; ok = true; }
    if (!ok) { ESP_LOGE(TAG, "no camera found"); return false; }
    if (searched && strcmp(known, g_board->name) && nvs_open("board", NVS_READWRITE, &nh) == ESP_OK) {
        nvs_set_str(nh, "name", g_board->name);
        nvs_commit(nh); nvs_close(nh);
    }
    sensor_t *s = esp_camera_sensor_get();
    camera_sensor_info_t *info = esp_camera_sensor_get_info(&s->id);
    g_sensor = info ? info->name : "unknown";
    g_module = cam_module(s->id.PID);
    g_day_ceiling = 0;
    apply_look();
    printf("CAM %s on %s, PID 0x%04x %s %s q%d xclk %d MHz fb %d sat %d con %d ae %d\n", g_sensor, g_board->name, s->id.PID,
           g_raw ? "raw" : "JPEG", fs_name(g_fs), g_q, g_xclk_mhz, g_fb, g_sat, g_con, g_ae);
    return true;
}

// Called about once a second with the brightness of the picture.
static void night_check(int light)
{
    static int64_t last = 0;
    const int64_t now = esp_timer_get_time();
    if (now - last < 1000000 || !g_cam_ok || g_reinit) return;
    last = now;
    g_light = light;
    int gain = 0;
    if (g_module.gain) {
        xSemaphoreTake(g_sensor_mux, portMAX_DELAY);
        sensor_t *s = esp_camera_sensor_get();
        if (s) gain = s->get_reg(s, 0x350A, 0xFFFF) & 0x3FF;
        xSemaphoreGive(g_sensor_mux);
    }
    if (!cam_night_step(&g_night, g_module, g_night_mode, gain, g_day_ceiling, light, now / 1000)) return;
    printf("NIGHT %s\n", g_night.on ? "on" : "off");
    apply_look();
}

// ---- damaged pictures ----
// Now and then the camera driver writes two pictures into one. Such a picture is dropped, see jpeg_check.h.
static PictureFilter *g_filter = nullptr;    // in PSRAM: internal memory is short
static float g_check_ms = 0;                 // how long the last check took

// What the camera's interrupts report, before the driver works on it: ends of a picture, and pieces of 1 KB.
static volatile uint32_t c_vsync = 0, c_pieces = 0;
extern "C" void __real_ll_cam_send_event(void *cam, int event, BaseType_t *woken);
extern "C" void IRAM_ATTR __wrap_ll_cam_send_event(void *cam, int event, BaseType_t *woken)
{
    if (event) c_vsync = c_vsync + 1; else c_pieces = c_pieces + 1;    // CAM_VSYNC_EVENT = 1, CAM_IN_SUC_EOF_EVENT = 0
    __real_ll_cam_send_event(cam, event, woken);
}

struct Kept {                                 // a copy of a picture, in g_mux
    uint8_t *data = nullptr; size_t len = 0, cap = 0;
    void keep(const uint8_t *d, size_t n) {
        if (n > cap) {
            heap_caps_free(data);
            data = (uint8_t *)heap_caps_malloc(n + 16 * 1024, MALLOC_CAP_SPIRAM);
            cap = data ? n + 16 * 1024 : 0;
        }
        len = data ? n : 0;
        if (len) memcpy(data, d, n);
    }
};
static Kept g_bad, g_before;

static bool picture_good(const uint8_t *data, size_t len)
{
    if (!g_filter) {
        void *p = heap_caps_malloc(sizeof(PictureFilter), MALLOC_CAP_SPIRAM);
        if (!p) return true;
        g_filter = new (p) PictureFilter();
    }
    const uint32_t before = g_filter->checked;
    const int64_t t = esp_timer_get_time();
    const bool good = g_filter->good(data, len);
    if (g_filter->checked != before) g_check_ms = (esp_timer_get_time() - t) / 1000.0f;
    if (!good) {                                 // keep it and the good one before it, for /capture?bad=1 and ?before=1
        printf("BAD picture dropped, %u bytes\n", (unsigned)len);
        xSemaphoreTake(g_mux, portMAX_DELAY);
        g_bad.keep(data, len);
        if (g_cur >= 0) g_before.keep(g_jpg[g_cur], g_jpg_len[g_cur]);
        xSemaphoreGive(g_mux);
    }
    return good;
}

// ---- capture task (core 0): newest frame into g_jpg ----
static void store_frame(const uint8_t *data, size_t len, int w, int h)
{
    xSemaphoreTake(g_mux, portMAX_DELAY);
    int nxt = g_cur < 0 ? 0 : 1 - g_cur;
    if (len > g_jpg_cap) {
        size_t cap = len + 64 * 1024;
        uint8_t *a = (uint8_t *)heap_caps_realloc(g_jpg[0], cap, MALLOC_CAP_SPIRAM);
        if (a) g_jpg[0] = a;
        uint8_t *b = (uint8_t *)heap_caps_realloc(g_jpg[1], cap, MALLOC_CAP_SPIRAM);
        if (b) g_jpg[1] = b;
        if (a && b) g_jpg_cap = cap;
        if (!a || !b) g_cur = -1;   // a buffer may have moved or failed: drop the old frame
        nxt = 0;
    }
    if (len <= g_jpg_cap) {
        memcpy(g_jpg[nxt], data, len);
        g_jpg_len[nxt] = len;
        g_cur = nxt; g_w = w; g_h = h;
        g_seq++;
        c_cap++; c_last_bytes = len;
    }
    xSemaphoreGive(g_mux);
}

static void cap_task(void *)
{
    while (1) {
        park_for_update(&g_cap_parked);
        if (g_reinit || !g_cam_ok) {
            if (g_cam_ok) {
                xSemaphoreTake(g_sensor_mux, portMAX_DELAY);
                g_cam_ok = false;
                esp_camera_deinit();
                xSemaphoreGive(g_sensor_mux);
                encoder_stop();
            }
            g_cam_ok = cam_start();
            g_reinit = false;
            if (g_filter) g_filter->restart();
            if (!g_cam_ok) { vTaskDelay(pdMS_TO_TICKS(1000)); continue; }
        }
        camera_fb_t *fb = esp_camera_fb_get();
        if (!fb) { c_cap_fail++; continue; }
        if (!g_raw) {
            if (picture_good(fb->buf, fb->len)) store_frame(fb->buf, fb->len, fb->width, fb->height);
        }
        else {
            int n = 0;
            if (jpeg_enc_process(g_enc, fb->buf, fb->len, g_enc_buf, g_enc_cap, &n) == JPEG_ERR_OK && n > 0)
                store_frame(g_enc_buf, n, fb->width, fb->height);
            else c_cap_fail++;
        }
        esp_camera_fb_return(fb);
    }
}

// Copy the newest frame if it is newer than *seq. Returns its length, or 0.
// room: bytes to leave free in front of the picture
static size_t take_frame(uint32_t *seq, uint8_t **buf, size_t *cap, uint16_t *w, uint16_t *h, size_t room = 0)
{
    size_t n = 0;
    xSemaphoreTake(g_mux, portMAX_DELAY);
    if (g_cur >= 0 && g_seq != *seq) {
        n = g_jpg_len[g_cur];
        if (room + n > *cap) {
            uint8_t *p = (uint8_t *)heap_caps_realloc(*buf, room + n + 64 * 1024, MALLOC_CAP_SPIRAM);
            if (p) { *buf = p; *cap = room + n + 64 * 1024; } else n = 0;
        }
        if (n) { memcpy(*buf + room, g_jpg[g_cur], n); *seq = g_seq; if (w) *w = g_w; if (h) *h = g_h; }
    }
    xSemaphoreGive(g_mux);
    return n;
}

// ---- detection poster: sends the newest person detection to the hub, never blocks detection ----
static void post_task(void *)
{
    char url[96], body[768];
    while (1) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        if (!g_hub_ip[0]) continue;
        xSemaphoreTake(g_mux, portMAX_DELAY);
        strlcpy(body, g_post_body, sizeof body);
        xSemaphoreGive(g_mux);
        snprintf(url, sizeof url, "http://%s:%d/api/v1/detections", g_hub_ip, g_hub_port);
        esp_http_client_config_t hc = {};
        hc.url = url; hc.method = HTTP_METHOD_POST; hc.timeout_ms = 1500;
        esp_http_client_handle_t cl = esp_http_client_init(&hc);
        esp_http_client_set_header(cl, "Content-Type", "application/json");
        esp_http_client_set_post_field(cl, body, strlen(body));
        if (esp_http_client_perform(cl) == ESP_OK && esp_http_client_get_status_code(cl) == 200) c_post_ok++;
        else c_post_fail++;
        esp_http_client_cleanup(cl);
    }
}

// ---- detection task (core 1) ----
// The highest score of the last 30 to 60 s, also below the limit g_score: shows how close a person was to being reported.
static float det_best(float add = -1)
{
    static float now = 0, before = 0;
    static int64_t since = 0;
    const int64_t t = esp_timer_get_time();
    if (t - since > 30000000) { before = t - since > 60000000 ? 0 : now; now = 0; since = t; }
    if (add > now) now = add;
    return now > before ? now : before;
}

// A picture for the detection from outside, see detect_handler. One at a time.
static uint8_t *g_test = nullptr;             // in g_mux
static size_t g_test_len = 0;
static char g_test_out[900];
static SemaphoreHandle_t g_test_done;
static size_t test_take(uint8_t **test, uint16_t *w, uint16_t *h)
{
    xSemaphoreTake(g_mux, portMAX_DELAY);
    *test = g_test; g_test = nullptr;
    const size_t n = g_test_len;
    xSemaphoreGive(g_mux);
    if (*test && (!jpeg_size(*test, n, w, h) || *w < 64 || *h < 64 || *w > 2560 || *h > 2560 || (*w | *h) % 8)) *w = 0;
    return n;
}
static void test_answer(uint8_t **test, const char *out)
{
    strlcpy(g_test_out, out, sizeof g_test_out);
    heap_caps_free(*test); *test = nullptr;
    xSemaphoreGive(g_test_done);
}

static void det_task(void *)
{
#if BUILD_DETECT
    HumanFaceDetect *face = nullptr;
    PedestrianDetect *ped = nullptr;
#endif
    uint8_t *jb = nullptr, *rgb = nullptr; size_t jcap = 0, rgb_cap = 0;
    uint32_t seq = 0, seen = 0;
    uint8_t *test = nullptr;                          // a picture from /detect instead of one from the camera
    while (1) {
        park_for_update(&g_det_parked);
        if (test) test_answer(&test, "{\"ok\":false,\"error\":\"the picture could not be read\"}");      // came back here early
        int det = g_det;
        uint16_t w = 0, h = 0;
        size_t n = test_take(&test, &w, &h);
        if (test) { if (!w) continue; if (!det) det = 2; }
        else {
            if (!det) vTaskDelay(pdMS_TO_TICKS(1000));    // still watch the light for night mode
            n = take_frame(&seq, &jb, &jcap, &w, &h);
            if (!n) { vTaskDelay(pdMS_TO_TICKS(2)); continue; }
            int every = g_every < 1 ? 1 : g_every;
            if (det && ++seen % every) continue;
        }
        int ds = g_dscale >= 8 ? 8 : g_dscale >= 4 ? 4 : g_dscale >= 2 ? 2 : 1;
        // esp_new_jpeg (SIMD decoder, as esp-dl uses) scaled to w/ds x h/ds; sizes must be multiples of 8.
        int ow = (w / ds) & ~7, oh = (h / ds) & ~7;
        size_t need = (size_t)ow * oh * 3;
        if (need > rgb_cap) {
            heap_caps_free(rgb);
            rgb = (uint8_t *)heap_caps_aligned_alloc(16, need, MALLOC_CAP_SPIRAM); rgb_cap = rgb ? need : 0;
            if (!rgb) { if (!test) c_det_err++; continue; }
        }
        int64_t t0 = esp_timer_get_time();
        jpeg_dec_config_t jcfg = {};
        jcfg.output_type = JPEG_PIXEL_FORMAT_RGB888;
        if (ds > 1) { jcfg.scale.width = ow; jcfg.scale.height = oh; }
        jcfg.rotate = JPEG_ROTATE_0D;
        jpeg_dec_handle_t jd = nullptr;
        if (jpeg_dec_open(&jcfg, &jd) != JPEG_ERR_OK) { if (!test) c_det_err++; continue; }
        jpeg_dec_io_t io = {};
        io.inbuf = test ? test : jb; io.inbuf_len = n;
        jpeg_dec_header_info_t hi = {};
        bool ok = jpeg_dec_parse_header(jd, &io, &hi) == JPEG_ERR_OK;
        if (ok) { io.outbuf = rgb; ok = jpeg_dec_process(jd, &io) == JPEG_ERR_OK; }
        jpeg_dec_close(jd);
        if (!ok) { if (!test) c_det_err++; continue; }
        struct { uint16_t width, height; } jo = { (uint16_t)(ds > 1 ? ow : hi.width), (uint16_t)(ds > 1 ? oh : hi.height) };
        int64_t t1 = esp_timer_get_time();
        if (!test) {
            uint32_t light = 0, px = 0;
            for (size_t i = 1; i < (size_t)jo.width * jo.height * 3; i += 3 * 61, px++) light += rgb[i];   // green stands for brightness
            if (px) night_check(light / px);
        }
        if (!det) continue;
#if BUILD_DETECT
        dl::image::img_t img;
        img.data = rgb; img.width = jo.width; img.height = jo.height;
        img.pix_type = g_bgr ? dl::image::DL_IMAGE_PIX_TYPE_BGR888 : dl::image::DL_IMAGE_PIX_TYPE_RGB888;
        std::list<dl::detect::result_t> *res;
        if (det == 1) {
            if (ped) { delete ped; ped = nullptr; }
            if (!face) face = new HumanFaceDetect();
            res = &face->run(img);
        } else {
            if (face) { delete face; face = nullptr; }
            if (!ped) { ped = new PedestrianDetect(); ped->set_score_thr(LOW_SCORE / 100.0f); }
            res = &ped->run(img);
        }
        int64_t t2 = esp_timer_get_time();
        if (test) {
            char out[900]; int o = snprintf(out, sizeof out, "{\"ok\":true,\"w\":%u,\"h\":%u,\"decode_ms\":%.1f,\"det_ms\":%.1f,\"det_score\":%d,\"boxes\":[",
                                            w, h, (t1 - t0) / 1000.0f, (t2 - t1) / 1000.0f, g_score);
            int k = 0;
            for (auto &r : *res) {
                if (o > (int)sizeof out - 80 || r.box.size() < 4) break;
                o += snprintf(out + o, sizeof out - o, "%s{\"score\":%.2f,\"box\":[%d,%d,%d,%d]}", k++ ? "," : "",
                              r.score, r.box[0] * ds, r.box[1] * ds, r.box[2] * ds, r.box[3] * ds);
            }
            snprintf(out + o, sizeof out - o, "]}");
            test_answer(&test, out);
            continue;
        }
        if (det == 2) {                               // the model reports from LOW_SCORE on, to see how close it was
            float best = 0;
            for (auto &r : *res) if (r.score > best) best = r.score;
            det_best(best);
            res->remove_if([](const dl::detect::result_t &r) { return r.score * 100 < g_score; });
        }
        last_decode_ms = (t1 - t0) / 1000.0f; last_det_ms = (t2 - t1) / 1000.0f;
        c_det_runs++;
        char js[512]; int o = snprintf(js, sizeof js, "[");
        for (auto &r : *res) {
            if (o > (int)sizeof js - 80 || r.box.size() < 4) break;
            o += snprintf(js + o, sizeof js - o, "%s{\"score\":%.2f,\"box\":[%d,%d,%d,%d]}", o > 1 ? "," : "",
                          r.score, r.box[0] * ds, r.box[1] * ds, r.box[2] * ds, r.box[3] * ds);
        }
        snprintf(js + o, sizeof js - o, "]");
        if (!res->empty() && det == 2 && g_post_task) {
            char pb[768]; int po = snprintf(pb, sizeof pb,
                "{\"camera\":\"%s\",\"engine\":\"esp32\",\"iw\":%u,\"ih\":%u,\"inference_ms\":%.0f,\"detections\":[",
                g_id, w, h, last_det_ms);
            int k = 0;
            for (auto &r : *res) {
                if (po > (int)sizeof pb - 120 || r.box.size() < 4) break;
                po += snprintf(pb + po, sizeof pb - po, "%s{\"label\":\"person\",\"conf\":%.2f,\"x\":%d,\"y\":%d,\"w\":%d,\"h\":%d}",
                               k++ ? "," : "", r.score, r.box[0] * ds, r.box[1] * ds, (r.box[2] - r.box[0]) * ds,
                               (r.box[3] - r.box[1]) * ds);
            }
            snprintf(pb + po, sizeof pb - po, "]}");
            xSemaphoreTake(g_mux, portMAX_DELAY);
            strlcpy(g_post_body, pb, sizeof g_post_body);
            xSemaphoreGive(g_mux);
            xTaskNotifyGive(g_post_task);
        }
        if (!res->empty()) {
            c_det_hits++;
            printf("DET %s %u found: %s\n", det == 1 ? "face" : "person", (unsigned)res->size(), js);
        }
        xSemaphoreTake(g_mux, portMAX_DELAY);
        strlcpy(g_det_json, js, sizeof g_det_json);
        xSemaphoreGive(g_mux);
#endif
    }
}

// ---- HTTP ----
#define BOUNDARY "123456789000000000000987654321"
static uint32_t c_sent_bytes = 0, c_send_us = 0;   // sent to the streams, and the time spent waiting for the network
static uint32_t g_send_since = 0;                  // start of the sending that is going on now, 0 = none
static uint32_t send_us(void)                      // c_send_us including the sending that is going on now
{
    const uint32_t since = g_send_since;
    return c_send_us + (since ? (uint32_t)esp_timer_get_time() - since : 0);
}

// Changes how many packets a stream may have under way. More than Wi-Fi can queue (static plus cached TX buffers in
// sdkconfig.defaults) only makes pictures older. `now` is the present allowance; returns the new one, which gets to a
// lower number step by step, because only the part that is free at the moment can be taken away.
struct SendPackets { tcpip_api_call_data call; int fd, change; };
static err_t send_packets_cb(tcpip_api_call_data *c)          // runs where the connection may be touched
{
    SendPackets *p = (SendPackets *)c;
    lwip_sock *sk = lwip_socket_dbg_get_socket(p->fd);
    tcp_pcb *pcb = sk && sk->conn && NETCONNTYPE_GROUP(netconn_type(sk->conn)) == NETCONN_TCP ? sk->conn->pcb.tcp : nullptr;
    const int unused = pcb ? pcb->snd_buf / TCP_MSS : 0;
    if (!pcb) p->change = 0;
    else if (p->change < -unused) p->change = -unused;
    if (p->change) pcb->snd_buf += p->change * TCP_MSS;
    return ERR_OK;
}
static int set_send_packets(int fd, int now, int want)
{
    SendPackets p = {};
    p.fd = fd; p.change = want - now;
    return tcpip_api_call(send_packets_cb, &p.call) == ERR_OK ? now + p.change : now;
}

static bool send_all(int fd, const uint8_t *p, size_t n)
{
    g_send_since = (uint32_t)esp_timer_get_time() | 1;
    while (n) {
        const int k = send(fd, p, n, 0);               // waits at most send_wait_timeout
        if (k <= 0) break;
        p += k; n -= k;
        c_sent_bytes += k;
    }
    c_send_us = send_us();
    g_send_since = 0;
    return !n;
}

static esp_err_t stream_handler(httpd_req_t *req)
{
    // Written straight to the connection, one block per picture: the server's chunked sending makes six small pieces of it.
    static const char HEAD[] = "HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace;boundary=" BOUNDARY "\r\n"
                               "Access-Control-Allow-Origin: *\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
    const size_t ROOM = 128;
    const int fd = httpd_req_to_sockfd(req);
    uint8_t *buf = nullptr; size_t cap = 0; uint32_t seq = 0;
    char hdr[ROOM];
    int packets = TCP_SND_BUF / TCP_MSS, video = 0;
    from_pi(req);                                    // anyone may watch, but the Pi's recorder counts for wifi_networks.h
    bool ok = send_all(fd, (const uint8_t *)HEAD, sizeof HEAD - 1);
    g_clients++;
    int64_t next = 0;
    while (ok && !g_updating) {
        const int64_t now = esp_timer_get_time();
        if (now < next) { vTaskDelay(pdMS_TO_TICKS(2)); continue; }
        size_t n = take_frame(&seq, &buf, &cap, nullptr, nullptr, ROOM);
        if (!n) { vTaskDelay(pdMS_TO_TICKS(2)); continue; }
        // The camera's rhythm and the limit never match exactly: a picture may be a third of a step early.
        const int64_t step = 1000000 / g_fps;
        next = (next && now - next < step ? next : now - step / 3) + step;
        if (packets != g_packets) packets = set_send_packets(fd, packets, g_packets);
        if (video != g_video) {
            video = g_video;
            const int tos = video ? 4 << 5 : 0;        // IP precedence 4 = video, see ESP-IDF's Wi-Fi guide (QoS)
            setsockopt(fd, IPPROTO_IP, IP_TOS, &tos, sizeof tos);
        }
        const int hl = snprintf(hdr, sizeof hdr, "\r\n--" BOUNDARY "\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n",
                                (unsigned)n);
        uint8_t *p = buf + ROOM - hl;                  // the header goes directly in front of the picture
        memcpy(p, hdr, hl);
        const size_t all = hl + n, tail = all % TCP_MSS;
        // Full packets for the body, then push out the rest at once.
        int nodelay = 0;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof nodelay);
        ok = send_all(fd, p, all - tail);
        nodelay = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof nodelay);
        if (ok && tail) ok = send_all(fd, p + all - tail, tail);
        if (ok) c_sent++;
    }
    g_clients--;
    free(buf);
    return ESP_FAIL;                                   // tells the server to close this connection
}

static esp_err_t send_json(httpd_req_t *req, const char *text, const char *status = "200 OK")
{
    httpd_resp_set_status(req, status);
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_sendstr(req, text);
}

static esp_err_t capture_handler(httpd_req_t *req)
{
    uint8_t *buf = nullptr; size_t cap = 0; uint32_t seq = 0;
    size_t n = 0;
    char q[24], v[4], nr[12];
    if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK) {
        // The last picture that was dropped as damaged, or the good one before it. X-Bad: how many were dropped until then.
        const Kept *k = httpd_query_key_value(q, "bad", v, sizeof v) == ESP_OK ? &g_bad :
                        httpd_query_key_value(q, "before", v, sizeof v) == ESP_OK ? &g_before : nullptr;
        if (k) {
            xSemaphoreTake(g_mux, portMAX_DELAY);
            if (k->len && (buf = (uint8_t *)heap_caps_malloc(k->len, MALLOC_CAP_SPIRAM))) memcpy(buf, k->data, n = k->len);
            snprintf(nr, sizeof nr, "%lu", (unsigned long)(g_filter ? g_filter->bad : 0));
            xSemaphoreGive(g_mux);
            if (!n) return send_json(req, "{\"ok\":false,\"error\":\"none dropped so far\"}", "404 Not Found");
            httpd_resp_set_hdr(req, "X-Bad", nr);
        }
    }
    for (int i = 0; i < 400 && !n; i++) { n = take_frame(&seq, &buf, &cap, nullptr, nullptr); if (!n) vTaskDelay(pdMS_TO_TICKS(5)); }
    if (!n) { httpd_resp_send_500(req); return ESP_FAIL; }
    httpd_resp_set_type(req, "image/jpeg");
    httpd_resp_send(req, (const char *)buf, n);
    free(buf);
    return ESP_OK;
}

static uint32_t c_wifi_down = 0;            // connections to the router lost since the start
static int g_wifi_reason = 0;               // why the last one was lost (wifi_err_reason_t)
static volatile bool g_wifi_up = false;
static volatile bool g_try_watchdog = false;
static const char *g_restart_why = "";      // when the firmware itself restarted the board, see link_watch
static uint32_t g_starts = 0;               // since the first upload of s3-2.1, see remember_start
static char g_last_starts[160] = "";
static const char *wifi_mode(void)          // what was agreed with the router
{
    wifi_phy_mode_t m;
    if (esp_wifi_sta_get_negotiated_phymode(&m) != ESP_OK) return "";
    switch (m) {
    case WIFI_PHY_MODE_LR:   return "LR";
    case WIFI_PHY_MODE_11B:  return "b";
    case WIFI_PHY_MODE_11G:  return "g";
    case WIFI_PHY_MODE_HT20: return "n 20 MHz";
    case WIFI_PHY_MODE_HT40: return "n 40 MHz";
    default:                 return "?";
    }
}

static uint32_t s_last_cap = 0, s_last_sent = 0, s_last_det = 0, s_last_bytes = 0, s_last_wait = 0;
static int64_t s_last_t = 0;
static esp_err_t status_handler(httpd_req_t *req)
{
    int64_t now = esp_timer_get_time();
    float dt = s_last_t ? (now - s_last_t) / 1e6f : 0;
    float fc = dt > 0 ? (c_cap - s_last_cap) / dt : 0, fsent = dt > 0 ? (c_sent - s_last_sent) / dt : 0;
    float fd = dt > 0 ? (c_det_runs - s_last_det) / dt : 0;
    // send_kBps: how fast the pictures leave. send_wait: part of the time that sending waited for Wi-Fi, in percent;
    // near 100 with few pictures sent means that the connection is the bottleneck, not the camera.
    const uint32_t waited = send_us();
    const float kbps = dt > 0 ? (c_sent_bytes - s_last_bytes) / dt / 1000 : 0;
    const float wait = dt > 0 ? cam_limit((int)((int32_t)(waited - s_last_wait) / dt / 10000), 0, 100) : 0;
    s_last_bytes = c_sent_bytes; s_last_wait = waited;
    s_last_t = now; s_last_cap = c_cap; s_last_sent = c_sent; s_last_det = c_det_runs;
    sensor_t *s = g_cam_ok ? esp_camera_sensor_get() : nullptr;
    char det[512];
    xSemaphoreTake(g_mux, portMAX_DELAY);
    strlcpy(det, g_det_json, sizeof det);
    uint16_t w = g_w, h = g_h;
    xSemaphoreGive(g_mux);
    int rssi = 0;
    esp_wifi_sta_get_rssi(&rssi);
    uint8_t channel = 0; wifi_second_chan_t second = WIFI_SECOND_CHAN_NONE;
    esp_wifi_get_channel(&channel, &second);
    const size_t max = 3900;                    // the Pi reads up to 4096
    char *out = (char *)malloc(max);
    if (!out) { httpd_resp_send_500(req); return ESP_FAIL; }
    int n = snprintf(out, max,
        "{\"id\":\"%s\",\"fw\":\"" FW_VERSION "\",\"board\":\"%s\",\"chip\":\"ESP32-S3\",\"sensor\":\"%s\",\"rssi\":%d,"
        "\"fps_camera\":%.1f,\"fps_sent\":%.1f,\"jpeg_kb\":%.1f,\"night\":%s,\"gain\":%d,\"light\":%d,\"free_heap\":%u,\"uptime_s\":%lld,"
        "\"wifi\":\"%s\",\"channel\":%u,\"wifi_down\":%lu,\"wifi_reason\":%d,\"send_kBps\":%.0f,\"send_wait\":%.0f,\"packets\":%d,\"video\":%d,"
        "\"reset_reason\":%d,\"restart_why\":\"%s\",\"starts\":%lu,\"last_starts\":\"%s\",\"min_heap\":%u,\"max_block\":%u,"
        "\"size\":\"%s\",\"w\":%u,\"h\":%u,\"q\":%d,\"xclk\":%d,\"clock\":%d,\"line\":%d,\"out\":%d,\"fb\":%d,\"cap_fps\":%.2f,\"sent_fps\":%.2f,"
        "\"frames\":%lu,\"sent\":%lu,\"cap_fail\":%lu,\"bytes\":%lu,\"clients\":%d,"
        "\"bad\":%lu,\"bad_size\":%lu,\"filter\":%d,\"gave_up\":%lu,\"checked\":%lu,\"check_ms\":%.1f,\"vsync\":%lu,\"pieces\":%lu,"
        "\"det\":%d,\"every\":%d,\"dscale\":%d,\"bgr\":%d,\"det_runs\":%lu,\"det_hits\":%lu,\"det_err\":%lu,"
        "\"det_fps\":%.2f,\"decode_ms\":%.1f,\"det_ms\":%.1f,\"det_score\":%d,\"det_best\":%.2f,\"boxes\":%s,"
        "\"sat\":%d,\"con\":%d,\"bri\":%d,\"sharp\":%d,\"awb\":%d,\"awb_gain\":%d,\"wbmode\":%d,\"aec\":%d,"
        "\"aec2\":%d,\"ae_level\":%d,\"aec_value\":%d,\"agc\":%d,\"agc_gain\":%d,\"gainceiling\":%d,\"lenc\":%d,"
        "\"bpc\":%d,\"wpc\":%d,\"raw_gma\":%d,\"denoise\":%d,\"hmirror\":%d,\"vflip\":%d,"
        "\"hub\":\"%s:%d\",\"post_ok\":%lu,\"post_fail\":%lu,\"heap\":%u,\"psram\":%u,\"up_s\":%lld}",
        g_id, g_board ? g_board->name : "", g_sensor, rssi, fc, fsent, c_last_bytes / 1024.0f, g_night.on ? "true" : "false",
        g_night.gain, g_light, (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL), (long long)(now / 1000000),
        wifi_mode(), channel, (unsigned long)c_wifi_down, g_wifi_reason, kbps, wait, g_packets, g_video,
        (int)esp_reset_reason(), g_restart_why, (unsigned long)g_starts, g_last_starts,
        (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL),
        (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA),
        fs_name(g_fs), w, h, g_q, g_xclk_mhz, g_clock, g_line, g_out, g_fb, fc, fsent, (unsigned long)c_cap, (unsigned long)c_sent,
        (unsigned long)c_cap_fail, (unsigned long)c_last_bytes, g_clients, (unsigned long)(g_filter ? g_filter->bad : 0),
        (unsigned long)(g_filter ? g_filter->large : 0),
        g_filter && !g_filter->off, (unsigned long)(g_filter ? g_filter->gave_up : 0),
        (unsigned long)(g_filter ? g_filter->checked : 0), g_check_ms, (unsigned long)c_vsync, (unsigned long)c_pieces, g_det, g_every, g_dscale, g_bgr,
        (unsigned long)c_det_runs, (unsigned long)c_det_hits, (unsigned long)c_det_err, fd, last_decode_ms,
        last_det_ms, g_score, det_best(), det,
        s ? s->status.saturation : 0, s ? s->status.contrast : 0, s ? s->status.brightness : 0,
        s ? s->status.sharpness : 0, s ? s->status.awb : 0, s ? s->status.awb_gain : 0, s ? s->status.wb_mode : 0,
        s ? s->status.aec : 0, s ? s->status.aec2 : 0, s ? s->status.ae_level : 0, s ? s->status.aec_value : 0,
        s ? s->status.agc : 0, s ? s->status.agc_gain : 0, s ? s->status.gainceiling : 0, s ? s->status.lenc : 0,
        s ? s->status.bpc : 0, s ? s->status.wpc : 0, s ? s->status.raw_gma : 0, s ? s->status.denoise : 0,
        s ? s->status.hmirror : 0, s ? s->status.vflip : 0, g_hub_ip, g_hub_port, (unsigned long)c_post_ok,
        (unsigned long)c_post_fail,
        (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL), (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM),
        (long long)(now / 1000000));
    httpd_resp_set_type(req, "application/json");
    httpd_resp_send(req, out, n < max ? n : max - 1);
    free(out);
    return ESP_OK;
}

// /set?size=VGA&q=12&xclk=20&fb=3&clock=45&line=2150&out=10   restarts the camera; clock, line and out are for the OV3660, not saved
// /set?det=0|1|2&every=3&dscale=2&bgr=0&score=70
// /set?try_watchdog=1&save=0   stops the main loop for 5 minutes. The watchdog must reset the board after about 2.5.
// /set?sat=&con=&bri=&sharp=&denoise=&awb=&awb_gain=&wbmode=&aec=&aec2=&ae_level=&aec_value=&agc=&agc_gain=
//      &gainceiling=&lenc=&bpc=&wpc=&raw_gma=&hmirror=&vflip=&special=&reg=0xADDR:0xMASK:0xVAL
static bool query_int(const char *q, const char *key, int lo, int hi, int *val)
{
    char v[12];
    if (httpd_query_key_value(q, key, v, sizeof v) != ESP_OK || !v[0]) return false;
    const int n = cam_limit(atoi(v), lo, hi);
    if (n == *val) return false;
    *val = n;
    return true;
}

static esp_err_t set_handler(httpd_req_t *req)
{
    char q[512], v[32];
    if (httpd_req_get_url_query_str(req, q, sizeof q) != ESP_OK) q[0] = 0;
    bool restart = false;
    if (httpd_query_key_value(q, "size", v, sizeof v) == ESP_OK) { g_fs = fs_from(v); restart = true; }
    if (httpd_query_key_value(q, "q", v, sizeof v) == ESP_OK) { g_q = atoi(v); restart = true; }
    if (httpd_query_key_value(q, "xclk", v, sizeof v) == ESP_OK) { g_xclk_mhz = atoi(v); restart = true; }
    if (httpd_query_key_value(q, "fb", v, sizeof v) == ESP_OK) { g_fb = atoi(v); restart = true; }
    restart |= query_int(q, "clock", 20, 50, &g_clock);
    restart |= query_int(q, "line", 1600, 2600, &g_line);
    restart |= query_int(q, "out", 4, 20, &g_out);
    if (httpd_query_key_value(q, "det", v, sizeof v) == ESP_OK) { g_det = atoi(v); c_det_runs = c_det_hits = 0; }
    if (httpd_query_key_value(q, "every", v, sizeof v) == ESP_OK) g_every = atoi(v);
    if (httpd_query_key_value(q, "dscale", v, sizeof v) == ESP_OK) g_dscale = atoi(v);
    query_int(q, "score", LOW_SCORE, 95, &g_score);
    if (httpd_query_key_value(q, "bgr", v, sizeof v) == ESP_OK) g_bgr = atoi(v);
    if (httpd_query_key_value(q, "try_watchdog", v, sizeof v) == ESP_OK && atoi(v) == 1 && from_pi(req)) g_try_watchdog = true;
    if (restart) {
        g_reinit = true;
        for (int i = 0; i < 500 && g_reinit; i++) vTaskDelay(pdMS_TO_TICKS(10));
        c_cap = c_sent = 0;
    }
    xSemaphoreTake(g_sensor_mux, portMAX_DELAY);
    sensor_t *s = g_cam_ok ? esp_camera_sensor_get() : nullptr;
    if (s) {
        struct { const char *k; int (*f)(sensor_t *, int); } t[] = {
            {"sat", s->set_saturation}, {"con", s->set_contrast}, {"bri", s->set_brightness},
            {"sharp", s->set_sharpness}, {"denoise", s->set_denoise}, {"awb", s->set_whitebal},
            {"awb_gain", s->set_awb_gain}, {"wbmode", s->set_wb_mode}, {"aec", s->set_exposure_ctrl},
            {"aec2", s->set_aec2}, {"ae_level", s->set_ae_level}, {"aec_value", s->set_aec_value},
            {"agc", s->set_gain_ctrl}, {"agc_gain", s->set_agc_gain}, {"lenc", s->set_lenc},
            {"bpc", s->set_bpc}, {"wpc", s->set_wpc}, {"raw_gma", s->set_raw_gma},
            {"hmirror", s->set_hmirror}, {"vflip", s->set_vflip}, {"special", s->set_special_effect},
            {"dcw", s->set_dcw}, {"colorbar", s->set_colorbar},
        };
        for (auto &e : t)
            if (e.f && httpd_query_key_value(q, e.k, v, sizeof v) == ESP_OK) e.f(s, atoi(v));
        if (s->set_gainceiling && httpd_query_key_value(q, "gainceiling", v, sizeof v) == ESP_OK)
            s->set_gainceiling(s, (gainceiling_t)atoi(v));
        if (s->set_reg && httpd_query_key_value(q, "reg", v, sizeof v) == ESP_OK) {
            unsigned r, m, val;
            if (sscanf(v, "%x:%x:%x", &r, &m, &val) == 3) s->set_reg(s, r, m, val);
        }
    }
    xSemaphoreGive(g_sensor_mux);
    if (httpd_query_key_value(q, "sat", v, sizeof v) == ESP_OK) g_sat = atoi(v);
    if (httpd_query_key_value(q, "con", v, sizeof v) == ESP_OK) g_con = atoi(v);
    if (httpd_query_key_value(q, "ae_level", v, sizeof v) == ESP_OK) g_ae = atoi(v);
    // Not through the sensor's own names above: keep our base picture and the page's settings together.
    if (httpd_query_key_value(q, "sat", v, sizeof v) == ESP_OK || httpd_query_key_value(q, "con", v, sizeof v) == ESP_OK ||
        httpd_query_key_value(q, "ae_level", v, sizeof v) == ESP_OK) apply_look();
    if (httpd_query_key_value(q, "save", v, sizeof v) != ESP_OK || atoi(v) != 0) settings_save();  // save=0 to try without saving
    return status_handler(req);
}

// ---- the names the Pi page uses, as on the ESP32-CAM ----
static esp_err_t forbidden(httpd_req_t *req)
{
    return send_json(req, "{\"ok\":false,\"error\":\"only the paired Pi may do this\"}", "403 Forbidden");
}

static esp_err_t info_handler(httpd_req_t *req)
{
    char out[256];
    snprintf(out, sizeof out, "{\"type\":\"esp32cam\",\"id\":\"%s\",\"stream_port\":81,\"board\":\"%s\",\"sensor\":\"%s\",\"fw\":\"" FW_VERSION "\"}",
             g_id, g_board ? g_board->name : "", g_sensor);
    return send_json(req, out);
}

// GET /ai -> state, GET /ai?state=1|0 -> person detection on or off
static esp_err_t ai_handler(httpd_req_t *req)
{
    char q[32], v[8];
    if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK && httpd_query_key_value(q, "state", v, sizeof v) == ESP_OK) {
        if (!from_pi(req)) return forbidden(req);
        const int det = BUILD_DETECT && atoi(v) ? (g_det ? g_det : 2) : 0;
        if (det != g_det) { g_det = det; settings_save(); }
    }
    char out[64];
    snprintf(out, sizeof out, "{\"ai_enabled\":%s,\"model\":\"%s\"}", g_det ? "true" : "false", g_det == 1 ? "face" : "person");
    return send_json(req, out);
}


// GET /settings -> current values, GET /settings?framesize=VGA&brightness=1&... -> change and save them
static esp_err_t settings_handler(httpd_req_t *req)
{
    char q[256], v[12];
    if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK && q[0]) {
        if (!from_pi(req)) return forbidden(req);
        bool look = false, restart = false, other = false;
        if (httpd_query_key_value(q, "framesize", v, sizeof v) == ESP_OK && strcasecmp(v, fs_name(g_fs))) {
            const framesize_t f = fs_from(v);
            if (f == g_fs) return send_json(req, "{\"ok\":false,\"error\":\"unknown framesize\"}", "400 Bad Request");
            if (g_raw && f > FRAMESIZE_VGA) return send_json(req, "{\"ok\":false,\"error\":\"this camera has no JPEG: VGA is the largest size\"}", "400 Bad Request");
            g_fs = f; restart = true;
        }
        restart |= query_int(q, "quality", 10, 63, &g_q);
        other |= query_int(q, "fps", 1, 30, &g_fps);
        other |= query_int(q, "packets", 8, 44, &g_packets);
        other |= query_int(q, "video", 0, 1, &g_video);
        if (g_module.look) {
            other |= query_int(q, "night", 0, 2, &g_night_mode);
            look |= query_int(q, "brightness", -2, 2, &g_look.brightness);
            look |= query_int(q, "contrast", -2, 2, &g_look.contrast);
            look |= query_int(q, "saturation", -2, 2, &g_look.saturation);
        }
        if (g_module.detail) {
            look |= query_int(q, "sharpness", -2, 2, &g_look.sharpness);
            look |= query_int(q, "denoise", 0, 2, &g_look.denoise);
        }
        look |= query_int(q, "hmirror", 0, 1, &g_look.hmirror);
        look |= query_int(q, "vflip", 0, 1, &g_look.vflip);
        if (look || restart || other) settings_save();
        if (restart) g_reinit = true;                   // the camera starts again with everything, about a second
        else if (look) apply_look();
    }
    char out[512];
    int n = snprintf(out, sizeof out, "{\"ok\":true,\"board\":\"%s\",\"sensor\":\"%s\",\"framesize\":\"%s\",\"quality\":%d,\"fps\":%d,\"packets\":%d,\"video\":%d,\"hmirror\":%d,\"vflip\":%d",
                     g_board ? g_board->name : "", g_sensor, fs_name(g_fs), g_q, g_fps, g_packets, g_video, g_look.hmirror, g_look.vflip);
    // Only what this module can do: the Pi does the rest itself.
    if (g_module.look) n += snprintf(out + n, sizeof out - n, ",\"night\":%d,\"night_on\":%s,\"brightness\":%d,\"contrast\":%d,\"saturation\":%d",
                                     g_night_mode, g_night.on ? "true" : "false", g_look.brightness, g_look.contrast, g_look.saturation);
    if (g_module.detail) n += snprintf(out + n, sizeof out - n, ",\"sharpness\":%d,\"denoise\":%d", g_look.sharpness, g_look.denoise);
    snprintf(out + n, sizeof out - n, ",\"restarting\":false}");
    return send_json(req, out);
}

// POST /detect with a JPEG as body, only from the paired Pi: runs the person detection on it and answers with everything
// it saw, from a score of LOW_SCORE percent on. The camera's own pictures wait meanwhile. Nothing is kept or reported.
static esp_err_t detect_handler(httpd_req_t *req)
{
    if (!from_pi(req)) return send_json(req, "{\"ok\":false,\"error\":\"only the paired Pi may do this\"}", "403 Forbidden");
    if (!BUILD_DETECT) return send_json(req, "{\"ok\":false,\"error\":\"built without detection\"}", "501 Not Implemented");
    const size_t n = req->content_len;
    if (n < 100 || n > 400 * 1024) return send_json(req, "{\"ok\":false,\"error\":\"send a JPEG of up to 400 KB\"}", "400 Bad Request");
    uint8_t *buf = (uint8_t *)heap_caps_malloc(n, MALLOC_CAP_SPIRAM);
    if (!buf) return send_json(req, "{\"ok\":false,\"error\":\"no memory\"}", "503 Service Unavailable");
    for (size_t got = 0; got < n;) {
        const int r = httpd_req_recv(req, (char *)buf + got, n - got);
        if (r <= 0) { heap_caps_free(buf); return ESP_FAIL; }
        got += r;
    }
    xSemaphoreTake(g_test_done, 0);
    xSemaphoreTake(g_mux, portMAX_DELAY);
    g_test = buf; g_test_len = n;
    xSemaphoreGive(g_mux);
    if (xSemaphoreTake(g_test_done, pdMS_TO_TICKS(10000)) != pdTRUE) {
        xSemaphoreTake(g_mux, portMAX_DELAY);
        buf = g_test; g_test = nullptr;      // null if the detection has it after all; then it also frees it
        xSemaphoreGive(g_mux);
        heap_caps_free(buf);
        return send_json(req, "{\"ok\":false,\"error\":\"the detection does not answer\"}", "503 Service Unavailable");
    }
    return send_json(req, g_test_out);
}

static httpd_handle_t g_http = nullptr;       // the server on port 80
static void http_start(void)
{
    httpd_config_t c = HTTPD_DEFAULT_CONFIG();
    c.server_port = 80; c.max_uri_handlers = 16; c.ctrl_port = 32768; c.core_id = 0; c.stack_size = 8192;
    httpd_handle_t h = nullptr;
    if (httpd_start(&h, &c) == ESP_OK) {
        g_http = h;
        static const httpd_uri_t page[] = {{"/settings", HTTP_GET, settings_handler, nullptr},
                                           {"/info", HTTP_GET, info_handler, nullptr}, {"/ai", HTTP_GET, ai_handler, nullptr}};
        for (const httpd_uri_t &u : page) httpd_register_uri_handler(h, &u);
        httpd_uri_t u1 = {}; u1.uri = "/status"; u1.method = HTTP_GET; u1.handler = status_handler;
        httpd_uri_t u2 = {}; u2.uri = "/set"; u2.method = HTTP_GET; u2.handler = set_handler;
        httpd_uri_t u3 = {}; u3.uri = "/capture"; u3.method = HTTP_GET; u3.handler = capture_handler;
        httpd_register_uri_handler(h, &u1); httpd_register_uri_handler(h, &u2); httpd_register_uri_handler(h, &u3);
        httpd_uri_t u4 = {}; u4.uri = "/detect"; u4.method = HTTP_POST; u4.handler = detect_handler;
        httpd_register_uri_handler(h, &u4);
        wu_register(h);
        wn_register(h, from_pi);
    }
    httpd_config_t c2 = HTTPD_DEFAULT_CONFIG();
    c2.server_port = 81; c2.ctrl_port = 32769; c2.core_id = 0; c2.stack_size = 8192; c2.max_open_sockets = 3;
    c2.send_wait_timeout = 10;
    httpd_handle_t h2 = nullptr;
    if (httpd_start(&h2, &c2) == ESP_OK) {
        httpd_uri_t u = {}; u.uri = "/stream"; u.method = HTTP_GET; u.handler = stream_handler;
        httpd_register_uri_handler(h2, &u);
    }
}

// ---- coming back by itself ----
// Restarts the board after a minute without Wi-Fi (longer with several saved networks), or a minute in which the router did not answer and no picture got
// out. The second is for a connection that looks fine but carries nothing. A router that never answers pings is not
// counted. While an update is on trial, wireless_update.h decides instead.
// Also after a minute without a new picture (after 20 s the camera is started again), and when the server on port 80 has
// not come round for two minutes. A camera that has given no picture since the start is not worth another start.
#define LINK_LOST_S 60
#define NO_PICTURE_S 20
#define HTTP_STUCK_S 120
static volatile uint32_t g_router = 0;       // its address
static volatile int g_router_seen = -1;      // when it last answered, in seconds since the start; -1 = never
RTC_NOINIT_ATTR static char s_why[32];       // survives a restart, but holds anything after a power cut
RTC_NOINIT_ATTR static uint32_t s_why_set;
static const uint32_t WHY_SET = 0x57485953;
RTC_NOINIT_ATTR static uint32_t s_ran, s_ran_check;   // how long this run has lasted, in seconds, for the start after it
static int s_down, s_sent;                   // when Wi-Fi was last there, and when picture data last left
static int s_picture = -1;                   // when the last new picture came, -1 = none so far
static volatile int g_http_asked = -1;       // since when the server on port 80 owes an answer, -1 = it doesn't

static int seconds(void) { return (int)(esp_timer_get_time() / 1000000); }

// watchdog.c: resets the chip if dog_feed() is not called for that long. link_watch does it while the main loop runs.
#define HANGS_S 90
extern "C" void dog_start(int seconds);
extern "C" void dog_feed(void);
static volatile int g_main_seen = 0;         // when the main loop last came round, in seconds since the start

static void restart_because(const char *why) // prints nothing: a task that hangs with the console would stop it
{
    strlcpy(s_why, why, sizeof s_why);
    s_why_set = WHY_SET;
    esp_unregister_shutdown_handler((shutdown_handler_t)esp_wifi_stop);   // would wait for ever if Wi-Fi itself is stuck
    esp_restart();
}
static void link_watch(void *)               // every 5 s from a timer; calls nothing that waits for Wi-Fi or the network
{
    static uint32_t bytes = 0;
    const int now = seconds();
    s_ran = now; s_ran_check = ~(uint32_t)now;
    if (now - g_main_seen < LINK_LOST_S) dog_feed();
    if (g_wifi_up || !wn.n || g_updating || wu_trial) s_down = now;
    if (bytes != c_sent_bytes || !g_wifi_up || g_updating || wu_trial) { bytes = c_sent_bytes; s_sent = now; }
    if (now - s_down >= (int)(wn_patience_ms() / 1000)) restart_because("no Wi-Fi");
    if (g_router_seen >= 0 && now - g_router_seen >= LINK_LOST_S && now - s_sent >= LINK_LOST_S) restart_because("connection stuck");
    // A connection that comes and goes keeps putting off the two above. So also after three minutes more than Wi-Fi is
    // given to come back, without an answer from the router and without picture data getting out.
    static int proof = 0;
    static uint32_t sent = 0;
    if (sent != c_sent_bytes || g_updating || wu_trial || !wn.n || g_router_seen < 0) { sent = c_sent_bytes; proof = now; }
    if (g_router_seen > proof) proof = g_router_seen;
    if (now - proof >= (int)(wn_patience_ms() / 1000) + 180) restart_because("no connection");
    static uint32_t pictures = 0;
    static bool again = false;
    if (pictures != c_cap) { pictures = c_cap; s_picture = now; again = false; }
    if (g_updating || wu_trial) {
        if (s_picture >= 0) s_picture = now;
        g_http_asked = -1;
        return;
    }
    if (s_picture >= 0 && now - s_picture >= LINK_LOST_S) restart_because("no pictures");
    if (s_picture >= 0 && now - s_picture >= NO_PICTURE_S && !again) { again = true; g_reinit = true; }
    const int asked = g_http_asked;
    if (asked >= 0 && now - asked >= HTTP_STUCK_S) restart_because("web server stuck");
}
static void http_poll(void)                 // every 5 s from the main loop: asks the server for a sign of life
{
    if (!g_http) return;
    if (g_http_asked < 0) g_http_asked = seconds();     // asked again until it answers: a message can get lost
    httpd_queue_work(g_http, [](void *) { g_http_asked = -1; }, nullptr);
}
static void link_poll(void)                 // every 5 s from the main loop: keeps asking the router
{
    static uint32_t asked = 0;
    static esp_ping_handle_t ping = nullptr;
    if (!g_wifi_up || g_router == asked) return;
    if (ping) { esp_ping_stop(ping); esp_ping_delete_session(ping); ping = nullptr; }
    asked = 0; g_router_seen = -1;
    esp_ping_config_t c = ESP_PING_DEFAULT_CONFIG();
    c.count = ESP_PING_COUNT_INFINITE; c.interval_ms = 5000; c.data_size = 32;
    const uint32_t router = g_router;
    ip_addr_set_ip4_u32(&c.target_addr, router);
    esp_ping_callbacks_t cb = {};
    cb.on_ping_success = [](esp_ping_handle_t, void *) { g_router_seen = seconds(); };
    if (esp_ping_new_session(&c, &cb, &ping) != ESP_OK) { ping = nullptr; return; }
    if (esp_ping_start(ping) == ESP_OK) asked = router;
}
// Keeps the reasons of the last starts in flash, the newest first: reset reason, why if the firmware did it itself, and
// how long the run before had lasted. After a power cut that is what remember_alive noted last: ">1200s" is between 1200
// and 1500 s. So a camera that was found silent tells whether it had stopped at that moment or gone on without a network.
static void remember_alive(void)             // every 5 minutes from the main loop
{
    nvs_handle_t h;
    if (nvs_open("starts", NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_u32(h, "alive", seconds());
    nvs_commit(h); nvs_close(h);
}
static void remember_start(void)
{
    char was[sizeof g_last_starts] = "", ran[16] = "?";
    nvs_handle_t h;
    if (nvs_open("starts", NVS_READWRITE, &h) != ESP_OK) return;
    size_t l = sizeof was;
    if (nvs_get_str(h, "last", was, &l) != ESP_OK) was[0] = 0;
    nvs_get_u32(h, "n", &g_starts);
    uint32_t alive;
    if (esp_reset_reason() != ESP_RST_POWERON && s_ran == ~s_ran_check) snprintf(ran, sizeof ran, "%lus", (unsigned long)s_ran);
    else if (nvs_get_u32(h, "alive", &alive) == ESP_OK) snprintf(ran, sizeof ran, ">%lus", (unsigned long)alive);
    nvs_set_u32(h, "alive", 0);
    s_ran_check = s_ran;                      // not valid until link_watch has run
    int n = snprintf(g_last_starts, sizeof g_last_starts, "%d%s%s after %s", (int)esp_reset_reason(), *g_restart_why ? " " : "",
                     g_restart_why, ran);
    for (char *p = strtok(was, ","); p; p = strtok(nullptr, ",")) {     // as many of the older ones as fit
        if (n + strlen(p) + 2 > sizeof g_last_starts) break;
        n += snprintf(g_last_starts + n, sizeof g_last_starts - n, ",%s", p);
    }
    nvs_set_u32(h, "n", ++g_starts);
    nvs_set_str(h, "last", g_last_starts);
    nvs_commit(h); nvs_close(h);
}
static void link_watch_start(void)
{
    static char why[sizeof s_why];
    if (esp_reset_reason() == ESP_RST_SW && s_why_set == WHY_SET) { strlcpy(why, s_why, sizeof why); g_restart_why = why; }
    s_why_set = 0;
    remember_start();
    s_down = s_sent = seconds();
    g_main_seen = s_down;
    esp_timer_create_args_t a = {};
    a.callback = link_watch; a.name = "link";
    esp_timer_handle_t t;
    if (esp_timer_create(&a, &t) == ESP_OK) esp_timer_start_periodic(t, 5000000);
}
// ---- end of coming back by itself ----

// ---- Wi-Fi: the radio for wifi_networks.h ----
static volatile bool g_scan_done = false;
static void on_wifi(void *, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_SCAN_DONE) {
        g_scan_done = true;
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        const int reason = ((wifi_event_sta_disconnected_t *)data)->reason;
        if (g_wifi_up) { c_wifi_down++; g_wifi_reason = reason; }      // else a failed attempt to connect
        g_wifi_up = false;
        printf("WIFI_DOWN %d\n", reason);
        wn_on_lost(reason);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        g_router = e->ip_info.gw.addr;
        g_wifi_up = true;
        printf("WIFI_UP " IPSTR "\n", IP2STR(&e->ip_info.ip));
        wn_on_ip();
    }
}
static void radio_join(const WnNet &net, const WnSeen *ap)
{
    esp_wifi_disconnect();
    vTaskDelay(pdMS_TO_TICKS(100));                  // until the old connection is gone
    wifi_config_t wc = {};
    memcpy(wc.sta.ssid, net.ssid, strlen(net.ssid));             // 32 characters have no room for an end
    memcpy(wc.sta.password, net.pass, strlen(net.pass));
    wc.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;                  // the strongest access point, not the first one found
    wc.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    if (ap) { wc.sta.bssid_set = true; memcpy(wc.sta.bssid, ap->bssid, 6); wc.sta.channel = ap->channel; }
    const esp_err_t e = esp_wifi_set_config(WIFI_IF_STA, &wc);
    memset(&wc, 0, sizeof wc);
    if (e != ESP_OK) printf("WIFI set_config: %s\n", esp_err_to_name(e));
    esp_wifi_connect();
}
static bool radio_scan(void)
{
    g_scan_done = false;
    return esp_wifi_scan_start(nullptr, false) == ESP_OK;
}
static int radio_scanned(WnSeen *out, int max)
{
    if (!g_scan_done) return -1;
    wifi_ap_record_t ap;
    int n = 0;                                       // one by one, strongest first: a list of all would need much memory
    while (n < max && esp_wifi_scan_get_ap_record(&ap) == ESP_OK) {
        out[n] = {};
        strlcpy(out[n].ssid, (const char *)ap.ssid, sizeof out[n].ssid);
        out[n].rssi = ap.rssi; out[n].channel = ap.primary; out[n].open = ap.authmode == WIFI_AUTH_OPEN;
        memcpy(out[n].bssid, ap.bssid, 6);
        n++;
    }
    esp_wifi_clear_ap_list();
    return n;
}
static bool radio_link(WnLink *out)
{
    wifi_ap_record_t ap;
    if (esp_wifi_sta_get_ap_info(&ap) != ESP_OK) return false;
    out->rssi = ap.rssi; out->channel = ap.primary;
    memcpy(out->bssid, ap.bssid, 6);
    return true;
}

static void wifi_start(void)
{
    esp_netif_init();
    esp_event_loop_create_default();
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    esp_wifi_init(&cfg);
    esp_wifi_set_storage(WIFI_STORAGE_RAM);
    esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_wifi, nullptr);
    esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_wifi, nullptr);
    wn_begin({radio_join, [] { esp_wifi_connect(); }, radio_scan, radio_scanned, radio_link,
              [] { return g_hub_ip[0] != 0; }, [] { return wu_trial || g_updating; }}, g_id);
    printf(wn.n ? "WIFI_FROM_NVS\n" : "NEED_WIFI (no saved Wi-Fi in NVS)\n");
    esp_wifi_set_mode(WIFI_MODE_STA);
    esp_wifi_set_ps(WIFI_PS_NONE);
    esp_wifi_start();
}

extern "C" void app_main(void)
{
    dog_start(HANGS_S);
    if (nvs_flash_init() != ESP_OK) printf("NVS init failed (left as is)\n");
    g_mux = xSemaphoreCreateMutex();
    g_sensor_mux = xSemaphoreCreateMutex();
    g_test_done = xSemaphoreCreateBinary();
    puts(WU_FILE_TAG(FW_BOARD, FW_VERSION));     // the Pi looks for this text in the .bin file
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(g_id, sizeof g_id, "esp32cam-%02x%02x%02x", mac[3], mac[4], mac[5]);
    static const WirelessUpdate update = {FW_BOARD, FW_VERSION, g_id, from_pi, stop_for_update, camera_works};
    wu_begin(update);
    settings_load();
    wifi_start();
    link_watch_start();
    xTaskCreatePinnedToCore(cap_task, "cap", 6144, nullptr, 6, nullptr, 0);
    printf("HUB %s:%d\n", g_hub_ip[0] ? g_hub_ip : "(none)", g_hub_port);
    xTaskCreatePinnedToCore(post_task, "post", 6144, nullptr, 2, &g_post_task, 0);
    xTaskCreatePinnedToCore(det_task, "det", 16384, nullptr, 3, nullptr, 1);
    http_start();
    uint32_t lc = 0, ls = 0;
    for (int turn = 1;; turn++) {
        vTaskDelay(pdMS_TO_TICKS(250));
        g_main_seen = seconds();
        if (g_try_watchdog) { g_try_watchdog = false; printf("WATCHDOG_TEST\n"); vTaskDelay(pdMS_TO_TICKS(300000)); }
        wn_tick(esp_timer_get_time() / 1000);        // also during an update, to come back after a short loss
        if (g_updating) continue;
        if (turn % 20) continue;                     // the rest every 5 s
        if (turn % 1200 == 0) remember_alive();
        wu_poll();
        link_poll();
        http_poll();
        printf("STAT cap %.1f sent %.1f fps | %s q%d %lu B | det %d runs %lu hits %lu %.0f+%.0f ms | heap %u psram %u\n",
               (c_cap - lc) / 5.0, (c_sent - ls) / 5.0, fs_name(g_fs), g_q, (unsigned long)c_last_bytes, g_det,
               (unsigned long)c_det_runs, (unsigned long)c_det_hits, last_decode_ms, last_det_ms,
               (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
               (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
        lc = c_cap; ls = c_sent;
    }
}
