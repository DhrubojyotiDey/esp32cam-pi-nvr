// ESP32-S3 N16R8 + OV3660 bench firmware (2026-12-25).
//
// - Camera: JPEG straight from the OV3660's own encoder (the NVR build used the GC2145 path:
//   RGB565 capture plus software JPEG, which is what made it slow).
// - :81/stream  MJPEG, the URL the Pi worker esp32cam-580978 already pulls, so the Pi's own
//   capture_fps is the "fps on the Pi" figure. One part is sent per new camera frame.
// - :80/status  JSON counters.  :80/set?k=v...  change settings (see set_handler).  :80/capture  JPEG.
// - Optional detection on core 1: Espressif esp-dl human_face_detect (MSR+MNP) or pedestrian_detect
//   (pico) on a scaled-down decode of every Nth frame. Results appear in /status, boxes in frame pixels.
// - :80/update  new firmware over Wi-Fi from the Pi, see wireless_update.h. Wi-Fi and settings are kept.
// - Wi-Fi: the SSID/password the NVR firmware saved in NVS ("wifi" namespace). Never printed.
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
#include "esp_http_client.h"
#include "lwip/sockets.h"
#include "human_face_detect.hpp"
#include "pedestrian_detect.hpp"
#include "esp_mac.h"
#include "wireless_update.h"

#define FW_BOARD   "esp32s3cam-n16r8"   // wireless updates are accepted only for the same board type
#define FW_VERSION "s3-1.2"

static const char *TAG = "bench";

// ---- camera pins: same map as the NVR firmware's CAMERA_MODEL_ESP32S3_N16R8 ----
#define PIN_XCLK 15
#define PIN_SIOD 4
#define PIN_SIOC 5
#define PIN_D7 16
#define PIN_D6 17
#define PIN_D5 18
#define PIN_D4 12
#define PIN_D3 10
#define PIN_D2 8
#define PIN_D1 9
#define PIN_D0 11
#define PIN_VSYNC 6
#define PIN_HREF 7
#define PIN_PCLK 13

