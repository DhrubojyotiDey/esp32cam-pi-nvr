#!/usr/bin/env bash
# Join one day's 10-minute segments into a single 24-hour file (no re-encode),
# then prune old footage. Usage: merge_daily.sh [YYYY-MM-DD]   (default: yesterday)
set -euo pipefail

ENV_FILE=${ENV_FILE:-/etc/esp32cam-nvr.env}
if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi

STORAGE_DIR=${STORAGE_DIR:-/mnt/hdd/cam}
REQUIRE_MOUNT=${REQUIRE_MOUNT-/mnt/hdd}
RETENTION_DAYS=${RETENTION_DAYS:-60}
SNAPSHOT_RETENTION_DAYS=${SNAPSHOT_RETENTION_DAYS:-30}
MIN_FREE_GB=${MIN_FREE_GB:-50}

if [ -n "$REQUIRE_MOUNT" ] && ! mountpoint -q "$REQUIRE_MOUNT"; then
  echo "$REQUIRE_MOUNT is not mounted, aborting" >&2; exit 1
fi

DAY=${1:-$(date -d yesterday +%F)}
SEG_DIR="$STORAGE_DIR/segments"
OUT_DIR="$STORAGE_DIR/daily"
OUT="$OUT_DIR/$DAY.mkv"
mkdir -p "$OUT_DIR"

mapfile -t FILES < <(find "$SEG_DIR" -maxdepth 1 -name "cam_${DAY}_*.ts" 2>/dev/null | sort)

if [ "${#FILES[@]}" -eq 0 ]; then
  echo "no segments for $DAY"
elif [ -e "$OUT" ] && [ "${FORCE:-0}" != "1" ]; then
  echo "$OUT already exists (FORCE=1 to redo)"
else
  # Only merge segments ffprobe can read; park unreadable ones in segments/bad (never deleted here)
  GOOD=(); SUM=0; SIZES=""
  for f in "${FILES[@]}"; do
    d=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$f" 2>/dev/null | cut -d. -f1 || true)
    if [ "${d:-0}" -gt 0 ] 2>/dev/null; then
      GOOD+=("$f"); SUM=$((SUM + d))
      SIZES+="$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0:s=x "$f" | head -1)"$'\n'
    else
      mkdir -p "$SEG_DIR/bad"; mv "$f" "$SEG_DIR/bad/"
      echo "unreadable segment moved to $SEG_DIR/bad/: $(basename "$f")" >&2
    fi
  done
  if [ "${#GOOD[@]}" -eq 0 ]; then echo "no readable segments for $DAY" >&2; exit 1; fi

  # Turning the camera or changing its resolution mid-day changes the picture size. Pieces of
  # different sizes joined without re-encoding do not play, so such a day stays in segments.
  if [ "$(printf '%s' "$SIZES" | sort -u | wc -l)" -gt 1 ]; then
    echo "$DAY has more than one picture size, keeping its segments unmerged"; exit 0
  fi

  LIST=$(mktemp); TMP="$OUT_DIR/.$DAY.part.mkv"
  trap 'rm -f "$LIST" "$TMP"' EXIT
  for f in "${GOOD[@]}"; do printf "file '%s'\n" "$f" >> "$LIST"; done
  ffmpeg -hide_banner -loglevel error -f concat -safe 0 -i "$LIST" -c copy -y "$TMP"
  DUR=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$TMP" | cut -d. -f1)
  # Accept only if the result is at least 98% of the summed segment durations
  if [ $(( ${DUR:-0} * 100 )) -ge $(( SUM * 98 )) ] && [ "${DUR:-0}" -gt 0 ]; then
    mv "$TMP" "$OUT"
    rm -f "${GOOD[@]}"
    echo "merged ${#GOOD[@]} segments into $OUT (${DUR}s of ${SUM}s)"
  else
    echo "merge too short (${DUR:-0}s of ${SUM}s), keeping segments" >&2; exit 1
  fi
fi

# Retention
find "$OUT_DIR" -name '*.mkv' -mtime +"$RETENTION_DAYS" -delete
[ -d "$SEG_DIR/bad" ] && find "$SEG_DIR/bad" -type f -mtime +"$RETENTION_DAYS" -delete
[ -d "$STORAGE_DIR/snapshots" ] && find "$STORAGE_DIR/snapshots" -name '*.jpg' -mtime +"$SNAPSHOT_RETENTION_DAYS" -delete

# Free-space guard: drop the oldest daily files until MIN_FREE_GB is available
while :; do
  FREE_GB=$(df --output=avail -BG "$STORAGE_DIR" | tail -1 | tr -dc 0-9)
  [ "${FREE_GB:-0}" -ge "$MIN_FREE_GB" ] && break
  OLDEST=$(find "$OUT_DIR" -name '*.mkv' | sort | head -1)
  [ -z "$OLDEST" ] && break
  echo "low disk (${FREE_GB} GB free), deleting $OLDEST"
  rm -f "$OLDEST"
done
