// Why and when the board last restarted. Shared by both camera firmwares, shown in /status:
//   restart_why  why the firmware itself restarted the board the last time, "" if it was something else
//   starts       number of starts since the board forgot everything (USB upload)
//   last_starts  the last starts, the newest first: esp_reset_reason(), why if the firmware did it itself, and how long
//                the run before had lasted. After a power cut that is what rl_alive noted last: ">1200s" is between 1200
//                and 1500 s. So a camera that was found silent tells whether it had stopped at that moment or gone on
//                without a network. Reset reasons: 1 power, 3 the firmware, 4 crash, 7 watchdog, 9 low supply voltage.
//
// The master copy is firmware/common/restart_log.h: run tools/sync_wireless_update.sh after changing it.
#pragma once
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "esp_attr.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "nvs.h"

static const uint32_t RL_SET = 0x57485954;
RTC_NOINIT_ATTR static struct { uint32_t set; char why[32]; } rl_note;         // survives a restart, but holds anything after a power cut
RTC_NOINIT_ATTR static struct { uint32_t s, check; } rl_ran;                   // how long this run has lasted, for the start after it
static char rl_why[32] = "";
static uint32_t rl_starts = 0;
static char rl_last[160] = "";

// Prints nothing: a task that hangs with the console would stop it.
[[noreturn]] static void rl_restart(const char* why) {
  strlcpy(rl_note.why, why, sizeof(rl_note.why));
  rl_note.set = RL_SET;
  esp_unregister_shutdown_handler((shutdown_handler_t)esp_wifi_stop);          // would wait for ever if Wi-Fi itself is stuck
  esp_restart();
}

static void rl_tick(uint32_t seconds) { rl_ran.s = seconds; rl_ran.check = ~seconds; }      // every few seconds

static void rl_alive(uint32_t seconds) {                                       // every 5 minutes, writes to the flash
  nvs_handle_t h;
  if (nvs_open("starts", NVS_READWRITE, &h) != ESP_OK) return;
  nvs_set_u32(h, "alive", seconds);
  nvs_commit(h);
  nvs_close(h);
}

static void rl_begin() {                                                       // once, after NVS is ready and before rl_tick
  const int reason = esp_reset_reason();
  if (reason == ESP_RST_SW && rl_note.set == RL_SET) {
    size_t n = 0;                                    // another version may have used this memory differently: take plain text only
    while (n < sizeof(rl_note.why) - 1 && rl_note.why[n] >= ' ' && rl_note.why[n] <= '~' && !strchr("\"\\,", rl_note.why[n])) n++;
    if (!rl_note.why[n]) strlcpy(rl_why, rl_note.why, sizeof(rl_why));
  }
  rl_note.set = 0;
  const bool ran_known = reason != ESP_RST_POWERON && rl_ran.s == ~rl_ran.check;
  const uint32_t ran_s = rl_ran.s;
  rl_ran.check = rl_ran.s;                           // not valid until rl_tick has run

  nvs_handle_t h;
  if (nvs_open("starts", NVS_READWRITE, &h) != ESP_OK) return;
  char was[sizeof(rl_last)] = "", ran[16] = "?";
  size_t l = sizeof(was);
  uint32_t alive;
  if (nvs_get_str(h, "last", was, &l) != ESP_OK) was[0] = 0;
  nvs_get_u32(h, "n", &rl_starts);
  if (ran_known) snprintf(ran, sizeof(ran), "%lus", (unsigned long)ran_s);
  else if (nvs_get_u32(h, "alive", &alive) == ESP_OK) snprintf(ran, sizeof(ran), ">%lus", (unsigned long)alive);
  nvs_set_u32(h, "alive", 0);
  int n = snprintf(rl_last, sizeof(rl_last), "%d%s%s after %s", reason, rl_why[0] ? " " : "", rl_why, ran);
  for (char* p = strtok(was, ","); p; p = strtok(NULL, ",")) {                 // as many of the older ones as fit
    if (n + strlen(p) + 2 > sizeof(rl_last)) break;
    n += snprintf(rl_last + n, sizeof(rl_last) - n, ",%s", p);
  }
  nvs_set_u32(h, "n", ++rl_starts);
  nvs_set_str(h, "last", rl_last);
  nvs_commit(h);
  nvs_close(h);
}
