// ESP32-CAM (AI-Thinker) -> single-client MJPEG stream on http://<cam-ip>:81/stream
// with a captive-portal Wi-Fi setup (no passwords in the source code).
//
// FIRST BOOT / NO WI-FI SAVED / SAVED WI-FI NOT FOUND:
//   1. The camera starts its own network:  ESP32CAM-Setup   (open network, no password)
//   2. Join it from your phone or PC. The setup page opens by itself
//      (or browse to http://192.168.4.1).
//   3. Tap your network in the scanned list, type the password, "Save & connect".
//      The camera tests the password first and shows the IP address it received.
//   4. It restarts and joins your Wi-Fi. Stream: http://<that-ip>:81/stream
//      Also reachable as http://esp32cam.local:81/stream where mDNS works.
// To forget the saved Wi-Fi: open the Serial Monitor (115200) and send the letter  f
//
// Design goals: run 24/7 without cooking the board.
//  - 10 MHz camera clock, fps cap, ONE stream client only (the Pi), daily reboot.
//
// Board: "AI Thinker ESP32-CAM", PSRAM enabled. Arduino-ESP32 core 3.x.

#include "esp_camera.h"
#include <WiFi.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <ESPmDNS.h>
#include <Wire.h>
#include "driver/gpio.h"
#include <lwip/sockets.h>
#include <lwip/inet.h>
#include "esp_http_server.h"
#include "esp_timer.h"

// ---------------- SETTINGS ----------------
#define AP_SSID         "ESP32CAM-Setup"
// Every board gets its own name from its chip ID: esp32cam-xxxxxx. Flash this same sketch on any number of boards.
static String g_host = "esp32cam";
static void make_host() {
  char b[24]; uint64_t m = ESP.getEfuseMac();
  snprintf(b, sizeof(b), "esp32cam-%02x%02x%02x", (unsigned)((m >> 24) & 0xFF), (unsigned)((m >> 32) & 0xFF), (unsigned)((m >> 40) & 0xFF));
  g_host = b;
}

#define FRAME_SIZE      FRAMESIZE_SXGA   // 1280x1024. Cooler: FRAMESIZE_XGA (1024x768)
#define JPEG_QUALITY    12               // 10 = better/bigger, 14 = smaller
#define TARGET_FPS      8                // 5-10 is realistic at SXGA
#define XCLK_HZ         10000000         // 10 MHz, do not raise unless frames glitch
#define REBOOT_EVERY_MS (24UL * 60UL * 60UL * 1000UL)
// ------------------------------------------

// AI-Thinker pin map
#define PWDN_GPIO_NUM  32
#define RESET_GPIO_NUM -1
#define XCLK_GPIO_NUM   0
#define SIOD_GPIO_NUM  26
#define SIOC_GPIO_NUM  27
#define Y9_GPIO_NUM    35
#define Y8_GPIO_NUM    34
#define Y7_GPIO_NUM    39
#define Y6_GPIO_NUM    36
#define Y5_GPIO_NUM    21
#define Y4_GPIO_NUM    19
#define Y3_GPIO_NUM    18
#define Y2_GPIO_NUM     5
#define VSYNC_GPIO_NUM 25
#define HREF_GPIO_NUM  23
#define PCLK_GPIO_NUM  22

// ======================= camera stream (port 81) =======================
static const char* STREAM_CT   = "multipart/x-mixed-replace;boundary=frame";
static const char* STREAM_BND  = "\r\n--frame\r\n";
static const char* STREAM_PART = "Content-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n";
static volatile bool g_streaming = false;
static String g_pi_ip; static int g_pi_port = 0;      // paired Pi (set by /pair, stored in NVS)
static bool peer_ip(httpd_req_t* req, char* out, size_t n);

