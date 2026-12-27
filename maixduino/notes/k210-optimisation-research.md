# K210 (MaixDuino) camera pipeline: optimisation research

Status: desk research only, 2026-12-20. Nothing here was run on the board. Source facts are quoted from
the MaixPy-v1 source at commit `d8901fd22` (the commit in the installed firmware name
`maixpy_v0.6.3_2_gd8901fd22_minimum.bin`; the files read are byte-identical to `master`). Anything not
read from source or measured on this board is labelled **estimate** or **unverified**.

Measured baseline (this board, minimum firmware, from `maixcam.py` notes and `notes/maixlink-test-plan.md`):
QVGA RGB565, dual buffer, q50, YOLO every 3rd frame: 18.2 fps over the stock Wi-Fi path. Per frame:
capture 5-8 ms, YOLO 26 ms (every 3rd), JPEG 17-18 ms, network 11-27 ms. A QVGA q50 JPEG is about 3.7 KB,
so on the new SPI link (2.58 MB/s SPI, 1.57 MB/s end to end) one frame costs roughly 1.5-2.5 ms of link
time (**estimate** from size / measured rate). Older full-firmware log: JPEG 19 ms, single-buffer capture
37-43 ms (`docs/test-log.md`).

---

## 1. How MaixPy encodes JPEG

### Software only, but already dual-core
- `omv_boardconfig.h`: `#define OMV_HARDWARE_JPEG (0)`. The K210 has no JPEG block; the encoder is
  OpenMV's software baseline encoder (`omv/img/jpeg.c`, AAN scaled float DCT, standard Huffman tables).
  No KPU, FFT accelerator or DMA is used for encoding.
- **It already uses the second core.** For RGB565 input (`bpp == 2`) `jpeg_compress()` sets the global
  `dual_func` to `jpg_bpp2_1x1/2x1/2x2`, encodes the top half of the image on core 0 and spins
  (`while(dual_func){}`) until core 1 has encoded the bottom half into a second bit buffer, then splices
  the two bitstreams (`jpg_bpp2_end`). Core 1 runs `core2_task()` in `maixpy_main.c`: a busy loop that
  calls `dual_func(1)` when set. Core 1 does nothing else in MaixPy (also used once for SD-card preload).
- Grayscale (`bpp == 1`) and Bayer paths are **single-core** loops.

### What sets the cost
- Chroma subsampling is chosen from quality, not exposed as a parameter (`jpeg.c`):
  `q >= 60` -> 4:4:4 (3 DCT blocks per 8x8 pixels), `36..59` -> 4:2:2 (2 blocks), `q <= 35` -> 4:2:0
  (1.5 blocks). The current q50 is 4:2:2. Dropping to q35 cuts DCT/quantise/Huffman blocks by 25%;
  colour conversion per pixel is unchanged. **Estimate:** 10-20% faster encode; measure (E1).
- RGB565 -> YCbCr: on the minimum build `CONFIG_MAIXPY_OMV_CONV_YUV_FAST` is not set, so
  `IMLIB_ENABLE_YUV_LAB_FUNC` is defined and every pixel does 3 calls of `yuv_table()` (24 KB table plus
  a correction lookup with `%` and `/`). The full build uses the direct 192 KB table. The old full-build
  log (19 ms) vs minimum (17-18 ms) suggests this is not a big lever, but the two runs were not controlled
  (quality/scene may differ). **Unverified.**
- Image size: cost is proportional to pixel count. VGA = 4x QVGA. **Estimate:** VGA q50 ~ 70 ms at
  400 MHz (4 x 17.5 ms), i.e. a ~14 fps encode ceiling on its own.
- `img.compress()` vs `img.compressed()` (`py_image.c`): both call the same `jpeg_compress()` into a
  scratch block from `fb_alloc_all()`. `compress()` then memcpy's the JPEG back over the frame buffer
  (in place, fails if larger than the raw image). `compressed()` allocates the JPEG in the GC heap
  (`xalloc`) and leaves the frame intact. Encode time is the same; `compressed()` adds a small copy and
  GC pressure. Keep `compress()` (YOLO already ran on the frame).
