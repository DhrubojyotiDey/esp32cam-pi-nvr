// Runs firmware/common/wifi_networks.h in a pretend home with several access points:
//   g++ -std=c++17 -Wall -Wextra -fsanitize=address,undefined -I firmware/test_wifi_networks/pretend -I firmware/common firmware/test_wifi_networks/test.cpp -o /tmp/t && /tmp/t
// Also firmware/common/checkin.h: the orders of the Pi, and the search for a Pi that is gone.
// The radio answers like Espressif's: joining takes time, wrong passwords and missing networks give their reason codes.
#include <functional>
#include <vector>
#define WN_NO_HTTP
#define CI_NO_HTTP
#define RTC_NOINIT_ATTR
#include "wifi_networks.h"
static bool paired = true, wu_trial, wu_restarting; static uint32_t pr_heard_s; static std::vector<std::string> restarts; static uint32_t t_ms;
static bool pr_paired() { return paired; }
static void wu_restart_soon(const char* why) { wu_restarting = true; restarts.push_back(why); }
static void rl_restart(const char* why);
#include "checkin.h"

struct Ap { std::string ssid, pass; int rssi; uint8_t id; bool up = true, pi = true, address = true, hidden = false; };
static std::vector<Ap> home;
static int on = -1, joining = -1; static uint32_t join_at, scan_until; static bool scanning, joined_no_ip;
static std::string want_ssid, want_pass; static int want_ap; static uint8_t why;
static int joins, scans; static bool held = false, pi_up = true, checkins = false;
static uint32_t offline_ms;

static void attempt() {
  joining = -1; why = 201;
  for (size_t i = 0; i < home.size(); i++) {
    const Ap& a = home[i];
    if (!a.up || a.ssid != want_ssid || a.rssi < -92 || (want_ap >= 0 && a.id != want_ap)) continue;
    if (joining >= 0 && home[joining].rssi >= a.rssi) continue;
    joining = i;
  }
  if (joining >= 0 && home[joining].pass != want_pass) { why = 15; joining = -1; }
  join_at = t_ms + (why == 15 && joining < 0 ? 3000 : 1500);
}
static void r_join(const WnNet& n, const WnSeen* ap) {
  if (on >= 0 || joined_no_ip) wn_on_lost(8);
  on = -1; joined_no_ip = false; scanning = false; joins++;
  want_ssid = n.ssid; want_pass = n.pass; want_ap = ap ? ap->bssid[5] : -1;
  attempt();
}
static void r_again() { attempt(); }
static bool r_scan() { scanning = true; scan_until = t_ms + 2500; scans++; return true; }
static int r_scanned(WnSeen* out, int max) {
  if (t_ms < scan_until) return -1;
  int n = 0;
  for (auto& a : home) if (a.up && a.rssi > -92 && n < max) {
    WnSeen s = {}; if (!a.hidden) strlcpy(s.ssid, a.ssid.c_str(), 33);
    s.rssi = a.rssi; s.channel = a.id; s.bssid[5] = a.id; s.open = a.pass.empty(); out[n++] = s;
  }
  scanning = false;
  return n;
}
static bool r_link(WnLink* l) {
  if (on < 0) return joined_no_ip;
  *l = {home[on].rssi, home[on].id, {0, 0, 0, 0, 0, home[on].id}};
  return true;
}
static bool r_paired() { return paired; }
static bool restart_now;
static void rl_restart(const char* why) { restarts.push_back(why); restart_now = true; }
static std::vector<std::pair<uint32_t, std::string>> visited; static uint32_t started; static void power();
static bool r_hold() { return held; }

