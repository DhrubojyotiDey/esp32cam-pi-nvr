// Which board and which camera module is this? And: one set of picture settings for every module.
//
// The same file is used by the ESP32-CAM sketch and the ESP32-S3 firmware. Edit firmware/common/camera_module.h
// and run tools/sync_wireless_update.sh.
//
//   * Boards: cam_boards() lists the wiring of common camera boards for the chip in use. The firmware tries them in
//     order until a camera answers and delivers a picture, so one build runs on all of them.
//   * Modules: cam_module() tells what the detected sensor can do and how it looks best. Settings that a module
//     can't do are left out of /settings; the Pi then does them itself.
//   * Settings: -2..2 with 0 = the tuned picture of this module. Same names as on the Pi page.
//   * build_config.h: written by the Pi when it builds the firmware for one board (pi/fw_build.py). It names the board
//     type and its wiring, and then only that wiring is used.
#pragma once
#include "esp_camera.h"
#include <string.h>
#if __has_include("build_config.h")
#include "build_config.h"
#endif

struct CamBoard {
  const char* name;
  int8_t pwdn, reset, xclk, sda, scl, d7, d6, d5, d4, d3, d2, d1, d0, vsync, href, pclk;
};

// The Pi reads this list too (fw_build.py): one board per line.
inline const CamBoard* cam_boards(int* count) {
#if defined(BUILD_WIRING)
  static const CamBoard b[] = {BUILD_WIRING};
#elif CONFIG_IDF_TARGET_ESP32S3
  static const CamBoard b[] = {
    {"ESP32-S3 camera board",    -1, -1, 15,  4,  5, 16, 17, 18, 12, 10,  8,  9, 11,  6,  7, 13},   // also ESP32-S3-EYE, Freenove S3
    {"ESP32-S3-CAM-LCD",         -1, -1, 40, 17, 18, 39, 41, 42, 12,  3, 14, 47, 13, 21, 38, 11},
  };
#else
  static const CamBoard b[] = {
    {"AI-Thinker ESP32-CAM",     32, -1,  0, 26, 27, 35, 34, 39, 36, 21, 19, 18,  5, 25, 23, 22},
    {"ESP-WROVER-KIT",           -1, -1, 21, 26, 27, 35, 34, 39, 36, 19, 18,  5,  4, 25, 23, 22},   // also Freenove WROVER
    {"M5Stack camera",           -1, 15, 27, 25, 23, 19, 36, 18, 39,  5, 34, 35, 32, 22, 26, 21},
    {"M5Stack wide camera",      -1, 15, 27, 22, 23, 19, 36, 18, 39,  5, 34, 35, 32, 25, 26, 21},
    {"ESP-EYE",                  -1, -1,  4, 18, 23, 36, 37, 38, 39, 35, 14, 13, 34,  5, 27, 25},
  };
#endif
  *count = sizeof(b) / sizeof(b[0]);
  return b;
}

inline void cam_set_pins(camera_config_t* c, const CamBoard& b) {
  c->pin_pwdn = b.pwdn; c->pin_reset = b.reset; c->pin_xclk = b.xclk;
  c->pin_sccb_sda = b.sda; c->pin_sccb_scl = b.scl;
  c->pin_d7 = b.d7; c->pin_d6 = b.d6; c->pin_d5 = b.d5; c->pin_d4 = b.d4;
  c->pin_d3 = b.d3; c->pin_d2 = b.d2; c->pin_d1 = b.d1; c->pin_d0 = b.d0;
  c->pin_vsync = b.vsync; c->pin_href = b.href; c->pin_pclk = b.pclk;
}

// ---------------- modules ----------------
struct CamModule {
  uint16_t pid;
  bool look;             // brightness, contrast, saturation, black and white
  bool detail;           // sharpness and noise reduction
  bool gain;             // the light sensitivity can be read and raised: automatic night mode
  int8_t contrast, saturation, ae_day, ae_night;     // tuned picture, in the steps of Espressif's driver
};

inline CamModule cam_module(uint16_t pid) {
  switch (pid) {
    case OV3660_PID: return {pid, true, true,  true,  1, 2, -2, 0};     // tuned on 2026-12-25 with the 160 degree module
    case OV5640_PID: return {pid, true, true,  true,  0, 0,  0, 0};
    case OV2640_PID: return {pid, true, false, false, 0, 0,  0, 1};
    default:         return {pid, false, false, false, 0, 0, 0, 0};     // GC2145, GC0308 ...: only mirror and flip
  }
}

struct CamLook { int brightness, contrast, saturation, sharpness, denoise, hmirror, vflip; };

inline int cam_limit(int v, int lo, int hi) { return v < lo ? lo : v > hi ? hi : v; }

// The driver's own saturation steps are only 10 % each, too small to see. Scales the colour part of the matrix.
inline void cam_ov_colour(sensor_t* s, int percent) {
  static const uint8_t normal[6] = {0x0c, 0x78, 0x84, 0x7d, 0x6b, 0x12};     // registers 0x5384-0x5389 at 100 %
  for (int i = 0; i < 6; i++) s->set_reg(s, 0x5384 + i, 0xFF, cam_limit((normal[i] * percent + 50) / 100, 0, 255));
}

// The OV2640 keeps brightness, contrast, saturation and black and white in one small set of registers, and one byte says
// which of them count. Each call of the driver sets that byte for itself alone, so only the last call has an effect. Here
// all values are written first and that byte at the end, with everything in it. The numbers are those of the driver.
// It needs plain writes: the driver's set_reg reads first, and that could move on the address in 0x7C.
extern "C" int SCCB_Write(uint8_t slv_addr, uint8_t reg, uint8_t data);
extern "C" uint8_t SCCB_Read(uint8_t slv_addr, uint8_t reg);
enum { CAM_OV2640_REGS = 11 };

