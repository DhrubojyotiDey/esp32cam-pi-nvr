# ESP32-CAM firmware

File: `firmware/esp32cam_stream/esp32cam_stream.ino`. Arduino-ESP32 3.3.12, AI-Thinker pin map, OV2640, PSRAM required.

## Defaults
SXGA 1280x1024, JPEG quality 12, XCLK 10 MHz, about 8 fps. Lower `FRAME_SIZE` (for example XGA) or `TARGET_FPS` if the board overheats.
The init routine tries several camera configurations and takes a test frame before declaring success.

## Network behaviour
- No saved Wi-Fi: open access point `ESP32CAM-Setup`, DNS catch-all (captive portal), scan list, password test, saves to NVS namespace `wifi`.
- Saved network unreachable: reopens setup and retries the saved network every 5 minutes.
- Hostname: `esp32cam-<last 3 MAC bytes in hex>`.

## HTTP interface
| Port / path | Purpose |
|---|---|
| `:80 /info` | JSON identity (`type`, `id`, `ip`, `stream_port`) |
| `:80 /snap` | One full-size JPEG |
| `:80 /pair?port=N` | Store the caller's IP and port N as the paired recorder |
| `:80 /*` | If paired: `302` to `http://<pi>:N/`; otherwise a text status page |
| `:81 /stream` | MJPEG stream; non-paired peers are redirected. One client at a time |

The HTTP servers are single-task. While the Pi holds the stream, extra requests to :81 wait instead of being redirected.

## Serial console (115200)
`f` = forget Wi-Fi and pairing, then reboot into setup mode. Boot logs print the hostname, IP and stream URL.

## Flashing notes
- Boards with only a serial header: FTDI at 3.3 V logic, IO0 to GND during upload, reset after removing the jumper.
- If the ESP32 menu has no upload speed option, use *ESP32 Wrover Module* at 115200; with esptool, `--before no_reset` works with manual boot mode.
- Camera init error `0x106 not supported`: re-seat the ribbon. Camera init OK but no frames: the diagnostic prints pin activity;
  `VSYNC=0` with PCLK and HREF active means a bad VSYNC connection (the ribbon contact). Re-seating fixed it on the author's board.

