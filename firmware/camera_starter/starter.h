// Starter for new camera boards. Upload it once by USB; the Pi does the rest.
//
//   1. It looks for the camera: tries the known wirings until one delivers a picture.
//   2. It opens the Wi-Fi network "ESP32CAM-Setup", asks for your Wi-Fi, and shows its address on your router.
//   3. The live picture is at that address until the Pi has installed the camera firmware.
//   4. It waits for the Pi's "Setup new camera asset" page, which reads what was found, can test another wiring,
//      and installs the right camera firmware over Wi-Fi.
// If that firmware does not deliver pictures, the starter comes back by itself. Uploading it by USB starts clean.
//
// HTTP (port 80). Changes are accepted from the paired Pi only; before the first /pair, from everybody.
//   GET  /                   the live picture
//   GET  /info               {"type":"esp32-starter", ...}: how the Pi finds new boards
//   GET  /hardware           everything that was detected
//   POST /camera?layout=N    tests wiring N and takes a picture. Answers like /hardware
//   POST /camera?pins=...    the same with pins that the person entered: 16 numbers with commas in the order of CamBoard
//                            (camera_module.h), -1 = not connected
//   GET  /snap               a fresh picture
//   POST /choose?layout=N    keeps a wiring that has delivered a picture; the camera firmware tries it first
//   POST /choose?pins=...    the same for entered pins
//   GET  /pair?port=N        the caller becomes the paired Pi
//   /update                  see wireless_update.h
//
// sketch_parts.h, wireless_update.h and camera_module.h are copies: tools/sync_wireless_update.sh.
#pragma once
#include "arduino_settings.h"
#include <WiFi.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <lwip/sockets.h>
#include "driver/gpio.h"
#include "esp_app_desc.h"
#include "esp_flash.h"
#include "esp_http_server.h"
#include "esp_partition.h"
#include "nvs_flash.h"
#include "esp_flash_partitions.h"
#include "esp_flash_internal.h"
#include "esp_rom_md5.h"
#include "wireless_update.h"
#include "camera_module.h"

#define FW_VERSION "starter-4"
#if CONFIG_IDF_TARGET_ESP32S3
#include "esp32s3/rom/crc.h"
#define FW_BOARD   "starter-esp32s3"
#define FAMILY     "ESP32-S3"
#else
#include "esp32/rom/crc.h"
#define FW_BOARD   "starter-esp32"
#define FAMILY     "ESP32"
#endif
#define AP_SSID    "ESP32CAM-Setup"
#define WIFI_RETRY_WAITS_S   3, 5, 8, 13, 20
#define WIFI_IP_WAIT_MS      10000

static String g_host;
static volatile uint32_t g_restart_at = 0;
#include "setup_page.h"
#include "sketch_parts.h"

// ======================= camera test =======================
struct CamTest {
  int layout = -1;                    // the wiring that was tested, -1 = none delivered a picture; after the known ones: entered pins
  bool ok = false, jpeg = false;      // jpeg: the module makes JPEG pictures itself
  char sensor[16] = "", problem[96] = "";
  uint16_t pid = 0;
  int w = 0, h = 0;
  uint32_t xclk = 0;
};
static CamTest g_test;
static bool g_cam_on = false;           // only setup() and the web server's one task use the camera, so no lock is needed

// The wiring that the person entered, for boards that are not in cam_boards().
#define OWN_NAME "Own pins"
#define PIN_COUNT 16
static int8_t g_own_pins[PIN_COUNT];
static CamBoard g_own = {OWN_NAME, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1};
static void set_own(const int8_t* p) {
  memcpy(g_own_pins, p, sizeof(g_own_pins));
  g_own = {OWN_NAME, p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7], p[8], p[9], p[10], p[11], p[12], p[13], p[14], p[15]};
}
static int own_layout() { int n; cam_boards(&n); return n; }
static const CamBoard* board_at(int layout) {
  int n; const CamBoard* boards = cam_boards(&n);
  return layout < 0 || layout > n ? NULL : layout == n ? &g_own : &boards[layout];
}

