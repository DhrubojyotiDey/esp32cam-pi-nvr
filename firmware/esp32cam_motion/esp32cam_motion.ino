// ESP32-CAM (AI-Thinker, classic ESP32) camera for the Pi NVR, with on-board motion detection.
//
// Arduino IDE settings
//   Board: "AI Thinker ESP32-CAM" (esp32 by Espressif, core 3.x)
//   PSRAM: Enabled          Partition scheme: "Huge APP (3MB No OTA/1MB SPIFFS)" or the default
//   Erase All Flash Before Sketch Upload: Disabled  (keeps the saved Wi-Fi and the Pi pairing)
//   Upload: IO0 to GND, press RESET, upload, then remove IO0 from GND and press RESET again.
//
// What it does
//   - Same contract the Pi already uses: mDNS name esp32cam-xxxxxx, :81/stream (MJPEG), :80/info,
//     /pair?port=, /settings, /snap, /ai (GET ?state=0|1, POST {"enabled":bool}), /ai/status.
//     "/" redirects to the Pi's page when the Pi is online.
//   - Wi-Fi is read from the saved settings (Preferences "wifi": ssid/pass), never printed. If none is
//     saved, it opens the "ESP32CAM-Setup" access point; browse to http://192.168.4.1/ and enter it there.
//   - Sensor with its own JPEG (OV2640/OV3660/OV5640): frames go out as the sensor makes them.
//     Sensor without JPEG (GC2145 etc.): captured as YUV422 and converted to JPEG by two tasks, one per
//     CPU core, so two frames are encoded at once.
//   - No person/face model: Espressif only ships those for ESP32-S3/P4. Motion detection instead, on a
//     40x30 brightness grid, about 10 checks a second. Results: /ai/status, /status, serial "MOTION".
//   - Extra: /status (JSON with fps, sizes, motion, memory), /set?... (tuning, see set_handler).

#include <WiFi.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include "esp_camera.h"
#include "esp_http_server.h"
#include "esp_timer.h"
#include "img_converters.h"
#include "lwip/sockets.h"

#define FW_NAME "ESP32CAM-MOTION 1.0"

// AI-Thinker pin map
#define PWDN_GPIO_NUM 32
#define RESET_GPIO_NUM -1
#define XCLK_GPIO_NUM 0
#define SIOD_GPIO_NUM 26
#define SIOC_GPIO_NUM 27
#define Y9_GPIO_NUM 35
#define Y8_GPIO_NUM 34
#define Y7_GPIO_NUM 39
#define Y6_GPIO_NUM 36
#define Y5_GPIO_NUM 21
#define Y4_GPIO_NUM 19
#define Y3_GPIO_NUM 18
#define Y2_GPIO_NUM 5
#define VSYNC_GPIO_NUM 25
#define HREF_GPIO_NUM 23
#define PCLK_GPIO_NUM 22

// ---------- settings (Preferences "camcfg2"), changed with /settings or /set ----------
static framesize_t g_fs = FRAMESIZE_VGA;
static int g_q = 12;          // camera-style 4..63, lower = better
static int g_xclk = 20;       // MHz
static int g_fps = 20;        // frame cap
static int g_bri = 0, g_con = 1, g_sat = 1, g_sharp = 0, g_hm = 0, g_vf = 0, g_ae = 0;
static int g_enc_n = 2;       // software encoder tasks (1 or 2)
static bool g_motion_on = true;
static int g_msens = 18;      // brightness change per grid cell that counts
static int g_mmin = 4;        // changed cells (of 1200) needed for motion

static char g_host[24] = "esp32cam";
static String g_pi_ip;
static int g_pi_port = 0;
static volatile bool g_pi_online = false;

// ---------- shared state ----------
static SemaphoreHandle_t g_mux, g_cam_mux, g_motion_mux;
static uint8_t *g_jpg[2] = {nullptr, nullptr};
static size_t g_jpg_cap[2] = {0, 0}, g_jpg_len[2] = {0, 0};
static int g_cur = -1;
static uint32_t g_seq = 0;
static int64_t g_pub_ts = 0, g_next_due = 0;
static uint16_t g_w = 0, g_h = 0;
static volatile bool g_cam_ok = false, g_reinit = true, g_hwjpeg = false;
static uint16_t g_pid = 0;
static uint32_t c_cap = 0, c_out = 0, c_sent = 0, c_drop = 0, c_fail = 0, c_enc_err = 0, c_bytes = 0;
static float g_enc_ms = 0;
static int g_clients = 0;

static uint8_t g_bg[1200];
static bool g_bg_ok = false;
static volatile bool g_motion = false;
static int g_mscore = 0, g_mhold = 0, g_mbox[4] = {0, 0, 0, 0};
static int64_t g_mts = 0, g_mlast = 0;
static uint32_t c_mruns = 0, c_mevents = 0;

static int clampi(int v, int lo, int hi) { return v < lo ? lo : v > hi ? hi : v; }

