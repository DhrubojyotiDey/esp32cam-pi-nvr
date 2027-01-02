// Several saved Wi-Fi networks, and moving between them. Shared by the ESP32-CAM and the ESP32-S3 camera.
//
// The master copy is firmware/common/wifi_networks.h; run tools/sync_wireless_update.sh after changing it.
//
// WHAT IT DOES
//   * Start: joins the strongest saved network. Connection lost: the same network again, then all of them.
//   * Weak signal for a while: looks around, and moves if a saved network (or another access point of the same
//     one) is clearly stronger. Looking around interrupts the video for about 2 seconds, so it is done rarely.
//   * On request from the Pi: moves to a chosen network and stays with it ("fixed"), or chooses by itself again.
//   * On request from checkin.h: joins again as after a start, or tries the other networks because the Pi is gone.
//
// HOW A CAMERA DOES NOT GET LOST
//   A move counts only once the paired Pi has reached the camera on the new network. If joining fails or the Pi
//   does not come, the camera goes back to where it was and remembers why.
//
// Passwords are in NVS only. No answer and no log line contains one. NVS "wifi" (ssid, pass) keeps holding the last
// network that worked, because older firmware and the starter read it.
//
// HTTP, only for the paired Pi:
//   GET  /wifi   state, saved networks, networks in range
//   POST /wifi   body = form fields: do=add&ssid=..&pass=..[&use=1] | do=use&ssid=.. | do=auto | do=forget&ssid=.. | do=scan
//
// The firmware gives it a radio (WnRadio), tells it about connections (wn_on_ip, wn_on_lost), says when the Pi was
// there (wn_pi_seen) and calls wn_tick() several times a second. firmware/test_wifi_networks runs it in a pretend home.
#pragma once
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "nvs.h"

#define WN_MAX          5          // saved networks
#define WN_FOUND        20         // networks in range that are remembered
#ifndef WN_WAITS_S
#define WN_WAITS_S      3, 5, 8, 13, 20       // offline: seconds before each attempt; the last value repeats
#endif
#define WN_JOIN_MS      15000      // to join a network and get an address
#define WN_TRIAL_MS     120000     // for the Pi to reach the camera on a new network
#define WN_NO_PI_MS     180000     // no Pi since joining: try elsewhere
#define WN_WEAK_DBM     (-72)      // weaker than this ...
#define WN_WEAK_MS      30000      // ... for so long: look around
#define WN_BETTER_DB    10         // and move if something is so much stronger
#define WN_BLOCK_MS     (30 * 60000UL)        // a network that worked before is given another chance after this time, ...
#define WN_BLOCK_STEPS  5                     // ... doubled for each failure in a row, so many times at most
#define WN_LINK_MS      10000      // no connection for so long although none was reported lost: it is lost
#define WN_LOOK_MIN_MS  (5 * 60000UL)         // pause between two looks; doubles while nothing better is found
#define WN_LOOK_MAX_MS  (60 * 60000UL)

enum WnResult : uint8_t { WN_NEW, WN_OK, WN_PASSWORD, WN_MISSING, WN_NO_ADDRESS, WN_NO_PI, WN_FAILED };
static const char* const WN_RESULTS[] = {"new", "ok", "password", "missing", "no_address", "no_pi", "failed"};

struct WnNet { char ssid[33], pass[65]; uint8_t proven, last; };      // proven = the Pi reached the camera there; last = WnResult
struct WnSeen { char ssid[33]; int8_t rssi; uint8_t channel, bssid[6]; bool open; };
struct WnLink { int rssi; uint8_t channel, bssid[6]; };

struct WnRadio {
  void (*join)(const WnNet& net, const WnSeen* ap);     // leave the present network and connect; ap = this access point, NULL = any
  void (*again)(void);                                  // the last attempt once more
  bool (*scan)(void);                                   // start looking around; false = not possible now
  int  (*scanned)(WnSeen* out, int max);                // -1 still looking, -2 failed, else how many
  bool (*link)(WnLink* out);                            // the present connection
  bool (*paired)(void);                                 // does the camera have a Pi?
  bool (*hold)(void);                                   // true = stay where you are (new firmware on trial)
};

enum WnState : uint8_t { WN_IDLE, WN_WAIT, WN_SCAN, WN_JOIN, WN_ON };
enum WnWhy   : uint8_t { WN_FIND, WN_ASKED, WN_BETTER, WN_AWAY, WN_SWITCH };          // what a look around is for
enum WnMove  : uint8_t { WN_NONE, WN_MOVING, WN_CHECKING, WN_MOVED, WN_BACK };
static const char* const WN_MOVES[] = {"none", "joining", "checking", "ok", "failed"};

