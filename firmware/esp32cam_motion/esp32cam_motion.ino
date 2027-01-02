// ESP32-CAM (AI-Thinker) camera for the Pi recorder: best picture the fitted camera allows + motion detection.
//
// WHAT IT DOES
//   * Finds out which board it runs on (AI-Thinker, WROVER-KIT, M5Stack, ESP-EYE) and which camera module is
//     plugged in, by itself; see camera_module.h. For each module:
//       - OV2640 / OV3660 / OV5640: the camera makes the JPEG. Default 1024x768.
//       - GC2145 and other modules without JPEG: this sketch makes the JPEG, using both
//         processor cores. Default 640x480.
//   * Streams to ONE client, the Pi:   http://<camera-ip>:81/stream
//   * Detects motion on the board and reports it to the Pi page as "motion" boxes.
//   * Night mode: black and white with more light gain, switched on when the picture gets dark.
//     To see in full darkness the room also needs an 850 nm infrared lamp (the board has none).
//   * Keeps the addresses the Pi uses: /info  /pair  /snap  /settings  /ai  (port 80)
//     and sends browsers that open http://<camera-ip>/ to the Pi page.
//   Person detection is not included: Espressif's person models do not run on this older chip.
//
// HOW TO FLASH (Arduino IDE, "esp32 by Espressif Systems" 3.3.x)
//   Tools > Board            : AI Thinker ESP32-CAM
//   Tools > Partition Scheme : Minimal SPIFFS (1.9MB APP with OTA/128KB SPIFFS)
//   Keep the files wireless_update.h, camera_module.h and partitions.csv in the same folder as this sketch.
//   Tools > Erase All Flash  : Disabled   (not needed: every upload starts clean, see below)
//   Connect IO0 to GND, press RESET, click Upload. Then remove the IO0 wire and press RESET.
//
// UPDATES OVER WI-FI: once this version has been uploaded by USB, the Pi can install later versions over Wi-Fi.
//   In the Arduino IDE choose Sketch > Export Compiled Binary and give esp32cam_motion.ino.bin to the Pi's Firmware page.
//   A wireless update keeps the Wi-Fi, the pairing and the settings. If the new version does not work, the old one
//   comes back by itself. How it is protected: see wireless_update.h.
//
// EVERY USB UPLOAD STARTS CLEAN: on the first start after an upload by USB the board erases its saved Wi-Fi, the pairing
//   with the Pi and all changed settings. Normal restarts, power cuts and wireless updates keep them.
//
// WI-FI: there is no password in this file. If the board has no saved Wi-Fi it opens the network
//   "ESP32CAM-Setup". Join it with a phone, the setup page opens (or go to http://192.168.4.1).
//
// SERIAL MONITOR (115200): a status line every 10 s. Send  i = status now,  f = forget Wi-Fi and pairing,
//   d = back to default picture settings,  z = next zoom step (1x, 1.5x, 2x) in the middle of the picture.
//
// ZOOM (experimental, OV3660 only): /settings?zoom=200&zoom_x=50&zoom_y=50 from the Pi. zoom is in percent, up to 200 at
//   XGA and 320 at VGA; zoom_x and zoom_y (0-100) choose the part of the view. Motion detection then sees only that part.

#include "esp_camera.h"
#include "jpeg_decoder.h"
#include <WiFi.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <ESPmDNS.h>
#include <Wire.h>
#include <math.h>
#include <lwip/sockets.h>
#include <lwip/inet.h>
#include <lwip/api.h>
#include <lwip/tcp.h>
#include <lwip/tcpip.h>
extern "C" {
#include <lwip/priv/sockets_priv.h>
}
#include "esp_http_server.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_heap_caps.h"
#include "esp_app_desc.h"
#include "esp_partition.h"
#include "nvs_flash.h"
#include "rom/crc.h"
#include "pairing.h"
#include "restart_log.h"
#include "wireless_update.h"
#include "camera_module.h"

// ---------------- SETTINGS ----------------
#define FW_VERSION        "motion-16"
#ifdef BUILD_BOARD                                // built by the Pi for one board, see camera_module.h
#define FW_BOARD          BUILD_BOARD
#else
#define FW_BOARD          "esp32cam-aithinker"   // wireless updates are accepted only for the same board type
#endif
#define AP_SSID           "ESP32CAM-Setup"

// Defaults. The Pi page (Camera settings) can change them later; the board remembers those changes.
#define JPEG_CAM_SIZE     "XGA"   // cameras with JPEG:    QVGA VGA SVGA XGA HD SXGA UXGA
#define RAW_CAM_SIZE      "VGA"   // cameras without JPEG: QVGA CIF VGA SVGA (bigger = slower)
#define DEFAULT_QUALITY   10      // 10 = best and largest, 63 = worst
#define DEFAULT_FPS       25      // upper limit; the real rate depends on camera and Wi-Fi

// Packets of video that may be on their way to the Pi at once. The Arduino core allows only 4, which held the
// stream at about 380 KB/s. More = faster, but each needs about 3 KB of memory. 4-14.
#define DEFAULT_SEND_PACKETS 12

// Wi-Fi lost while running: seconds to wait before each retry; the last value repeats.
// After 60 s offline (longer with several saved networks) the board restarts.
#define WN_WAITS_S           3, 5, 8, 13, 20

#define MOTION_CHECKS_PER_S  5
#define MOTION_THRESHOLD     14   // brightness change (0-255) that counts. Lower = more sensitive
#define MOTION_MIN_CELLS     4    // smallest moving area, in cells of a 40x30 grid
#define MOTION_HOLD_MS       2000 // motion ends after this long without movement

#define REBOOT_EVERY_MS   (24UL * 60UL * 60UL * 1000UL)
// ------------------------------------------

#include "wifi_networks.h"              // uses the waits above
#include "checkin.h"

#define FLASH_LED_GPIO  4       // AI-Thinker

#define SLOT_HEADROOM 128              // room in front of each picture for its HTTP part header

#pragma GCC optimize("O2")

// ======================= types (kept first: the Arduino IDE generates prototypes) =======================
struct JHuff { uint16_t code; uint8_t len; };
struct JBits { uint8_t* p; uint32_t acc; int n; };
struct ZoomWindow { int x0, y0, x1, y1, total_x, total_y; bool scale; };   // part of the sensor to read
struct MBox  { int16_t x, y, w, h; int cells; };       // in grid cells
struct Slot  { uint8_t* buf; size_t len; uint32_t seq; int refs; bool writing; };
struct EncJob { const uint8_t* yuv; int w, h, row0, row1; uint8_t* out; size_t cap; size_t len; uint32_t us; };
struct SizeName { const char* name; framesize_t fs; uint16_t w, h; };
struct CamSettings { char size[8]; int quality, fps, packets, night; CamLook look; };

//==ENCODER-BEGIN==
// ======================= JPEG encoder for YUYV frames =======================
// Baseline 4:2:0 JPEG straight from the camera's YUYV data. A frame is cut into two horizontal parts that
// are encoded independently (one per core) and joined with a JPEG restart marker.
static const uint8_t J_ZZ[64] = {
  0,1,8,16,9,2,3,10,17,24,32,25,18,11,4,5,12,19,26,33,40,48,41,34,27,20,13,6,7,14,21,28,
  35,42,49,56,57,50,43,36,29,22,15,23,30,37,44,51,58,59,52,45,38,31,39,46,53,60,61,54,47,55,62,63};
static const uint8_t J_QL[64] = {   // natural order
  16,11,10,16,24,40,51,61, 12,12,14,19,26,58,60,55, 14,13,16,24,40,57,69,56, 14,17,22,29,51,87,80,62,
  18,22,37,56,68,109,103,77, 24,35,55,64,81,104,113,92, 49,64,78,87,103,121,120,101, 72,92,95,98,112,100,103,99};
static const uint8_t J_QC[64] = {
  17,18,24,47,99,99,99,99, 18,21,26,66,99,99,99,99, 24,26,56,99,99,99,99,99, 47,66,99,99,99,99,99,99,
  99,99,99,99,99,99,99,99, 99,99,99,99,99,99,99,99, 99,99,99,99,99,99,99,99, 99,99,99,99,99,99,99,99};
static const uint8_t J_DCL_N[16] = {0,1,5,1,1,1,1,1,1,0,0,0,0,0,0,0};
static const uint8_t J_DCC_N[16] = {0,3,1,1,1,1,1,1,1,1,1,0,0,0,0,0};
static const uint8_t J_DC_V[12]  = {0,1,2,3,4,5,6,7,8,9,10,11};
static const uint8_t J_ACL_N[16] = {0,2,1,3,3,2,4,3,5,5,4,4,0,0,1,0x7d};
static const uint8_t J_ACL_V[162] = {
  0x01,0x02,0x03,0x00,0x04,0x11,0x05,0x12,0x21,0x31,0x41,0x06,0x13,0x51,0x61,0x07,0x22,0x71,0x14,0x32,0x81,0x91,0xa1,0x08,0x23,0x42,0xb1,0xc1,0x15,0x52,0xd1,0xf0,
  0x24,0x33,0x62,0x72,0x82,0x09,0x0a,0x16,0x17,0x18,0x19,0x1a,0x25,0x26,0x27,0x28,0x29,0x2a,0x34,0x35,0x36,0x37,0x38,0x39,0x3a,0x43,0x44,0x45,0x46,0x47,0x48,0x49,
  0x4a,0x53,0x54,0x55,0x56,0x57,0x58,0x59,0x5a,0x63,0x64,0x65,0x66,0x67,0x68,0x69,0x6a,0x73,0x74,0x75,0x76,0x77,0x78,0x79,0x7a,0x83,0x84,0x85,0x86,0x87,0x88,0x89,
  0x8a,0x92,0x93,0x94,0x95,0x96,0x97,0x98,0x99,0x9a,0xa2,0xa3,0xa4,0xa5,0xa6,0xa7,0xa8,0xa9,0xaa,0xb2,0xb3,0xb4,0xb5,0xb6,0xb7,0xb8,0xb9,0xba,0xc2,0xc3,0xc4,0xc5,
  0xc6,0xc7,0xc8,0xc9,0xca,0xd2,0xd3,0xd4,0xd5,0xd6,0xd7,0xd8,0xd9,0xda,0xe1,0xe2,0xe3,0xe4,0xe5,0xe6,0xe7,0xe8,0xe9,0xea,0xf1,0xf2,0xf3,0xf4,0xf5,0xf6,0xf7,0xf8,0xf9,0xfa};
static const uint8_t J_ACC_N[16] = {0,2,1,2,4,4,3,4,7,5,4,4,0,1,2,0x77};
static const uint8_t J_ACC_V[162] = {
  0x00,0x01,0x02,0x03,0x11,0x04,0x05,0x21,0x31,0x06,0x12,0x41,0x51,0x07,0x61,0x71,0x13,0x22,0x32,0x81,0x08,0x14,0x42,0x91,0xa1,0xb1,0xc1,0x09,0x23,0x33,0x52,0xf0,
  0x15,0x62,0x72,0xd1,0x0a,0x16,0x24,0x34,0xe1,0x25,0xf1,0x17,0x18,0x19,0x1a,0x26,0x27,0x28,0x29,0x2a,0x35,0x36,0x37,0x38,0x39,0x3a,0x43,0x44,0x45,0x46,0x47,0x48,
  0x49,0x4a,0x53,0x54,0x55,0x56,0x57,0x58,0x59,0x5a,0x63,0x64,0x65,0x66,0x67,0x68,0x69,0x6a,0x73,0x74,0x75,0x76,0x77,0x78,0x79,0x7a,0x82,0x83,0x84,0x85,0x86,0x87,
  0x88,0x89,0x8a,0x92,0x93,0x94,0x95,0x96,0x97,0x98,0x99,0x9a,0xa2,0xa3,0xa4,0xa5,0xa6,0xa7,0xa8,0xa9,0xaa,0xb2,0xb3,0xb4,0xb5,0xb6,0xb7,0xb8,0xb9,0xba,0xc2,0xc3,
  0xc4,0xc5,0xc6,0xc7,0xc8,0xc9,0xca,0xd2,0xd3,0xd4,0xd5,0xd6,0xd7,0xd8,0xd9,0xda,0xe2,0xe3,0xe4,0xe5,0xe6,0xe7,0xe8,0xe9,0xea,0xf2,0xf3,0xf4,0xf5,0xf6,0xf7,0xf8,0xf9,0xfa};

static JHuff   j_hdc[2][12], j_hac[2][256];
static uint8_t j_q[2][64];          // natural order
static float   j_scale[2][64];      // 1 / (quantiser * DCT scale), zigzag order
static uint8_t j_zz[64];            // RAM copy of the zigzag order

