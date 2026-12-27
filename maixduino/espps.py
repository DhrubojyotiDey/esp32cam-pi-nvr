# espps.py -- switch the Maixduino's ESP32 Wi-Fi power save OFF (WIFI_PS_NONE).
#
# Why: with the stock default (modem sleep) the ESP32 only wakes at AP beacons, so acknowledgements and
# uplink traffic are throttled (measured: ~22 KB/s, pings averaging 70 ms with a 1.3 ms minimum).
# The ESP32 firmware (sipeed/Maixduino_esp32_fimware, a NINA-style SPI firmware) already implements
# command 0x17 SET_POWER_MODE (param 0 -> WiFi.noLowPowerMode() -> esp_wifi_set_ps(WIFI_PS_NONE)), but MaixPy's
# built-in network.ESP32_SPI class does not expose it. So the command is sent here by bit-banging the same SPI
# bus (cs=IO25/GPIOHS10, rdy=IO9/GPIOHS12, mosi=IO28, miso=IO26, sclk=IO27) while the driver is idle, then the
# pins are handed back to the hardware SPI1 peripheral. Call once after wifi connects, and again after any
# wifi.reset(). Returns the ESP32's reply parameter list, or None on timeout.
import time
from Maix import GPIO
from fpioa_manager import fm


def set_power_mode(low_power=0, timeout_ms=1500):
    cs = GPIO(GPIO.GPIOHS10, GPIO.OUT)
    rdy = GPIO(GPIO.GPIOHS12, GPIO.IN)
    fm.register(28, fm.fpioa.GPIOHS13, force=True)
    fm.register(26, fm.fpioa.GPIOHS14, force=True)
    fm.register(27, fm.fpioa.GPIOHS15, force=True)
    mosi = GPIO(GPIO.GPIOHS13, GPIO.OUT)
    miso = GPIO(GPIO.GPIOHS14, GPIO.IN)
    clk = GPIO(GPIO.GPIOHS15, GPIO.OUT)
    clk.value(0)
    mosi.value(0)
    cs.value(1)

    def xfer(b):
        r = 0
        for i in range(7, -1, -1):
            mosi.value((b >> i) & 1)
            clk.value(1)
            r = (r << 1) | miso.value()
            clk.value(0)
        return r

    def wait(level):
        t0 = time.ticks_ms()
        while rdy.value() != level:
            if time.ticks_diff(time.ticks_ms(), t0) > timeout_ms:
                return False
        return True

    result = None
    try:
        pkt = [0xE0, 0x17, 1, 1, 1 if low_power else 0, 0xEE]
        while len(pkt) % 4:
            pkt.append(0xFF)
        if wait(0):
            cs.value(0)
            if wait(1):
                for b in pkt:
                    xfer(b)
            cs.value(1)
            t0 = time.ticks_ms()                  # the ESP32 raises 'busy' while it processes; do not mistake the stale 'ready'
            while rdy.value() == 0 and time.ticks_diff(time.ticks_ms(), t0) < 150:
                pass
            if wait(0):
                cs.value(0)
                if wait(1):
                    got = []
                    for _ in range(64):
                        b = xfer(0xFF)
                        if b == 0xE0:
                            got.append(b)
                            break
                    if got:
                        cmd = xfer(0xFF)
                        n = xfer(0xFF)
                        params = []
                        for _ in range(n):
                            ln = xfer(0xFF)
                            params.append([xfer(0xFF) for _ in range(ln)])
                        end = xfer(0xFF)
                        result = (cmd, params, end)
                cs.value(1)
    finally:
        cs.value(1)
        fm.register(28, fm.fpioa.SPI1_D0, force=True)
        fm.register(26, fm.fpioa.SPI1_D1, force=True)
        fm.register(27, fm.fpioa.SPI1_SCLK, force=True)
    return result
