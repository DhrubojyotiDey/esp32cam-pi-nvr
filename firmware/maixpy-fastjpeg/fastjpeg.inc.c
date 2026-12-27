// ---------------------------------------------------------------------------
// Fast RGB565 -> JPEG 4:2:0 encoder for the MaixDuino surveillance feed (2026-12-26).
// Selected with img.compress(quality=100+q), q = 1..100 is the normal JPEG quality.
//  * every 16-pixel MCU row is an independent restart segment (DRI + RSTn), so the
//    two K210 cores encode alternate rows with no bit-stitching afterwards
//  * RGB565 -> YCbCr through per-byte lookup tables (the formula is linear, so the
//    two bytes of a pixel contribute independently); chroma is the 2x2 average
//  * integer quantisation (64-bit multiply by a fixed-point reciprocal)
//  * 64-bit Huffman bit accumulator, bounds checked once per MCU row
// Same quantisation and Huffman tables as the stock encoder: any JPEG decoder reads it.
// ---------------------------------------------------------------------------
#define FJ_ROWS_MAX 64
#pragma GCC push_options
#pragma GCC optimize ("O2")

static int16_t fj_ylo[256], fj_yhi[256];
static uint64_t fj_uvlo[256], fj_uvhi[256];   // (U+bias) | (V+bias)<<32, x256 fixed point
static uint8_t fj_nbits[2048];
#define FJ_UVB 65536
static int fj_tables_ready = 0;
static int32_t fj_qr_y[64], fj_qr_uv[64];
static int32_t fj_thr_y[64], fj_thr_uv[64];
static int32_t fj_qe_y[64], fj_qe_uv[64], fj_te_y[64], fj_te_uv[64];   // per frame: incl. auto-levels gain
static int fj_dcoff = 0;
static int fj_gain = 256, fj_mid = 128;   // |coef| below this quantises to 0: skip the multiply      // natural order, Q20 reciprocal incl. AAN scaling
static int fj_qr_quality = -1;

typedef struct {
    const uint16_t *pix;
    int w, h, rows;
    uint8_t *area[2];
    uint8_t *area_end[2];
    int rowoff[FJ_ROWS_MAX];
    int rowlen[FJ_ROWS_MAX];
    volatile int overflow[2];
    volatile uint64_t cyc[2];
} fj_job_t;
static fj_job_t fj_job;
// Auto-levels (quality 201..300): luma tone curve from the previous frame's histogram, so a hazy
// or washed-out picture is stretched to full contrast; adapts by itself to day and night.
static int fj_cgain = 256;                 // chroma gain, Q8 (follows the luma stretch)
static uint32_t fj_hist[2][256];
static int fj_lv_lo = 0, fj_lv_hi = 255 << 4;   // smoothed black/white points, Q4
static int fj_levels_on = 0;
static int fj_work[2][4][64] __attribute__((aligned(64)));   // per-core blk/u/v/zq in .bss (not on the task stack)   // core 0: convert, dct, quant, huffman cycles

static void fj_init_tables(void)
{
    // stored pixel (little-endian uint16) = lo byte RRRRRGGG | hi byte GGGBBBBB (byte-swapped RGB565)
    for (int b = 0; b < 256; b++) {
        int r5 = b >> 3, r8 = (r5 << 3) | (r5 >> 2);
        int g_lo = ((b & 7) << 5) | ((b >> 1) & 3);      // G8 bits that come from the lo byte
        int g_hi = (b >> 5) << 2;                         // G8 bits that come from the hi byte
        int b5 = b & 0x1F, b8 = (b5 << 3) | (b5 >> 2);
        // fixed point x256; Y has -128 folded into the lo table
        fj_ylo[b] = (int16_t)( 76.544f * r8 + 150.272f * g_lo - 32768.0f + 0.5f);
        fj_yhi[b] = (int16_t)(150.272f * g_hi + 29.184f * b8 + 0.5f);
        int ulo = (int)(-43.1964f * r8 - 84.8036f * g_lo), uhi = (int)(-84.8036f * g_hi + 128.0f * b8);
        int vlo = (int)(128.0f * r8 - 107.1841f * g_lo), vhi = (int)(-107.1841f * g_hi - 20.8159f * b8);
        fj_uvlo[b] = (uint64_t)(ulo + FJ_UVB) | ((uint64_t)(vlo + FJ_UVB) << 32);
        fj_uvhi[b] = (uint64_t)(uhi + FJ_UVB) | ((uint64_t)(vhi + FJ_UVB) << 32);
    }
    for (int a = 0; a < 2048; a++) { int l = 0; while ((1 << l) <= a) l++; fj_nbits[a] = l; }
    fj_tables_ready = 1;
}

