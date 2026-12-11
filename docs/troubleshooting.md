# Troubleshooting log (real issues met while building this)
| Symptom | Cause | Fix |
|---|---|---|
| `Detected camera not supported (0x106)` | Ribbon cable not seated | Re-seat the camera ribbon |
| Camera init OK, stream gives no frames, pin test shows `VSYNC=0` | VSYNC contact bad | Re-seat ribbon; confirm with the pin-activity diagnostic |
| Upload fails at 460800 | Board menu without speed option | Use ESP32 Wrover Module at 115200 |
| esptool "No serial data received" on an FTDI board | Wrong boot mode, wiring, or a dead board | Check IO0 to GND, 3.3 V logic, TX/RX crossed, 5 V supply. If the power LED never lights, the board is dead |
| Pi live-view port refused after auto-provisioning | First camera was given a different port | Set `STREAM_PORT` in `/etc/esp32cam-nvr.d/<id>.env` and restart |
| Opening the camera stream steals it from the Pi | Single-client stream | Camera restricts the stream to the paired Pi; use the redirecting page on port 80 |
| ffmpeg cannot resolve `esp32cam.local` | Flaky mDNS in ffmpeg | Pi resolves the name in Python and gives ffmpeg an IP |
| MaixDuino prints endless numbers | Old `boot.py` demo | Rename the file |
| MaixDuino `ENOENT` / `SPIFFS -10007` on any file | Leaked file handles | `machine.reset()` |
| `kpu: check img format err` | Frame not in AI format | `img.pix_to_ai()` before inference |
| `MemoryError` decoding JPEG | Image too large for 0.5 MB heap | Fetch 320x240 from `/small.jpg` |
