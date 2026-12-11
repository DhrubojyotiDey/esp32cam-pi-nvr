#!/usr/bin/env python3
"""Find every ESP32-CAM on the LAN and give each its own recorder service automatically.

Run by a systemd timer (as root). For each camera answering http://<ip>/info that has no
/etc/esp32cam-nvr.d/<id>.env yet, it writes one (own storage folder + own live-view port),
and enables esp32cam-nvr@<id>.service. Nothing to configure when a new board is flashed.
"""
import concurrent.futures, ipaddress, json, os, pwd, re, socket, subprocess, sys, urllib.request
from pathlib import Path

CONF_DIR = Path(os.environ.get("CONF_DIR", "/etc/esp32cam-nvr.d"))
BASE_ENV = Path(os.environ.get("BASE_ENV", "/etc/esp32cam-nvr.env"))
STORAGE_ROOT = os.environ.get("STORAGE_ROOT", "/storage/cam")
RUN_USER = os.environ.get("RUN_USER", "pi")
FIRST_PORT = int(os.environ.get("FIRST_PORT", "8082"))
INFO_PORT = int(os.environ.get("INFO_PORT", "80"))
DRY = os.environ.get("DRY_RUN") == "1"
SKIP_KEYS = ("CAM_URL", "STORAGE_DIR", "STREAM_PORT", "CAM_ID")


def local_net():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1)); ip = s.getsockname()[0]
    finally:
        s.close()
    return ipaddress.ip_network(ip + "/24", strict=False)


def probe(ip):
    try:
        with urllib.request.urlopen(f"http://{ip}:{INFO_PORT}/info", timeout=1.0) as r:
            d = json.loads(r.read(400).decode(errors="replace"))
        if d.get("type") == "esp32cam" and re.fullmatch(r"[a-z0-9-]{3,40}", d.get("id", "")):
            return d
    except Exception:
        pass
    return None


def main():
    hosts = os.environ.get("SCAN_HOSTS")
    hosts = hosts.split(",") if hosts else [str(h) for h in local_net().hosts()]
    with concurrent.futures.ThreadPoolExecutor(48) as ex:
        found = [d for d in ex.map(probe, hosts) if d]
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    used = set()
    for f in CONF_DIR.glob("*.env"):
        m = re.search(r"^STREAM_PORT=(\d+)", f.read_text(), re.M)
        if m: used.add(int(m.group(1)))
    base = ""
    if BASE_ENV.exists():
        base = "".join(l for l in BASE_ENV.read_text().splitlines(True) if not l.split("=")[0].strip() in SKIP_KEYS)
    for d in found:
        cid = d["id"]; conf = CONF_DIR / f"{cid}.env"
        if conf.exists():
            continue
        port = next(p for p in range(FIRST_PORT, FIRST_PORT + 200) if p not in used); used.add(port)
        storage = f"{STORAGE_ROOT}/{cid}"
        text = (f"# auto-created for camera {cid}\nCAM_ID={cid}\nCAM_URL=http://{cid}.local:81/stream\n"
                f"STORAGE_DIR={storage}\nSTREAM_PORT={port}\n" + base)
        print(f"new camera {cid} at {d.get('ip')}: live view port {port}, storage {storage}")
        if DRY:
            continue
        conf.write_text(text); os.chmod(conf, 0o644)
        os.makedirs(storage, exist_ok=True)
        u = pwd.getpwnam(RUN_USER); os.chown(storage, u.pw_uid, u.pw_gid)
        if not os.environ.get("NO_SYSTEMD"):
            subprocess.run(["systemctl", "enable", "--now", f"esp32cam-nvr@{cid}.service"], check=False)
    if not found:
        print("no cameras answered")


if __name__ == "__main__":
    sys.exit(main())