static void run(double s) {
  for (uint32_t end = t_ms + s * 1000; t_ms < end; t_ms += 250) {
    if (join_at && t_ms >= join_at) {
      join_at = 0;
      if (joining < 0) wn_on_lost(why);
      else if (!home[joining].address) joined_no_ip = true;
      else { on = joining; wn_on_ip(); }
    }
    if (on >= 0 && (!home[on].up || home[on].rssi < -92)) { on = -1; wn_on_lost(200); }
    if (on >= 0 && pi_up && home[on].pi && t_ms % 5000 == 0) wn_pi_seen();
    if (on < 0) offline_ms += 250; else offline_ms = 0;
    wn_tick(t_ms);
    if (!checkins) continue;
    // the check-in itself, as ci_ask() does it: every 3 s, or 10 s with contact
    static uint32_t next = 0;
    if (wn_is_online() && (int32_t)(t_ms - next) >= 0) {
      ci.failing = !(on >= 0 && pi_up && home[on].pi);
      if (!ci.failing) { ci.contact = true; wn_pi_seen(); }
      next = t_ms + (ci.failing ? 7000 : 10000);
    }
    ci_tick(t_ms);
    const std::string w = on < 0 ? "-" : home[on].ssid;
    if (visited.empty() || visited.back().second != w) visited.push_back({t_ms, w});
    if (restart_now) { restart_now = false; power(); }
  }
}
static void power() {                       // the camera restarts
  started = t_ms; memset((void*)&ci, 0, sizeof(ci)); ci.ticked = t_ms; wu_restarting = false;
  on = joining = -1; join_at = 0; scanning = joined_no_ip = false; joins = scans = 0;
  memset((void*)&wn, 0, sizeof(wn));
  wn_begin({r_join, r_again, r_scan, r_scanned, r_link, r_paired, r_hold}, "esp32cam-000000");
}
static std::string json() { char b[WN_JSON]; wn_json(b, sizeof(b)); return b; }
static bool has(const std::string& text) { return json().find(text) != std::string::npos; }
static std::string where() { return on < 0 ? "" : home[on].ssid + "/" + std::to_string(home[on].id); }
static std::string ask(const char* body) { const char* e = wn_command(body); return e ? e : ""; }
static void fresh(std::vector<Ap> h) { home = h; flash.clear(); paired = pi_up = true; held = wu_trial = checkins = false; ci_recall(true); restarts.clear(); visited.clear(); power(); }
static void old_firmware(const char* s, const char* p) { nvs_handle_t h; nvs_open("wifi", NVS_READWRITE, &h); nvs_set_str(h, "ssid", s); nvs_set_str(h, "pass", p); }
static std::string last_saved() { return flash["wifi/ssid"].c_str(); }

#define CHECK(x) do { if (!(x)) { printf("FAILED line %d: %s\n  at %s: %s\n", __LINE__, #x, where().c_str(), json().c_str()); exit(1); } } while (0)
#define TEST(name) printf("--- %s\n", name)

