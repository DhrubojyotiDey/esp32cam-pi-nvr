#!/usr/bin/env bash
# Installs what the Pi needs to build camera firmware itself (fw_build.py):  ./install_builder.sh [folder]
# Run it as the user of the web app (pi), not with sudo. About 7 GB, all in one folder on the hard disk; deleting that
# folder removes everything. Running it again continues where it stopped.
#   ESP32     Arduino core for the sketch esp32cam_motion
#   ESP32-S3  ESP-IDF and Espressif's detection models for s3-ov3660-bench
# The versions are fixed, so that every build uses what the firmware was tested with. Change them together with the firmware.
set -euo pipefail
ROOT=${1:-/storage/esp-build}
CLI=1.6.0; CORE=3.3.12
CLI_SHA_aarch64=2ed4e1436bb3be1265966af8eba95dd25e28f3a9f92d0a58d371ed14dbaf550f
CLI_SHA_x86_64=321ee249f44c78053234fec0f36101092bc6021bf24939e15e0cc2449c5ed250
IDF=v6.0; IDF_COMMIT=662a3be354759d9487bf4b1a629fadb766cb1800
GH=https://github.com
arch=$(uname -m)
case $arch in aarch64) cli=ARM64;; x86_64) cli=64bit;; *) echo "No build tools for $arch"; exit 1;; esac
[ "$(id -u)" -ne 0 ] || [ -n "${ALLOW_ROOT:-}" ] || { echo "run without sudo"; exit 1; }
[ -d "$ROOT" ] || mkdir -p "$ROOT" 2>/dev/null || sudo install -d -o "$(id -un)" -g "$(id -gn)" "$ROOT"
cd "$ROOT"; mkdir -p done download bin
ROOT=$PWD
NINJA_SHA_aarch64=5c25c6570b0155e95fce5918cb95f1ad9870df5768653afe128db822301a05a1
curl() { command curl --connect-timeout 10 "$@"; }    # one of GitHub's servers did not answer from the owner's network
say() { echo "$(date +%H:%M:%S) $*"; }
once() { [ -e "done/$1" ] || { say "$1"; "step_$1"; touch "done/$1"; }; }
# get <url> <sha256> <file>
get() {
  if ! echo "$2  $3" | sha256sum -c --status 2>/dev/null; then
    curl -fsSL --retry 5 --retry-delay 5 -o "$3.part" "$1"
    echo "$2  $3.part" | sha256sum -c --status || { echo "$1 is not the expected file"; return 1; }
    mv "$3.part" "$3"
  fi
}

step_arduino_cli() {
  local sha=CLI_SHA_$arch
  get "$GH/arduino/arduino-cli/releases/download/v$CLI/arduino-cli_${CLI}_Linux_$cli.tar.gz" "${!sha}" download/cli.tar.gz
  tar xzf download/cli.tar.gz -C bin arduino-cli
}
# Only the parts for the ESP32. "arduino-cli core install" would also fetch the tools for six other chips.
step_arduino_core() {
  mkdir -p arduino/data
  curl -fsSL --retry 5 -o arduino/data/package_esp32_index.json "$GH/espressif/arduino-esp32/releases/download/$CORE/package_esp32_index.json"
  python3 - "$CORE" "$arch" > download/core.txt <<'PY'
import json, sys
core, arch = sys.argv[1:]
p = json.load(open("arduino/data/package_esp32_index.json"))["packages"][0]
f = next(x for x in p["platforms"] if x["version"] == core)
print(f["url"], f["checksum"].split(":")[1], f["archiveFileName"], f"packages/esp32/hardware/esp32/{core}")
need = {(t["name"], t["version"]) for t in f["toolsDependencies"] if t["name"] in ("esp-x32", "esp32-libs", "esptool_py")}
for t in p["tools"]:
    if (t["name"], t["version"]) in need:
        s = next(x for x in t["systems"] if x["host"].startswith(arch) and "linux" in x["host"])
        print(s["url"], s["checksum"].split(":")[1], s["archiveFileName"], f"packages/esp32/tools/{t['name']}/{t['version']}")
PY
  local url sha file to
  while read -r url sha file to; do
    say "  $file"
    get "$url" "$sha" "download/$file"
    rm -rf unpack "arduino/data/$to"; mkdir -p unpack "arduino/data/$(dirname "$to")"
    case $file in *.zip) python3 -c 'import sys,shutil; shutil.unpack_archive(*sys.argv[1:])' "download/$file" unpack;; *) tar xf "download/$file" -C unpack;; esac
    mv unpack/* "arduino/data/$to"                    # every archive holds one folder
    rm -rf unpack "download/$file"
  done < download/core.txt
  find arduino/data/packages/esp32 -path '*/bin/*' -type f -exec chmod +x {} +
  chmod +x arduino/data/packages/esp32/tools/esptool_py/*/*
}
step_arduino_ctags() {                                # the one tool that Arduino itself hosts
  local to=arduino/data/packages/builtin/tools/ctags/5.8-arduino11 host=$arch-linux-gnu
  [ "$arch" = aarch64 ] || host=$arch-pc-linux-gnu
  [ ! -x "$to/ctags" ] || return 0
  mkdir -p "$to"
  curl -fsSL --retry 5 -o download/ctags.tar.bz2 "https://downloads.arduino.cc/tools/ctags-5.8-arduino11-pm-$host.tar.bz2"
  tar xjf download/ctags.tar.bz2 -C "$to" --strip-components=1
}