static const char *fs_name(framesize_t f) {
  switch (f) {
    case FRAMESIZE_QQVGA: return "QQVGA"; case FRAMESIZE_QVGA: return "QVGA"; case FRAMESIZE_CIF: return "CIF";
    case FRAMESIZE_HVGA: return "HVGA"; case FRAMESIZE_VGA: return "VGA"; case FRAMESIZE_SVGA: return "SVGA";
    case FRAMESIZE_XGA: return "XGA"; case FRAMESIZE_HD: return "HD"; case FRAMESIZE_SXGA: return "SXGA";
    case FRAMESIZE_UXGA: return "UXGA"; default: return "?";
  }
}
static framesize_t fs_from(const char *s, framesize_t d) {
  const framesize_t all[] = {FRAMESIZE_QQVGA, FRAMESIZE_QVGA, FRAMESIZE_CIF, FRAMESIZE_HVGA, FRAMESIZE_VGA,
                             FRAMESIZE_SVGA, FRAMESIZE_XGA, FRAMESIZE_HD, FRAMESIZE_SXGA, FRAMESIZE_UXGA};
  for (framesize_t f : all) if (!strcasecmp(s, fs_name(f))) return f;
  return d;
}

static void settings_load() {
  Preferences p;
  p.begin("pair", true); g_pi_ip = p.getString("ip", ""); g_pi_port = p.getInt("port", 0); p.end();
  p.begin("camcfg2", true);
  g_fs = (framesize_t)p.getInt("fs", g_fs); g_q = p.getInt("q", g_q); g_xclk = p.getInt("xclk", g_xclk);
  g_fps = p.getInt("fps", g_fps); g_bri = p.getInt("bri", g_bri); g_con = p.getInt("con", g_con);
  g_sat = p.getInt("sat", g_sat); g_sharp = p.getInt("sharp", g_sharp); g_hm = p.getInt("hm", g_hm);
  g_vf = p.getInt("vf", g_vf); g_ae = p.getInt("ae", g_ae); g_enc_n = p.getInt("encn", g_enc_n);
  g_motion_on = p.getBool("mon", g_motion_on); g_msens = p.getInt("msens", g_msens); g_mmin = p.getInt("mmin", g_mmin);
  p.end();
}
static void settings_save() {
  Preferences p; p.begin("camcfg2", false);
  p.putInt("fs", g_fs); p.putInt("q", g_q); p.putInt("xclk", g_xclk); p.putInt("fps", g_fps);
  p.putInt("bri", g_bri); p.putInt("con", g_con); p.putInt("sat", g_sat); p.putInt("sharp", g_sharp);
  p.putInt("hm", g_hm); p.putInt("vf", g_vf); p.putInt("ae", g_ae); p.putInt("encn", g_enc_n);
  p.putBool("mon", g_motion_on); p.putInt("msens", g_msens); p.putInt("mmin", g_mmin);
  p.end();
}

