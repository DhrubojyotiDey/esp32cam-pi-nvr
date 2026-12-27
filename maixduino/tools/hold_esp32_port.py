"""Keep the MaixDuino's ESP32 serial port open so the board starts by itself on PC USB.

When the MaixDuino is plugged into a PC, its FT2232 USB chip holds the ESP32 (Wi-Fi chip) in reset
until some program opens the ESP32's port (COM16 on the owner's PC). Seen on 19 and 20 Dec 2026: the
K210 runs but no frames reach the Pi until the port is opened. This script opens the port with DTR
and RTS released, keeps it open, and reopens it whenever the board is unplugged and plugged back in.

By default it reads and discards what the ESP32 prints. With --log it stores only the status lines
listed in KEEP below; the maixlink firmware prints no Wi-Fi name or password.

Usage:  python hold_esp32_port.py [COM16] [--log FILE]
        --log keeps only the ESP32's status lines (STAT, reset reason, MAIXLINK/WIFI_UP/WIFI_DOWN,
        HUB), with the PC's time, for power-cycle tests. maixlink prints no Wi-Fi name or password.
Stop with Ctrl-C. Close it before flashing the ESP32 or running provision.py, which need the port.
"""
import sys
import time

import serial

ARGS = [a for a in sys.argv[1:]]
LOG = None
if '--log' in ARGS:
    LOG = ARGS[ARGS.index('--log') + 1]
    del ARGS[ARGS.index('--log'):ARGS.index('--log') + 2]
PORT = ARGS[0] if ARGS else 'COM16'
KEEP = ('DIAG', 'STAT', 'rst:', 'MAIXLINK', 'WIFI_UP', 'WIFI_DOWN', 'WIFI_FROM_NVS', 'HUB ', 'Guru', 'Backtrace', 'Brownout')


def main():
    was_open = False
    while True:
        try:
            s = serial.Serial()
            s.port = PORT
            s.baudrate = 115200
            s.timeout = 0.5
            s.dtr = False          # released: high-level EN / IO0, so the ESP32 runs its app
            s.rts = False
            s.open()
            print(time.strftime('%H:%M:%S'), PORT, 'open, ESP32 released', flush=True)
            if LOG:
                with open(LOG, 'a', encoding='utf-8', errors='replace') as f:
                    f.write(time.strftime('%H:%M:%S ') + 'PORT OPEN\n')
            was_open = True
            buf = b''
            while True:
                buf += s.read(4096)    # read continuously so the driver never stalls on a full buffer
                while b'\n' in buf:
                    line, buf = buf.split(b'\n', 1)
                    line = line.decode('ascii', 'replace').strip()   # boot noise is not ASCII
                    if LOG and any(k in line for k in KEEP):
                        with open(LOG, 'a', encoding='utf-8', errors='replace') as f:
                            f.write(time.strftime('%H:%M:%S ') + line[:200] + '\n')
                if len(buf) > 8192:
                    buf = b''
        except KeyboardInterrupt:
            return
        except (serial.SerialException, OSError):
            if was_open:
                print(time.strftime('%H:%M:%S'), PORT, 'gone (board unplugged?), waiting', flush=True)
                if LOG:
                    with open(LOG, 'a', encoding='utf-8', errors='replace') as f:
                        f.write(time.strftime('%H:%M:%S ') + 'PORT GONE\n')
                was_open = False
            time.sleep(2)


if __name__ == '__main__':
    main()