step_idf() {
  rm -rf idf
  git -c advice.detachedHead=false clone -q --depth 1 -b $IDF $GH/espressif/esp-idf.git idf
  [ "$(git -C idf rev-parse HEAD)" = $IDF_COMMIT ] || { echo "ESP-IDF $IDF is not the expected commit"; return 1; }
}
step_idf_parts() { git -C idf submodule --quiet update --init --depth 1 --recursive --jobs 4; }
step_idf_tools() {
  local ninja=ninja mirror=
  if [ "$arch" = aarch64 ]; then                      # ESP-IDF v6.0 has no ninja for it, so the same version from its makers
    ninja=
    get $GH/ninja-build/ninja/releases/download/v1.12.1/ninja-linux-aarch64.zip $NINJA_SHA_aarch64 download/ninja.zip
    mkdir -p idf-tools/tools/ninja/1.12.1
    python3 -c 'import sys,shutil; shutil.unpack_archive(*sys.argv[1:])' download/ninja.zip idf-tools/tools/ninja/1.12.1
    chmod +x idf-tools/tools/ninja/1.12.1/ninja
  fi
  if curl -fsSI -o /dev/null https://dl.espressif.com/ 2>/dev/null; then mirror=dl.espressif.com/github_assets; fi
  # shellcheck disable=SC2086
  IDF_GITHUB_ASSETS=$mirror IDF_TOOLS_PATH=$ROOT/idf-tools python3 idf/tools/idf_tools.py --non-interactive install xtensa-esp-elf cmake $ninja esp-rom-elfs > download/idf-tools.log 2>&1 \
    || { tail -n 5 download/idf-tools.log; return 1; }
  rm -rf idf-tools/dist
}
step_idf_python() {
  rm -rf idf-python; python3 -m venv idf-python
  local limit=()
  if curl -fsSL --retry 2 -o download/constraints.txt https://dl.espressif.com/dl/esp-idf/espidf.constraints.v6.0.txt; then limit=(-c download/constraints.txt)
  else echo "  Espressif's list of tested Python packages is not available, using the newest"; fi
  idf-python/bin/pip install -q --disable-pip-version-check --no-cache-dir "${limit[@]}" -r idf/tools/requirements/requirements.core.txt
}
# part <repository> <commit> <folder in it> <folder in components>
part() {
  local repo=download/$(basename "$1")
  if [ "$(git -C "$repo" rev-parse HEAD 2>/dev/null)" != "$2" ]; then
    rm -rf "$repo"; git init -q "$repo"
    git -C "$repo" remote add origin "$GH/$1.git"
    git -C "$repo" config core.sparseCheckout true
    git -C "$repo" config extensions.partialClone origin
    git -C "$repo" config remote.origin.promisor true
    git -C "$repo" config remote.origin.partialclonefilter blob:none
  fi
  if [ "$3" = . ]; then echo "/*"; else echo "/$3/"; fi >> "$repo/.git/info/sparse-checkout"
  git -C "$repo" fetch -q --depth 1 --filter=blob:none origin "$2"
  git -C "$repo" -c advice.detachedHead=false checkout -q "$2"
  git -C "$repo" read-tree -mu HEAD
  rm -rf "components/$4"; mkdir -p components; cp -r "$repo/$3" "components/$4"
}
step_components() {
  local dl=ffd9cbc4ca4cf31e9b3613b817ee06f45fe66c30
  part espressif/esp32-camera 823cf9d4056e47a926a095d9f7a3a250a9ee99cd . esp32-camera
  part espressif/idf-extra-components f60c6e13f2033a17d219f58ad22d6c02f49fabbb esp_jpeg esp_jpeg
  part espressif/esp-adf-libs d98cd582f0b7dc2b8fb187f898ad98c8dcb5f958 esp_new_jpeg esp_new_jpeg
  part espressif/esp-dl $dl esp-dl esp-dl
  part espressif/esp-dl $dl tools/dl_fft dl_fft
  part espressif/esp-dl $dl models/human_face_detect human_face_detect
  part espressif/esp-dl $dl models/pedestrian_detect pedestrian_detect
  # The component manager, which would add this by itself, is off: with it a build would need the internet.
  sed -i 's/^  REQUIRES ${req}$/  REQUIRES ${req} esp_jpeg/' components/esp32-camera/CMakeLists.txt
  grep -q 'REQUIRES ${req} esp_jpeg' components/esp32-camera/CMakeLists.txt
  rm -rf components/*/.git download/esp32-camera download/idf-extra-components download/esp-adf-libs download/esp-dl
}

command -v git >/dev/null && command -v curl >/dev/null && python3 -c 'import venv, ensurepip' 2>/dev/null \
  || { echo "First run: sudo apt install git curl python3-venv"; exit 1; }
[ "$(df --output=avail -k . | tail -n 1)" -gt 12000000 ] || { echo "Less than 12 GB free in $ROOT"; exit 1; }
for s in arduino_cli arduino_core arduino_ctags idf idf_parts idf_tools idf_python components; do once $s; done
rm -rf download
echo "arduino-esp32 $CORE, ESP-IDF $IDF" > ready
say "ready: $(du -sh . | cut -f1) in $ROOT"