// ---- settings (changed with /set) ----
static framesize_t g_fs = FRAMESIZE_XGA;   // 1024x768: 27 fps on the Pi (2026-12-25 sweep)
static int g_q = 12;
static int g_xclk_mhz = 20;
static int g_fb = 3;
static int g_det = 2;     // 0 off, 1 face, 2 person
static int g_every = 3;   // run detection on every Nth new frame
static int g_dscale = 2;  // decode scale for detection: 1, 2, 4, 8
static int g_sat = 2, g_con = 1, g_ae = -2;
// Pi hub address: the pairing entry the NVR firmware saved (NVS "pair": ip, port). Person detections are
// POSTed to http://<ip>:<port>/api/v1/detections so the hub's doorbell alerts can use them.
static char g_hub_ip[40] = "";
static int g_hub_port = 8080;
static char g_post_body[768];
static TaskHandle_t g_post_task = nullptr;
static uint32_t c_post_ok = 0, c_post_fail = 0;   // colour tuning chosen on 2026-12-25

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
    if (nvs_get_i32(h, "q", &v) == ESP_OK) g_q = v;
    if (nvs_get_i32(h, "xclk", &v) == ESP_OK) g_xclk_mhz = v;
    if (nvs_get_i32(h, "det", &v) == ESP_OK) g_det = v;
    if (nvs_get_i32(h, "every", &v) == ESP_OK) g_every = v;
    if (nvs_get_i32(h, "dscale", &v) == ESP_OK) g_dscale = v;
    if (nvs_get_i32(h, "sat", &v) == ESP_OK) g_sat = v;
    if (nvs_get_i32(h, "con", &v) == ESP_OK) g_con = v;
    if (nvs_get_i32(h, "ae", &v) == ESP_OK) g_ae = v;
    nvs_close(h);
}
static void settings_save(void)
{
    nvs_handle_t h;
    if (nvs_open("s3bench", NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_i32(h, "fs", g_fs); nvs_set_i32(h, "q", g_q); nvs_set_i32(h, "xclk", g_xclk_mhz);
    nvs_set_i32(h, "det", g_det); nvs_set_i32(h, "every", g_every); nvs_set_i32(h, "dscale", g_dscale);
    nvs_set_i32(h, "sat", g_sat); nvs_set_i32(h, "con", g_con); nvs_set_i32(h, "ae", g_ae);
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
    return !strcmp(ip, g_hub_ip);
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

static bool cam_start(void)
{
    camera_config_t c = {};
    c.pin_pwdn = -1; c.pin_reset = -1; c.pin_xclk = PIN_XCLK;
    c.pin_sccb_sda = PIN_SIOD; c.pin_sccb_scl = PIN_SIOC;
    c.pin_d7 = PIN_D7; c.pin_d6 = PIN_D6; c.pin_d5 = PIN_D5; c.pin_d4 = PIN_D4;
    c.pin_d3 = PIN_D3; c.pin_d2 = PIN_D2; c.pin_d1 = PIN_D1; c.pin_d0 = PIN_D0;
    c.pin_vsync = PIN_VSYNC; c.pin_href = PIN_HREF; c.pin_pclk = PIN_PCLK;
    c.xclk_freq_hz = g_xclk_mhz * 1000000;
    c.ledc_timer = LEDC_TIMER_0; c.ledc_channel = LEDC_CHANNEL_0;
    c.pixel_format = PIXFORMAT_JPEG;
    c.frame_size = g_fs;
    c.jpeg_quality = g_q;
    c.fb_count = g_fb;
    c.fb_location = CAMERA_FB_IN_PSRAM;
    c.grab_mode = CAMERA_GRAB_LATEST;
    esp_err_t e = esp_camera_init(&c);
    if (e != ESP_OK) { ESP_LOGE(TAG, "camera init %s", esp_err_to_name(e)); return false; }
    sensor_t *s = esp_camera_sensor_get();
    s->set_saturation(s, g_sat); s->set_contrast(s, g_con); s->set_ae_level(s, g_ae);
    printf("CAM PID 0x%04x %s q%d xclk %d MHz fb %d sat %d con %d ae %d\n", s->id.PID, fs_name(g_fs), g_q,
           g_xclk_mhz, g_fb, g_sat, g_con, g_ae);
    return true;
}

// ---- capture task (core 0): newest frame into g_jpg ----
static void cap_task(void *)
{
    while (1) {
        park_for_update(&g_cap_parked);
        if (g_reinit || !g_cam_ok) {
            if (g_cam_ok) { esp_camera_deinit(); g_cam_ok = false; }
            g_cam_ok = cam_start();
            g_reinit = false;
            if (!g_cam_ok) { vTaskDelay(pdMS_TO_TICKS(1000)); continue; }
        }
        camera_fb_t *fb = esp_camera_fb_get();
        if (!fb) { c_cap_fail++; continue; }
        xSemaphoreTake(g_mux, portMAX_DELAY);
        int nxt = g_cur < 0 ? 0 : 1 - g_cur;
        if (fb->len > g_jpg_cap) {
            size_t cap = fb->len + 64 * 1024;
            uint8_t *a = (uint8_t *)heap_caps_realloc(g_jpg[0], cap, MALLOC_CAP_SPIRAM);
            if (a) g_jpg[0] = a;
            uint8_t *b = (uint8_t *)heap_caps_realloc(g_jpg[1], cap, MALLOC_CAP_SPIRAM);
            if (b) g_jpg[1] = b;
            if (a && b) g_jpg_cap = cap;
            if (!a || !b) g_cur = -1;   // a buffer may have moved or failed: drop the old frame
            nxt = 0;
        }
        if (fb->len <= g_jpg_cap) {
            memcpy(g_jpg[nxt], fb->buf, fb->len);
            g_jpg_len[nxt] = fb->len;
            g_cur = nxt; g_w = fb->width; g_h = fb->height;
            g_seq++;
            c_cap++; c_last_bytes = fb->len;
        }
        xSemaphoreGive(g_mux);
        esp_camera_fb_return(fb);
    }
}

// Copy the newest frame if it is newer than *seq. Returns its length, or 0.
static size_t take_frame(uint32_t *seq, uint8_t **buf, size_t *cap, uint16_t *w, uint16_t *h)
{
    size_t n = 0;
    xSemaphoreTake(g_mux, portMAX_DELAY);
    if (g_cur >= 0 && g_seq != *seq) {
        n = g_jpg_len[g_cur];
        if (n > *cap) {
            uint8_t *p = (uint8_t *)heap_caps_realloc(*buf, n + 64 * 1024, MALLOC_CAP_SPIRAM);
            if (p) { *buf = p; *cap = n + 64 * 1024; } else n = 0;
        }
        if (n) { memcpy(*buf, g_jpg[g_cur], n); *seq = g_seq; if (w) *w = g_w; if (h) *h = g_h; }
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
static void det_task(void *)
{
    HumanFaceDetect *face = nullptr;
    PedestrianDetect *ped = nullptr;
    uint8_t *jb = nullptr, *rgb = nullptr; size_t jcap = 0, rgb_cap = 0;
    uint32_t seq = 0, seen = 0;
    while (1) {
        park_for_update(&g_det_parked);
        int det = g_det;
        if (!det) { vTaskDelay(pdMS_TO_TICKS(100)); continue; }
        uint16_t w = 0, h = 0;
        size_t n = take_frame(&seq, &jb, &jcap, &w, &h);
        if (!n) { vTaskDelay(pdMS_TO_TICKS(2)); continue; }
        int every = g_every < 1 ? 1 : g_every;
        if (++seen % every) continue;
        int ds = g_dscale >= 8 ? 8 : g_dscale >= 4 ? 4 : g_dscale >= 2 ? 2 : 1;
        // esp_new_jpeg (SIMD decoder, as esp-dl uses) scaled to w/ds x h/ds; sizes must be multiples of 8.
        int ow = (w / ds) & ~7, oh = (h / ds) & ~7;
        size_t need = (size_t)ow * oh * 3;
        if (need > rgb_cap) {
            heap_caps_free(rgb);
            rgb = (uint8_t *)heap_caps_aligned_alloc(16, need, MALLOC_CAP_SPIRAM); rgb_cap = rgb ? need : 0;
            if (!rgb) { c_det_err++; continue; }
        }
        int64_t t0 = esp_timer_get_time();
        jpeg_dec_config_t jcfg = {};
        jcfg.output_type = JPEG_PIXEL_FORMAT_RGB888;
        if (ds > 1) { jcfg.scale.width = ow; jcfg.scale.height = oh; }
        jcfg.rotate = JPEG_ROTATE_0D;
        jpeg_dec_handle_t jd = nullptr;
        if (jpeg_dec_open(&jcfg, &jd) != JPEG_ERR_OK) { c_det_err++; continue; }
        jpeg_dec_io_t io = {};
        io.inbuf = jb; io.inbuf_len = n;
        jpeg_dec_header_info_t hi = {};
        bool ok = jpeg_dec_parse_header(jd, &io, &hi) == JPEG_ERR_OK;
        if (ok) { io.outbuf = rgb; ok = jpeg_dec_process(jd, &io) == JPEG_ERR_OK; }
        jpeg_dec_close(jd);
        if (!ok) { c_det_err++; continue; }
        struct { uint16_t width, height; } jo = { (uint16_t)(ds > 1 ? ow : hi.width), (uint16_t)(ds > 1 ? oh : hi.height) };
        int64_t t1 = esp_timer_get_time();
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
            if (!ped) ped = new PedestrianDetect();
            res = &ped->run(img);
        }
        int64_t t2 = esp_timer_get_time();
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
                "{\"camera\":\"esp32cam-580978\",\"engine\":\"esp32\",\"iw\":%u,\"ih\":%u,\"inference_ms\":%.0f,\"detections\":[",
                w, h, last_det_ms);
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
    while (e == ESP_OK && !g_updating) {
        size_t n = take_frame(&seq, &buf, &cap, nullptr, nullptr);
        if (!n) { vTaskDelay(pdMS_TO_TICKS(2)); continue; }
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

static esp_err_t capture_handler(httpd_req_t *req)
{
    uint8_t *buf = nullptr; size_t cap = 0; uint32_t seq = 0;
    size_t n = 0;
    for (int i = 0; i < 400 && !n; i++) { n = take_frame(&seq, &buf, &cap, nullptr, nullptr); if (!n) vTaskDelay(pdMS_TO_TICKS(5)); }
    if (!n) { httpd_resp_send_500(req); return ESP_FAIL; }
    httpd_resp_set_type(req, "image/jpeg");
    httpd_resp_send(req, (const char *)buf, n);
    free(buf);
    return ESP_OK;
}

static uint32_t s_last_cap = 0, s_last_sent = 0, s_last_det = 0;
static int64_t s_last_t = 0;
static esp_err_t status_handler(httpd_req_t *req)
{
    int64_t now = esp_timer_get_time();
    float dt = s_last_t ? (now - s_last_t) / 1e6f : 0;
    float fc = dt > 0 ? (c_cap - s_last_cap) / dt : 0, fsent = dt > 0 ? (c_sent - s_last_sent) / dt : 0;
    float fd = dt > 0 ? (c_det_runs - s_last_det) / dt : 0;
    s_last_t = now; s_last_cap = c_cap; s_last_sent = c_sent; s_last_det = c_det_runs;
    sensor_t *s = g_cam_ok ? esp_camera_sensor_get() : nullptr;
    char det[512];
    xSemaphoreTake(g_mux, portMAX_DELAY);
    strlcpy(det, g_det_json, sizeof det);
    uint16_t w = g_w, h = g_h;
    xSemaphoreGive(g_mux);
    char *out = (char *)malloc(2048);
    if (!out) { httpd_resp_send_500(req); return ESP_FAIL; }
    int n = snprintf(out, 2048,
        "{\"size\":\"%s\",\"w\":%u,\"h\":%u,\"q\":%d,\"xclk\":%d,\"fb\":%d,\"cap_fps\":%.2f,\"sent_fps\":%.2f,"
        "\"frames\":%lu,\"sent\":%lu,\"cap_fail\":%lu,\"bytes\":%lu,\"clients\":%d,"
        "\"det\":%d,\"every\":%d,\"dscale\":%d,\"bgr\":%d,\"det_runs\":%lu,\"det_hits\":%lu,\"det_err\":%lu,"
        "\"det_fps\":%.2f,\"decode_ms\":%.1f,\"det_ms\":%.1f,\"boxes\":%s,"
        "\"sat\":%d,\"con\":%d,\"bri\":%d,\"sharp\":%d,\"awb\":%d,\"awb_gain\":%d,\"wbmode\":%d,\"aec\":%d,"
        "\"aec2\":%d,\"ae_level\":%d,\"aec_value\":%d,\"agc\":%d,\"agc_gain\":%d,\"gainceiling\":%d,\"lenc\":%d,"
        "\"bpc\":%d,\"wpc\":%d,\"raw_gma\":%d,\"denoise\":%d,\"hmirror\":%d,\"vflip\":%d,"
        "\"hub\":\"%s:%d\",\"post_ok\":%lu,\"post_fail\":%lu,\"heap\":%u,\"psram\":%u,\"up_s\":%lld}",
        fs_name(g_fs), w, h, g_q, g_xclk_mhz, g_fb, fc, fsent, (unsigned long)c_cap, (unsigned long)c_sent,
        (unsigned long)c_cap_fail, (unsigned long)c_last_bytes, g_clients, g_det, g_every, g_dscale, g_bgr,
        (unsigned long)c_det_runs, (unsigned long)c_det_hits, (unsigned long)c_det_err, fd, last_decode_ms,
        last_det_ms, det,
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
    httpd_resp_send(req, out, n);
    free(out);
    return ESP_OK;
}

// /set?size=VGA&q=12&xclk=20&fb=3   restarts the camera
// /set?det=0|1|2&every=3&dscale=2&bgr=0
// /set?sat=&con=&bri=&sharp=&denoise=&awb=&awb_gain=&wbmode=&aec=&aec2=&ae_level=&aec_value=&agc=&agc_gain=
//      &gainceiling=&lenc=&bpc=&wpc=&raw_gma=&hmirror=&vflip=&special=&reg=0xADDR:0xMASK:0xVAL
static esp_err_t set_handler(httpd_req_t *req)
{
    char q[512], v[32];
    if (httpd_req_get_url_query_str(req, q, sizeof q) != ESP_OK) q[0] = 0;
    bool restart = false;
    if (httpd_query_key_value(q, "size", v, sizeof v) == ESP_OK) { g_fs = fs_from(v); restart = true; }
    if (httpd_query_key_value(q, "q", v, sizeof v) == ESP_OK) { g_q = atoi(v); restart = true; }
    if (httpd_query_key_value(q, "xclk", v, sizeof v) == ESP_OK) { g_xclk_mhz = atoi(v); restart = true; }
    if (httpd_query_key_value(q, "fb", v, sizeof v) == ESP_OK) { g_fb = atoi(v); restart = true; }
    if (httpd_query_key_value(q, "det", v, sizeof v) == ESP_OK) { g_det = atoi(v); c_det_runs = c_det_hits = 0; }
    if (httpd_query_key_value(q, "every", v, sizeof v) == ESP_OK) g_every = atoi(v);
    if (httpd_query_key_value(q, "dscale", v, sizeof v) == ESP_OK) g_dscale = atoi(v);
    if (httpd_query_key_value(q, "bgr", v, sizeof v) == ESP_OK) g_bgr = atoi(v);
    if (restart) {
        g_reinit = true;
        for (int i = 0; i < 500 && g_reinit; i++) vTaskDelay(pdMS_TO_TICKS(10));
        c_cap = c_sent = 0;
    }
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
    if (httpd_query_key_value(q, "sat", v, sizeof v) == ESP_OK) g_sat = atoi(v);
    if (httpd_query_key_value(q, "con", v, sizeof v) == ESP_OK) g_con = atoi(v);
    if (httpd_query_key_value(q, "ae_level", v, sizeof v) == ESP_OK) g_ae = atoi(v);
    if (httpd_query_key_value(q, "save", v, sizeof v) != ESP_OK || atoi(v) != 0) settings_save();  // save=0 to try without saving
    return status_handler(req);
}

static void http_start(void)
{
    httpd_config_t c = HTTPD_DEFAULT_CONFIG();
    c.server_port = 80; c.ctrl_port = 32768; c.core_id = 0; c.stack_size = 8192;
    httpd_handle_t h = nullptr;
    if (httpd_start(&h, &c) == ESP_OK) {
        httpd_uri_t u1 = {}; u1.uri = "/status"; u1.method = HTTP_GET; u1.handler = status_handler;
        httpd_uri_t u2 = {}; u2.uri = "/set"; u2.method = HTTP_GET; u2.handler = set_handler;
        httpd_uri_t u3 = {}; u3.uri = "/capture"; u3.method = HTTP_GET; u3.handler = capture_handler;
        httpd_register_uri_handler(h, &u1); httpd_register_uri_handler(h, &u2); httpd_register_uri_handler(h, &u3);
        wu_register(h);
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

// ---- Wi-Fi from the NVR firmware's saved settings ----
static void on_wifi(void *, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && (id == WIFI_EVENT_STA_START || id == WIFI_EVENT_STA_DISCONNECTED)) {
        if (id == WIFI_EVENT_STA_DISCONNECTED) printf("WIFI_DOWN\n");
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        printf("WIFI_UP " IPSTR "\n", IP2STR(&e->ip_info.ip));
    }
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
    wifi_config_t wc = {};
    nvs_handle_t h;
    size_t sl = sizeof wc.sta.ssid, pl = sizeof wc.sta.password;
    bool ok = nvs_open("wifi", NVS_READONLY, &h) == ESP_OK;
    if (ok) {
        ok = nvs_get_str(h, "ssid", (char *)wc.sta.ssid, &sl) == ESP_OK &&
             nvs_get_str(h, "pass", (char *)wc.sta.password, &pl) == ESP_OK && wc.sta.ssid[0];
        nvs_close(h);
    }
    printf(ok ? "WIFI_FROM_NVS\n" : "NEED_WIFI (no saved Wi-Fi in NVS)\n");
    esp_wifi_set_mode(WIFI_MODE_STA);
    if (ok) esp_wifi_set_config(WIFI_IF_STA, &wc);
    memset(&wc, 0, sizeof wc);
    esp_wifi_set_ps(WIFI_PS_NONE);
    esp_wifi_start();
}

extern "C" void app_main(void)
{
    if (nvs_flash_init() != ESP_OK) printf("NVS init failed (left as is)\n");
    g_mux = xSemaphoreCreateMutex();
    puts(WU_FILE_TAG(FW_BOARD, FW_VERSION));     // the Pi looks for this text in the .bin file
    static char id[24]; uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(id, sizeof id, "esp32cam-%02x%02x%02x", mac[3], mac[4], mac[5]);
    static const WirelessUpdate update = {FW_BOARD, FW_VERSION, id, from_pi, stop_for_update, camera_works};
    wu_begin(update);
    settings_load();
    wifi_start();
    xTaskCreatePinnedToCore(cap_task, "cap", 6144, nullptr, 6, nullptr, 0);
    printf("HUB %s:%d\n", g_hub_ip[0] ? g_hub_ip : "(none)", g_hub_port);
    xTaskCreatePinnedToCore(post_task, "post", 6144, nullptr, 2, &g_post_task, 0);
    xTaskCreatePinnedToCore(det_task, "det", 16384, nullptr, 3, nullptr, 1);
    http_start();
    uint32_t lc = 0, ls = 0;
    while (1) {
        vTaskDelay(pdMS_TO_TICKS(5000));
        if (g_updating) continue;
        wu_poll();
        printf("STAT cap %.1f sent %.1f fps | %s q%d %lu B | det %d runs %lu hits %lu %.0f+%.0f ms | heap %u psram %u\n",
               (c_cap - lc) / 5.0, (c_sent - ls) / 5.0, fs_name(g_fs), g_q, (unsigned long)c_last_bytes, g_det,
               (unsigned long)c_det_runs, (unsigned long)c_det_hits, last_decode_ms, last_det_ms,
               (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
               (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
        lc = c_cap; ls = c_sent;
    }
}