## Motion firmware (`firmware/esp32cam_motion/esp32cam_motion.ino`)
A replacement sketch that works with whichever camera module is fitted. `motion-1` ran on the owner's board on 2026-12-25
(OV3660, 1024x768, 25 fps at the camera, 7-10 fps at the Pi: sending was limited to about 380 KB/s).
`motion-2` ran there the same evening: 11-12 fps at the Pi (about 530 KB/s), 5 minutes without a restart. The automatic night switch is not tested yet. It adds:
- More packets in flight on the stream connection (`/settings?packets=4..14`, default 12; the Arduino core's fixed limit is 4) and one block per picture.
- Night mode (`/settings?night=0|1|2` = automatic, on, off): black and white, longer exposure, higher gain limit. Full darkness needs an 850 nm lamp.
- OV3660 colour values from the S3 board (saturation 2, contrast +1, exposure level -2).

- OV2640/OV3660/OV5640: camera JPEG, default XGA. Modules without JPEG (GC2145 and others): YUV capture, JPEG made on both cores, default VGA, at most SVGA.
- Motion detection on a 40x30 grid, about 5 checks/s. Reports go to `POST /api/v1/detections` on the paired Pi (`engine: esp32`, `label: motion`).
- The board restarts by itself after every 24 hours of running (`REBOOT_EVERY_MS`). `/status` then shows `reset_reason` 3.
- `motion-16` (not yet on the board): **reports to the Pi and takes its orders**, and looks for the Pi by itself when it is gone, see [below](#check-in-and-orders). `/status` has more about the Wi-Fi, as on the S3: `wifi` (what was agreed with the router), `channel`, `wifi_down` and `wifi_reason`, `send_kBps`, `send_wait` (percent of the time that sending waited, over the last 10 s). Before it leaves a network it ends the stream, so the Pi doesn't wait for a connection that is gone.
- `motion-15` (on the board since 2026-12-31, 23:46 IST) is `motion-14` with **more patience for the Wi-Fi**. Up to `motion-14` the board tried its saved networks for only 20 s after a start, which is about one attempt, and then opened its setup network for 5 minutes. Now it tries for 90 s, and 30 s more for each further saved network. The setup network closes after 2 minutes without a guest, after 10 in any case, and the saved networks are tried again. While a new version is on trial there is no setup network at all: the board keeps trying until the trial is over.
- `motion-14` (tried on 2026-12-31, 04:43 IST, for 5 minutes; it did not get onto the Wi-Fi at about -80 dBm, and the board went back to `motion-13`): **restarts when the Pi asks** (`POST /restart`) and **keeps the Pi it is paired with**, see [below](#restart-and-pairing). `/status` has `restart_why`, `starts` and `last_starts` as on the S3, for example `once a day`, `no Wi-Fi`, `no pictures`, `asked by the Pi`. A restart no longer waits for a Wi-Fi that hangs.
- `motion-13` (on the board since 2026-12-27, about 15:09 IST; `motion-12` was never installed): up to 5 saved Wi-Fi networks and changing between them, see [wifi-networks.md](wifi-networks.md).
- `motion-11` (on the board since 2026-12-27, 12:37 IST): brightness and contrast work on the OV2640. That module keeps brightness, contrast, saturation and black and white in one set of registers with one byte that says which of them count, and each call of
  Espressif's driver sets this byte for itself alone. `motion-10` set the saturation last, so brightness and contrast were off, always. Now everything is written in one go. For an OV2640, `/status` shows the 11 registers as the camera holds them (`picture_regs`, hexadecimal; the first is that byte: `06` = colour, `1c` = black and white). Contrast turns around a medium grey (112 of 255), so in a dark picture more contrast also darkens and less contrast lightens.
- `motion-10` (on the board since 2026-12-27, about 09:47 IST; its night mode is not checked there yet): colour comes back after night mode. Changing from `night=1` to `night=0` (automatic) starts with colour at once, and
  automatic night ends when the night picture needs no more gain than the day limit (248) for 10 s. Before, it had to fall below a quarter of that (62). On 2026-12-26 the camera stood at 157 in night mode with a bright picture (light 145) and stayed black and white; with more light it was at 34 and colour came back after 10-15 s.
  `/settings` also reports `night_on`: whether night mode is active now. The S3 has the same from `s3-1.6`.
- `motion-9`: adds `build_config.h` for firmware built by the Pi for one board, see [firmware-builds.md](firmware-builds.md).
- `motion-8` (on the board since 2026-12-26 21:29 IST, installed by the Pi's setup wizard): finds the board wiring by itself (AI-Thinker first, then WROVER-KIT, M5Stack, ESP-EYE; the one that worked is remembered), adds
  `saturation` and `denoise` to `/settings`, and leaves out settings the camera module can't do, so that the Pi does them. Fixes the automatic night switch, which could act at once instead of after 10 s.
  Shared with the S3: [camera_module.h](../firmware/common/camera_module.h), test in `firmware/test_camera_module`.
- `motion-7` (compiled; update code tested in the QEMU emulator, NOT yet on the board): updates over Wi-Fi from the Pi, see [wireless-updates.md](wireless-updates.md). Needs the "Minimal SPIFFS" partition scheme, so one more USB upload.
- `motion-6c` (compiled, clean start checked in the QEMU emulator, setup page in a browser; zoom NOT yet tried on a camera):
  - Setup page: no tick. Nothing is selected at first; the touched row is highlighted and Continue becomes available.
  - Experimental zoom, OV3660 only: `/settings?zoom=200&zoom_x=50&zoom_y=50` (percent) or `z` in the Serial Monitor. It reads a smaller part of the 2048x1536 sensor, so it adds real detail. Limit: 2x at XGA, 3.2x at VGA, because the sensor only scales down. Calculated sensor limit at XGA: 17 fps at 1.25x, 20 at 1.5x, 27 at 2x. Not saved, and two missed pictures return it to the full view.
- `motion-5` (flashed by the owner on 2026-12-26):
  - The first start after every upload erases the saved Wi-Fi, pairing and settings. The sketch leaves a note at the end of the `otadata` flash area, which each upload overwrites; restarts and power cuts keep everything.
  - New setup page (dark card, network list, password screen). Joining runs in the background: `POST /save` starts it, `/state` reports `trying`, `ok` with the address, or `failed` with the reason. Nothing is saved unless the join works.
- Since `motion-4`: when Wi-Fi drops, waits 3, 5, 8, 13, then 20 s between retries, but gives a joined network 10 s to hand out an address. The restart after 60 s offline is unchanged.
- Same `/info`, `/pair`, `/snap`, `:81/stream`, plus `/settings` and `/ai` (used by the hub) and `/status` (fps, encode time, memory, Wi-Fi level).
- After pairing, only the Pi can change `/settings` and `/ai`. A new resolution restarts the board.
- Serial: `i` status, `f` forget Wi-Fi and pairing, `d` default picture settings.

## ESP32-S3 camera (`firmware/s3-ov3660-bench`)
ESP-IDF v6.0. `s3-1.6` (on the board since 2026-12-27) has the same `/settings`, `/info` and `/ai` as the ESP32-CAM, night mode, a frame rate limit (`fps`), wiring detection for two S3 boards (the one that worked is remembered),
and works with modules without JPEG (YUV, compressed on the board, at most VGA). `/set` and `/status` still work; `sat`, `con` and `ae_level` there are the base picture, `/settings` works on top of it.

`s3-2.7` (not yet on the board) is `s3-2.6` that **reports to the Pi and takes its orders**, and looks for the Pi by itself when it is gone, see [below](#check-in-and-orders). It has room for 14 network connections instead of 10. `connection stuck` counts from the last time it joined a network, so that it first tries again without a restart.

`s3-2.6` (on the board since 2026-12-31, 20:34 IST; `s3-2.5` was never installed) is `s3-2.4` with `POST /restart` and `GET /pair`, see [below](#restart-and-pairing). Until now the S3 only knew the Pi's address that its very first firmware had saved, so a Pi with a new address was refused for good.

`s3-2.4` (on the board since 2026-12-27, 23:42 IST) is `s3-2.3` with other values for the camera chip:
- **The OV3660 works at 45 MHz with lines of 2150 steps** instead of the driver's 50 and 2300. At 50 MHz its compressor loses step in about 2 % of the pictures, and everything below that place is nonsense; at 45 it was 2 of 2,776. The shorter line makes up for the slower clock (22.7 pictures per second in the test, as before). It can't be shorter than about 2,100: the compressor needs 2,048 steps for 1,024 points. Time per line, and with it exposure and flicker, stay within 4 %. Above 1024x768 the line stays as the driver sets it, so there are a tenth fewer pictures per second.
- `/set?save=0&clock=40&line=2150&out=10` changes clock, line and the divider for the clock its data comes with until the next restart; the camera chip is started again each time. `out` is there to be compared, 10 is the driver's value.

`s3-2.3` (on the board since 2026-12-27, 22:10 IST) had 40 MHz and lines of 1840 steps: hardly a damaged picture, but only 13.7 per second, because the chip skipped every second one. It also brought:
- **More reasons to restart by itself** (`restart_why`): `no pictures` after a minute without a new one (after 20 s the camera chip is started again), `web server stuck` when port 80 has not come round for two minutes, `no connection` when for four minutes neither the router answered nor picture data got out, however often Wi-Fi came and went in between. None of them during an update.
- **`last_starts` after a power cut** says how long the run before had lasted at least, for example `>1200s`; it is noted every 5 minutes. A camera that was silent and had to be unplugged thus tells whether it had gone on running.
- **The check for damaged pictures comes back.** After 12 damaged ones in a row it sends everything, so far until the next restart. Now it looks at every 30th and works again from the first good one on, and when the camera is started again. `/status`: `filter` (1 = working), `gave_up` (how often it stopped).
- `/set` and the reading of the gain take turns on the camera's bus.

`s3-2.2` (on the board since 2026-12-27, 20:00 IST) is `s3-2.1` with small changes:
- Receives at most 16 KB ahead per connection instead of 64 KB. Sending files to the board had taken its free internal memory down to 7 KB.
- `/capture?bad=1` gives the last picture that was dropped as damaged, `/capture?before=1` the good one before it. `bad_size` in `/status` counts those held back only because they were suddenly larger. `tools/compare_broken_jpeg.py` uses them.

`s3-2.1` (on the board since 2026-12-27, 15:08 IST) also has everything of `s3-2.0` and adds:
- **Damaged pictures are dropped** instead of sent. The OV3660 delivered 12 damaged pictures out of 406: mostly its compression changes half-way, sometimes two pictures arrive as one. Pictures of an unusual size, and every 30th, are read through before they are sent (`firmware/common/jpeg_check.h`). `/status`: `bad` dropped, `checked`, `check_ms`. The cause is the camera chip's clock, see `s3-2.4`.
- **Watchdog of the chip:** if the main loop or the timers hang, also while starting or restarting, the board is reset after 90 to 150 s. `/set?try_watchdog=1&save=0` (paired Pi only) tries it: the main loop stops for 5 minutes, and the board must reset within 3. On the board it took 150 s, and the picture was back 16 s later (2026-12-27).
- **History of starts** in `/status`, kept without power: `starts`, and `last_starts` with the newest first, as reset reason, why the firmware restarted, and how long the run before had lasted (`?` after a power cut).
- **Person detection can be examined:** `det_best` is the highest score of the last 30 to 60 s, also below the limit. `/set?score=20..95` sets the limit (`det_score`, 70 at first). `POST /detect` with a JPEG as body (paired Pi only, up to 400 KB, sides a multiple of 8) answers with everything the model sees in it from a score of 0.2 on; nothing is reported. The model looks at 224x224 points whatever the size of the picture, so somebody far away is only a few points high.

`s3-2.0` (not yet on a camera; `s3-1.9` was never installed): up to 5 saved Wi-Fi networks and changing between them, see [wifi-networks.md](wifi-networks.md). The attempts to connect again now follow the same waits as on the ESP32-CAM.

`s3-1.8` (on the board since 2026-12-27, 12:26 IST; its restart was only tried in the emulator) comes back by itself. Up to `s3-1.7` nothing helped if connecting again failed or if a connection carried nothing:
- **Restart after 60 s without Wi-Fi**, as on the ESP32-CAM, with a new attempt to connect every 20 s before that. Also after 60 s in which the router did not answer pings and no picture data got out. Not during an update. A router that never answers pings is not counted.
- **`/status`** has `reset_reason` (1 power on, 3 restart by the firmware, 4 crash, 9 supply voltage too low; the others are in ESP-IDF's `esp_reset_reason_t`) and `restart_why` (`no Wi-Fi` or `connection stuck`; empty after any other start). `send_wait` includes a send that is still waiting, and stays within 0 to 100.
- **`/settings?video=1`** sends the stream in Wi-Fi's video class, which should get air time sooner. Off at first and to be compared; nothing is measured yet.
- The OV2640 correction of `motion-11`, should that module be fitted.

`s3-1.7` (on the board since 2026-12-27, 11:42 IST) is meant for the times when the camera takes 27 pictures/s but sends only 1 to 8. Free internal memory is no longer short with it (68 KB instead of about 20). It sent 7 to 14 pictures/s in the first minutes, still held back by Wi-Fi, see [test-log.md](test-log.md):
- **Wi-Fi memory.** Wi-Fi can send only from internal memory. ESP-IDF's guide says that with PSRAM in use its send buffers must be "static", reserved at the start. Ours were taken when needed, and during a slow time only 18-27 KB of internal memory was left. Now 16 are reserved, and the network's copies of what is sent go to PSRAM.
- **Less under way.** At most 32 packets (46,720 bytes) instead of 65,534 bytes, so that pictures are less old when Wi-Fi is slow. `/settings?packets=8..44` changes it at once.
- **One block per picture**, as on the ESP32-CAM, instead of six small pieces.
- **`/status` tells more.** Rates are averages since `/status` was last asked for:

| Field | Meaning |
|---|---|
| `wifi`, `channel` | what the router agreed to, for example `n 40 MHz`, and its channel |
| `send_kBps` | how fast the pictures leave |
| `send_wait` | percent of the time that sending waited for Wi-Fi. Near 100 with few pictures: the connection is the limit, not the camera. |
| `min_heap`, `max_block` | lowest free internal memory since the start, and the largest free piece now |
| `wifi_down`, `wifi_reason` | lost connections since the start, and ESP-IDF's number for the last reason (`s3-1.7` also counts failed attempts to connect) |

The present link rate is not in there: ESP-IDF v6.0 has no function that tells it for ordinary traffic.

## Restart and pairing
Both cameras, from `motion-15` and `s3-2.6`. The code is in `firmware/common/`: `wireless_update.h`, `pairing.h`, `restart_log.h`.

| Request on port 80 | Answer |
|---|---|
| `POST /restart`, no body, paired Pi only | `{"ok":true}`, and 1.5 s later the board restarts. It keeps Wi-Fi, pairing and settings. 403 for others, 409 while an update runs or is on trial (a restart would undo it). `GET /update` says `"can_restart":true` where this works. |
| `GET /pair?port=N` | The caller becomes the paired Pi, N is the port of its hub: `{"ok":true,"pair":"you"}`. The paired Pi may repeat it at any time. Another address is accepted only after the paired Pi was silent for 60 s, otherwise 409 with `wait_s`, the seconds still missing. |
| `GET /update` | also `"failed"`, if an update went wrong: why, for example `motion-15: no Wi-Fi, reason 201, -81 dBm`, `motion-15: no pictures`, or `restarted during the trial, reset reason 4`. The new version writes it down before the old one comes back. An older version without this can't show it, but the next newer one can. |
| `GET /info` | also `"pair"`: `you`, `other` or `none`, as seen by the caller |

- The restart needs neither the camera chip nor the stream, so it also works while the picture hangs. It can't reach a board without power or Wi-Fi.
- The Pi counts as heard with each request on port 80 and with each picture that reaches it. The 60 s are shorter than the 120 s a camera gives the Pi on a new network, because behind a second router the Pi arrives from another address.
- Any device in the home network can pair with a camera whose Pi has been silent for a minute. It gets the settings, but can't install firmware without the Pi's key, and the Pi gets the camera back a minute after the other one stops.

## Check-in and orders
Both cameras, from `motion-16` and `s3-2.7`. The Pi's side and the button on the page: [check-in.md](check-in.md). The code is [checkin.h](../firmware/common/checkin.h). The Pi doesn't need to reach the camera for this: the camera asks.

`POST http://<paired Pi>:<app>/api/v2/checkin`, JSON, every 10 s. Every 3 s in the first minute on a network, while the Pi gets no pictures (`picture_age_s` above 10 or `null`), and while nobody answers. `app` is 8092, or what the Pi gave with `GET /pair?port=8080&app=N`.
```
{"id":"esp32cam-643200","fw":"motion-16","up_s":812,"rssi":-70,"channel":2,"streams":1,"sent_age_s":0,
 "fps_camera":12.5,"fps_sent":11.1,"send_wait":43,"why":"once a day","did":1798894500}
{"ok":true,"picture_age_s":1,"do":{"n":1798894741,"cmd":"reconnect"}}
```
| Field | Meaning |
|---|---|
| `sent_age_s` | seconds since a picture left completely for the paired Pi, -1 = none since the start |
| `why` | why the firmware itself restarted the board, as `restart_why` |
| `did` | `n` of the last order. It survives restarts, except a power cut |
| `err` | only if that order was not possible: why, as a text for the person |
| `trial` | `true` while a new version is on trial. Orders wait until it is over |

| Order (`cmd`) | What the camera does |
|---|---|
| `reconnect` | looks around and joins as after a start: the fixed network first, else the strongest saved one where the Pi has been before. About 5 s without pictures |
| `restart` | as `POST /restart` |
| `use` with `ssid` | moves to this saved network, as `POST /wifi` with `do=use`; comes back if the Pi isn't reached there within 2 minutes |
| `auto` | chooses the network by itself again |

Each `n` is carried out once, so it must never repeat: the Pi takes its clock. While the camera is changing networks it leaves an order for a later check-in.

**When the Pi is gone**, the camera does this by itself and never gives up:

| Without contact for | |
|---|---|
| 30 s | joins the Wi-Fi again, with a look around |
| 90 s | the other saved networks, a minute each. The one left longest ago comes first |
| 5 min | restarts (`no contact with the Pi`), and then again after 10, 20 and 30 minutes, and every 30 from there on. In between it repeats the two steps above every 5 minutes |

- It costs no memory: the check-ins run in the task that already sends the detections, and both use one small piece of code instead of a library. `motion-16` has about 4.4 KB more free internal memory than `motion-15`, `s3-2.7` about 1.7 KB more than `s3-2.6` (calculated from the builds).
- Contact is: a picture that gets out to the Pi, a request of the Pi, or the Pi's computer answering at all, also with 404 or by refusing the connection. Then the network is fine and only the program is missing; a 4xx is asked again after a minute.
- Only `"ok":true` proves on a new network that the Pi is there. Another device may have the Pi's address in another network.
- None of this happens during an update, its trial, or while a move to another network is being checked. The rules for a lost Wi-Fi are unchanged.

