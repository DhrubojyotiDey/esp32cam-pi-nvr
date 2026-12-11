# MaixDuino (Sipeed K210) experiment

## Hardware facts (verified)
Kendryte K210, MaixPy v0.6.3 (`v0.6.2-89-gd8901fd22`), GC0328 camera, LCD, ESP32 Wi-Fi coprocessor (SPI firmware 1.4.0).
Free MicroPython heap about 0.45-0.5 MB (GC heap `0x80300180-0x80380180`, 524288 bytes; ~513 KB free after a soft reset).
Wi-Fi: station only (no AP mode), so no phone captive portal; setup uses LCD plus serial.
USB-serial: FTDI FT2232, console on the first port at 115200. **No SD card is fitted.**

### Host-side gotcha: DTR/RTS hold the board in reset
`pyserial` asserts DTR and RTS when it opens a port, and on this board those lines drive the K210
ISP-boot and reset pins. A plain `serial.Serial("COM15", 115200)` makes the REPL look completely
dead (zero bytes, no echo). Open the port with `ser.dtr = False; ser.rts = False` set *before*
`ser.open()`.

## Reflashing MaixPy
`kflash` at 1500000 baud, board `maixduino`, official `maixpy_v0.6.3_2_gd8901fd22.bin`. Keep the model partition at 0x500000 untouched
(the YOLO kmodel lives there; a normal firmware flash does not overwrite it).

## Files
- `ramdisk.py`: RAM-backed FAT filesystem (`os.VfsFat` + `os.mount`) so the per-frame temp JPEG never
  touches the wear-prone internal SPIFFS. Block I/O **must** use slice copies; a per-byte Python loop
  in `readblocks`/`writeblocks` costs ~2465 ms per frame instead of 3 ms.
- `aiwatch.py`: the detector. Fetches `/small.jpg` from the Pi into the RAM disk and decodes it
  (`source='pi'`), or uses the board's own GC0328 camera with no fetch and no decode
  (`source='sensor'`), runs YOLOv2, and POSTs detections to the Pi's `/labels` endpoint as small
  JSON. Every socket is closed on every path including errors. `detect_file()` runs the detector
  against a static image for repeatable tests.
- `wifi_setup.py`: shows a network list on the LCD and serial, asks for the number and the password (typed by you), tries to connect twice,
  prints the IP, saves `/flash/wifi.cfg` and auto-connects on later boots. `forget()` removes it.
- `det_test.py`: the original 20-frame benchmark. Its `PI` address was `192.168.1.10`, an unreachable
  subnet; it is now `192.168.0.196`.

## Frame ingest: the constraint that shapes the whole design
`image.Image()` decodes **from a file path only**, and there is **no way to load a raw RGB565 byte
buffer into an Image** in this firmware. The dangerous part is that it fails silently:
`image.Image(buf, size=(320,240))` and `image.Image(size=(320,240), buffer=buf)` both return without
raising and hand back an all-zero image (confirmed by whole-frame `get_statistics()` reading 0
everywhere, with a `set_pixel`/`get_pixel` control test proving the getter works). Free memory drops
by a further 153600 bytes, showing the call allocates its own blank buffer rather than aliasing
yours. `replace()`/`set()`/`assign()` reject bytes with
`TypeError: object 'bytearray' isn't a tuple or list`. Per-pixel filling is not a workaround:
`set_pixel` measures ~4 ms per call, i.e. ~321600 ms (5.4 minutes) for one 320x240 frame.

**Do not call `image.ImageReader()`, `image.ImageWriter()` or `image.Image()` with a buffer argument.**
Those probes hard-faulted the firmware (`SYSCALL: sys_exit called by core 0 with 0x539`), after which
the REPL is dead and a DTR/RTS toggle does not recover it — the board needs a physical reset.

With no SD card, the answer is the RAM disk: one small write per frame into RAM, decode from there,
and the internal flash is never touched.

## Measured results

All timings taken on-board inside a single call, so host serial latency is excluded.

### Pi-fetch path via the RAM disk (`source='pi'`, local portion)
| Step | Time |
|---|---|
| RAM-disk write of the JPEG | 3 ms |
| JPEG decode (320x240, 4.3 KB) | **42 ms** (was ~288 ms from SPIFFS) |
| `pix_to_ai()` | 8 ms |
| YOLOv2 inference | 26 ms |
| End to end, no network | **11.74 fps** (was 1.84 fps) |

```
BENCH_A frames=10 total=852ms fps=11.74 avg_write=3 avg_decode=42 avg_pix2ai=8 avg_ai=26 free=453600
```

The network fetch (120-400 ms over Wi-Fi on the old measurements) remains the dominant cost once it
is added back, so the realistic Pi-sourced rate is fetch-bound, not compute-bound.

