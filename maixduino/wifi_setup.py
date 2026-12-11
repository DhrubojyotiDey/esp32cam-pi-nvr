# wifi_setup.py -- Wi-Fi provisioning for the MaixDuino (MaixPy v0.6.x, ESP32 SPI firmware 1.4.0)
#
# Same idea as the ESP32-CAM setup portal, adapted to what this board can do:
#   * scans the Wi-Fi radio and shows the networks on the LCD
#   * shows the connection status / IP on the LCD BEFORE connecting (0.0.0.0 = not connected yet)
#   * you pick a network and type its password in a serial terminal (your own PC; nothing is
#     hard-coded and nobody else ever sees it)
#   * connects, shows the real IP, saves the choice to /flash/wifi.cfg, and returns
#   * next boot it reconnects by itself; hold nothing, press nothing
#
# Why not a phone captive portal? The ESP32 on this board runs the SPI "network" firmware, which can
# join networks but cannot create its own access point. (Reflashing that ESP32 would change that.)
import time, lcd, image, ujson
from network_esp32 import wifi

CFG = "/flash/wifi.cfg"
W, H = 320, 240


def _screen(lines, title="Wi-Fi setup"):
    img = image.Image()
    img.draw_rectangle(0, 0, W, 22, color=(0, 90, 160), fill=True)
    img.draw_string(6, 4, title, color=(255, 255, 255), scale=2)
    y = 30
    for t in lines:
        col = (255, 255, 255)
        if isinstance(t, tuple):
            t, col = t
        img.draw_string(6, y, t, color=col, scale=1.5)
        y += 18
    lcd.display(img)


def _ip():
    try:
        return wifi.ifconfig()[0]
    except Exception:
        return "0.0.0.0"


def _load():
    try:
        with open(CFG) as f:
            return ujson.loads(f.read())
    except Exception:
        return None


def _save(ssid, pw):
    with open(CFG, "w") as f:
        f.write(ujson.dumps({"ssid": ssid, "pw": pw}))


def _connect(ssid, pw, tries=2):
    for i in range(tries):
        _screen(["Connecting to:", ssid, "", "IP now: " + _ip() + "  (not connected yet)", "try %d of %d" % (i + 1, tries)])
        try:
            wifi.connect(ssid, pw)
        except Exception as e:
            print("connect error:", e)
        t0 = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), t0) < 20000:
            if wifi.isconnected() and _ip() != "0.0.0.0":
                return True
            time.sleep_ms(500)
    return False


def _scan():
    try:
        nets = wifi.nic.scan()
    except Exception as e:
        print("scan failed:", e)
        return []
    best = {}
    for n in nets:
        name = n[0].decode() if isinstance(n[0], bytes) else n[0]
        if name and (name not in best or n[2] > best[name][2]):
            best[name] = (name, n[1], n[2])
    return sorted(best.values(), key=lambda x: -x[2])


def run(force_setup=False):
    """Returns the IP address once connected (blocks until it is)."""
    lcd.init(freq=15000000)
    _screen(["Starting Wi-Fi chip..."])
    wifi.reset()

    cfg = None if force_setup else _load()
    if cfg and _connect(cfg["ssid"], cfg["pw"]):
        ip = _ip()
        _screen([("Connected", (0, 255, 0)), cfg["ssid"], "", "IP: " + ip])
        print("connected:", ip)
        return ip
    if cfg:
        print("saved network '%s' did not connect, starting setup" % cfg["ssid"])

    while True:
        nets = _scan()[:9]
        lines = ["IP now: " + _ip() + " (not connected)", "Pick a network in the serial terminal:"]
        for i, n in enumerate(nets):
            lines.append("%d) %s  (%d dBm)" % (i + 1, n[0][:22], n[2]))
        if not nets:
            lines.append("no networks found, rescanning...")
        _screen(lines)
        print("\nNetworks found:")
        for i, n in enumerate(nets):
            print("  %d) %s  (%d dBm)" % (i + 1, n[0], n[2]))
        if not nets:
            time.sleep(3)
            continue
        try:
            sel = input("Number (r = rescan): ").strip()
        except Exception:
            time.sleep(1)
            continue
        if sel.lower() == "r" or not sel.isdigit() or not (1 <= int(sel) <= len(nets)):
            continue
        ssid = nets[int(sel) - 1][0]
        pw = input("Password for '%s' (empty = open network): " % ssid)
        if _connect(ssid, pw):
            _save(ssid, pw)
            ip = _ip()
            _screen([("Connected", (0, 255, 0)), ssid, "", "IP: " + ip, "", "saved for next boot"])
            print("connected, IP", ip, "(saved)")
            return ip
        _screen([("Could not connect", (255, 80, 80)), ssid, "", "wrong password or weak signal", "starting over..."])
        print("could not connect, try again")
        time.sleep(3)


def forget():
    import os
    try:
        os.remove(CFG)
        print("saved Wi-Fi forgotten")
    except Exception:
        print("nothing saved")


if __name__ == "__main__":
    run()