static struct {
  WnRadio radio;
  SemaphoreHandle_t lock;
  char id[24];
  // saved
  WnNet net[WN_MAX]; int n;
  char prefer[33];                 // the fixed network; empty = choose by itself
  struct { uint32_t at; uint8_t fails; bool away; } bad[WN_MAX];      // when it was refused or had no Pi, how often; away = left because the Pi was gone
  // now
  WnState state; WnWhy why;
  uint32_t since, now;             // when this state began; the time of the last tick
  int cur, back, target;           // network in use or being tried; where to return to; where a move leads. -1 = none
  bool trial, pi;                  // on a new network that is not proven; the Pi was here since joining
  int step; bool quick;            // which wait comes next; the next attempt is the same network again
  struct { int8_t net, ap; } queue[WN_MAX]; int qn, qi;       // what to try, best first
  int password_fails; uint8_t reason;
  bool begin_switch; uint32_t begin_at;
  WnSeen found[WN_FOUND]; int found_n; bool found_any; uint32_t found_at;
  // signal
  float rssi; WnLink link; uint32_t sampled, linked_at, weak_since, looked, look_wait, old_wait, keep_wait, on_since; bool link_ok;
  // last move, for the page
  WnMove move; char move_to[33], old_prefer[33]; uint8_t move_why; bool move_auto;
  // from other tasks
  volatile bool ev_ip, ev_lost, ev_pi, ev_again, ev_elsewhere; volatile uint8_t ev_reason, ev_password;
  uint32_t offline_since; bool started;
} wn;

// ======================= saved networks =======================
static int wn_find(const char* ssid) {
  for (int i = 0; i < wn.n; i++) if (!strcmp(wn.net[i].ssid, ssid)) return i;
  return -1;
}

struct WnBlob { uint8_t version, n; char prefer[33]; WnNet net[WN_MAX]; };

static bool wn_save() {
  static WnBlob b;                 // under the lock
  memset(&b, 0, sizeof(b));
  b.version = 1; b.n = wn.n;
  strlcpy(b.prefer, wn.prefer, sizeof(b.prefer));
  memcpy(b.net, wn.net, wn.n * sizeof(WnNet));
  nvs_handle_t h;
  if (nvs_open("wifinets", NVS_READWRITE, &h) != ESP_OK) return false;
  const bool ok = nvs_set_blob(h, "list", &b, sizeof(b)) == ESP_OK && nvs_commit(h) == ESP_OK;
  nvs_close(h);
  memset(&b, 0, sizeof(b));
  return ok;
}

// The last network that worked, for older firmware and the starter.
static void wn_save_last(const WnNet& net) {
  nvs_handle_t h; char s[33] = "", p[65] = ""; size_t sl = sizeof(s), pl = sizeof(p);
  if (nvs_open("wifi", NVS_READWRITE, &h) != ESP_OK) return;
  const bool same = nvs_get_str(h, "ssid", s, &sl) == ESP_OK && nvs_get_str(h, "pass", p, &pl) == ESP_OK &&
                    !strcmp(s, net.ssid) && !strcmp(p, net.pass);
  if (!same) { nvs_set_str(h, "ssid", net.ssid); nvs_set_str(h, "pass", net.pass); nvs_commit(h); }
  nvs_close(h);
}

static void wn_load() {
  static WnBlob b;
  size_t len = sizeof(b); nvs_handle_t h;
  wn.n = 0; wn.prefer[0] = 0; memset(wn.bad, 0, sizeof(wn.bad));
  if (nvs_open("wifinets", NVS_READONLY, &h) == ESP_OK) {
    if (nvs_get_blob(h, "list", &b, &len) == ESP_OK && len == sizeof(b) && b.version == 1 && b.n <= WN_MAX) {
      wn.n = b.n;
      memcpy(wn.net, b.net, sizeof(b.net));
      strlcpy(wn.prefer, b.prefer, sizeof(wn.prefer));
    }
    nvs_close(h);
  }
  memset(&b, 0, sizeof(b));
  for (int i = 0; i < wn.n; i++) {
    wn.net[i].ssid[32] = 0; wn.net[i].pass[64] = 0;
    if (wn.net[i].last > WN_FAILED) wn.net[i].last = WN_NEW;
  }
  // The network from the setup page, or the only one that older firmware knew.
  WnNet one = {}; size_t sl = sizeof(one.ssid), pl = sizeof(one.pass);
  if (nvs_open("wifi", NVS_READONLY, &h) != ESP_OK) return;
  const bool ok = nvs_get_str(h, "ssid", one.ssid, &sl) == ESP_OK && one.ssid[0];
  if (ok && nvs_get_str(h, "pass", one.pass, &pl) != ESP_OK) one.pass[0] = 0;
  nvs_close(h);
  if (!ok) return;
  int i = wn_find(one.ssid);
  if (i >= 0 && !strcmp(wn.net[i].pass, one.pass)) return;
  if (i < 0) i = wn.n < WN_MAX ? wn.n++ : WN_MAX - 1;
  one.proven = 1; one.last = WN_OK;
  wn.net[i] = one;
  if (wn_find(wn.prefer) < 0) wn.prefer[0] = 0;
  wn_save();
}

