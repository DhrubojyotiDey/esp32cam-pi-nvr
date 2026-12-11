#!/usr/bin/env bash
# Nightly merge for every camera (legacy single-camera env plus each /etc/esp32cam-nvr.d/*.env).
for f in /etc/esp32cam-nvr.d/*.env; do
  [ -f "$f" ] && ENV_FILE="$f" /opt/esp32cam-nvr/merge_daily.sh "$@" || true
done
if systemctl is-enabled --quiet esp32cam-nvr.service 2>/dev/null; then
  ENV_FILE=/etc/esp32cam-nvr.env /opt/esp32cam-nvr/merge_daily.sh "$@" || true
fi
