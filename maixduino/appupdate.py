# appupdate.py -- takes a new camera program from the MaixDuino's ESP32 and falls back to the old one if it fails.
#
# NEVER SENT OVER THE AIR. This file and boot.py change only by USB: they are what brings the board back when a
# new camera program does not work. MaixPy v0.6.3: no f-strings.
#
# The camera program (maixcam.py, maixlink.py) travels inside the ESP32's maixlink firmware, so one wireless
# update of the ESP32 from the Pi updates both chips (esp32-maixlink/src/k210app.h has the wire format):
#   ESP32 -> K210  UART0 of the ESP32 into this chip's IO6: "APPOFFER <id> <size>" lines, data blocks, and the
#                  ESP32's "STAT ..." lines, which tell whether pictures reach the Pi
#   K210 -> ESP32  SPI chunks: APPGET (which block) and APPINFO (which program runs here, and its state)
#
# Safety:
#   * Download into /flash/app.dl, check the id (SHA-256) and every file, unpack to <name>.new, only then swap.
#     The old files are kept as <name>.bak. A power cut during the swap is finished at the next start.
#   * A new program starts on trial. It is kept once the ESP32 reports pictures reaching the Pi for a minute.
#     If the board restarts before that (crash, watchdog, power, or 10 minutes without proof) on two starts,
#     the .bak files come back, and that program is not taken again.
#   * /flash/app_manual (any content) switches off taking programs from the ESP32, for work by USB.
import os, time, ujson, ustruct, gc

STATE = '/flash/app_state.json'
DL = '/flash/app.dl'
MANUAL = '/flash/app_manual'
TRIAL_S = 600          # a new program must prove itself within this time (longer than the ESP32's 5 minutes,
                       # because a slow Wi-Fi chip start must not count as a bad program)
MAX_STARTS = 2         # starts on trial before going back
TICK_MS = 5000          # trial timer tick
CONFIRM_S = 60         # pictures must reach the Pi for this long
CONFIRM_FRAMES = 30
UART_PIN = 6           # board_info.WIFI_TX: ESP32 UART0 TX
BLOCK = 1024
F_POLL, F_APPGET, F_APPINFO = 4, 0x10, 0x20
STATES = {'unknown': 0, 'ok': 1, 'trial': 2, 'rolled_back': 3}

_st = None
_uart = None
_buf = b''
_t0 = time.ticks_ms()
_rec0 = None
_last_info = None
_timer = None
_offer = None


_log_fails = 0


def log(*a):
    global _log_fails
    print('APP', *a)
    if _log_fails >= 2:          # a damaged log file: on this SPIFFS each failed open keeps a file handle,
        return                   # and they run out (OSError 24, seen 2026-12-27), so stop trying until restart
    try:
        f = open('/flash/bootlog.txt', 'a')
        try:
            f.write('app ' + ' '.join(str(x) for x in a) + '\n')
        finally:
            f.close()
        _log_fails = 0
    except Exception:
        _log_fails += 1


# ---- state -----------------------------------------------------------------------------------------------
def _load():
    s = {}
    for p in (STATE, STATE + '.tmp'):           # .tmp: the power went between _save's remove and rename
        try:
            f = open(p)
            s = ujson.loads(f.read())
            f.close()
            break
        except Exception:
            s = {}
    for k, v in (('id', ''), ('prev', ''), ('files', []), ('last', 'unknown'), ('starts', 0), ('rejected', [])):
        if k not in s:
            s[k] = v
    return s


def _save(s):
    f = open(STATE + '.tmp', 'w')
    f.write(ujson.dumps(s))
    f.close()
    try:
        os.remove(STATE)
    except OSError:
        pass
    os.rename(STATE + '.tmp', STATE)


def _exists(p):
    try:
        os.stat(p)
        return True
    except OSError:
        return False


def _rm(p):
    try:
        os.remove(p)
    except OSError:
        pass


def _p(name):
    return '/flash/' + name


# ---- checks ----------------------------------------------------------------------------------------------
try:
    import ubinascii
    _crc32 = ubinascii.crc32
except Exception:
    _crc32 = None
_TAB = None


def crc32(data):
    """zlib CRC-32. In C when this MaixPy build has it."""
    global _TAB
    if _crc32:
        return _crc32(data) & 0xFFFFFFFF
    if _TAB is None:
        _TAB = []
        for i in range(256):
            c = i
            for _ in range(8):
                c = (c >> 1) ^ 0xEDB88320 if c & 1 else c >> 1
            _TAB.append(c)
    c = 0xFFFFFFFF
    t = _TAB
    for b in data:
        c = t[(c ^ b) & 0xFF] ^ (c >> 8)
    return c ^ 0xFFFFFFFF


def _sha():
    try:
        import uhashlib
        return uhashlib.sha256()
    except ImportError:
        import hashlib
        return hashlib.sha256()


def _hex(b):
    return ''.join('%02x' % x for x in b)