inline void cam_ov2640_look(sensor_t* s, int brightness, int contrast, int saturation, bool mono) {
  const int c = cam_limit(contrast, -2, 2), gain = 0x20 + 4 * c, colour = 0x48 + 16 * cam_limit(saturation, -2, 2);
  int lift = 0x20 - 10 * c + 16 * cam_limit(brightness, -2, 2), cut = 0x20;    // picture = (picture - cut) * gain / 32 + lift
  if (lift < 0) { cut += -lift * 0x20 / gain; lift = 0; }
  const uint8_t r[][2] = {{3, (uint8_t)colour}, {4, (uint8_t)colour}, {5, 0x80}, {6, 0x80}, {7, (uint8_t)cut}, {8, (uint8_t)gain},
                          {9, (uint8_t)lift}, {10, 0x06}, {0, (uint8_t)(mono ? 0x1C : 0x06)}};
  s->set_special_effect(s, 0);                                                 // also selects the right half of the registers
  for (auto& x : r) { SCCB_Write(s->slv_addr, 0x7C, x[0]); SCCB_Write(s->slv_addr, 0x7D, x[1]); }
}

// Reads the same registers back, to see whether the camera kept them.
inline void cam_ov2640_read(sensor_t* s, uint8_t* r) {
  s->set_quality(s, s->status.quality);                                        // selects the right half of the registers
  for (int i = 0; i < CAM_OV2640_REGS; i++) { SCCB_Write(s->slv_addr, 0x7C, i); r[i] = SCCB_Read(s->slv_addr, 0x7D); }
}

// Sends the settings to the sensor. The caller makes sure that nobody else talks to the sensor meanwhile.
// day_ceiling: keep one int per camera start, 0 at first; it remembers the driver's own gain limit.
inline void cam_apply(sensor_t* s, const CamModule& m, const CamLook& l, bool night, int* day_ceiling) {
  s->set_hmirror(s, l.hmirror);
  s->set_vflip(s, l.vflip);
  if (!m.look) return;
  const bool mono = night || l.saturation <= -2;
  if (m.pid == OV2640_PID) cam_ov2640_look(s, l.brightness, l.contrast + m.contrast, l.saturation + m.saturation, mono);
  else {
    s->set_special_effect(s, 0);
    s->set_brightness(s, cam_limit(l.brightness, -3, 3));
    s->set_contrast(s, cam_limit(l.contrast + m.contrast, -3, 3));
    const int percent[] = {100, 50, 100, 130, 160};                            // of the tuned picture; -2 = black and white
    cam_ov_colour(s, (100 + 10 * m.saturation) * percent[cam_limit(l.saturation, -2, 2) + 2] / 100);
    if (mono) s->set_special_effect(s, 2);                                     // last: it shares registers with the others
  }
  if (m.detail) {
    s->set_sharpness(s, cam_limit(l.sharpness, -2, 2));
    s->set_denoise(s, cam_limit(l.denoise, 0, 2) * 4);
  }
  s->set_ae_level(s, night ? m.ae_night : m.ae_day);
  s->set_aec2(s, night);                                                       // longer exposure in the dark
  if (m.gain) {
    if (!*day_ceiling) *day_ceiling = s->get_reg(s, 0x3A18, 0xFFFF) & 0x3FF;
    const int c = night ? 0x3FF : *day_ceiling;
    s->set_reg(s, 0x3A18, 0xFF, c >> 8);
    s->set_reg(s, 0x3A19, 0xFF, c & 0xFF);
  } else s->set_gainceiling(s, night ? GAINCEILING_64X : GAINCEILING_8X);
}

// ---------------- night mode ----------------
// Call about once a second with the average brightness of the picture (0-255). mode: 0 automatic, 1 on, 2 off.
// Automatic: dark = the sensor is at its gain limit and the picture is still dark; day = a good picture with no more gain
// than the day allows. Night exposes longer: in the same light it needs about half the gain of the day (643200 on
// 2026-12-26: 34 and 62, day limit 248). So a room at the exit is at most twice too dark for the day settings, and far
// from dark enough to go back to night.
// Changing from "on" to automatic starts with colour, whatever the light is.
struct CamNight { bool on; int gain; uint32_t since; int mode; };

// Whether the gain can decide anything now. If not, cam_night_step() works with any value, and the camera is left alone.
inline bool cam_night_needs_gain(const CamNight& n, const CamModule& m, int mode, int light) {
  return m.gain && !mode && (n.on ? light > 60 : light < 40);
}

inline bool cam_night_step(CamNight* n, const CamModule& m, int mode, int gain, int day_ceiling, int light, uint32_t now_ms) {
  bool want = n->on;
  n->gain = gain;
  const bool to_auto = !mode && n->mode;
  n->mode = mode;
  if (mode) want = mode == 1;
  else if (to_auto) want = false;
  else if (!m.gain) want = false;
  else if (!n->on && day_ceiling && gain >= day_ceiling * 9 / 10 && light < 40) want = true;
  else if (n->on && gain < day_ceiling && light > 60) want = false;
  if (want == n->on) { n->since = 0; return false; }
  if (!n->since) n->since = now_ms | 1;
  if (!mode && !to_auto && (int32_t)(now_ms - n->since) < 10000) return false;             // must hold for 10 s; signed, "since" can be 1 ms ahead
  n->since = 0;
  n->on = want;
  return true;                                                                 // apply the settings again
}
