"""Type the Wi-Fi name and password into the MaixDuino ESP32 link-test firmware.

Run on the PC the MaixDuino is plugged into:  python provision.py [COM16]
The password is typed without echo, sent once over USB to the ESP32, stored in
its NVS and never printed anywhere. The stock firmware restore erases it again.
"""
import getpass, sys, time
import serial

port = sys.argv[1] if len(sys.argv) > 1 else 'COM16'
ssid = input('Wi-Fi name (SSID): ').strip()
pw = getpass.getpass('Wi-Fi password (not shown): ')
s = serial.Serial(); s.port = port; s.baudrate = 115200; s.timeout = 0.2
s.dtr = False; s.rts = False; s.open()
print('waiting for the ESP32 to ask (up to 30 s)...')
buf = b''; end = time.time() + 30; sent = False
while time.time() < end:
    buf += s.read(512)
    if not sent and b'NEED_WIFI' in buf:
        s.write(('WIFI %s\t%s\n' % (ssid, pw)).encode()); sent = True; buf = b''
    if b'WIFI_SAVED' in buf:
        print('Saved on the ESP32. It is now joining Wi-Fi.'); break
else:
    print('No answer from the ESP32. Is the link-test firmware running on', port, '?')
pw = None
s.close()
