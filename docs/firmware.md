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
