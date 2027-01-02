/* The K210 camera program (maixcam.py and friends) travels inside this firmware, so one wireless update
 * of the ESP32 also updates the K210, and a rollback of one brings back the matching other.
 *
 * The bundle is made at build time by tools/make_k210_bundle.py from maixduino/maixcam.py and maixlink.py (see that file for
 * the layout and which files are left out). Its id is the first 16 bytes of its SHA-256.
 *
 * How it reaches the K210 (the SPI link carries data from the K210 only, see maixlink_proto.h):
 *   ESP32 -> K210: UART0 TX, which the K210 reads on its IO6 (the USB chip listens too, harmlessly).
 *     "APPOFFER <id hex> <size>\n" every 5 s while the K210 reports another program.
 *     Block: 0xA5 'M' 'X' 'B' | u32 offset | u16 length | u32 CRC-32 of the data | data   (little endian)
 *   K210 -> ESP32: SPI chunks with ML_F_APPGET (offset in `check`) and ML_F_APPINFO (24-byte payload:
 *     'MXI1' | 16-byte id of the installed program | state 0 unknown, 1 ok, 2 trial, 3 rolled back | 3 x 0).
 */
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define K210APP_BLOCK 1024

void k210app_begin(void);
void k210app_request(uint32_t offset);            /* SPI task: the K210 wants this block (does not block) */
void k210app_info(const uint8_t *p, int n);       /* SPI task: what the K210 runs */
void k210app_tick(void);                          /* about once a second */
bool k210app_matches(void);                       /* the K210 runs this firmware's program and has confirmed it */
bool k210app_uart_busy(void);                     /* a transfer is going on: keep UART0 quiet */
void k210app_json(char *out, size_t n);           /* for /info */
