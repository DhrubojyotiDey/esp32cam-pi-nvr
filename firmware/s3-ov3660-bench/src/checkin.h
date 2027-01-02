// The camera reports to its Pi and takes the Pi's orders. Shared by both camera firmwares.
//
//   Every 10 s:  POST http://<paired Pi>:<app>/api/v2/checkin   (app: see pairing.h)
//     {"id","fw","up_s","rssi","channel","streams","sent_age_s","fps_camera","fps_sent","send_wait","why","did"}
//     why = why the firmware itself restarted the board the last time, did = number of the last order carried out,
//     err = why that one was not possible (only then), trial = a new version is on trial (only then)
//   Every 3 s in the first minute on a network, while the Pi gets no pictures, and while the Pi does not answer.
//   Answer: {"ok":true,"picture_age_s":3,"do":{"n":7,"cmd":"reconnect"}}, "do" only if there is an order:
//     reconnect        look around and join the best saved network again. Ends the stream
//     restart          as POST /restart
//     use, "ssid":..   move to this saved network, as POST /wifi do=use
//     auto             choose the network by itself again, as POST /wifi do=auto
//   Each n is carried out once. "did" survives a restart by the firmware, or "restart" would be carried out for ever.
//
// WITHOUT CONTACT the camera looks for its Pi by itself and never gives up: after 30 s it joins the Wi-Fi again, after 90 s
// it tries the other saved networks, a minute each, and begins again every 5 minutes. It restarts after 5 minutes, then
// after 10, 20 and 30, so that a Pi that is switched off does not cause endless restarts.
// Contact is a stream that gets out, a request of the Pi, or the Pi's computer taking the connection or refusing it: then
// the network is fine and only the program is missing, as with a Pi that does not know check-ins yet (404).
// Nothing of this happens while new firmware is on trial or a move to another network is being checked.
//
// The master copy is firmware/common/checkin.h: run tools/sync_wireless_update.sh after changing it.
// firmware/test_wifi_networks runs the orders and the search in a pretend home, firmware/test_checkin the requests.
#pragma once
#include "wifi_networks.h"
#ifndef CI_NO_HTTP
#include <errno.h>
#include <fcntl.h>
#include "esp_attr.h"
#include "esp_heap_caps.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "lwip/sockets.h"
#include "pairing.h"
#include "restart_log.h"
#include "wireless_update.h"
#endif

#ifndef CI_EVERY_MS
#define CI_EVERY_MS   10000
#endif
#define CI_SOON_MS    3000
#define CI_NEW_MS     60000          // so long after joining a network it asks every CI_SOON_MS
#define CI_OLD_PI_MS  60000          // pause when the Pi does not know check-ins
#define CI_TIMEOUT_MS 4000
#define CI_ROUND_S    300

struct CiNumbers { uint32_t captured, sent, wait_us; int streams; };      // totals since the start
struct CheckIn {
  const char* id;
  const char* version;
  void (*numbers)(CiNumbers* out);
  bool (*pause)(void);               // true while an update is being received
};

static CheckIn ci_cfg;
static struct {
  volatile bool failing, contact;    // the last check-in did not reach the Pi; the Pi was reached since the last ci_tick
  volatile uint32_t contact_ms, sent_ms; volatile bool sent;
  uint32_t ticked, lost, heard;      // lost = seconds without contact while on Wi-Fi
  uint32_t ok, failed;               // check-ins
  const char* err;                   // why the last order was not possible
} ci;
RTC_NOINIT_ATTR static struct { uint32_t did, fails, check; } ci_kept;    // survives a restart; fails = restarts without contact in a row

static uint32_t ci_sum() { return ~(ci_kept.did * 31 + ci_kept.fails) ^ 0x43484B31; }
static void ci_keep(uint32_t did, uint32_t fails) { ci_kept.did = did; ci_kept.fails = fails; ci_kept.check = ci_sum(); }
static void ci_recall(bool power_on) { if (power_on || ci_kept.check != ci_sum()) ci_keep(0, 0); }      // at the start