int main() {
  const Ap A{"Home", "password-a", -60, 1}, B{"Upstairs", "password-b", -50, 6}, C{"Garden", "password-c", -65, 11};

  TEST("the network of the older firmware is taken over");
  fresh({A, B}); old_firmware("Home", "password-a"); power(); run(10);
  CHECK(where() == "Home/1" && has("\"network\":\"Home\"") && has("\"auto\":true") && has("\"last\":\"ok\"") && has("\"rssi\":-60"));

  TEST("no password in any answer; a good signal never causes a look around");
  CHECK(ask("do=add&ssid=Upstairs&pass=password-b") == "" && has("\"ssid\":\"Upstairs\",\"last\":\"new\"") && !has("password-"));
  scans = 0; run(7200); CHECK(scans == 0 && where() == "Home/1");

  TEST("moving to a chosen network, and it stays the choice after a restart");
  CHECK(ask("do=use&ssid=Upstairs") == "" && has("\"state\":\"joining\"")); run(12);
  CHECK(where() == "Upstairs/6" && has("\"state\":\"ok\"") && has("\"auto\":false") && last_saved() == "Upstairs");
  home[1].rssi = -80; power(); run(15); CHECK(where() == "Upstairs/6");
  CHECK(ask("do=auto") == "" && has("\"auto\":true")); run(60); CHECK(where() == "Home/1");      // weak and something better is there

  TEST("wrong password: back within a minute, the old choice is kept, and never tried again by itself");
  home.push_back(C); CHECK(ask("do=add&ssid=Garden&pass=wrong-one&use=1") == ""); run(30);
  CHECK(where() == "Home/1" && has("\"state\":\"failed\",\"why\":\"password\"") && has("\"auto\":true") && has("\"ssid\":\"Garden\",\"last\":\"password\""));
  CHECK(last_saved() == "Home" && offline_ms == 0);

  TEST("the right password afterwards");
  home.pop_back(); CHECK(ask("do=add&ssid=Garden&pass=password-c&use=1") == ""); run(15); CHECK(where() == "Home/1" && has("\"why\":\"missing\""));      // not in range now
  home.push_back(C); run(5); CHECK(ask("do=use&ssid=Garden") == ""); run(15); CHECK(where() == "Garden/11" && has("\"fixed\":\"Garden\""));

  TEST("a network without the Pi: back after two minutes");
  fresh({A, {"Guest", "password-g", -40, 3, true, false}}); old_firmware("Home", "password-a"); power(); run(10);
  CHECK(ask("do=add&ssid=Guest&pass=password-g&use=1") == ""); run(20); CHECK(where() == "Guest/3" && has("\"state\":\"checking\""));
  CHECK(last_saved() == "Home"); CHECK(ask("do=scan") != ""); run(125);
  CHECK(where() == "Home/1" && has("\"why\":\"no_pi\"") && has("\"ssid\":\"Guest\",\"last\":\"no_pi\""));
  home[0].rssi = -80; run(4000); CHECK(where() == "Home/1");        // stronger, but useless
  power(); run(15); CHECK(where() == "Home/1");

  TEST("power cut while a new network is being checked");
  home[0].rssi = -60; run(5); CHECK(ask("do=use&ssid=Guest") == ""); run(20); CHECK(where() == "Guest/3"); power(); run(400);
  CHECK(where() == "Home/1");

  TEST("no address from the router: back");
  fresh({A, {"Broken", "password-x", -40, 3, true, true, false}}); old_firmware("Home", "password-a"); power(); run(10);
  CHECK(ask("do=add&ssid=Broken&pass=password-x&use=1") == ""); run(30); CHECK(where() == "Home/1" && has("\"why\":\"no_address\""));

  TEST("the network goes down: another saved one within half a minute; the first one also comes back");
  fresh({A, B, C}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Garden&pass=password-c");
  home[0].up = false; run(30); CHECK(where() == "Garden/11" && has("\"state\":\"none\""));
  home[2].up = false; run(60); CHECK(where() == ""); CHECK(!wn_is_online());
  home[0].up = true; run(45); CHECK(where() == "Home/1");

  TEST("one network: the owner's retry waits");
  fresh({A}); old_firmware("Home", "password-a"); power(); run(10); home[0].up = false; joins = 0; run(2.5); CHECK(joins == 0); run(1); CHECK(joins == 1);
  run(300); CHECK(joins < 20 && wn_patience_ms() == 60000); home[0].up = true; run(30); CHECK(where() == "Home/1");

  TEST("a chosen network that disappears is used again when it is back");
  fresh({A, B}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b&use=1"); run(20); CHECK(where() == "Upstairs/6");
  home[1].up = false; run(30); CHECK(where() == "Home/1" && has("\"fixed\":\"Upstairs\"")); home[1].up = true; run(700); CHECK(where() == "Upstairs/6");

  TEST("weak signal: moves once, and only for something clearly stronger");
  fresh({A, B}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b");
  home[0].rssi = -80; home[1].rssi = -74; scans = 0; run(3600); CHECK(where() == "Home/1" && scans >= 2 && scans <= 4);
  home[1].rssi = -55; run(3700); CHECK(where() == "Upstairs/6" && has("\"auto\":true") && has("\"state\":\"ok\",\"why\":\"ok\",\"auto\":true"));
  scans = joins = 0; run(3600); CHECK(scans == 0 && joins == 0);

  TEST("one name with several access points: joins the strongest, and moves on when the camera is carried away");
  fresh({A, {"Home", "password-a", -50, 9}}); old_firmware("Home", "password-a"); power(); run(10); CHECK(where() == "Home/9");
  home[1].rssi = -82; run(400); CHECK(where() == "Home/1" && has("\"state\":\"none\""));

  TEST("hidden network");
  fresh({A, {"Secret", "password-s", -50, 4, true, true, true, true}}); old_firmware("Home", "password-a"); power(); run(10);
  CHECK(ask("do=add&ssid=Secret&pass=password-s&use=1") == ""); run(15); CHECK(where() == "Secret/4"); power(); run(40); CHECK(where() == "Secret/4" || where() == "Home/1");

  TEST("the Pi is switched off: the camera stays; joined without the Pi, it looks elsewhere");
  fresh({A, B}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b"); pi_up = false; joins = 0; run(3000); CHECK(joins == 0 && where() == "Home/1");
  power(); run(1000); CHECK(joins > 1); pi_up = true; run(400); CHECK(on >= 0 && has("\"last\":\"ok\""));

  TEST("a camera without a Pi keeps its network; new firmware on trial stays put");
  fresh({A, B}); old_firmware("Home", "password-a"); paired = false; power(); run(10); CHECK(has("\"last\":\"ok\"")); ask("do=add&ssid=Upstairs&pass=password-b");
  held = true; CHECK(ask("do=use&ssid=Upstairs").find("testing") != std::string::npos); home[0].rssi = -85; scans = 0; run(3600); CHECK(scans == 0 && where() == "Home/1");

  TEST("requests that make no sense are refused");
  fresh({A}); old_firmware("Home", "password-a"); power(); CHECK(ask("do=scan") != ""); run(10);
  for (const char* b : {"", "do=", "do=dance&ssid=x", "do=add", "do=add&ssid=", "do=add&ssid=x&pass=short", "do=add&ssid=x", "do=add&ssid=%", "do=add&ssid=a%0", "do=add&ssid=a%00b&pass=12345678",
                        "do=add&ssid=123456789012345678901234567890123&pass=12345678", "do=add&ssid=%ff%fe&pass=12345678", "do=use&ssid=nobody", "do=forget&ssid=Home", "do=add&ssid=Home&pass=12345678"})
    if (ask(b) == "") { printf("accepted: %s\n", b); return 1; }
  CHECK(ask(("do=add&ssid=x&pass=" + std::string(65, 'a')).c_str()) != "" && wn.n == 1);

  TEST("the list: five at most, names with special characters, deleting");
  CHECK(ask("do=add&ssid=Caf%C3%A9+%22%5C%26%3D&pass=a%26b%3Dc%25+d") == "" && !strcmp(wn.net[1].ssid, "Caf\u00e9 \"\\&=") && !strcmp(wn.net[1].pass, "a&b=c% d"));
  CHECK(has("\"ssid\":\"Caf\u00e9 \\\"\\\\&=\""));
  for (const char* b : {"do=add&ssid=c&pass=", "do=add&ssid=d&pass=12345678", "do=add&ssid=e&pass=12345678"}) CHECK(ask(b) == "");
  CHECK(ask("do=add&ssid=f&pass=12345678") != "" && ask("do=add&ssid=d&pass=87654321") == "" && wn.n == 5);
  CHECK(ask("do=forget&ssid=c") == "" && wn.n == 4 && !strcmp(wn.net[2].ssid, "d") && !strcmp(wn.net[2].pass, "87654321"));
  power(); run(10); CHECK(wn.n == 4 && where() == "Home/1");
  CHECK(flash["wifinets/list"].find("password-a") != std::string::npos);

  TEST("deleting a network before the one in use, then losing the connection");
  fresh({A, B}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b&use=1"); run(20);
  CHECK(ask("do=forget&ssid=Home") == "" && has("\"network\":\"Upstairs\"") && last_saved() == "Upstairs"); home[1].up = false; run(5); home[1].up = true; run(40); CHECK(where() == "Upstairs/6");
  power(); run(15); CHECK(wn.n == 1 && where() == "Upstairs/6");

  TEST("a full answer stays valid: 60 networks in range, longest names");
  { std::vector<Ap> h{A}; for (int i = 0; i < 60; i++) h.push_back({std::string(30, i % 2 ? '"' : 'n') + char('A' + i % 26) + char('a' + i / 26), "x", -70 - i % 15, uint8_t(20 + i)}); fresh(h); }
  old_firmware("Home", "password-a"); power(); run(10); CHECK(ask("do=scan") == "" && has("\"scanning\":true")); run(5);
  { const std::string j = json(); FILE* f = fopen("/tmp/wifi_full.json", "w"); fputs(j.c_str(), f); fclose(f); CHECK(j.size() < WN_JSON && j.substr(j.size() - 2) == "]}"); }
  CHECK(where() == "Home/1" && has("\"scanning\":false"));

  TEST("time runs over after 49 days");
  fresh({A, B}); t_ms = 0xFFFFFFFF - 60000; old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b&use=1"); 
  for (int i = 0; i < 100; i++) { t_ms += 250; if (join_at && t_ms - join_at < 1000) { join_at = 0; if (joining >= 0) { on = joining; wn_on_ip(); } else wn_on_lost(why); } if (on >= 0) wn_pi_seen(); if (scanning && t_ms - scan_until < 1000) scan_until = 0; wn_tick(t_ms); }
  CHECK(where() == "Upstairs/6" && has("\"state\":\"ok\""));
  t_ms = 1000;
  TEST("the Pi was off for a while: a good network is not given up");
  for (int fixed : {0, 1}) for (int minutes : {4, 7, 10, 13, 60}) {
    fresh({{"Home", "password-a", -50, 1}, {"Upstairs", "password-b", -74, 6}}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b");
    if (fixed) ask("do=use&ssid=Home");
    run(5); pi_up = false; power(); run(minutes * 60); pi_up = true; run(3600); CHECK(where() == "Home/1" && has("\"last\":\"ok\""));
  }

  TEST("the right password refused for a minute: tried again after half an hour");
  fresh({{"Home", "password-a", -50, 1}, {"Upstairs", "password-b", -70, 6}}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b"); ask("do=use&ssid=Home"); run(5);
  home[0].up = false; run(1); home[0].pass = "x"; home[0].up = true; run(60); CHECK(where() == "Upstairs/6"); home[0].pass = "password-a"; run(1500); CHECK(where() == "Upstairs/6");
  run(5400); CHECK(where() == "Home/1");

  TEST("a network that worked but has no Pi any more: tried ever more rarely");
  fresh({{"Home", "password-a", -80, 1}, {"Upstairs", "password-b", -50, 6}}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b&use=1"); run(20);
  CHECK(where() == "Upstairs/6"); ask("do=auto"); home[1].pi = false; power(); run(400); CHECK(where() == "Home/1");
  { int away = 0; for (int s = 0; s < 24 * 3600; s++) { run(1); away += where() != "Home/1"; } printf("  away for %d s in 24 h\n", away); CHECK(away < 1200 && where() == "Home/1"); }

  TEST("address and loss between two ticks");
  fresh({A}); old_firmware("Home", "password-a"); power(); run(10); wn_offline(); for (int i = 0; i < 40 && wn.state != WN_JOIN; i++) run(0.25);
  join_at = 0; joining = -1; on = -1; wn_on_ip(); wn_on_lost(200); run(40); CHECK(where() == "Home/1" && wn_is_online());

  TEST("a stronger network that gives no address does not keep taking the camera away");
  fresh({{"Home", "password-a", -76, 1}, {"Broken", "password-x", -50, 3, true, true, false}}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Broken&pass=password-x");
  { int away = 0; for (int s = 0; s < 4 * 3600; s++) { run(1); away += on < 0; } printf("  away for %d s in 4 h\n", away); CHECK(away < 200 && where() == "Home/1"); }

  TEST("the connection is lost in the second before a move");
  for (int k = 0; k < 8; k++) {
    fresh({A, B}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b&use=1");
    run(k * 0.25); home[0].up = false; run(60); CHECK(where() == "Upstairs/6"); home[0].up = true; run(20); CHECK(ask("do=use&ssid=Home") == ""); run(20); CHECK(where() == "Home/1");
  }

  TEST("a short loss while an update arrives");
  fresh({A, B}); old_firmware("Home", "password-a"); power(); run(10); ask("do=add&ssid=Upstairs&pass=password-b"); held = true;
  home[0].up = false; run(1); home[0].up = true; run(6); CHECK(where() == "Home/1");

  TEST("why there is no Wi-Fi, for a new version on trial");
  { char w[64]; const auto why = [&] { wn_trouble(w, sizeof(w)); return std::string(w); };
    fresh({A}); old_firmware("Home", "password-a"); power(); run(10); CHECK(why() == "");
    home[0].up = false; power(); run(60); CHECK(why() == "no Wi-Fi, reason 201, not in range");
    home[0].up = true; home[0].pass = "x"; power(); run(60); CHECK(why() == "no Wi-Fi, reason 15, " + std::to_string(A.rssi) + " dBm"); }

  ci_cfg.pause = [] { return held; };
  const auto with = [&](std::vector<Ap> h) { fresh(h); old_firmware("Home", "password-a"); power(); run(10); checkins = true; for (size_t i = 1; i < h.size(); i++) ask(("do=add&ssid=" + h[i].ssid + "&pass=" + h[i].pass).c_str()); run(60); restarts.clear(); visited.clear(); joins = scans = 0; };

  TEST("joining again on request: a fresh look around, the strongest box of the same name");
  with({A, {"Home", "password-a", -75, 9}}); CHECK(where() == "Home/1"); home[1].rssi = -40; wn_reconnect(); run(12); CHECK(where() == "Home/9" && scans == 1 && joins == 1);
  wn_reconnect(); run(1); CHECK(wn_busy() && ask("do=scan") != ""); run(11); CHECK(where() == "Home/9" && joins == 2 && !wn_busy());

  TEST("joining again: the best saved network where the Pi was before, or the fixed one");
  with({A, B}); wn_reconnect(); run(12); CHECK(where() == "Home/1");                                   // Upstairs never proved itself
  ask("do=use&ssid=Upstairs"); run(20); ask("do=use&ssid=Home"); run(20); CHECK(where() == "Home/1"); wn_reconnect(); run(12); CHECK(where() == "Home/1");
  ask("do=auto"); wn_reconnect(); run(12); CHECK(where() == "Upstairs/6");
  home[1].up = false; run(1); wn_reconnect(); run(60); CHECK(where() == "Home/1");                     // asked while it is offline

  TEST("one box takes the connection but passes nothing on: the other one within two minutes, without a restart");
  with({A, B}); ask("do=use&ssid=Upstairs"); run(20); ask("do=auto"); run(5); CHECK(where() == "Upstairs/6"); joins = 0;
  home[1].pi = false; { const uint32_t t0 = t_ms; while (where() != "Home/1" && t_ms - t0 < 600000) run(1); printf("  on the other box after %u s\n", (t_ms - t0) / 1000); CHECK(t_ms - t0 < 125000); }
  CHECK(joins == 2 && restarts.empty()); run(3600); CHECK(where() == "Home/1" && restarts.empty() && joins == 2 && has("\"last\":\"ok\""));

  TEST("the Pi is off for a day: every network has its turn, few restarts, and contact within a minute when it is back");
  for (int k = 1; k <= 3; k++) {
    with(k == 1 ? std::vector<Ap>{A} : k == 2 ? std::vector<Ap>{A, B} : std::vector<Ap>{A, B, C});
    for (int i = 1; i < k; i++) { ask(("do=use&ssid=" + home[i].ssid).c_str()); run(20); } ask("do=auto"); run(5); visited.clear(); restarts.clear();
    pi_up = false; const uint32_t t0 = t_ms; std::vector<uint32_t> at; size_t n = 0;
    while (t_ms - t0 < 24 * 3600000u) { run(1); if (restarts.size() > n) { n = restarts.size(); at.push_back((t_ms - t0) / 60000); } }
    std::map<std::string, int> seen; for (auto& v : visited) if (v.second != "-") seen[v.second]++;
    printf("  %d saved: %zu restarts in 24 h, at minutes", k, n); for (size_t i = 0; i < 5; i++) printf(" %u", at[i]); for (auto& s : seen) printf(", %s %d times", s.first.c_str(), s.second); puts("");
    CHECK(n > 40 && n < 52 && at[0] >= 4 && at[0] <= 7 && at[1] - at[0] >= 10 && at[2] - at[1] >= 20 && at[3] - at[2] >= 30 && at[4] - at[3] >= 30 && (int)seen.size() == k);
    for (auto& w : restarts) CHECK(w == "no contact with the Pi");
    pi_up = true; n = restarts.size(); run(75); CHECK(ci.lost == 0 && ci_kept.fails == 0 && wn.pi); const int j = joins; run(3 * 3600); CHECK(restarts.size() == n && joins == j);
  }

  TEST("a stream that gets out counts as contact although no check-in gets through");
  with({A, B}); home[0].pi = false; for (int i = 0; i < 1800; i++) { pr_heard_s++; run(1); } CHECK(restarts.empty() && joins == 0);

  TEST("nothing of this without a pairing, or while new firmware is on trial");
  with({A, B}); pi_up = false; wu_trial = true; run(3600); CHECK(joins == 0 && restarts.empty()); wu_trial = false; paired = false; run(3600); CHECK(joins == 0 && restarts.empty());

  TEST("the search waits while a move is being checked");
  with({A, {"Guest", "password-g", -40, 3, true, false}}); ask("do=use&ssid=Guest"); run(100); CHECK(where() == "Guest/3" && joins == 1); run(60); CHECK(where() == "Home/1" && joins == 2 && has("\"why\":\"no_pi\"") && restarts.empty());

  TEST("orders: each once, also after a restart; one that can't be done says why");
  const auto order = [](const std::string& a) { ci_order(a.c_str()); return ci_kept.did; };
  with({A, B}); CHECK(order("{\"ok\":true,\"picture_age_s\":3}") == 0 && order("{\"ok\":true,\"do\":null}") == 0 && !wn_busy());
  CHECK(order("{\"ok\": true, \"do\": {\"n\": 1798900001, \"cmd\": \"use\", \"ssid\": \"Upstairs\"}}") == 1798900001 && !ci.err); run(20); CHECK(where() == "Upstairs/6" && has("\"fixed\":\"Upstairs\"")); joins = 0;
  CHECK(order("{\"ok\":true,\"do\":{\"n\":1798900001,\"cmd\":\"use\",\"ssid\":\"Home\"}}") == 1798900001); run(20); CHECK(where() == "Upstairs/6" && joins == 0);
  CHECK(order("{\"do\":{\"cmd\":\"auto\",\"n\":1798900002},\"ok\":true}") == 1798900002 && has("\"auto\":true"));
  CHECK(order("{\"do\":{\"n\":1798900003,\"cmd\":\"reconnect\"}}") == 1798900003); CHECK(order("{\"do\":{\"n\":1798900004,\"cmd\":\"auto\"}}") == 1798900003);      // busy: later
  run(15); CHECK(joins == 1 && order("{\"do\":{\"n\":1798900004,\"cmd\":\"auto\"}}") == 1798900004);
  CHECK(order("{\"do\":{\"n\":1798900005,\"cmd\":\"use\",\"ssid\":\"nobody\"}}") == 1798900005 && ci.err && std::string(ci.err) == "This network is not saved on the camera");
  CHECK(order("{\"do\":{\"n\":1798900006,\"cmd\":\"dance\"}}") == 1798900006 && ci.err); CHECK(order("{\"do\":{\"n\":1798900007,\"cmd\":\"auto\"}}") == 1798900007 && !ci.err);
  CHECK(order("{\"do\":{\"n\":1798900008,\"cmd\":\"restart\"}}") == 1798900008 && restarts.size() == 1); power(); run(10);
  CHECK(order("{\"do\":{\"n\":1798900008,\"cmd\":\"restart\"}}") == 1798900008 && restarts.size() == 1);
  wu_trial = true; CHECK(order("{\"do\":{\"n\":1798900009,\"cmd\":\"restart\"}}") == 1798900008 && restarts.size() == 1); wu_trial = false;

  TEST("orders: names with special characters, and damaged answers");
  fresh({A, {"Caf\u00e9 \"\\&=\U0001F3E0", "password-b", -50, 6}}); old_firmware("Home", "password-a"); power(); run(10); CHECK(ask("do=add&ssid=Caf%C3%A9+%22%5C%26%3D%F0%9F%8F%A0&pass=password-b") == "");
  CHECK(order("{\"x\":[1,{\"do\":2},\"}]\\\"\"],\"do\":{\"n\":5,\"cmd\":\"use\",\"ssid\":\"Caf\\u00e9 \\\"\\\\&=\\ud83c\\udfe0\"}}") == 5 && !ci.err); run(20); CHECK(on == 1);
  for (const char* a : {"", "{", "[]", "ok", "{\"do\"", "{\"do\":", "{\"do\":{", "{\"do\":{\"n\":6", "{\"do\":{\"n\":6,\"cmd\":\"restart", "{\"do\":{\"n\":6,\"cmd\":\"restart\\", "{\"do\":{\"cmd\":\"restart\"}}", "{\"do\":{\"n\":0,\"cmd\":\"restart\"}}",
                        "{\"do\":{\"n\":-,\"cmd\":\"restart\"}}", "{\"do\":{\"n\":6,\"cmd\":\"restart-restart-restart\"}}", "{\"do\":{\"n\":6,\"cmd\":7}}", "{\"a\":\"do\",\"b\":{\"do\":{\"n\":6,\"cmd\":\"restart\"}}}", "}{", "{]", "{\"a\":]}"})
    if (order(a) != 5 || !restarts.empty()) { printf("FAILED: obeyed %s\n", a); return 1; }
  for (const char* s : {"", "\\ud83c", "\\u0000", "\\u12", "\\x", "123456789012345678901234567890123"}) { static uint32_t n = 10; n++; CHECK(order("{\"do\":{\"n\":" + std::to_string(n) + ",\"cmd\":\"use\",\"ssid\":\"" + s + "\"}}") == n && ci.err); }

  printf("ALL PASSED\n");
}