static esp_err_t cam_open(const CamBoard& b, bool raw, uint32_t xclk) {
  const bool big = psramFound();
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0; c.ledc_timer = LEDC_TIMER_0;
  cam_set_pins(&c, b);
  c.xclk_freq_hz = xclk;
  c.pixel_format = raw ? PIXFORMAT_YUV422 : PIXFORMAT_JPEG;
  c.frame_size = raw || !big ? FRAMESIZE_QVGA : FRAMESIZE_SVGA;
  c.jpeg_quality = 12;
  c.fb_count = big ? 2 : 1;
  c.fb_location = big ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;
  c.grab_mode = big ? CAMERA_GRAB_LATEST : CAMERA_GRAB_WHEN_EMPTY;
  const esp_err_t e = esp_camera_init(&c);
  g_cam_on = e == ESP_OK;
  return e;
}
static void cam_close() { if (g_cam_on) esp_camera_deinit(); g_cam_on = false; }

// Takes a picture with one wiring. The camera stays on if that worked.
static void cam_test(int layout) {
  const CamBoard* board = board_at(layout);
  cam_close();
  g_test = CamTest();
  if (!board) return;
  Serial.printf("testing %s: ", board->name);
#if !CONFIG_IDF_TARGET_ESP32S3
  if (!layout) { pinMode(4, OUTPUT); digitalWrite(4, LOW); }     // AI-Thinker: the bright white LED off
#endif
  g_test.layout = layout;
  strlcpy(g_test.problem, "No camera answers with this wiring", sizeof(g_test.problem));
  for (int attempt = 0; attempt < 3 && !g_test.ok; attempt++) {
    const bool raw = attempt == 2;                    // modules without JPEG
    const esp_err_t e = cam_open(*board, raw, attempt ? 10000000 : 20000000);
    if (e == ESP_ERR_NOT_FOUND) break;                // nothing on the camera's control wires
    if (e != ESP_OK) {
      esp_camera_deinit();
      if (e == ESP_ERR_NOT_SUPPORTED) attempt = 1;    // go straight to raw
      strlcpy(g_test.problem, "The camera module answers but can't be started", sizeof(g_test.problem));
      continue;
    }
    strlcpy(g_test.problem, "The camera module answers but sends no picture. Check its ribbon cable", sizeof(g_test.problem));
    sensor_t* s = esp_camera_sensor_get();
    camera_sensor_info_t* info = esp_camera_sensor_get_info(&s->id);
    strlcpy(g_test.sensor, info ? info->name : "unknown", sizeof(g_test.sensor));
    g_test.pid = s->id.PID;
    for (int i = 0; i < 6; i++) {                     // the first pictures are too dark or too bright
      camera_fb_t* fb = esp_camera_fb_get();
      if (!fb) break;
      g_test.w = fb->width; g_test.h = fb->height; g_test.jpeg = !raw;
      g_test.xclk = attempt ? 10000000 : 20000000;
      g_test.ok = i == 5;
      esp_camera_fb_return(fb);
    }
    if (!g_test.ok) cam_close();
  }
  if (g_test.ok) g_test.problem[0] = 0;
  Serial.println(g_test.ok ? g_test.sensor : g_test.problem);
}

static void cam_find() {
  int8_t pins[PIN_COUNT];
  Preferences p; p.begin("board", true);
  const bool own = p.getString("name", "") == OWN_NAME && p.getBytes("pins", pins, sizeof(pins)) == sizeof(pins);
  p.end();
  if (own) { set_own(pins); cam_test(own_layout()); if (g_test.ok) return; }
  for (int i = 0; i < own_layout(); i++) { cam_test(i); if (g_test.ok) return; }
  cam_test(-1);
  strlcpy(g_test.problem, "No camera found with any known wiring", sizeof(g_test.problem));
}