static esp_err_t stream_handler(httpd_req_t* req) {
  if (g_pi_ip.length() && g_pi_port) {
    char who[40];
    if (peer_ip(req, who, sizeof(who)) && g_pi_ip != who) {   // not the Pi: send them to the Pi's page
      String url = "http://" + g_pi_ip + ":" + String(g_pi_port) + "/";
      httpd_resp_set_status(req, "302 Found");
      httpd_resp_set_hdr(req, "Location", url.c_str());
      httpd_resp_send(req, "The live view is hosted by the Pi", HTTPD_RESP_USE_STRLEN);
      return ESP_OK;
    }
  }
  if (g_streaming) {  // only one consumer allowed
    httpd_resp_set_status(req, "503 Service Unavailable");
    httpd_resp_send(req, "busy: one client only", HTTPD_RESP_USE_STRLEN);
    return ESP_OK;
  }
  g_streaming = true;
  httpd_resp_set_type(req, STREAM_CT);
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");

  const int32_t frame_ms = 1000 / TARGET_FPS;
  char part[64];
  esp_err_t res = ESP_OK;
  int fail_count = 0;
  Serial.println("stream: client connected");

  while (res == ESP_OK) {
    int64_t t0 = esp_timer_get_time();
    camera_fb_t* fb = esp_camera_fb_get();
    if (!fb) {
      if (++fail_count >= 5) { Serial.println("stream: no frame from camera 5x, giving up"); res = ESP_FAIL; break; }
      Serial.printf("stream: esp_camera_fb_get returned NULL (%d)\n", fail_count);
      vTaskDelay(100 / portTICK_PERIOD_MS);
      continue;
    }
    fail_count = 0;

    res = httpd_resp_send_chunk(req, STREAM_BND, strlen(STREAM_BND));
    if (res == ESP_OK) {
      size_t hl = snprintf(part, sizeof(part), STREAM_PART, (unsigned)fb->len);
      res = httpd_resp_send_chunk(req, part, hl);
    }
    if (res == ESP_OK) res = httpd_resp_send_chunk(req, (const char*)fb->buf, fb->len);
    esp_camera_fb_return(fb);

    int32_t spent = (int32_t)((esp_timer_get_time() - t0) / 1000);
    if (spent < frame_ms) vTaskDelay((frame_ms - spent) / portTICK_PERIOD_MS);
  }
  Serial.printf("stream: ended, res=%d\n", (int)res);
  g_streaming = false;
  return res;
}

static esp_err_t index_handler(httpd_req_t* req) {
  httpd_resp_set_type(req, "text/plain");
  const char* msg = "ESP32-CAM. Stream: /stream on this port. Single client only (the Pi).\n";
  return httpd_resp_send(req, msg, strlen(msg));
}

static esp_err_t snap_handler(httpd_req_t* req) {
  camera_fb_t* fb = esp_camera_fb_get();
  if (!fb) { Serial.println("snap: fb_get NULL"); httpd_resp_set_status(req, "500 Internal Server Error"); return httpd_resp_send(req, "no frame", HTTPD_RESP_USE_STRLEN); }
  httpd_resp_set_type(req, "image/jpeg");
  esp_err_t r = httpd_resp_send(req, (const char*)fb->buf, fb->len);
  Serial.printf("snap: %u bytes\n", (unsigned)fb->len);
  esp_camera_fb_return(fb);
  return r;
}

static void start_stream_server() {
  httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
  cfg.server_port = 81;
  cfg.ctrl_port = 32769;
  cfg.stack_size = 8192;
  cfg.max_open_sockets = 4;
  cfg.lru_purge_enable = true;

  httpd_uri_t stream_uri = {"/stream", HTTP_GET, stream_handler, NULL};
  httpd_uri_t index_uri  = {"/",       HTTP_GET, index_handler,  NULL};

  httpd_handle_t h = NULL;
  if (httpd_start(&h, &cfg) == ESP_OK) {
    httpd_uri_t snap_uri = {"/snap", HTTP_GET, snap_handler, NULL};
    httpd_register_uri_handler(h, &index_uri);
    httpd_register_uri_handler(h, &snap_uri);
    httpd_register_uri_handler(h, &stream_uri);
  } else {
    Serial.println("httpd_start (stream) failed");
    ESP.restart();
  }
}