// ---------- camera ----------
static void apply_sensor(sensor_t *s) {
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

static bool cam_init_fmt(pixformat_t fmt) {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0; c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM; c.pin_d1 = Y3_GPIO_NUM; c.pin_d2 = Y4_GPIO_NUM; c.pin_d3 = Y5_GPIO_NUM;
  c.pin_d4 = Y6_GPIO_NUM; c.pin_d5 = Y7_GPIO_NUM; c.pin_d6 = Y8_GPIO_NUM; c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk = XCLK_GPIO_NUM; c.pin_pclk = PCLK_GPIO_NUM; c.pin_vsync = VSYNC_GPIO_NUM; c.pin_href = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM; c.pin_sccb_scl = SIOC_GPIO_NUM; c.pin_pwdn = PWDN_GPIO_NUM; c.pin_reset = RESET_GPIO_NUM;
  c.xclk_freq_hz = g_xclk * 1000000;
  c.pixel_format = fmt;
  c.frame_size = g_fs;
  c.jpeg_quality = g_q;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.grab_mode = CAMERA_GRAB_LATEST;
  // raw YUV frames are 2 bytes/pixel: two buffers fit in 4 MB PSRAM up to XGA
  c.fb_count = (fmt != PIXFORMAT_JPEG && g_fs > FRAMESIZE_XGA) ? 1 : 2;
  if (esp_camera_init(&c) != ESP_OK) return false;
  camera_fb_t *fb = nullptr;
  for (int i = 0; i < 5 && !fb; i++) fb = esp_camera_fb_get();
  if (!fb) { esp_camera_deinit(); return false; }
  bool ok = (fmt == PIXFORMAT_JPEG) == (fb->format == PIXFORMAT_JPEG);
  esp_camera_fb_return(fb);
  if (!ok) esp_camera_deinit();
  return ok;
}

static bool cam_start() {
  g_hwjpeg = cam_init_fmt(PIXFORMAT_JPEG);
  if (g_hwjpeg) {
    sensor_t *s = esp_camera_sensor_get();
    if (s && (s->id.PID == GC2145_PID || s->id.PID == GC0308_PID || s->id.PID == GC032A_PID)) {
      esp_camera_deinit(); g_hwjpeg = false;
    }
  }
  if (!g_hwjpeg && !cam_init_fmt(PIXFORMAT_YUV422)) {
    Serial.println("camera init failed (check the ribbon cable)");
    return false;
  }
  sensor_t *s = esp_camera_sensor_get();
  g_pid = s ? s->id.PID : 0;
  apply_sensor(s);
  g_bg_ok = false;
  Serial.printf("CAM PID 0x%04x %s %s q%d xclk %d MHz encoders %d\n", g_pid, g_hwjpeg ? "sensor-JPEG" : "YUV422+software-JPEG",
                fs_name(g_fs), g_q, g_xclk, g_hwjpeg ? 1 : g_enc_n);
  return true;
}

// ---------- motion ----------
static void motion_finish(const uint8_t *cell, int fw, int fh) {
  int changed = 0, x0 = 40, y0 = 30, x1 = -1, y1 = -1;
  for (int y = 0; y < 30; y++)
    for (int x = 0; x < 40; x++) {
      int i = y * 40 + x, d = (int)cell[i] - (int)g_bg[i];
      if (g_bg_ok && (d > g_msens || d < -g_msens)) {
        changed++;
        x0 = min(x0, x); x1 = max(x1, x); y0 = min(y0, y); y1 = max(y1, y);
      }
      g_bg[i] = g_bg_ok ? (uint8_t)(((int)g_bg[i] * 7 + cell[i] + 4) / 8) : cell[i];
    }
  g_bg_ok = true;
  c_mruns++;
  bool hit = changed >= g_mmin, started = false;
  xSemaphoreTake(g_mux, portMAX_DELAY);
  g_mscore = changed;
  if (hit) {
    started = !g_motion;
    if (started) c_mevents++;
    g_motion = true; g_mhold = 3; g_mts = esp_timer_get_time();
    g_mbox[0] = x0 * fw / 40; g_mbox[1] = y0 * fh / 30;
    g_mbox[2] = (x1 - x0 + 1) * fw / 40; g_mbox[3] = (y1 - y0 + 1) * fh / 30;
  } else if (g_mhold > 0 && --g_mhold == 0) {
    g_motion = false;
  }
  xSemaphoreGive(g_mux);
  if (started) Serial.printf("MOTION start, %d cells changed\n", changed);
}

// Brightness from a YUV422 frame (average of each pixel pair's two bytes: works whichever byte order).
static void motion_from_yuv(const uint8_t *yuv, int w, int h) {
  static uint8_t cell[1200];
  for (int cy = 0; cy < 30; cy++)
    for (int cx = 0; cx < 40; cx++) {
      int sum = 0;
      for (int k = 0; k < 4; k++) {
        int px = ((cx * w / 40) + (k & 1) * (w / 80)) & ~1, py = (cy * h / 30) + (k >> 1) * (h / 60);
        const uint8_t *p = yuv + ((size_t)py * w + px) * 2;
        sum += p[0] + p[2];                 // both Y samples of the pair (YUYV); UYVY gives U+V
      }
      cell[cy * 40 + cx] = sum / 8;
    }
  motion_finish(cell, w, h);
}

// Brightness from a sensor JPEG: decode at 1/8 size to RGB565 and take green.
static void motion_from_jpeg(const uint8_t *jpg, size_t n, int w, int h) {
  static uint8_t *rgb = nullptr; static size_t cap = 0;
  static uint8_t cell[1200];
  int ow = w / 8, oh = h / 8;
  if (ow < 40 || oh < 30) return;
  size_t need = (size_t)ow * oh * 2;
  if (need > cap) { free(rgb); rgb = (uint8_t *)ps_malloc(need); cap = rgb ? need : 0; }
  if (!rgb || !jpg2rgb565(jpg, n, rgb, JPG_SCALE_8X)) return;
  for (int cy = 0; cy < 30; cy++)
    for (int cx = 0; cx < 40; cx++) {
      const uint8_t *p = rgb + (((size_t)(cy * oh / 30)) * ow + cx * ow / 40) * 2;
      uint16_t v = (p[0] << 8) | p[1];        // jpg2rgb565 writes big-endian
      cell[cy * 40 + cx] = ((v >> 5) & 0x3F) << 2;
    }
  motion_finish(cell, w, h);
}

static bool motion_due() {
  if (!g_motion_on) return false;
  int64_t now = esp_timer_get_time();
  if (now - g_mlast < 100000) return false;
  if (xSemaphoreTake(g_motion_mux, 0) != pdTRUE) return false;
  g_mlast = now;
  return true;
}

// ---------- newest frame (two encoders can finish out of order) ----------
static void publish(const uint8_t *jpg, size_t n, int w, int h, int64_t ts) {
  xSemaphoreTake(g_mux, portMAX_DELAY);
  if (ts < g_pub_ts) { xSemaphoreGive(g_mux); c_drop++; return; }
  int nxt = g_cur < 0 ? 0 : 1 - g_cur;
  if (n > g_jpg_cap[nxt]) {
    uint8_t *p = (uint8_t *)ps_realloc(g_jpg[nxt], n + 32768);
    if (!p) { xSemaphoreGive(g_mux); c_drop++; return; }
    g_jpg[nxt] = p; g_jpg_cap[nxt] = n + 32768;
  }
  memcpy(g_jpg[nxt], jpg, n);
  g_jpg_len[nxt] = n; g_cur = nxt; g_seq++; g_pub_ts = ts; g_w = w; g_h = h;
  c_out++; c_bytes = n;
  xSemaphoreGive(g_mux);
}

static size_t take_frame(uint32_t *seq, uint8_t **buf, size_t *cap) {
  size_t n = 0;
  xSemaphoreTake(g_mux, portMAX_DELAY);
  if (g_cur >= 0 && g_seq != *seq) {
    n = g_jpg_len[g_cur];
    if (n > *cap) {
      uint8_t *p = (uint8_t *)ps_realloc(*buf, n + 32768);
      if (p) { *buf = p; *cap = n + 32768; } else n = 0;
    }
    if (n) { memcpy(*buf, g_jpg[g_cur], n); *seq = g_seq; }
  }
  xSemaphoreGive(g_mux);
  return n;
}

static int enc_quality() { return clampi(100 - (g_q - 4) * 60 / 59, 30, 95); }   // q4 -> 100, q12 -> ~92, q63 -> 40

// ---------- frame workers: grab, encode or pass through, motion, publish ----------
static void frame_task(void *arg) {
  int idx = (int)(intptr_t)arg;
  for (;;) {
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
    camera_fb_t *fb = (g_cam_ok && !g_reinit) ? esp_camera_fb_get() : nullptr;
    xSemaphoreGive(g_cam_mux);
    if (!fb) { c_fail++; vTaskDelay(pdMS_TO_TICKS(5)); continue; }
    c_cap++;
    int64_t ts = (int64_t)fb->timestamp.tv_sec * 1000000 + fb->timestamp.tv_usec;
    int64_t now = esp_timer_get_time(), period = 1000000 / clampi(g_fps, 1, 60);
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
    uint8_t *jpg = nullptr; size_t jlen = 0;
    int64_t t0 = esp_timer_get_time();
    bool ok = frame2jpg(fb, enc_quality(), &jpg, &jlen);
    float ms = (esp_timer_get_time() - t0) / 1000.0f;
    if (motion_due()) { motion_from_yuv(fb->buf, w, h); xSemaphoreGive(g_motion_mux); }
    esp_camera_fb_return(fb);
    if (!ok || !jpg || !jlen) { c_enc_err++; free(jpg); continue; }
    g_enc_ms = ms;
    publish(jpg, jlen, w, h, ts);
    free(jpg);
  }
}

// ---------- HTTP ----------
#define BOUNDARY "123456789000000000000987654321"
static esp_err_t stream_handler(httpd_req_t *req) {
  httpd_resp_set_type(req, "multipart/x-mixed-replace;boundary=" BOUNDARY);
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  uint8_t *buf = nullptr; size_t cap = 0; uint32_t seq = 0;
  char hdr[128];
  esp_err_t e = ESP_OK;
  g_clients++;
  while (e == ESP_OK) {
    size_t n = take_frame(&seq, &buf, &cap);
    if (!n) { vTaskDelay(pdMS_TO_TICKS(3)); continue; }
    int hl = snprintf(hdr, sizeof hdr, "\r\n--" BOUNDARY "\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n", (unsigned)n);
    e = httpd_resp_send_chunk(req, hdr, hl);
    if (e == ESP_OK) e = httpd_resp_send_chunk(req, (const char *)buf, n);
    if (e == ESP_OK) c_sent++;
  }
  g_clients--;
  free(buf);
  return ESP_FAIL;
}

static esp_err_t snap_handler(httpd_req_t *req) {
  uint8_t *buf = nullptr; size_t cap = 0, n = 0; uint32_t seq = 0;
  for (int i = 0; i < 400 && !n; i++) { n = take_frame(&seq, &buf, &cap); if (!n) vTaskDelay(pdMS_TO_TICKS(5)); }
  if (!n) { httpd_resp_set_status(req, "503 Service Unavailable"); return httpd_resp_send(req, "no frame", HTTPD_RESP_USE_STRLEN); }
  httpd_resp_set_type(req, "image/jpeg");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  httpd_resp_send(req, (const char *)buf, n);
  free(buf);
  return ESP_OK;
}

static esp_err_t info_handler(httpd_req_t *req) {
  char b[200];
  int n = snprintf(b, sizeof b, "{\"type\":\"esp32cam\",\"id\":\"%s\",\"ip\":\"%s\",\"stream_port\":81,"
                   "\"ai_enabled\":%s,\"ai_available\":true}", g_host, WiFi.localIP().toString().c_str(),
                   g_motion_on ? "true" : "false");
  httpd_resp_set_type(req, "application/json");
  return httpd_resp_send(req, b, n);
}

static bool peer_ip(httpd_req_t *req, char *out, size_t n) {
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

static esp_err_t pair_handler(httpd_req_t *req) {
  char ip[40] = {0}, q[64], v[8];
  if (!peer_ip(req, ip, sizeof ip)) { httpd_resp_send_500(req); return ESP_FAIL; }
  int port = 8080;
  if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK && httpd_query_key_value(q, "port", v, sizeof v) == ESP_OK)
    port = atoi(v);
  if (port < 1 || port > 65535) port = 8080;
  if (g_pi_ip != ip || g_pi_port != port) {
    g_pi_ip = ip; g_pi_port = port;
    Preferences p; p.begin("pair", false); p.putString("ip", g_pi_ip); p.putInt("port", g_pi_port); p.end();
    Serial.printf("paired with Pi %s:%d\n", ip, port);
  }
  g_pi_online = true;
  httpd_resp_set_type(req, "text/plain");
  return httpd_resp_send(req, "paired", HTTPD_RESP_USE_STRLEN);
}

static esp_err_t landing_handler(httpd_req_t *req) {
  if (g_pi_ip.length() && g_pi_port && g_pi_online) {
    String url = "http://" + g_pi_ip + ":" + String(g_pi_port) + "/";
    httpd_resp_set_status(req, "302 Found");
    httpd_resp_set_hdr(req, "Location", url.c_str());
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, "Redirecting to the Pi NVR", HTTPD_RESP_USE_STRLEN);
  }
  String ip = WiFi.localIP().toString();
  String page = "<!doctype html><meta name=viewport content=width=device-width,initial-scale=1><title>ESP32-CAM local view</title>"
                "<body style=\"margin:0;background:#111;color:#eee;font:16px sans-serif\"><p style=\"padding:10px\">Pi NVR offline. "
                "Local camera feed: " + ip + "</p><img style=\"width:100%\" src=\"http://" + ip + ":81/stream\"></body>";
  httpd_resp_set_type(req, "text/html");
  return httpd_resp_send(req, page.c_str(), HTTPD_RESP_USE_STRLEN);
}

