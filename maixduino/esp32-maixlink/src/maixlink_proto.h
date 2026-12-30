/* maixlink wire protocol: K210 (SPI master) <-> ESP32 (SPI slave), firmware 1.0.
 *
 * All multi-byte fields in this file are LITTLE-ENDIAN (both chips are LE).
 * (The MXF1 record *inside* the payload keeps the hub's BIG-endian lengths.)
 *
 * ---------------------------------------------------------------- pins / bus
 * VSPI, SPI mode 0, MSB first. MOSI 14, MISO 23, SCLK 18, CS 5 (active low,
 * driven by the K210 as a GPIO), READY 25 (ESP32 output, high = a receive
 * buffer is armed). Tested clock 30 MHz (2.58 MB/s); 40 MHz corrupted data.
 *
 * Master sequence for every transaction:
 *   1. wait until READY is high
 *   2. CS low, clock out N bytes (full duplex: MISO returns the status struct
 *      in the first 32 bytes), CS high
 *   3. wait >= 20 us before sampling READY again (READY can still read high for
 *      a few us after CS rises, until the ESP32 ISR lowers it). Up to 2 buffers
 *      are armed, so READY is often high again immediately.
 * N must be a multiple of 4 (ESP32 slave DMA writes whole 32-bit words), at
 * least 16, at most ML_TRANS_MAX (16384). Pad with any bytes; padding is
 * ignored because the header carries the payload length.
 * After power-up / EN release READY is low until the slave is armed (about
 * 100-300 ms after EN high). Ignore READY before the ESP32 has booted.
 *
 * ------------------------------------------------------- MOSI: chunk header
 * offset size field
 *   0     4   magic        'M','L','K','1'  (0x4D 0x4C 0x4B 0x31)
 *   4     2   seq          u16, +1 for every DATA transaction, wraps 65535->0
 *   6     1   flags        bit0 FIRST  first chunk of an MXF1 record
 *                          bit1 LAST   last chunk of the record (single-chunk
 *                                      record: FIRST|LAST = 0x03)
 *                          bit2 POLL   no payload, just read the status
 *                                      (seq/len/check ignored, not counted)
 *                          bit3 SUM32  check = sum of payload bytes mod 2^32
 *                                      (else check = CRC-32, see below)
 *                          bit4 APPGET (1.1) send camera-program block at
 *                                      offset `check` on UART0, see k210app.h
 *                          bit5 APPINFO (1.1) payload says which camera
 *                                      program the K210 runs, see k210app.h
 *                          APPGET/APPINFO are sent with POLL set too, so
 *                          firmware 1.0 ignores them.
 *   7     1   reserved     0
 *   8     2   len          payload length, 0..16368 (ML_PAYLOAD_MAX)
 *  10     2   reserved     0
 *  12     4   check        CRC-32 of the payload (zlib/binascii.crc32,
 *                          poly 0x04C11DB7 reflected, init/xorout 0xFFFFFFFF)
 *                          or, with SUM32, sum(payload) & 0xFFFFFFFF
 *  16   len   payload
 *
 * Record = concatenation of the payloads FIRST..LAST (consecutive seq) and
 * must be exactly one hub frame:
 *   b'MXF1' + u32 BE meta_len + u32 BE jpeg_len + meta JSON + JPEG
 * (12 + meta_len + jpeg_len bytes; meta_len <= 8192, jpeg_len <= 204800,
 * record <= ring size, printed at boot as "RING <bytes>").
 * The ESP32 forwards only complete, check-valid, MXF1-consistent records. A
 * FIRST while a record is open abandons the open one; a seq gap or bad check
 * abandons the open record (the rest of it is ignored until the next FIRST).
 *
 * --------------------------------------------- MISO: status (first 32 bytes)
 * offset size field
 *   0     4   magic        'M','L','S','1'
 *   4     1   fw_major     1
 *   5     1   fw_minor     0
 *   6     1   flags        bit0 wifi_up (has IP)   bit1 link_up (TCP stream
 *                          to hub open; UDP build: socket ready)
 *                          bit2 udp_build          bit3 record_open (a
 *                          FIRST was accepted, LAST not yet seen)
 *   7     1   rec_slots    free record descriptors (0..16)
 *   8     2   ring_free_kb free ring space in KiB (a record must fit)
 *  10     2   last_seq     seq of the last valid DATA chunk received
 *  12     4   forwarded    records fully sent to the hub
 *  16     4   dropped      records dropped (ring full, stale, send failure)
 *  20     4   bad          bad chunks/records (magic, len, check, seq, MXF1)
 *  24     2   last_error   ML_ERR_* below (most recent error, sticky)
 *  26     2   status_seq   +1 every status refresh
 *  28     4   status_sum   sum of bytes 0..27, mod 2^32 (discard if wrong:
 *                          the struct can tear while the master reads it)
 *  32..       zero
 * The struct is refreshed after every completed transaction, but the slave
 * DMA may already have prefetched the next transaction's first bytes, so the
 * values are typically 1-2 transactions old. Bytes after offset 31 are 0.
 */