// ======================= landing page + pairing (port 80, normal mode) =======================
// The Pi calls /pair after it connects; the camera remembers the Pi's address and redirects
// http://<camera-ip>/ to the Pi's live view, so the camera never serves video to browsers.

static void load_pairing() {
  Preferences p; p.begin("pair", true);
  g_pi_ip = p.getString("ip", ""); g_pi_port = p.getInt("port", 0);
  p.end();
}

static esp_err_t landing_handler(httpd_req_t* req) {
  if (g_pi_ip.length() && g_pi_port) {
    String url = "http://" + g_pi_ip + ":" + String(g_pi_port) + "/";
    httpd_resp_set_status(req, "302 Found");
    httpd_resp_set_hdr(req, "Location", url.c_str());
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, "Redirecting to the Pi live view", HTTPD_RESP_USE_STRLEN);
  }
  httpd_resp_set_type(req, "text/plain");
  const char* m = "ESP32-CAM is online but not paired with the Pi yet. The Pi pairs automatically when it connects.\n";
  return httpd_resp_send(req, m, HTTPD_RESP_USE_STRLEN);
}

static bool peer_ip(httpd_req_t* req, char* out, size_t n) {
  struct sockaddr_in6 addr; socklen_t len = sizeof(addr);
  int fd = httpd_req_to_sockfd(req);
  if (getpeername(fd, (struct sockaddr*)&addr, &len) != 0) return false;
  if (addr.sin6_family == AF_INET6) {            // IPv4-mapped address: last 4 bytes
    uint8_t* b = (uint8_t*)&addr.sin6_addr.un.u32_addr[3];
    snprintf(out, n, "%u.%u.%u.%u", b[0], b[1], b[2], b[3]);
  } else {
    struct sockaddr_in* a4 = (struct sockaddr_in*)&addr;
    inet_ntoa_r(a4->sin_addr, out, n);
  }
  return true;
}

static esp_err_t pair_handler(httpd_req_t* req) {
  char ip[40] = {0};
  if (!peer_ip(req, ip, sizeof(ip))) { httpd_resp_send_500(req); return ESP_FAIL; }
  int port = 8081;
  char q[64];
  if (httpd_req_get_url_query_str(req, q, sizeof(q)) == ESP_OK) {
    char v[8];
    if (httpd_query_key_value(q, "port", v, sizeof(v)) == ESP_OK) port = atoi(v);
  }
  if (port < 1 || port > 65535) port = 8081;
  if (g_pi_ip != ip || g_pi_port != port) {
    g_pi_ip = ip; g_pi_port = port;
    Preferences p; p.begin("pair", false); p.putString("ip", g_pi_ip); p.putInt("port", g_pi_port); p.end();
    Serial.printf("paired with Pi %s:%d\n", ip, port);
  }
  httpd_resp_set_type(req, "text/plain");
  return httpd_resp_send(req, "paired", HTTPD_RESP_USE_STRLEN);
}

static esp_err_t info_handler(httpd_req_t* req) {
  String j = "{\"type\":\"esp32cam\",\"id\":\"" + g_host + "\",\"ip\":\"" + WiFi.localIP().toString() + "\",\"stream_port\":81}";
  httpd_resp_set_type(req, "application/json");
  return httpd_resp_send(req, j.c_str(), HTTPD_RESP_USE_STRLEN);
}

static esp_err_t snap80_handler(httpd_req_t* req) {
  camera_fb_t* fb = esp_camera_fb_get();
  if (!fb) { httpd_resp_set_status(req, "503 Service Unavailable"); return httpd_resp_send(req, "no frame", HTTPD_RESP_USE_STRLEN); }
  httpd_resp_set_type(req, "image/jpeg");
  esp_err_t r = httpd_resp_send(req, (const char*)fb->buf, fb->len);
  esp_camera_fb_return(fb);
  return r;
}

