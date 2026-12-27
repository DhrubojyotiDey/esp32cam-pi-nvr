#!/usr/bin/env bash
# Join one day's 10-minute segments into a single 24-hour file (no re-encode), then delete old footage.
# Usage: merge_daily.sh [--list] [YYYY-MM-DD]   (default: yesterday)
# --list only prints what would be merged and deleted. It changes nothing.
set -euo pipefail

LIST_ONLY=0
if [ "${1:-}" = "--list" ]; then LIST_ONLY=1; shift; fi

ENV_FILE=${ENV_FILE:-/etc/esp32cam-nvr.env}
if [ -f "$ENV_FILE" ]; then set -a; . <(tr -d '\r' < "$ENV_FILE"); set +a; fi      # a file saved on Windows ends every value with \r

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

merge_day() {
  local files good=() sum=0 sizes="" list tmp dur info d f
  mapfile -t files < <(find "$SEG_DIR" -maxdepth 1 -name "cam_${DAY}_*.ts" 2>/dev/null | sort)
  if [ "${#files[@]}" -eq 0 ]; then echo "no segments for $DAY"; return 0; fi
  if [ -e "$OUT" ] && [ "${FORCE:-0}" != "1" ]; then echo "$OUT already exists (FORCE=1 to redo)"; return 0; fi

  # Only merge segments ffprobe can read; park unreadable ones in segments/bad
  for f in "${files[@]}"; do
    info=$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height:format=duration -of default=nw=1 "$f" 2>/dev/null || true)
    d=$(sed -n 's/^duration=\([0-9]*\).*/\1/p' <<< "$info" | head -1)
    if [ "${d:-0}" -gt 0 ]; then
      good+=("$f"); sum=$((sum + d))
      sizes+="$(grep -E '^(width|height)=' <<< "$info" | sort -u | tr '\n' ' ')"$'\n'
    elif [ "$LIST_ONLY" = 1 ]; then
      echo "would move to $SEG_DIR/bad (unreadable): $f"
    else
      mkdir -p "$SEG_DIR/bad"; mv "$f" "$SEG_DIR/bad/"
      echo "unreadable segment moved to $SEG_DIR/bad/: $(basename "$f")" >&2
    fi
  done
  if [ "${#good[@]}" -eq 0 ]; then echo "no readable segments for $DAY" >&2; return 1; fi

  # Turning the camera or changing its resolution mid-day changes the picture size. Pieces of
  # different sizes joined without re-encoding do not play, so such a day stays in segments.
  if [ "$(printf '%s' "$sizes" | sort -u | wc -l)" -gt 1 ]; then
    echo "$DAY has more than one picture size, keeping its segments unmerged"; return 0
  fi
  if [ "$LIST_ONLY" = 1 ]; then
    echo "would merge ${#good[@]} segments of $DAY ($((sum / 60)) min, $(du -ch "${good[@]}" | tail -1 | cut -f1)) into $OUT and then delete those segments"
    return 0
  fi

  mkdir -p "$OUT_DIR"
  list=$(mktemp); tmp="$OUT_DIR/.$DAY.part.mkv"
  trap "rm -f '$list' '$tmp'" EXIT
  for f in "${good[@]}"; do printf "file '%s'\n" "$f" >> "$list"; done
  ffmpeg -nostdin -hide_banner -loglevel error -f concat -safe 0 -i "$list" -c copy -y "$tmp" || true      # judged by its length below
  dur=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$tmp" 2>/dev/null | cut -d. -f1 || true)
  # Accept only if the result is at least 98% of the summed segment durations
  if [ "${dur:-0}" -gt 0 ] && [ $((dur * 100)) -ge $((sum * 98)) ]; then
    mv "$tmp" "$OUT"
    rm -f "${good[@]}"
    echo "merged ${#good[@]} segments into $OUT (${dur}s of ${sum}s)"
  else
    echo "merge too short (${dur:-0}s of ${sum}s), keeping segments" >&2; return 1
  fi
}

prune() {      # folder, name pattern, days
  [ -d "$1" ] || return 0
  if [ "$LIST_ONLY" = 1 ]; then
    find "$1" -maxdepth 1 -type f -name "$2" -mtime +"$3" -printf "would delete (older than $3 days): %p, %k KB\n" | sort
  else
    find "$1" -maxdepth 1 -type f -name "$2" -mtime +"$3" -delete
  fi
}

failed=0
merge_day || failed=1      # old footage is pruned even when the day could not be merged

prune "$OUT_DIR" '*.mkv' "$RETENTION_DAYS"
prune "$SEG_DIR" 'cam_*.ts' "$RETENTION_DAYS"      # days that were never merged
prune "$SEG_DIR/bad" '*' "$RETENTION_DAYS"
prune "$STORAGE_DIR/snapshots" '*.jpg' "$SNAPSHOT_RETENTION_DAYS"

# Free-space guard: drop the oldest daily files until MIN_FREE_GB is available
while :; do
  FREE_GB=$(df --output=avail -BG "$STORAGE_DIR" | tail -1 | tr -dc 0-9)
  [ "${FREE_GB:-0}" -ge "$MIN_FREE_GB" ] && break
  if [ "$LIST_ONLY" = 1 ]; then echo "would delete the oldest daily files: $FREE_GB GB free, $MIN_FREE_GB GB wanted"; break; fi
  OLDEST=$(find "$OUT_DIR" -name '*.mkv' 2>/dev/null | sort | head -1)
  [ -z "$OLDEST" ] && break
  echo "low disk (${FREE_GB} GB free), deleting $OLDEST"
  rm -f "$OLDEST"
done
exit $failed
