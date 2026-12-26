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
for d in firmware/esp32cam_motion firmware/s3-ov3660-bench/src firmware/starter_esp32 firmware/starter_esp32s3; do
  for f in wireless_update.h camera_module.h; do put "firmware/common/$f" "$d/$f"; done
done
# The starter uses the Wi-Fi code and the clean start of the ESP32-CAM sketch as they are.
{ echo "// Made by tools/sync_wireless_update.sh from esp32cam_motion.ino. Do not edit."
  sed -n '/^\/\/ =* Wi-Fi station/,/^\/\/==RETRY-END==/p; /^\/\/==CLEAN-BEGIN==/,/^\/\/==CLEAN-END==/p' firmware/esp32cam_motion/esp32cam_motion.ino; } > "$new"
for d in firmware/starter_esp32 firmware/starter_esp32s3; do
  put "$new" "$d/sketch_parts.h"; put firmware/common/starter.h "$d/starter.h"; put firmware/common/setup_page.h "$d/setup_page.h"
done
rm -f "$new"
exit $bad