typedef struct { uint64_t acc; int n; uint8_t *p; } fj_bits_t;

static inline void fj_put(fj_bits_t *b, uint32_t code, int len)
{
    b->acc = (b->acc << len) | code;
    b->n += len;
    if (b->n >= 32) {
        for (int k = 0; k < 4; k++) {
            b->n -= 8;
            uint8_t c = (uint8_t)(b->acc >> b->n);
            *b->p++ = c;
            if (c == 0xFF) *b->p++ = 0;
        }
    }
}

static inline void fj_flush(fj_bits_t *b)
{
    if (b->n & 7) {                       // pad the segment with 1-bits
        int pad = 8 - (b->n & 7);
        b->acc = (b->acc << pad) | ((1u << pad) - 1);
        b->n += pad;
    }
    while (b->n > 0) {
        b->n -= 8;
        uint8_t c = (uint8_t)(b->acc >> b->n);
        *b->p++ = c;
        if (c == 0xFF) *b->p++ = 0;
    }
    b->acc = 0;
}

static inline void fj_mag(int v, uint32_t *bits, int *len)
{
    int a = v < 0 ? -v : v;
    int l = a < 2048 ? fj_nbits[a] : 32 - __builtin_clz((unsigned)a);
    *len = l;
    *bits = (uint32_t)(v < 0 ? v - 1 : v) & ((1u << l) - 1);
}

