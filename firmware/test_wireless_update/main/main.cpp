// Runs the real update code and the sketch's real clean-start code in the QEMU emulator, with a wired network in
// place of Wi-Fi. T_MODE: 0 = works, 1 = crashes after 3 s, 2 = never gets a picture, 3 = gets no network. See run_test.py.
#include "esp_app_desc.h"
#include "esp_eth.h"
#include "esp_event.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_partition.h"
#include "nvs_flash.h"
#include "rom/crc.h"
#define WU_TRIAL_MS 15000
#define PR_SILENT_S 12       // the emulated board needs 5 s to get its address
#define PR_TEST_HEADER "X-From"
#include "pairing.h"
#include "restart_log.h"
#include "wireless_update.h"

static struct { template <class... A> void printf(const char* f, A... a) { ::printf(f, a...); } void println(const char* s) { puts(s); } } Serial;
#include "clean.inc"

static void stop_camera() { puts("camera stopped"); }
static void trouble(char* out, size_t n) { strlcpy(out, T_MODE == 3 ? "no Wi-Fi, reason 201, -81 dBm" : "", n); }
static bool healthy() { return T_MODE != 2 && esp_timer_get_time() > 2000000; }

// "wifi" stands for the saved Wi-Fi: set once by the test, must survive updates and vanish after a USB upload.
// "?ns=board&key=name" reads another saved text, for ../test_starter.
static esp_err_t saved(httpd_req_t* req) {
  nvs_handle_t h; char v[40] = "", q[48], ns[16] = "wifi", key[16] = "ssid"; size_t n = sizeof(v);
  if (httpd_req_get_url_query_str(req, q, sizeof(q)) == ESP_OK) { httpd_query_key_value(q, "ns", ns, sizeof(ns)); httpd_query_key_value(q, "key", key, sizeof(key)); }
  if (nvs_open(ns, NVS_READWRITE, &h) == ESP_OK) {
    if (req->method == HTTP_POST) { nvs_set_str(h, "ssid", "home"); nvs_commit(h); }
    nvs_get_str(h, key, v, &n); nvs_close(h);
  }
  return httpd_resp_sendstr(req, v);
}
static esp_err_t info(httpd_req_t* req) { return httpd_resp_sendstr(req, pr_info(req)); }
static esp_err_t reboot(httpd_req_t* req) { httpd_resp_sendstr(req, "ok"); wu_restart_soon("test"); return ESP_OK; }

extern "C" void app_main() {
  puts(WU_FILE_TAG(T_BOARD, T_VERSION));
  nvs_flash_init();
  clean_after_upload();
  static char id[24]; uint8_t mac[6];
  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  snprintf(id, sizeof(id), "esp32cam-%02x%02x%02x", mac[3], mac[4], mac[5]);
  static const WirelessUpdate update = {T_BOARD, T_VERSION, id, from_pi, stop_camera, healthy, false, rl_restart, trouble};
  wu_begin(update);
  rl_begin();
  pr_begin(nullptr);
  esp_netif_init(); esp_event_loop_create_default();
  esp_netif_config_t nc = ESP_NETIF_DEFAULT_ETH();
  esp_netif_t* nif = esp_netif_new(&nc);
  eth_mac_config_t mc = ETH_MAC_DEFAULT_CONFIG(); eth_phy_config_t pc = ETH_PHY_DEFAULT_CONFIG();
  pc.autonego_timeout_ms = 100; pc.phy_addr = 1; pc.reset_gpio_num = -1;
  esp_eth_config_t ec = ETH_DEFAULT_CONFIG(esp_eth_mac_new_openeth(&mc), esp_eth_phy_new_generic(&pc));
  esp_eth_handle_t eth = NULL;
  ESP_ERROR_CHECK(esp_eth_driver_install(&ec, &eth));
  ESP_ERROR_CHECK(esp_netif_attach(nif, esp_eth_new_netif_glue(eth)));
  if (T_MODE != 3) ESP_ERROR_CHECK(esp_eth_start(eth));
  httpd_config_t c = HTTPD_DEFAULT_CONFIG(); c.stack_size = 6144; c.max_uri_handlers = 12; c.max_open_sockets = 3; c.lru_purge_enable = true;
  httpd_handle_t s = NULL; ESP_ERROR_CHECK(httpd_start(&s, &c));
  wu_register(s);
  pr_register(s);
  httpd_uri_t i = {"/info", HTTP_GET, info, NULL}; httpd_register_uri_handler(s, &i);
  httpd_uri_t a = {"/saved", HTTP_GET, saved, NULL}, b = {"/saved", HTTP_POST, saved, NULL}, r = {"/reboot", HTTP_POST, reboot, NULL};
  httpd_register_uri_handler(s, &a); httpd_register_uri_handler(s, &b); httpd_register_uri_handler(s, &r);
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(500));
    if (T_MODE == 1 && esp_timer_get_time() > 3000000) abort();
    wu_poll();
  }
}