- `sensor.set_jpeg_quality` / JPEG pixformat: the GC0328 outputs YCbCr 4:2:2, RGB565 or raw Bayer only
  (GC0328C datasheet; Sipeed DualCamera datasheet). MaixPy's DVP JPEG format case is commented out in
  `sensor.c`. So there is no sensor-side JPEG on this board.

### CPU clock
- `mpconfigboard.h`: `FREQ_CPU_MAX 600000000`, `FREQ_KPU_MAX 600000000`, `FREQ_PLL0_MAX 1200 MHz`,
  defaults CPU 400 MHz (`CONFIG_CPU_DEFAULT_FREQ`), PLL1/KPU 400 MHz. `Maix.freq.set(cpu=, pll1=, kpu_div=)`
  writes `/freq.conf` in SPIFFS and reboots; values above 600 MHz are rejected.
- Sipeed docs: range 26-600 MHz, default 400, "different boards may behave differently, not too high for
  stability". A Sipeed staff forum post (2018) said 600 MHz without raising core voltage and ~800 MHz at
  1.1 V core; U-Boot docs also describe ~600 MHz as the practical overclock. No stability data for
  800 MHz found; MaixPy cannot set it anyway. **Estimate:** encoder is mostly CPU-bound, so 600 MHz could
  give up to ~1.3-1.5x on JPEG; memory-bound parts will scale less.

## 2. Memory on the minimum build

### Exact Kconfig names / defaults (`components/micropython/Kconfig`, `components/boards/Kconfig`)
| Symbol | Kconfig default | Minimum project (`projects/maixpy_k210_minimum/config_defaults.mk`) |
|---|---|---|
| `CONFIG_MAIXPY_GC_HEAP_SIZE` | `0x80000` (512 KB) | `0x80000` |
| `CONFIG_MAIXPY_OMV_MINIMUM` | n | y |
| `CONFIG_MAIXPY_OMV_DOUBLE_BUFF` | y | y |
| `CONFIG_MAIXPY_OMV_CONV_YUV_FAST` | n | n (full build: y) |
| `CONFIG_MAIXPY_THREAD_ENABLE` | y | **not set** (no `_thread`) |
| `CONFIG_MAIXPY_IDE_SUPPORT` | y | not set |
| `CONFIG_CPU_DEFAULT_FREQ` | 400000000 | 400000000 |
| `CONFIG_SENSOR_FREQ` | 24000000 | 24000000 |

There is **no Kconfig symbol for a frame-buffer region size.** `OMV_FB_ALLOC_SIZE` is a plain `#define` in
`omv/boards/MAIX/omv_boardconfig.h`: 300 KB when `OMV_MINIMUM`, 700 KB otherwise (`FB_MAX_ALLOC_TIMES`
50 / 100). `OMV_MINIMUM` comes from `CONFIG_MAIXPY_OMV_MINIMUM` via `imlib_config.h`.

### How memory is actually used (source)
- There is no fixed OMV frame-buffer region on K210. Frame buffers and `fb_alloc` are ordinary
  `malloc()` from the C heap (`fb_alloc.c`, `sensor.c`). The "fb_alloc region" Out-of-Memory seen on the
  full build is simply the C heap running out.
- `sensor.set_framesize()` allocates, per buffer, `w*h*2` (RGB565 display buffer) **plus** `w*h*3`
  (planar RGB888 "AI" buffer that DVP fills for the KPU), for each of `SENSOR_BUFFER_NUM = 2` buffers when
  `dual_buff=True`. The AI buffer is allocated even for grayscale and even if the KPU is never used.
  - QVGA: 384 KB per buffer, 768 KB dual.
  - VGA: 1.536 MB per buffer, 3.07 MB dual.
