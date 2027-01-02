# boot.py -- starts the camera program. NEVER SENT OVER THE AIR: change it only by USB (see appupdate.py).
import time
print('boot: maixcam starts in 4 s (Ctrl-C now for the REPL)')
time.sleep(4)
try:
    import appupdate
    appupdate.boot()              # finishes or rolls back a camera-program update, counts trial starts
except Exception as e:
    print('boot: appupdate failed:', e)
try:
    import maixcam
    maixcam.main()
except Exception as e:            # also a new maixcam.py that does not even load: restart, so the trial counts it
    print('boot: camera program failed:', e)
    time.sleep(2)
    import machine
    machine.reset()
