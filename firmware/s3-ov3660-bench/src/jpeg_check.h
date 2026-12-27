// Checks that a JPEG from the camera is whole, without decoding the picture: walks through the compressed data code by
// code and counts the blocks. If bytes are missing or changed, the rest of the picture is shifted and tinted, and the
// walk ends with the wrong number of blocks, at an impossible code, or too early or late. It also follows the average
// colour of the blocks: each is stored as the difference from the one before, so a wrong one can end up brighter than
// white. A change that leaves the count and the range alone is not found (about 1 in 50 when a stretch of data is wrong).
// Baseline JPEG with one scan, as the camera modules make them. Anything else counts as "unknown", not as damaged.
// Needs no ESP code: firmware/test_jpeg_check runs it on a PC.
#pragma once
#include <stdint.h>
#include <stddef.h>
#include <string.h>

// Size of the picture in a JPEG, from its header
inline bool jpeg_size(const uint8_t *d, size_t n, uint16_t *w, uint16_t *h) {
  if (n < 4 || d[0] != 0xFF || d[1] != 0xD8) return false;
  for (size_t i = 2; i + 9 <= n && d[i] == 0xFF; i += 2 + (d[i + 2] << 8 | d[i + 3])) {
    const int m = d[i + 1];
    if (m < 0xC0 || m > 0xCF || m == 0xC4 || m == 0xC8 || m == 0xCC) continue;
    *h = (uint16_t)(d[i + 5] << 8 | d[i + 6]);
    *w = (uint16_t)(d[i + 7] << 8 | d[i + 8]);
    return *w && *h;
  }
  return false;
}

enum JpegState : uint8_t { JPEG_WHOLE, JPEG_DAMAGED, JPEG_UNKNOWN };

struct JpegCheck {
  static constexpr int FAST = 9;                // codes up to this many bits take one look-up
  static constexpr int HEAD = 1024;
  uint8_t head[HEAD];                           // header of the last picture: the tables are only built again when it changes
  int headLen = 0;
  uint16_t fast[2][1 << FAST];                  // for the AC tables, 2 and 3: bits to skip | steps << 8; 0 = longer code or none
  int32_t maxCode[4][17];                       // DC tables 0 and 1, AC tables 2 and 3, as in the JPEG standard
  int16_t valOff[4][17];
  uint8_t vals[4][256];
  uint8_t blockDc[10], blockAc[10], blockComp[10];      // for each block of an MCU: tables, and colour component
  int32_t limit[3];                             // largest average of a block, in steps of its component
  int blocks = 0;                               // per MCU
  uint32_t mcus = 0;
  int restart = 0;
  int scan = 0;                                 // where the compressed data begins

  static int be(const uint8_t *p) { return p[0] << 8 | p[1]; }

  // An AC code stands for the values it moves on and for the number of bits behind it.
  static constexpr int END = 128;               // "the rest of the block is empty"
  static int steps(int v) { return v == 0 ? END : (v >> 4) + 1; }

  // The slow way: length of the code at the top of acc and what it stands for, 0 if there is no such code
  int code(int t, uint32_t acc, int *v) const {
    for (int len = 1; len <= 16; len++) {
      int c = (int)(acc >> (32 - len));
      if (c <= maxCode[t][len]) { *v = vals[t][(uint8_t)(c + valOff[t][len])]; return len; }
    }
    return 0;
  }

  bool table(int t, const uint8_t *p, int room) {
    int n = 0;
    for (int i = 0; i < 16; i++) n += p[i];
    if (n > 256 || 16 + n > room) return false;
    memset(vals[t], 0, sizeof vals[t]);
    memcpy(vals[t], p + 16, n);
    if (t >= 2) memset(fast[t - 2], 0, sizeof fast[0]);
    int next = 0, k = 0;
    for (int len = 1; len <= 16; len++) {
      valOff[t][len] = (int16_t)(k - next);
      for (int i = 0; i < p[len - 1]; i++, k++, next++) {
        if (next >= 1 << len) return false;
        if (t < 2 || len > FAST) continue;
        uint16_t e = (uint16_t)((len + (vals[t][k] & 15)) | steps(vals[t][k]) << 8);
        for (int j = 0; j < 1 << (FAST - len); j++) fast[t - 2][next << (FAST - len) | j] = e;
      }
      maxCode[t][len] = p[len - 1] ? next - 1 : -1;
      next <<= 1;
    }
    return true;
  }