- Every `compress()`/`compressed()` mallocs `OMV_FB_ALLOC_SIZE` (300 KB on minimum) for the duration of
  the call.
- The GC heap is one `malloc(gc_heap_size)` at boot. `gc_heap_size` is read from `/freq.conf` and can be
  changed **without rebuilding**: `Maix.utils.gc_heap_size(0x60000)` saves it; it applies after the next
  reset. `Maix.utils.heap_free()` reports only the never-touched C heap above the break, not free holes.

### Does VGA fit?
Using the measured figures in `maixvga.py`/`maixcam.py` (system heap ~2.6 MB, model ~1.36 MB):
- VGA single buffer + JPEG scratch, no model: 1.536 + 0.3 = ~1.84 MB -> fits (this is what `maixvga.py`
  does, Pi does the detection).
- VGA single buffer + model + JPEG scratch: ~3.2 MB -> does not fit, even with the GC heap cut to
  128 KB (+384 KB -> ~3.0 MB available). **Estimate**, consistent with the measured ENOMEM.
- VGA dual buffer: 3.07 MB of buffers alone -> does not fit in MaixPy in any configuration.
- A custom build could reclaim the AI buffer (not needed without KPU) and shrink the GC heap, but
  VGA + on-board YOLO in MaixPy would still need a CPU resize to 320x240 RGB888 for the KPU each frame.
  Not worth a custom MaixPy build; this is where native C wins (section 4).

### Source-level bug to be aware of (minimum build only) -- **important, unverified on hardware**
`jpeg_compress()` places core 1's half-image bit buffer at a fixed offset:
`jpeg_buf1.buf = dst->pixels + 1024*512`, length `dst->bpp/2`. `dst` is the `fb_alloc_all()` block,
which is **700 KB on the full build but only 300 KB on the minimum build**. So on the minimum build core 1
writes its part of every colour JPEG (about half of 3.7 KB at q50) 512 KB past the start of a 300 KB
malloc block, i.e. ~212 KB beyond its end, into whatever lies there. The 20-minute / 12000-frame soak
(no crash) suggests it currently lands in unused heap, but any change in allocation order (VGA, a
different GC heap size, LCD on, larger JPEGs) could silently corrupt frame buffers, the KPU model copy
or DMA buffers. Mitigations: keep the current memory layout when tuning; if a custom build is ever made,
change the offset to `dst->bpp/2` (or raise `OMV_FB_ALLOC_SIZE` to >= 700 KB). Grayscale is single-core
and does not use the second buffer.

## 3. Concurrency in MaixPy

- `_thread` is **not compiled** in the minimum build (`CONFIG_MAIXPY_THREAD_ENABLE` not set; `THREADED`
  in `maixcam.py` cannot work there). On the full build, threads are FreeRTOS tasks created with
  `xTaskCreateAtProcessor(0, ...)` -- all on core 0 -- under a GIL (`MICROPY_PY_THREAD_GIL 1`). No true
  parallelism from Python.
- The only use of core 1 is the JPEG split above (and SD preload at boot).
- `machine.SPI.write()` (hardware SPI) -> `sipeed_spi_transfer_data_standard()`: CPU polls the 32-entry
  TX FIFO; **no DMA, blocking, no GIL release.** With 8-bit frames each FIFO entry carries one byte.
  For a ~4 KB frame this is ~1.5 ms, so not worth overlapping.
- `kpu.run_yolo2()` / `kpu.forward()` (`Maix_kpu.c`): start the model with `sipeed_kpu_model_run(..., ai_done)`
  and then **busy-wait** `while (!g_ai_done_flag);`. The KPU itself runs from DMA/interrupts, but Python
  cannot do anything during the 26 ms. (`init_yolo2(..., dma=)` only selects the KPU output DMA mode.)
