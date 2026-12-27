// ESP32-CAM (AI-Thinker, classic ESP32) camera firmware for the Pi NVR. ESP-IDF build.
//
// Same contract the Arduino sketch had, so the Pi needs no change:
//   mDNS name esp32cam-xxxxxx (last 3 MAC bytes), :81/stream MJPEG, :80/info, /pair?port=, /settings,
//   /snap, /ai (GET ?state=0|1, POST {"enabled":bool}), /ai/status, and "/" redirects to the Pi when paired.
// Wi-Fi comes from the Arduino sketch's NVS namespace "wifi" (keys ssid/pass); values are never printed.
// If none is saved, it opens the "ESP32CAM-Setup" access point with a form at http://192.168.4.1/.
//
// Camera: a sensor with its own JPEG encoder (OV2640/OV3660/OV5640) streams its JPEG frames as they are.
// A sensor without one (GC2145, GC0308, GC032A) is captured as YUV422 and encoded by esp_new_jpeg on
// both CPU cores (two encoder tasks), which is far faster than the Arduino core's frame2jpg.
// No person/face model: Espressif only ships those for ESP32-S3/P4. The "AI" here is motion detection on a
// coarse brightness grid; results are on /ai/status and /status.
//
// Extra (port 80): /status JSON, /set?... raw sensor/encoder settings (saved unless save=0).

#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "esp_mac.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_event.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "esp_http_server.h"
#include "esp_http_client.h"
#include "lwip/sockets.h"
#include "mdns.h"
#include "esp_camera.h"
#include "esp_jpeg_enc.h"
#include "esp_jpeg_dec.h"

static const char *TAG = "cam";
#define FW_NAME "ESP32CAM-IDF 1.0"

// AI-Thinker pin map
#define PIN_PWDN 32
#define PIN_XCLK 0
#define PIN_SIOD 26
#define PIN_SIOC 27
#define PIN_D7 35
#define PIN_D6 34
#define PIN_D5 39
#define PIN_D4 36
#define PIN_D3 21
#define PIN_D2 19
#define PIN_D1 18
#define PIN_D0 5
#define PIN_VSYNC 25
#define PIN_HREF 23
#define PIN_PCLK 22

// ---- settings (NVS "esp32nvr") ----
static framesize_t g_fs = FRAMESIZE_VGA;
static int g_q = 12;          // camera-style quality 4..63, lower = better (mapped for the software encoder)
static int g_xclk = 20;       // MHz
static int g_fps = 25;        // frame cap
static int g_bri = 0, g_con = 1, g_sat = 1, g_sharp = 0, g_hm = 0, g_vf = 0, g_ae = 0;
static int g_uyvy = 0;        // sensor byte order: 0 = YUYV, 1 = UYVY
static int g_sub = 422;       // software JPEG chroma: 420 or 422
static int g_enc_n = 2;       // encoder tasks (1 or 2)
static int g_fbn = 2;         // camera frame buffers
static bool g_motion_on = true;
static int g_msens = 18;      // brightness change per cell (0-255) that counts as changed
static int g_mmin = 4;        // changed cells (of 40x30) needed for motion

static char g_host[24] = "esp32cam";
static char g_pi_ip[40] = "";
static int g_pi_port = 0;
static volatile bool g_pi_online = false;

// ---- state ----
static SemaphoreHandle_t g_mux;           // guards the published frame + motion json
static SemaphoreHandle_t g_cam_mux;       // camera (re)init vs. frame grabbing
static uint8_t *g_jpg[2];
static size_t g_jpg_cap[2], g_jpg_len[2];
static int g_cur = -1;
static uint32_t g_seq = 0;
static int64_t g_pub_ts = 0;              // capture timestamp of the published frame (us)
static uint16_t g_w, g_h;
static volatile bool g_cam_ok = false, g_reinit = true, g_hwjpeg = false;
static volatile uint32_t g_gen = 0;       // bumps on every camera (re)init
static uint16_t g_pid = 0;
static int64_t g_next_due = 0;            // frame cap

static uint32_t c_cap = 0, c_enc = 0, c_sent = 0, c_drop = 0, c_fail = 0, c_enc_err = 0;
static uint32_t c_last_bytes = 0;
static volatile float last_enc_ms = 0;
static int g_clients = 0;

// motion
static uint8_t g_bg[40 * 30];
static bool g_bg_ok = false;
static volatile bool g_motion = false;
static int g_mscore = 0, g_mhold = 0;
static int g_mbox[4] = {0, 0, 0, 0};
static int64_t g_mts = 0, g_mlast = 0;
static uint32_t c_motion_runs = 0, c_motion_events = 0;
static SemaphoreHandle_t g_motion_mux;

static const char *fs_name(framesize_t f)
{
    switch (f) {
    case FRAMESIZE_QQVGA: return "QQVGA"; case FRAMESIZE_QVGA: return "QVGA"; case FRAMESIZE_CIF: return "CIF";
    case FRAMESIZE_HVGA: return "HVGA"; case FRAMESIZE_VGA: return "VGA"; case FRAMESIZE_SVGA: return "SVGA";
    case FRAMESIZE_XGA: return "XGA"; case FRAMESIZE_HD: return "HD"; case FRAMESIZE_SXGA: return "SXGA";
    case FRAMESIZE_UXGA: return "UXGA"; default: return "?";
    }
}
static framesize_t fs_from(const char *s, framesize_t dflt)
{
    const framesize_t all[] = { FRAMESIZE_QQVGA, FRAMESIZE_QVGA, FRAMESIZE_CIF, FRAMESIZE_HVGA, FRAMESIZE_VGA,
                                FRAMESIZE_SVGA, FRAMESIZE_XGA, FRAMESIZE_HD, FRAMESIZE_SXGA, FRAMESIZE_UXGA };
    for (framesize_t f : all) if (!strcasecmp(s, fs_name(f))) return f;
    return dflt;
}
static int clampi(int v, int lo, int hi) { return v < lo ? lo : v > hi ? hi : v; }

