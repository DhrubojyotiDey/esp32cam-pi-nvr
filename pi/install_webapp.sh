#!/usr/bin/env bash
# Install or update the camera web app on the Pi:  sudo ./install_webapp.sh
# Undo:  sudo ./install_webapp.sh --undo <backup folder>
# The hub (nvr_hub.py, port 8080) is not changed. If the recorder changed, each recorder restarts once (a gap of some seconds).
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "run with sudo"; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
OPT=/opt/esp32cam-nvr; CONF=/etc/esp32cam-nvr.d; STATE=/var/lib/esp32cam-nvr
KNOWN=0c235a4eb8b3b30506977d5202c4db7be8322ac837b15aa27ec1e801661a8afa   # the recorder this version was built on

instances() { for f in "$CONF"/*.env; do grep -q '^STREAM_PORT=' "$f" && basename "$f" .env; done; }
port() { grep '^STREAM_PORT=' "$CONF/$1.env" | cut -d= -f2 | tr -d '\r'; }
online() { curl -s -m 10 "http://127.0.0.1:$(port "$1")/health" | python3 -c 'import json,sys
a=json.load(sys.stdin).get("last_frame_age_s"); sys.exit(not (a is not None and a<10))' 2>/dev/null; }

PAGE="webapp.py outages.py notices.py reach.py wifi_networks.py camera_address.py fw_update.py fw_build.py setup_camera.py cam_discover.py web firmware source"      # what the page needs besides the recorder's files

# Puts the recorder, the settings files and the page back. A backup from before the first install has no page: then the page is switched off.
undo() {
  local f changed=0
  [ -f "$1/cam_nvr.py" ] && [ -d "$1/conf" ] || { echo "$1 is not a backup"; return 1; }
  echo "restoring $1"
  # Only the newer cam_discover.py takes this request away; with an older one the search would start over and over.
  systemctl disable --now esp32cam-discover.path 2>/dev/null || true; rm -f "$STATE/discover-now"
  for f in cam_nvr.py view.py person_check.py; do [ ! -f "$1/$f" ] || cmp -s "$1/$f" "$OPT/$f" || changed=1; done
  for f in "$1"/conf/*.env; do cmp -s "$f" "$CONF/$(basename "$f")" || changed=1; done
  cp -a "$1/cam_nvr.py" "$OPT/"; cp -a "$1"/conf/* "$CONF/"; for f in view.py person_check.py; do [ ! -f "$1/$f" ] || cp -a "$1/$f" "$OPT/"; done
  if [ "$changed" = 1 ]; then for i in $(instances); do systemctl restart "esp32cam-nvr@$i"; done; else echo "recorder unchanged, not restarted"; fi
  if [ -f "$1/webapp.py" ]; then
    for f in $PAGE; do [ ! -e "$1/$f" ] || cp -a "$1/$f" "$OPT/"; done
    systemctl enable esp32cam-web.service; systemctl restart esp32cam-web.service
    echo "the page is back to the version in the backup"
  else
    systemctl disable --now esp32cam-web.service 2>/dev/null || true
    echo "this backup has no page, so the page is switched off"
  fi
}
if [ "${1:-}" = "--undo" ]; then undo "${2:?backup folder}"; exit; fi

for f in esp32cam_motion s3-ov3660-bench; do
  [ -d "$HERE/../firmware/$f" ] || { echo "firmware/$f is missing next to pi/. Copy the whole repository. Nothing installed."; exit 1; }
done
now=$(sha256sum "$OPT/cam_nvr.py" | cut -d' ' -f1)
if [ "$now" != "$KNOWN" ] && ! grep -q 'from view import View' "$OPT/cam_nvr.py"; then
  echo "The recorder on this Pi was changed by someone else ($now). Nothing installed."; exit 1
fi
python3 - "$HERE" <<'PY'
import sys; sys.path.insert(0, sys.argv[1]); sys.dont_write_bytecode = True
import numpy as np, view
out = view.View({"rotate": 90, "warmth": 50, "sharpness": 50}).apply(np.zeros((480, 640, 3), np.uint8))
assert out.shape == (640, 480, 3)
PY

B="$OPT/backup-web-$(date +%Y%m%d-%H%M%S)"; mkdir -p "$B/conf"
cp -a "$OPT/cam_nvr.py" "$B/"; cp -a "$CONF"/*.env "$CONF"/cameras.json "$B/conf/"
for f in view.py person_check.py $PAGE; do [ ! -e "$OPT/$f" ] || cp -a "$OPT/$f" "$B/"; done
echo "backup: $B"
was=(); for i in $(instances); do online "$i" && was+=("$i"); done
echo "online before: ${was[*]:-none}"
restart=0
cmp -s "$HERE/cam_nvr.py" "$OPT/cam_nvr.py" && cmp -s "$HERE/view.py" "$OPT/view.py" && cmp -s "$HERE/person_check.py" "$OPT/person_check.py" || restart=1

install -m 644 "$HERE/view.py" "$HERE/fw_update.py" "$HERE/fw_build.py" "$HERE/webapp.py" "$HERE/outages.py" "$HERE/notices.py" "$HERE/reach.py" "$HERE/wifi_networks.py" "$HERE/camera_address.py" "$HERE/person_check.py" "$HERE/cam_nvr.py" "$HERE/cam_discover.py" "$OPT/"
[ ! -f "$HERE/setup_camera.py" ] || install -m 644 "$HERE/setup_camera.py" "$OPT/"
if ls "$HERE"/firmware/*.bin >/dev/null 2>&1; then install -d "$OPT/firmware"; install -m 644 "$HERE"/firmware/*.bin "$OPT/firmware/"; fi
# The source of the camera firmware, from which the Pi builds (the tools for it: install_builder.sh).
rm -rf "$OPT/source"; install -d "$OPT/source"
for f in esp32cam_motion s3-ov3660-bench; do cp -r "$HERE/../firmware/$f" "$OPT/source/"; done
chmod -R u=rwX,go=rX "$OPT/source"
install -d "$OPT/web"; install -m 644 "$HERE"/web/* "$OPT/web/"
install -d -o pi -g pi "$STATE" "$STATE/view" "$STATE/firmware" "$STATE/build" "$STATE/address"
# The Pi's own object detector took about two of the four cores on the MaixDuino picture.
if [ -f "$CONF/maixduino.env" ] && ! grep -q '^PI_DETECT_INTERVAL=' "$CONF/maixduino.env"; then
  printf '\n# seconds between checks by the Pi detector; 0 = as often as it can\nPI_DETECT_INTERVAL=1\n' >> "$CONF/maixduino.env"
  restart=1
fi
# The router moved this camera; its name keeps working when the address changes again.
sed -i 's|"control_url": *"http://192.168.0.129"|"control_url": "http://esp32cam-643200.local"|' "$CONF/cameras.json"
python3 -m json.tool "$CONF/cameras.json" >/dev/null

if [ "$restart" = 1 ]; then for i in $(instances); do systemctl restart "esp32cam-nvr@$i"; done; else echo "recorder unchanged, not restarted"; fi
install -m 644 "$HERE"/esp32cam-{web.service,build.service,build.path,discover.path} /etc/systemd/system/
systemctl daemon-reload; systemctl enable --now esp32cam-build.path esp32cam-discover.path; systemctl enable esp32cam-web.service; systemctl restart esp32cam-web.service

for i in "${was[@]}"; do
  ok=0; for _ in $(seq 30); do sleep 2; online "$i" && { ok=1; break; }; done
  if [ "$ok" = 0 ]; then echo "$i did not come back, undoing"; undo "$B"; exit 1; fi
  echo "$i is back"
done
ok=0; for _ in $(seq 10); do sleep 1; curl -sf -m 5 http://127.0.0.1:8092/ >/dev/null && { ok=1; break; }; done
[ "$ok" = 1 ] || { echo "web app does not answer, undoing"; undo "$B"; exit 1; }
echo "done: http://<pi-ip>:8092/   undo: sudo $0 --undo $B"