static void restart_camera() {
  g_reinit = true;
  for (int i = 0; i < 600 && g_reinit; i++) vTaskDelay(pdMS_TO_TICKS(10));
}

// GET /settings[?framesize=&quality=&fps=&brightness=&contrast=&sharpness=&hmirror=&vflip=]  (the Pi uses this)
static esp_err_t settings_handler(httpd_req_t *req) {
  char q[256] = {0}, v[24];
  if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK) {
    bool restart = false;
    if (httpd_query_key_value(q, "framesize", v, sizeof v) == ESP_OK) { framesize_t f = fs_from(v, g_fs); restart = f != g_fs; g_fs = f; }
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
  char b[256];
  int n = snprintf(b, sizeof b, "{\"framesize\":\"%s\",\"quality\":%d,\"fps\":%d,\"brightness\":%d,\"contrast\":%d,"
                   "\"sharpness\":%d,\"hmirror\":%d,\"vflip\":%d}", fs_name(g_fs), g_q, g_fps, g_bri, g_con, g_sharp, g_hm, g_vf);
  httpd_resp_set_type(req, "application/json");
  return httpd_resp_send(req, b, n);
}

// ---------- /ai contract: on this board the "AI" is motion detection ----------
static esp_err_t ai_state(httpd_req_t *req) {
  char b[40]; int n = snprintf(b, sizeof b, "{\"ai_enabled\":%s}", g_motion_on ? "true" : "false");
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, b, n);
}
static void ai_set(bool on) {
  if (on == g_motion_on) return;
  g_motion_on = on; g_bg_ok = false; settings_save();
  Serial.printf("motion detection %s\n", on ? "ENABLED" : "disabled");
}
static esp_err_t ai_get_handler(httpd_req_t *req) {
  char q[64], v[8];
  if (httpd_req_get_url_query_str(req, q, sizeof q) == ESP_OK && httpd_query_key_value(q, "state", v, sizeof v) == ESP_OK)
    ai_set(atoi(v) != 0);
  return ai_state(req);
}
static esp_err_t ai_post_handler(httpd_req_t *req) {
  char b[160] = {0};
  int n = httpd_req_recv(req, b, sizeof b - 1);
  if (n > 0) {
    b[n] = 0;
    char *p = strstr(b, "\"enabled\"");
    if (p && (p = strchr(p, ':'))) { do { p++; } while (*p == ' '); ai_set(*p == 't' || *p == '1'); }
  }
  return ai_state(req);
}
static esp_err_t ai_status_handler(httpd_req_t *req) {
  char b[220];
  xSemaphoreTake(g_mux, portMAX_DELAY);
  bool act = g_motion; int sc = g_mscore, bx[4] = {g_mbox[0], g_mbox[1], g_mbox[2], g_mbox[3]}; int64_t ts = g_mts;
  xSemaphoreGive(g_mux);
  int n = snprintf(b, sizeof b, "{\"ai_enabled\":%s,\"active\":%s,\"score\":%d,\"boxes\":[", g_motion_on ? "true" : "false",
                   act ? "true" : "false", sc);
  if (act) n += snprintf(b + n, sizeof b - n, "{\"x\":%d,\"y\":%d,\"w\":%d,\"h\":%d}", bx[0], bx[1], bx[2], bx[3]);
  n += snprintf(b + n, sizeof b - n, "],\"ts_ms\":%lld}", (long long)(ts / 1000));
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, b, n);
}

