// Runs the real check-in, pairing, restart log and network code in the QEMU emulator. A wired network takes the place of
// Wi-Fi: the pretended radio finds two networks, and both lead to the same cable. See run_test.py. The emulator forgets
// the memory that survives a restart, so ../test_restart_log checks that "did" does.
#include "esp_eth.h"
#include "esp_event.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "nvs_flash.h"
#define PR_SILENT_S 12
#define PR_TEST_HEADER "X-From"        // the test says who is calling
#include "checkin.h"

static volatile bool updating = false, g_ip = false;
static volatile uint32_t captured = 0, sent = 0, waited = 0;
static volatile int streams = 0;
static char on_net[33] = ""; static uint32_t join_at = 0;

static uint32_t ms() { return esp_timer_get_time() / 1000; }
static void join(const WnNet& n, const WnSeen*) { strlcpy(on_net, n.ssid, sizeof(on_net)); join_at = ms() + 700; }
static int scanned(WnSeen* out, int) {
  for (int i = 0; i < 2; i++) { out[i] = {}; strcpy(out[i].ssid, i ? "Upstairs" : "Home"); out[i].rssi = -50 - i * 10; out[i].channel = i ? 11 : 2; }
  return 2;
}
static bool link_now(WnLink* l) { *l = {}; const bool up = !strcmp(on_net, "Upstairs"); l->rssi = up ? -60 : -50; l->channel = up ? 11 : 2; return true; }

// /test: numbers about the test itself. /pretend?sent=1 a picture leaves for the Pi, ?updating=0|1, ?frames=N
static esp_err_t about(httpd_req_t* req) {
  char j[480];
  snprintf(j, sizeof(j), "{\"up_ms\":%u,\"net\":\"%s\",\"ok\":%u,\"failed\":%u,\"did\":%u,\"fails\":%u,\"lost\":%u,\"why\":\"%s\",\"last\":\"%s\",\"free\":%u,\"stack\":%u}",
           (unsigned)ms(), on_net, (unsigned)ci.ok, (unsigned)ci.failed, (unsigned)ci_kept.did, (unsigned)ci_kept.fails, (unsigned)ci.lost, rl_why, rl_last,
           (unsigned)esp_get_free_heap_size(), (unsigned)uxTaskGetStackHighWaterMark(xTaskGetHandle("checkin")));
  return httpd_resp_sendstr(req, j);
}
static esp_err_t pretend(httpd_req_t* req) {
  char q[48] = "", v[8];
  httpd_req_get_url_query_str(req, q, sizeof(q));
  if (httpd_query_key_value(q, "sent", v, sizeof(v)) == ESP_OK) { ci_sent(); sent = sent + 1; }
  if (httpd_query_key_value(q, "frames", v, sizeof(v)) == ESP_OK) { captured = captured + atoi(v); waited = waited + 1000000; streams = 1; }
  if (httpd_query_key_value(q, "updating", v, sizeof(v)) == ESP_OK) updating = atoi(v);
  return httpd_resp_sendstr(req, "ok");
}

// The stream servers of both cameras end a stream with shutdown() from another task, while send() waits for a Pi that
// takes nothing. On a server of its own, as there.
static volatile int stream_fd = -1; static volatile uint32_t ended_ms = 0, block_ms = 0;      // block_ms = when this send() began
static esp_err_t stream(httpd_req_t* req) {
  static char block[2000];
  const int fd = httpd_req_to_sockfd(req);
  stream_fd = fd;
  do block_ms = ms(); while (send(fd, block, sizeof(block), 0) > 0);
  stream_fd = -1; ended_ms = ms();
  return ESP_FAIL;
}
static esp_err_t cut(httpd_req_t* req) {
  const uint32_t t0 = ms(), stuck = t0 - block_ms; const int fd = stream_fd; char j[60];
  ended_ms = 0;
  if (fd >= 0) shutdown(fd, SHUT_RDWR);
  const uint32_t t1 = ms();
  for (int i = 0; i < 300 && !ended_ms; i++) vTaskDelay(pdMS_TO_TICKS(10));
  snprintf(j, sizeof(j), "[%d,%u,%d]", fd < 0 ? -1 : (int)stuck, (unsigned)(t1 - t0), ended_ms ? (int)(ended_ms - t0) : -1);
  return httpd_resp_sendstr(req, j);
}