# ---- the swap --------------------------------------------------------------------------------------------
def _finish_swap(files):
    """Puts every <name>.new in place, keeping the old file as <name>.bak. Can run twice safely."""
    for n in files:
        p = _p(n)
        if _exists(p + '.new'):
            if _exists(p):
                _rm(p + '.bak')
                os.rename(p, p + '.bak')
            os.rename(p + '.new', p)


def _roll_back(s):
    for n in s['files']:
        p = _p(n)
        if _exists(p + '.bak'):
            _rm(p)
            os.rename(p + '.bak', p)
    log('rolled back from', s['id'][:8], 'to', (s['prev'] or 'unknown')[:8])
    s['rejected'] = ([s['id']] + [x for x in s['rejected'] if x != s['id']])[:5]
    s['id'], s['last'], s['starts'] = s['prev'], 'rolled_back', 0
    _save(s)


_ticks = 0


def _trial_tick(t):
    global _ticks
    _ticks += 1
    if _ticks * TICK_MS >= TRIAL_S * 1000:
        _trial_over(t)


def _trial_over(t):
    """No proof that pictures reach the Pi within TRIAL_S: the next start brings the old program back."""
    log('trial time over, restarting to bring the old program back')
    try:
        if _st and _st['last'] == 'trial':
            _st['starts'] = MAX_STARTS
            _save(_st)
    except Exception:
        pass
    import machine
    machine.reset()


def boot():
    """Called by boot.py before the camera program starts."""
    global _st, _timer, _last_info, _rec0, _offer, _buf, _t0, _ticks
    _last_info = _rec0 = _offer = None
    _ticks = 0
    _buf, _t0 = b'', time.ticks_ms()
    s = _load()
    if s['last'] == 'installing':                # the power went while swapping
        _finish_swap(s['files'])
        s['last'], s['starts'] = 'trial', 0
    if s['last'] == 'trial':
        s['starts'] += 1
        if s['starts'] > MAX_STARTS:
            _roll_back(s)
        else:
            _save(s)
            log('camera program', s['id'][:8], 'on trial, start', s['starts'])
            try:                                 # also when the new program never calls poll()
                from machine import Timer
                # MaixPy rejects one 600 s period ("Invalid period or div", seen 2026-12-27): tick every 5 s
                _timer = Timer(Timer.TIMER2, Timer.CHANNEL3, mode=Timer.MODE_PERIODIC, period=TICK_MS,
                               unit=Timer.UNIT_MS, callback=_trial_tick, start=True)
            except Exception as e:
                log('no trial timer', e)
    if s['last'] != 'installing':
        _rm(DL)
        for n in s['files']:
            _rm(_p(n) + '.new')
    _st = s


def _confirm():
    global _timer
    s = _st
    if s['last'] != 'trial':
        return
    s['last'], s['starts'] = 'ok', 0
    _save(s)
    if _timer:
        try:
            _timer.stop()
            _timer.deinit()
        except Exception:
            pass
        _timer = None
    log('camera program', s['id'][:8], 'works, keeping it')


# ---- talking to the ESP32 --------------------------------------------------------------------------------
def _open_uart():
    global _uart
    if _uart is None:
        from machine import UART
        from fpioa_manager import fm
        fm.register(UART_PIN, fm.fpioa.UART2_RX, force=True)    # listen only: the USB chip drives the other line
        _uart = UART(UART.UART2, 115200, 8, None, 1, timeout=50, read_buf_len=4096)
    return _uart


def _chunk(link, flags, payload, check):
    """One SPI transaction to the ESP32, like maixlink.Link but independent of that file's version."""
    t = time.ticks_ms()
    while link.rdy.value() == 0:
        if time.ticks_diff(time.ticks_ms(), t) > 200:
            return False
    n = len(payload)
    h = bytearray(b'MLK1') + ustruct.pack('<HBBHHI', 0, flags | F_POLL, 0, n, 0, check & 0xFFFFFFFF)
    if n:
        h += payload
    while len(h) & 3:
        h.append(0)
    link.cs.value(0)
    link.spi.write(h)
    link.cs.value(1)
    time.sleep_us(30)
    return True


def _tell(link):
    global _last_info
    s = _st
    i = bytes(16)
    try:
        if s['id']:
            i = bytes(int(s['id'][k:k + 2], 16) for k in range(0, 32, 2))
    except Exception:
        pass
    p = b'MXI1' + i + bytes((STATES.get(s['last'], 0), 0, 0, 0))
    if _chunk(link, F_APPINFO, p, crc32(p)):
        _last_info = time.ticks_ms()


def _lines():
    """Text lines from the ESP32 that are complete now."""
    global _buf
    u = _uart
    n = u.any()
    if n:
        d = u.read(n)
        if d:
            _buf = _buf + d                       # bytes, not bytearray: MaixPy's bytearray has no find()
    out = []
    while True:
        i = _buf.find(b'\n')
        if i < 0:
            break
        out.append(bytes(_buf[:i]))
        _buf = _buf[i + 1:]
    if len(_buf) > 2048:                         # binary or garbage without line ends
        _buf = b''
    return out