// ======================= choosing =======================
static int wn_best_ap(const char* ssid) {               // the strongest access point with this name, -1 = not in range
  int best = -1;
  for (int k = 0; k < wn.found_n; k++)
    if (!strcmp(wn.found[k].ssid, ssid) && (best < 0 || wn.found[k].rssi > wn.found[best].rssi)) best = k;
  return best;
}

// A refused password or a missing Pi is final for a network that never worked. One that did work may have been refused by a
// weak signal or a router that was starting, and the Pi may have been off.
static bool wn_usable(int i) {
  if (wn.net[i].last != WN_PASSWORD && wn.net[i].last != WN_NO_PI) return true;
  const int f = wn.bad[i].fails;
  return wn.net[i].proven && wn.now - wn.bad[i].at > (WN_BLOCK_MS << (f > WN_BLOCK_STEPS ? WN_BLOCK_STEPS : f > 0 ? f - 1 : 0));
}
static void wn_failed(int i, WnResult r, bool away) {
  if (r != WN_PASSWORD && r != WN_NO_PI) return;
  wn.bad[i].at = wn.now; wn.bad[i].away = away;
  if (!away && wn.bad[i].fails < 100) wn.bad[i].fails++;
}

// Everything saved, best first: in range before not in range (hidden, or missed by the look around), the fixed one first,
// networks that failed for a lasting reason last.
static void wn_rank() {
  int score[WN_MAX];
  wn.qn = wn.n; wn.qi = 0;
  for (int i = 0; i < wn.n; i++) {
    const int ap = wn_best_ap(wn.net[i].ssid);
    const int s = (ap >= 0 ? 4000 + wn.found[ap].rssi : 0) + (wn_usable(i) ? 2000 : 0) + (wn.net[i].proven ? 500 : 0) +
                  (!strcmp(wn.net[i].ssid, wn.prefer) ? 1000 : 0);
    int k = i;
    for (; k > 0 && score[k - 1] < s; k--) { score[k] = score[k - 1]; wn.queue[k] = wn.queue[k - 1]; }
    score[k] = s; wn.queue[k].net = i; wn.queue[k].ap = ap;
  }
}

// ======================= moving =======================
static void wn_enter(WnState s) { wn.state = s; wn.since = wn.now; }

static void wn_join(int net, int ap) {
  wn.cur = net;
  wn.trial = wn.target >= 0 && net == wn.target;
  wn.password_fails = 0; wn.reason = 0;
  printf("Wi-Fi: joining saved network %d of %d\n", net + 1, wn.n);
  wn_enter(WN_JOIN);                                    // before leaving, so that this is not taken for a loss
  wn.ev_ip = false; wn.ev_lost = false; wn.ev_password = 0;
  wn.radio.join(wn.net[net], ap >= 0 ? &wn.found[ap] : NULL);
}

static bool wn_scan(WnWhy why) {
  wn.why = why;
  if (!wn.radio.scan()) return false;
  wn_enter(WN_SCAN);
  return true;
}

static void wn_offline() {                              // start over: the same network first
  wn.link_ok = false; wn.rssi = 0; wn.step = 0; wn.quick = wn.cur >= 0;
  wn_enter(WN_WAIT);
}

static void wn_result(int net, WnResult r) {
  if (net < 0) return;
  wn_failed(net, r, wn.state != WN_JOIN);
  if (wn.net[net].last == r) return;
  wn.net[net].last = r;
  wn_save();
}

static void wn_start_move(int to, bool by_itself) {
  wn.target = to; wn.back = wn.cur; wn.keep_wait = 0;
  wn.old_wait = wn.look_wait;
  wn.move = WN_MOVING; wn.move_auto = by_itself; wn.move_why = WN_OK;
  strlcpy(wn.move_to, wn.net[to].ssid, sizeof(wn.move_to));
}

// The move did not work: back to the old network, and to the old choice.
static void wn_go_back(WnResult why) {
  printf("Wi-Fi: the move failed (%s), going back\n", WN_RESULTS[why]);
  wn.net[wn.target].last = why;
  wn_failed(wn.target, why, false);
  wn.keep_wait = wn.old_wait;                           // or a useless network would take the camera away every few minutes
  if (!wn.move_auto) strlcpy(wn.prefer, wn.old_prefer, sizeof(wn.prefer));
  wn_save();
  wn.move = WN_BACK; wn.move_why = why;
  const int back = wn.back;
  wn.target = wn.back = -1; wn.trial = false;
  wn.step = 0; wn.quick = false;
  wn.qn = wn.qi = 0;                                    // if that fails too: everything, from the start
  if (back >= 0) wn_join(back, -1); else wn_enter(WN_WAIT);
}

