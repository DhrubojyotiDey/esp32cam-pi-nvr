// Checks firmware/common/camera_module.h on a PC with a pretend sensor:
//   g++ -std=c++17 -Wall -I firmware/test_camera_module -I firmware/common firmware/test_camera_module/test.cpp -o /tmp/t && /tmp/t
#include "camera_module.h"
#include <cassert>
#include <cmath>
#include <cstdio>
#include <map>
#include <set>

static std::map<int, int> reg;
static std::map<const char*, int> last;

#define SET(name) static int name(sensor_t*, int v) { last[#name] = v; return 0; }
SET(hmirror) SET(vflip) SET(brightness) SET(contrast) SET(sharpness) SET(denoise) SET(ae_level) SET(aec2)
static int saturation(sensor_t*, int v) { last["saturation"] = v; return 0; }
static int effect(sensor_t*, int v) { last["effect"] = v; return 0; }
static int ceiling(sensor_t*, gainceiling_t v) { last["ceiling"] = v; return 0; }
static int set_reg(sensor_t*, int r, int m, int v) { assert(v >= 0 && v <= 255); reg[r] = v & m; return 0; }
static int get_reg(sensor_t*, int r, int) { return reg[r] << 8 | reg[r + 1]; }
static int quality(sensor_t*, int) { return 0; }
// The picture registers of an OV2640: 0x7C holds the address, which moves on after 0x7D is written, and here also after it is read.
static uint8_t sde[256], sde_at;
extern "C" int SCCB_Write(uint8_t a, uint8_t r, uint8_t v) {
  assert(a == 0x30 && (r == 0x7C || r == 0x7D));
  if (r == 0x7C) sde_at = v; else sde[sde_at++] = v;
  return 0;
}
extern "C" uint8_t SCCB_Read(uint8_t a, uint8_t r) { assert(a == 0x30 && r == 0x7D); return sde[sde_at++]; }

