// The real starter in the QEMU emulator, with a wired network in place of Wi-Fi and a simulated camera:
//   wiring 2 (M5Stack camera) works, wiring 3 answers but sends no picture, the others don't answer.
#include <Arduino.h>
#include "esp_eth.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_camera.h"

static bool test_network() {
  esp_netif_init(); esp_event_loop_create_default();
  esp_netif_config_t nc = ESP_NETIF_DEFAULT_ETH();
  esp_netif_t* nif = esp_netif_new(&nc);
  eth_mac_config_t mc = ETH_MAC_DEFAULT_CONFIG(); eth_phy_config_t pc = ETH_PHY_DEFAULT_CONFIG();
  pc.autonego_timeout_ms = 100; pc.phy_addr = 1; pc.reset_gpio_num = -1;
  esp_eth_config_t ec = ETH_DEFAULT_CONFIG(esp_eth_mac_new_openeth(&mc), esp_eth_phy_new_generic(&pc));
  esp_eth_handle_t eth = NULL;
  ESP_ERROR_CHECK(esp_eth_driver_install(&ec, &eth));
  ESP_ERROR_CHECK(esp_netif_attach(nif, esp_eth_new_netif_glue(eth)));
  ESP_ERROR_CHECK(esp_eth_start(eth));
  return true;
}
#define STARTER_NETWORK test_network
#include "starter.h"

static int f_sda = -1;
static sensor_t f_sensor;
static uint8_t f_jpg[] = {0xFF, 0xD8, 'p', 'i', 'c', 't', 'u', 'r', 'e', 0xFF, 0xD9};
static camera_fb_t f_fb;
esp_err_t esp_camera_init(const camera_config_t* c) {
  f_sda = c->pin_sccb_sda;
  if ((f_sda != 25 && f_sda != 22) || c->pin_sccb_scl != 23) return ESP_ERR_NOT_FOUND;
  f_sensor.id.PID = OV3660_PID;
  return ESP_OK;
}
esp_err_t esp_camera_deinit() { f_sda = -1; return ESP_OK; }
camera_fb_t* esp_camera_fb_get() {
  if (f_sda != 25) return NULL;
  f_jpg[2]++;                            // every picture is different
  f_fb.buf = f_jpg; f_fb.len = sizeof(f_jpg); f_fb.width = 800; f_fb.height = 600;
  return &f_fb;
}
void esp_camera_fb_return(camera_fb_t*) {}
sensor_t* esp_camera_sensor_get() { return &f_sensor; }
camera_sensor_info_t* esp_camera_sensor_get_info(sensor_id_t*) { static camera_sensor_info_t i = {}; i.name = "OV3660"; return &i; }
bool frame2jpg(camera_fb_t*, uint8_t, uint8_t**, size_t*) { return false; }