// ---- without contact ----
enum CiStep { CI_WAIT, CI_RECONNECT, CI_ELSEWHERE, CI_RESTART };
static CiStep ci_ladder(uint32_t lost, int nets, uint32_t fails) {        // asked once for each second without contact
  static const uint16_t restart[] = {300, 600, 1200, 1800};
  if (lost >= restart[fails < 3 ? fails : 3]) return CI_RESTART;
  const int t = lost % CI_ROUND_S;
  if (t == 30) return CI_RECONNECT;
  return t >= 90 && (t - 90) % 60 == 0 && (t - 90) / 60 < nets - 1 ? CI_ELSEWHERE : CI_WAIT;
}

// From the task that also calls wn_tick(), at least once a second.
static void ci_tick(uint32_t ms) {
  if (ms - ci.ticked < 1000) return;
  ci.ticked = ms;
  const uint32_t heard = pr_heard_s;
  if (ci.contact || heard != ci.heard) {
    ci.contact = false; ci.heard = heard; ci.contact_ms = ms; ci.lost = 0;
    if (ci_kept.fails) ci_keep(ci_kept.did, 0);
    return;
  }
  if (!ci.failing || !pr_paired() || ci_cfg.pause() || wu_trial) { ci.lost = 0; return; }
  if (!wn_is_online() || wn.trial) return;                                // wifi_networks.h is at work
  if (!ci.lost) ci.lost = ms - ci.contact_ms < 20000 ? (ms - ci.contact_ms) / 1000 : 20;
  const CiStep step = ci_ladder(++ci.lost, wn.n, ci_kept.fails);
  if (step == CI_RESTART) { ci_keep(ci_kept.did, ci_kept.fails + 1); rl_restart("no contact with the Pi"); return; }
  if (step != CI_WAIT) printf("no contact with the Pi for %u s: %s\n", (unsigned)ci.lost, step == CI_RECONNECT ? "joining again" : "trying another network");
  if (step == CI_RECONNECT) wn_reconnect();
  if (step == CI_ELSEWHERE) wn_elsewhere();
}

// ---- the answer ----
static const char* ci_space(const char* p) { while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++; return p; }
static const char* ci_text_end(const char* p) {         // p = the opening quote; returns what follows the closing one
  for (p++; *p && *p != '"'; p++) if (*p == '\\' && !*++p) return NULL;
  return *p ? p + 1 : NULL;
}
static const char* ci_skip(const char* p) {             // past one value, NULL = not JSON
  int depth = 0;
  do {
    p = ci_space(p);
    if (!*p) return NULL;
    if (*p == '"') { if (!(p = ci_text_end(p))) return NULL; }
    else if (*p == '{' || *p == '[') { depth++; p++; }
    else if (*p == '}' || *p == ']') { if (--depth < 0) return NULL; p++; }
    else if (*p == ',' || *p == ':') { if (!depth) return NULL; p++; }
    else while (*p && !strchr(",:{}[]\" \t\r\n", *p)) p++;
  } while (depth);
  return p;
}
static const char* ci_find(const char* p, const char* key) {              // the value of a key of this object, NULL = none
  p = ci_space(p);
  if (*p != '{') return NULL;
  for (p = ci_space(p + 1); *p == '"'; p = ci_space(p + 1)) {
    const char* name = p + 1;
    if (!(p = ci_text_end(p))) return NULL;
    const bool here = (size_t)(p - 1 - name) == strlen(key) && !strncmp(name, key, strlen(key));
    p = ci_space(p);
    if (*p != ':') return NULL;
    p = ci_space(p + 1);
    if (here) return p;
    if (!(p = ci_skip(p))) return NULL;
    p = ci_space(p);
    if (*p != ',') return NULL;
  }
  return NULL;
}
static bool ci_hex4(const char* p, uint32_t* v) {
  *v = 0;
  for (int i = 0; i < 4; i++) {
    const char c = p[i], l = c | 0x20;
    if (!(c >= '0' && c <= '9') && !(l >= 'a' && l <= 'f')) return false;
    *v = *v << 4 | (c <= '9' ? c - '0' : l - 'a' + 10);
  }
  return true;
}
static bool ci_text(const char* p, char* out, size_t max) {               // false = no text, damaged or too long
  size_t n = 0;
  if (!p || *p != '"') return false;
  for (p++; *p != '"'; p++) {
    char c[5] = {*p}; size_t k = 1;
    if (!*p) return false;
    if (*p == '\\') {
      static const char from[] = "\"\\/bfnrt", to[] = "\"\\/\b\f\n\r\t";
      const char* e;
      if (*++p == 'u') {
        uint32_t v, low;
        if (!ci_hex4(p + 1, &v)) return false;
        p += 4;
        if (v >= 0xD800 && v < 0xDC00) {
          if (p[1] != '\\' || p[2] != 'u' || !ci_hex4(p + 3, &low) || low < 0xDC00 || low > 0xDFFF) return false;
          v = 0x10000 + ((v - 0xD800) << 10) + (low - 0xDC00); p += 6;
        }
        if (!v || (v >= 0xDC00 && v <= 0xDFFF)) return false;
        k = v < 0x80 ? 1 : v < 0x800 ? 2 : v < 0x10000 ? 3 : 4;
        for (size_t i = k; i-- > 1; v >>= 6) c[i] = 0x80 | (v & 0x3F);
        c[0] = k == 1 ? v : (0xF00 >> k & 0xFF) | v;
      } else if (*p && (e = strchr(from, *p))) c[0] = to[e - from];
      else return false;
    }
    if (n + k >= max) return false;
    memcpy(out + n, c, k); n += k;
  }
  out[n] = 0;
  return true;
}