static int fj_block(fj_bits_t *b, int *blk, int *zq, const int32_t *qr, const int32_t *thr, int dc_prev,
                    const uint16_t (*HTDC)[2], const uint16_t (*HTAC)[2], int dcoff)
{
    int t0, t1, t2, t3, t4, t5, t6, t7, t10, t11, t12, t13, z1, z2, z3, z4, z5, z11, z13;
    int *p;
    for (p = blk; p < blk + 64; p += 8) {          // rows
        t0 = p[0] + p[7]; t7 = p[0] - p[7];
        t1 = p[1] + p[6]; t6 = p[1] - p[6];
        t2 = p[2] + p[5]; t5 = p[2] - p[5];
        t3 = p[3] + p[4]; t4 = p[3] - p[4];
        t10 = t0 + t3; t13 = t0 - t3; t11 = t1 + t2; t12 = t1 - t2;
        p[0] = t10 + t11; p[4] = t10 - t11;
        z1 = MULTIPLY(t12 + t13, FIX_0_707106781);
        p[2] = t13 + z1; p[6] = t13 - z1;
        t10 = t4 + t5; t11 = t5 + t6; t12 = t6 + t7;
        z5 = MULTIPLY(t10 - t12, FIX_0_382683433);
        z2 = MULTIPLY(t10, FIX_0_541196100) + z5;
        z4 = MULTIPLY(t12, FIX_1_306562965) + z5;
        z3 = MULTIPLY(t11, FIX_0_707106781);
        z11 = t7 + z3; z13 = t7 - z3;
        p[5] = z13 + z2; p[3] = z13 - z2; p[1] = z11 + z4; p[7] = z11 - z4;
    }
    for (p = blk; p < blk + 8; p++) {              // columns
        t0 = p[0] + p[56]; t7 = p[0] - p[56];
        t1 = p[8] + p[48]; t6 = p[8] - p[48];
        t2 = p[16] + p[40]; t5 = p[16] - p[40];
        t3 = p[24] + p[32]; t4 = p[24] - p[32];
        t10 = t0 + t3; t13 = t0 - t3; t11 = t1 + t2; t12 = t1 - t2;
        p[0] = t10 + t11; p[32] = t10 - t11;
        z1 = MULTIPLY(t12 + t13, FIX_0_707106781);
        p[16] = t13 + z1; p[48] = t13 - z1;
        t10 = t4 + t5; t11 = t5 + t6; t12 = t6 + t7;
        z5 = MULTIPLY(t10 - t12, FIX_0_382683433);
        z2 = MULTIPLY(t10, FIX_0_541196100) + z5;
        z4 = MULTIPLY(t12, FIX_1_306562965) + z5;
        z3 = MULTIPLY(t11, FIX_0_707106781);
        z11 = t7 + z3; z13 = t7 - z3;
        p[40] = z13 + z2; p[24] = z13 - z2; p[8] = z11 + z4; p[56] = z11 - z4;
    }
    blk[0] += dcoff;
    for (int i = 0; i < 64; i++) {
        int v = blk[i], th = thr[i];
        zq[s_jpeg_ZigZag[i]] = ((unsigned)(v + th) < (unsigned)(2 * th)) ? 0 : (int)(((int64_t)v * qr[i] + (1 << 19)) >> 20);
    }
    int last = 63;
    while (last > 0 && zq[last] == 0) last--;
    uint32_t bits; int len;
    int diff = zq[0] - dc_prev;
    fj_mag(diff, &bits, &len);
    fj_put(b, HTDC[len][0], HTDC[len][1]);
    if (len) fj_put(b, bits, len);
    int run = 0;
    for (int k = 1; k <= last; k++) {
        int v = zq[k];
        if (!v) { run++; continue; }
        while (run > 15) { fj_put(b, HTAC[0xF0][0], HTAC[0xF0][1]); run -= 16; }
        fj_mag(v, &bits, &len);
        const uint16_t *h = HTAC[(run << 4) + len];
        fj_put(b, ((uint32_t)h[0] << len) | bits, h[1] + len);
        run = 0;
    }
    if (last != 63) fj_put(b, HTAC[0][0], HTAC[0][1]);
    return zq[0];
}

static int fj_rows(int ps)
{
    fj_job_t *j = &fj_job;
    uint8_t *out = j->area[ps];
    const int w = j->w;
    int *blk = fj_work[ps][0], *ub = fj_work[ps][1], *vb = fj_work[ps][2], *zq = fj_work[ps][3];
    uint64_t c0 = read_cycle();
    const int levels = fj_levels_on;
    uint32_t *hist = fj_hist[ps];
    if (levels) memset(hist, 0, sizeof(fj_hist[0]));
    for (int r = ps; r < j->rows; r += 2) {
        fj_bits_t b = { 0, 0, out };
        int dcy = 0, dcu = 0, dcv = 0;
        const uint16_t *row0 = j->pix + (r * 16) * w;
        for (int x0 = 0; x0 < w; x0 += 16) {
            if (j->area_end[ps] - b.p < 4096) { j->overflow[ps] = 1; return -1; }   // worst-case MCU < 2 KB
            // 4 luma blocks: (0,0) (8,0) (0,8) (8,8)
            for (int by = 0; by < 2; by++) {
                for (int bx = 0; bx < 2; bx++) {
                    int *d = blk;
                    for (int yy = 0; yy < 8; yy++) {
                        const uint8_t *s = (const uint8_t *)(row0 + (by * 8 + yy) * w + x0 + bx * 8);
                        for (int xx = 0; xx < 8; xx++, s += 2)
                            *d++ = (fj_ylo[s[0]] + fj_yhi[s[1]] + 128) >> 8;
                        if (levels) hist[d[-8] + 128]++;
                    }
                    dcy = fj_block(&b, blk, zq, fj_qe_y, fj_te_y, dcy, YDC_HT, YAC_HT, fj_dcoff);
                }
            }
            // chroma: 2x2 average
            for (int yy = 0; yy < 8; yy++) {
                const uint8_t *s0 = (const uint8_t *)(row0 + (yy * 2) * w + x0);
                const uint8_t *s1 = s0 + 2 * w;
                for (int xx = 0; xx < 8; xx++, s0 += 4, s1 += 4) {
                    uint64_t s = fj_uvlo[s0[0]] + fj_uvhi[s0[1]] + fj_uvlo[s0[2]] + fj_uvhi[s0[3]]
                               + fj_uvlo[s1[0]] + fj_uvhi[s1[1]] + fj_uvlo[s1[2]] + fj_uvhi[s1[3]];
                    ub[yy * 8 + xx] = ((int)(uint32_t)s - 8 * FJ_UVB + 512) >> 10;
                    vb[yy * 8 + xx] = ((int)(s >> 32) - 8 * FJ_UVB + 512) >> 10;
                }
            }
            dcu = fj_block(&b, ub, zq, fj_qe_uv, fj_te_uv, dcu, UVDC_HT, UVAC_HT, 0);
            dcv = fj_block(&b, vb, zq, fj_qe_uv, fj_te_uv, dcv, UVDC_HT, UVAC_HT, 0);
        }
        fj_flush(&b);
        j->rowoff[r] = out - j->area[ps];
        j->rowlen[r] = b.p - out;
        out = b.p;
    }
    j->cyc[ps] = read_cycle() - c0;
    return 0;
}