- So, in MaixPy, the real overlaps available are: DVP double buffering (already on) and JPEG on two
  cores (automatic). SPI sending cannot overlap JPEG and the KPU cannot overlap JPEG.

## 4. Native C alternative

### What exists locally
- `esp32cam-pi-nvr/maixduino/native-pio-probe/` (note: it is in the main repo, not the sync folder):
  PlatformIO `platform = kendryte210`, `framework-maixduino@^0.3.9` (Arduino), board `sipeed-maixduino`.
  It opens the GC0328 through `Sipeed_OV2640` (that library contains GC0328 support), loads the kmodel
  by **XIP pointer** `0x54000000 + 0x500000`, calls `kpuEngine.forward()` then spins on `isForwardOk()`,
  and draws to the LCD. Built, never flashed. No YOLO decode, no network.
- Installed: `platforms/kendryte210` v1.3.0 offers `kendryte-standalone-sdk` (~0.5.6),
  `kendryte-freertos-sdk` and `arduino` (maixduino) frameworks; only `framework-maixduino` and the
  toolchain are downloaded so far.
- **Unverified:** whether the KPU can run with weights read through XIP flash. The SDK computes KPU
  weight addresses as `model_buffer - IOMEM`; MaixPy's `kpu.load(0x500000)` copies the model to RAM
  instead. A native build should do a read-only `w25qxx_read_data(0x500000, ...)` into RAM
  (never write flash below 0xD00000).

### What native C gains (SDK facts)
- `kpu_run_kmodel(ctx, src, dma_ch, done_cb, userdata)` (standalone SDK `lib/drivers/kpu.c`) returns
  immediately; KPU layers advance from the AI interrupt / DMA IRQ (`ai_step`). CPU-side layers
  (quantise/dequantise, etc.) run inside that IRQ handler, so they still take some CPU time.
- SPI has DMA paths: `spi_send_data_normal_dma()` (blocking until DMA done) and
  `spi_handle_data_dma(..., plic_interrupt_t *cb)` (callback, async).
- Both cores are under your control (`register_core1()`), no GC, no 512 KB GC heap, no interpreter.

### Realistic fps (all **estimates**; no published K210 JPEG benchmark was found)
Basis: measured MaixPy JPEG 17-18 ms (QVGA q50, already both cores, in C), YOLO 26 ms, sensor ceiling
unknown (GC0328: 30 fps max at VGA with 24 MHz XCLK; the QVGA mode in MaixPy's `gc0328.c` is a 1/2
subsample of the full 648x488 window, so it should not read out faster than VGA). Measure E0 first.

| Mode | MaixPy now (SPI link) | Native, pipelined |
|---|---|---|
| QVGA, YOLO every frame | ~1000/(7+26+17.5+3) = ~19 fps | sensor-bound, up to ~30 fps if the KPU (26 ms) runs concurrently with JPEG (17.5 ms dual-core) |
| QVGA, YOLO every 3rd | ~26-28 fps | sensor-bound ~30 fps |
| VGA, no YOLO | ~10-13 fps (JPEG ~70 ms) | ~14 fps at 400 MHz q50 dual-core; ~22-28 fps at 600 MHz + q35 (very rough) |
| VGA + YOLO | does not fit | fits in RAM (2 x 614 KB RGB565 + 230 KB AI input + 1.36 MB model, ~3 MB of ~6 MB); needs CPU resize to 320x240 RGB888 per frame |

Recommended split is **not** "core 0 capture+KPU, core 1 JPEG": single-core JPEG would be ~35 ms
(2 x 17.5) and cap at ~28 fps. Better: both cores encode (as MaixPy does), while the KPU and the SPI DMA
run in hardware in the background with callbacks; core 0 does the small YOLO decode between.
Unknown: memory-bandwidth contention when DVP + KPU + two cores run at once.

### Small JPEG encoders for K210
- **OpenMV/MaixPy `jpeg.c`** (MIT, OpenMV) -- already K210-tuned and dual-core; easiest to lift into a
  native build (fix the 512 KB offset above).