static void settings_load(void)
{
    nvs_handle_t h; int32_t v; size_t l;
    if (nvs_open("pair", NVS_READONLY, &h) == ESP_OK) {
        l = sizeof g_pi_ip;
        if (nvs_get_str(h, "ip", g_pi_ip, &l) != ESP_OK) g_pi_ip[0] = 0;
        if (nvs_get_i32(h, "port", &v) == ESP_OK) g_pi_port = v;
        nvs_close(h);
    }
    if (nvs_open("esp32nvr", NVS_READONLY, &h) != ESP_OK) return;
#define LD(k, var) do { if (nvs_get_i32(h, k, &v) == ESP_OK) var = v; } while (0)
    if (nvs_get_i32(h, "fs", &v) == ESP_OK) g_fs = (framesize_t)v;
    LD("q", g_q); LD("xclk", g_xclk); LD("fps", g_fps); LD("bri", g_bri); LD("con", g_con);
    LD("sat", g_sat); LD("sharp", g_sharp); LD("hm", g_hm); LD("vf", g_vf); LD("ae", g_ae); LD("uyvy", g_uyvy);
    LD("sub", g_sub); LD("encn", g_enc_n); LD("fbn", g_fbn); LD("msens", g_msens); LD("mmin", g_mmin);
    if (nvs_get_i32(h, "mon", &v) == ESP_OK) g_motion_on = v;
#undef LD
    nvs_close(h);
}
static void settings_save(void)
{
    nvs_handle_t h;
    if (nvs_open("esp32nvr", NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_i32(h, "fs", g_fs); nvs_set_i32(h, "q", g_q); nvs_set_i32(h, "xclk", g_xclk); nvs_set_i32(h, "fps", g_fps);
    nvs_set_i32(h, "bri", g_bri); nvs_set_i32(h, "con", g_con); nvs_set_i32(h, "sat", g_sat);
    nvs_set_i32(h, "sharp", g_sharp); nvs_set_i32(h, "hm", g_hm); nvs_set_i32(h, "vf", g_vf); nvs_set_i32(h, "ae", g_ae);
    nvs_set_i32(h, "uyvy", g_uyvy); nvs_set_i32(h, "sub", g_sub); nvs_set_i32(h, "encn", g_enc_n);
    nvs_set_i32(h, "fbn", g_fbn); nvs_set_i32(h, "msens", g_msens); nvs_set_i32(h, "mmin", g_mmin);
    nvs_set_i32(h, "mon", g_motion_on);
    nvs_commit(h); nvs_close(h);
}

// ---- camera ----
static void apply_sensor(sensor_t *s)
{
    if (!s) return;
    if (s->set_brightness) s->set_brightness(s, g_bri);
    if (s->set_contrast) s->set_contrast(s, g_con);
    if (s->set_saturation) s->set_saturation(s, g_sat);
    if (s->set_sharpness) s->set_sharpness(s, g_sharp);
    if (s->set_hmirror) s->set_hmirror(s, g_hm);
    if (s->set_vflip) s->set_vflip(s, g_vf);
    if (s->set_ae_level) s->set_ae_level(s, g_ae);
    if (g_hwjpeg && s->set_quality) s->set_quality(s, g_q);
}

static bool cam_init_fmt(pixformat_t fmt)
{
    camera_config_t c = {};
    c.pin_pwdn = PIN_PWDN; c.pin_reset = -1; c.pin_xclk = PIN_XCLK;
    c.pin_sccb_sda = PIN_SIOD; c.pin_sccb_scl = PIN_SIOC;
    c.pin_d7 = PIN_D7; c.pin_d6 = PIN_D6; c.pin_d5 = PIN_D5; c.pin_d4 = PIN_D4;
    c.pin_d3 = PIN_D3; c.pin_d2 = PIN_D2; c.pin_d1 = PIN_D1; c.pin_d0 = PIN_D0;
    c.pin_vsync = PIN_VSYNC; c.pin_href = PIN_HREF; c.pin_pclk = PIN_PCLK;
    c.xclk_freq_hz = g_xclk * 1000000;
    c.ledc_timer = LEDC_TIMER_0; c.ledc_channel = LEDC_CHANNEL_0;
    c.pixel_format = fmt;
    c.frame_size = g_fs;
    c.jpeg_quality = g_q;
    c.fb_count = clampi(g_fbn, 1, 3);
    // raw frames are big: two buffers only up to XGA in 4 MB PSRAM
    if (fmt != PIXFORMAT_JPEG && g_fs > FRAMESIZE_XGA) c.fb_count = 1;
    c.fb_location = CAMERA_FB_IN_PSRAM;
    c.grab_mode = CAMERA_GRAB_LATEST;
    if (esp_camera_init(&c) != ESP_OK) return false;
    camera_fb_t *fb = nullptr;
    for (int i = 0; i < 5 && !fb; i++) fb = esp_camera_fb_get();
    if (!fb) { esp_camera_deinit(); return false; }
    bool ok = (fmt == PIXFORMAT_JPEG) ? fb->format == PIXFORMAT_JPEG : fb->format != PIXFORMAT_JPEG;
    esp_camera_fb_return(fb);
    if (!ok) esp_camera_deinit();
    return ok;
}

static bool cam_start(void)
{
    // A sensor that can make JPEG itself is used that way; otherwise YUV422 + software JPEG.
    g_hwjpeg = cam_init_fmt(PIXFORMAT_JPEG);
    if (g_hwjpeg) {
        sensor_t *s = esp_camera_sensor_get();
        if (s && (s->id.PID == GC2145_PID || s->id.PID == GC0308_PID || s->id.PID == GC032A_PID)) {
            esp_camera_deinit(); g_hwjpeg = false;   // driver accepted JPEG it cannot really make
        }
    }
    if (!g_hwjpeg && !cam_init_fmt(PIXFORMAT_YUV422)) {
        ESP_LOGE(TAG, "camera init failed");
        return false;
    }
    sensor_t *s = esp_camera_sensor_get();
    g_pid = s ? s->id.PID : 0;
    apply_sensor(s);
    g_gen = g_gen + 1;
    g_bg_ok = false;
    printf("CAM PID 0x%04x %s %s q%d xclk %d fb %d enc %d sub %d\n", g_pid, g_hwjpeg ? "hw-JPEG" : "YUV422+swJPEG",
           fs_name(g_fs), g_q, g_xclk, g_fbn, g_enc_n, g_sub);
    return true;
}

// ---- motion on a 40x30 brightness grid ----
static void motion_finish(const uint8_t *cell, int fw, int fh)
{
    int changed = 0, x0 = 40, y0 = 30, x1 = -1, y1 = -1;
    for (int y = 0; y < 30; y++)
        for (int x = 0; x < 40; x++) {
            int i = y * 40 + x, d = (int)cell[i] - (int)g_bg[i];
            if (g_bg_ok && (d > g_msens || d < -g_msens)) {
                changed++;
                if (x < x0) x0 = x;
                if (x > x1) x1 = x;
                if (y < y0) y0 = y;
                if (y > y1) y1 = y;
            }
            g_bg[i] = g_bg_ok ? (uint8_t)(((int)g_bg[i] * 7 + cell[i] + 4) / 8) : cell[i];
        }
    g_bg_ok = true;
    c_motion_runs++;
    bool hit = changed >= g_mmin;
    xSemaphoreTake(g_mux, portMAX_DELAY);
    g_mscore = changed;
    if (hit) {
        if (!g_motion) c_motion_events++;
        g_motion = true; g_mhold = 3; g_mts = esp_timer_get_time();
        g_mbox[0] = x0 * fw / 40; g_mbox[1] = y0 * fh / 30;
        g_mbox[2] = (x1 - x0 + 1) * fw / 40; g_mbox[3] = (y1 - y0 + 1) * fh / 30;
    } else if (g_mhold > 0 && --g_mhold == 0) {
        g_motion = false;
    }
    xSemaphoreGive(g_mux);
}

static void motion_from_yuv(const uint8_t *yuv, int w, int h, bool uyvy)
{
    static uint8_t cell[40 * 30];
    int yo = uyvy ? 1 : 0;
    for (int cy = 0; cy < 30; cy++)
        for (int cx = 0; cx < 40; cx++) {
            int sum = 0;
            for (int k = 0; k < 4; k++) {   // 2x2 samples per cell
                int px = (cx * w / 40) + (k & 1) * (w / 80), py = (cy * h / 30) + (k >> 1) * (h / 60);
                sum += yuv[((size_t)py * w + px) * 2 + yo];
            }
            cell[cy * 40 + cx] = sum / 4;
        }
    motion_finish(cell, w, h);
}

static void motion_from_jpeg(const uint8_t *jpg, size_t n, int w, int h)
{
    static uint8_t *rgb = nullptr; static size_t cap = 0;
    static uint8_t cell[40 * 30];
    int ow = (w / 8) & ~7, oh = (h / 8) & ~7;
    if (ow < 40 || oh < 30) return;
    size_t need = (size_t)ow * oh * 3;
    if (need > cap) { free(rgb); rgb = (uint8_t *)heap_caps_malloc(need, MALLOC_CAP_SPIRAM); cap = rgb ? need : 0; }
    if (!rgb) return;
    jpeg_dec_config_t jc = DEFAULT_JPEG_DEC_CONFIG();
    jc.output_type = JPEG_PIXEL_FORMAT_RGB888; jc.scale.width = ow; jc.scale.height = oh;
    jpeg_dec_handle_t jd = nullptr;
    if (jpeg_dec_open(&jc, &jd) != JPEG_ERR_OK) return;
    jpeg_dec_io_t io = {}; io.inbuf = (uint8_t *)jpg; io.inbuf_len = n;
    jpeg_dec_header_info_t hi = {};
    bool ok = jpeg_dec_parse_header(jd, &io, &hi) == JPEG_ERR_OK;
    if (ok) { io.outbuf = rgb; ok = jpeg_dec_process(jd, &io) == JPEG_ERR_OK; }
    jpeg_dec_close(jd);
    if (!ok) return;
    for (int cy = 0; cy < 30; cy++)
        for (int cx = 0; cx < 40; cx++) cell[cy * 40 + cx] = rgb[(((size_t)(cy * oh / 30)) * ow + cx * ow / 40) * 3 + 1];
    motion_finish(cell, w, h);
}

static bool motion_due(void)
{
    if (!g_motion_on) return false;
    int64_t now = esp_timer_get_time();
    if (now - g_mlast < 100000) return false;          // at most 10 checks a second
    if (xSemaphoreTake(g_motion_mux, 0) != pdTRUE) return false;
    g_mlast = now;
    return true;
}

// ---- publish the newest frame (frames from two encoders may finish out of order) ----
static void publish(const uint8_t *jpg, size_t n, int w, int h, int64_t ts)
{
    xSemaphoreTake(g_mux, portMAX_DELAY);
    if (ts < g_pub_ts) { xSemaphoreGive(g_mux); c_drop++; return; }
    int nxt = g_cur < 0 ? 0 : 1 - g_cur;
    if (n > g_jpg_cap[nxt]) {
        uint8_t *p = (uint8_t *)heap_caps_realloc(g_jpg[nxt], n + 32768, MALLOC_CAP_SPIRAM);
        if (!p) { xSemaphoreGive(g_mux); c_drop++; return; }
        g_jpg[nxt] = p; g_jpg_cap[nxt] = n + 32768;
    }
    memcpy(g_jpg[nxt], jpg, n);
    g_jpg_len[nxt] = n; g_cur = nxt; g_seq++; g_pub_ts = ts; g_w = w; g_h = h;
    c_enc++; c_last_bytes = n;
    xSemaphoreGive(g_mux);
}

static size_t take_frame(uint32_t *seq, uint8_t **buf, size_t *cap)
{
    size_t n = 0;
    xSemaphoreTake(g_mux, portMAX_DELAY);
    if (g_cur >= 0 && g_seq != *seq) {
        n = g_jpg_len[g_cur];
        if (n > *cap) {
            uint8_t *p = (uint8_t *)heap_caps_realloc(*buf, n + 32768, MALLOC_CAP_SPIRAM);
            if (p) { *buf = p; *cap = n + 32768; } else n = 0;
        }
        if (n) { memcpy(*buf, g_jpg[g_cur], n); *seq = g_seq; }
    }
    xSemaphoreGive(g_mux);
    return n;
}

static int enc_quality(void) { return clampi(100 - (g_q - 4) * 60 / 59, 30, 98); }   // q4 -> 98 ... q63 -> 40

// ---- frame worker: grab, encode (software) or pass through (hardware JPEG), motion, publish ----
static void frame_task(void *arg)
{
    int idx = (int)(intptr_t)arg;
    jpeg_enc_handle_t enc = nullptr;
    uint32_t enc_gen = 0; int enc_q = 0, enc_sub = 0, enc_uyvy = -1;
    uint8_t *out = nullptr; size_t out_cap = 0;
    while (1) {
        if (idx == 0 && g_reinit) {
            xSemaphoreTake(g_cam_mux, portMAX_DELAY);
            if (g_cam_ok) { esp_camera_deinit(); g_cam_ok = false; }
            g_cam_ok = cam_start();
            g_reinit = false;
            xSemaphoreGive(g_cam_mux);
            if (!g_cam_ok) { vTaskDelay(pdMS_TO_TICKS(2000)); g_reinit = true; continue; }
        }
        if (!g_cam_ok || g_reinit || idx >= g_enc_n || (idx > 0 && g_hwjpeg)) { vTaskDelay(pdMS_TO_TICKS(20)); continue; }
        xSemaphoreTake(g_cam_mux, portMAX_DELAY);
        camera_fb_t *fb = g_cam_ok && !g_reinit ? esp_camera_fb_get() : nullptr;
        xSemaphoreGive(g_cam_mux);
        if (!fb) { c_fail++; vTaskDelay(pdMS_TO_TICKS(5)); continue; }
        c_cap++;
        int64_t ts = (int64_t)fb->timestamp.tv_sec * 1000000 + fb->timestamp.tv_usec;
        int64_t now = esp_timer_get_time();
        // frame cap: skip work on frames that arrive early
        int64_t period = 1000000 / clampi(g_fps, 1, 60);
        xSemaphoreTake(g_mux, portMAX_DELAY);
        bool skip = now < g_next_due - 2000;
        if (!skip) g_next_due = (now - g_next_due > period) ? now + period : g_next_due + period;
        xSemaphoreGive(g_mux);
        if (skip) { esp_camera_fb_return(fb); continue; }

        if (fb->format == PIXFORMAT_JPEG) {
            publish(fb->buf, fb->len, fb->width, fb->height, ts);
            if (motion_due()) { motion_from_jpeg(fb->buf, fb->len, fb->width, fb->height); xSemaphoreGive(g_motion_mux); }
            esp_camera_fb_return(fb);
            continue;
        }
        int w = fb->width, h = fb->height;
        int q = enc_quality(), sub = g_sub == 420 ? 420 : 422, uy = g_uyvy;
        if (!enc || enc_gen != g_gen || enc_q != q || enc_sub != sub || enc_uyvy != uy) {
            if (enc) { jpeg_enc_close(enc); enc = nullptr; }
            jpeg_enc_config_t ec = DEFAULT_JPEG_ENC_CONFIG();
            ec.width = w; ec.height = h;
            ec.src_type = uy ? JPEG_PIXEL_FORMAT_CbYCrY : JPEG_PIXEL_FORMAT_YCbYCr;
            ec.subsampling = sub == 420 ? JPEG_SUBSAMPLE_420 : JPEG_SUBSAMPLE_422;
            ec.quality = q;
            if (jpeg_enc_open(&ec, &enc) != JPEG_ERR_OK) { enc = nullptr; c_enc_err++; esp_camera_fb_return(fb); vTaskDelay(pdMS_TO_TICKS(100)); continue; }
            enc_gen = g_gen; enc_q = q; enc_sub = sub; enc_uyvy = uy;
            size_t need = (size_t)w * h / 2 + 16384;
            if (need > out_cap) { free(out); out = (uint8_t *)heap_caps_malloc(need, MALLOC_CAP_SPIRAM); out_cap = out ? need : 0; }
        }
        if (!out) { c_enc_err++; esp_camera_fb_return(fb); vTaskDelay(pdMS_TO_TICKS(100)); continue; }
        int64_t t0 = esp_timer_get_time();
        int olen = 0;
        jpeg_error_t e = jpeg_enc_process(enc, fb->buf, fb->len, out, out_cap, &olen);
        float ms = (esp_timer_get_time() - t0) / 1000.0f;
        if (motion_due()) { motion_from_yuv(fb->buf, w, h, uy); xSemaphoreGive(g_motion_mux); }
        esp_camera_fb_return(fb);
        if (e != JPEG_ERR_OK || olen <= 0) { c_enc_err++; continue; }
        last_enc_ms = ms;
        publish(out, olen, w, h, ts);
    }
}

// ---- Pi reachability (for the "/" redirect) ----
static void pi_task(void *)
{
    while (1) {
        bool on = false;
        if (g_pi_ip[0] && g_pi_port) {
            int s = socket(AF_INET, SOCK_STREAM, 0);
            if (s >= 0) {
                struct timeval tv = { 0, 400000 };
                setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
                struct sockaddr_in a = {}; a.sin_family = AF_INET; a.sin_port = htons(g_pi_port);
                inet_pton(AF_INET, g_pi_ip, &a.sin_addr);
                on = connect(s, (struct sockaddr *)&a, sizeof a) == 0;
                close(s);
            }
        }
        g_pi_online = on;
        vTaskDelay(pdMS_TO_TICKS(10000));
    }
}

// ---- HTTP ----
#define BOUNDARY "123456789000000000000987654321"
static esp_err_t stream_handler(httpd_req_t *req)
{
    httpd_resp_set_type(req, "multipart/x-mixed-replace;boundary=" BOUNDARY);
    httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
    uint8_t *buf = nullptr; size_t cap = 0; uint32_t seq = 0;
    char hdr[128];
    esp_err_t e = ESP_OK;
    g_clients++;
    while (e == ESP_OK) {
        size_t n = take_frame(&seq, &buf, &cap);
        if (!n) { vTaskDelay(pdMS_TO_TICKS(3)); continue; }
        int hl = snprintf(hdr, sizeof hdr, "\r\n--" BOUNDARY "\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n",
                          (unsigned)n);
        e = httpd_resp_send_chunk(req, hdr, hl);
        if (e == ESP_OK) e = httpd_resp_send_chunk(req, (const char *)buf, n);
        if (e == ESP_OK) c_sent++;
    }
    g_clients--;
    free(buf);
    return ESP_FAIL;
}

static esp_err_t snap_handler(httpd_req_t *req)
{
    uint8_t *buf = nullptr; size_t cap = 0; uint32_t seq = 0, n = 0;
    for (int i = 0; i < 400 && !n; i++) { n = take_frame(&seq, &buf, &cap); if (!n) vTaskDelay(pdMS_TO_TICKS(5)); }
    if (!n) { httpd_resp_set_status(req, "503 Service Unavailable"); httpd_resp_send(req, "no frame", 8); return ESP_OK; }
    httpd_resp_set_type(req, "image/jpeg");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    httpd_resp_send(req, (const char *)buf, n);
    free(buf);
    return ESP_OK;
}

static void local_ip(char *out, size_t n)
{
    esp_netif_ip_info_t ip = {};
    esp_netif_t *nf = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    if (nf) esp_netif_get_ip_info(nf, &ip);
    snprintf(out, n, IPSTR, IP2STR(&ip.ip));
}

static esp_err_t info_handler(httpd_req_t *req)
{
    char ip[20], b[200];
    local_ip(ip, sizeof ip);
    // field names/order as the Arduino sketch had them (the Pi parses this)
    int n = snprintf(b, sizeof b, "{\"type\":\"esp32cam\",\"id\":\"%s\",\"ip\":\"%s\",\"stream_port\":81,"
                     "\"ai_enabled\":%s,\"ai_available\":true}", g_host, ip, g_motion_on ? "true" : "false");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, b, n);
}

static bool peer_ip(httpd_req_t *req, char *out, size_t n)
{
    struct sockaddr_in6 a; socklen_t len = sizeof a;
    if (getpeername(httpd_req_to_sockfd(req), (struct sockaddr *)&a, &len) != 0) return false;
    if (a.sin6_family == AF_INET6) {
        uint8_t *b = (uint8_t *)&a.sin6_addr.un.u32_addr[3];
        snprintf(out, n, "%u.%u.%u.%u", b[0], b[1], b[2], b[3]);
    } else {
        inet_ntoa_r(((struct sockaddr_in *)&a)->sin_addr, out, n);
    }
    return true;
}

static esp_err_t pair_handler(httpd_req_t *req)
{
    char ip[40] = {0}, q[64], v[8];
    if (!peer_ip(req, ip, sizeof ip)) { httpd_resp_send_500(req); return ESP_FAIL; }
    int port = 8080;
    if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK && httpd_query_key_value(q, "port", v, sizeof v) == ESP_OK)
        port = atoi(v);
    if (port < 1 || port > 65535) port = 8080;
    if (strcmp(g_pi_ip, ip) || g_pi_port != port) {
        strlcpy(g_pi_ip, ip, sizeof g_pi_ip); g_pi_port = port;
        nvs_handle_t h;
        if (nvs_open("pair", NVS_READWRITE, &h) == ESP_OK) {
            nvs_set_str(h, "ip", g_pi_ip); nvs_set_i32(h, "port", g_pi_port); nvs_commit(h); nvs_close(h);
        }
        printf("paired with Pi %s:%d\n", g_pi_ip, g_pi_port);
        g_pi_online = true;
    }
    httpd_resp_set_type(req, "text/plain");
    return httpd_resp_send(req, "paired", HTTPD_RESP_USE_STRLEN);
}

