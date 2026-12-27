"""Configure the MaixDuino ESP32 running maixlink firmware over its USB serial port.

  python provision.py [COM16]                       ask for Wi-Fi name + password
  python provision.py COM16 --hub 192.168.0.196 8080 maixduino-gc0328
  python provision.py COM16 --hub default           back to the built-in hub
  python provision.py COM16 --hub-only --hub ...    change the hub, keep Wi-Fi
  python provision.py COM16 --show                  print the hub setting

The password is typed without echo, sent once to the ESP32, stored in its NVS
and never printed. maixlink accepts these lines at any time (not only after it
prints NEED_WIFI), so a board that already has Wi-Fi can be reconfigured.
"""
import getpass, sys, time
import serial

args = sys.argv[1:]
port = args.pop(0) if args and not args[0].startswith('--') else 'COM16'
hub = None; hub_only = False; show = False
while args:
    a = args.pop(0)
    if a == '--hub':
        if args and args[0] == 'default':
            args.pop(0); hub = 'HUB DEFAULT'
        elif len(args) >= 3:
            hub = 'HUB %s %s %s' % (args.pop(0), args.pop(0), args.pop(0))
        else:
            sys.exit('usage: --hub <ipv4> <port> <camid>  |  --hub default')
    elif a == '--hub-only':
        hub_only = True
    elif a == '--show':
        show = True; hub_only = True
    else:
        sys.exit('unknown argument %r' % a)

lines = []
if not hub_only:
    ssid = input('Wi-Fi name (SSID): ').strip()
    pw = getpass.getpass('Wi-Fi password (not shown): ')
    lines.append(('WIFI %s\t%s' % (ssid, pw), b'WIFI_SAVED', b'WIFI_BAD', 'Wi-Fi saved; the ESP32 is joining.'))
    pw = None
if hub:
    lines.append((hub, b'HUB_SAVED', b'HUB_BAD', None))
if show:
    lines.append(('HUB?', b'HUB ', None, None))
if not lines:
    sys.exit('nothing to do')

s = serial.Serial(); s.port = port; s.baudrate = 115200; s.timeout = 0.2
s.dtr = False; s.rts = False; s.open()   # DTR/RTS low: do not reset the ESP32
print('talking to the ESP32 on', port, '...')
buf = b''; end = time.time() + 3
while time.time() < end and b'NEED_WIFI' not in buf and b'STAT ' not in buf:
    buf += s.read(512)
ok = True
# A stray byte can arrive when the port opens and spoil the first line, so send a
# blank line first, and resend each line up to 3 times until the ESP32 confirms.
s.write(b'\n'); time.sleep(0.3); s.read(4096)
for text, good, bad, msg in lines:
  for attempt in range(3):
    s.write((text + '\n').encode()); buf = b''
    end = time.time() + 4
    while time.time() < end:
        buf += s.read(512)
        if good in buf:
            if msg:
                print(msg)
            else:  # echo only the hub line (never anything from the Wi-Fi line)
                i = buf.index(good)
                print(buf[i:buf.find(b'\n', i)].decode(errors='replace').strip())
            break
        if bad and bad in buf:
            print('ESP32 rejected the', text.split(' ')[0], 'line'); ok = False; break
    else:
        continue      # no answer: resend
    break
  else:
    print('No answer from the ESP32. Is maixlink running on', port, '?'); ok = False
lines = None
s.close()
sys.exit(0 if ok else 1)
