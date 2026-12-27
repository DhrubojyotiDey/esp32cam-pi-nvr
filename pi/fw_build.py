#!/usr/bin/env python3
"""Camera firmware made for one board: looks for a finished one in the GitHub repository, else builds it on the Pi.

What a firmware is made for is a "plan": chip, flash, memory and wiring of the board, as its starter detected them (or as
the person corrected them in the wizard). The plan's name is the board type of the firmware, for example
esp32s3-16m-o8-5c1f0e: the same hardware always gets the same name, so a finished firmware is found again and a second
board of the same kind needs no new build. Every camera module works with every firmware; it is detected at each start.

Two processes. setup_camera.py and fw_update.py use plan(), search() and build(). The building itself is done by this
file as a program, started by esp32cam-build.path when a request appears. It has its own service, so that a build gets
only the time and memory the recorders leave over, and goes on when the web app restarts.
    QUEUE/request.json   what to build        QUEUE/status.json   how it is going       QUEUE/<name>_<version>.bin   result

The tools (install_builder.sh) and all files of the builds are in BUILD_ROOT on the hard disk.
"""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("BUILD_ROOT", "/storage/esp-build"))
SOURCE = Path(os.environ.get("FIRMWARE_SOURCE", str(HERE / "source" if (HERE / "source").is_dir() else HERE.parent / "firmware")))
QUEUE = Path(os.environ.get("BUILD_QUEUE", "/var/lib/esp32cam-nvr/build"))
REPO = os.environ.get("FIRMWARE_REPO", "DhrubojyotiDey/esp32cam-pi-nvr")      # empty = don't look there
BRANCHES = os.environ.get("FIRMWARE_BRANCHES", "").split()                    # besides the main branch
GITHUB = os.environ.get("GITHUB_API", "https://api.github.com")
DIRECT = os.environ.get("BUILD_DIRECT") == "1"                                # start the builder without systemd (tests)
LONGEST = 90 * 60                                                             # seconds for one build
MB = 1 << 20
PINS = ("pwdn", "reset", "xclk", "sda", "scl", "d7", "d6", "d5", "d4", "d3", "d2", "d1", "d0", "vsync", "href", "pclk")
OWN = "Own pins"                                                              # name of a wiring that the person entered
KINDS = {"ESP32": {"folder": "esp32cam_motion", "code": "esp32cam_motion.ino", "steps": 132, "minutes": 5},
         "ESP32-S3": {"folder": "s3-ov3660-bench", "code": "src/main.cpp", "minutes": 20}}


class Failed(Exception):
    """Something to show to the person."""


# ------------------------------------------------------------------ what to make
def _code(family):
    return (SOURCE / KINDS[family]["folder"] / KINDS[family]["code"]).read_text()


def version(family):
    """The version that a build on this Pi would have."""
    return re.search(r'^#define FW_VERSION\s+"([^"]+)"', _code(family), re.M).group(1)


def number(v):
    """motion-10 is newer than motion-9."""
    return [int(x) for x in re.findall(r"\d+", v)]


def wirings(family):
    """The known wirings, from the firmware's own list: {name: {pin: number}}."""
    text = (SOURCE / KINDS[family]["folder"] / Path(KINDS[family]["code"]).parent / "camera_module.h").read_text()
    s3, other = re.search(r"CONFIG_IDF_TARGET_ESP32S3\n(.*?)#else\n(.*?)#endif", text, re.S).groups()
    return {n: dict(zip(PINS, (int(x) for x in v.split(","))))
            for n, v in re.findall(r'\{"([^"]+)",([-\d,\s]+)\}', s3 if family == "ESP32-S3" else other)}


