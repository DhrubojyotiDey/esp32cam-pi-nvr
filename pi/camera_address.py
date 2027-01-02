"""Where each camera was found last. Shared by the recorders and the web app through small files, so that one search of the
network serves all of them and a restart does not forget the result."""
import ipaddress
import os
import time
from pathlib import Path

DIR = Path(os.environ.get("ADDRESS_DIR", "/var/lib/esp32cam-nvr/address"))
LONGEST = 300                                      # seconds between searches for a camera that stays away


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
        last, vain = _mark(cid)
        if vain:                                   # it is back: search soon again if it moves
            f = DIR / f"{cid}.searched"
            f.write_text("0")
            os.utime(f, (last, last))
    except (OSError, ValueError):
        pass


def _mark(cid):
    """(time of the last search, searches in a row that did not find the camera)."""
    try:
        f = DIR / f"{cid}.searched"
        return f.stat().st_mtime, int(f.read_text() or 0)
    except (OSError, ValueError):
        return 0.0, 0


def search_now(cid):
    """Somebody asks for this camera: the next search needn't wait."""
    try:
        f = DIR / f"{cid}.searched"
        if f.exists():
            f.write_text("0")
            os.utime(f, (0, 0))
    except OSError:
        pass


def may_search(cid, every):
    """True when it is time to search the network for this camera; the caller searches then. After three searches in vain
    the pause doubles each time, up to 5 minutes, because the camera is probably switched off."""
    last, vain = _mark(cid)
    if 0 <= time.time() - last < min(max(every, LONGEST), every * 2 ** min(20, max(0, vain - 2))):
        return False
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        (DIR / f"{cid}.searched").write_text(str(vain + 1))
    except OSError:
        pass
    return True