static void wn_next() {                                 // the next network to try, or wait and look around again
  if (wn.qi < wn.qn) { const int k = wn.qi++; wn_join(wn.queue[k].net, wn.queue[k].ap); return; }
  wn_enter(WN_WAIT);
}

static void wn_joined() {
  wn.ev_again = false; wn.ev_elsewhere = false;
  printf("Wi-Fi: connected, saved network %d of %d%s\n", wn.cur + 1, wn.n, wn.trial ? ", waiting for the Pi" : "");
  wn.pi = false; wn.ev_pi = false;
  wn.rssi = 0; wn.weak_since = 0; wn.sampled = 0; wn.link_ok = false;
  wn.on_since = wn.looked = wn.linked_at = wn.now;
  wn.look_wait = wn.keep_wait ? wn.keep_wait : WN_LOOK_MIN_MS; wn.keep_wait = 0;
  wn.step = 0; wn.quick = false; wn.offline_since = 0; wn.qn = wn.qi = 0;
  if (wn.trial) wn.move = WN_CHECKING;
  wn_enter(WN_ON);
}

static bool wn_is_password(uint8_t r) { return r == 202 || r == 15 || r == 204 || r == 14; }     // wifi_err_reason_t: AUTH_FAIL, 4WAY_HANDSHAKE_TIMEOUT, HANDSHAKE_TIMEOUT, MIC_FAILURE
static bool wn_is_missing(uint8_t r) { return r == 201 || (r >= 210 && r <= 212); }              // NO_AP_FOUND and its variants

static void wn_joining() {
  if (wn.ev_ip) { wn.ev_ip = false; wn.ev_lost = false; wn_joined(); return; }
  bool failed = false;
  if (wn.ev_lost) {
    wn.ev_lost = false;
    wn.reason = wn.ev_reason;
    wn.password_fails += wn.ev_password; wn.ev_password = 0;
    failed = wn.password_fails >= 2 || wn_is_missing(wn.reason);
    if (!failed) wn.radio.again();
  }
  if (!failed && wn.now - wn.since < WN_JOIN_MS) return;
  WnLink l;
  const WnResult r = wn.password_fails >= 2 || wn_is_password(wn.reason) ? WN_PASSWORD : wn_is_missing(wn.reason) ? WN_MISSING :
                     wn.radio.link(&l) ? WN_NO_ADDRESS : WN_FAILED;
  if (wn.trial) { wn_go_back(r); return; }
  // Only a refused password is worth keeping for a network that worked before: everything else can be a router that is off.
  if (r == WN_PASSWORD || !wn.net[wn.cur].proven) wn_result(wn.cur, r);
  wn_next();
}

static void wn_scan_done() {
  const int n = wn.radio.scanned(wn.found, WN_FOUND);
  if (n == -1 && wn.now - wn.since < 12000) return;
  const bool ok = n >= 0;
  if (ok) { wn.found_n = n; wn.found_any = true; wn.found_at = wn.now; }
  if (wn.why == WN_FIND) {
    if (!ok) wn.found_n = 0;                            // then try them blindly
    wn_rank();
    wn_next();
    return;
  }
  if (wn.why == WN_SWITCH) { wn_join(wn.target, ok ? wn_best_ap(wn.net[wn.target].ssid) : -1); return; }
  wn_enter(WN_ON);
  if (wn.why == WN_ASKED) return;
  wn.looked = wn.now;
  wn.look_wait = wn.look_wait * 2 > WN_LOOK_MAX_MS ? WN_LOOK_MAX_MS : wn.look_wait * 2;
  if (!ok) return;
  int to = -1, ap = -1; uint32_t to_left = 0;
  for (int i = 0; i < wn.n; i++) {
    const int k = wn_best_ap(wn.net[i].ssid);
    if (k < 0) continue;
    const WnSeen& s = wn.found[k];
    const bool here = i == wn.cur, fixed = !strcmp(wn.net[i].ssid, wn.prefer);
    if (wn.why == WN_AWAY) { if (here || (wn.net[i].last == WN_PASSWORD && !wn_usable(i))) continue; }
    else if (!wn_usable(i) && !here) continue;
    else if (wn.prefer[0] && !here && !fixed) continue;                       // a fixed network: no others
    else if (wn.prefer[0] && !here) { to = i; ap = k; break; }               // it is back
    else if (s.rssi < wn.rssi + WN_BETTER_DB || (here && wn.link_ok && !memcmp(s.bssid, wn.link.bssid, 6))) continue;
    // Without the Pi: the one that was left longest ago, so that each has its turn. Else the strongest.
    const uint32_t left = wn.why == WN_AWAY && wn.bad[i].away ? (wn.now - wn.bad[i].at) | 1 : UINT32_MAX;
    if (to < 0 || left > to_left || (left == to_left && s.rssi > wn.found[ap].rssi)) { to = i; ap = k; to_left = left; }
  }
  if (to < 0) return;
  if (wn.why == WN_AWAY) {                              // the Pi may just be off: a network where it was before stays a good one
    if (wn.net[wn.cur].proven) wn_failed(wn.cur, WN_NO_PI, true); else wn_result(wn.cur, WN_NO_PI);
    wn_join(to, ap);
    return;
  }
  if (to != wn.cur) wn_start_move(to, true); else wn.keep_wait = wn.look_wait;
  wn_join(to, ap);
}