static void fj_levels_update(void)
{
    uint32_t tot = 0, h[256];
    for (int i = 0; i < 256; i++) { h[i] = fj_hist[0][i] + fj_hist[1][i]; tot += h[i]; }
    if (tot < 1000) return;
    uint32_t c = 0; int lo = 0, hi = 255;
    for (int i = 0; i < 256; i++) { c += h[i]; if (c * 200 >= tot) { lo = i; break; } }          // 0.5 %
    c = 0;
    for (int i = 255; i >= 0; i--) { c += h[i]; if (c * 200 >= tot) { hi = i; break; } }         // 99.5 %
    if (hi - lo < 48) {                       // flat or dark scene: limit the gain (noise at night)
        int mid = (hi + lo) / 2; lo = mid - 24; hi = mid + 24;
    }
    fj_lv_lo += ((lo << 4) - fj_lv_lo) / 4;   // smooth over ~4 frames: no flicker
    fj_lv_hi += ((hi << 4) - fj_lv_hi) / 4;
    int l = fj_lv_lo >> 4, u = fj_lv_hi >> 4;
    if (u <= l) return;
    int g = (int)(((235 - 16) << 8) / (u - l));            // Q8 gain, maps [l,u] -> [16,235]
    if (g > 3 * 256) g = 3 * 256;
    if (g < 256) g = 256;                                   // never reduce contrast
    fj_gain = g; fj_mid = (l + u) / 2;
    fj_cgain = 256 + (g - 256) / 2;                         // keep colours in step, half strength
}

