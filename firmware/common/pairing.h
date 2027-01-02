// Which Pi the camera belongs to. Shared by both camera firmwares.
//
//   GET /pair?port=N   the caller becomes the paired Pi, N is the port of its hub. The paired Pi may call it at any time.
//                      &app=M: the port of its camera page, which takes the check-ins (checkin.h); 8092 if never given.
//                      Another address is accepted only when the paired Pi has not been heard for a minute, so a Pi that got
//                      a new address finds its camera again, and nobody takes the camera away while the Pi is there.
//                      Otherwise 409 with wait_s, the seconds the paired Pi would still have to stay silent.
//
// The pairing is kept in NVS, namespace "pair" (ip, port, app), as the first firmwares did. The minute has to be shorter than
// WN_TRIAL_MS in wifi_networks.h: behind another router the Pi may arrive from another address.
//
// The master copy is firmware/common/pairing.h: run tools/sync_wireless_update.sh after changing it.
#pragma once
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "esp_http_server.h"
#include "esp_timer.h"
#include "lwip/sockets.h"
#include "nvs.h"

#ifndef PR_SILENT_S
#define PR_SILENT_S 60
#endif

static portMUX_TYPE pr_mux = portMUX_INITIALIZER_UNLOCKED;
static char pr_ip[16] = "";               // the paired Pi, "" = none
static int  pr_port = 0;
static volatile int pr_app = 8092;
static volatile uint32_t pr_heard_s = 0;           // when it was last heard, in seconds since the start
static void (*pr_seen)(void) = nullptr;   // called at each of its requests

static uint32_t pr_now() { return (uint32_t)(esp_timer_get_time() / 1000000); }

// The paired Pi. False = none.
static bool pr_get(char* ip, size_t n, int* port) {
  portENTER_CRITICAL(&pr_mux);
  strlcpy(ip, pr_ip, n); *port = pr_port;
  portEXIT_CRITICAL(&pr_mux);
  return ip[0] != 0;
}
static bool pr_paired() { char ip[16]; int port; return pr_get(ip, sizeof(ip), &port); }

// Notes that `who` was heard. True if that is the paired Pi. A running stream calls this for every picture that got out.
static bool pr_heard(const char* who) {
  portENTER_CRITICAL(&pr_mux);
  const bool pi = pr_ip[0] && !strcmp(pr_ip, who);
  if (pi) pr_heard_s = pr_now();
  portEXIT_CRITICAL(&pr_mux);
  return pi;
}

// The caller's address. IPv4 also when the connection came in as IPv6.
static bool pr_peer(httpd_req_t* req, char* out, size_t n) {
#ifdef PR_TEST_HEADER
  if (httpd_req_get_hdr_value_str(req, PR_TEST_HEADER, out, n) == ESP_OK) return true;       // only for tests
#endif
  struct sockaddr_in6 a; socklen_t len = sizeof(a);
  if (getpeername(httpd_req_to_sockfd(req), (struct sockaddr*)&a, &len)) return false;
  const uint8_t* b = a.sin6_family == AF_INET6 ? (const uint8_t*)&a.sin6_addr + 12 : (const uint8_t*)&((struct sockaddr_in*)&a)->sin_addr;
  snprintf(out, n, "%u.%u.%u.%u", b[0], b[1], b[2], b[3]);
  return true;
}

// True for the paired Pi, and for everybody while the camera is not paired yet.
static bool from_pi(httpd_req_t* req) {
  char who[16];
  if (!pr_paired()) return true;
  if (!pr_peer(req, who, sizeof(who)) || !pr_heard(who)) return false;
  if (pr_seen) pr_seen();
  return true;
}

// For /info: is the caller the paired Pi?
static const char* pr_info(httpd_req_t* req) { return !pr_paired() ? "none" : from_pi(req) ? "you" : "other"; }

// Seconds until `who` may become the paired Pi, 0 = now.
static int pr_wait(const char* who) {
  portENTER_CRITICAL(&pr_mux);
  const uint32_t silent = pr_now() - pr_heard_s;
  const int wait = !pr_ip[0] || !strcmp(pr_ip, who) || silent >= PR_SILENT_S ? 0 : PR_SILENT_S - (int)silent;
  portEXIT_CRITICAL(&pr_mux);
  return wait;
}

static esp_err_t pr_handler(httpd_req_t* req) {
  char who[16], cur[16], q[64], v[8], j[96]; int port;
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  if (!pr_peer(req, who, sizeof(who))) { httpd_resp_send_500(req); return ESP_FAIL; }
  if (const int wait = pr_wait(who)) {
    snprintf(j, sizeof(j), "{\"ok\":false,\"error\":\"paired with another Pi\",\"wait_s\":%d}", wait);
    httpd_resp_set_status(req, "409 Conflict");
    return httpd_resp_sendstr(req, j);
  }
  pr_get(cur, sizeof(cur), &port);
  if (httpd_req_get_url_query_str(req, q, sizeof(q)) != ESP_OK) q[0] = 0;
  const auto number = [&](const char* key, int other) {
    const int n = httpd_query_key_value(q, key, v, sizeof(v)) == ESP_OK ? atoi(v) : 0;
    return n < 1 || n > 65535 ? other : n;
  };
  const int want = number("port", port ? port : 8080), app = number("app", pr_app);
  if (strcmp(cur, who) || want != port || app != pr_app) {
    pr_app = app;
    portENTER_CRITICAL(&pr_mux);
    strlcpy(pr_ip, who, sizeof(pr_ip)); pr_port = want;
    portEXIT_CRITICAL(&pr_mux);
    nvs_handle_t h;
    if (nvs_open("pair", NVS_READWRITE, &h) == ESP_OK) {
      nvs_set_str(h, "ip", who); nvs_set_i32(h, "port", want); nvs_set_i32(h, "app", app);
      nvs_commit(h); nvs_close(h);
    }
    printf("paired with the Pi %s:%d\n", who, want);
  }
  pr_heard(who);
  if (pr_seen) pr_seen();
  return httpd_resp_sendstr(req, "{\"ok\":true,\"pair\":\"you\"}");
}

// Once, after NVS is ready. seen() is called at each request of the paired Pi.
static void pr_begin(void (*seen)(void)) {
  nvs_handle_t h; char ip[40] = ""; size_t n = sizeof(ip); int32_t port = 0, app = 0;
  pr_seen = seen;
  if (nvs_open("pair", NVS_READONLY, &h) != ESP_OK) return;
  if (nvs_get_str(h, "ip", ip, &n) != ESP_OK || strlen(ip) >= sizeof(pr_ip)) ip[0] = 0;
  if (nvs_get_i32(h, "port", &port) != ESP_OK || port < 1 || port > 65535) port = 8080;
  if (nvs_get_i32(h, "app", &app) == ESP_OK && app > 0 && app < 65536) pr_app = app;
  nvs_close(h);
  strlcpy(pr_ip, ip, sizeof(pr_ip)); pr_port = ip[0] ? port : 0;
}

// Uses 1 handler.
static void pr_register(httpd_handle_t server) {
  static const httpd_uri_t u = {"/pair", HTTP_GET, pr_handler, NULL};
  httpd_register_uri_handler(server, &u);
}