static void wn_online() {
  if (wn.ev_lost) {
    wn.ev_lost = false;
    wn.ev_ip = false;
    if (wn.trial) { wn_go_back(WN_FAILED); return; }
    wn_offline();
    return;
  }
  if (!wn.pi && (wn.ev_pi || !wn.radio.paired())) {
    wn.pi = true;
    WnNet& net = wn.net[wn.cur];
    if (wn.trial) { wn.trial = false; wn.target = wn.back = -1; wn.move = WN_MOVED; printf("Wi-Fi: the Pi is here, staying\n"); }
    if (!net.proven || net.last != WN_OK) { net.proven = 1; net.last = WN_OK; wn_save(); }
    wn_save_last(net);
    wn.bad[wn.cur].fails = 0;
    for (int i = 0; i < wn.n; i++) if (wn.bad[i].away) {                      // the Pi may just have been off: worth a try
      wn.bad[i].away = false;
      if (wn.net[i].proven && wn.net[i].last == WN_NO_PI) { wn.net[i].last = WN_OK; wn_save(); }
    }
  }
  if (wn.trial && wn.now - wn.since > WN_TRIAL_MS) { wn_go_back(WN_NO_PI); return; }
  if (wn.now - wn.sampled >= 2000 || !wn.link_ok) {
    wn.sampled = wn.now;
    wn.link_ok = wn.radio.link(&wn.link);
    if (wn.link_ok) wn.rssi = wn.rssi ? wn.rssi * 0.8f + wn.link.rssi * 0.2f : wn.link.rssi;
    if (wn.link_ok) wn.linked_at = wn.now;
    else if (wn.now - wn.linked_at > WN_LINK_MS) { if (wn.trial) wn_go_back(WN_FAILED); else wn_offline(); return; }
    if (!wn.link_ok || wn.rssi >= WN_WEAK_DBM) wn.weak_since = 0; else if (!wn.weak_since) wn.weak_since = wn.now | 1;
  }
  if (wn.begin_switch && wn.target < 0) wn.begin_switch = false;             // overtaken by a lost connection
  if (wn.begin_switch) {
    if ((int32_t)(wn.now - wn.begin_at) < 0) return;    // the answer to the Pi goes out first
    wn.begin_switch = false;
    if (!wn_scan(WN_SWITCH)) wn_join(wn.target, -1);
    return;
  }
  if (wn.trial || wn.radio.hold()) { wn.ev_again = false; wn.ev_elsewhere = false; return; }
  if (wn.ev_again) {
    wn.ev_again = false; wn.ev_elsewhere = false;
    wn.step = 0; wn.quick = false;
    if (!wn_scan(WN_FIND)) { wn.found_n = 0; wn_rank(); wn_next(); }
    return;
  }
  if (wn.ev_elsewhere) { wn.ev_elsewhere = false; if (wn.n > 1 && wn_scan(WN_AWAY)) return; }
  if (!wn.pi) {
    if (wn.n > 1 && wn.now - wn.on_since > WN_NO_PI_MS && (wn.looked == wn.on_since || wn.now - wn.looked > wn.look_wait)) wn_scan(WN_AWAY);
    return;
  }
  const bool elsewhere = wn.prefer[0] && strcmp(wn.net[wn.cur].ssid, wn.prefer);
  const bool weak = wn.weak_since && wn.now - wn.weak_since > WN_WEAK_MS;
  if ((elsewhere || weak) && wn.now - wn.looked > wn.look_wait && !wn_scan(WN_BETTER)) wn.looked = wn.now;
}

// Several times a second, from one task. ms = time since the start.
static void wn_tick(uint32_t ms) {
  static const uint8_t waits[] = {WN_WAITS_S};
  xSemaphoreTake(wn.lock, portMAX_DELAY);
  wn.now = ms;
  if (wn.state != WN_ON && !(wn.state == WN_SCAN && wn.why != WN_FIND)) { if (!wn.offline_since) wn.offline_since = ms | 1; }
  switch (wn.state) {
    case WN_IDLE: if (wn.n && !wn_scan(WN_FIND)) { wn.found_n = 0; wn_rank(); wn_next(); } break;
    case WN_WAIT:
      if (ms - wn.since < waits[wn.step] * 1000UL) break;
      if (wn.step < (int)sizeof(waits) - 1) wn.step++;
      if (wn.quick) { wn.quick = false; wn.qn = wn.qi = 0; wn_join(wn.cur, -1); }
      else if (!wn_scan(WN_FIND)) { wn.found_n = 0; wn_rank(); wn_next(); }
      break;
    case WN_SCAN:
      if (wn.why != WN_FIND && wn.ev_lost && wn.target < 0) { wn.ev_lost = false; wn_offline(); }      // lost while looking around
      else wn_scan_done();
      break;
    case WN_JOIN: wn_joining(); break;
    case WN_ON:   wn_online(); break;
  }
  xSemaphoreGive(wn.lock);
}