static void start_landing_server() {
  load_pairing();
  httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
  cfg.server_port = 80;
  cfg.ctrl_port = 32770;
  cfg.stack_size = 6144;
  cfg.max_open_sockets = 3;
  cfg.lru_purge_enable = true;
  cfg.uri_match_fn = httpd_uri_match_wildcard;
  httpd_uri_t info_uri = {"/info", HTTP_GET, info_handler, NULL};
  httpd_uri_t snap_uri = {"/snap", HTTP_GET, snap80_handler, NULL};
  httpd_uri_t pair_uri = {"/pair", HTTP_GET, pair_handler, NULL};
  httpd_uri_t any_uri  = {"/*",    HTTP_GET, landing_handler, NULL};
  httpd_handle_t h = NULL;
  if (httpd_start(&h, &cfg) == ESP_OK) {
    httpd_register_uri_handler(h, &info_uri);
    httpd_register_uri_handler(h, &snap_uri);
    httpd_register_uri_handler(h, &pair_uri);
    httpd_register_uri_handler(h, &any_uri);
  } else Serial.println("httpd_start (landing) failed");
}

static bool init_camera_at(uint32_t xclk_hz, framesize_t fsize) {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer   = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM; c.pin_d1 = Y3_GPIO_NUM; c.pin_d2 = Y4_GPIO_NUM; c.pin_d3 = Y5_GPIO_NUM;
  c.pin_d4 = Y6_GPIO_NUM; c.pin_d5 = Y7_GPIO_NUM; c.pin_d6 = Y8_GPIO_NUM; c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk = XCLK_GPIO_NUM;
  c.pin_pclk = PCLK_GPIO_NUM;
  c.pin_vsync = VSYNC_GPIO_NUM;
  c.pin_href = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM;
  c.pin_sccb_scl = SIOC_GPIO_NUM;
  c.pin_pwdn = PWDN_GPIO_NUM;
  c.pin_reset = RESET_GPIO_NUM;
  c.xclk_freq_hz = xclk_hz;
  c.pixel_format = PIXFORMAT_JPEG;
  c.frame_size = fsize;
  c.jpeg_quality = JPEG_QUALITY;

  if (psramFound()) {
    c.fb_count = 2;
    c.fb_location = CAMERA_FB_IN_PSRAM;
    c.grab_mode = CAMERA_GRAB_LATEST;
  } else {  // no PSRAM: fall back to a small frame
    c.fb_count = 1;
    c.frame_size = FRAMESIZE_SVGA;  // no PSRAM
    c.fb_location = CAMERA_FB_IN_DRAM;
    c.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
  }

  if (esp_camera_init(&c) != ESP_OK) return false;

  sensor_t* s = esp_camera_sensor_get();
  if (s) {
    Serial.printf("camera sensor PID=0x%02X, xclk=%u Hz\n", s->id.PID, (unsigned)xclk_hz);
    s->set_aec2(s, 1);   // better exposure in dim light
    s->set_lenc(s, 1);   // lens shading correction
    s->set_bpc(s, 1);
  }
  return true;
}

static void sample_pins(const char* tag) {
  const int pins[4] = {PCLK_GPIO_NUM, VSYNC_GPIO_NUM, HREF_GPIO_NUM, XCLK_GPIO_NUM};
  const char* names[4] = {"PCLK", "VSYNC", "HREF", "XCLK"};
  uint32_t edges[4] = {0,0,0,0}; int last[4];
  for (int i = 0; i < 4; i++) last[i] = gpio_get_level((gpio_num_t)pins[i]);
  uint32_t t0 = millis();
  while (millis() - t0 < 1000) {
    for (int i = 0; i < 4; i++) { int v = gpio_get_level((gpio_num_t)pins[i]); if (v != last[i]) { edges[i]++; last[i] = v; } }
  }
  Serial.printf("  pin activity (%s), 1 s: ", tag);
  for (int i = 0; i < 4; i++) Serial.printf("%s=%u ", names[i], (unsigned)edges[i]);
  Serial.println();
}