#pragma once
#include <stdint.h>

#define ML_FW_MAJOR 1
#define ML_FW_MINOR 1

#define ML_TRANS_MAX   16384
#define ML_HDR_LEN     16
#define ML_PAYLOAD_MAX (ML_TRANS_MAX - ML_HDR_LEN)
#define ML_STATUS_LEN  32

#define ML_F_FIRST 0x01
#define ML_F_LAST  0x02
#define ML_F_POLL  0x04
#define ML_F_SUM32 0x08
#define ML_F_APPGET  0x10   /* 1.1: no payload, `check` = offset of the camera-program block wanted (k210app.h) */
#define ML_F_APPINFO 0x20   /* 1.1: payload = what the K210 runs (k210app.h), CRC-32 checked */

#define ML_S_WIFI    0x01
#define ML_S_LINK    0x02
#define ML_S_UDP     0x04
#define ML_S_RECOPEN 0x08

enum {
    ML_ERR_NONE = 0,
    ML_ERR_BAD_MAGIC = 1,     /* chunk header magic wrong */
    ML_ERR_BAD_LEN = 2,       /* len > payload max or > bytes clocked */
    ML_ERR_BAD_CHECK = 3,     /* payload CRC/sum mismatch */
    ML_ERR_BAD_SEQ = 4,       /* chunk without FIRST, or seq gap */
    ML_ERR_BAD_RECORD = 5,    /* assembled record is not a valid MXF1 frame */
    ML_ERR_TOO_BIG = 6,       /* record larger than the ring */
    ML_ERR_RING_FULL = 7,     /* no room (oldest is being sent): new record dropped */
    ML_ERR_CONNECT = 8,       /* TCP connect to hub failed */
    ML_ERR_SEND = 9,          /* TCP send failed */
    ML_ERR_WATCHDOG = 10,     /* no TCP progress for 10 s: socket reset */
    ML_ERR_WIFI_DOWN = 11,    /* Wi-Fi lost */
    ML_ERR_HUB_CLOSED = 12,   /* hub closed/answered the stream */
    ML_ERR_STALE = 13,        /* record older than ML_MAX_AGE_MS dropped */
    ML_ERR_SHORT = 14,        /* transaction shorter than 16 bytes */
};

typedef struct __attribute__((packed)) {
    uint8_t  magic[4];   /* "MLK1" */
    uint16_t seq;
    uint8_t  flags;
    uint8_t  rsv0;
    uint16_t len;
    uint16_t rsv1;
    uint32_t check;
} ml_chunk_hdr_t;

typedef struct __attribute__((packed)) {
    uint8_t  magic[4];   /* "MLS1" */
    uint8_t  fw_major;
    uint8_t  fw_minor;
    uint8_t  flags;
    uint8_t  rec_slots;
    uint16_t ring_free_kb;
    uint16_t last_seq;
    uint32_t forwarded;
    uint32_t dropped;
    uint32_t bad;
    uint16_t last_error;
    uint16_t status_seq;
    uint32_t status_sum;
} ml_status_t;

_Static_assert(sizeof(ml_chunk_hdr_t) == ML_HDR_LEN, "chunk header must be 16 bytes");
_Static_assert(sizeof(ml_status_t) == ML_STATUS_LEN, "status must be 32 bytes");

/* UDP build only (experimental): each record is split into datagrams to
 * <hub>:19998, each = 16-byte header + up to 1400 bytes:
 *   0 'MXU1' | 4 u32 BE record_no | 8 u16 BE chunk_idx | 10 u16 BE chunk_cnt
 *   | 12 u32 BE record_len | 16 data (record bytes chunk_idx*1400 ...) */
#define ML_UDP_PORT 19998
#define ML_UDP_DATA 1400