// Carries out the order in the answer, if there is a new one. An order that has to wait is left for the next check-in.
static void ci_order(const char* answer) {
  const char* o = ci_find(answer, "do");
  const char* number = o ? ci_find(o, "n") : NULL;
  char cmd[12], ssid[33];
  if (!number || !ci_text(ci_find(o, "cmd"), cmd, sizeof(cmd))) return;
  const uint32_t n = strtoul(number, NULL, 10);
  if (!n || n == ci_kept.did || wu_trial || ci_cfg.pause()) return;
  const char* err = NULL;
  if (!strcmp(cmd, "restart")) {
    ci_keep(n, ci_kept.fails);
    printf("order %u of the Pi: restart\n", (unsigned)n);
    if (!wu_restarting) wu_restart_soon("asked by the Pi");
    return;
  }
  if (wn_busy()) return;
  if (!strcmp(cmd, "reconnect")) wn_reconnect();
  else if (!strcmp(cmd, "auto")) err = wn_command("do=auto");
  else if (!strcmp(cmd, "use")) {
    char body[12 + 32 * 3 + 1];
    if (!ci_text(ci_find(o, "ssid"), ssid, sizeof(ssid)) || !ssid[0]) err = "The name of the network is missing or too long";
    else {
      size_t k = strlcpy(body, "do=use&ssid=", sizeof(body));
      for (const char* p = ssid; *p; p++) k += snprintf(body + k, sizeof(body) - k, "%%%02X", (uint8_t)*p);
      err = wn_command(body);
    }
  } else err = "This firmware does not know this order";
  ci.err = err;
  ci_keep(n, ci_kept.fails);
  printf("order %u of the Pi: %s%s%s\n", (unsigned)n, cmd, err ? ", not possible: " : "", err ? err : "");
}

#ifndef CI_NO_HTTP
// ---- the request ----
static void ci_sent() { ci.sent_ms = esp_timer_get_time() / 1000; ci.sent = true; }       // a picture has left for the paired Pi