static esp_err_t landing_handler(httpd_req_t *req)
{
    if (g_pi_ip[0] && g_pi_port && g_pi_online) {
        char url[80]; snprintf(url, sizeof url, "http://%s:%d/", g_pi_ip, g_pi_port);
        httpd_resp_set_status(req, "302 Found");
        httpd_resp_set_hdr(req, "Location", url);
        httpd_resp_set_hdr(req, "Cache-Control", "no-store");
        return httpd_resp_send(req, "Redirecting to the Pi NVR", HTTPD_RESP_USE_STRLEN);
    }
    char ip[20], page[400]; local_ip(ip, sizeof ip);
    int n = snprintf(page, sizeof page, "<!doctype html><meta name=viewport content=width=device-width,initial-scale=1>"
        "<title>ESP32-CAM local view</title><body style=\"margin:0;background:#111;color:#eee;font:16px sans-serif\">"
        "<p style=\"padding:10px\">Pi NVR offline. Local camera feed: %s</p><img style=\"width:100%%\" "
        "src=\"http://%s:81/stream\"></body>", ip, ip);
    httpd_resp_set_type(req, "text/html");
    return httpd_resp_send(req, page, n);
}

static void restart_camera(void)
{
    g_reinit = true;
    for (int i = 0; i < 600 && g_reinit; i++) vTaskDelay(pdMS_TO_TICKS(10));
}

