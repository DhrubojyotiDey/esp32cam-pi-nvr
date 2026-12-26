#!/bin/sh
# Copies the shared code (wireless updates, board and camera detection) into every firmware folder. With --check: only says whether the copies are current.
cd "$(dirname "$0")/.." || exit 1
bad=0
for d in firmware/esp32cam_motion firmware/s3-ov3660-bench/src; do
  [ -d "$d" ] || continue
  for f in wireless_update.h camera_module.h; do
    if [ "$1" = "--check" ]; then
      cmp -s "firmware/common/$f" "$d/$f" || { echo "$d/$f is out of date"; bad=1; }
    else cp "firmware/common/$f" "$d/$f"; fi
  done
done
exit $bad