// ======================= called by the firmware =======================
static void wn_begin(const WnRadio& radio, const char* id) {
  wn.radio = radio;
  wn.lock = xSemaphoreCreateMutex();
  strlcpy(wn.id, id, sizeof(wn.id));
  wn.cur = wn.back = wn.target = -1;
  wn.state = WN_IDLE;
  wn_load();
  wn.started = true;
}
static void wn_on_ip() { wn.ev_ip = true; }
static void wn_on_lost(uint8_t reason) {
  if (reason == 8 && wn.state != WN_ON && wn.state != WN_SCAN) return;        // WIFI_REASON_ASSOC_LEAVE: we left ourselves
  if (wn_is_password(reason)) wn.ev_password = wn.ev_password + 1;
  wn.ev_reason = reason;
  wn.ev_lost = true;
}
static void wn_pi_seen() { wn.ev_pi = true; }
static void wn_reconnect() { wn.ev_again = true; }       // look around and join the best saved network again, also if it is the same one
static void wn_elsewhere() { wn.ev_elsewhere = true; }   // the Pi can't be reached here: another saved network, if there is one
static bool wn_is_online() { return wn.state == WN_ON || (wn.state == WN_SCAN && wn.why != WN_FIND); }
// Why the camera is offline, for a new version on trial: "" = it isn't. No names, this is shown to others.
static void wn_trouble(char* out, size_t n) {
  out[0] = 0;
  if (wn_is_online()) return;
  const int ap = wn.cur >= 0 ? wn_best_ap(wn.net[wn.cur].ssid) : -1;
  char signal[16] = "not in range";
  if (ap >= 0) snprintf(signal, sizeof(signal), "%d dBm", wn.found[ap].rssi);
  snprintf(out, n, "no Wi-Fi, reason %u, %s", (unsigned)wn.ev_reason, signal);
}
// How long the camera may be offline before a restart makes sense: a minute, plus the time to try the other networks.
static uint32_t wn_patience_ms() { return 60000 + (wn.n > 1 ? wn.n * 20000 : 0); }

// ======================= the Pi's requests =======================
struct WnText { char* p; size_t n, max; bool full; };
static void wn_add(WnText& t, const char* s) {
  const size_t k = strlen(s);
  if (t.full || t.n + k + 1 > t.max) { t.full = true; return; }
  memcpy(t.p + t.n, s, k + 1); t.n += k;
}
static size_t wn_utf8(const char* s) {                  // length of the character here, 0 = not UTF-8
  const uint8_t c = *s; const size_t n = c < 0x80 ? 1 : c >= 0xC2 && c < 0xE0 ? 2 : c >= 0xE0 && c < 0xF0 ? 3 : c >= 0xF0 && c < 0xF5 ? 4 : 0;
  for (size_t i = 1; i < n; i++) if (((uint8_t)s[i] & 0xC0) != 0x80) return 0;
  return n;
}
static bool wn_readable(const char* s) {
  while (*s) { const size_t n = wn_utf8(s); if (!n) return false; s += n; }
  return true;
}
static void wn_add_name(WnText& t, const char* s) {     // as JSON text
  char c[8];
  wn_add(t, "\"");
  while (*s) {
    const size_t n = wn_utf8(s);
    if (!n) { wn_add(t, "?"); s++; continue; }
    if (*s == '"' || *s == '\\') snprintf(c, sizeof(c), "\\%c", *s);
    else if ((uint8_t)*s < 0x20) snprintf(c, sizeof(c), "\\u%04x", *s);
    else { memcpy(c, s, n); c[n] = 0; }
    wn_add(t, c); s += n;
  }
  wn_add(t, "\"");
}