// ======================= HTTP =======================
static char g_pi_ip[16] = "";

static bool peer(httpd_req_t* req, char* out, size_t n) {
  struct sockaddr_in6 a; socklen_t l = sizeof(a);
  if (getpeername(httpd_req_to_sockfd(req), (struct sockaddr*)&a, &l)) return false;
  const uint8_t* b = a.sin6_family == AF_INET6 ? (const uint8_t*)&a.sin6_addr + 12 : (const uint8_t*)&((struct sockaddr_in*)&a)->sin_addr;
  snprintf(out, n, "%u.%u.%u.%u", b[0], b[1], b[2], b[3]);
  return true;
}
static bool from_pi(httpd_req_t* req) {
  char ip[16];
  if (on_setup_net(req)) return false;               // that network has no password
  return !g_pi_ip[0] || (peer(req, ip, sizeof(ip)) && !strcmp(ip, g_pi_ip));
}

static esp_err_t json(httpd_req_t* req, const String& j) {
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, j.c_str(), j.length());
}

// Could a camera be connected to these pins? The Pi asks the person for them, so say exactly what is wrong. A wrong pin
// can crash the chip: some don't exist, and some belong to the flash or the extra memory.
static bool pins_ok(const int* v, char* why, size_t size) {
  static const char* const names[PIN_COUNT] = {"PWDN", "RESET", "XCLK", "SDA", "SCL", "D7", "D6", "D5", "D4", "D3", "D2", "D1", "D0", "VSYNC", "HREF", "PCLK"};
  for (int i = 0; i < PIN_COUNT; i++) {
    const char* bad = NULL;
#if CONFIG_IDF_TARGET_ESP32S3
    const bool flash = v[i] >= 26 && v[i] <= 32;
#if CONFIG_SPIRAM_MODE_OCT
    const bool memory = v[i] >= 33 && v[i] <= 37 && psramFound();
#else
    const bool memory = false;
#endif
#else
    const bool flash = v[i] >= 6 && v[i] <= 11, memory = (v[i] == 16 || v[i] == 17) && psramFound();
#endif
    if (v[i] == -1) bad = i < 2 ? NULL : "every camera needs this pin";
    else if (v[i] < 0 || v[i] >= GPIO_NUM_MAX || !GPIO_IS_VALID_GPIO(v[i])) bad = "this chip has no such pin";
    else if (flash) bad = "the chip uses this pin for its flash memory";
    else if (memory) bad = "the chip uses this pin for its extra memory";
    else if (i < 5 && !GPIO_IS_VALID_OUTPUT_GPIO(v[i])) bad = "this pin can only be an input";
    if (bad) { snprintf(why, size, "%s = %d: %s", names[i], v[i], bad); return false; }
  }
  return true;
}

// The wiring that a request names, by layout=N or pins=... The answer is its number, or -1 with the reason in why.
static int query_wiring(httpd_req_t* req, int8_t* pins, char* why, size_t size) {
  char q[160], text[128];
  strlcpy(why, "unknown wiring", size);
  if (httpd_req_get_url_query_str(req, q, sizeof(q)) != ESP_OK) return -1;
  if (httpd_query_key_value(q, "layout", text, sizeof(text)) == ESP_OK) {
    const int layout = isdigit((unsigned char)text[0]) ? atoi(text) : -1;
    return layout < own_layout() ? layout : -1;
  }
  if (httpd_query_key_value(q, "pins", text, sizeof(text)) != ESP_OK) return -1;
  int v[PIN_COUNT], n = 0;
  for (char* at = text;; at++) {
    char* end;
    const long x = strtol(at, &end, 10);
    if (end == at || n == PIN_COUNT || (*end && *end != ',')) { n = -1; break; }
    v[n++] = x < -1 || x > 99 ? 99 : (int)x;         // 99: no chip has it
    if (!*end) break;
    at = end;
  }
  if (n != PIN_COUNT) { strlcpy(why, "needs 16 pin numbers with commas between them", size); return -1; }
  if (!pins_ok(v, why, size)) return -1;
  for (int i = 0; i < PIN_COUNT; i++) pins[i] = (int8_t)v[i];
  return own_layout();
}