def check_pins(hw, pins):
    """Pins the person entered. Raises Failed with the reason when no camera can be connected like that.
    The starter checks again; a wrong pin could crash the chip."""
    s3 = hw["family"] == "ESP32-S3"
    last = 48 if s3 else 39
    if s3:
        taken = {**dict.fromkeys(range(26, 33), "is used by the flash memory"), **dict.fromkeys(range(22, 26), "does not exist"),
                 19: "is used by USB", 20: "is used by USB"}
        if hw["psram"] > 7 * MB:
            taken.update(dict.fromkeys(range(33, 38), "is used by the extra memory"))
    else:
        taken = {**dict.fromkeys(range(6, 12), "is used by the flash memory"), 16: "is used by the extra memory", 17: "is used by the extra memory",
                 **dict.fromkeys((20, 24, 28, 29, 30, 31), "does not exist")}
    if not isinstance(pins, dict) or set(pins) != set(PINS):
        raise Failed("Enter every pin. -1 means not connected")
    used = {}
    for p in PINS:
        v = pins[p]
        if isinstance(v, bool) or not isinstance(v, int) or not -1 <= v <= last:
            raise Failed(f"{p.upper()}: the pin must be a number from 0 to {last}, or -1 for not connected")
        if v < 0:
            if p in ("pwdn", "reset"):
                continue
            raise Failed(f"{p.upper()}: every camera needs this pin")
        if v in taken:
            raise Failed(f"{p.upper()}: pin {v} {taken[v]} on this chip")
        if not s3 and v >= 34 and p in PINS[:5]:
            raise Failed(f"{p.upper()}: pin {v} can only be an input on this chip")
        if v in used:
            raise Failed(f"{p.upper()} and {used[v].upper()} have the same pin")
        used[v] = p
    return {p: pins[p] for p in PINS}


def plan(hw, wiring, pins=None):
    """What to make for a board. hw = the starter's /hardware. Raises Failed when no firmware can run on it."""
    family = hw["family"]
    if family not in KINDS:
        raise Failed(f"There is no camera firmware for the {family}")
    pins = check_pins(hw, pins) if wiring == OWN else wirings(family).get(wiring)
    if not pins:
        raise Failed(f"The wiring {wiring} is not known here")
    psram, flash = round(hw["psram"] / MB), hw["flash"] // MB
    if psram < 2:
        raise Failed("The starter found no extra memory (PSRAM), which the camera needs. If the board has some, upload the starter "
                     "again with the right PSRAM setting")
    code = hashlib.sha256(",".join(str(pins[p]) for p in PINS).encode()).hexdigest()[:6]
    p = {"family": family, "wiring": wiring, "pins": pins}
    if family == "ESP32":                                         # one build fits every size of flash and memory
        p.update(board=f"esp32-cam-{code}", text=f"ESP32, {wiring}")
        room = 1.4
    else:
        flash = 16 if flash >= 16 else 8 if flash >= 8 else 4
        octal, detect = psram >= 8, psram >= 8 and flash >= 8     # modules with 8 MB or more use the eight-line kind
        p.update(board=f"esp32s3-{flash}m-{'o' if octal else 'q'}{psram}-{code}", flash=flash, octal=octal, detect=detect,
                 text=f"ESP32-S3, {flash} MB flash, {psram} MB PSRAM, {wiring}" + ("" if detect else ", without person detection"))
        room = 3.6 if detect else 1.7
    if hw["max_size"] < room * MB:
        raise Failed("There is no room for the camera firmware. Upload the starter again with the settings from its guide")
    if wiring == OWN:
        p["text"] += " " + "/".join(str(pins[k]) for k in PINS)
    return p