static void j_build_huff(const uint8_t* n, const uint8_t* v, JHuff* t) {
  uint16_t code = 0; int k = 0;
  for (int l = 1; l <= 16; l++) {
    for (int i = 0; i < n[l - 1]; i++, k++) { t[v[k]].code = code++; t[v[k]].len = l; }
    code <<= 1;
  }
}

// pct: 1..100, usual JPEG quality scale. Call only while no encoding is running.
static void j_set_quality(int pct) {
  static bool tables = false;
  if (!tables) {
    j_build_huff(J_DCL_N, J_DC_V, j_hdc[0]);  j_build_huff(J_DCC_N, J_DC_V, j_hdc[1]);
    j_build_huff(J_ACL_N, J_ACL_V, j_hac[0]); j_build_huff(J_ACC_N, J_ACC_V, j_hac[1]);
    memcpy(j_zz, J_ZZ, 64);
    tables = true;
  }
  static const float aan[8] = {1.0f, 1.387039845f, 1.306562965f, 1.175875602f, 1.0f, 0.785694958f, 0.541196100f, 0.275899379f};
  if (pct < 5) pct = 5;
  if (pct > 95) pct = 95;
  int s = pct < 50 ? 5000 / pct : 200 - pct * 2;
  for (int c = 0; c < 2; c++) {
    for (int i = 0; i < 64; i++) {
      int q = ((c ? J_QC[i] : J_QL[i]) * s + 50) / 100;
      j_q[c][i] = q < 1 ? 1 : (q > 255 ? 255 : q);
    }
    for (int k = 0; k < 64; k++) {
      int i = J_ZZ[k];
      j_scale[c][k] = 1.0f / (j_q[c][i] * aan[i >> 3] * aan[i & 7] * 8.0f);
    }
  }
}

static uint8_t* j_table(uint8_t* p, int id, const uint8_t* n, const uint8_t* v, int count) {
  int len = 19 + count;
  *p++ = 0xFF; *p++ = 0xC4; *p++ = len >> 8; *p++ = len & 255; *p++ = id;
  memcpy(p, n, 16); p += 16;
  memcpy(p, v, count);
  return p + count;
}

// Writes the file header (about 640 bytes). dri = MCUs per restart interval.
static size_t j_header(uint8_t* out, int w, int h, int dri) {
  uint8_t* p = out;
  static const uint8_t app0[20] = {0xFF,0xD8,0xFF,0xE0,0,16,'J','F','I','F',0,1,1,0,0,1,0,1,0,0};
  memcpy(p, app0, 20); p += 20;
  for (int c = 0; c < 2; c++) {
    *p++ = 0xFF; *p++ = 0xDB; *p++ = 0; *p++ = 67; *p++ = c;
    for (int k = 0; k < 64; k++) *p++ = j_q[c][J_ZZ[k]];
  }
  const uint8_t sof[19] = {0xFF,0xC0,0,17,8,(uint8_t)(h >> 8),(uint8_t)h,(uint8_t)(w >> 8),(uint8_t)w,3, 1,0x22,0, 2,0x11,1, 3,0x11,1};
  memcpy(p, sof, 19); p += 19;
  p = j_table(p, 0x00, J_DCL_N, J_DC_V, 12);
  p = j_table(p, 0x10, J_ACL_N, J_ACL_V, 162);
  p = j_table(p, 0x01, J_DCC_N, J_DC_V, 12);
  p = j_table(p, 0x11, J_ACC_N, J_ACC_V, 162);
  const uint8_t tail[20] = {0xFF,0xDD,0,4,(uint8_t)(dri >> 8),(uint8_t)dri, 0xFF,0xDA,0,12,3, 1,0x00, 2,0x11, 3,0x11, 0,63,0};
  memcpy(p, tail, 20); p += 20;
  return p - out;
}

static inline __attribute__((always_inline)) void j_put(JBits* b, uint32_t code, int len) {
  b->acc = (b->acc << len) | code;     // never more than 7 + 16 bits pending
  b->n += len;
  while (b->n >= 8) {
    b->n -= 8;
    uint8_t c = b->acc >> b->n;
    *b->p++ = c;
    if (c == 0xFF) *b->p++ = 0;
  }
}

// AAN forward DCT, one line of 8 values with the given stride.
static inline __attribute__((always_inline)) void j_dct8(float* d, int s) {
  float t0 = d[0] + d[7*s], t7 = d[0] - d[7*s], t1 = d[s] + d[6*s], t6 = d[s] - d[6*s];
  float t2 = d[2*s] + d[5*s], t5 = d[2*s] - d[5*s], t3 = d[3*s] + d[4*s], t4 = d[3*s] - d[4*s];
  float a0 = t0 + t3, a3 = t0 - t3, a1 = t1 + t2, a2 = t1 - t2;
  d[0] = a0 + a1; d[4*s] = a0 - a1;
  float z1 = (a2 + a3) * 0.707106781f;
  d[2*s] = a3 + z1; d[6*s] = a3 - z1;
  a0 = t4 + t5; a1 = t5 + t6; a2 = t6 + t7;
  float z5 = (a0 - a2) * 0.382683433f;
  float z2 = 0.541196100f * a0 + z5, z4 = 1.306562965f * a2 + z5, z3 = a1 * 0.707106781f;
  float z11 = t7 + z3, z13 = t7 - z3;
  d[5*s] = z13 + z2; d[3*s] = z13 - z2; d[s] = z11 + z4; d[7*s] = z11 - z4;
}

// Encodes one 8x8 block; returns the new DC predictor.
static IRAM_ATTR int j_block(JBits* b, float* d, int c, int pred) {
  for (int i = 0; i < 8; i++) j_dct8(d + i * 8, 1);
  for (int i = 0; i < 8; i++) j_dct8(d + i, 8);
  int q[64], last = 0;
  const float* sc = j_scale[c];
  for (int k = 0; k < 64; k++) {
    int v = (int)(d[j_zz[k]] * sc[k] + 16384.5f) - 16384;   // round to nearest
    q[k] = v;
    if (v) last = k;
  }
  const JHuff* dc = j_hdc[c]; const JHuff* ac = j_hac[c];
  int diff = q[0] - pred;
  int a = diff < 0 ? -diff : diff, nb = a ? 32 - __builtin_clz(a) : 0;
  j_put(b, dc[nb].code, dc[nb].len);
  if (nb) j_put(b, (diff < 0 ? diff - 1 : diff) & ((1 << nb) - 1), nb);
  int run = 0;
  for (int k = 1; k <= last; k++) {
    int v = q[k];
    if (!v) { run++; continue; }
    while (run > 15) { j_put(b, ac[0xF0].code, ac[0xF0].len); run -= 16; }
    if (v > 1023) v = 1023;
    if (v < -1023) v = -1023;
    a = v < 0 ? -v : v; nb = 32 - __builtin_clz(a);
    const JHuff* h = &ac[(run << 4) | nb];
    j_put(b, h->code, h->len);
    j_put(b, (v < 0 ? v - 1 : v) & ((1 << nb) - 1), nb);
    run = 0;
  }
  if (last < 63) j_put(b, ac[0].code, ac[0].len);
  return q[0];
}

// Encodes MCU rows [row0,row1) (16 lines each) of a YUYV frame. Width must be a multiple of 16.
// Returns the number of bytes, or 0 if the output does not fit in cap.
static IRAM_ATTR size_t j_encode_rows(const uint8_t* yuv, int w, int h, int row0, int row1, uint8_t* out, size_t cap) {
  JBits b = {out, 0, 0};
  int py = 0, pu = 0, pv = 0;
  float blk[64], bu[64], bv[64];
  const int stride = w * 2;
  for (int r = row0; r < row1; r++) {
    const uint8_t* ln[16];
    for (int i = 0; i < 16; i++) { int y = r * 16 + i; ln[i] = yuv + (size_t)(y < h ? y : h - 1) * stride; }
    for (int x = 0; x < stride; x += 32) {
      if ((size_t)(b.p - out) + 3000 > cap) return 0;      // room for one worst-case MCU
      for (int n = 0; n < 4; n++) {
        const int xo = x + (n & 1) * 16, yo = (n >> 1) * 8;
        float* d = blk;
        for (int i = 0; i < 8; i++, d += 8) {
          const uint8_t* s = ln[yo + i] + xo;
          d[0] = (int)s[0] - 128;  d[1] = (int)s[2] - 128;  d[2] = (int)s[4] - 128;  d[3] = (int)s[6] - 128;
          d[4] = (int)s[8] - 128;  d[5] = (int)s[10] - 128; d[6] = (int)s[12] - 128; d[7] = (int)s[14] - 128;
        }
        py = j_block(&b, blk, 0, py);
      }
      for (int i = 0; i < 8; i++) {
        const uint8_t* s0 = ln[i * 2] + x; const uint8_t* s1 = ln[i * 2 + 1] + x;
        for (int k = 0; k < 8; k++) {
          bu[i * 8 + k] = ((int)s0[k * 4 + 1] + s1[k * 4 + 1] - 256) * 0.5f;
          bv[i * 8 + k] = ((int)s0[k * 4 + 3] + s1[k * 4 + 3] - 256) * 0.5f;
        }
      }
      pu = j_block(&b, bu, 1, pu);
      pv = j_block(&b, bv, 1, pv);
    }
  }
  if (b.n) j_put(&b, (1 << (8 - b.n)) - 1, 8 - b.n);       // pad the last byte with ones
  return b.p - out;
}
//==ENCODER-END==

//==MOTION-BEGIN==
// ======================= motion detection on a 40x30 brightness grid =======================
#define GW 40
#define GH 30
#define GN (GW * GH)
#define MAX_BOXES 4

static int32_t mo_bg[GN];            // background brightness x16
static int     mo_warm = 0;          // checks since start: the first ones only learn

static void motion_reset() { mo_warm = 0; }

// g: current brightness grid. Returns the number of moving areas (largest first), 0 = still.
static int motion_check(const uint8_t* g, MBox* out) {
  static uint8_t  hot[GN];
  static uint16_t hist[512], stack_[GN];
  if (mo_warm < 10) {                // exposure is still settling
    for (int i = 0; i < GN; i++) mo_bg[i] = g[i] * 16;
    mo_warm++;
    return 0;
  }
  // A lamp or auto-exposure changes the whole picture: remove the common shift (median).
  memset(hist, 0, sizeof(hist));
  for (int i = 0; i < GN; i++) hist[((g[i] * 16 - mo_bg[i]) >> 4) + 256]++;
  int med = 0;
  for (int i = 0, n = 0; i < 512; i++) { n += hist[i]; if (n >= GN / 2) { med = i - 256; break; } }

  int active = 0;
  for (int i = 0; i < GN; i++) {
    int d = ((g[i] * 16 - mo_bg[i]) >> 4) - med;
    hot[i] = (d > MOTION_THRESHOLD || d < -MOTION_THRESHOLD);
    active += hot[i];
  }
  // Light switched, or the whole scene changed: learn again instead of reporting motion.
  if (active > GN * 6 / 10 || med > 10 || med < -10) { mo_warm = 5; return 0; }
  for (int i = 0; i < GN; i++) {
    int d = g[i] * 16 - mo_bg[i];
    mo_bg[i] += hot[i] ? d / 64 : d / 8;                   // still objects fade into the background
  }
  int nb = 0;
  for (int i = 0; i < GN; i++) {
    if (hot[i] != 1) continue;
    int sp = 0, cells = 0, x0 = GW, y0 = GH, x1 = 0, y1 = 0;
    stack_[sp++] = i; hot[i] = 2;
    while (sp) {
      int c = stack_[--sp], cx = c % GW, cy = c / GW;
      cells++;
      if (cx < x0) x0 = cx;
      if (cx > x1) x1 = cx;
      if (cy < y0) y0 = cy;
      if (cy > y1) y1 = cy;
      for (int dy = -1; dy <= 1; dy++) for (int dx = -1; dx <= 1; dx++) {
        int nx = cx + dx, ny = cy + dy;
        if (nx < 0 || ny < 0 || nx >= GW || ny >= GH) continue;
        int k = ny * GW + nx;
        if (hot[k] == 1) { hot[k] = 2; stack_[sp++] = k; }
      }
    }
    if (cells < MOTION_MIN_CELLS) continue;
    MBox m = {(int16_t)x0, (int16_t)y0, (int16_t)(x1 - x0 + 1), (int16_t)(y1 - y0 + 1), cells};
    int at = nb;
    while (at > 0 && out[at - 1].cells < cells) at--;
    if (at >= MAX_BOXES) continue;
    for (int k = (nb < MAX_BOXES ? nb : MAX_BOXES - 1); k > at; k--) out[k] = out[k - 1];
    out[at] = m;
    if (nb < MAX_BOXES) nb++;
  }
  return nb;
}