static bool init_camera() {
  struct Cfg { uint32_t hz; framesize_t fs; const char* name; };
  const Cfg cfgs[] = {
    {XCLK_HZ,  FRAME_SIZE,     "10MHz/default size"},
    {20000000, FRAME_SIZE,     "20MHz/default size"},
    {20000000, FRAMESIZE_VGA,  "20MHz/VGA"},
    {10000000, FRAMESIZE_VGA,  "10MHz/VGA"},
    {20000000, FRAMESIZE_QVGA, "20MHz/QVGA"},
  };
  for (const Cfg& c : cfgs) {
    esp_camera_deinit();
    delay(200);
    Serial.printf("camera try: %s\n", c.name);
    if (!init_camera_at(c.hz, c.fs)) { Serial.println("  init failed"); continue; }
    sample_pins("after init");
    // prove it really delivers frames (first frame can be slow, take 3 tries)
    bool got = false;
    for (int i = 0; i < 3 && !got; i++) {
      camera_fb_t* fb = esp_camera_fb_get();
      if (fb) { Serial.printf("  test frame OK: %u bytes, %ux%u\n", (unsigned)fb->len, fb->width, fb->height); esp_camera_fb_return(fb); got = true; }
      else Serial.println("  test frame NULL");
    }
    if (got) return true;
  }
  return false;
}

static uint8_t sccb_read8(uint8_t addr, uint8_t reg) {
  Wire.beginTransmission(addr); Wire.write(reg);
  if (Wire.endTransmission() != 0) return 0xEE;
  if (Wire.requestFrom((uint16_t)addr, (size_t)1) != 1) return 0xEF;
  return Wire.read();
}
static uint8_t sccb_read16(uint8_t addr, uint16_t reg) {
  Wire.beginTransmission(addr); Wire.write(reg >> 8); Wire.write(reg & 0xFF);
  if (Wire.endTransmission() != 0) return 0xEE;
  if (Wire.requestFrom((uint16_t)addr, (size_t)1) != 1) return 0xEF;
  return Wire.read();
}

// Runs only when the camera cannot be initialised: says what the sensor actually answers.
static void diag_camera() {
  Serial.println();
  Serial.println("=== CAMERA DIAGNOSTIC ===");
  esp_camera_deinit();
  pinMode(PWDN_GPIO_NUM, OUTPUT);
  digitalWrite(PWDN_GPIO_NUM, LOW);                        // power the camera up
  ledcAttach(XCLK_GPIO_NUM, 20000000, 1);                  // 20 MHz clock on XCLK
  ledcWrite(XCLK_GPIO_NUM, 1);
  delay(100);
  Wire.begin(SIOD_GPIO_NUM, SIOC_GPIO_NUM, 100000);
  int found = 0;
  for (uint8_t a = 1; a < 127; a++) {
    Wire.beginTransmission(a);
    if (Wire.endTransmission() == 0) {
      found++;
      Serial.printf("SCCB device answers at address 0x%02X\n", a);
      Wire.beginTransmission(a); Wire.write(0xFF); Wire.write(0x01); Wire.endTransmission();  // OV2640 sensor bank
      Serial.printf("  8-bit ID regs 0x0A/0x0B   : %02X %02X   (OV2640 = 26 42)\n", sccb_read8(a, 0x0A), sccb_read8(a, 0x0B));
      Serial.printf("  16-bit ID regs 0x300A/0B  : %02X %02X   (OV3660 = 36 60, OV5640 = 56 40)\n",
                    sccb_read16(a, 0x300A), sccb_read16(a, 0x300B));
    }
  }
  if (!found) Serial.println("NOTHING answers on the camera bus (GPIO26/27): ribbon not seated, camera not powered, or camera module faulty");
  Serial.println("=== END DIAGNOSTIC (rebooting in 15 s) ===");
}

// ======================= captive portal (port 80, setup mode only) =======================
static DNSServer g_dns;
static bool     g_portal = false;
static bool     g_has_creds = false;
static uint32_t g_portal_start = 0;
static uint32_t g_restart_at = 0;   // millis() deadline, 0 = none