# ------------------------------------------------------------------ GitHub
def _get(url, most):
    r = urllib.request.Request(url, headers={"User-Agent": "camera-nvr", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(r, timeout=20) as f:
        data = f.read(most + 1)
    if len(data) > most:
        raise ValueError("too large")
    return data


def search(p, log=print, above=None):
    """The newest finished firmware for this plan in the repository: (version, .bin) or None. Looks for files called
    <board type>_<version>.bin in every folder and among the files of the releases. Older than our own code does not count.
    above = look only for versions newer than this one."""
    if not REPO:
        return None
    found = {}
    want = re.compile(re.escape(p["board"]) + r"_([A-Za-z0-9._-]{1,31})\.bin")

    def ask(path):
        try:
            return json.loads(_get(f"{GITHUB}/repos/{REPO}{path}", 20 * MB))
        except (OSError, ValueError) as e:                        # HTTPError is an OSError
            log(f"GitHub {path or REPO}: {e}")
            return None
    for branch in [(ask("") or {}).get("default_branch"), *BRANCHES]:
        for f in ((ask(f"/git/trees/{branch}?recursive=1") if branch else None) or {}).get("tree", []):
            m = want.fullmatch(f["path"].rsplit("/", 1)[-1])
            if m and f["type"] == "blob":
                found.setdefault(m[1], ("blob", f["url"]))
    for r in ask("/releases?per_page=30") or []:
        for a in r["assets"]:
            m = want.fullmatch(a["name"])
            if m:
                found.setdefault(m[1], ("file", a["browser_download_url"]))
    good = [v for v in found if (number(v) > number(above) if above else number(v) >= number(version(p["family"])))]
    for v in sorted(good, key=number, reverse=True):
        kind, url = found[v]
        try:
            if kind == "file":
                return v, _get(url, 8 * MB)
            import base64
            return v, base64.b64decode(json.loads(_get(url, 12 * MB))["content"])
        except (OSError, ValueError, KeyError) as e:
            log(f"{url}: {e}")
    return None


# ------------------------------------------------------------------ asking for a build
def _write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


def _read(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def ready():
    """Can this Pi build?"""
    return (ROOT / "ready").is_file() and all((SOURCE / k["folder"] / k["code"]).is_file() for k in KINDS.values())


def _work(p):
    """Folder of a build. Boards that differ only in the wiring share it, so that only one file is compiled again."""
    return ROOT / "work" / ("esp32" if p["family"] == "ESP32" else re.sub("-[^-]*$", "", p["board"]))


def minutes(p):
    """About how long a build will take."""
    took = _read(ROOT / "work" / "times.json")
    again = took.get(_work(p).name)
    return max(1, round((again or took.get(p["family"], KINDS[p["family"]]["minutes"] * 60)) / 60))


def build(p, progress):
    """Has the firmware built and returns the .bin. progress(text, percent) is called about once a second.
    Joins a build of the same firmware that is already running, for example after the web app was restarted."""
    key = f"{p['board']}_{version(p['family'])}"
    asked = time.time()
    st = _read(QUEUE / "status.json")
    if st.get("key") != key or st.get("state") != "running" or asked - st.get("time", 0) > 30:
        QUEUE.mkdir(parents=True, exist_ok=True)
        (QUEUE / "status.json").unlink(missing_ok=True)
        _write(QUEUE / "request.json", {"key": key, "plan": p})
        if DIRECT:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve())], start_new_session=True)
    seen = asked
    while True:
        time.sleep(1)
        st, now = _read(QUEUE / "status.json"), time.time()
        if st.get("key") == key:
            seen = st["time"]
            if st["state"] == "done":
                out = QUEUE / (key + ".bin")
                data = out.read_bytes()
                out.unlink()
                return data
            if st["state"] == "failed":
                raise Failed(st["text"])
            progress(st["text"], st["percent"])
        elif st.get("state") == "running" and now - st["time"] < 30:      # asked for before the web app restarted
            seen = now
            progress("Waiting for another build to finish", None)
        if now - seen > 60:
            raise Failed("The build stopped unexpectedly. Try again" if st else "The build service of the Pi did not start")