### On-board camera path (`source='sensor'`)
| Step | Time |
|---|---|
| `sensor.snapshot()` | 65 ms |
| decode | 0 ms (none needed) |
| `pix_to_ai()` | 7 ms |
| YOLOv2 inference | 26 ms |
| End to end | **9.96 fps** |

```
RESULT source=sensor frames=60 ok=60 total=6024ms fps=9.96 avg_fetch=65 avg_decode=0 avg_pix2ai=7 avg_ai=26 fetch_err=0 post_err=0 person_frames=0 seen={} free=449696
```

Heap was flat at 449824 bytes across every 20-frame checkpoint.

### Detection accuracy
Previously untested, now measured — but with a **static test image**, not a live human.
A public-domain photo of a standing man (letterboxed to 320x240) is detected as `person` at
**0.962**, 5/5 repetitions. Two real ESP32-CAM frames containing no person were also run: one
produced nothing, the other produced a **false `person` at 0.429** on an empty garden scene.

The confidence threshold is therefore **0.6**, not the 0.4 used in the MaixPy examples. At 0.6 the
true positive is unchanged and the false positive disappears. Sample size is 1 positive and 2
negatives — enough to set a threshold, not enough to quote an accuracy rate. A live test with a
human in frame has not been run.

### JPEG size ceiling
The decoder's memory use scales with the **compressed** size, not just the dimensions. At ~448 KB
free, a 4999-byte 320x240 JPEG decodes, an 8762-byte one decodes, and a 12727-byte one of identical
dimensions raises `MemoryError`. Keep the Pi serving `q=60` (~5 KB at 320x240) and stay under ~9 KB.

## Constraints found
- `image.Image()` decodes JPEG from a file path only. A 1280x1024 JPEG raises MemoryError, so the Pi serves a 320x240 copy.
- The model needs exactly 320x240 input and `img.pix_to_ai()` before `kpu.run_yolo2`. A 320x256
  image fails with `[MAIXPY]kpu: img w=320,h=256, but model w=320,h=240` / `ValueError: check img format err!`.
- Internal flash (SPIFFS) is tiny and fragile: unclosed file handles cause `ENOENT` or `SPIFFS Error -10007` until a **hard reset**
  (`machine.reset()`); a soft reset did not clear it. Always close files. Frequent writes wear the flash — use the RAM disk.
- Uploading a file over the REPL and then decoding in the same session can hit `MemoryError` from
  heap fragmentation; `gc.collect()` first, and upload one image per session.
- **The KPU model must be released with `kpu.deinit()` when a run ends.** A soft reset clears
  Python state but does *not* free the KPU allocation, so a leaked model makes the next
  `kpu.load(0x500000)` fail with `load error:2006, ERR_NO_MEM: memory not enough` and only a hard
  reset clears it. `aiwatch.run()` frees the task in a `finally` block for exactly this reason —
  this bug killed a 20-minute soak run at startup.
- If an old `boot.py` runs a demo that prints numbers forever, rename it so the board boots to a prompt.

## Known failure: the ESP32 Wi-Fi coprocessor is not responding
As of 2026-12-11 the board's Wi-Fi is dead at the hardware level. `wifi.reset(force=True, is_hard=True)`
prints `Get version fail` and leaves `wifi.nic is None`, so every socket raises
`OSError: no available NIC`:

```
Use Hareware SPI for other maixduino
[esp32_spi] use hard spi(1)
hard spi
esp32 set hard spi clk:9159090
Get version fail
RESET_RC False
```

Note that `lcd.init(freq=15000000)` must be called before `wifi.reset()` — the ESP32 shares the SPI
bus with the LCD, and this is why `wifi_setup.py` works where a bare `wifi.reset()` does not. That
was done here and did not help. A soft reset, `machine.reset()` and a **full USB power cycle** were
all tried, and afterwards the board's own `wifi_setup.py` — the path that provisioned this board
successfully in the past — fails the same way (`scan failed: 'NoneType' object has no attribute
'scan'`, `wifi.nic is None`). Treat this as an ESP32 hardware/power fault, not a code problem.
Untried avenues: a different USB port or powered hub (ESP32 current draw), and reflashing the ESP32
SPI firmware via `/flash/espat_upgrade.py` (firmware flashing — needs the owner's approval).

Until that is fixed, the board cannot fetch frames from the Pi or post labels, so the end-to-end
pipeline is unverified from the board side even though both ends are built and individually tested.
The `source='sensor'` path needs no network and is fully working.

## Design
The MaixDuino does **not** carry full video. It posts labels and boxes to the Pi's `/labels`
endpoint, and the Pi overlays them on the full-rate stream (green boxes, distinct from the red
motion boxes) and logs them to `events.jsonl` as `ai_detect`. With the RAM disk the decode cost that
originally motivated "buy an SD card" is largely gone — 42 ms, versus ~288 ms from SPIFFS — so an SD
card is no longer necessary for this path.
