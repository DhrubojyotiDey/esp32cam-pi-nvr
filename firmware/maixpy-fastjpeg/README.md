# MaixPy minimum firmware with a faster JPEG encoder (MaixDuino K210)

Built 2026-12-26 from MaixPy `d8901fd22` (the exact source of the stock
`maixpy_v0.6.3_2_gd8901fd22_minimum.bin` on the board), project `maixpy_k210_minimum`.

## What changed
- `img.compress(quality=100+q)` (q = 1..100) uses a new RGB565 → JPEG 4:2:0 encoder
  (`fastjpeg.inc.c`, inserted into `components/micropython/port/src/omv/img/jpeg.c` by `patchjpeg.py`).
  - Every 16-pixel MCU row is a restart segment (DRI + RSTn markers). The two cores encode
    alternate rows into separate areas; the rows are then copied in order. No bit-stitching.
  - RGB565 → YCbCr via per-byte lookup tables; chroma is the 2x2 average (stock drops 3 of 4 samples).
  - Integer quantisation with a zero-skip threshold; 64-bit Huffman bit accumulator.
  - Same quantisation and Huffman tables as stock: any JPEG decoder reads the output.
- `img.compress(quality=200+q)`: the same plus auto-levels. The previous frame's luma histogram
  (0.5 % / 99.5 % points, smoothed over ~4 frames) sets a linear stretch to 16..235, gain 1-3x,
  applied in the DCT domain (scaled quantisers + DC offset), so it costs almost nothing. Fixes the
  whitish, low-contrast picture and adapts by itself to day and night.
- `compress()` accepts quality up to 300. `quality=101` prints per-core cycle counts (debug).
- Everything else in the firmware is unchanged. `quality` 1..100 still uses the stock encoder.

## Measured (640x480 RGB565, GC0328, 400 MHz)
| | stock q30 | fast q30 (130) | fast q50 (150) | fast q70 (170) |
|---|---|---|---|---|
| encode time | 63 ms | 39 ms | 40.5 ms | 42 ms |
| bytes (desk scene) | ~10-13 KB | ~17 KB | ~25 KB | ~35 KB |

PC check on a real frame: PSNR equal to libjpeg 4:2:0 at the same quality (39.6 dB at q30,
44.3 dB at q80), and ffmpeg decodes it. App result: K210 loop 12 → 15.0-15.6 fps with YOLO
every 3rd frame (see docs/test-log.md for the 10-minute Pi run).

Stage profile (one core, half frame): DCT 4.0 M cycles, quantise 5.1-5.4 M, Huffman 1.3 M,
colour conversion ~5 M. The K210 runs this code at about 2.3 cycles per instruction, so the
remaining time is spread over all stages; no single fix gives another 2x at 400 MHz.

## Build on Windows (no WSL needed)
Tools: PlatformIO `toolchain-kendryte210` (GCC 8.2), a venv with `cmake ninja windows-curses ziglang`,
and `launch.c` compiled to `venv/Scripts/gcc.exe` (a host compiler for mpy-cross, via zig).
Apply `maixpy-build-windows-and-compress.patch` (cmake 4 + Windows fixes, compress quality range),
run `python patchjpeg.py`, then in `projects/maixpy_k210_minimum`:
`python project.py --toolchain <toolchain>/bin --toolchain-prefix riscv64-unknown-elf- config` and `python project.py build`.
Also copy `venv/Scripts/strip.exe` + `size.exe` (no-op) and name the host `mpy-cross` as `mpy-cross.exe`.

## Flash / restore
Flash at address 0 only (the YOLO model at 0x500000 and the /flash files are not touched):
`python kflash.py -p COM15 -b 1500000 -B maixduino maixpy_fastjpeg_v11.bin` (in k210-backup)
Restore stock: same command with `k210-backup/maixpy_v0.6.3_2_gd8901fd22_minimum.bin`.
The app (`maixduino/maixcam.py`, `FAST_JPEG = True`) falls back to the stock encoder by itself on stock firmware.
