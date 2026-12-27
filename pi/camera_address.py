"""Where each camera was found last. Shared by the recorders and the web app through small files, so that one search of the
network serves all of them and a restart does not forget the result."""
import ipaddress
import os
import time
from pathlib import Path

DIR = Path(os.environ.get("ADDRESS_DIR", "/var/lib/esp32cam-nvr/address"))


def get(cid):
    """The address a search or an answer gave last, or None. It may be out of date: ask who is there before relying on it."""
    try:
        return str(ipaddress.IPv4Address((DIR / cid).read_text().strip()))
    except (OSError, ValueError):
        return None


def put(cid, ip):
    """Remembers an address. Names are left out: the next search would not be spared by them."""
    try:
        ip = str(ipaddress.IPv4Address(ip))
        if get(cid) != ip:
            DIR.mkdir(parents=True, exist_ok=True)
            tmp = DIR / f"{cid}.{os.getpid()}.tmp"
            tmp.write_text(ip + "\n")
            os.replace(tmp, DIR / cid)
    except (OSError, ValueError):
        pass


def may_search(cid, every):
    """True when nobody has searched the network for this camera in the last `every` seconds; the caller searches then."""
    mark = DIR / f"{cid}.searched"
    try:
        if 0 <= time.time() - mark.stat().st_mtime < every:
            return False
    except OSError:
        pass
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        mark.touch()
    except OSError:
        pass
    return True