static esp_err_t settings_json(httpd_req_t *req)
{
    char b[256];
    int n = snprintf(b, sizeof b, "{\"framesize\":\"%s\",\"quality\":%d,\"fps\":%d,\"brightness\":%d,\"contrast\":%d,"
                     "\"sharpness\":%d,\"hmirror\":%d,\"vflip\":%d}", fs_name(g_fs), g_q, g_fps, g_bri, g_con, g_sharp,
                     g_hm, g_vf);
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, b, n);
}

// GET /settings[?framesize=&quality=&fps=&brightness=&contrast=&sharpness=&hmirror=&vflip=] (Pi contract)
static esp_err_t settings_handler(httpd_req_t *req)
{
    char q[256] = {0}, v[24];
    if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK) {
        bool restart = false;
        if (httpd_query_key_value(q, "framesize", v, sizeof v) == ESP_OK) { framesize_t f = fs_from(v, g_fs); restart |= f != g_fs; g_fs = f; }
        if (httpd_query_key_value(q, "quality", v, sizeof v) == ESP_OK) g_q = clampi(atoi(v), 4, 63);
        if (httpd_query_key_value(q, "fps", v, sizeof v) == ESP_OK) g_fps = clampi(atoi(v), 1, 30);
        if (httpd_query_key_value(q, "brightness", v, sizeof v) == ESP_OK) g_bri = clampi(atoi(v), -2, 2);
        if (httpd_query_key_value(q, "contrast", v, sizeof v) == ESP_OK) g_con = clampi(atoi(v), -2, 2);
        if (httpd_query_key_value(q, "sharpness", v, sizeof v) == ESP_OK) g_sharp = clampi(atoi(v), -2, 2);
        if (httpd_query_key_value(q, "hmirror", v, sizeof v) == ESP_OK) g_hm = clampi(atoi(v), 0, 1);
        if (httpd_query_key_value(q, "vflip", v, sizeof v) == ESP_OK) g_vf = clampi(atoi(v), 0, 1);
        settings_save();
        if (restart) restart_camera();
        else if (g_cam_ok) apply_sensor(esp_camera_sensor_get());
    }
    return settings_json(req);
}