extern "C" void app_main() {
  nvs_flash_init();
  static const WirelessUpdate update = {"testcam", "test-1", "esp32cam-000000", from_pi, [] {}, [] { return true; }, false, rl_restart, wn_trouble};
  wu_begin(update);
  rl_begin();
  pr_begin(wn_pi_seen);
  esp_netif_init(); esp_event_loop_create_default();
  esp_netif_config_t nc = ESP_NETIF_DEFAULT_ETH();
  esp_netif_t* nif = esp_netif_new(&nc);
  eth_mac_config_t mc = ETH_MAC_DEFAULT_CONFIG(); eth_phy_config_t pc = ETH_PHY_DEFAULT_CONFIG();
  pc.autonego_timeout_ms = 100; pc.phy_addr = 1; pc.reset_gpio_num = -1;
  esp_eth_config_t ec = ETH_DEFAULT_CONFIG(esp_eth_mac_new_openeth(&mc), esp_eth_phy_new_generic(&pc));
  esp_eth_handle_t eth = NULL;
  ESP_ERROR_CHECK(esp_eth_driver_install(&ec, &eth));
  ESP_ERROR_CHECK(esp_netif_attach(nif, esp_eth_new_netif_glue(eth)));
  esp_event_handler_register(IP_EVENT, IP_EVENT_ETH_GOT_IP, [](void*, esp_event_base_t, int32_t, void*) { g_ip = true; }, nullptr);
  ESP_ERROR_CHECK(esp_eth_start(eth));
  wn_begin({join, [] {}, [] { return true; }, scanned, link_now, pr_paired, [] { return wu_trial || updating; }}, "esp32cam-000000");
  if (!wn.n) { wn_command("do=scan"); wn.state = WN_ON; wn_command("do=add&ssid=Home&pass=password-a"); wn_command("do=add&ssid=Upstairs&pass=password-b"); wn.state = WN_IDLE; }
  httpd_config_t c = HTTPD_DEFAULT_CONFIG(); c.stack_size = 6144; c.max_uri_handlers = 12; c.max_open_sockets = 3; c.lru_purge_enable = true;
  httpd_handle_t s = NULL; ESP_ERROR_CHECK(httpd_start(&s, &c));
  wu_register(s); pr_register(s); wn_register(s, from_pi);
  static const httpd_uri_t a = {"/test", HTTP_GET, about, NULL}, b = {"/pretend", HTTP_GET, pretend, NULL};
  static const httpd_uri_t d = {"/cut", HTTP_GET, cut, NULL}, e = {"/stream", HTTP_GET, stream, NULL};
  httpd_register_uri_handler(s, &a); httpd_register_uri_handler(s, &b); httpd_register_uri_handler(s, &d);
  httpd_config_t c2 = HTTPD_DEFAULT_CONFIG(); c2.server_port = 81; c2.ctrl_port = 32769; c2.max_open_sockets = 3; c2.send_wait_timeout = 10;
  httpd_handle_t s2 = NULL; ESP_ERROR_CHECK(httpd_start(&s2, &c2)); httpd_register_uri_handler(s2, &e);
  ci_begin({"esp32cam-000000", "test-1", [](CiNumbers* n) { *n = {captured, sent, waited, streams}; }, [] { return (bool)updating; }});
  xTaskCreate([](void*) { for (;;) { vTaskDelay(pdMS_TO_TICKS(100)); ci_poll(); } }, "checkin", 4608, NULL, 2, NULL);
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(50));
    rl_tick(ms() / 1000);
    if (join_at && g_ip && ms() > join_at) { join_at = 0; wn_on_ip(); }
    wn_tick(ms());
    ci_tick(ms());
  }
}