# ------------------------------------------------------------------ the builder
class Build:
    def __init__(self, key, p):
        self.key, self.p, self.state, self.text, self.percent = key, p, "running", "Preparing", 0
        self.folder = SOURCE / KINDS[p["family"]]["folder"]
        self.work = _work(p)
        self.begin = time.time()
        self.lock = threading.Lock()

    def tell(self, **now):
        with self.lock:
            self.__dict__.update(now)
            _write(QUEUE / "status.json", {"key": self.key, "state": self.state, "text": self.text, "percent": self.percent, "time": time.time()})

    def files(self, src, dst):
        """Copies the source. Files that have not changed keep their date, so they are not compiled again."""
        dst.mkdir(parents=True, exist_ok=True)
        want = {f.relative_to(src): f.read_bytes() for f in src.rglob("*") if f.is_file()}
        p = self.p
        lines = ["// Written by fw_build.py for one board: " + p["text"], "#pragma once", f'#define BUILD_BOARD  "{p["board"]}"',
                 f'#define BUILD_WIRING {{"{p["wiring"]}", {", ".join(str(p["pins"][k]) for k in PINS)}}}']
        if "detect" in p:
            lines.append(f"#define BUILD_DETECT {int(p['detect'])}")
        want[Path(KINDS[p["family"]]["code"]).parent / "build_config.h"] = ("\n".join(lines) + "\n").encode()
        for f, data in want.items():
            to = dst / f
            if not to.is_file() or to.read_bytes() != data:
                to.parent.mkdir(parents=True, exist_ok=True)
                to.write_bytes(data)
        for f in list(dst.rglob("*")):
            if f.is_file() and f.relative_to(dst) not in want and "build" not in f.relative_to(dst).parts and not f.name.startswith("sdkconfig"):
                f.unlink()

    def run(self, cmd, cwd, env, count):
        """Runs a compiler. count(line) -> percent or None."""
        log = open(self.work / "build.log", "a")
        log.write("\n$ " + " ".join(cmd) + "\n")
        t = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
        stop = threading.Timer(LONGEST, os.killpg, (t.pid, signal.SIGKILL))
        stop.start()
        try:
            for line in t.stdout:
                log.write(line)
                n = count(line)
                if n is not None:
                    self.percent = max(self.percent, min(99, n))
            if t.wait():
                raise subprocess.CalledProcessError(t.returncode, cmd[0])
        finally:
            stop.cancel()
            log.close()

    def esp32(self, jobs):
        sketch = self.work / "esp32cam_motion"
        self.files(self.folder, sketch)
        data = ROOT / "arduino" / "data"
        env = {**os.environ, "ARDUINO_DIRECTORIES_DATA": str(data), "ARDUINO_DIRECTORIES_USER": str(ROOT / "arduino" / "user"),
               "ARDUINO_DIRECTORIES_DOWNLOADS": str(ROOT / "arduino" / "download"), "ARDUINO_UPDATER_ENABLE_NOTIFICATION": "false",
               "TMPDIR": str(self.work)}
        done = [0]

        def count(line):
            if " -c " in line or line.startswith("Using previously compiled file"):      # one source file
                done[0] += 1
                return 100 * done[0] // KINDS["ESP32"]["steps"]
        self.run([str(ROOT / "bin" / "arduino-cli"), "compile", "-v", "-b", "esp32:esp32:esp32cam:PartitionScheme=min_spiffs", "-j", str(jobs),
                  "--build-path", str(self.work / "build"), "--build-property",
                  f"runtime.tools.ctags.path={data}/packages/builtin/tools/ctags/5.8-arduino11", str(sketch)], self.work, env, count)
        return self.work / "build" / "esp32cam_motion.ino.bin"

    def esp32s3(self, jobs):
        src, p, tools = self.work / "project", self.p, ROOT / "idf-tools" / "tools"
        self.files(self.folder, src)
        half = {16: (0x640000, 0x360000), 8: (0x3E0000, 0x20000), 4: (0x1E0000, 0x20000)}[p["flash"]]
        table = [("nvs", "data,nvs", 0x9000, 0x5000), ("otadata", "data,ota", 0xE000, 0x2000), ("app0", "app,ota_0", 0x10000, half[0]),
                 ("app1", "app,ota_1", 0x10000 + half[0], half[0]), ("spiffs", "data,spiffs", 0x10000 + 2 * half[0], half[1]),
                 ("coredump", "data,coredump", 0x10000 + 2 * half[0] + half[1], 0x10000)]
        more = {"partitions.build.csv": "".join(f"{n},{t},{a:#x},{s:#x}\n" for n, t, a, s in table),
                "sdkconfig.build": f"CONFIG_ESPTOOLPY_FLASHSIZE_{p['flash']}MB=y\nCONFIG_PARTITION_TABLE_CUSTOM_FILENAME=\"partitions.build.csv\"\n"
                                   + ("CONFIG_SPIRAM_MODE_OCT=y\n" if p["octal"] else "CONFIG_SPIRAM_MODE_QUAD=y\n")}
        same = True
        for name, text in more.items():
            f = self.work / name
            same &= f.is_file() and f.read_text() == text
            f.write_text(text)
        shutil.copy(self.work / "partitions.build.csv", src)
        inputs = (self.work / "sdkconfig.build").read_bytes() + (src / "sdkconfig.defaults").read_bytes()
        mark = self.work / "sdkconfig.made-from"                  # ESP-IDF keeps an old sdkconfig even when the defaults changed
        if not mark.is_file() or mark.read_bytes() != inputs:
            (src / "sdkconfig").unlink(missing_ok=True)
        one = lambda pattern: str(next(tools.glob(pattern)))
        env = {**os.environ, "IDF_PATH": str(ROOT / "idf"), "IDF_TOOLS_PATH": str(ROOT / "idf-tools"), "IDF_PYTHON_ENV_PATH": str(ROOT / "idf-python"),
               "ESP_ROM_ELF_DIR": one("esp-rom-elfs/*") + "/", "ESP_IDF_VERSION": "6.0", "IDF_COMPONENT_MANAGER": "0", "IDF_PYTHON_CHECK_CONSTRAINTS": "no",
               "CAMERA_PARTS": str(ROOT / "components"), "CAMERA_DETECT": str(int(p["detect"])), "CMAKE_BUILD_PARALLEL_LEVEL": str(jobs),
               "PATH": ":".join([str(ROOT / "idf-python" / "bin"), one("xtensa-esp-elf/*/xtensa-esp-elf/bin"), one("cmake/*/bin"), one("ninja/*"),
                                 os.environ.get("PATH", "/usr/bin:/bin")])}
        python = str(ROOT / "idf-python" / "bin" / "python")
        idf = [python, str(ROOT / "idf" / "tools" / "idf.py"), "-D", f"SDKCONFIG_DEFAULTS=sdkconfig.defaults;{self.work}/sdkconfig.build"]
        if not (src / "sdkconfig").is_file() or not (src / "build" / "build.ninja").is_file():
            self.run(idf + ["reconfigure"], src, env, lambda line: None)
            mark.write_bytes(inputs)

        def count(line):
            m = re.match(r"\[(\d+)/(\d+)\]", line)
            return 100 * int(m[1]) // int(m[2]) if m else None
        self.run([one("ninja/*") + "/ninja", "-C", "build", "-j", str(jobs), "app"], src, env, count)
        return src / "build" / "s3_ov3660_bench.bin"

    def make(self):
        free = int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) >> 10
        jobs = max(1, min(os.cpu_count() or 1, free // 600))      # the largest files need up to 600 MB each
        make = self.esp32 if self.p["family"] == "ESP32" else self.esp32s3
        fresh = not self.work.exists()
        self.work.mkdir(parents=True, exist_ok=True)
        (self.work / "build.log").write_text("")
        self.tell(text="")
        try:
            return make(jobs), fresh
        except (subprocess.CalledProcessError, OSError):
            if fresh:
                raise
        # What was left of an earlier build may be damaged, for example by a power cut. Once more from the start.
        shutil.rmtree(self.work)
        self.work.mkdir(parents=True)
        self.tell(percent=0)
        return make(1 if jobs == 1 else jobs // 2), True

    def go(self):
        alive = threading.Event()

        def beat():
            while not alive.wait(2):
                self.tell()
        beating = threading.Thread(target=beat, daemon=True)
        self.tell()
        beating.start()
        try:
            out, fresh = self.make()
            data = out.read_bytes()
            if f"ESPCAM-FIRMWARE|{self.key.replace('_', '|', 1)}|END".encode() not in data:
                raise Failed("The build made something else than was asked for")
            tmp = QUEUE / (self.key + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, QUEUE / (self.key + ".bin"))
            took = _read(ROOT / "work" / "times.json")
            took[self.p["family"] if fresh else self.work.name] = round(time.time() - self.begin)
            took.setdefault(self.work.name, 90)
            _write(ROOT / "work" / "times.json", took)
            end = {"state": "done", "text": "", "percent": 100}
        except Failed as e:
            end = {"state": "failed", "text": str(e)}
        except Exception as e:
            print(f"{self.key}: {e!r}, see {self.work}/build.log", flush=True)
            end = {"state": "failed", "text": f"The Pi could not build the firmware. Details are in {self.work}/build.log on the Pi"}
        alive.set()
        beating.join()
        self.tell(**end)
        print(f"{self.key}: {self.state} after {time.time() - self.begin:.0f} s", flush=True)


def main():
    while True:
        r = _read(QUEUE / "request.json")
        (QUEUE / "request.json").unlink(missing_ok=True)
        if not r:
            return
        for f in QUEUE.glob("*.tmp"):
            f.unlink()
        print(f"{r['key']}: building", flush=True)
        Build(r["key"], r["plan"]).go()


if __name__ == "__main__":
    main()