// ---- /ai contract: here the on-board "AI" is motion detection ----
static esp_err_t ai_state(httpd_req_t *req)
{
    char b[40]; int n = snprintf(b, sizeof b, "{\"ai_enabled\":%s}", g_motion_on ? "true" : "false");
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, b, n);
}
static void ai_set(bool on)
{
    if (on == g_motion_on) return;
    g_motion_on = on; g_bg_ok = false; settings_save();
    printf("motion detection %s\n", on ? "ENABLED" : "disabled");
}
static esp_err_t ai_get_handler(httpd_req_t *req)
{
    char q[64], v[8];
    if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK && httpd_query_key_value(q, "state", v, sizeof v) == ESP_OK)
        ai_set(atoi(v) != 0);
    return ai_state(req);
}
static esp_err_t ai_post_handler(httpd_req_t *req)
{
    char b[160] = {0};
    int n = httpd_req_recv(req, b, sizeof b - 1);
    if (n > 0) {
        b[n] = 0;
        char *p = strstr(b, "\"enabled\"");
        if (p && (p = strchr(p, ':'))) { while (*++p == ' ') {} ai_set(*p == 't' || *p == '1'); }
    }
    return ai_state(req);
}
static esp_err_t ai_status_handler(httpd_req_t *req)
{
    char b[220];
    xSemaphoreTake(g_mux, portMAX_DELAY);
    bool act = g_motion; int sc = g_mscore, bx[4] = {g_mbox[0], g_mbox[1], g_mbox[2], g_mbox[3]};
    int64_t ts = g_mts;
    xSemaphoreGive(g_mux);
    int n = snprintf(b, sizeof b, "{\"ai_enabled\":%s,\"active\":%s,\"score\":%d,\"boxes\":[", g_motion_on ? "true" : "false",
                     act ? "true" : "false", sc);
    if (act) n += snprintf(b + n, sizeof b - n, "{\"x\":%d,\"y\":%d,\"w\":%d,\"h\":%d}", bx[0], bx[1], bx[2], bx[3]);
    n += snprintf(b + n, sizeof b - n, "],\"ts_ms\":%lld}", (long long)(ts / 1000));
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, b, n);
}

