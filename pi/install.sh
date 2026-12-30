#!/usr/bin/env bash
# Run on the Pi from this folder:  sudo ./install.sh
# Installs the recorder, the camera auto-discovery timer and the nightly merge timer.
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "run with sudo"; exit 1; }
RUN_USER=${SUDO_USER:-root}
HERE=$(cd "$(dirname "$0")" && pwd)

apt-get update
apt-get install -y ffmpeg python3-opencv python3-numpy

install -d /opt/esp32cam-nvr /etc/esp32cam-nvr.d
install -m 755 "$HERE/cam_nvr.py" "$HERE/cam_discover.py" "$HERE/merge_daily.sh" "$HERE/merge_all.sh" /opt/esp32cam-nvr/
install -m 644 "$HERE/view.py" "$HERE/camera_address.py" "$HERE/person_check.py" /opt/esp32cam-nvr/      # used by cam_nvr.py

if [ ! -f /etc/esp32cam-nvr.env ]; then
  install -o "$RUN_USER" -m 600 "$HERE/esp32cam-nvr.env" /etc/esp32cam-nvr.env
  echo "created /etc/esp32cam-nvr.env"
fi
MOUNT=$(grep -E '^REQUIRE_MOUNT=' /etc/esp32cam-nvr.env | cut -d= -f2)
MOUNT=${MOUNT:-/}
STORAGE_ROOT=$(grep -E '^STORAGE_DIR=' /etc/esp32cam-nvr.env | cut -d= -f2 | sed 's|/[^/]*$||')

for u in esp32cam-nvr@.service esp32cam-merge.service; do
  sed -e "s|__USER__|$RUN_USER|g" -e "s|__MOUNT__|$MOUNT|g" "$HERE/$u" > "/etc/systemd/system/$u"
done
# discovery runs as root (it writes /etc/esp32cam-nvr.d and enables services)
sed -e "s|^ExecStart=.*|ExecStart=/usr/bin/python3 /opt/esp32cam-nvr/cam_discover.py|" \
    -e "/^\[Service\]/a Environment=RUN_USER=$RUN_USER\nEnvironment=STORAGE_ROOT=${STORAGE_ROOT:-/mnt/hdd/cam}" \
    "$HERE/esp32cam-discover.service" > /etc/systemd/system/esp32cam-discover.service
install -m 644 "$HERE/esp32cam-discover.timer" "$HERE/esp32cam-merge.timer" "$HERE/esp32cam-discover.path" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now esp32cam-discover.timer esp32cam-discover.path esp32cam-merge.timer

echo
echo "Installed. Next:"
echo "  1. sudo nano /etc/esp32cam-nvr.env   (set STORAGE_DIR / REQUIRE_MOUNT to your HDD; CAM_URL is ignored for auto-found cameras)"
echo "  2. Flash a camera and join it to Wi-Fi. Within ~2 minutes a recorder for it appears:"
echo "       systemctl list-units 'esp32cam-nvr@*'"
echo "  3. journalctl -u 'esp32cam-nvr@*' -f"
