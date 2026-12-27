// Just enough of Espressif's esp_camera.h for test.cpp.
#pragma once
#include <stdint.h>
enum { OV2640_PID = 0x26, OV3660_PID = 0x3660, OV5640_PID = 0x5640, GC2145_PID = 0x2145 };
enum gainceiling_t { GAINCEILING_2X, GAINCEILING_4X, GAINCEILING_8X, GAINCEILING_16X, GAINCEILING_32X, GAINCEILING_64X };
struct sensor_t {
  int (*set_hmirror)(sensor_t*, int), (*set_vflip)(sensor_t*, int), (*set_brightness)(sensor_t*, int), (*set_contrast)(sensor_t*, int);
  int (*set_saturation)(sensor_t*, int), (*set_sharpness)(sensor_t*, int), (*set_denoise)(sensor_t*, int), (*set_special_effect)(sensor_t*, int);
  int (*set_ae_level)(sensor_t*, int), (*set_aec2)(sensor_t*, int), (*set_gainceiling)(sensor_t*, gainceiling_t);
  int (*get_reg)(sensor_t*, int, int), (*set_reg)(sensor_t*, int, int, int), (*set_quality)(sensor_t*, int);
  struct { int quality; } status;
  uint8_t slv_addr;
};
struct camera_config_t {
  int pin_pwdn, pin_reset, pin_xclk, pin_sccb_sda, pin_sccb_scl, pin_d7, pin_d6, pin_d5, pin_d4, pin_d3, pin_d2, pin_d1, pin_d0, pin_vsync, pin_href, pin_pclk;
};