static esp_err_t info_handler(httpd_req_t* req) {
  return json(req, "{\"type\":\"esp32-starter\",\"id\":\"" + g_host + "\",\"ip\":\"" + WiFi.localIP().toString() + "\",\"fw\":\"" FW_VERSION "\"}");
}

static esp_err_t hardware_handler(httpd_req_t* req) {
  uint32_t flash = 0;
  esp_flash_get_physical_size(NULL, &flash);
  const esp_partition_t* slot = esp_ota_get_next_update_partition(NULL);
  int n; const CamBoard* boards = cam_boards(&n);
  String j; j.reserve(1000);
  j = "{\"id\":\"" + g_host + "\",\"family\":\"" FAMILY "\",\"chip\":\"" + ESP.getChipModel() + "\",\"revision\":" + ESP.getChipRevision() +
      ",\"cores\":" + ESP.getChipCores() + ",\"mhz\":" + ESP.getCpuFreqMHz() + ",\"flash\":" + flash + ",\"psram\":" + ESP.getPsramSize() +
      ",\"max_size\":" + (slot ? slot->size : 0) + ",\"rssi\":" + WiFi.RSSI() + ",\"reset_reason\":" + (int)esp_reset_reason() + ",\"starter\":\"" FW_VERSION "\",\"own_pins\":true,\"layouts\":[";
  for (int i = 0; i < n; i++) j += String(i ? "," : "") + "\"" + boards[i].name + "\"";
  j += String("],\"camera\":{\"ok\":") + (g_test.ok ? "true" : "false") + ",\"layout\":" + (g_test.layout < 0 ? String("null") : String(g_test.layout)) +
       ",\"sensor\":\"" + g_test.sensor + "\",\"pid\":" + g_test.pid + ",\"makes_jpeg\":" + (g_test.jpeg ? "true" : "false") +
       ",\"width\":" + g_test.w + ",\"height\":" + g_test.h + ",\"problem\":\"" + g_test.problem + "\"";
  if (g_test.layout == n) {                           // the entered pins
    for (int i = 0; i < PIN_COUNT; i++) j += (i ? "," : ",\"pins\":[") + String(g_own_pins[i]);
    j += "]";
  }
  j += "}}";
  return json(req, j);
}

static esp_err_t camera_handler(httpd_req_t* req) {
  if (!from_pi(req)) return wu_reply(req, "403 Forbidden", "only the paired Pi may do this");
  int8_t pins[PIN_COUNT]; char why[96];
  const int layout = query_wiring(req, pins, why, sizeof(why));
  if (layout < 0) return wu_reply(req, "400 Bad Request", why);
  if (layout == own_layout()) set_own(pins);
  cam_test(layout);
  return hardware_handler(req);
}

static esp_err_t snap_handler(httpd_req_t* req) {
  if (!g_test.ok) return wu_reply(req, "404 Not Found", "no picture yet");
  if (!g_cam_on) {                                    // an update was started and did not finish
    if (cam_open(*board_at(g_test.layout), !g_test.jpeg, g_test.xclk) != ESP_OK) esp_camera_deinit();
  }
  camera_fb_t* fb = g_cam_on ? esp_camera_fb_get() : NULL;
  if (!fb) { cam_close(); return wu_reply(req, "503 Service Unavailable", "the camera sends no picture"); }
  httpd_resp_set_type(req, "image/jpeg");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  esp_err_t e = ESP_FAIL;
  if (g_test.jpeg) e = httpd_resp_send(req, (const char*)fb->buf, fb->len);
  else {
    uint8_t* jpg = NULL; size_t len = 0;
    if (frame2jpg(fb, 80, &jpg, &len)) e = httpd_resp_send(req, (const char*)jpg, len);
    free(jpg);
  }
  esp_camera_fb_return(fb);
  return e;
}