  bool readHeader(const uint8_t *d, size_t n) {
    if (headLen && n > (size_t)headLen && !memcmp(d, head, headLen)) return true;
    headLen = 0;
    if (n < 4 || d[0] != 0xFF || d[1] != 0xD8) return false;
    int comp = 0, id[4] = {}, hv[4] = {}, tq[4] = {}, q0[4] = {}, w = 0, h = 0;
    unsigned have = 0;
    restart = 0;
    for (size_t i = 2; i + 4 <= n;) {
      if (d[i] != 0xFF) return false;
      int m = d[i + 1], len = be(d + i + 2);
      if (len < 2 || i + 2 + len > n) return false;
      const uint8_t *p = d + i + 4, *end = d + i + 2 + len;
      if (m == 0xC0 || m == 0xC1) {
        if (len < 8 || p[0] != 8) return false;
        h = be(p + 1); w = be(p + 3); comp = p[5];
        if ((comp != 1 && comp != 3) || len < 8 + 3 * comp || !w || !h) return false;
        for (int c = 0; c < comp; c++) { id[c] = p[6 + 3 * c]; hv[c] = p[7 + 3 * c]; tq[c] = p[8 + 3 * c] & 3; }
      } else if (m > 0xC1 && m < 0xD0 && m != 0xC4 && m != 0xC8 && m != 0xCC) {
        return false;                           // progressive and others
      } else if (m == 0xC4) {
        while (p < end) {
          int t = (p[0] >> 4) * 2 + (p[0] & 15);
          if ((p[0] >> 4) > 1 || (p[0] & 15) > 1 || end - p < 17 || !table(t, p + 1, (int)(end - p) - 1)) return false;
          have |= 1u << t;
          int k = 0;
          for (int j = 1; j <= 16; j++) k += p[j];
          p += 17 + k;
        }
      } else if (m == 0xDB) {
        for (; p < end; p += 65) {
          if (p[0] > 3 || end - p < 65) return false;       // 16-bit steps don't occur in baseline
          q0[p[0]] = p[1];
        }
      } else if (m == 0xDD) {
        if (len < 4) return false;
        restart = be(p);
      } else if (m == 0xDA) {
        if (!comp || len < 6 + 2 * comp || p[0] != comp) return false;
        int hm = 1, vm = 1;
        for (int c = 0; c < comp; c++) {
          if (!(hv[c] >> 4) || !(hv[c] & 15)) return false;
          if (hv[c] >> 4 > hm) hm = hv[c] >> 4;
          if ((hv[c] & 15) > vm) vm = hv[c] & 15;
        }
        blocks = 0;
        for (int c = 0; c < comp; c++) {
          int dc = p[2 + 2 * c] >> 4, ac = p[2 + 2 * c] & 15;
          if (p[1 + 2 * c] != id[c] || dc > 1 || ac > 1 || !(have >> dc & 1) || !(have >> (2 + ac) & 1)) return false;
          int nb = comp == 1 ? 1 : (hv[c] >> 4) * (hv[c] & 15);
          if (blocks + nb > 10 || !q0[tq[c]]) return false;
          limit[c] = 1024 / q0[tq[c]] + 1;
          while (nb--) { blockDc[blocks] = (uint8_t)dc; blockComp[blocks] = (uint8_t)c; blockAc[blocks++] = (uint8_t)(2 + ac); }
        }
        if (comp == 1) hm = vm = 1;
        mcus = (uint32_t)((w + 8 * hm - 1) / (8 * hm)) * ((h + 8 * vm - 1) / (8 * vm));
        scan = (int)(i + 2 + len);
        if (scan <= HEAD) { memcpy(head, d, scan); headLen = scan; }
        return true;
      }
      i += 2 + len;
    }
    return false;
  }

