# maixlink test plan (K210 -> SPI -> ESP32 -> TCP -> Pi hub)

Status: plan only, nothing here has been run yet. Results go in `maixduino/tools/linkbench-results.jsonl`
(written by `linkbench.py`) and, once checked, in `docs/test-log.md` with the real numbers.

## Baseline (already measured, for comparison)
- Stock ESP32 firmware, one long POST (`maixcam.py`, TRANSPORT 'wifi'): QVGA q50, YOLO every 3rd frame,
  dual buffer, minimum firmware: **18.2 fps** (3-min run, 2026-12-19); YOLO every 2nd: 15.2 fps.
  Network share was ~14 ms per 3.7 KB frame.
- Link test firmware (`esp32-linktest`): **2.58 MB/s SPI**, **1.57 MB/s end to end** to a TCP sink on the Pi,
  30 MHz requested SPI clock, 16 KB transactions, mode 0.
- Pass bar agreed with the owner: the custom link is worth keeping only if it gives **at least 2x** the
  baseline on the metric that limits the real pipeline (fps or bytes/s), otherwise restore the stock image.

## Tools and setup common to every test
- K210: MaixPy v0.6.3 **minimum** firmware, `maixlink.py` in `/flash` (`linkbench.py --put maixduino/maixlink.py`),
  KPU model at 0x500000 untouched. For camera tests also `maixcam.py` with `notes/maixcam-maixlink.patch`
  applied (TRANSPORT stays 'wifi' by default; the variant passes `transport='spi'`).
- ESP32: maixlink firmware 1.0 (`maixduino/esp32-maixlink/`, env `maixlink`; protocol in
  `src/maixlink_proto.h`, which `maixlink.py` matches). Its UART on COM16 prints a `STAT ...` line every 2 s
  and `MAIXLINK 1.0 ... RING <bytes>` at boot. It forwards every complete record to the hub (there is no
  "validate but do not forward" mode), drops records older than 1.5 s, and drops oldest when the ring is full.
- Synthetic runs (`maixlink.bench`) therefore always send a REAL camera JPEG (captured once, re-sent) so the
  hub accepts and records it; expect a short burst of identical frames in the recording for each run.
  Full flash backups of both chips exist from the 2026-12-19 session; restore path is documented there.
- Pi: hub on 8080 unchanged, worker `esp32cam-nvr@maixduino` health on loopback 8091.
- Harness: `python maixduino/tools/linkbench.py --variants <file.json> --pi [--reset]`.
- Metrics referenced below:
  - **K210 fps** = `LBRESULT.fps` (synthetic) or `MC fps` lines (camera).
  - **K210 KBps** = payload bytes clocked out per second (`LBRESULT.KBps`).
  - **delivered** = ESP32 `forwarded` / K210 `rec` (status counters), **drops** = ESP32 `dropped`.
  - **integrity** = K210 `st_bad` (status corrupted on MISO), ESP32 `bad` (header/CRC rejects), hub
    `local-stream ... rejected/resyncs` in `journalctl -u esp32cam-nvr-hub`.
  - **Pi recorded fps** = delta of worker `/health.frames` over the window (`pi_rec_fps` column).
  - **heap** = `gc_min` on the K210, `heap` in ESP32 STAT.
- A single run is not a reliability measurement: repeat each "key" test 3 times and report min/median/max.

Priority legend: **[KEY]** expected to decide the design; [useful] tunes it; [later] optional.

---

## 1. Protocol bring-up and status integrity  **[KEY]**
- Setup: synthetic, 20 MHz, 16 KB, CRC on, `fps_cap` 10 (gentle).
- Steps: `{"mode":"code","code":"import maixlink; L=maixlink.Link(baud=20000000).open(); print(L.status()); print(L.ensure())"}`,
  then `{"name":"T1","seconds":20,"baud":20000000,"xfer":16384,"fps_cap":10}`.
