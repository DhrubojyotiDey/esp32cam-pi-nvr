// Checks firmware/common/camera_module.h on a PC with a pretend sensor:
//   g++ -std=c++17 -Wall -I firmware/test_camera_module -I firmware/common firmware/test_camera_module/test.cpp -o /tmp/t && /tmp/t
#include "camera_module.h"
#include <cassert>
#include <cstdio>
#include <map>
#include <set>

static std::map<int, int> reg;
static std::map<const char*, int> last;
static int effect_order, colour_order, order;

#define SET(name) static int name(sensor_t*, int v) { last[#name] = v; return 0; }
SET(hmirror) SET(vflip) SET(brightness) SET(contrast) SET(sharpness) SET(denoise) SET(ae_level) SET(aec2)
static int saturation(sensor_t*, int v) { last["saturation"] = v; colour_order = ++order; return 0; }
static int effect(sensor_t*, int v) { last["effect"] = v; effect_order = ++order; return 0; }
static int ceiling(sensor_t*, gainceiling_t v) { last["ceiling"] = v; return 0; }
static int set_reg(sensor_t*, int r, int m, int v) { assert(v >= 0 && v <= 255); reg[r] = v & m; return 0; }
static int get_reg(sensor_t*, int r, int) { return reg[r] << 8 | reg[r + 1]; }

int main() {
  sensor_t s = {hmirror, vflip, brightness, contrast, saturation, sharpness, denoise, effect, ae_level, aec2, ceiling, get_reg, set_reg};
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
  // OV2640: smaller range, and black and white is set after the colour, which would undo it.
  cam_apply(&s, cam_module(OV2640_PID), CamLook{2, 2, -2, 0, 0, 0, 0}, false, &day);
  assert(at("saturation") == -2 && at("effect") == 2 && effect_order > colour_order);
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