static uint32_t s_lc = 0, s_lo = 0, s_ls = 0;
static int64_t s_lt = 0;
static esp_err_t status_handler(httpd_req_t *req) {
  int64_t now = esp_timer_get_time();
  float dt = s_lt ? (now - s_lt) / 1e6f : 0;
  float fc = dt > 0 ? (c_cap - s_lc) / dt : 0, fo = dt > 0 ? (c_out - s_lo) / dt : 0, fs = dt > 0 ? (c_sent - s_ls) / dt : 0;
  s_lt = now; s_lc = c_cap; s_lo = c_out; s_ls = c_sent;
  char *o = (char *)malloc(1100);
  if (!o) { httpd_resp_send_500(req); return ESP_FAIL; }
  int n = snprintf(o, 1100,
    "{\"fw\":\"" FW_NAME "\",\"id\":\"%s\",\"pid\":\"0x%04x\",\"mode\":\"%s\",\"size\":\"%s\",\"w\":%u,\"h\":%u,\"q\":%d,"
    "\"enc_q\":%d,\"encoders\":%d,\"xclk\":%d,\"fps_cap\":%d,\"cap_fps\":%.2f,\"out_fps\":%.2f,\"sent_fps\":%.2f,"
    "\"enc_ms\":%.1f,\"frames\":%lu,\"published\":%lu,\"sent\":%lu,\"dropped\":%lu,\"cap_fail\":%lu,\"enc_err\":%lu,"
    "\"bytes\":%lu,\"clients\":%d,\"motion_on\":%d,\"motion\":%d,\"motion_score\":%d,\"motion_runs\":%lu,"
    "\"motion_events\":%lu,\"msens\":%d,\"mmin\":%d,\"bri\":%d,\"con\":%d,\"sat\":%d,\"sharp\":%d,\"ae\":%d,"
    "\"hmirror\":%d,\"vflip\":%d,\"pi\":\"%s:%d\",\"pi_online\":%d,\"heap\":%u,\"heap_min\":%u,\"psram\":%u,\"up_s\":%lld}",
    g_host, g_pid, g_hwjpeg ? "sensor-jpeg" : "yuv-swjpeg", fs_name(g_fs), g_w, g_h, g_q, enc_quality(),
    g_hwjpeg ? 1 : g_enc_n, g_xclk, g_fps, fc, fo, fs, g_enc_ms, (unsigned long)c_cap, (unsigned long)c_out,
    (unsigned long)c_sent, (unsigned long)c_drop, (unsigned long)c_fail, (unsigned long)c_enc_err, (unsigned long)c_bytes,
    g_clients, g_motion_on, (int)g_motion, g_mscore, (unsigned long)c_mruns, (unsigned long)c_mevents, g_msens, g_mmin,
    g_bri, g_con, g_sat, g_sharp, g_ae, g_hm, g_vf, g_pi_ip.c_str(), g_pi_port, (int)g_pi_online,
    (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMinFreeHeap(), (unsigned)ESP.getFreePsram(), (long long)(now / 1000000));
  httpd_resp_set_type(req, "application/json");
  httpd_resp_send(req, o, n);
  free(o);
  return ESP_OK;
}

// /set?size=&q=&xclk=&encn=1|2&fps=&sat=&con=&bri=&sharp=&ae=&hm=&vf=&motion=0|1&msens=&mmin=
//      &awb=&wbmode=&aec=&aec2=&agc=&agc_gain=&aec_value=&lenc=&bpc=&wpc=&raw_gma=&denoise=&reg=0xADDR:0xMASK:0xVAL
//      add save=0 to try a setting without saving it
static esp_err_t set_handler(httpd_req_t *req) {
  char q[512], v[32];
  if (httpd_req_get_url_query_str(req, q, sizeof q) != ESP_OK) q[0] = 0;
  auto has = [&](const char *k) { return httpd_query_key_value(q, k, v, sizeof v) == ESP_OK; };
  bool restart = false;
  if (has("size")) { g_fs = fs_from(v, g_fs); restart = true; }
  if (has("xclk")) { g_xclk = clampi(atoi(v), 5, 24); restart = true; }
  if (has("q")) g_q = clampi(atoi(v), 4, 63);
  if (has("encn")) g_enc_n = clampi(atoi(v), 1, 2);
  if (has("fps")) g_fps = clampi(atoi(v), 1, 60);
  if (has("sat")) g_sat = clampi(atoi(v), -2, 2);
  if (has("con")) g_con = clampi(atoi(v), -2, 2);
  if (has("bri")) g_bri = clampi(atoi(v), -2, 2);
  if (has("sharp")) g_sharp = clampi(atoi(v), -2, 2);
  if (has("ae")) g_ae = clampi(atoi(v), -2, 2);
  if (has("hm")) g_hm = atoi(v) ? 1 : 0;
  if (has("vf")) g_vf = atoi(v) ? 1 : 0;
  if (has("motion")) ai_set(atoi(v) != 0);
  if (has("msens")) g_msens = clampi(atoi(v), 3, 120);
  if (has("mmin")) g_mmin = clampi(atoi(v), 1, 400);
  if (restart) restart_camera();
  sensor_t *s = g_cam_ok ? esp_camera_sensor_get() : nullptr;
  if (s) {
    apply_sensor(s);
    struct { const char *k; int (*f)(sensor_t *, int); } t[] = {
      {"awb", s->set_whitebal}, {"awb_gain", s->set_awb_gain}, {"wbmode", s->set_wb_mode},
      {"aec", s->set_exposure_ctrl}, {"aec2", s->set_aec2}, {"aec_value", s->set_aec_value},
      {"agc", s->set_gain_ctrl}, {"agc_gain", s->set_agc_gain}, {"lenc", s->set_lenc}, {"bpc", s->set_bpc},
      {"wpc", s->set_wpc}, {"raw_gma", s->set_raw_gma}, {"denoise", s->set_denoise},
    };
    for (auto &e : t) if (e.f && has(e.k)) e.f(s, atoi(v));
    if (s->set_reg && has("reg")) {
      unsigned r, m, val;
      if (sscanf(v, "%x:%x:%x", &r, &m, &val) == 3) s->set_reg(s, r, m, val);
    }
  }
  if (!has("save") || atoi(v) != 0) settings_save();
  return status_handler(req);
}

static void reg_uri(httpd_handle_t h, const char *uri, httpd_method_t m, esp_err_t (*f)(httpd_req_t *)) {
  httpd_uri_t u = {}; u.uri = uri; u.method = m; u.handler = f;
  httpd_register_uri_handler(h, &u);
}

static void http_start() {
  httpd_config_t c = HTTPD_DEFAULT_CONFIG();
  c.server_port = 80; c.ctrl_port = 32768; c.stack_size = 6144; c.max_uri_handlers = 16; c.lru_purge_enable = true;
  httpd_handle_t h = nullptr;
  if (httpd_start(&h, &c) == ESP_OK) {
    reg_uri(h, "/", HTTP_GET, landing_handler);
    reg_uri(h, "/info", HTTP_GET, info_handler);
    reg_uri(h, "/pair", HTTP_GET, pair_handler);
    reg_uri(h, "/settings", HTTP_GET, settings_handler);
    reg_uri(h, "/snap", HTTP_GET, snap_handler);
    reg_uri(h, "/capture", HTTP_GET, snap_handler);
    reg_uri(h, "/status", HTTP_GET, status_handler);
    reg_uri(h, "/set", HTTP_GET, set_handler);
    reg_uri(h, "/ai", HTTP_GET, ai_get_handler);
    reg_uri(h, "/ai", HTTP_POST, ai_post_handler);
    reg_uri(h, "/ai/status", HTTP_GET, ai_status_handler);
  }
  httpd_config_t c2 = HTTPD_DEFAULT_CONFIG();
  c2.server_port = 81; c2.ctrl_port = 32769; c2.stack_size = 6144; c2.max_open_sockets = 3;
  c2.send_wait_timeout = 10; c2.lru_purge_enable = true;
  httpd_handle_t h2 = nullptr;
  if (httpd_start(&h2, &c2) == ESP_OK) reg_uri(h2, "/stream", HTTP_GET, stream_handler);
}

// ---------- Wi-Fi setup page (only when no Wi-Fi is saved) ----------
static void url_decode(char *s) {
  char *o = s;
  for (; *s; s++) {
    if (*s == '+') *o++ = ' ';
    else if (*s == '%' && s[1] && s[2]) { char hx[3] = {s[1], s[2], 0}; *o++ = (char)strtol(hx, nullptr, 16); s += 2; }
    else *o++ = *s;
  }
  *o = 0;
}
static esp_err_t setup_page(httpd_req_t *req) {
  const char *p = "<!doctype html><meta name=viewport content=width=device-width,initial-scale=1><title>ESP32-CAM setup</title>"
                  "<body style=\"font:16px sans-serif;padding:16px\"><h3>ESP32-CAM Wi-Fi</h3><form action=/save method=post>"
                  "<p>Network<br><input name=ssid maxlength=32></p><p>Password<br><input name=pass type=password maxlength=64></p>"
                  "<button>Save and restart</button></form></body>";
  httpd_resp_set_type(req, "text/html");
  return httpd_resp_send(req, p, HTTPD_RESP_USE_STRLEN);
}
static esp_err_t setup_save(httpd_req_t *req) {
  char b[256] = {0}, ssid[33] = {0}, pass[65] = {0};
  int n = httpd_req_recv(req, b, sizeof b - 1);
  if (n <= 0) return httpd_resp_send_500(req);
  b[n] = 0;
  if (httpd_query_key_value(b, "ssid", ssid, sizeof ssid) != ESP_OK || !ssid[0]) return setup_page(req);
  httpd_query_key_value(b, "pass", pass, sizeof pass);
  url_decode(ssid); url_decode(pass);
  Preferences p; p.begin("wifi", false); p.putString("ssid", ssid); p.putString("pass", pass); p.end();
  memset(pass, 0, sizeof pass); memset(b, 0, sizeof b);
  httpd_resp_send(req, "Saved. Restarting.", HTTPD_RESP_USE_STRLEN);
  Serial.println("Wi-Fi saved from the setup page, restarting");
  delay(800);
  ESP.restart();
  return ESP_OK;
}

static bool g_setup_mode = false;

void setup() {
  Serial.begin(115200);
  delay(200);
  g_mux = xSemaphoreCreateMutex();
  g_cam_mux = xSemaphoreCreateMutex();
  g_motion_mux = xSemaphoreCreateMutex();
  uint64_t m = ESP.getEfuseMac();
  snprintf(g_host, sizeof g_host, "esp32cam-%02x%02x%02x", (unsigned)((m >> 24) & 0xFF), (unsigned)((m >> 32) & 0xFF),
           (unsigned)((m >> 40) & 0xFF));
  Serial.printf("\n" FW_NAME " %s, PSRAM %s\n", g_host, psramFound() ? "found" : "MISSING (enable PSRAM in Tools)");
  settings_load();

  Preferences p; p.begin("wifi", true);
  String ssid = p.getString("ssid", ""), pass = p.getString("pass", "");
  p.end();
  if (!ssid.length()) {
    g_setup_mode = true;
    Serial.println("No Wi-Fi saved: join the ESP32CAM-Setup access point, then open http://192.168.4.1/");
    WiFi.mode(WIFI_AP);
    WiFi.softAP("ESP32CAM-Setup");
    httpd_config_t c = HTTPD_DEFAULT_CONFIG();
    httpd_handle_t s = nullptr;
    if (httpd_start(&s, &c) == ESP_OK) { reg_uri(s, "/", HTTP_GET, setup_page); reg_uri(s, "/save", HTTP_POST, setup_save); }
    return;
  }
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(g_host);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  WiFi.begin(ssid.c_str(), pass.c_str());
  ssid = ""; pass = "";
  Serial.print("Wi-Fi connecting");
  for (int i = 0; i < 60 && WiFi.status() != WL_CONNECTED; i++) { delay(500); Serial.print('.'); }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) Serial.printf("WIFI_UP %s\n", WiFi.localIP().toString().c_str());
  else Serial.println("Wi-Fi not connected yet, still trying in the background");
  if (MDNS.begin(g_host)) {
    MDNS.addService("http", "tcp", 81);
    MDNS.addService("esp32cam", "tcp", 81);
  }
  Serial.printf("Pi %s:%d\n", g_pi_ip.length() ? g_pi_ip.c_str() : "(not paired yet)", g_pi_port);
  xTaskCreatePinnedToCore(frame_task, "frame0", 6144, (void *)0, 5, nullptr, 1);
  xTaskCreatePinnedToCore(frame_task, "frame1", 6144, (void *)1, 5, nullptr, 0);
  http_start();
}