static const size_t WN_JSON = 5120;
static void wn_json(char* out, size_t max) {
  WnText t = {out, 0, max, false};
  char b[160];
  out[0] = 0;
  xSemaphoreTake(wn.lock, portMAX_DELAY);
  const bool on = wn_is_online();
  snprintf(b, sizeof(b), "{\"id\":\"%s\",\"online\":%s,\"rssi\":%d,\"channel\":%d,\"max\":%d,\"auto\":%s,\"network\":", wn.id, on ? "true" : "false",
           on ? (int)(wn.rssi - 0.5f) : 0, on && wn.link_ok ? wn.link.channel : 0, WN_MAX, wn.prefer[0] ? "false" : "true");
  wn_add(t, b);
  wn_add_name(t, on && wn.cur >= 0 ? wn.net[wn.cur].ssid : "");
  wn_add(t, ",\"fixed\":"); wn_add_name(t, wn.prefer);
  snprintf(b, sizeof(b), ",\"move\":{\"state\":\"%s\",\"why\":\"%s\",\"auto\":%s,\"to\":", WN_MOVES[wn.move], WN_RESULTS[wn.move_why], wn.move_auto ? "true" : "false");
  wn_add(t, b); wn_add_name(t, wn.move_to);
  wn_add(t, "},\"saved\":[");
  for (int i = 0; i < wn.n; i++) {
    wn_add(t, i ? ",{\"ssid\":" : "{\"ssid\":"); wn_add_name(t, wn.net[i].ssid);
    snprintf(b, sizeof(b), ",\"last\":\"%s\",\"open\":%s}", WN_RESULTS[wn.net[i].last], wn.net[i].pass[0] ? "false" : "true");
    wn_add(t, b);
  }
  snprintf(b, sizeof(b), "],\"scanning\":%s,\"scan_age_s\":%d,\"found\":[", wn.state == WN_SCAN ? "true" : "false",
           wn.found_any ? (int)((wn.now - wn.found_at) / 1000) : -1);
  wn_add(t, b);
  bool first = true;
  for (int k = 0; k < wn.found_n; k++) {
    const WnSeen& s = wn.found[k];
    if (!s.ssid[0] || !wn_readable(s.ssid) || wn_best_ap(s.ssid) != k) continue;                      // each name once, the strongest
    if (t.n + 260 > t.max) break;                       // the longest entry, plus the end
    wn_add(t, first ? "{\"ssid\":" : ",{\"ssid\":"); first = false;
    wn_add_name(t, s.ssid);
    snprintf(b, sizeof(b), ",\"rssi\":%d,\"open\":%s}", s.rssi, s.open ? "true" : "false");
    wn_add(t, b);
  }
  wn_add(t, "]}");
  xSemaphoreGive(wn.lock);
}

// Reads one field of a form. false = not there, too long or damaged.
static bool wn_field(const char* body, const char* name, char* out, size_t max) {
  const size_t k = strlen(name);
  auto hex = [](char c) { return c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10 : c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1; };
  for (const char* p = body; p; p = strchr(p, '&'), p = p ? p + 1 : p) {
    if (strncmp(p, name, k) || p[k] != '=') continue;
    size_t n = 0;
    for (p += k + 1; *p && *p != '&'; p++) {
      int c = *p == '+' ? ' ' : (uint8_t)*p;
      if (*p == '%') {
        const int a = hex(p[1]), b = a < 0 ? -1 : hex(p[2]);
        if (b < 0) return false;
        c = a * 16 + b; p += 2;
      }
      if (!c || n + 1 >= max) return false;
      out[n++] = c;
    }
    out[n] = 0;
    return true;
  }
  return false;
}

static const char* wn_use(int i) {                      // under the lock
  strlcpy(wn.old_prefer, wn.prefer, sizeof(wn.old_prefer));
  strlcpy(wn.prefer, wn.net[i].ssid, sizeof(wn.prefer));
  wn_save();
  if (i == wn.cur) { wn.move = WN_MOVED; wn.move_auto = false; wn.move_why = WN_OK; strlcpy(wn.move_to, wn.net[i].ssid, sizeof(wn.move_to)); return NULL; }
  wn_start_move(i, false);
  wn.begin_switch = true; wn.begin_at = wn.now + 1000;
  return NULL;
}

static bool wn_moving() { return wn.state != WN_ON || wn.trial || wn.begin_switch || wn.ev_again || wn.ev_elsewhere; }
static bool wn_busy() { return wn_moving() || wn.radio.hold(); }         // true = a request would be refused now

