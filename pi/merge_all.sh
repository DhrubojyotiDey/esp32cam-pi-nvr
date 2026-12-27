#!/usr/bin/env bash
# Nightly merge for every camera (each /etc/esp32cam-nvr.d/*.env, and the old single-camera recorder if it is still in use).
# merge_all.sh --list only prints what would be merged and deleted.
HERE=$(cd "$(dirname "$0")" && pwd)
CONF=${CONF:-/etc/esp32cam-nvr.d}
for f in "$CONF"/*.env; do
  grep -qs '^STORAGE_DIR=' "$f" || continue      # settings of something else, such as the doorbell
  echo "== $(basename "$f" .env)"
  ENV_FILE="$f" "$HERE/merge_daily.sh" "$@" || true
done
if systemctl is-enabled --quiet esp32cam-nvr.service 2>/dev/null; then
  ENV_FILE=/etc/esp32cam-nvr.env "$HERE/merge_daily.sh" "$@" || true
fi
