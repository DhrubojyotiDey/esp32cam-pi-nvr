// Runs firmware/common/restart_log.h, and what checkin.h remembers over a restart, in the QEMU emulator, over several restarts of the emulated chip. The last line on
// the serial port is ALL PASSED, or FAIL lines come before it.
//   idf.py set-target esp32 build, esptool merge-bin --pad-to-size 4MB, then
//   qemu-system-xtensa -machine esp32 -nographic -drive file=flash.bin,if=mtd,format=raw
#include "restart_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs_flash.h"
// Of the check-in only the part that remembers: no network here.
#define CI_NO_HTTP
#define WN_NO_HTTP
static uint32_t pr_heard_s; static bool wu_trial, wu_restarting;
static bool pr_paired() { return true; }
static void wu_restart_soon(const char*) {}
#include "checkin.h"

static int bad = 0;
static void check(const char* what, bool ok) { printf("%s %s: why '%s', starts %lu, last '%s'\n", ok ? "ok   " : "FAIL ", what, rl_why, (unsigned long)rl_starts, rl_last); bad += !ok; }

extern "C" void app_main() {
  nvs_flash_init();
  rl_begin();
  ci_recall(esp_reset_reason() == ESP_RST_POWERON);
  nvs_handle_t h; uint32_t step = 0, failed = 0;
  nvs_open("test", NVS_READWRITE, &h);
  nvs_get_u32(h, "step", &step); nvs_get_u32(h, "bad", &failed);
  nvs_set_u32(h, "step", step + 1);
  switch (step) {
    case 0: check("first start", rl_starts == 1 && !rl_why[0] && !strcmp(rl_last, "1 after ?")); break;
    case 1: check("asked by the Pi", rl_starts == 2 && !strcmp(rl_why, "asked by the Pi") && !strcmp(rl_last, "3 asked by the Pi after 1234s,1 after ?")); break;
    case 2: check("restart without a reason", !rl_why[0] && !strcmp(rl_last, "3 after 77s,3 asked by the Pi after 1234s,1 after ?")); break;
    case 3: check("crash, the reason noted before does not count", !rl_why[0] && !strncmp(rl_last, "4 after 5s,3 after 77s,", 22)); break;
    case 4: check("not one rl_tick: the flash tells", !rl_why[0] && !strncmp(rl_last, "3 after >600s,4 after 5s,", 25)); break;
    case 5: check("a text that would break /status is left out", !rl_why[0] && !strncmp(rl_last, "3 after 9s,", 11)); break;
    case 6: check("a text without an end is left out", !rl_why[0] && !strncmp(rl_last, "3 after 9s,", 11)); break;
    default: check("many starts", rl_starts == step + 1 && !strcmp(rl_why, "no Wi-Fi") && strlen(rl_last) < sizeof(rl_last) && !strncmp(rl_last, "3 no Wi-Fi after 4294967295s,3 ", 31));
  }
  // The last order and the restarts without contact stay known, except after a power cut or when the memory was damaged.
  check("check-in", step == 0 || step == 9 ? !ci_kept.did && !ci_kept.fails : ci_kept.did == 1798900000 + step - 1 && ci_kept.fails == step % 4);
  ci_keep(1798900000 + step, (step + 1) % 4);
  if (step == 8) ci_kept.did ^= 1;
  nvs_set_u32(h, "bad", failed += bad);
  nvs_commit(h); nvs_close(h);
  if (step == 40) { puts(failed ? "FAILED" : "ALL PASSED"); for (;;) vTaskDelay(1000); }
  switch (step) {
    case 0: rl_tick(1234); rl_restart("asked by the Pi");
    case 1: rl_tick(77); esp_restart();
    case 2: rl_tick(5); strcpy(rl_note.why, "old"); rl_note.set = RL_SET; abort();
    case 3: rl_alive(600); esp_restart();
    case 4: rl_tick(9); rl_restart("a\"b");
    case 5: rl_tick(9); memset(rl_note.why, 'x', sizeof(rl_note.why)); rl_note.set = RL_SET; esp_restart();
    default: rl_tick(4294967295u); rl_restart("no Wi-Fi");
  }
}