static const char PORTAL_HTML[] PROGMEM = R"rawliteral(<!doctype html>
<meta name=viewport content="width=device-width,initial-scale=1"><title>ESP32-CAM Wi-Fi</title>
<style>body{font:16px sans-serif;max-width:420px;margin:1em auto;padding:0 1em}
li{padding:10px;border:1px solid #bbb;margin:4px 0;border-radius:6px;cursor:pointer;list-style:none}
ul{padding:0}input,button{width:100%;padding:10px;margin:6px 0;box-sizing:border-box;font-size:16px}</style>
<h2>ESP32-CAM Wi-Fi setup</h2>
<p id=st>Scanning...</p><ul id=l></ul>
<button type=button onclick=rs()>Rescan</button>
<form method=post action=/save>
<input name=ssid id=s placeholder="Network name (SSID)" maxlength=32 required>
<input name=pass id=p type=password placeholder="Password (leave blank if open)" maxlength=63>
<button>Save &amp; connect</button></form>
<p style="color:#666;font-size:13px">Only 2.4 GHz networks can be used by this camera.</p>
<script>
let t;
async function ld(){
 let j=await (await fetch('/scan')).json();
 if(j.scanning){document.getElementById('st').textContent='Scanning...';t=setTimeout(ld,1500);return}
 document.getElementById('st').textContent=j.n.length?'Tap your network:':'No networks found - tap Rescan';
 let l=document.getElementById('l');l.innerHTML='';
 j.n.forEach(n=>{let li=document.createElement('li');
  li.textContent=n.s+'  ('+n.r+' dBm'+(n.o?'':', open')+')';
  li.onclick=()=>{document.getElementById('s').value=n.s;document.getElementById('p').focus()};
  l.appendChild(li)})
}
async function rs(){await fetch('/rescan');clearTimeout(t);ld()}
ld()
</script>)rawliteral";

static String jsonEscape(const String& s) {
  String o; o.reserve(s.length() + 8);
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '"' || c == '\\') { o += '\\'; o += c; }
    else if ((uint8_t)c < 0x20) { o += ' '; }
    else o += c;
  }
  return o;
}

static String htmlEscape(const String& s) {
  String o; o.reserve(s.length() + 8);
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '<') o += "&lt;"; else if (c == '>') o += "&gt;";
    else if (c == '&') o += "&amp;"; else if (c == '"') o += "&quot;";
    else o += c;
  }
  return o;
}

static String urlDecode(const String& s) {
  String o; o.reserve(s.length());
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '+') o += ' ';
    else if (c == '%' && i + 2 < s.length()) {
      o += (char)strtol(s.substring(i + 1, i + 3).c_str(), NULL, 16);
      i += 2;
    } else o += c;
  }
  return o;
}

static String formField(const String& body, const char* key) {
  String k = String(key) + "=";
  int st;
  if (body.startsWith(k)) st = k.length();
  else {
    int j = body.indexOf("&" + k);
    if (j < 0) return "";
    st = j + 1 + k.length();
  }
  int e = body.indexOf('&', st);
  return urlDecode(body.substring(st, e < 0 ? body.length() : e));
}

