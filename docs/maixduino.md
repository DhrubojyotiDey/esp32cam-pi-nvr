# MaixDuino (Sipeed K210) experiment

## Hardware facts (verified)
Kendryte K210, MaixPy v0.6.3 (`v0.6.2-89-gd8901fd22`), GC0328 camera, LCD, ESP32 Wi-Fi coprocessor (SPI firmware 1.4.0).
Free MicroPython heap about 0.45-0.5 MB. Wi-Fi: station only (no AP mode), so no phone captive portal; setup uses LCD plus serial.
USB-serial: FTDI FT2232, console on the first port at 115200.

## Reflashing MaixPy
`kflash` at 1500000 baud, board `maixduino`, official `maixpy_v0.6.3_2_gd8901fd22.bin`. Keep the model partition at 0x500000 untouched
(the YOLO kmodel lives there; a normal firmware flash does not overwrite it).

## Files
- `wifi_setup.py`: shows a network list on the LCD and serial, asks for the number and the password (typed by you), tries to connect twice,
  prints the IP, saves `/flash/wifi.cfg` and auto-connects on later boots. `forget()` removes it.
- `det_test.py`: `run(frames=20)` fetches `http://<pi>:<port>/small.jpg?w=320&h=240&q=60`, writes it to a temp file, decodes, runs YOLOv2
  (20 VOC classes including `person`), prints per-frame timings and a final `RESULT`. Edit the Pi address near the top.

## Measured results (20 frames)
| Step | Time |
|---|---|
| Fetch 320x240 JPEG (about 4 KB) from the Pi | 120-400 ms |
| JPEG decode (file based) | about 288 ms (46 ms in an earlier run on a clean filesystem) |
| YOLOv2 inference | 26 ms |
| End to end | **1.84 fps** |
Detections: none in that run, scene not controlled. Accuracy is untested.

## Constraints found
- `image.Image()` decodes JPEG from a file path only. A 1280x1024 JPEG raises MemoryError, so the Pi serves a 320x240 copy.
- The model needs exactly 320x240 input and `img.pix_to_ai()` before `kpu.run_yolo2`.
- Internal flash (SPIFFS) is tiny and fragile: unclosed file handles cause `ENOENT` or `SPIFFS Error -10007` until a **hard reset**
  (`machine.reset()`); a soft reset did not clear it. Always close files. Frequent writes wear the flash; a microSD card is the proper fix.
- If an old `boot.py` runs a demo that prints numbers forever, rename it so the board boots to a prompt.

## Recommended design
Do not route full video through the MaixDuino at about 2 fps. Instead the MaixDuino posts labels and boxes to the Pi (planned event receiver),
and the Pi overlays them on the full-rate stream. A microSD card should remove most of the decode cost and is worth testing.