// Average brightness per cell. step/off describe the pixels: YUYV = 2/0, RGB888 = 3/1 (green).
static void motion_grid(const uint8_t* img, int w, int h, int step, int off, uint8_t* g) {
  for (int gy = 0; gy < GH; gy++) {
    int y0 = gy * h / GH, y1 = (gy + 1) * h / GH, sy = (y1 - y0) / 4; if (sy < 1) sy = 1;
    for (int gx = 0; gx < GW; gx++) {
      int x0 = gx * w / GW, x1 = (gx + 1) * w / GW, sx = (x1 - x0) / 4; if (sx < 1) sx = 1;
      uint32_t sum = 0, n = 0;
      for (int y = y0; y < y1; y += sy) {
        const uint8_t* p = img + ((size_t)y * w + x0) * step + off;
        for (int x = x0; x < x1; x += sx, p += sx * step) { sum += *p; n++; }
      }
      g[gy * GW + gx] = n ? sum / n : 0;
    }
  }
}
//==MOTION-END==

// ======================= state =======================
static const SizeName SIZES[] = {
  {"QQVGA", FRAMESIZE_QQVGA, 160, 120}, {"QVGA", FRAMESIZE_QVGA, 320, 240}, {"CIF", FRAMESIZE_CIF, 400, 296},
  {"VGA", FRAMESIZE_VGA, 640, 480},     {"SVGA", FRAMESIZE_SVGA, 800, 600}, {"XGA", FRAMESIZE_XGA, 1024, 768},
  {"HD", FRAMESIZE_HD, 1280, 720},      {"SXGA", FRAMESIZE_SXGA, 1280, 1024}, {"UXGA", FRAMESIZE_UXGA, 1600, 1200}};
#define SLOTS 4

static String      g_host = "esp32cam";       // esp32cam-xxxxxx, from the chip's MAC address
static CamSettings g_set;                     // size "" = automatic
static bool        g_raw = false;             // true: camera without JPEG, encoded here
static const char* g_sensor = "none";
static int         g_w = 0, g_h = 0;
static const char* g_size = "";

static Slot              g_slot[SLOTS];
static size_t            g_slot_cap = 0;
static int               g_latest = -1;
static portMUX_TYPE      g_mux = portMUX_INITIALIZER_UNLOCKED;
static SemaphoreHandle_t g_new_frame;         // wakes the stream when a frame is ready
static volatile uint32_t g_demand_ms = 0;     // last time somebody wanted frames
static volatile bool     g_streaming = false;
static volatile bool     g_updating = false;      // a wireless update is being received: camera and stream are off
static volatile uint32_t g_restart_at = 0;    // millis() deadline, 0 = none

static uint8_t*          g_part = NULL;       // lower part of the picture, encoded on core 0
static EncJob            g_job;
static TaskHandle_t      g_enc_task = NULL;
static SemaphoreHandle_t g_enc_done;

static volatile bool     g_ai_on = true;      // motion detection on/off (/ai)
static volatile bool     g_motion = false;
static MBox              g_box[MAX_BOXES];
static int               g_boxes = 0;
static uint32_t          g_motion_events = 0, g_posts_ok = 0, g_posts_bad = 0;
static volatile uint32_t g_motion_us = 0, g_encode_us = 0, g_capture_n = 0, g_sent_n = 0;
static volatile int      g_packets = 0;       // packets in flight allowed on the current stream
static volatile uint32_t g_last_len = 0, g_dropped = 0;
static float             g_fps_cam = 0, g_fps_sent = 0, g_send_kbps = 0, g_send_wait = 0;      // over the last 10 s
static uint32_t          g_sent_bytes = 0, g_send_us = 0;       // sent to the stream, and the time spent waiting for the network
static volatile uint32_t g_send_since = 0;   // start of the sending that is going on now, 0 = none
static volatile uint32_t g_wifi_down = 0;    // connections to the router lost since the start
static volatile int      g_wifi_reason = 0;  // why the last one was lost (wifi_err_reason_t)
static volatile int      g_stream_fd = -1;   // the stream that is running, -1 = none

static void make_host() {
  char b[24]; uint64_t m = ESP.getEfuseMac();
  snprintf(b, sizeof(b), "esp32cam-%02x%02x%02x", (unsigned)((m >> 24) & 0xFF), (unsigned)((m >> 32) & 0xFF), (unsigned)((m >> 40) & 0xFF));
  g_host = b;
}

static const SizeName* find_size(const char* name) {
  for (const SizeName& s : SIZES) if (!strcasecmp(s.name, name)) return &s;
  return NULL;
}

static void load_settings() {
  Preferences p; p.begin("camset", true);
  strlcpy(g_set.size, p.getString("size", "").c_str(), sizeof(g_set.size));
  g_set.quality    = p.getInt("q", DEFAULT_QUALITY);
  g_set.fps        = p.getInt("fps", DEFAULT_FPS);
  g_set.look.brightness = p.getInt("br", 0);
  g_set.look.contrast = p.getInt("ct", 0);
  g_set.look.sharpness = p.getInt("sh", 0);
  g_set.look.hmirror = p.getInt("hm", 0);
  g_set.look.vflip = p.getInt("vf", 0);
  g_set.look.saturation = p.getInt("sa", 0);
  g_set.look.denoise = p.getInt("dn", 0);
  g_set.packets    = constrain(p.getInt("pk", DEFAULT_SEND_PACKETS), 4, 14);
  g_set.night      = constrain(p.getInt("nt", 0), 0, 2);
  g_ai_on          = p.getBool("ai", true);
  p.end();
}

static void save_settings() {
  Preferences p; p.begin("camset", false);
  p.putString("size", g_set.size);
  p.putInt("q", g_set.quality);      p.putInt("fps", g_set.fps);
  p.putInt("br", g_set.look.brightness);  p.putInt("ct", g_set.look.contrast);
  p.putInt("sa", g_set.look.saturation);  p.putInt("sh", g_set.look.sharpness);
  p.putInt("dn", g_set.look.denoise);     p.putBool("ai", g_ai_on);
  p.putInt("hm", g_set.look.hmirror);     p.putInt("vf", g_set.look.vflip);
  p.putInt("pk", g_set.packets);     p.putInt("nt", g_set.night);
  p.end();
}

// ======================= camera =======================
static SemaphoreHandle_t g_sensor_lock;       // one task at a time talks to the camera's registers
static CamNight g_night;                      // night mode active now, and the sensor gain (16 = 1x)
static CamModule g_module;                    // what the detected camera can do
static const CamBoard* g_board = NULL;        // the wiring that worked
static int  g_day_ceiling = 0;                // the driver's own gain limit, restored in the morning
static uint8_t g_picture_regs[CAM_OV2640_REGS];   // OV2640: its picture registers, read back after the last change
static int  g_light = 0, g_colour = 0;        // brightness and colourfulness of the picture

static void apply_sensor_settings() {
  sensor_t* s = esp_camera_sensor_get();
  if (!s) return;
  xSemaphoreTake(g_sensor_lock, portMAX_DELAY);
  if (!g_raw) s->set_quality(s, g_set.quality);
  cam_apply(s, g_module, g_set.look, g_night.on, &g_day_ceiling);
  if (g_module.pid == OV2640_PID) cam_ov2640_read(s, g_picture_regs);
  xSemaphoreGive(g_sensor_lock);
}

// ---- zoom (OV3660 only, experimental) ----
// The full view joins 2x2 sensor pixels into one. Zooming reads a smaller part of the sensor with every pixel, so
// it shows real extra detail. It ends where the part is as small as the picture: 2x at XGA, 3.2x at VGA.
// Not saved: a restart brings the full view back.
static volatile int      g_zoom = 100, g_zoom_x = 50, g_zoom_y = 50;   // percent; x 0 = left edge, y 0 = top edge
static volatile uint32_t g_skip_until = 0;     // pictures taken while the sensor changes over are thrown away

//==ZOOM-BEGIN==
// Largest part of the 2048x1536 sensor that has the shape of the picture (as in Espressif's driver).
static void zoom_base(int out_w, int out_h, int* w, int* h) {
  if (out_w * 9 == out_h * 16)     { *w = 1920; *h = 1080; }
  else if (out_w * 4 == out_h * 5) { *w = 1920; *h = 1536; }
  else                             { *w = 2048; *h = 1536; }
}

static int zoom_max(int out_w, int out_h) {
  int w, h;
  zoom_base(out_w, out_h, &w, &h);
  const int a = w * 100 / out_w, b = h * 100 / out_h;
  return a < b ? a : b;
}

static ZoomWindow zoom_window(int out_w, int out_h, int zoom, int x_pct, int y_pct) {
  int w, h;
  zoom_base(out_w, out_h, &w, &h);
  w = (w * 100 / zoom) & ~3;                  // even positions keep the colour pattern of the pixels intact
  h = (w * out_h / out_w) & ~1;               // same shape as the picture
  if (w < out_w) w = out_w;                   // the sensor can only scale down
  if (h < out_h) h = out_h;
  ZoomWindow z;
  z.x0 = ((2048 - w) * x_pct / 100) & ~1;
  z.y0 = ((1536 - h) * y_pct / 100) & ~1;
  z.x1 = z.x0 + w + 32 - 1;                   // the sensor needs a border of 16 and 6 pixels around the picture
  z.y1 = z.y0 + h + 12 - 1;
  z.total_x = 2300;
  z.total_y = h + 12 + 32;                    // fewer lines to read = the frame rate stays up
  z.scale = w != out_w || h != out_h;
  return z;
}
//==ZOOM-END==

static bool zoom_supported() {
  sensor_t* s = esp_camera_sensor_get();
  return s && !g_raw && s->id.PID == OV3660_PID;
}

static bool set_zoom(int zoom, int x_pct, int y_pct) {
  if (!zoom_supported()) return false;
  sensor_t* s = esp_camera_sensor_get();
  zoom  = constrain(zoom, 100, zoom_max(g_w, g_h));
  x_pct = constrain(x_pct, 0, 100);
  y_pct = constrain(y_pct, 0, 100);
  xSemaphoreTake(g_sensor_lock, portMAX_DELAY);
  g_skip_until = (millis() + 2000) | 1;
  int e;
  if (zoom == 100) e = s->set_framesize(s, s->status.framesize);
  else {
    // A mirrored picture starts at the other end of the sensor.
    const ZoomWindow z = zoom_window(g_w, g_h, zoom, g_set.look.hmirror ? 100 - x_pct : x_pct, g_set.look.vflip ? 100 - y_pct : y_pct);
    e = s->set_res_raw(s, z.x0, z.y0, z.x1, z.y1, 16, 6, z.total_x, z.total_y, g_w, g_h, z.scale, false);
  }
  if (e == 0) { g_zoom = zoom; g_zoom_x = x_pct; g_zoom_y = y_pct; }
  g_skip_until = (millis() + 250) | 1;
  xSemaphoreGive(g_sensor_lock);
  motion_reset();                             // the scene looks different now: learn it again
  Serial.printf("zoom %d.%02dx at %d%%,%d%%: %s\n", zoom / 100, zoom % 100, x_pct, y_pct, e == 0 ? "ok" : "the camera refused it");
  return e == 0;
}

// Called a few times per second with the brightness of the picture. The rules are in camera_module.h.
static void night_check(int light) {
  static uint32_t last = 0;
  sensor_t* s = esp_camera_sensor_get();
  if (!s || millis() - last < 1000) return;
  last = millis();
  g_light = light;
  int gain = 0;
  if (g_module.gain) {
    xSemaphoreTake(g_sensor_lock, portMAX_DELAY);
    gain = s->get_reg(s, 0x350A, 0xFFFF) & 0x3FF;
    xSemaphoreGive(g_sensor_lock);
  }
  if (!cam_night_step(&g_night, g_module, g_set.night, gain, g_day_ceiling, light, millis())) return;
  Serial.printf("night mode %s\n", g_night.on ? "on" : "off");
  apply_sensor_settings();
  motion_reset();                    // the change of picture is not motion
}

static esp_err_t camera_start(bool raw, uint32_t xclk_hz, const SizeName* size) {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer   = LEDC_TIMER_0;
  cam_set_pins(&c, *g_board);
  c.xclk_freq_hz = xclk_hz;
  c.pixel_format = raw ? PIXFORMAT_YUV422 : PIXFORMAT_JPEG;
  c.frame_size   = size->fs;
  c.jpeg_quality = g_set.quality;
  c.fb_count     = 2;
  c.fb_location  = CAMERA_FB_IN_PSRAM;
  c.grab_mode    = CAMERA_GRAB_LATEST;
  return esp_camera_init(&c);
}