// Carries out a request. NULL = done, else what to tell the person.
static const char* wn_command(const char* body) {
  char what[8] = "", ssid[33] = "", pass[65] = "", use[4] = "";
  if (!wn_field(body, "do", what, sizeof(what))) return "bad request";
  const bool named = wn_field(body, "ssid", ssid, sizeof(ssid)) && ssid[0];
  xSemaphoreTake(wn.lock, portMAX_DELAY);
  const char* err = NULL;
  const int i = named ? wn_find(ssid) : -1;
  if (wn_moving()) err = "The camera is busy with its Wi-Fi. Try again in a moment";
  else if (wn.radio.hold()) err = "The camera is still testing its new firmware. Try again in a few minutes";
  else if (!strcmp(what, "scan")) { if (!wn_scan(WN_ASKED)) err = "The camera can't look for networks right now"; }
  else if (!strcmp(what, "auto")) { wn.prefer[0] = 0; wn.looked = wn.now - WN_LOOK_MIN_MS; wn.look_wait = WN_LOOK_MIN_MS; wn_save(); }
  else if (!named) err = "The name of the network is missing or too long";
  else if (!strcmp(what, "use")) err = i < 0 ? "This network is not saved on the camera" : wn_use(i);
  else if (!strcmp(what, "forget")) {
    if (i < 0) err = "This network is not saved on the camera";
    else if (i == wn.cur) err = "The camera is using this network. Switch to another one first";
    else {
      if (!strcmp(wn.prefer, ssid)) wn.prefer[0] = 0;
      for (int k = i; k + 1 < wn.n; k++) { wn.net[k] = wn.net[k + 1]; wn.bad[k] = wn.bad[k + 1]; }
      memset(&wn.bad[wn.n - 1], 0, sizeof(wn.bad[0]));
      memset(&wn.net[--wn.n], 0, sizeof(WnNet));
      if (wn.cur > i) wn.cur--;
      if (!wn_save()) err = "The camera could not save this";
      wn_save_last(wn.net[wn.cur]);                     // the old place may still hold the forgotten one
    }
  } else if (!strcmp(what, "add")) {
    const bool ok = wn_field(body, "pass", pass, sizeof(pass));
    const size_t k = strlen(pass);
    if (!ok || (k && k < 8)) err = "A Wi-Fi password has 8 to 63 characters";
    else if (!wn_readable(ssid)) err = "This name has characters that the camera can't use";
    else if (i >= 0 && i == wn.cur) err = "The camera is already connected to this network";
    else if (i < 0 && wn.n >= WN_MAX) err = "The camera has no room for another network. Delete one first";
    else {
      const int at = i >= 0 ? i : wn.n++;
      memset(&wn.net[at], 0, sizeof(WnNet)); memset(&wn.bad[at], 0, sizeof(wn.bad[0]));
      strlcpy(wn.net[at].ssid, ssid, sizeof(ssid)); strlcpy(wn.net[at].pass, pass, sizeof(pass));
      if (!wn_save()) { err = "The camera could not save this"; if (i < 0) wn.n--; }
      else if (wn_field(body, "use", use, sizeof(use)) && use[0] == '1') err = wn_use(at);
    }
  } else err = "bad request";
  xSemaphoreGive(wn.lock);
  memset(pass, 0, sizeof(pass));
  return err;
}

#ifndef WN_NO_HTTP
#include "esp_http_server.h"
static bool (*wn_from_pi)(httpd_req_t*);

static esp_err_t wn_reply_error(httpd_req_t* req, const char* status, const char* error) {
  char j[200];
  snprintf(j, sizeof(j), "{\"ok\":false,\"error\":\"%s\"}", error);
  httpd_resp_set_status(req, status);
  httpd_resp_set_type(req, "application/json");
  return httpd_resp_send(req, j, HTTPD_RESP_USE_STRLEN);
}
static esp_err_t wn_get_handler(httpd_req_t* req) {
  if (!wn_from_pi(req)) return wn_reply_error(req, "403 Forbidden", "only the paired Pi may do this");
  char* out = (char*)malloc(WN_JSON);
  if (!out) return wn_reply_error(req, "500 Internal Server Error", "not enough memory");
  wn_json(out, WN_JSON);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  const esp_err_t e = httpd_resp_send(req, out, HTTPD_RESP_USE_STRLEN);
  free(out);
  return e;
}
static esp_err_t wn_post_handler(httpd_req_t* req) {
  if (!wn_from_pi(req)) return wn_reply_error(req, "403 Forbidden", "only the paired Pi may do this");
  char body[400]; size_t got = 0;                       // a name and a password can triple in length when encoded
  if (!req->content_len || req->content_len >= sizeof(body)) return wn_reply_error(req, "400 Bad Request", "bad request");
  while (got < req->content_len) {
    const int k = httpd_req_recv(req, body + got, req->content_len - got);
    if (k <= 0) return ESP_FAIL;
    got += k;
  }
  body[got] = 0;
  const char* err = wn_command(body);
  memset(body, 0, sizeof(body));
  return err ? wn_reply_error(req, "409 Conflict", err) : wn_get_handler(req);
}
// Uses 2 handlers. Register before any wildcard address.
static void wn_register(httpd_handle_t server, bool (*from_pi)(httpd_req_t*)) {
  wn_from_pi = from_pi;
  static const httpd_uri_t uris[] = {{"/wifi", HTTP_GET, wn_get_handler, NULL}, {"/wifi", HTTP_POST, wn_post_handler, NULL}};
  for (const httpd_uri_t& u : uris) httpd_register_uri_handler(server, &u);
}
#endif