void loop() {
  if (g_setup_mode) { delay(1000); return; }
  static uint32_t last_stat = 0, last_pi = 0, lc = 0, lo = 0, ls = 0, down_since = 0;
  uint32_t now = millis();
  if (now - last_pi > 10000) {
    last_pi = now;
    if (g_pi_ip.length() && g_pi_port) {
      WiFiClient probe;
      g_pi_online = probe.connect(g_pi_ip.c_str(), g_pi_port, 400);
      probe.stop();
    } else g_pi_online = false;
  }
  if (now - last_stat > 5000) {
    float dt = (now - last_stat) / 1000.0f;
    last_stat = now;
    Serial.printf("STAT cap %.1f out %.1f sent %.1f fps | %s %s %lu B enc %.0f ms | motion %d score %d events %lu | heap %u psram %u\n",
                  (c_cap - lc) / dt, (c_out - lo) / dt, (c_sent - ls) / dt, g_hwjpeg ? "sensor-jpeg" : "sw-jpeg", fs_name(g_fs),
                  (unsigned long)c_bytes, g_enc_ms, (int)g_motion, g_mscore, (unsigned long)c_mevents,
                  (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getFreePsram());
    lc = c_cap; lo = c_out; ls = c_sent;
  }
  if (WiFi.status() != WL_CONNECTED) {
    if (!down_since) down_since = now;
    if (now - down_since > 60000) ESP.restart();
  } else down_since = 0;
  delay(50);
}
