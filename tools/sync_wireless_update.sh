#!/bin/sh
# Copies the shared code into every firmware folder, because the Arduino IDE only sees a sketch's own folder.
# With --check: only says whether the copies are current.
cd "$(dirname "$0")/.." || exit 1
bad=0; new=$(mktemp)
put() {   # put <new file> <place>
  cmp -s "$1" "$2" && return
  if [ "$check" = 1 ]; then echo "$2 is out of date"; bad=1; else cp "$1" "$2"; fi
}
[ "$1" = "--check" ] && check=1
for d in firmware/esp32cam_motion firmware/s3-ov3660-bench/src firmware/camera_starter; do
  for f in wireless_update.h camera_module.h; do put "firmware/common/$f" "$d/$f"; done
done
for d in firmware/esp32cam_motion firmware/s3-ov3660-bench/src; do
  for f in wifi_networks.h restart_log.h pairing.h checkin.h; do put "firmware/common/$f" "$d/$f"; done
done
put firmware/common/jpeg_check.h firmware/s3-ov3660-bench/src/jpeg_check.h
# The MaixDuino's ESP32 (maixlink, ESP-IDF in C) uses the saved networks through maixduino/esp32-maixlink/src/wn_glue.cpp.
put firmware/common/wifi_networks.h maixduino/esp32-maixlink/src/wifi_networks.h
# The starter needs one network only: it has its own small Wi-Fi code, and the clean start of the ESP32-CAM sketch as it is.
{ echo "// Made by tools/sync_wireless_update.sh from starter_wifi.inc and esp32cam_motion.ino. Do not edit."
  cat firmware/common/starter_wifi.inc
  sed -n '/^\/\/==CLEAN-BEGIN==/,/^\/\/==CLEAN-END==/p' firmware/esp32cam_motion/esp32cam_motion.ino; } > "$new"
put "$new" firmware/camera_starter/sketch_parts.h
rm -f "$new"
exit $bad