static bool camera_try(bool raw, uint32_t xclk_hz, const SizeName* size, esp_err_t* err) {
  Serial.printf("camera try: %s %s, clock %u MHz\n", raw ? "raw" : "JPEG", size->name, (unsigned)(xclk_hz / 1000000));
  esp_camera_deinit();
  delay(100);
  *err = camera_start(raw, xclk_hz, size);
  if (*err != ESP_OK) { Serial.printf("  not started (0x%x)\n", (unsigned)*err); return false; }
  sensor_t* s = esp_camera_sensor_get();
  camera_sensor_info_t* info = s ? esp_camera_sensor_get_info(&s->id) : NULL;
  g_sensor = info ? info->name : "unknown";
  if (s) g_module = cam_module(s->id.PID);
  Serial.printf("  camera module: %s (ID 0x%04X)\n", g_sensor, s ? s->id.PID : 0);
  for (int i = 0; i < 2; i++) {      // prove that it really delivers pictures
    camera_fb_t* fb = esp_camera_fb_get();
    if (!fb) { Serial.println("  no picture"); continue; }
    g_w = fb->width; g_h = fb->height;
    bool ok = !raw || fb->len == (size_t)g_w * g_h * 2;
    Serial.printf("  test picture: %ux%u, %u bytes%s\n", (unsigned)fb->width, (unsigned)fb->height, (unsigned)fb->len, ok ? "" : " (incomplete)");
    esp_camera_fb_return(fb);
    if (ok) { g_raw = raw; g_size = size->name; return true; }
  }
  return false;
}

static bool init_camera_on_board() {
  const SizeName* want = find_size(g_set.size);      // NULL = automatic
  const SizeName* sz = want ? want : find_size(JPEG_CAM_SIZE);
  esp_err_t err = ESP_OK;
  // Cameras with JPEG. 0x106 = no JPEG in this module, or no known module at all.
  if (camera_try(false, 20000000, sz, &err)) return true;
  if (err != ESP_ERR_NOT_SUPPORTED) {
    if (camera_try(false, 10000000, sz, &err)) return true;
    if (camera_try(false, 20000000, find_size("VGA"), &err)) return true;
    if (camera_try(false, 10000000, find_size("VGA"), &err)) return true;
  }
  // Cameras without JPEG. More than SVGA does not fit in memory as raw pictures.
  sz = want ? want : find_size(RAW_CAM_SIZE);
  if (sz->w > 800) sz = find_size("SVGA");
  if (camera_try(true, 20000000, sz, &err)) return true;
  if (err == ESP_ERR_NOT_SUPPORTED) return false;    // no camera answers
  if (camera_try(true, 10000000, sz, &err)) return true;
  if (camera_try(true, 20000000, find_size("QVGA"), &err)) return true;
  return camera_try(true, 10000000, find_size("QVGA"), &err);
}

// Tries the wiring of every known board. The one that worked last time comes first.
static bool init_camera() {
  int n;
  const CamBoard* boards = cam_boards(&n);
  Preferences p; p.begin("board", false);
  const String saved = p.getString("name", "");
  bool known = false;
  for (int i = 0; i < n; i++) known |= saved == boards[i].name;
  bool ok = false;
  for (int pass = 0; pass < 2 && !ok; pass++)
    for (int i = 0; i < n && !ok; i++) {
      if ((saved == boards[i].name) != (pass == 0)) continue;
      // A known board with a loose camera: don't drive the pins of other boards.
      if (pass == 1 && known) break;
      Serial.printf("board try: %s\n", boards[i].name);
      g_board = &boards[i];
      ok = init_camera_on_board();
    }
  if (ok && saved != g_board->name) p.putString("name", g_board->name);
  p.end();
  if (!ok) g_board = &boards[0];
  if (g_board->pwdn == 32) { pinMode(FLASH_LED_GPIO, OUTPUT); digitalWrite(FLASH_LED_GPIO, LOW); }   // another board's wiring uses this pin
  return ok;
}

// ======================= frame buffers shared by stream, snapshot and motion =======================
static int slot_begin_write() {
  int k = -1;
  portENTER_CRITICAL(&g_mux);
  for (int i = 0; i < SLOTS; i++) if (i != g_latest && !g_slot[i].refs && !g_slot[i].writing) { k = i; g_slot[i].writing = true; break; }
  portEXIT_CRITICAL(&g_mux);
  return k;
}
static void slot_end_write(int k, size_t len) {      // len 0 = discard
  static uint32_t seq = 0;
  portENTER_CRITICAL(&g_mux);
  g_slot[k].writing = false;
  if (len) { g_slot[k].len = len; g_slot[k].seq = ++seq; g_latest = k; }
  portEXIT_CRITICAL(&g_mux);
  if (len) { g_last_len = len; xSemaphoreGive(g_new_frame); }
}
static int slot_take(uint32_t after_seq) {           // newest frame if newer than after_seq, else -1
  int k = -1;
  portENTER_CRITICAL(&g_mux);
  if (g_latest >= 0 && (int32_t)(g_slot[g_latest].seq - after_seq) > 0) { k = g_latest; g_slot[k].refs++; }
  portEXIT_CRITICAL(&g_mux);
  return k;
}
static void slot_release(int k) {
  portENTER_CRITICAL(&g_mux);
  g_slot[k].refs--;
  portEXIT_CRITICAL(&g_mux);
}

// ======================= two-core JPEG =======================
static void run_job(EncJob* j) {
  int64_t t = esp_timer_get_time();
  j->len = j_encode_rows(j->yuv, j->w, j->h, j->row0, j->row1, j->out, j->cap);
  j->us = esp_timer_get_time() - t;
}

static void encoder_task(void*) {                    // core 0: lower part of the picture
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    run_job(&g_job);
    xSemaphoreGive(g_enc_done);
  }
}

static size_t encode_frame(const uint8_t* yuv, uint8_t* out, size_t cap) {
  static int upper = 0, cur_pct = 0, penalty = 0, calm = 0;
  const int rows = (g_h + 15) / 16, per_row = g_w / 16;
  if (!upper) upper = (rows + 1) / 2;
  int pct = 100 - (g_set.quality * 12) / 10 - penalty;
  if (pct < 20) pct = 20;
  if (pct != cur_pct) { j_set_quality(pct); cur_pct = pct; }

  int64_t t0 = esp_timer_get_time();
  size_t n = j_header(out, g_w, g_h, upper * per_row);
  g_job = {yuv, g_w, g_h, upper, rows, g_part, cap / 2, 0, 0};
  xTaskNotifyGive(g_enc_task);
  EncJob top = {yuv, g_w, g_h, 0, upper, out + n, cap - n - 4, 0, 0};
  run_job(&top);
  xSemaphoreTake(g_enc_done, portMAX_DELAY);
  if (!top.len || !g_job.len || n + top.len + g_job.len + 4 > cap) {   // too detailed (noise at night): compress more
    if (penalty < 60) penalty += 8;
    calm = 0;
    return 0;
  }
  uint8_t* p = out + n + top.len;
  *p++ = 0xFF; *p++ = 0xD0;                          // restart marker between the two parts
  memcpy(p, g_part, g_job.len); p += g_job.len;
  *p++ = 0xFF; *p++ = 0xD9;
  size_t total = p - out;
  if (penalty && total < cap / 2) { if (++calm > 50) { penalty -= 4; if (penalty < 0) penalty = 0; calm = 0; } }

  // Core 0 also runs Wi-Fi and the camera, so give it fewer rows when it is the slower one.
  // JPEG needs the first part to be at least as large as the second.
  if (top.us > g_job.us + g_job.us / 6 && upper > (rows + 1) / 2) upper--;
  else if (g_job.us > top.us + top.us / 6 && upper < rows - 2) upper++;
  g_encode_us = esp_timer_get_time() - t0;
  return total;
}

// ======================= pause for a wireless update =======================
static volatile int g_parked = 0;                    // tasks that have stopped
static portMUX_TYPE g_park_mux = portMUX_INITIALIZER_UNLOCKED;

static void park_for_update() {                      // the tasks call this between two pictures
  if (!g_updating) return;
  portENTER_CRITICAL(&g_park_mux); g_parked = g_parked + 1; portEXIT_CRITICAL(&g_park_mux);
  vTaskSuspend(NULL);                                // for good: the board restarts after an update
}

// Writing the flash stops both cores for moments, so the camera must be off by then.
static void stop_for_update() {
  const int tasks = g_raw ? 2 : 3;                   // camera and report, plus motion with JPEG cameras
  g_updating = true;
  for (int i = 0; i < 800 && (g_streaming || g_parked < tasks); i++) vTaskDelay(pdMS_TO_TICKS(10));
  if (g_parked >= tasks) esp_camera_deinit();
  Serial.printf("camera stopped for the update, free memory %u\n", (unsigned)ESP.getFreeHeap());
}

static bool camera_works() { return g_capture_n >= 20; }

// ======================= motion result + report to the Pi =======================
static void motion_feed(const uint8_t* grid) {
  static int streak = 0; static uint32_t last_ms = 0;
  MBox b[MAX_BOXES];
  int n = motion_check(grid, b);
  uint32_t now = millis();
  streak = n ? streak + 1 : 0;
  if (streak >= 2) {                                 // two checks in a row, so one noisy frame is ignored
    portENTER_CRITICAL(&g_mux);
    memcpy(g_box, b, sizeof(b)); g_boxes = n;
    portEXIT_CRITICAL(&g_mux);
    last_ms = now;
    if (!g_motion) { g_motion = true; g_motion_events++; Serial.println("motion: start"); }
  } else if (g_motion && now - last_ms > MOTION_HOLD_MS) {
    g_motion = false;
    portENTER_CRITICAL(&g_mux); g_boxes = 0; portEXIT_CRITICAL(&g_mux);
    Serial.println("motion: end");
  }
}

static bool post_motion(bool moving) {
  char ip[16]; int port;
  if (!pr_get(ip, sizeof(ip), &port) || WiFi.status() != WL_CONNECTED) return false;
  MBox b[MAX_BOXES]; int n = 0;
  if (moving) {
    portENTER_CRITICAL(&g_mux); memcpy(b, g_box, sizeof(b)); n = g_boxes; portEXIT_CRITICAL(&g_mux);
  }
  String j; j.reserve(500);
  j = "{\"camera\":\"" + g_host + "\",\"engine\":\"esp32\",\"iw\":" + String(g_w) + ",\"ih\":" + String(g_h) +
      ",\"inference_ms\":" + String(g_motion_us / 1000.0f, 1) + ",\"detections\":[";
  for (int i = 0; i < n; i++) {
    char s[120];
    float conf = 0.6f + b[i].cells / 200.0f; if (conf > 0.99f) conf = 0.99f;
    snprintf(s, sizeof(s), "%s{\"label\":\"motion\",\"conf\":%.2f,\"x\":%d,\"y\":%d,\"w\":%d,\"h\":%d}", i ? "," : "", conf,
             b[i].x * g_w / GW, b[i].y * g_h / GH, b[i].w * g_w / GW, b[i].h * g_h / GH);
    j += s;
  }
  j += "]}";
  const char* answer;
  return ci_post(ip, port, "/api/v1/detections", j.c_str(), 1500, &answer) == 200;
}

static void report_task(void*) {                     // tells the Pi: once a second while moving, once at the end. Also the check-ins
  bool told = false; uint32_t next = 0;
  for (;;) {
    park_for_update();
    vTaskDelay(pdMS_TO_TICKS(100));
    ci_poll();
    bool m = g_motion && g_ai_on;
    if ((!m && !told) || (int32_t)(millis() - next) < 0) continue;
    if (post_motion(m)) { g_posts_ok++; told = m; next = millis() + 1000; }
    else { g_posts_bad++; if (!m) told = false; next = millis() + 15000; }   // Pi away or older software: retry slowly
  }
}

// JPEG cameras: decode the newest picture at 1/8 size and look for motion there. Low priority on core 0.
static void motion_jpeg_task(void*) {
  static uint8_t work[4096];
  const size_t cap = (size_t)(g_w / 8 + 8) * (g_h / 8 + 8) * 3;
  uint8_t* rgb = (uint8_t*)heap_caps_malloc(cap, MALLOC_CAP_SPIRAM);
  static uint8_t grid[GN];
  uint32_t seq = 0;
  for (;;) {
    park_for_update();
    vTaskDelay(pdMS_TO_TICKS(1000 / MOTION_CHECKS_PER_S));
    if (!rgb) continue;
    if (!g_ai_on) vTaskDelay(pdMS_TO_TICKS(1000));   // still watch the light for night mode
    int k = slot_take(seq);
    if (k < 0) continue;
    seq = g_slot[k].seq;
    int64_t t = esp_timer_get_time();
    esp_jpeg_image_cfg_t cfg = {};
    cfg.indata = g_slot[k].buf; cfg.indata_size = g_slot[k].len;
    cfg.outbuf = rgb; cfg.outbuf_size = cap;
    cfg.out_format = JPEG_IMAGE_FORMAT_RGB888; cfg.out_scale = JPEG_IMAGE_SCALE_1_8;
    cfg.advanced.working_buffer = work; cfg.advanced.working_buffer_size = sizeof(work);
    esp_jpeg_image_output_t o = {};
    bool ok = esp_jpeg_decode(&cfg, &o) == ESP_OK;
    slot_release(k);
    if (!ok || o.width < GW || o.height < GH) continue;
    motion_grid(rgb, o.width, o.height, 3, 1, grid);
    if (g_ai_on) motion_feed(grid);
    g_motion_us = esp_timer_get_time() - t;
    uint32_t light = 0, colour = 0, px = 0;
    for (int i = 0; i < GN; i++) light += grid[i];
    for (size_t i = 0; i < (size_t)o.width * o.height * 3; i += 24, px++) colour += abs(rgb[i] - rgb[i + 1]) + abs(rgb[i + 2] - rgb[i + 1]);
    g_colour = colour / px;
    night_check(light / GN);
  }
}