- **JPEGENC** by Larry Bank (`bitbank2/JPEGENC`, Apache-2.0) -- RGB565/RGB888/gray input, 4:4:4 or 4:2:0,
  no malloc, ~4 KB RAM. No published numbers for RISC-V.
- **jpge** (Rich Geldreich, public domain) -- used by `esp32-camera`'s `frame2jpg`; simple C++.
- TinyJPEG `tiny_jpeg.h` (public domain) -- simplest, float, likely slowest.

---

## 5. Ranked experiments (hardware), each < 10 REPL lines

Helpers are in `notes/k210_bench.py` (draft, not run). Do E0 first: it bounds everything else.

**E0. Sensor ceiling.** Change: nothing. `import k210_bench as b; b.sensor_ceiling()` (and
`b.sensor_ceiling(size=sensor.VGA, dual=False)` with no model loaded). Expected: <= 30 fps (datasheet),
possibly lower in dim light if auto-exposure lengthens frames. Risk: none. Decides whether >25 fps is even
possible; if ~30, the remaining work is only about fitting YOLO+JPEG into 33 ms.

**E1. JPEG quality / subsampling matrix.** Change: `JPEG_Q`. `b.jpeg_matrix()` prints ms and bytes for q 30,
35, 36, 50, 59, 60, 75, 90. Expected (**estimate**): q35 (4:2:0) 10-20% faster than q50 and smaller;
q>=60 (4:4:4) noticeably slower. Risk: image quality only. Also `b.jpeg_matrix(gray=True)`: the gray path
is single-core in source, so it may not be faster despite fewer blocks -- measure before assuming.

**E2. CPU 600 MHz (and KPU clock).**
```python
from Maix import freq
print(freq.get())          # (cpu, kpu) MHz
freq.set(cpu=600)          # saves /freq.conf and reboots
# after reboot: import k210_bench as b; b.jpeg_matrix(qs=(35,50)); b.yolo_time()
# KPU: freq.set(cpu=600, pll1=500, kpu_div=1)   # KPU = pll1/kpu_div, max 600
# revert: freq.set(cpu=400, pll1=400, kpu_div=1)
```
Expected (**estimate**): JPEG up to ~1.3-1.5x faster, YOLO faster with a higher KPU clock. Risk: crashes or
silent errors; the setting persists across reboots. If the board boot-loops, recovery is erasing the
SPIFFS area (starts at 0xD00000; does not touch the model at 0x500000, but wipes /flash files -- back
them up first). SPI and DVP clocks are derived from PLL0, so re-check the real SPI rate and link
integrity, and run a 30-minute soak before keeping it.

**E3. YOLO cadence on the SPI link.** Change: `yolo_every` 1/2/3 with the SPI transport (link no longer
dominates). `maixcam.run(max_frames=600, yolo_every=1)` and read the `MC fps` lines. Expected
(**estimate**): ~19 fps at every frame, ~26-28 at every 3rd. Risk: none.

**E4. Shrink the GC heap (only if E5/VGA or LCD needs C heap).**
```python
import gc; from Maix import utils
b.mem()                       # note gc_free during a real run first (maixcam prints 'gc ...K')
utils.gc_heap_size(0x60000)   # 384 KB; applies after reset
```
Expected: +128 KB C heap per 128 KB removed. Risk: MemoryError in Python if the app needs more; revert
with `utils.gc_heap_size(0x80000)`. Note the JPEG offset bug: a changed heap layout changes where the
out-of-bounds half-JPEG lands -- watch for corrupted frames or wrong detections after this change.

**E5. VGA without on-board YOLO** (Pi NanoDet labels): `maixvga.py` with the SPI transport, q35 vs q50,
at 400 and 600 MHz. Expected (**estimate**): ~10-14 fps, ~4x the pixels of QVGA. Risk: no K210 labels.
Owner decision, not a pure speed test.

