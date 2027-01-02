#!/usr/bin/env python3
"""Finds ESP32 cameras in the home network. A new one asks for permission on the page and gets its recorder once it is allowed;
the address of a known one is noted, so that its recorder follows when the router has given it another.

Runs every 2 minutes (esp32cam-discover.timer), and at once when a camera was allowed on the page (esp32cam-discover.path)."""
import concurrent.futures
import ipaddress
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

import camera_address

CONF_DIR = Path(os.environ.get("CONF_DIR", "/etc/esp32cam-nvr.d"))
BASE_ENV = Path(os.environ.get("BASE_ENV", "/etc/esp32cam-nvr.env"))
STORAGE_ROOT = os.environ.get("STORAGE_ROOT", "/storage/cam")
RUN_USER = os.environ.get("RUN_USER", "pi")
FIRST_PORT = int(os.environ.get("FIRST_PORT", "8082"))
INFO_PORT = int(os.environ.get("INFO_PORT", "80"))
HUB = os.environ.get("HUB_URL", "http://127.0.0.1:8080")
NOW = Path(os.environ.get("DISCOVER_NOW", "/var/lib/esp32cam-nvr/discover-now"))     # the page asks for a search with this file
ARP = Path(os.environ.get("ARP_FILE", "/proc/net/arp"))
DRY = os.environ.get("DRY_RUN") == "1"
SKIP_KEYS = ("CAM_URL", "STORAGE_DIR", "STREAM_PORT", "CAM_ID", "PUSH_MODE")


def local_net():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    finally:
        s.close()
    return ipaddress.ip_network(ip + "/24", strict=False)


def probe(ip, timeout=1):
    """The camera's /info with "ip", False if something else answers there, None if nothing does."""
    try:
        with urllib.request.urlopen("http://%s:%d/info" % (ip, INFO_PORT), timeout=timeout) as r:
            d = json.loads(r.read(1000).decode(errors="replace"))
        if d.get("type") == "esp32cam" and re.fullmatch(r"[a-z0-9-]{3,40}", d.get("id", "")):
            return {**d, "ip": ip}
        return False
    except (OSError, ValueError, AttributeError, TypeError) as e:
        return None if isinstance(e, OSError) and not hasattr(e, "code") else False


def in_network():
    """Addresses that belong to a device which is switched on: after the first round the Pi knows their hardware address."""
    try:
        rows = [x.split() for x in ARP.read_text().splitlines()[1:]]
        return {x[0] for x in rows if len(x) > 3 and int(x[2], 16) & 2}
    except (OSError, ValueError):
        return set()


def search(hosts):
    """Every address gets one second. A camera with a weak signal needs longer, so a device that is there but didn't answer gets a second, longer try."""
    with concurrent.futures.ThreadPoolExecutor(48) as pool:
        first = dict(zip(hosts, pool.map(probe, hosts)))
        there = in_network()
        slow = [h for h in hosts if first[h] is None and h in there]
        second = pool.map(lambda h: probe(h, 5), slow)
        found = [d for d in first.values() if d] + [d for d in second if d]
    return list({d["id"]: d for d in found}.values())


def post_json(url, obj, method="POST"):
    req = urllib.request.Request(url, data=json.dumps(obj).encode(), headers={"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read(4096).decode())


def request_status(camera, ip):
    """Reports the camera to the hub. Returns pending, approved, trusted or rejected."""
    try:
        return post_json(HUB + "/api/v1/pair-requests", {"camera": camera, "ip": ip, "type": "esp32cam"}).get("status", "pending")
    except Exception as e:
        print("hub approval check unavailable for %s: %s" % (camera, e))
        return "pending"


def note_address(cid, ip):
    """This runs as root, the recorders and the page don't: the file stays theirs."""
    if camera_address.get(cid) == ip or not camera_address.DIR.is_dir():
        return
    print("%s is at %s now" % (cid, ip))
    camera_address.put(cid, ip)
    owner = camera_address.DIR.stat()
    for f in camera_address.DIR.glob(cid + "*"):
        if f.name in (cid, cid + ".searched"):
            os.chown(f, owner.st_uid, owner.st_gid)


def free_port(used):
    """Not one of another recorder, and nothing else listens there (a container, for example)."""
    for p in range(FIRST_PORT, FIRST_PORT + 200):
        if p in used:
            continue
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("0.0.0.0", p))
                return p
            except OSError:
                continue
    raise SystemExit("no free port for another camera")


def main():
    NOW.unlink(missing_ok=True)            # first, so that a request that comes in during the search starts another one
    hosts = os.environ.get("SCAN_HOSTS")
    hosts = hosts.split(",") if hosts else [str(h) for h in local_net().hosts()]
    found = search(hosts)
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    used = set()
    for f in CONF_DIR.glob("*.env"):
        m = re.search(r"^STREAM_PORT=(\d+)", f.read_text(errors="ignore"), re.M)
        if m:
            used.add(int(m.group(1)))
    base = "".join(line for line in BASE_ENV.read_text().splitlines(True) if line.split("=")[0].strip() not in SKIP_KEYS) if BASE_ENV.exists() else ""
    created = 0
    for d in found:
        cid = d["id"]
        conf = CONF_DIR / (cid + ".env")
        if conf.exists():
            if not DRY:
                note_address(cid, d["ip"])
            continue
        state = "pending" if DRY else request_status(cid, d["ip"])
        # A previously trusted ID may be provisioned again if its worker config is absent.
        if state not in ("approved", "trusted"):
            print("%s at %s requires approval (status=%s)" % (cid, d["ip"], state))
            continue
        port = free_port(used)
        used.add(port)
        storage = "%s/%s" % (STORAGE_ROOT, cid)
        text = "# approved camera %s\nCAM_ID=%s\nCAM_URL=http://%s:81/stream\nSTORAGE_DIR=%s\nSTREAM_PORT=%d\n%s" % (cid, cid, d["ip"], storage, port, base)
        print("approved camera %s at %s; private worker port %d" % (cid, d["ip"], port))
        if DRY:
            continue
        os.makedirs(storage, exist_ok=True)
        u = pwd.getpwnam(RUN_USER)
        os.chown(storage, u.pw_uid, u.pw_gid)
        tmp = conf.with_suffix(".tmp")
        tmp.write_text(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, conf)              # complete or not at all: a camera counts as set up once this file is there
        note_address(cid, d["ip"])
        if not os.environ.get("NO_SYSTEMD"):
            subprocess.run(["systemctl", "enable", "--now", "esp32cam-nvr@%s.service" % cid], check=False)
        created += 1
    print("discovered %d ESP32-CAM(s); provisioned %d after approval" % (len(found), created) if found else "no cameras answered")


if __name__ == "__main__":
    sys.exit(main())