// ======================= camera loop (core 1) =======================
static void camera_task(void*) {
  static uint8_t grid[GN];
  int fails = 0; uint32_t last = millis(), next_motion = 0;
  for (;;) {
    park_for_update();
    // Nobody watching: 2 pictures a second are enough for motion and snapshots, and the board stays cool.
    const bool busy = g_streaming || millis() - g_demand_ms < 3000;
    const uint32_t every = busy ? 1000 / g_set.fps : 500, since = millis() - last;
    if (since < every) { vTaskDelay(pdMS_TO_TICKS(every - since > 20 ? 20 : every - since)); continue; }
    last = since > 2 * every ? millis() : last + every;

    camera_fb_t* fb = esp_camera_fb_get();
    if (!fb) {
      Serial.printf("camera: no picture (%d)\n", ++fails);
      if (fails == 2 && g_zoom != 100) set_zoom(100, 50, 50);
      if (fails >= 5) { Serial.println("camera: giving up, restarting the board"); delay(200); rl_restart("no pictures"); }
      continue;
    }
    fails = 0;
    if (g_skip_until) {
      if ((int32_t)(millis() - g_skip_until) < 0) { esp_camera_fb_return(fb); continue; }
      g_skip_until = 0;
    }
    if (g_raw && fb->len != (size_t)g_w * g_h * 2) { g_dropped = g_dropped + 1; esp_camera_fb_return(fb); continue; }

    if (g_raw && g_ai_on && (int32_t)(millis() - next_motion) >= 0) {
      next_motion = millis() + 1000 / MOTION_CHECKS_PER_S;
      int64_t t = esp_timer_get_time();
      motion_grid(fb->buf, g_w, g_h, 2, 0, grid);
      motion_feed(grid);
      g_motion_us = esp_timer_get_time() - t;
    }
    int k = slot_begin_write();
    if (k >= 0) {
      size_t len = 0;
      if (g_raw) len = encode_frame(fb->buf, g_slot[k].buf, g_slot_cap);
      else if (fb->len <= g_slot_cap) { memcpy(g_slot[k].buf, fb->buf, fb->len); len = fb->len; }
      slot_end_write(k, len);
      if (len) g_capture_n = g_capture_n + 1; else g_dropped = g_dropped + 1;
    } else g_dropped = g_dropped + 1;
    esp_camera_fb_return(fb);
    if (k < 0) vTaskDelay(1);
  }
}

static bool start_pipeline() {
  g_new_frame = xSemaphoreCreateBinary();
  g_enc_done  = xSemaphoreCreateBinary();
  g_slot_cap  = g_raw ? (size_t)g_w * g_h / 2 : (size_t)g_w * g_h / 5 + 1024;   // JPEG: the driver's own limit
  if (g_slot_cap < 24000) g_slot_cap = 24000;
  for (Slot& s : g_slot) {
    s = {};
    s.buf = (uint8_t*)heap_caps_malloc(SLOT_HEADROOM + g_slot_cap, MALLOC_CAP_SPIRAM);
    if (s.buf) s.buf += SLOT_HEADROOM;
    else { Serial.println("not enough PSRAM for the picture buffers"); return false; }
  }
  if (g_raw) {
    g_part = (uint8_t*)heap_caps_malloc(g_slot_cap / 2, MALLOC_CAP_SPIRAM);
    if (!g_part) { Serial.println("not enough PSRAM for the encoder"); return false; }
    if (xTaskCreatePinnedToCore(encoder_task, "enc0", 6144, NULL, 4, &g_enc_task, 0) != pdPASS) return false;
  } else if (xTaskCreatePinnedToCore(motion_jpeg_task, "motion", 6144, NULL, 1, NULL, 0) != pdPASS) return false;
  if (xTaskCreatePinnedToCore(camera_task, "camera", 6144, NULL, 4, NULL, 1) != pdPASS) return false;
  return xTaskCreatePinnedToCore(report_task, "report", 4608, NULL, 1, NULL, 0) == pdPASS;
}

// ======================= HTTP helpers =======================
static esp_err_t send_to_pi_page(httpd_req_t* req) {
  char ip[16], url[64]; int port;
  pr_get(ip, sizeof(ip), &port);
  snprintf(url, sizeof(url), "http://%s:%d/", ip, port);
  httpd_resp_set_status(req, "302 Found");
  httpd_resp_set_hdr(req, "Location", url);
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, "The live view is hosted by the Pi", HTTPD_RESP_USE_STRLEN);
}

static esp_err_t send_json(httpd_req_t* req, const String& j) {
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, j.c_str(), HTTPD_RESP_USE_STRLEN);
}

static esp_err_t send_forbidden(httpd_req_t* req) {
  httpd_resp_set_status(req, "403 Forbidden");
  return httpd_resp_send(req, "only the paired Pi may change this", HTTPD_RESP_USE_STRLEN);
}

// ======================= camera stream (port 81) =======================
// Lets this connection keep more than the core's 4 packets in flight. `now` is the current allowance in packets.
static int set_send_packets(int fd, int now, int want) {
  if (want > now && heap_caps_get_free_size(MALLOC_CAP_INTERNAL) < 45000) return now;     // keep memory for Wi-Fi
  LOCK_TCPIP_CORE();
  struct lwip_sock* sk = lwip_socket_dbg_get_socket(fd);
  struct tcp_pcb* pcb = (sk && sk->conn && NETCONNTYPE_GROUP(netconn_type(sk->conn)) == NETCONN_TCP) ? sk->conn->pcb.tcp : NULL;
  int diff = (want - now) * TCP_MSS;
  if (pcb && (diff > 0 || pcb->snd_buf > -diff)) { pcb->snd_buf += diff; now = want; }
  UNLOCK_TCPIP_CORE();
  return now;
}

static uint32_t send_us() {                            // g_send_us including the sending that is going on now
  const uint32_t since = g_send_since;
  return g_send_us + (since ? (uint32_t)esp_timer_get_time() - since : 0);
}

static bool send_all(int fd, const uint8_t* p, size_t n) {
  g_send_since = (uint32_t)esp_timer_get_time() | 1;
  while (n) {
    int k = send(fd, p, n, 0);                       // waits at most 5 s (set by the HTTP server)
    if (k <= 0) break;
    p += k; n -= k;
    g_sent_bytes += k;
  }
  g_send_us = send_us();
  g_send_since = 0;
  return !n;
}

// Before the camera leaves a network. Otherwise both sides would wait for the old connection before a new one can begin.
static void end_stream() {
  const int fd = g_stream_fd;
  if (fd >= 0) shutdown(fd, SHUT_RDWR);
}

static esp_err_t stream_handler(httpd_req_t* req) {
  if (!from_pi(req)) return send_to_pi_page(req);
  char who[16] = "";
  pr_peer(req, who, sizeof(who));
  if (g_streaming || g_updating) {  // only one consumer allowed
    httpd_resp_set_status(req, "503 Service Unavailable");
    return httpd_resp_send(req, "busy: one client only", HTTPD_RESP_USE_STRLEN);
  }
  // Written straight to the socket, one block per picture: the server's chunked sending makes many small packets.
  static const char HEAD[] = "HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace;boundary=frame\r\n"
                             "Cache-Control: no-store\r\nConnection: close\r\n\r\n";
  const int fd = httpd_req_to_sockfd(req);
  int packets = TCP_SND_BUF / TCP_MSS;
  bool ok = send_all(fd, (const uint8_t*)HEAD, sizeof(HEAD) - 1);
  g_streaming = true;
  g_stream_fd = fd;
  Serial.println("stream: client connected");

  uint32_t seq = 0; int empty = 0;
  while (ok && !g_updating) {
    if (packets != g_set.packets) packets = set_send_packets(fd, packets, g_set.packets);
    g_packets = packets;
    int k = slot_take(seq);
    if (k < 0) {
      if (xSemaphoreTake(g_new_frame, pdMS_TO_TICKS(1000)) != pdTRUE && ++empty >= 10) {
        Serial.println("stream: no pictures for 10 s, closing"); ok = false;
      }
      continue;
    }
    empty = 0;
    seq = g_slot[k].seq;
    char part[SLOT_HEADROOM];
    const size_t hl = snprintf(part, sizeof(part), "\r\n--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n", (unsigned)g_slot[k].len);
    uint8_t* p = g_slot[k].buf - hl;                 // the header goes directly in front of the picture
    memcpy(p, part, hl);
    const size_t n = hl + g_slot[k].len, tail = n % TCP_MSS;
    // Full packets for the body, then push out the rest at once.
    int nodelay = 0;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));
    ok = send_all(fd, p, n - tail);
    nodelay = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));
    if (ok && tail) ok = send_all(fd, p + n - tail, tail);
    slot_release(k);
    if (ok) { g_sent_n = g_sent_n + 1; if (pr_heard(who)) ci_sent(); }
  }
  g_stream_fd = -1;
  g_streaming = false;
  Serial.println("stream: ended");
  return ESP_FAIL;                                   // tells the server to close this connection
}

static esp_err_t snap_handler(httpd_req_t* req) {
  uint32_t t0 = millis();
  g_demand_ms = t0;
  portENTER_CRITICAL(&g_mux);
  uint32_t seq = g_latest >= 0 ? g_slot[g_latest].seq : 0;
  portEXIT_CRITICAL(&g_mux);
  int k;
  while ((k = slot_take(seq)) < 0 && millis() - t0 < 5000) vTaskDelay(pdMS_TO_TICKS(10));
  if (k < 0) { httpd_resp_set_status(req, "503 Service Unavailable"); return httpd_resp_send(req, "no frame", HTTPD_RESP_USE_STRLEN); }
  httpd_resp_set_type(req, "image/jpeg");
  esp_err_t r = httpd_resp_send(req, (const char*)g_slot[k].buf, g_slot[k].len);
  slot_release(k);
  return r;
}

static esp_err_t index_handler(httpd_req_t* req) {
  httpd_resp_set_type(req, "text/plain");
  return httpd_resp_send(req, "ESP32-CAM. Stream: /stream on this port. Single client only (the Pi).\n", HTTPD_RESP_USE_STRLEN);
}

static void start_stream_server() {
  httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
  cfg.server_port = 81;
  cfg.ctrl_port = 32769;
  cfg.stack_size = 6144;
  cfg.max_open_sockets = 4;
  cfg.lru_purge_enable = true;
  cfg.core_id = 0;
  httpd_uri_t stream_uri = {"/stream", HTTP_GET, stream_handler, NULL};
  httpd_uri_t snap_uri   = {"/snap",   HTTP_GET, snap_handler,   NULL};
  httpd_uri_t index_uri  = {"/",       HTTP_GET, index_handler,  NULL};
  httpd_handle_t h = NULL;
  if (httpd_start(&h, &cfg) != ESP_OK) { Serial.println("httpd_start (stream) failed"); rl_restart("stream server failed"); }
  httpd_register_uri_handler(h, &stream_uri);
  httpd_register_uri_handler(h, &snap_uri);
  httpd_register_uri_handler(h, &index_uri);
}

// ======================= control server (port 80, normal mode) =======================
static esp_err_t landing_handler(httpd_req_t* req) {
  if (pr_paired()) return send_to_pi_page(req);
  httpd_resp_set_type(req, "text/plain");
  return httpd_resp_send(req, "ESP32-CAM is online but not paired with the Pi yet. The Pi pairs automatically when it connects.\n", HTTPD_RESP_USE_STRLEN);
}

// The Pi reads only the first 400 bytes of /info, so keep it short. Details are in /status.
static esp_err_t info_handler(httpd_req_t* req) {
  return send_json(req, "{\"type\":\"esp32cam\",\"id\":\"" + g_host + "\",\"ip\":\"" + WiFi.localIP().toString() +
                        "\",\"stream_port\":81,\"board\":\"" + g_board->name + "\",\"sensor\":\"" + g_sensor + "\",\"fw\":\"" FW_VERSION "\",\"pair\":\"" + pr_info(req) + "\"}");
}