static bool ci_ready(int fd, bool write, int64_t until) {
  const int64_t left = until - esp_timer_get_time();
  if (left <= 0) return false;
  fd_set set; FD_ZERO(&set); FD_SET(fd, &set);
  struct timeval t = {(time_t)(left / 1000000), (suseconds_t)(left % 1000000)};
  return select(fd + 1, write ? NULL : &set, write ? &set : NULL, NULL, &t) > 0;
}

static char* ci_buf = NULL;                             // request and answer, in PSRAM: internal memory is scarce on both boards
static const size_t CI_BUF = 1200;

// Posts JSON to the paired Pi and waits for the answer. Returns its status, 0 = the Pi's computer is there but gave no proper
// answer, -1 = nobody there. Small on purpose: no task, no library, next to no internal memory. Only one task may use it.
static int ci_post(const char* ip, int port, const char* path, const char* json, int timeout_ms, const char** answer) {
  struct sockaddr_in to = {};
  to.sin_family = AF_INET; to.sin_port = htons(port);
  if (!ci_buf || inet_pton(AF_INET, ip, &to.sin_addr) != 1) return -1;
  const int size = snprintf(ci_buf, CI_BUF, "POST %s HTTP/1.0\r\nHost: %s:%d\r\nContent-Type: application/json\r\nContent-Length: %u\r\nConnection: close\r\n\r\n%s",
                            path, ip, port, (unsigned)strlen(json), json);
  if (size >= (int)CI_BUF) return -1;
  const int fd = socket(AF_INET, SOCK_STREAM, 0);
  if (fd < 0) return -1;                                // none left for minutes: then a restart is the cure
  const int64_t until = esp_timer_get_time() + timeout_ms * 1000LL;
  int status = -1, e = 0; socklen_t el = sizeof(e);
  fcntl(fd, F_SETFL, O_NONBLOCK);
  if (connect(fd, (struct sockaddr*)&to, sizeof(to)) && errno != EINPROGRESS) e = errno;
  else if (!ci_ready(fd, true, until) || getsockopt(fd, SOL_SOCKET, SO_ERROR, &e, &el)) e = ETIMEDOUT;
  if (!e || e == ECONNREFUSED || e == ECONNRESET) status = 0;             // lwIP says "reset" when a port is closed
  if (!e) {
    int at = 0;
    while (at < size && ci_ready(fd, true, until)) {
      const int k = send(fd, ci_buf + at, size - at, 0);
      if (k <= 0) break;
      at += k;
    }
    size_t n = 0, want = CI_BUF;                        // until the Pi closes, or the announced length is there
    ci_buf[0] = 0;
    while (at == size && n + 1 < CI_BUF && n < want && ci_ready(fd, false, until)) {
      const int k = recv(fd, ci_buf + n, CI_BUF - 1 - n, 0);
      if (k <= 0) break;
      n += k; ci_buf[n] = 0;
      const char* end = strstr(ci_buf, "\r\n\r\n");
      const char* len = end ? strcasestr(ci_buf, "\r\ncontent-length:") : NULL;
      if (len && len < end) want = end + 4 - ci_buf + strtoul(len + 17, NULL, 10);
    }
    const char* end = strstr(ci_buf, "\r\n\r\n");
    if (end && !strncmp(ci_buf, "HTTP/1.", 7)) { status = atoi(ci_buf + 8); *answer = end + 4; }
  }
  close(fd);
  return status;
}