static bool jpeg_compress_fast420(image_t *src, image_t *dst, int quality)
{
    // returns true on overflow, like jpeg_compress()
    uint64_t t_start = read_cycle();
    if (!fj_tables_ready) fj_init_tables();
    int dbg = (quality == 1);
    if (dbg) quality = 50;
    jpeg_init(quality);
    if (fj_qr_quality != quality) {
        for (int i = 0; i < 64; i++) {
            fj_qr_y[i]  = (int32_t)(fdtbl_Y[i]  * 1048576.0f + 0.5f);
            fj_qr_uv[i] = (int32_t)(fdtbl_UV[i] * 1048576.0f + 0.5f);
            fj_thr_y[i]  = (int32_t)(((1 << 19) + fj_qr_y[i] - 1) / fj_qr_y[i]);
            fj_thr_uv[i] = (int32_t)(((1 << 19) + fj_qr_uv[i] - 1) / fj_qr_uv[i]);
        }
        fj_qr_quality = quality;
    }
    {   // effective quantisers: auto-levels is a linear luma stretch, applied in the DCT domain
        int g = fj_levels_on ? fj_gain : 256, cg = fj_levels_on ? fj_cgain : 256;
        for (int i = 0; i < 64; i++) {
            fj_qe_y[i]  = (int32_t)(((int64_t)fj_qr_y[i]  * g)  >> 8);
            fj_qe_uv[i] = (int32_t)(((int64_t)fj_qr_uv[i] * cg) >> 8);
            fj_te_y[i]  = ((1 << 19) + fj_qe_y[i]  - 1) / fj_qe_y[i];
            fj_te_uv[i] = ((1 << 19) + fj_qe_uv[i] - 1) / fj_qe_uv[i];
        }
        // s' = g*(s + 128 - mid) - 2  ->  DC (sum of 64 samples) gets 64*(128 - mid) - 128/g before the gain
        fj_dcoff = fj_levels_on ? 64 * (128 - fj_mid) - (128 * 256) / g : 0;
    }
    uint8_t *buf = dst->pixels;
    int cap = dst->bpp;
    jpeg_buf_t hb = { .idx = 0, .buf = buf, .length = cap, .bitc = 0, .bitb = 0, .realloc = false, .overflow = false };
    jpeg_write_headers(&hb, src->w, src->h, 2, JPEG_SUBSAMPLE_2x2);
    if (hb.overflow) return true;
    // insert DRI (restart every MCU row) just before SOS
    int sos = -1;
    for (int i = hb.idx - 2; i > 1; i--) if (buf[i] == 0xFF && buf[i + 1] == 0xDA) { sos = i; break; }
    if (sos < 0) return true;
    int mcus_per_row = src->w / 16;
    memmove(buf + sos + 6, buf + sos, hb.idx - sos);
    buf[sos] = 0xFF; buf[sos + 1] = 0xDD; buf[sos + 2] = 0; buf[sos + 3] = 4;
    buf[sos + 4] = mcus_per_row >> 8; buf[sos + 5] = mcus_per_row & 0xFF;
    int hdr = hb.idx + 6;

    // work areas: second and last quarters of the destination buffer
    int quarter = (cap / 4) & ~7;
    fj_job.pix = (const uint16_t *)src->pixels;
    fj_job.w = src->w; fj_job.h = src->h; fj_job.rows = src->h / 16;
    fj_job.area[0] = buf + 2 * quarter; fj_job.area_end[0] = buf + 3 * quarter;
    fj_job.area[1] = buf + 3 * quarter; fj_job.area_end[1] = buf + 4 * quarter;
    fj_job.overflow[0] = fj_job.overflow[1] = 0;

    dual_func = &fj_rows;
    fj_rows(0);
    while (dual_func) {};
    if (fj_job.overflow[0] || fj_job.overflow[1]) return true;
    if (fj_levels_on) fj_levels_update();

    // assemble: rows in order, RSTn between them, then EOI (output < 2 quarters)
    uint8_t *o = buf + hdr;
    uint8_t *lim = buf + 2 * quarter - 4;
    for (int r = 0; r < fj_job.rows; r++) {
        const uint8_t *s = fj_job.area[r & 1] + fj_job.rowoff[r];
        int n = fj_job.rowlen[r];
        if (o + n + 2 > lim) return true;
        memcpy(o, s, n); o += n;
        if (r != fj_job.rows - 1) { *o++ = 0xFF; *o++ = 0xD0 + (r & 7); }
    }
    *o++ = 0xFF; *o++ = 0xD9;
    if (dbg) printf("fj cycles core0 %lu core1 %lu total %lu\r\n", (unsigned long)fj_job.cyc[0], (unsigned long)fj_job.cyc[1], (unsigned long)(read_cycle() - t_start));
    dst->bpp = o - buf;
    dst->data = buf;
    return false;
}
#pragma GCC pop_options