// Loads one picture after the other. That needs no second server, serves several viewers, and goes on by itself after
// a restart. Once the camera firmware is installed, the same address leads to the Pi.
static const char LIVE_HTML[] = R"rawliteral(<!doctype html><html lang=en><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name=color-scheme content=dark>
<title>New camera</title><link rel=icon href="data:,">
<style>body{margin:0;min-height:100vh;min-height:100dvh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:18px;padding:16px;
box-sizing:border-box;background:#1c1c1e;color:#f6f6f8;font:500 17px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;text-align:center}
img{max-width:100%;max-height:78vh;border-radius:24px;background:#2c2c2e}p{margin:0;color:#c7c7cc;font-weight:400;max-width:34em}</style>
<img id=i alt="Live picture" hidden><p id=t role=status>Waiting for the picture…</p>
<p>To record this camera and change its settings, open the camera page of your Pi and tap “Add camera assets”.</p>
<script>const i=document.getElementById('i'),t=document.getElementById('t');let n=0,bad=0;
function next(){i.src='/snap?'+Date.now()+n++}
i.onload=()=>{bad=0;i.hidden=false;t.textContent='Live picture';setTimeout(next,40)};
i.onerror=()=>{if(++bad>3){t.textContent='No picture at the moment. Trying again…';i.hidden=true}
if(bad%5==0)fetch('/info').then(r=>r.json()).then(j=>{if(j.type!='esp32-starter')location.reload()}).catch(()=>{});setTimeout(next,1500)};next()</script></html>)rawliteral";

static esp_err_t root_handler(httpd_req_t* req) {
  if (on_setup_net(req)) return portal_root(req);
  httpd_resp_set_type(req, "text/html");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, LIVE_HTML, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t choose_handler(httpd_req_t* req) {
  if (!from_pi(req)) return wu_reply(req, "403 Forbidden", "only the paired Pi may do this");
  int8_t pins[PIN_COUNT]; char why[96];
  const int layout = query_wiring(req, pins, why, sizeof(why));
  if (layout < 0) return wu_reply(req, "400 Bad Request", why);
  const bool own = layout == own_layout();
  if (!g_test.ok || g_test.layout != layout || (own && memcmp(pins, g_own_pins, sizeof(pins))))
    return wu_reply(req, "409 Conflict", "this wiring has not delivered a picture yet");
  Preferences p; p.begin("board", false);
  // The pins are for the starter itself: it needs them when it restarts before the camera firmware is on the board.
  const bool ok = (!own || p.putBytes("pins", pins, sizeof(pins)) == sizeof(pins)) && p.putString("name", board_at(layout)->name) > 0;
  p.end();
  return ok ? wu_reply(req, "200 OK", NULL) : wu_reply(req, "500 Internal Server Error", "could not save the wiring");
}

static esp_err_t pair_handler(httpd_req_t* req) {
  if (!from_pi(req)) return wu_reply(req, "403 Forbidden", "already paired with another Pi");
  char ip[16], q[32], v[8]; int port = 8080;
  if (!peer(req, ip, sizeof(ip))) return ESP_FAIL;
  if (httpd_req_get_url_query_str(req, q, sizeof(q)) == ESP_OK && httpd_query_key_value(q, "port", v, sizeof(v)) == ESP_OK) port = atoi(v);
  if (port < 1 || port > 65535) port = 8080;
  strlcpy(g_pi_ip, ip, sizeof(g_pi_ip));
  Preferences p; p.begin("pair", false); p.putString("ip", ip); p.putInt("port", port); p.end();
  return wu_reply(req, "200 OK", NULL);
}

static void start_server() {
  httpd_config_t c = HTTPD_DEFAULT_CONFIG();
  c.stack_size = 8192; c.max_uri_handlers = 20; c.lru_purge_enable = true;
  c.uri_match_fn = httpd_uri_match_wildcard;
  httpd_handle_t h = NULL;
  if (httpd_start(&h, &c) != ESP_OK) { Serial.println("web server failed, restarting"); delay(5000); ESP.restart(); }
  wu_register(h);
  static const httpd_uri_t uris[] = {
    {"/",         HTTP_GET,  root_handler,     NULL},
    {"/info",     HTTP_GET,  info_handler,     NULL},
    {"/hardware", HTTP_GET,  hardware_handler, NULL},
    {"/camera",   HTTP_POST, camera_handler,   NULL},
    {"/snap",     HTTP_GET,  snap_handler,     NULL},
    {"/choose",   HTTP_POST, choose_handler,   NULL},
    {"/pair",     HTTP_GET,  pair_handler,     NULL}};
  for (const httpd_uri_t& u : uris) httpd_register_uri_handler(h, &u);
  portal_register(h);
}

// ======================= room for the S3 firmware =======================
// "Minimal SPIFFS" is the one partition scheme that every board offers, but its two areas of 1.9 MB are too small for
// the S3 camera firmware. So on an S3 the starter makes both areas larger, once after the upload: 6.25 MB with 16 MB
// flash (Espressif's default_16MB), 3.9 MB with 8 MB flash. The areas in use now stay where they are.
// pi/fw_build.py builds the camera firmware for the same layouts.
#if CONFIG_IDF_TARGET_ESP32S3
static void use_all_flash() {
  uint32_t real = 0, known = 0;
  esp_flash_get_physical_size(NULL, &real);
  esp_flash_get_size(NULL, &known);                      // the "Flash Size" of the upload; the bootloader goes by it
  const esp_partition_t* run = esp_ota_get_running_partition();
  if (real < known || known < 0x800000 || !run || run->address != 0x10000) return;

  const uint32_t app = known >= 0x1000000 ? 0x640000 : 0x3E0000, spiffs = known >= 0x1000000 ? 0x360000 : 0x20000;
  const struct { const char* name; uint8_t type, sub; uint32_t at, size; } want[] = {
    {"nvs",      PART_TYPE_DATA, PART_SUBTYPE_DATA_WIFI,    0x9000,                      0x5000},
    {"otadata",  PART_TYPE_DATA, PART_SUBTYPE_DATA_OTA,     0xe000,                      0x2000},
    {"app0",     PART_TYPE_APP,  PART_SUBTYPE_OTA_FLAG,     0x10000,                     app},
    {"app1",     PART_TYPE_APP,  PART_SUBTYPE_OTA_FLAG + 1, 0x10000 + app,               app},
    {"spiffs",   PART_TYPE_DATA, 0x82,                      0x10000 + 2 * app,           spiffs},
    {"coredump", PART_TYPE_DATA, 0x03,                      0x10000 + 2 * app + spiffs,  0x10000}};
  const int n = sizeof(want) / sizeof(want[0]);
  const uint32_t table_at = 0x8000;
  static uint8_t table[4096], check[4096];
  memset(table, 0xFF, sizeof(table));
  esp_partition_info_t* e = (esp_partition_info_t*)table;
  for (int i = 0; i < n; i++) {
    memset(&e[i], 0, sizeof(e[i]));
    e[i].magic = ESP_PARTITION_MAGIC;
    e[i].type = want[i].type; e[i].subtype = want[i].sub;
    e[i].pos.offset = want[i].at; e[i].pos.size = want[i].size;
    strlcpy((char*)e[i].label, want[i].name, sizeof(e[i].label));
  }
  uint8_t* sum = (uint8_t*)&e[n];                        // last line: a checksum
  sum[0] = ESP_PARTITION_MAGIC_MD5 & 0xFF; sum[1] = ESP_PARTITION_MAGIC_MD5 >> 8;
  md5_context_t md; esp_rom_md5_init(&md); esp_rom_md5_update(&md, table, n * sizeof(e[0])); esp_rom_md5_final(sum + 16, &md);

  if (esp_flash_read(NULL, check, table_at, sizeof(check)) != ESP_OK || !memcmp(check, table, sizeof(table))) return;
  Serial.println("Making room for the camera firmware. Don't unplug the board...");
  bool ok = false;
  esp_flash_set_dangerous_write_protection(esp_flash_default_chip, false);
  for (int i = 0; i < 5 && !ok; i++)
    ok = esp_flash_erase_region(NULL, table_at, sizeof(table)) == ESP_OK && esp_flash_write(NULL, table, table_at, sizeof(table)) == ESP_OK &&
         esp_flash_read(NULL, check, table_at, sizeof(check)) == ESP_OK && !memcmp(check, table, sizeof(table));
  esp_flash_set_dangerous_write_protection(esp_flash_default_chip, true);
  Serial.println(ok ? "Done, restarting" : "That did not work. Please upload the starter again");
  Serial.flush();
  if (ok) ESP.restart();
}
#else
static void use_all_flash() {}
#endif

// ======================= start and loop =======================
extern "C" bool verifyRollbackLater() { return true; }
static const char FW_FILE_TAG[] = WU_FILE_TAG(FW_BOARD, FW_VERSION);
static bool always_healthy() { return true; }

#ifndef STARTER_NETWORK                 // the emulator test brings its own network
static bool starter_network() {
  if (try_saved_wifi(20000)) { WiFi.setAutoReconnect(false); return true; }
  start_portal();
  return false;
}
#define STARTER_NETWORK starter_network
#endif

void setup() {
  Serial.begin(115200);
  char b[24]; const uint64_t m = ESP.getEfuseMac();
  snprintf(b, sizeof(b), "esp32cam-%02x%02x%02x", (unsigned)((m >> 24) & 0xFF), (unsigned)((m >> 32) & 0xFF), (unsigned)((m >> 40) & 0xFF));
  g_host = b;                           // the same name the camera firmware will use
  Serial.printf("\n%s\nStarter for new cameras, board id %s\n", FW_FILE_TAG, b);
  clean_after_upload();
  use_all_flash();
  static const WirelessUpdate update = {FW_BOARD, FW_VERSION, g_host.c_str(), from_pi, cam_close, always_healthy, true};
  wu_begin(update);
  cam_find();
  Preferences p; p.begin("pair", true); strlcpy(g_pi_ip, p.getString("ip", "").c_str(), sizeof(g_pi_ip)); p.end();
  const bool online = STARTER_NETWORK();
  start_server();
  if (!online) return;
  Serial.println("Ready at http://" + WiFi.localIP().toString() + ". Now open \"Add camera assets\" on the Pi page.");
}

void loop() {
  if (g_restart_at && (int32_t)(millis() - g_restart_at) > 0) ESP.restart();
  if (g_portal) {
    g_dns.processNextRequest();
    portal_poll();
    if (g_has_creds && (g_join == JOIN_IDLE || g_join == JOIN_FAILED) && millis() - g_portal_start > 300000UL) ESP.restart();   // the router may be back
    if (g_join != JOIN_OK) { delay(5); return; }
  }
  wu_poll();
  if (g_has_creds) {                    // also while an update arrives: after a short drop the transfer goes on
    static uint32_t down = 0;
    const bool online = WiFi.status() == WL_CONNECTED;
    if (wifi_retry_due(millis(), online, WiFi.STA.connected())) WiFi.reconnect();
    if (online) down = 0;
    else if (!down) down = millis() | 1;
    else if (!wu_busy && (int32_t)(millis() - down) > 60000) ESP.restart();     // an update gives up and restarts by itself
  }
  delay(g_portal ? 5 : 200);
}