**E6. 32-bit SPI frames** (`machine.SPI(..., bits=32)`): the FIFO then takes 4 bytes per entry, reducing
CPU time per byte. Expected: small (link is ~2 ms/frame now). Needs a byte-order swap on the ESP32
side. Low priority.

**E7. Native C prototype** (largest gain, largest effort): extend `native-pio-probe` (or a
standalone-SDK project) to: copy the model to RAM, `kpu_run_kmodel` with callback, port MaixPy's
`region_layer` YOLO decode, dual-core `jpeg.c`, SPI DMA to the custom ESP32 link. First milestone: print
fps for capture+KPU+JPEG with no network; compare against E0. Expected (**estimate**): QVGA with YOLO on
every frame at close to the sensor rate. Risk: flashing a non-MaixPy image replaces the MaixPy firmware
region at 0x0 (keep the firmware backup; never write 0x500000); several days of work.

Not recommended: overclocking beyond 600 MHz (needs core-voltage change, not settable in MaixPy);
`_thread` (absent on minimum, core-0-only with GIL elsewhere); sensor XCLK above 24 MHz (out of the
GC0328 datasheet's 30 fps@24 MHz spec; unverified behaviour).

## Uncertainties
- No published K210 JPEG timings found; every fps figure for VGA and native is extrapolated from the
  board's own 17-18 ms QVGA measurement.
- GC0328 real frame rate at QVGA with the MaixPy register set is unmeasured (E0).
- 600 MHz stability on this particular board is unknown; only vendor/forum statements exist.
- The JPEG out-of-bounds write on the minimum build is a source reading; its actual effect on this
  board is unobserved.
- KPU-from-XIP in the native probe is unverified.
- Memory contention when KPU, DVP, SPI DMA and both cores run together is unknown.

## Sources
- MaixPy-v1 @ d8901fd22: `components/micropython/port/src/omv/img/jpeg.c`, `omv/fb_alloc.c`,
  `omv/sensor.c`, `omv/framebuffer.h`, `omv/gc0328.c`, `omv/py/py_image.c`,
  `omv/boards/MAIX/omv_boardconfig.h`, `omv/boards/MAIX/imlib_config.h`, `omv/img/yuv_tab.c`,
  `port/src/maixpy_main.c`, `port/src/mpthreadport.c`, `port/include/mpconfigport.h`,
  `port/include/mpconfigboard.h`, `port/src/Maix/py_cpufreq.c`, `port/src/Maix/Maix_utils.c`,
  `port/src/Maix/Maix_kpu.c`, `port/src/standard_lib/machine/machine_spi.c`,
  `components/kendryte_sdk/src/sipeed_spi.c`, `components/micropython/Kconfig`,
  `components/boards/Kconfig`, `projects/maixpy_k210_minimum/config_defaults.mk`,
  `projects/maixpy_k210/config_defaults.mk` -- https://github.com/sipeed/MaixPy-v1
- kendryte-standalone-sdk `lib/drivers/kpu.c`, `lib/drivers/spi.c` --
  https://github.com/kendryte/kendryte-standalone-sdk
- MaixPy freq API: https://wiki.sipeed.com/soft/maixpy/en/api_reference/Maix/freq.html
- K210 600/800 MHz forum statement: https://forum.micropython.org/viewtopic.php?p=32439
- U-Boot Sipeed Maix notes: https://docs.u-boot.org/en/v2021.04/board/sipeed/maix.html
- GC0328C datasheet: https://vdoc.ai-thinker.com/_media/ae-vga-3028_gc0328c_datasheet_release_v1.1_20180827.pdf
- Sipeed DualCamera (GC0328) datasheet: https://robu.in/wp-content/uploads/2020/09/Sipeed-DualCamera-Datasheet-V1.1EN-1.pdf
- JPEGENC: https://github.com/bitbank2/JPEGENC