- Metric: `status().valid`, `version` = 1.0, `st_bad` (K210), ESP32 `bad`, `esp_fwd` vs `rec`,
  hub log `local-stream maixduino-gc0328 closed: ... rejected/resyncs`.
- Pass: `st_bad` < 0.1% of transactions (the firmware notes the struct can tear; occasional bad sums are
  expected and discarded), ESP32 `bad = 0`, `esp_fwd = rec` (+-2 for the 1.5 s drain), hub rejected = 0.
- Note: MISO is the untested direction (the link test only measured MOSI). If `st_bad` is high, retry at a
  lower clock before tuning anything else: the K210 then still sends correctly but flies blind.
- Also check `ubinascii.crc32` exists on the minimum firmware: `LBRESULT.check` = `crc32` (else `sum32`).

## 2. SPI clock sweep: 20 / 26 / 30 / 33 MHz  **[KEY]**
- Setup: synthetic, 16 KB transactions, `rec_size` 12000, CRC on, no fps cap (the ESP32 drops oldest
  records when Wi-Fi cannot keep up, so the SPI side is measured even if the hub sees fewer frames).
- Steps: 4 variants `baud` = 20000000, 26000000, 30000000, 33000000, 20 s each, x3. (40 MHz corrupted data in
  the firmware author's notes; do not go above 33 MHz.)
- Metric: K210 KBps, `st_bad`, ESP32 `bad`; record `LBRESULT.spi` (the real divider-rounded clock).
- Pass: highest clock with zero integrity errors in all three runs; pick one notch below it for production.
- Expectation: the K210 SPI divider rounds the requested clock, so two settings may give the same real rate.

## 3. Transaction size: 4 / 8 / 16 KB  [useful]
- Setup: synthetic, best clock from T2, no fps cap.
- Steps: `xfer` 4096, 8192, 16384; repeat with `rec_size` 4000 (typical QVGA frame) and 30000 (VGA frame).
- Metric: K210 KBps, `wait_ms`/`spi_ms` ratio (time spent waiting for RDY), records/s, ESP32 `bad`
  (`rec_size` 30000 needs a 2-chunk record at 16 KB: checks FIRST/LAST/seq reassembly).
- Pass: choose the smallest size within 5% of the best throughput (smaller = less ESP32 RAM per slot).

## 4. Check cost: CRC-32 vs SUM32  [useful]
- Setup: as T3 best; `crc` true (CRC-32 via `ubinascii.crc32`) vs false (SUM32 via `sum()`); the firmware
  requires one of the two, there is no unchecked mode.
- Metric: K210 KBps, `spi_ms` per record, ESP32 `bad`.
- Pass: keep CRC-32 unless it costs > 5% throughput. If `LBRESULT.check` says `sum32` even with crc true,
  this MaixPy build lacks `ubinascii.crc32` and SUM32 is the only option.

## 5. End-to-end synthetic (real JPEG, forwarded)  **[KEY]**
- Setup: synthetic, `jpeg_q` 50 (one captured QVGA frame re-sent; recorded by the Pi like a live frame).
- Steps: 30 s free-running, then 30 s with `fps_cap` 20, x3, with `--pi`.
- Metric: K210 fps, delivered %, drops, ESP32 `tcp_KBps`, Pi recorded fps, hub rejected/resyncs.
- Pass: delivered (`esp_fwd`/`rec`) >= 99% at fps_cap 20; free-running ESP32 tcp rate >= 2x the baseline bytes/s
  (18.2 fps x 3.7 KB ~ 67 KB/s => >= 135 KB/s). Pi recorded fps tracks K210 fps within 5%.
- Watch: the hub ingests each frame with a synchronous POST to the worker; this may become the cap
  (`pi_rec_fps` flat while K210 fps rises => Pi-side bottleneck, not the link).

## 6. JPEG quality 30 / 50 / 70 (camera pipeline)  [useful]
- Setup: camera mode, `transport:"spi"`, YOLO every 3, 600 frames each, `--pi`.
- Metric: K210 fps, `jpeg` ms and `net` ms from MC lines, frame bytes (ESP32 tcp_KBps / fps), Pi recorded fps.
- Pass: report the curve; choose the highest quality whose fps is within 10% of q30.
- Expectation: with SPI the `net` term should fall from ~14 ms to ~2-4 ms, so q70 may become affordable.

## 7. Resolution: QVGA, and VGA if memory allows  [useful]
- Setup A (QVGA): covered by T6.
- Setup B (VGA, no YOLO: the 1.36 MB model and the 1.5 MB VGA buffers do not both fit): synthetic
  `framesize:"VGA", jpeg_q:60` (records of ~20-40 KB = 2-3 chunks; ESP32 ring is 48-128 KB, printed as RING at
  boot, so only a few VGA records fit), then a VGA camera script over SPI if T7-B passes (maixvga.py would
  need the same TRANSPORT switch as maixcam.py; not written yet).
- Metric: `gc_min`, MemoryError/ENOMEM in K210 log, K210 fps, Pi recorded fps.
- Pass: VGA >= 10 fps delivered with `gc_min` > 100 KB for 5 minutes. Otherwise record "VGA not viable".

## 8. YOLO cadence: every 1 / 2 / 3 / 5 frames  **[KEY]**
- Setup: camera, `transport:"spi"`, q50, 600 frames each, `--pi`; repeat with `transport:"wifi"` (stock
  firmware must be flashed for that half, so run it as a separate session or use the baseline numbers).
- Metric: K210 fps, yolo ms, net ms, detections still posted (hub `k210_last_seen_s` small).
- Pass: SPI fps >= 2x baseline at the same cadence for at least one cadence the owner accepts (every 3 is
  current). If capture+YOLO+JPEG time alone caps fps below 2x, record that the link is no longer the
  bottleneck (that is a valid stop condition).

## 9. Threaded vs single-loop K210 sender  [useful]
- Setup: camera, `transport:"spi"`, best q/cadence, `threaded` false vs true.
- Metric: K210 fps, `gc_min`, any lock-ups (no MC lines for > 10 s).
- Pass: keep threaded only if >= 10% faster with no lock-up in a 10-minute run. Note: MaixPy threads share
  one core and SPI writes may not release the GIL, so little gain is expected now that the send is short.

## 10. TCP vs UDP ESP32 variant  [later]
- Setup: the firmware has a UDP build (`pio run -e maixlink_udp`: 'MXU1' datagrams of 1400 bytes to the hub
  host port 19998; status flag udp_build). The Pi hub does NOT accept UDP: a sink that reassembles MXF1
  records and feeds the hub is still needed. Run only if T5 shows the ESP32 TCP send as the bottleneck.
- Metric: delivered %, Pi recorded fps, frames lost per minute, rejected/corrupt frames on the Pi.
- Pass: UDP must deliver >= 1.5x TCP fps with < 1% loss; otherwise stay on TCP.

## 11. Wi-Fi drop and rejoin  **[KEY]**
- Setup: camera, `transport:"spi"`, 10-minute run with events:
  `{"at":60,"do":"note","text":"switch the Wi-Fi AP off now"}`, `{"at":180,"do":"note","text":"AP back on"}`.
  (Alternative without touching the AP: stop/start the hub with the owner's approval; this tests TCP, not Wi-Fi.)
- Metric: ESP32 `wifi_up`/`tcp_up` flags, `dropped` and `last_error` (wifi_down / stale / connect) during
  the outage, `reconn` and `wd` in STAT, K210 `rec_fail` (must stay ~0: the ESP32 keeps taking records and
  drops stale/oldest ones), time from AP-on to first new frame on the Pi.
- Pass: K210 never stalls (fps stays within 10% during the outage), no K210 reboot, recovery to frames on
  the Pi in <= 30 s after the AP is back, no manual action.

## 12. ESP32 EN reset recovery  **[KEY]**
- Setup: camera, `transport:"spi"`, 5-minute run with `{"at":60,"do":"esp_uart_reset"}` (pulses COM16 RTS ->
  ESP32 EN). Second pass: K210-driven `Link.esp32_reset()` via `mode:"code"`.
- Metric: K210 `rdy_to`, `rec_fail`, `LinkStream.resets`, time until ESP32 `forwarded` increases again,
  ESP32 `boots` in the STAT summary.
- Pass: frames resume on the Pi in <= 15 s with no K210 reboot; the K210 must not raise `Pi unreachable`.

## 13. USB power-cycle recovery  **[KEY]**
- Setup: the stock ESP32 firmware sometimes boots answering nothing after a power cycle (fixed by a long EN
  pulse). Check maixlink does not inherit this. `Link.ensure()` pulses EN once if the ESP32 does not answer
  within 3 s or Wi-Fi is not up within 15 s. Board powered by USB, `main.py` running maixcam with
  TRANSPORT 'spi' (only after T1-T8 pass; switching main to spi requires the owner's go-ahead).
- Steps: 10 cycles: unplug USB 5 s, plug back, wait 60 s, check Pi frames (linkbench `--pi` only, or the
  dashboard). COM ports re-enumerate; the harness's ESP32 reader reopens automatically.
- Metric: cycles with frames on the Pi within 60 s; how many needed the K210's automatic EN pulse
  (`ML esp32 not ready ... EN reset` in the K210 log; read COM15 after the cycle).
- Pass: 10/10 recover without a human.

## 14. 30-minute soak  **[KEY]**
- Setup: final candidate settings, camera mode, `frames` ~ 30 min x fps (e.g. 36000 at 20 fps), `--pi`.
- Metric: K210 fps min/mean from MC lines (stability), `gc_min` trend (first vs last 5 min), ESP32 heap trend,
  drops, ESP32 bad, hub resyncs/rejected, Pi recorded fps, any reboot.
- Pass: no reboot; K210 free heap and ESP32 heap flat (+/- 10 KB); drops < 0.5%; fps min >= 80% of mean;
  Pi recorded fps within 5% of K210 fps.

## 15. Pi-side recording fps  **[KEY]**
- Setup: during T5, T8 and T14 with `--pi`; also check one saved clip under `/storage/cam/maixduino-gc0328/`
  with `ffprobe` (frame count / duration).
- Metric: worker `/health.frames` delta per second, `capture_fps`, clip fps.
- Pass: recorded fps equals delivered fps within 5%; if not, the Pi ingest path (hub -> worker POST per frame)
  needs work before more link tuning.

---

## Suggested order (one session)
T1 -> T2 -> T3/T4 (quick) -> T5 -> T8 (spi half) -> T6 -> T11 -> T12 -> T14 -> T15 (rides along) ->
T7-B, T9, T13 if time allows; T10 only if T5 points at TCP.
Stop rule: if T5 + T8 cannot reach 2x the baseline, restore the stock ESP32 image from the backup.

## Example variants file
```json
[
 {"name":"T1-20M","seconds":20,"baud":20000000,"xfer":16384},
 {"name":"T2-26M","seconds":20,"baud":26000000,"xfer":16384},
 {"name":"T2-30M","seconds":20,"baud":30000000,"xfer":16384},
 {"name":"T2-33M","seconds":20,"baud":33000000,"xfer":16384},
 {"name":"T3-8K","seconds":20,"baud":30000000,"xfer":8192},
 {"name":"T5-e2e-cap20","seconds":30,"jpeg_q":50,"fps_cap":20},
 {"name":"T5-e2e-free","seconds":30,"jpeg_q":50},
 {"name":"T8-spi-y3","mode":"camera","frames":600,"transport":"spi","yolo_every":3,"jpeg_q":50},
 {"name":"T12-enreset","mode":"camera","frames":3000,"transport":"spi","events":[{"at":60,"do":"esp_uart_reset"}]}
]
```