static esp_err_t portal_root(httpd_req_t* req) {
  httpd_resp_set_type(req, "text/html");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, PORTAL_HTML, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t portal_scan(httpd_req_t* req) {
  httpd_resp_set_type(req, "application/json");
  int n = WiFi.scanComplete();
  if (n == WIFI_SCAN_FAILED) { WiFi.scanNetworks(true); n = WIFI_SCAN_RUNNING; }
  if (n == WIFI_SCAN_RUNNING) return httpd_resp_send(req, "{\"scanning\":true}", HTTPD_RESP_USE_STRLEN);

  String j = "{\"n\":[";
  bool first = true;
  for (int i = 0; i < n; i++) {
    String s = WiFi.SSID(i);
    if (s.length() == 0) continue;
    bool dup = false;
    for (int k = 0; k < i; k++) if (WiFi.SSID(k) == s) { dup = true; break; }
    if (dup) continue;
    if (!first) j += ',';
    first = false;
    j += "{\"s\":\"" + jsonEscape(s) + "\",\"r\":" + String(WiFi.RSSI(i)) +
         ",\"o\":" + (WiFi.encryptionType(i) == WIFI_AUTH_OPEN ? "false" : "true") + "}";
  }
  j += "]}";
  return httpd_resp_send(req, j.c_str(), HTTPD_RESP_USE_STRLEN);
}

static esp_err_t portal_rescan(httpd_req_t* req) {
  WiFi.scanDelete();
  WiFi.scanNetworks(true);
  return httpd_resp_send(req, "ok", HTTPD_RESP_USE_STRLEN);
}

static esp_err_t portal_save(httpd_req_t* req) {
  char buf[256];
  int len = req->content_len;
  if (len <= 0 || len >= (int)sizeof(buf)) {
    httpd_resp_set_status(req, "400 Bad Request");
    return httpd_resp_send(req, "bad request", HTTPD_RESP_USE_STRLEN);
  }
  int got = 0;
  while (got < len) {
    int r = httpd_req_recv(req, buf + got, len - got);
    if (r <= 0) return ESP_FAIL;
    got += r;
  }
  buf[len] = 0;
  String body(buf);
  String ssid = formField(body, "ssid");
  String pass = formField(body, "pass");
  httpd_resp_set_type(req, "text/html");

  if (ssid.length() == 0 || ssid.length() > 32 || pass.length() > 63) {
    return httpd_resp_send(req, "<meta name=viewport content='width=device-width,initial-scale=1'>"
                                "<h3>Invalid network name or password.</h3><a href=/>Back</a>", HTTPD_RESP_USE_STRLEN);
  }

  // Test the credentials first (AP stays up so this page stays reachable).
  WiFi.begin(ssid.c_str(), pass.c_str());
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) delay(250);

  String page = "<meta name=viewport content='width=device-width,initial-scale=1'>"
                "<body style='font:16px sans-serif;max-width:420px;margin:1em auto;padding:0 1em'>";
  if (WiFi.status() == WL_CONNECTED) {
    Preferences p;
    p.begin("wifi", false);
    p.putString("ssid", ssid);
    p.putString("pass", pass);
    p.end();
    String ip = WiFi.localIP().toString();
    page += "<h3>Connected to " + htmlEscape(ssid) + "</h3><p>Camera IP address: <b>" + ip + "</b></p>"
            "<p>Stream: <b>http://" + ip + ":81/stream</b><br>Also: http://" + g_host + ".local:81/stream</p>"
            "<p>Write the IP down (and ideally reserve it in your router). The camera restarts in a few seconds; "
            "then switch your phone back to your normal Wi-Fi.</p>";
    Serial.println("Saved Wi-Fi '" + ssid + "', IP " + ip);
    g_restart_at = millis() + 6000;
  } else {
    WiFi.disconnect(false);
    page += "<h3>Could not connect to " + htmlEscape(ssid) + "</h3>"
            "<p>Wrong password, or the network is out of range / 5 GHz only. Nothing was saved.</p><a href=/>Try again</a>";
  }
  return httpd_resp_send(req, page.c_str(), HTTPD_RESP_USE_STRLEN);
}

// Anything else (phone/PC captive-portal probes, random URLs) -> setup page
static esp_err_t portal_redirect(httpd_req_t* req) {
  httpd_resp_set_status(req, "302 Found");
  httpd_resp_set_hdr(req, "Location", "http://192.168.4.1/");
  return httpd_resp_send(req, NULL, 0);
}