  // n: length up to and including the end marker FF D9
  JpegState check(const uint8_t *d, size_t n) {
    if (!readHeader(d, n)) return JPEG_UNKNOWN;
    if (n < (size_t)scan + 2 || d[n - 2] != 0xFF || d[n - 1] != 0xD9) return JPEG_DAMAGED;
    const uint8_t *p = d + scan, *end = d + n - 2;
    uint32_t acc = 0;                           // the next bits, from the top
    int bits = 0, extra = 0;                    // valid bits in acc; how many of them are made up, behind the end
    auto fill = [&]() {
      while (bits <= 24) {
        uint32_t c = 0;
        if (p < end && *p != 0xFF) c = *p++;
        else if (end - p > 1 && p[1] == 0) { c = 0xFF; p += 2; }
        else extra += 8;                        // the end, or a marker
        acc |= c << (24 - bits);
        bits += 8;
      }
    };
    uint32_t untilRestart = restart ? restart : mcus + 1;
    int nextRst = 0;
    int32_t dc[3] = {};
    for (uint32_t m = 0; m < mcus; m++) {
      if (!untilRestart) {
        if (bits - extra >= 8 || end - p < 2 || p[0] != 0xFF || p[1] != 0xD0 + nextRst) return JPEG_DAMAGED;
        p += 2; acc = 0; bits = extra = 0;
        dc[0] = dc[1] = dc[2] = 0;
        nextRst = (nextRst + 1) & 7;
        untilRestart = restart;
      }
      untilRestart--;
      if (extra > 64) return JPEG_DAMAGED;      // the data ended long before the picture did
      for (int b = 0; b < blocks; b++) {
        // The first value: its difference from the block before
        if (bits < 16) fill();
        int size, len = code(blockDc[b], acc, &size);
        if (!len || size > 15) return JPEG_DAMAGED;
        if (len + size > bits) { acc <<= len; bits -= len; len = 0; fill(); }
        acc <<= len;                            // less than 32: at most 16, and 15 below
        if (size) {
          int32_t v = (int32_t)(acc >> (32 - size));
          if (!(acc >> 31)) v -= (1 << size) - 1;
          acc <<= size;
          int c = blockComp[b];
          dc[c] += v;
          if (dc[c] > limit[c] || dc[c] < -limit[c]) return JPEG_DAMAGED;     // brighter than white, or the like
        }
        bits -= len + size;
        // The other 63: only counted
        const int t = blockAc[b];
        for (int k = 1; k < 64;) {
          if (bits < 16) fill();
          int e = fast[t - 2][acc >> (32 - FAST)], take = e & 0xFF;
          k += e >> 8;
          if (!e) {
            int v, n = code(t, acc, &v);
            if (!n) return JPEG_DAMAGED;
            k += steps(v);
            take = n + (v & 15);
          }
          if (k > 64 && k < END) return JPEG_DAMAGED;       // more than 64 values in a block
          if (take > bits) { take -= bits; acc = 0; bits = 0; fill(); }
          acc = take < 32 ? acc << take : 0;
          bits -= take;
        }
      }
    }
    // Everything must be used up now, except for the bits that fill the last byte.
    return p == end && bits - extra >= 0 && bits - extra < 8 ? JPEG_WHOLE : JPEG_DAMAGED;
  }
};

// Decides for each picture whether it may be sent. Going through every picture would take a good part of a processor, so
// that happens when the size differs by more than an eighth from the usual one, and for every 30th picture anyway.
// The OV3660 sometimes changes to a finer compression in the middle of a picture (seen on 2026-12-27: half as large again,
// with wrong colours from there on). Such a picture can be whole for the check above. So one that is suddenly larger by
// more than a quarter is held back as well, unless the next one is just as large: then the view has changed.
// After 12 damaged ones in a row everything is sent, because a bad picture is better than none. Every 30th is still
// looked at, and the first good one among them ends that.
struct PictureFilter {
  static constexpr int EVERY = 30, GIVE_UP = 12;
  JpegCheck jpeg;
  uint32_t usual = 0;                           // size of the good pictures lately, in bytes
  uint32_t checked = 0, bad = 0;                // bad: held back
  uint32_t large = 0;                           // of these, whole but suddenly larger
  int since = 0, row = 0;
  bool larger = false;                          // the last one was held back because of its size
  bool off = false;                             // everything is sent at the moment
  uint32_t gave_up = 0;                         // how often that began

  void restart() { usual = 0; since = row = 0; larger = off = false; }     // the camera was started again

  bool good(const uint8_t *d, size_t n) {
    if (off) {
      if (++since < EVERY) return true;
      since = 0;
      checked++;
      if (jpeg.check(d, n) != JPEG_DAMAGED) { restart(); usual = n; }
      return true;
    }
    if (usual && n < usual + usual / 8 && n > usual - usual / 8 && ++since < EVERY) { larger = false; return true; }
    since = 0;
    checked++;
    if (jpeg.check(d, n) == JPEG_DAMAGED) {
      bad++;
      if (++row >= GIVE_UP) { off = true; gave_up++; }
      return false;
    }
    row = 0;
    if (usual && n > usual + usual / 4) {
      larger = !larger;
      if (larger) { bad++; large++; return false; }
      usual = n;                                // twice in a row: the view has changed
    } else larger = false;
    usual = usual ? (usual * 3 + n) / 4 : n;
    return true;
  }
};
