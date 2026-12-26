#!/bin/sh
# Copies the shared update code into every firmware folder. With --check: only says whether the copies are current.
cd "$(dirname "$0")/.." || exit 1
bad=0
for d in firmware/esp32cam_motion firmware/s3-ov3660-bench/src; do
  [ -d "$d" ] || continue
  if [ "$1" = "--check" ]; then
    cmp -s firmware/common/wireless_update.h "$d/wireless_update.h" || { echo "$d/wireless_update.h is out of date"; bad=1; }
  else cp firmware/common/wireless_update.h "$d/wireless_update.h"; fi
done
exit $bad