static String status_json() {
  String regs;
  if (g_module.pid == OV2640_PID) {
    char hex[4];
    regs = ",\"picture_regs\":\"";
    for (uint8_t r : g_picture_regs) { snprintf(hex, sizeof(hex), "%02x", r); regs += hex; }
    regs += "\"";
  }
  String j; j.reserve(1500);
  j = "{\"id\":\"" + g_host + "\",\"fw\":\"" FW_VERSION "\",\"board\":\"" + g_board->name + "\",\"chip\":\"" + ESP.getChipModel() + "\",\"sensor\":\"" + g_sensor + "\",\"camera_makes_jpeg\":" + (g_raw ? "false" : "true") +
      ",\"width\":" + g_w + ",\"height\":" + g_h + ",\"fps_camera\":" + String(g_fps_cam, 1) + ",\"fps_sent\":" + String(g_fps_sent, 1) +
      ",\"jpeg_kb\":" + String(g_last_len / 1024.0f, 1) + ",\"encode_ms\":" + String(g_encode_us / 1000.0f, 1) +
      ",\"zoom\":" + g_zoom + ",\"send_packets\":" + g_packets + ",\"night\":" + (g_night.on ? "true" : "false") + ",\"gain\":" + g_night.gain + ",\"gain_limit\":" + g_day_ceiling +
      ",\"light\":" + g_light + ",\"colour\":" + g_colour + ",\"dropped\":" + g_dropped + ",\"motion_enabled\":" + (g_ai_on ? "true" : "false") + ",\"motion\":" + (g_motion ? "true" : "false") +
      ",\"motion_events\":" + g_motion_events + ",\"motion_ms\":" + String(g_motion_us / 1000.0f, 1) +
      ",\"reports_ok\":" + g_posts_ok + ",\"reports_failed\":" + g_posts_bad +
      ",\"checkins\":" + ci.ok + ",\"checkins_failed\":" + ci.failed + ",\"did\":" + ci_kept.did +
      ",\"wifi\":\"" + ci_wifi_mode() + "\",\"channel\":" + WiFi.channel() + ",\"wifi_down\":" + g_wifi_down + ",\"wifi_reason\":" + g_wifi_reason +
      ",\"send_kBps\":" + String(g_send_kbps, 0) + ",\"send_wait\":" + String(g_send_wait, 0) +
      ",\"rssi\":" + WiFi.RSSI() + ",\"free_heap\":" + ESP.getFreeHeap() + ",\"min_heap\":" + ESP.getMinFreeHeap() +
      ",\"free_psram\":" + ESP.getFreePsram() + ",\"uptime_s\":" + (millis() / 1000) + ",\"reset_reason\":" + (int)esp_reset_reason() +
      ",\"restart_why\":\"" + rl_why + "\",\"starts\":" + rl_starts + ",\"last_starts\":\"" + rl_last + "\"" + regs + "}";
  return j;
}

static esp_err_t status_handler(httpd_req_t* req) { return send_json(req, status_json()); }

// Pi contract: GET /ai -> state, GET /ai?state=1|0 -> switch motion detection.
static esp_err_t ai_handler(httpd_req_t* req) {
  char q[32], v[8];
  if (httpd_req_get_url_query_str(req, q, sizeof(q)) == ESP_OK && httpd_query_key_value(q, "state", v, sizeof(v)) == ESP_OK) {
    if (!from_pi(req)) return send_forbidden(req);
    bool on = atoi(v) != 0;
    if (on != g_ai_on) { g_ai_on = on; if (!on) g_motion = false; motion_reset(); save_settings(); }
  }
  return send_json(req, String("{\"ai_enabled\":") + (g_ai_on ? "true" : "false") + ",\"model\":\"motion\"}");
}

static bool query_int(const char* q, const char* key, int lo, int hi, int* val) {
  char v[12];
  if (httpd_query_key_value(q, key, v, sizeof(v)) != ESP_OK || !v[0]) return false;
  int n = constrain(atoi(v), lo, hi);
  if (n == *val) return false;
  *val = n;
  return true;
}

// Pi contract: GET /settings -> current values, GET /settings?framesize=VGA&quality=12&... -> change them.
static esp_err_t settings_handler(httpd_req_t* req) {
  char q[256], v[12];
  bool restart = false;
  if (httpd_req_get_url_query_str(req, q, sizeof(q)) == ESP_OK && q[0]) {
    if (!from_pi(req)) return send_forbidden(req);
    bool changed = false;
    if (httpd_query_key_value(q, "framesize", v, sizeof(v)) == ESP_OK && v[0]) {
      const SizeName* s = find_size(v);
      if (!s || (g_raw && s->w > 800)) {
        httpd_resp_set_status(req, "400 Bad Request");
        return send_json(req, String("{\"ok\":false,\"error\":\"") + (s ? "this camera has no JPEG: SVGA is the largest size" : "unknown framesize") + "\"}");
      }
      if (strcmp(s->name, g_size)) { strlcpy(g_set.size, s->name, sizeof(g_set.size)); changed = restart = true; }
    }
    changed |= query_int(q, "quality", 10, 63, &g_set.quality);
    changed |= query_int(q, "fps", 1, 30, &g_set.fps);
    changed |= query_int(q, "packets", 4, 14, &g_set.packets);
    if (g_module.look) {
      changed |= query_int(q, "night", 0, 2, &g_set.night);        // 0 automatic, 1 on, 2 off
      changed |= query_int(q, "brightness", -2, 2, &g_set.look.brightness);
      changed |= query_int(q, "contrast", -2, 2, &g_set.look.contrast);
      changed |= query_int(q, "saturation", -2, 2, &g_set.look.saturation);
    }
    if (g_module.detail) {
      changed |= query_int(q, "sharpness", -2, 2, &g_set.look.sharpness);
      changed |= query_int(q, "denoise", 0, 2, &g_set.look.denoise);
    }
    changed |= query_int(q, "hmirror", 0, 1, &g_set.look.hmirror);
    changed |= query_int(q, "vflip", 0, 1, &g_set.look.vflip);
    const bool flipped = changed && (httpd_query_key_value(q, "hmirror", v, sizeof(v)) == ESP_OK || httpd_query_key_value(q, "vflip", v, sizeof(v)) == ESP_OK);
    if (changed) { save_settings(); apply_sensor_settings(); }
    int zoom = g_zoom, zx = g_zoom_x, zy = g_zoom_y;               // not saved, see set_zoom()
    bool move = query_int(q, "zoom", 100, 640, &zoom);
    move |= query_int(q, "zoom_x", 0, 100, &zx);
    move |= query_int(q, "zoom_y", 0, 100, &zy);
    if ((move || (flipped && zoom != 100)) && !set_zoom(zoom, zx, zy)) {
      httpd_resp_set_status(req, "400 Bad Request");
      return send_json(req, "{\"ok\":false,\"error\":\"zoom needs an OV3660 camera\"}");
    }
    // The picture buffers are sized at start-up, so a new resolution needs a restart (about 10 s).
    if (restart) g_restart_at = (millis() + 1000) | 1;
  }
  String j = String("{\"ok\":true,\"board\":\"") + g_board->name + "\",\"sensor\":\"" + g_sensor + "\",\"framesize\":\"" + (restart ? g_set.size : g_size) +
             "\",\"quality\":" + g_set.quality + ",\"fps\":" + g_set.fps + ",\"packets\":" + g_set.packets +
             ",\"hmirror\":" + g_set.look.hmirror + ",\"vflip\":" + g_set.look.vflip;
  // Only what this module can do: the Pi does the rest itself.
  if (g_module.look) j += String(",\"night\":") + g_set.night + ",\"night_on\":" + (g_night.on ? "true" : "false") + ",\"brightness\":" + g_set.look.brightness +
                          ",\"contrast\":" + g_set.look.contrast + ",\"saturation\":" + g_set.look.saturation;
  if (g_module.detail) j += String(",\"sharpness\":") + g_set.look.sharpness + ",\"denoise\":" + g_set.look.denoise;
  j += String(",\"zoom\":") + g_zoom + ",\"zoom_x\":" + g_zoom_x + ",\"zoom_y\":" + g_zoom_y +
       ",\"zoom_max\":" + (zoom_supported() ? zoom_max(g_w, g_h) : 100) + ",\"restarting\":" + (restart ? "true" : "false") + "}";
  return send_json(req, j);
}

static void start_control_server() {
  httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
  cfg.server_port = 80;
  cfg.ctrl_port = 32770;
  cfg.stack_size = 6144;
  cfg.max_open_sockets = 3;
  cfg.max_uri_handlers = 16;
  cfg.lru_purge_enable = true;
  cfg.uri_match_fn = httpd_uri_match_wildcard;
  static const httpd_uri_t uris[] = {
    {"/info",     HTTP_GET, info_handler,     NULL},
    {"/snap",     HTTP_GET, snap_handler,     NULL},
    {"/status",   HTTP_GET, status_handler,   NULL},
    {"/settings", HTTP_GET, settings_handler, NULL},
    {"/ai",       HTTP_GET, ai_handler,       NULL},
    {"/*",        HTTP_GET, landing_handler,  NULL}};     // must be last
  httpd_handle_t h = NULL;
  if (httpd_start(&h, &cfg) != ESP_OK) { Serial.println("httpd_start (control) failed"); rl_restart("web server failed"); }
  wu_register(h);                                       // before the "/*" entry
  pr_register(h);
  wn_register(h, from_pi);
  for (const httpd_uri_t& u : uris) httpd_register_uri_handler(h, &u);
}