int main() {
  sensor_t s = {hmirror, vflip, brightness, contrast, saturation, sharpness, denoise, effect, ae_level, aec2, ceiling, get_reg, set_reg, quality, {12}, 0x30};
  auto at = [](const char* k) { for (auto& e : last) if (!strcmp(e.first, k)) return e.second; return -99; };

  // The tuned OV3660 picture is what 0 means, and the driver never gets a value outside its range.
  reg[0x3A18] = 0; reg[0x3A19] = 0xF8;
  int day = 0;
  const CamModule m = cam_module(OV3660_PID);
  cam_apply(&s, m, CamLook{}, false, &day);
  assert(day == 0xF8 && at("contrast") == 1 && at("ae_level") == -2 && at("effect") == 0 && reg[0x5386] == 0x9e);   // as driver level +2
  for (int v = -2; v <= 2; v++) {
    cam_apply(&s, m, CamLook{v, v, v, v, v, 1, 0}, false, &day);
    assert(at("contrast") >= -3 && at("contrast") <= 3 && at("denoise") >= 0 && at("denoise") <= 8 && at("hmirror") == 1);
    assert(at("effect") == (v == -2 ? 2 : 0));
  }
  // Night raises the gain limit and is black and white; the day brings the old limit back.
  cam_apply(&s, m, CamLook{}, true, &day);
  assert(at("effect") == 2 && at("aec2") == 1 && (reg[0x3A18] << 8 | reg[0x3A19]) == 0x3FF);
  cam_apply(&s, m, CamLook{}, false, &day);
  assert(at("effect") == 0 && (reg[0x3A18] << 8 | reg[0x3A19]) == 0xF8);
  // OV2640: every setting has its effect, also together with all others. 0 gives the driver's own values for level 0.
  const CamModule m2 = cam_module(OV2640_PID);
  auto look = [&](int b, int c, int sat, bool night) { cam_apply(&s, m2, CamLook{b, c, sat, 0, 0, 0, 0}, night, &day); };
  auto shown = [](int y) { return (y - sde[7]) * sde[8] / 32.0 + sde[9]; };     // what the camera makes of brightness y
  look(0, 0, 0, false);
  uint8_t back[CAM_OV2640_REGS];
  cam_ov2640_read(&s, back);
  assert(back[0] == 0x06 && back[3] == 0x48 && back[4] == 0x48 && back[7] == 0x20 && back[8] == 0x20 && back[9] == 0x20 && back[10] == 0x06);
  for (int b = -2; b <= 2; b++) for (int c = -2; c <= 2; c++) for (int sat = -2; sat <= 2; sat++) for (bool night : {false, true}) {
    look(b, c, sat, night);
    const bool mono = night || sat == -2;
    assert(sde[0] == (mono ? 0x1C : 0x06) && sde[3] == 0x48 + 16 * sat && sde[5] == 0x80 && sde[6] == 0x80);
    assert(fabs(shown(112) - (112 + 16 * b)) < 3);                              // contrast turns around a medium grey
    assert(fabs(shown(212) - shown(12) - 200 * (1 + c / 8.0)) < 0.01);
  }
  // A module without these controls only gets mirror and flip.
  last.clear();
  cam_apply(&s, cam_module(GC2145_PID), CamLook{1, 1, 1, 1, 1, 1, 1}, true, &day);
  assert(last.size() == 2);

  // Night mode: 10 s of darkness needed, a short shadow does nothing, forced modes act at once.
  CamNight n = {};
  uint32_t t = 1000;
  assert(!cam_night_step(&n, m, 0, 0xF8, 0xF8, 10, t));
  assert(!cam_night_step(&n, m, 0, 0x20, 0xF8, 90, t += 5000));
  assert(!cam_night_step(&n, m, 0, 0xF8, 0xF8, 10, t += 6000));
  assert(cam_night_step(&n, m, 0, 0xF8, 0xF8, 10, t += 10001) && n.on);
  assert(!cam_night_step(&n, m, 0, 0x30, 0xF8, 90, t += 1000));
  assert(cam_night_step(&n, m, 0, 0x30, 0xF8, 90, t += 10001) && !n.on);
  assert(cam_night_step(&n, m, 1, 0x10, 0xF8, 200, t += 1000) && n.on);
  assert(cam_night_step(&n, m, 2, 0x10, 0xF8, 0, t += 1000) && !n.on);

  // From "on" to automatic brings the colour back at once, also when the gain would not. 157 and 145 were read on 643200
  // on 2026-12-26 while its picture stayed black and white.
  n = {};
  assert(cam_night_step(&n, m, 1, 62, 0xF8, 113, t += 1000) && n.on);
  assert(cam_night_step(&n, m, 0, 157, 0xF8, 145, t += 1000) && !n.on);
  for (int i = 0; i < 60; i++) assert(!cam_night_step(&n, m, 0, 62, 0xF8, 113, t += 1000));
  // Automatic night leaves by itself in the same room, after 10 s.
  n = {}; n.on = true;
  assert(!cam_night_step(&n, m, 0, 157, 0xF8, 145, t += 1000));
  assert(cam_night_step(&n, m, 0, 157, 0xF8, 145, t += 10001) && !n.on);

  // The gain is read only when it can decide something: with an old value the rest of the time, night changes just the same.
  {
    CamNight x{}, y{};
    unsigned r = 1; auto rnd = [&](int n) { r = r * 1103515245u + 12345u; return (int)(r >> 16) % n; };
    int reads = 0, changes = 0, light = 100, gain = 60, mode = 0;
    for (int i = 0; i < 200000; i++) {
      if (!rnd(15)) { light = rnd(256); gain = rnd(3) ? rnd(0x3FF) : 0xF8; }
      if (!rnd(200)) mode = rnd(3);
      const bool need = cam_night_needs_gain(y, m, mode, light);
      reads += need;
      const bool a = cam_night_step(&x, m, mode, gain, 0xF8, light, t += 1000);
      const bool b = cam_night_step(&y, m, mode, need ? gain : y.gain, 0xF8, light, t);
      assert(a == b && x.on == y.on && x.since == y.since);
      changes += a;
    }
    assert(changes > 100 && reads < 200000 / 2);
  }

  // Every light level, starting by day and by night, with a sensor that follows the light: automatic mode settles,
  // never goes back and forth, and a scene that the day settings expose well ends in colour. ratio: night gain to day
  // gain in the same light, measured 34/62. The picture is between linear and gamma 2.2; not known exactly.
  for (double ratio : {0.4, 34 / 62.0, 0.8, 1.2}) for (double gamma : {1.0, 1.6, 2.2}) for (double need = 4; need < 1e5; need *= 1.1) for (bool start : {false, true}) {
    n = {}; n.on = start;
    int changes = 0;
    for (int i = 0; i < 300; i++) {                                              // need: the gain for a good day picture
      const double want = n.on ? need * ratio : need, limit = n.on ? 1023 : 248;
      const double lit = want > limit ? pow(limit / want, 1 / gamma) : 1;
      changes += cam_night_step(&n, m, 0, (int)fmin(want, limit), 0xF8, (int)((n.on ? 132 : 113) * lit), t += 1000);
    }
    assert(changes <= 1);
    if (need < 200) assert(!n.on);
    if (need > 248 * 12) assert(n.on);
  }

  // No board uses one pin twice, and none uses the ESP32 pins that the extra memory needs.
  int count;
  const CamBoard* b = cam_boards(&count);
  for (int i = 0; i < count; i++) {
    std::set<int> pins;
    const int8_t* p = &b[i].pwdn;
    for (int k = 0; k < 16; k++) if (p[k] >= 0) { assert(pins.insert(p[k]).second); assert(p[k] != 16 && p[k] != 17); }
  }
  puts("ok");
}