static uint32_t s_lc = 0, s_le = 0, s_ls = 0;
static int64_t s_lt = 0;
static esp_err_t status_handler(httpd_req_t *req)
{
    int64_t now = esp_timer_get_time();
    float dt = s_lt ? (now - s_lt) / 1e6f : 0;
    float fc = dt > 0 ? (c_cap - s_lc) / dt : 0, fe = dt > 0 ? (c_enc - s_le) / dt : 0, fs = dt > 0 ? (c_sent - s_ls) / dt : 0;
    s_lt = now; s_lc = c_cap; s_le = c_enc; s_ls = c_sent;
    sensor_t *s = g_cam_ok ? esp_camera_sensor_get() : nullptr;
    char *o = (char *)malloc(1400);
    if (!o) { httpd_resp_send_500(req); return ESP_FAIL; }
    int n = snprintf(o, 1400,
        "{\"fw\":\"" FW_NAME "\",\"id\":\"%s\",\"pid\":\"0x%04x\",\"mode\":\"%s\",\"size\":\"%s\",\"w\":%u,\"h\":%u,"
        "\"q\":%d,\"enc_q\":%d,\"sub\":%d,\"uyvy\":%d,\"enc_n\":%d,\"fbn\":%d,\"xclk\":%d,\"fps_cap\":%d,"
        "\"cap_fps\":%.2f,\"out_fps\":%.2f,\"sent_fps\":%.2f,\"enc_ms\":%.1f,\"frames\":%lu,\"published\":%lu,"
        "\"sent\":%lu,\"dropped\":%lu,\"cap_fail\":%lu,\"enc_err\":%lu,\"bytes\":%lu,\"clients\":%d,"
        "\"motion_on\":%d,\"motion\":%d,\"motion_score\":%d,\"motion_runs\":%lu,\"motion_events\":%lu,"
        "\"msens\":%d,\"mmin\":%d,\"sat\":%d,\"con\":%d,\"bri\":%d,\"sharp\":%d,\"ae\":%d,\"awb\":%d,\"wbmode\":%d,"
        "\"hmirror\":%d,\"vflip\":%d,\"pi\":\"%s:%d\",\"pi_online\":%d,\"heap\":%u,\"heap_min\":%u,\"psram\":%u,"
        "\"up_s\":%lld}",
        g_host, g_pid, g_hwjpeg ? "hw-jpeg" : "yuv-swjpeg", fs_name(g_fs), g_w, g_h, g_q, enc_quality(), g_sub,
        g_uyvy, g_enc_n, g_fbn, g_xclk, g_fps, fc, fe, fs, last_enc_ms, (unsigned long)c_cap, (unsigned long)c_enc,
        (unsigned long)c_sent, (unsigned long)c_drop, (unsigned long)c_fail, (unsigned long)c_enc_err,
        (unsigned long)c_last_bytes, g_clients, g_motion_on, (int)g_motion, g_mscore, (unsigned long)c_motion_runs,
        (unsigned long)c_motion_events, g_msens, g_mmin, g_sat, g_con, g_bri, g_sharp, g_ae,
        s ? s->status.awb : -1, s ? s->status.wb_mode : -1, g_hm, g_vf, g_pi_ip, g_pi_port, (int)g_pi_online,
        (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
        (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL),
        (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM), (long long)(now / 1000000));
    httpd_resp_set_type(req, "application/json");
    httpd_resp_send(req, o, n);
    free(o);
    return ESP_OK;
}

// /set?size=&q=&xclk=&fbn=&encn=&sub=420|422&uyvy=0|1&fps=&sat=&con=&bri=&sharp=&ae=&hm=&vf=&motion=0|1&msens=&mmin=
//      &awb=&wbmode=&aec=&aec2=&agc=&agc_gain=&aec_value=&lenc=&bpc=&wpc=&raw_gma=&denoise=&reg=0xADDR:0xMASK:0xVAL
static esp_err_t set_handler(httpd_req_t *req)
{
    char q[512], v[32];
    if (httpd_req_get_url_query_str(req, q, sizeof q) != ESP_OK) q[0] = 0;
    bool restart = false;
#define QI(k) (httpd_query_key_value(q, k, v, sizeof v) == ESP_OK)
    if (QI("size")) { g_fs = fs_from(v, g_fs); restart = true; }
    if (QI("xclk")) { g_xclk = clampi(atoi(v), 5, 24); restart = true; }
    if (QI("fbn")) { g_fbn = clampi(atoi(v), 1, 3); restart = true; }
    if (QI("q")) { g_q = clampi(atoi(v), 4, 63); }
    if (QI("encn")) g_enc_n = clampi(atoi(v), 1, 2);
    if (QI("sub")) g_sub = atoi(v) == 420 ? 420 : 422;
    if (QI("uyvy")) g_uyvy = atoi(v) ? 1 : 0;
    if (QI("fps")) g_fps = clampi(atoi(v), 1, 60);
    if (QI("sat")) g_sat = clampi(atoi(v), -2, 2);
    if (QI("con")) g_con = clampi(atoi(v), -2, 2);
    if (QI("bri")) g_bri = clampi(atoi(v), -2, 2);
    if (QI("sharp")) g_sharp = clampi(atoi(v), -2, 2);
    if (QI("ae")) g_ae = clampi(atoi(v), -2, 2);
    if (QI("hm")) g_hm = atoi(v) ? 1 : 0;
    if (QI("vf")) g_vf = atoi(v) ? 1 : 0;
    if (QI("motion")) ai_set(atoi(v) != 0);
    if (QI("msens")) g_msens = clampi(atoi(v), 3, 120);
    if (QI("mmin")) g_mmin = clampi(atoi(v), 1, 400);
    if (restart) restart_camera();
    sensor_t *s = g_cam_ok ? esp_camera_sensor_get() : nullptr;
    if (s) {
        apply_sensor(s);
        struct { const char *k; int (*f)(sensor_t *, int); } t[] = {
            {"awb", s->set_whitebal}, {"awb_gain", s->set_awb_gain}, {"wbmode", s->set_wb_mode},
            {"aec", s->set_exposure_ctrl}, {"aec2", s->set_aec2}, {"aec_value", s->set_aec_value},
            {"agc", s->set_gain_ctrl}, {"agc_gain", s->set_agc_gain}, {"lenc", s->set_lenc}, {"bpc", s->set_bpc},
            {"wpc", s->set_wpc}, {"raw_gma", s->set_raw_gma}, {"denoise", s->set_denoise},
            {"special", s->set_special_effect}, {"colorbar", s->set_colorbar},
        };
        for (auto &e : t) if (e.f && QI(e.k)) e.f(s, atoi(v));
        if (s->set_gainceiling && QI("gainceiling")) s->set_gainceiling(s, (gainceiling_t)atoi(v));
        if (s->set_reg && QI("reg")) {
            unsigned r, m, val;
            if (sscanf(v, "%x:%x:%x", &r, &m, &val) == 3) s->set_reg(s, r, m, val);
        }
    }
    if (!QI("save") || atoi(v) != 0) settings_save();
#undef QI
    return status_handler(req);
}

static void reg(httpd_handle_t h, const char *uri, httpd_method_t m, esp_err_t (*f)(httpd_req_t *))
{
    httpd_uri_t u = {}; u.uri = uri; u.method = m; u.handler = f;
    httpd_register_uri_handler(h, &u);
}

static void http_start(void)
{
    httpd_config_t c = HTTPD_DEFAULT_CONFIG();
    c.server_port = 80; c.ctrl_port = 32768; c.stack_size = 6144; c.max_uri_handlers = 16; c.lru_purge_enable = true;
    httpd_handle_t h = nullptr;
    if (httpd_start(&h, &c) == ESP_OK) {
        reg(h, "/", HTTP_GET, landing_handler);
        reg(h, "/info", HTTP_GET, info_handler);
        reg(h, "/pair", HTTP_GET, pair_handler);
        reg(h, "/settings", HTTP_GET, settings_handler);
        reg(h, "/snap", HTTP_GET, snap_handler);
        reg(h, "/capture", HTTP_GET, snap_handler);
        reg(h, "/status", HTTP_GET, status_handler);
        reg(h, "/set", HTTP_GET, set_handler);
        reg(h, "/ai", HTTP_GET, ai_get_handler);
        reg(h, "/ai", HTTP_POST, ai_post_handler);
        reg(h, "/ai/status", HTTP_GET, ai_status_handler);
    }
    httpd_config_t c2 = HTTPD_DEFAULT_CONFIG();
    c2.server_port = 81; c2.ctrl_port = 32769; c2.stack_size = 6144; c2.max_open_sockets = 3;
    c2.send_wait_timeout = 10; c2.lru_purge_enable = true;
    httpd_handle_t h2 = nullptr;
    if (httpd_start(&h2, &c2) == ESP_OK) reg(h2, "/stream", HTTP_GET, stream_handler);
}

// ---- Wi-Fi setup access point (only when no Wi-Fi is saved) ----
static void url_decode(char *s)
{
    char *o = s;
    for (; *s; s++) {
        if (*s == '+') *o++ = ' ';
        else if (*s == '%' && s[1] && s[2]) { char hx[3] = {s[1], s[2], 0}; *o++ = (char)strtol(hx, nullptr, 16); s += 2; }
        else *o++ = *s;
    }
    *o = 0;
}
static esp_err_t setup_page(httpd_req_t *req)
{
    const char *p = "<!doctype html><meta name=viewport content=width=device-width,initial-scale=1><title>ESP32-CAM setup</title>"
        "<body style=\"font:16px sans-serif;padding:16px\"><h3>ESP32-CAM Wi-Fi</h3><form action=/save method=post>"
        "<p>Network<br><input name=ssid maxlength=32></p><p>Password<br><input name=pass type=password maxlength=64></p>"
        "<button>Save and restart</button></form></body>";
    httpd_resp_set_type(req, "text/html");
    return httpd_resp_send(req, p, HTTPD_RESP_USE_STRLEN);
}
static esp_err_t setup_save(httpd_req_t *req)
{
    char b[256] = {0}, ssid[33] = {0}, pass[65] = {0};
    int n = httpd_req_recv(req, b, sizeof b - 1);
    if (n <= 0) return httpd_resp_send_500(req);
    b[n] = 0;
    if (httpd_query_key_value(b, "ssid", ssid, sizeof ssid) != ESP_OK || !ssid[0]) return setup_page(req);
    httpd_query_key_value(b, "pass", pass, sizeof pass);
    url_decode(ssid); url_decode(pass);
    nvs_handle_t h;
    if (nvs_open("wifi", NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_str(h, "ssid", ssid); nvs_set_str(h, "pass", pass); nvs_commit(h); nvs_close(h);
    }
    memset(pass, 0, sizeof pass); memset(b, 0, sizeof b);
    httpd_resp_send(req, "Saved. Restarting.", HTTPD_RESP_USE_STRLEN);
    printf("Wi-Fi saved from setup page, restarting\n");
    vTaskDelay(pdMS_TO_TICKS(800));
    esp_restart();
    return ESP_OK;
}

// ---- Wi-Fi ----
static volatile int64_t g_wifi_down_since = 0;
static void on_wifi(void *, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && (id == WIFI_EVENT_STA_START || id == WIFI_EVENT_STA_DISCONNECTED)) {
        if (id == WIFI_EVENT_STA_DISCONNECTED) {
            if (!g_wifi_down_since) g_wifi_down_since = esp_timer_get_time();
            printf("WIFI_DOWN\n");
        }
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        g_wifi_down_since = 0;
        printf("WIFI_UP " IPSTR "\n", IP2STR(&e->ip_info.ip));
    }
}

static bool wifi_start(void)
{
    esp_netif_init();
    esp_event_loop_create_default();
    wifi_config_t wc = {};
    nvs_handle_t h;
    size_t sl = sizeof wc.sta.ssid, pl = sizeof wc.sta.password;
    bool ok = nvs_open("wifi", NVS_READONLY, &h) == ESP_OK;
    if (ok) {
        ok = nvs_get_str(h, "ssid", (char *)wc.sta.ssid, &sl) == ESP_OK && wc.sta.ssid[0];
        if (ok && nvs_get_str(h, "pass", (char *)wc.sta.password, &pl) != ESP_OK) wc.sta.password[0] = 0;
        nvs_close(h);
    }
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    if (!ok) {
        printf("NEED_WIFI: open the ESP32CAM-Setup access point, then http://192.168.4.1/\n");
        esp_netif_create_default_wifi_ap();
        esp_wifi_init(&cfg);
        esp_wifi_set_storage(WIFI_STORAGE_RAM);
        wifi_config_t ap = {};
        strcpy((char *)ap.ap.ssid, "ESP32CAM-Setup"); ap.ap.ssid_len = strlen("ESP32CAM-Setup");
        ap.ap.channel = 6; ap.ap.max_connection = 2; ap.ap.authmode = WIFI_AUTH_OPEN;
        esp_wifi_set_mode(WIFI_MODE_AP);
        esp_wifi_set_config(WIFI_IF_AP, &ap);
        esp_wifi_start();
        httpd_config_t c = HTTPD_DEFAULT_CONFIG();
        httpd_handle_t s = nullptr;
        if (httpd_start(&s, &c) == ESP_OK) { reg(s, "/", HTTP_GET, setup_page); reg(s, "/save", HTTP_POST, setup_save); }
        return false;
    }
    esp_netif_t *nf = esp_netif_create_default_wifi_sta();
    esp_netif_set_hostname(nf, g_host);
    esp_wifi_init(&cfg);
    esp_wifi_set_storage(WIFI_STORAGE_RAM);
    esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_wifi, nullptr);
    esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_wifi, nullptr);
    printf("WIFI_FROM_NVS\n");
    esp_wifi_set_mode(WIFI_MODE_STA);
    esp_wifi_set_config(WIFI_IF_STA, &wc);
    memset(&wc, 0, sizeof wc);
    esp_wifi_set_ps(WIFI_PS_NONE);
    esp_wifi_start();
    return true;
}