static void start_portal() {
  g_portal = true;
  g_portal_start = millis();
  WiFi.disconnect(true);
  WiFi.mode(WIFI_AP_STA);
  WiFi.softAP(AP_SSID);   // open network: no password
  delay(300);
  g_dns.start(53, "*", WiFi.softAPIP());
  WiFi.scanNetworks(true);

  httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
  cfg.server_port = 80;
  cfg.stack_size = 8192;
  cfg.max_uri_handlers = 12;
  cfg.uri_match_fn = httpd_uri_match_wildcard;
  cfg.recv_wait_timeout = 10;
  cfg.lru_purge_enable = true;

  httpd_handle_t h = NULL;
  if (httpd_start(&h, &cfg) != ESP_OK) { Serial.println("httpd_start (portal) failed"); ESP.restart(); }
  httpd_uri_t root    = {"/",       HTTP_GET,  portal_root,     NULL};
  httpd_uri_t scan    = {"/scan",   HTTP_GET,  portal_scan,     NULL};
  httpd_uri_t rescan  = {"/rescan", HTTP_GET,  portal_rescan,   NULL};
  httpd_uri_t save    = {"/save",   HTTP_POST, portal_save,     NULL};
  httpd_uri_t catchall= {"/*",      HTTP_GET,  portal_redirect, NULL};
  httpd_register_uri_handler(h, &root);
  httpd_register_uri_handler(h, &scan);
  httpd_register_uri_handler(h, &rescan);
  httpd_register_uri_handler(h, &save);
  httpd_register_uri_handler(h, &catchall);   // must be last

  Serial.println();
  Serial.println("=== Wi-Fi SETUP MODE ===");
  Serial.println("Join Wi-Fi: " AP_SSID "   (open, no password)");
  Serial.println("Then open http://192.168.4.1 (it should open by itself)");
}

// ======================= Wi-Fi station =======================
static bool try_saved_wifi(uint32_t timeout_ms) {
  Preferences p;
  p.begin("wifi", true);
  String ssid = p.getString("ssid", "");
  String pass = p.getString("pass", "");
  p.end();
  g_has_creds = ssid.length() > 0;
  if (!g_has_creds) return false;

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);          // modem sleep causes stream stutter
  WiFi.setAutoReconnect(true);
  WiFi.setHostname(g_host.c_str());
  WiFi.begin(ssid.c_str(), pass.c_str());
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(300);
    if (millis() - t0 > timeout_ms) return false;
  }
  return true;
}

void setup() {
  Serial.begin(115200);
  make_host();
  Serial.println("camera id: " + g_host);
  if (!init_camera()) {
    Serial.println("camera init failed");
    diag_camera();
    delay(15000);
    ESP.restart();
  }
  if (try_saved_wifi(20000)) {
    start_stream_server();
    start_landing_server();
    if (MDNS.begin(g_host.c_str())) {
      MDNS.addService("http", "tcp", 81);
      MDNS.addService("esp32cam", "tcp", 81);
    }
    Serial.print("Stream: http://");
    Serial.print(WiFi.localIP());
    Serial.println(":81/stream");
  } else {
    start_portal();
  }
}

void loop() {
  // 'f' on the serial monitor = forget saved Wi-Fi and restart into setup mode
  if (Serial.available() && Serial.read() == 'f') {
    Preferences p; p.begin("wifi", false); p.clear(); p.end();
    Preferences q; q.begin("pair", false); q.clear(); q.end();
    Serial.println("Wi-Fi forgotten, restarting...");
    delay(500);
    ESP.restart();
  }

  if (g_portal) {
    g_dns.processNextRequest();
    if (g_restart_at && millis() > g_restart_at) ESP.restart();
    // saved network exists but was unreachable: retry every 5 min (router may have been down)
    if (g_has_creds && millis() - g_portal_start > 300000UL) ESP.restart();
    delay(5);
    return;
  }

  static uint32_t down_since = 0;
  if (WiFi.status() != WL_CONNECTED) {
    if (!down_since) down_since = millis();
    if (millis() - down_since > 60000) ESP.restart();
    WiFi.reconnect();
  } else {
    down_since = 0;
  }
  if (millis() > REBOOT_EVERY_MS) ESP.restart();
  delay(10000);
}
