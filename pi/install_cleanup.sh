#!/usr/bin/env bash
# Repairs the nightly clean-up (esp32cam-merge.service), which fails with 217/USER when the unit was copied by hand
# and still has __USER__ in it. Run on the Pi from this folder:
#   sudo ./install_cleanup.sh            the job only LISTS what it would merge and delete (journalctl -u esp32cam-merge)
#   sudo ./install_cleanup.sh --delete   the job really merges each day and deletes old footage
# The files it replaces are kept in /opt/esp32cam-nvr/backup-cleanup-<time>.
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "run with sudo"; exit 1; }
MODE=" --list"; case "${1:-}" in --delete) MODE="";; "") ;; *) echo "unknown option $1"; exit 1;; esac
HERE=$(cd "$(dirname "$0")" && pwd)
OPT=/opt/esp32cam-nvr
UNIT=/etc/systemd/system/esp32cam-merge.service
ENVS=$(grep -ls '^STORAGE_DIR=' /etc/esp32cam-nvr.d/*.env | head -1 || true)
[ -n "$ENVS" ] || { echo "no camera is set up"; exit 1; }
value() { grep "^$1=" "$ENVS" | cut -d= -f2 | tr -d '\r'; }
MOUNT=$(value REQUIRE_MOUNT)
RUN_USER=$(stat -c %U "$(value STORAGE_DIR)")      # the job must be able to delete what the recorder wrote
bash -n "$HERE/merge_daily.sh"; bash -n "$HERE/merge_all.sh"

BAK="$OPT/backup-cleanup-$(date +%Y%m%d-%H%M%S)"
install -d "$BAK"
cp -p "$OPT/merge_daily.sh" "$OPT/merge_all.sh" "$UNIT" "$BAK/" 2>/dev/null || true
install -m 755 "$HERE/merge_daily.sh" "$HERE/merge_all.sh" "$OPT/"
sed -e "s|__USER__|$RUN_USER|g" -e "s|__MOUNT__|${MOUNT:-/}|g" -e "s|^\(ExecStart=.*\)$|\1$MODE|" "$HERE/esp32cam-merge.service" > "$UNIT"
systemctl daemon-reload
systemd-analyze verify "$UNIT" || true
echo "backup: $BAK"
grep -E '^(User|RequiresMountsFor|ExecStart)=' "$UNIT"