extern "C" void app_main(void)
{
    if (nvs_flash_init() != ESP_OK) printf("NVS init failed (left as is)\n");
    g_mux = xSemaphoreCreateMutex();
    g_cam_mux = xSemaphoreCreateMutex();
    g_motion_mux = xSemaphoreCreateMutex();
    uint8_t mac[6] = {0};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(g_host, sizeof g_host, "esp32cam-%02x%02x%02x", mac[3], mac[4], mac[5]);
    printf(FW_NAME " %s\n", g_host);
    settings_load();
    if (!wifi_start()) {
        while (1) vTaskDelay(pdMS_TO_TICKS(1000));   // setup access point only
    }
    if (mdns_init() == ESP_OK) {
        mdns_hostname_set(g_host);
        mdns_service_add(nullptr, "_http", "_tcp", 81, nullptr, 0);
        mdns_service_add(nullptr, "_esp32cam", "_tcp", 81, nullptr, 0);
    }
    printf("PI %s:%d\n", g_pi_ip[0] ? g_pi_ip : "(not paired)", g_pi_port);
    xTaskCreatePinnedToCore(frame_task, "frame0", 6144, (void *)0, 5, nullptr, 1);
    xTaskCreatePinnedToCore(frame_task, "frame1", 6144, (void *)1, 5, nullptr, 0);
    xTaskCreatePinnedToCore(pi_task, "pi", 3072, nullptr, 1, nullptr, 0);
    http_start();
    uint32_t lc = 0, le = 0, ls = 0;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(5000));
        printf("STAT cap %.1f out %.1f sent %.1f fps | %s %s q%d %lu B enc %.0f ms | motion %d score %d ev %lu | "
               "heap %u min %u psram %u\n",
               (c_cap - lc) / 5.0, (c_enc - le) / 5.0, (c_sent - ls) / 5.0, g_hwjpeg ? "hw" : "sw", fs_name(g_fs), g_q,
               (unsigned long)c_last_bytes, last_enc_ms, (int)g_motion, g_mscore, (unsigned long)c_motion_events,
               (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
               (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL),
               (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
        lc = c_cap; le = c_enc; ls = c_sent;
        if (g_wifi_down_since && esp_timer_get_time() - g_wifi_down_since > 60000000LL) esp_restart();
    }
}