static uint32_t ci_ask(uint32_t joined_ms) {            // one check-in; returns the pause until the next, in ms
  static CiNumbers before; static int64_t before_us = 0;
  char ip[16], more[120] = ""; int port;
  if (!pr_get(ip, sizeof(ip), &port)) return CI_SOON_MS;
  CiNumbers now = {};
  ci_cfg.numbers(&now);
  const int64_t us = esp_timer_get_time();
  const float s = (us - before_us) / 1e6f;
  const int age = ci.sent ? (int)(((uint32_t)(us / 1000) - ci.sent_ms) / 1000) : -1;
  const float wait = (int32_t)(now.wait_us - before.wait_us) / s / 10000;
  const int m = ci.err ? snprintf(more, sizeof(more), ",\"err\":\"%s\"", ci.err) : 0;
  if (wu_trial) strlcpy(more + m, ",\"trial\":true", sizeof(more) - m);
  char j[420];
  const int n = snprintf(j, sizeof(j), "{\"id\":\"%s\",\"fw\":\"%s\",\"up_s\":%u,\"rssi\":%d,\"channel\":%d,\"streams\":%d,\"sent_age_s\":%d,"
                         "\"fps_camera\":%.1f,\"fps_sent\":%.1f,\"send_wait\":%.0f,\"why\":\"%s\",\"did\":%u%s}",
                         ci_cfg.id, ci_cfg.version, (unsigned)(us / 1000000), (int)(wn.rssi - 0.5f), wn.link.channel, now.streams, age,
                         (now.captured - before.captured) / s, (now.sent - before.sent) / s, wait < 0 ? 0 : wait > 100 ? 100 : wait,
                         rl_why, (unsigned)ci_kept.did, more);
  if (n >= (int)sizeof(j)) return CI_EVERY_MS;          // can't happen with our texts
  before = now; before_us = us;
  const char* body = "";
  const int status = ci_post(ip, pr_app, "/api/v2/checkin", j, CI_TIMEOUT_MS, &body);
  ci.failing = status < 0;
  if (status < 0) { ci.failed++; return CI_SOON_MS; }
  ci.contact = true;
  const char* ok = status == 200 ? ci_find(body, "ok") : NULL;
  if (!ok || strncmp(ok, "true", 4)) { ci.failed++; return status >= 400 && status < 500 ? CI_OLD_PI_MS : CI_EVERY_MS; }
  ci.ok++;
  // Only this proves that it is our Pi: on another network, another device may have its address.
  if (pr_heard(ip) && pr_seen) pr_seen();
  ci_order(body);
  const char* picture = ci_find(body, "picture_age_s");
  const bool dark = !picture || *picture < '0' || *picture > '9' || atoi(picture) > 10;
  return dark || (uint32_t)(us / 1000) - joined_ms < CI_NEW_MS ? CI_SOON_MS : CI_EVERY_MS;
}

// Several times a second from the task that also sends the detections: a task of its own would take 5 KB of internal memory.
// Takes up to CI_TIMEOUT_MS when the Pi does not answer.
static void ci_poll() {
  static uint32_t next = 0, joined = 0; static bool on = false;
  const uint32_t now = esp_timer_get_time() / 1000;
  if (!wn_is_online()) { on = false; return; }
  if (!wn.link_ok) return;                              // joined a moment ago: signal and channel are not known yet
  if (!on) { on = true; joined = next = now; }
  if (ci_cfg.pause() || !pr_paired()) { ci.failing = false; return; }
  if ((int32_t)(now - next) >= 0) next = ci_ask(joined) + (uint32_t)(esp_timer_get_time() / 1000);
}

static const char* ci_wifi_mode() {                     // what was agreed with the router
  wifi_phy_mode_t m;
  if (esp_wifi_sta_get_negotiated_phymode(&m) != ESP_OK) return "";
  switch (m) {
    case WIFI_PHY_MODE_LR:   return "LR";
    case WIFI_PHY_MODE_11B:  return "b";
    case WIFI_PHY_MODE_11G:  return "g";
    case WIFI_PHY_MODE_HT20: return "n 20 MHz";
    case WIFI_PHY_MODE_HT40: return "n 40 MHz";
    default:                 return "?";
  }
}

// Once, before the first ci_tick and ci_poll, when Wi-Fi, pairing and restart log are ready.
static void ci_begin(const CheckIn& cfg) {
  ci_cfg = cfg;
  ci_recall(esp_reset_reason() == ESP_RST_POWERON);
  ci_buf = (char*)heap_caps_malloc_prefer(CI_BUF, 2, MALLOC_CAP_SPIRAM, MALLOC_CAP_DEFAULT);
}
#endif