def _block(off, ms):
    """Waits for the data block at `off`. Returns its bytes, or None."""
    global _buf
    u = _uart
    t = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t) < ms:
        n = u.any()
        if n:
            d = u.read(n)
            if d:
                _buf = _buf + d
        i = _buf.find(b'\xa5MXB')
        if i < 0:
            if len(_buf) > 4:
                _buf = _buf[-3:]
            time.sleep_ms(5)
            continue
        if i:
            _buf = _buf[i:]
        if len(_buf) < 14:
            time.sleep_ms(5)
            continue
        o, ln, c = ustruct.unpack_from('<IHI', _buf, 4)
        if ln > BLOCK or o != off:
            _buf = _buf[4:]
            continue
        if len(_buf) < 14 + ln:
            time.sleep_ms(5)
            continue
        d = bytes(_buf[14:14 + ln])
        _buf = _buf[14 + ln:]
        if crc32(d) == c:
            return d
    return None


def _download(link, oid, size, feed):
    f = open(DL, 'wb')
    h = _sha()
    off, misses = 0, 0
    try:
        while off < size:
            if feed:
                feed()
            if not _chunk(link, F_APPGET, b'', off):
                misses += 1
            else:
                d = _block(off, 800)
                if d:
                    f.write(d)
                    h.update(d)
                    off += len(d)
                    misses = 0
                    if off % 16384 < len(d):
                        log('downloaded', off, 'of', size)
                    continue
                misses += 1
            if misses > 15:
                raise OSError('no answer from the ESP32 at %d of %d bytes' % (off, size))
    finally:
        f.close()
    if _hex(h.digest()[:16]) != oid:
        raise OSError('the download is damaged')


def _unpack(feed):
    """Writes every file of app.dl to <name>.new and checks it. Returns the names."""
    f = open(DL, 'rb')
    try:
        if f.read(4) != b'MXA1':
            raise OSError('not a camera program')
        cnt = ustruct.unpack('<H', f.read(2))[0]
        heads = []
        for _ in range(cnt):
            nl = f.read(1)[0]
            name = f.read(nl).decode()
            size = ustruct.unpack('<I', f.read(4))[0]
            heads.append((name, size, f.read(32)))
        for name, size, want in heads:
            if '/' in name or name in ('boot.py', 'appupdate.py') or name.endswith('.cfg'):
                raise OSError('refusing to write ' + name)
            out = open(_p(name) + '.new', 'wb')
            h = _sha()
            left = size
            while left:
                d = f.read(BLOCK if left > BLOCK else left)
                if not d:
                    break
                out.write(d)
                h.update(d)
                left -= len(d)
                if feed:                     # SPIFFS writes can stall for seconds; the watchdog is 8 s
                    feed()
            out.close()
            if feed:
                feed()
            if left or h.digest() != want:
                raise OSError(name + ' is damaged')
        return [n for n, _, _ in heads]
    finally:
        f.close()


def take(link, oid, size, feed=None):
    """Downloads, checks and installs the offered program, then restarts. Returns only if it failed."""
    s = _st
    log('taking camera program', oid[:8], size, 'bytes')
    _open_uart()
    try:
        _download(link, oid, size, feed)
        names = _unpack(feed)
    except Exception as e:
        log('could not take it:', e)
        _rm(DL)
        return
    if feed:
        feed()
    s['prev'], s['id'], s['files'], s['last'] = s['id'], oid, names, 'installing'
    _save(s)
    _finish_swap(names)
    s['last'], s['starts'] = 'trial', 0
    _save(s)
    _rm(DL)
    log('installed, restarting')
    import machine
    time.sleep_ms(200)
    machine.reset()


def poll(link, feed=None):
    """Call often from the camera loop (cheap when nothing arrived). Tells the ESP32 what runs here, ends the
    trial once pictures reach the Pi, and takes a new program when the ESP32 offers one."""
    global _rec0, _offer
    if _st is None or link is None or getattr(link, 'spi', None) is None:
        return
    _open_uart()
    if _last_info is None or time.ticks_diff(time.ticks_ms(), _last_info) > 30000:
        _tell(link)
    for ln in _lines():
        if ln.startswith(b'STAT ') and _st['last'] == 'trial':
            try:
                w = ln.split()
                rec = int(w[w.index(b'rec') + 1])
                up = int(w[w.index(b'link') + 1])
            except Exception:
                continue
            if not up:
                continue
            if _rec0 is None:
                _rec0 = rec
            elif rec - _rec0 >= CONFIRM_FRAMES and time.ticks_diff(time.ticks_ms(), _t0) >= CONFIRM_S * 1000:
                _confirm()
                _tell(link)
        elif ln.startswith(b'APPOFFER '):
            try:
                w = ln.split()
                _offer = (w[1].decode(), int(w[2]))
            except Exception:
                _offer = None
    if _offer:
        oid, size = _offer
        _offer = None
        s = _st
        if oid == s['id'] or oid in s['rejected'] or s['last'] == 'trial' or _exists(MANUAL) or size > 400000:
            return
        gc.collect()
        take(link, oid, size, feed)


def state():
    return dict(_st) if _st else {}