// ======================= camera diagnostic =======================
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
  pinMode(g_board->pwdn, OUTPUT);
  digitalWrite(g_board->pwdn, LOW);                        // power the camera up
  ledcAttach(g_board->xclk, 20000000, 1);                  // 20 MHz clock on XCLK
  ledcWrite(g_board->xclk, 1);
  delay(100);
  Wire.begin(g_board->sda, g_board->scl, 100000);
  int found = 0;
  for (uint8_t a = 1; a < 127; a++) {
    Wire.beginTransmission(a);
    if (Wire.endTransmission() == 0) {
      found++;
      Serial.printf("SCCB device answers at address 0x%02X\n", a);
      Wire.beginTransmission(a); Wire.write(0xFF); Wire.write(0x01); Wire.endTransmission();  // OV2640 sensor bank
      Serial.printf("  8-bit ID regs 0x0A/0x0B   : %02X %02X   (OV2640 = 26 42)\n", sccb_read8(a, 0x0A), sccb_read8(a, 0x0B));
      Serial.printf("  8-bit ID regs 0xF0/0xF1   : %02X %02X   (GC2145 = 21 45)\n", sccb_read8(a, 0xF0), sccb_read8(a, 0xF1));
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

static const char PORTAL_HTML[] PROGMEM = R"rawliteral(<!doctype html><html lang=en><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=color-scheme content=dark><title>Camera Wi-Fi</title><link rel=icon href="data:,">
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}[hidden]{display:none!important}
body{margin:0;min-height:100vh;min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:12px;
 color:#f6f6f8;font:500 17px/1.3 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Roboto,Helvetica,Arial,sans-serif;
 background:radial-gradient(circle at 50% 50%,#5f6668 30%,#7b7e85 75%) fixed}
main{width:634px;max-width:100%;min-height:738px;background:#1c1c1e;border-radius:38px;padding:35px 90px 39px;
 display:flex;flex-direction:column;box-shadow:0 0 90px #0005}
main>svg{display:block;margin:0 auto;flex:none}
h1{font-size:22px;font-weight:700;margin:52px 0 0;line-height:32px;overflow-wrap:anywhere}
section{display:flex;flex-direction:column;flex:1}
.g{background:#2c2c2e;border-radius:27px;margin-top:36px;overflow:hidden}
#l{max-height:315px;overflow-y:auto}
.r{display:flex;align-items:center;width:100%;height:63px;padding:0 29px;background:none;border:0;color:inherit;
 font:inherit;text-align:left;cursor:pointer;position:relative}
.r:after{content:"";position:absolute;left:29px;right:0;bottom:0;height:1px;background:#3c3c3e}
.r[aria-checked=true],.r:active{background:#34609c}
.r>span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.r>svg{flex:none;margin-left:13px}
.k{color:#408ff8;background:none;border:0;font:inherit;cursor:pointer;padding:0 29px;height:68px;text-align:left;width:100%}
.b{width:365px;max-width:100%;height:52px;border-radius:26px;border:1px solid #6db2e9;background:#408ff8;color:#acffff;
 font:inherit;font-weight:600;margin:auto auto 0;flex:none;cursor:pointer}
.b:disabled{opacity:.4}
.t{text-align:center;height:auto;padding:14px 0 0}
.n{color:#98989f;font-size:14px;font-weight:400;margin:12px 0 20px}
.p{color:#c7c7cc;font-weight:400;margin:14px 0 0;overflow-wrap:anywhere}.p b{color:#f6f6f8}
.e{color:#ff6961;font-size:15px;margin:14px 0}
.f{display:flex;align-items:center;height:63px;padding:0 24px;position:relative}
.f+.f:before{content:"";position:absolute;left:24px;right:0;top:0;height:1px;background:#3c3c3e}
.f input{flex:1;min-width:0;height:100%;background:none;border:0;outline:0;color:inherit;font:inherit}
.f input::placeholder{color:#98989f}.f button{color:#408ff8;background:none;border:0;font:inherit;padding:12px 0 12px 12px;cursor:pointer}
.g:focus-within,button:focus-visible{outline:2px solid #408ff8;outline-offset:2px}#s1 .g:focus-within{outline:0}
.r:focus-visible,.k:focus-visible{outline-offset:-3px;border-radius:20px}
.w{width:44px;height:44px;margin:70px auto 0;border-radius:50%;border:4px solid #3c3c3e;border-top-color:#408ff8;animation:a 1s linear infinite}
@keyframes a{to{transform:rotate(1turn)}}
@media(max-width:600px){main{padding:30px 20px 24px;min-height:min(738px,calc(100dvh - 24px))}h1{margin-top:28px}.g{margin-top:22px}
 .r{padding:0 20px}.r:after{left:20px}.r>svg{margin-left:9px}.k{padding:0 0 0 20px;white-space:nowrap}.k.t{padding:14px 0 0}}
@media(max-width:380px){body{font-size:16px}}
@media(max-height:760px){main{min-height:0}h1{margin-top:24px}.g{margin-top:20px}#l{max-height:max(126px,calc(100vh - 420px))}}
</style>
<main>
<svg width=62 height=45 viewBox="0 0 62 45" fill=none stroke=#3776f9 stroke-width=8.6 aria-hidden=true><path d="M3.4 16.4a39 39 0 0 1 55.2 0"/><path d="M13.3 26.3a25 25 0 0 1 35.4 0"/><path d="M31 44l-9.2-9.2a13 13 0 0 1 18.4 0z" fill=#3776f9 stroke=none /></svg>
<section id=s1><h1>Wi-Fi Network</h1>
<div class=g><div id=l role=radiogroup aria-label="Wi-Fi networks"></div><button class=k id=o>Choose Another Network</button></div>
<p class=n id=m role=status>Looking for networks…</p><button class=b id=c disabled>Continue</button></section>
<form id=s2 hidden autocomplete=off><section><h1 id=h></h1>
<div class=g><label class=f id=q><input id=s aria-label="Network name" placeholder="Network name" maxlength=32 autocomplete=off autocapitalize=none autocorrect=off spellcheck=false></label>
<div class=f id=z><input id=p type=password aria-label=Password placeholder=Password maxlength=63 autocomplete=new-password autocapitalize=none autocorrect=off spellcheck=false><button type=button id=v>Show</button></div></div>
<p class=e id=e role=alert></p><button class=b id=j>Join</button><button type=button class="k t" id=x>Back</button></section></form>
<section id=s3 hidden role=status><h1 id=d></h1><p class=p id=u></p><div class=w id=w></div></section>
</main>
<script>
const $=i=>document.getElementById(i);let nets=[],sel=null,other=false,open=false,timer;
const wifi=n=>'<svg width=16 height=12 viewBox="0 0 62 45" fill=none stroke=#fff stroke-width=8.6><path d="M3.4 16.4a39 39 0 0 1 55.2 0"'+(n<3?' opacity=".3"':'')+'/><path d="M13.3 26.3a25 25 0 0 1 35.4 0"'+(n<2?' opacity=".3"':'')+'/><path d="M31 44l-9.2-9.2a13 13 0 0 1 18.4 0z" fill=#fff stroke=none /></svg>';
const lock='<svg width=11 height=15 viewBox="0 0 11 15"><path d="M2.6 7V4.2a2.9 2.9 0 0 1 5.8 0V7" fill=none stroke=#fff stroke-width=1.6 /><rect y=6.2 width=11 height=8.6 rx=1.8 fill=#fff /></svg>';
function show(n){for(const i of[1,2,3])$('s'+i).hidden=i!=n}
function draw(){
 const l=$('l');l.innerHTML='';
 if(!nets.some(n=>n.s==sel))sel=null;
 for(const n of nets){const b=document.createElement('button');b.className='r';b.setAttribute('role','radio');
  b.setAttribute('aria-checked',n.s==sel);
  b.innerHTML='<span></span>'+(n.o?lock:'')+wifi(n.r>-62?3:n.r>-74?2:1);
  b.firstChild.textContent=n.s;
  b.onclick=()=>{sel=n.s;$('c').disabled=false;for(const x of l.children)x.setAttribute('aria-checked',x==b)};l.append(b)}
 $('c').disabled=!sel;
 $('m').textContent=nets.length?'This camera can only use 2.4 GHz networks.':'No networks found. Looking again…'}
async function load(){clearTimeout(timer);
 try{const j=await(await fetch('/scan')).json();
  if(j.n){nets=j.n;draw();if(nets.length)return;await fetch('/rescan')}}catch(e){}
 timer=setTimeout(load,1500)}
function ask(o,msg){other=o;const n=nets.find(n=>n.s==sel);open=!o&&n&&!n.o;
 $('h').textContent=o?'Other Network':'Enter the password for “'+sel+'”';
 $('q').hidden=!o;$('z').hidden=open;$('e').textContent=msg||'';show(2);(o&&!$('s').value?$('s'):$('p')).focus()}
$('o').onclick=()=>{$('s').value=$('p').value='';ask(true)};
$('c').onclick=()=>{const n=nets.find(n=>n.s==sel);$('p').value='';other=false;if(n&&!n.o)join(sel,'');else ask(false)};
$('v').onclick=()=>{const h=$('p').type=='password';$('p').type=h?'text':'password';$('v').textContent=h?'Hide':'Show'};
$('x').onclick=()=>{show(1);load()};
$('s2').onsubmit=e=>{e.preventDefault();const s=other?$('s').value:sel;
 if(!s){$('e').textContent='Type the network name.';return}
 if(!other&&!open&&!$('p').value){$('e').textContent='Type the password.';return}
 join(s,$('p').value)};
function say(t,x,busy){$('d').textContent=t;$('u').innerHTML='';$('u').append(...x);$('w').hidden=!busy;show(3)}
const bold=t=>{const b=document.createElement('b');b.textContent=t;return b};
async function join(s,p){
 document.activeElement&&document.activeElement.blur();
 say('Joining “'+s+'”',['This can take up to 20 seconds.'],true);
 let ok=false,seen=Date.now();
 try{ok=(await fetch('/save',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:'ssid='+encodeURIComponent(s)+'&pass='+encodeURIComponent(p)})).ok}catch(e){}
 if(!ok)return ask(other,'The camera did not accept that. Check the name and password.');
 for(;;){await new Promise(r=>setTimeout(r,1000));let j=null;
  try{const a=new AbortController();setTimeout(()=>a.abort(),4000);j=await(await fetch('/state',{signal:a.signal})).json();seen=Date.now()}catch(e){}
  if(j&&j.state=='ok')return say('Connected',['The camera has joined ',bold(s),' and restarts now. Its address is ',bold(j.ip),'. The Pi finds it by itself in a few minutes. You can go back to your normal Wi-Fi.']);
  if(j&&j.state=='failed'){if(open)$('s').value=s;return ask(other||open,j.why=='password'?'Wrong password, or the signal is too weak. Nothing was saved.':j.why=='missing'?'“'+s+'” was not found. It may be out of range or 5 GHz only. Nothing was saved.':'Could not join “'+s+'”. Nothing was saved.')}
  if(Date.now()-seen>30000)return say('Lost contact with the camera',['It has probably joined ',bold(s),' and restarted. If the network ',bold('ESP32CAM-Setup'),' comes back, join it and try again.'])}}
load()
</script></html>)rawliteral";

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
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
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

// Joining runs in the background so the page can keep asking /state: when the camera joins a router on another
// channel its own network moves there too, and the phone can lose it for a moment.
enum { JOIN_IDLE, JOIN_TRYING, JOIN_OK, JOIN_FAILED };
static volatile int      g_join = JOIN_IDLE;
static volatile int      g_join_auth_fails = 0;
static volatile uint8_t  g_join_reason = 0;
static volatile bool     g_join_seen = false;     // the page has shown the result
static uint32_t          g_join_start = 0;
static String            g_join_ssid, g_join_pass, g_join_ip;

static bool is_password_reason(uint8_t r) {
  return r == WIFI_REASON_AUTH_FAIL || r == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT ||
         r == WIFI_REASON_HANDSHAKE_TIMEOUT || r == WIFI_REASON_MIC_FAILURE;
}

static void portal_wifi_event(arduino_event_id_t, arduino_event_info_t info) {
  uint8_t r = info.wifi_sta_disconnected.reason;
  if (g_join != JOIN_TRYING || r == WIFI_REASON_ASSOC_LEAVE) return;
  g_join_reason = r;
  if (is_password_reason(r)) g_join_auth_fails = g_join_auth_fails + 1;
}

static esp_err_t portal_save(httpd_req_t* req) {
  char buf[400];     // name and password can triple in length when encoded
  int len = req->content_len;
  if (len <= 0 || len >= (int)sizeof(buf) || g_join == JOIN_TRYING || g_join == JOIN_OK) {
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
  if (ssid.length() == 0 || ssid.length() > 32 || pass.length() > 63) {
    httpd_resp_set_status(req, "400 Bad Request");
    return httpd_resp_send(req, "bad name or password", HTTPD_RESP_USE_STRLEN);
  }
  g_join_ssid = ssid;
  g_join_pass = pass;
  g_join_auth_fails = 0;
  g_join_reason = 0;
  g_join_start = g_portal_start = millis();
  g_join = JOIN_TRYING;
  esp_err_t e = httpd_resp_send(req, "ok", HTTPD_RESP_USE_STRLEN);   // answer first: joining can move the channel
  delay(200);
  WiFi.begin(ssid.c_str(), pass.c_str());
  return e;
}

static esp_err_t portal_state(httpd_req_t* req) {
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  String j;
  if (g_join == JOIN_OK) {
    j = "{\"state\":\"ok\",\"ip\":\"" + g_join_ip + "\"}";
    if (!g_join_seen) { g_join_seen = true; g_restart_at = (millis() + 6000) | 1; }
  } else if (g_join == JOIN_FAILED) {
    const char* why = is_password_reason(g_join_reason) ? "password" :
                      g_join_reason == WIFI_REASON_NO_AP_FOUND ? "missing" : "other";
    j = String("{\"state\":\"failed\",\"why\":\"") + why + "\"}";
  } else j = g_join == JOIN_TRYING ? "{\"state\":\"trying\"}" : "{\"state\":\"idle\"}";
  return httpd_resp_send(req, j.c_str(), HTTPD_RESP_USE_STRLEN);
}

// Called from loop(). Saves the network only after the camera has really joined it.
static void portal_poll() {
  if (g_join != JOIN_TRYING) return;
  if (WiFi.status() == WL_CONNECTED) {
    Preferences p;
    p.begin("wifi", false);
    p.putString("ssid", g_join_ssid);
    p.putString("pass", g_join_pass);
    p.end();
    g_join_ip = WiFi.localIP().toString();
    Serial.println("Saved Wi-Fi '" + g_join_ssid + "', IP " + g_join_ip);
    g_restart_at = (millis() + 30000) | 1;      // sooner once the page has shown the address
    g_join = JOIN_OK;
  } else if (g_join_auth_fails >= 2 || millis() - g_join_start > 20000) {
    WiFi.disconnect(false);
    Serial.printf("Could not join '%s' (reason %u), nothing saved\n", g_join_ssid.c_str(), g_join_reason);
    g_join_pass = "";
    g_join = JOIN_FAILED;
  }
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
  WiFi.onEvent(portal_wifi_event, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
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
  if (httpd_start(&h, &cfg) != ESP_OK) { Serial.println("httpd_start (portal) failed"); rl_restart("setup page failed"); }
  httpd_uri_t root    = {"/",       HTTP_GET,  portal_root,     NULL};
  httpd_uri_t scan    = {"/scan",   HTTP_GET,  portal_scan,     NULL};
  httpd_uri_t rescan  = {"/rescan", HTTP_GET,  portal_rescan,   NULL};
  httpd_uri_t save    = {"/save",   HTTP_POST, portal_save,     NULL};
  httpd_uri_t state   = {"/state",  HTTP_GET,  portal_state,    NULL};
  httpd_uri_t catchall= {"/*",      HTTP_GET,  portal_redirect, NULL};
  httpd_register_uri_handler(h, &root);
  httpd_register_uri_handler(h, &scan);
  httpd_register_uri_handler(h, &rescan);
  httpd_register_uri_handler(h, &save);
  httpd_register_uri_handler(h, &state);
  httpd_register_uri_handler(h, &catchall);   // must be last

  Serial.println();
  Serial.println("=== Wi-Fi SETUP MODE ===");
  Serial.println("Join Wi-Fi: " AP_SSID "   (open, no password)");
  Serial.println("Then open http://192.168.4.1 (it should open by itself)");
}

// ======================= Wi-Fi: the radio for wifi_networks.h =======================
static void radio_join(const WnNet& net, const WnSeen* ap) {
  if (WiFi.status() == WL_CONNECTED) { end_stream(); delay(100); }        // the Pi should still hear of it
  WiFi.disconnect(false);
  delay(100);                    // until the old connection is gone
  WiFi.begin(net.ssid, net.pass[0] ? net.pass : NULL, ap ? ap->channel : 0, ap ? ap->bssid : NULL);
}
static void radio_again() { WiFi.reconnect(); }            // does nothing if an attempt is already running
static bool radio_scan() { return WiFi.scanNetworks(true) == WIFI_SCAN_RUNNING; }
static int radio_scanned(WnSeen* out, int max) {
  const int n = WiFi.scanComplete();
  if (n < 0) return n == WIFI_SCAN_RUNNING ? -1 : -2;
  const int k = min(n, max);                               // the library lists the strongest first
  for (int i = 0; i < k; i++) {
    out[i] = {};
    strlcpy(out[i].ssid, WiFi.SSID(i).c_str(), sizeof(out[i].ssid));
    out[i].rssi = WiFi.RSSI(i); out[i].channel = WiFi.channel(i);
    memcpy(out[i].bssid, WiFi.BSSID(i), 6);
    out[i].open = WiFi.encryptionType(i) == WIFI_AUTH_OPEN;
  }
  WiFi.scanDelete();
  return k;
}
static bool radio_link(WnLink* out) {
  wifi_ap_record_t ap;
  if (esp_wifi_sta_get_ap_info(&ap) != ESP_OK) return false;
  out->rssi = ap.rssi; out->channel = ap.primary;
  memcpy(out->bssid, ap.bssid, 6);
  return true;
}
static bool radio_hold() { return wu_trial || g_updating; }

// Joins one of the saved networks. False = none saved, or none works.
// With a weak signal, or a router that is still starting, only a later attempt gets through: the setup page can wait.
static bool try_saved_wifi() {
  wn_begin({radio_join, radio_again, radio_scan, radio_scanned, radio_link, pr_paired, radio_hold}, g_host.c_str());
  g_has_creds = wn.n > 0;
  if (!g_has_creds) return false;
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);          // modem sleep causes stream stutter
  WiFi.setAutoReconnect(false);  // wifi_networks.h does it, with pauses
  WiFi.setHostname(g_host.c_str());
  WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);               // the strongest access point, not the first one found
  WiFi.onEvent([](arduino_event_id_t, arduino_event_info_t) { wn_on_ip(); }, ARDUINO_EVENT_WIFI_STA_GOT_IP);
  WiFi.onEvent([](arduino_event_id_t, arduino_event_info_t info) {
    if (wn.state == WN_ON) { g_wifi_down = g_wifi_down + 1; g_wifi_reason = info.wifi_sta_disconnected.reason; }      // else a failed attempt, or the camera left by itself
    wn_on_lost(info.wifi_sta_disconnected.reason);
  }, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
  const uint32_t t0 = millis(), patience = 60000 + wn.n * 30000UL;
  while (!wn_is_online()) {
    rl_tick(millis() / 1000);
    if (wu_trial) wu_poll();                               // no setup page: at the end of the trial the old version comes back
    else if (millis() - t0 > patience) return false;
    wn_tick(millis());
    delay(50);
  }
  return true;
}

static void print_status() {
  Serial.printf("%s %s %dx%d | camera %.1f fps, sent %.1f fps, %.0f KB, encode %.0f ms | motion %s, %.0f ms | Wi-Fi %d dBm | heap %u (min %u)\n",
                g_host.c_str(), g_sensor, g_w, g_h, g_fps_cam, g_fps_sent, g_last_len / 1024.0f, g_encode_us / 1000.0f,
                !g_ai_on ? "off" : (g_motion ? "YES" : "no"), g_motion_us / 1000.0f, (int)WiFi.RSSI(),
                (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMinFreeHeap());
}

//==CLEAN-BEGIN==
// True when the running system came over Wi-Fi. Each wireless update raises a counter in "otadata"; an upload by USB
// always sets it back to 1. It stays raised when the board went back to the old version.
static bool updated_by_wifi(const esp_partition_t* part) {
  for (int i = 0; i < 2; i++) {
    esp_ota_select_entry_t e;
    if (esp_partition_read(part, i * 4096, &e, sizeof(e)) != ESP_OK || e.ota_seq == 0xFFFFFFFF) continue;
    if (e.ota_seq > 1 && e.crc == crc32_le(0xFFFFFFFF, (const uint8_t*)&e.ota_seq, 4)) return true;
  }
  return false;
}

// Erases everything the board remembers (Wi-Fi, pairing, settings) once after each upload by USB.
// How it notices an upload: uploading always rewrites the small "otadata" area of the flash, which only wireless
// updates use besides. A note left at its end survives restarts and power cuts but not an upload. The note also names the
// firmware, for tools that write only the program itself.
struct UploadNote { uint32_t magic; uint8_t app[24]; uint32_t cleaned; };

static void clean_after_upload() {
  const esp_partition_t* part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_DATA_OTA, NULL);
  if (!part) { Serial.println("no otadata area: old settings are kept after an upload"); return; }
  if (updated_by_wifi(part)) return;
  const size_t sector = part->size - 4096, at = part->size - 256, first = offsetof(UploadNote, cleaned);
  UploadNote want, have;
  want.magic = 0x544F4E55;
  memcpy(want.app, esp_app_get_description()->app_elf_sha256, sizeof(want.app));
  want.cleaned = 0x4E41454C;
  if (esp_partition_read(part, at, &have, sizeof(have)) != ESP_OK) return;
  if (!memcmp(&have, &want, sizeof(want))) return;           // normal restart

  // Leave the note first and check it: if it could not be kept, the board would forget its Wi-Fi at every start.
  if (memcmp(&have, &want, first) || have.cleaned != 0xFFFFFFFF) {
    bool blank = true;
    for (size_t i = 0; i < sizeof(have); i++) if (((uint8_t*)&have)[i] != 0xFF) blank = false;
    if (!blank) esp_partition_erase_range(part, sector, 4096);
    esp_partition_write(part, at, &want, first);
    if (esp_partition_read(part, at, &have, sizeof(have)) != ESP_OK || memcmp(&have, &want, first)) {
      Serial.println("could not leave the upload note: old settings are kept");
      return;
    }
  }
  nvs_flash_deinit();
  esp_err_t e = nvs_flash_erase();
  if (e == ESP_OK) e = nvs_flash_init();
  if (e == ESP_OK) e = esp_partition_write(part, at + first, &want.cleaned, sizeof(want.cleaned));
  if (e == ESP_OK) Serial.println("New upload: saved Wi-Fi, pairing and settings erased");
  else Serial.printf("Clean start failed (%s), trying again at the next start\n", esp_err_to_name(e));
}
//==CLEAN-END==

// Keeps the Arduino core from accepting a new version at once: wu_poll() decides after it has proved itself.
extern "C" bool verifyRollbackLater() { return true; }
static const char FW_FILE_TAG[] = WU_FILE_TAG(FW_BOARD, FW_VERSION);     // the Pi looks for this text in the .bin file

void setup() {
  pinMode(FLASH_LED_GPIO, OUTPUT);
  digitalWrite(FLASH_LED_GPIO, LOW);      // bright white LED off
  Serial.begin(115200);
  make_host();
  Serial.printf("\nESP32-CAM firmware %s, camera id: %s\n", FW_VERSION, g_host.c_str());
  Serial.println(FW_FILE_TAG);
  clean_after_upload();
  static const WirelessUpdate update = {FW_BOARD, FW_VERSION, g_host.c_str(), from_pi, stop_for_update, camera_works, false, rl_restart, wn_trouble};
  wu_begin(update);
  rl_begin();
  if (!psramFound()) {
    Serial.println("NO PSRAM found. This sketch needs it: choose the board \"AI Thinker ESP32-CAM\" in Tools > Board.");
    delay(15000);
    rl_restart("no PSRAM");
  }
  pr_begin(wn_pi_seen);
  g_sensor_lock = xSemaphoreCreateMutex();
  load_settings();
  if (!init_camera()) {
    Serial.println("camera init failed");
    diag_camera();
    delay(15000);
    rl_restart("camera not found");
  }
  apply_sensor_settings();
  if (!try_saved_wifi()) { start_portal(); return; }
  static const CheckIn checkin = {g_host.c_str(), FW_VERSION, [](CiNumbers* n) { *n = {g_capture_n, g_sent_n, send_us(), g_streaming ? 1 : 0}; },
                                  [] { return (bool)g_updating; }};
  ci_begin(checkin);
  if (!start_pipeline()) { Serial.println("start failed, restarting in 15 s"); delay(15000); rl_restart("start failed"); }
  start_stream_server();
  start_control_server();
  if (MDNS.begin(g_host.c_str())) {
    MDNS.addService("http", "tcp", 81);
    MDNS.addService("esp32cam", "tcp", 81);
  }
  Serial.println("Stream: http://" + WiFi.localIP().toString() + ":81/stream");
}

void loop() {
  static uint32_t noted = 0;
  rl_tick(millis() / 1000);
  if (!g_updating && millis() - noted > 300000) { noted = millis(); rl_alive(noted / 1000); }
  int c = Serial.available() ? Serial.read() : -1;
  if (c == 'f') {
    Preferences p; p.begin("wifi", false); p.clear(); p.end();
    p.begin("wifinets", false); p.clear(); p.end();
    Preferences q; q.begin("pair", false); q.clear(); q.end();
    Serial.println("Wi-Fi forgotten, restarting...");
    delay(500);
    rl_restart("Wi-Fi forgotten");
  }
  if (c == 'd') {
    Preferences p; p.begin("camset", false); p.clear(); p.end();
    Serial.println("Picture settings back to default, restarting...");
    delay(500);
    rl_restart("settings reset");
  }
  if (c == 'z' && !g_portal) {
    const int next = g_zoom < 150 ? 150 : g_zoom < 200 ? 200 : 100;
    if (!set_zoom(next > zoom_max(g_w, g_h) ? 100 : next, 50, 50)) Serial.println("zoom needs an OV3660 camera");
  }
  if (!g_updating && g_restart_at && (int32_t)(millis() - g_restart_at) > 0) rl_restart(g_portal ? "Wi-Fi set up" : "new picture size");

  if (g_portal) {
    g_dns.processNextRequest();
    portal_poll();
    // There are saved networks: try them again after two minutes without a guest, after ten in any case.
    static uint32_t guest = 0, looked = 0;
    if (millis() - looked > 1000) { looked = millis(); if (WiFi.softAPgetStationNum()) guest = looked; }
    const uint32_t open = millis() - g_portal_start;
    if (g_has_creds && g_join != JOIN_TRYING && (open > 600000 || (open > 120000 && (!guest || millis() - guest > 120000)))) rl_restart("trying Wi-Fi again");
    delay(5);
    return;
  }
  if (g_updating) { wn_tick(millis()); delay(50); return; }       // the update itself restarts the board
  wu_poll();

  static uint32_t down_since = 0, last = 0, cam0 = 0, sent0 = 0, bytes0 = 0, wait0 = 0;
  uint32_t now = millis();
  const bool online = WiFi.status() == WL_CONNECTED;
  wn_tick(now);
  ci_tick(now);
  if (online || wu_trial) down_since = 0;                          // during a trial wu_poll decides
  else if (!down_since) down_since = now | 1;
  else if (now - down_since > wn_patience_ms()) rl_restart("no Wi-Fi");
  if (now - last >= 10000) {
    uint32_t cam = g_capture_n, sent = g_sent_n;
    g_fps_cam  = (cam - cam0) * 1000.0f / (now - last);
    g_fps_sent = (sent - sent0) * 1000.0f / (now - last);
    const uint32_t bytes = g_sent_bytes, waited = send_us();
    g_send_kbps = (float)(bytes - bytes0) / (now - last);
    g_send_wait = constrain((int32_t)(waited - wait0) / 10.0f / (now - last), 0.0f, 100.0f);
    cam0 = cam; sent0 = sent; bytes0 = bytes; wait0 = waited; last = now;
    print_status();
  } else if (c == 'i') print_status();
  if (now > REBOOT_EVERY_MS && !g_updating) rl_restart("once a day");
  delay(50);
}
