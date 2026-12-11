# ramdisk.py -- RAM-backed FAT filesystem for the MaixDuino.
# Exists so the per-frame temp JPEG never touches the wear-prone internal
# SPIFFS: MaixPy's image.Image() can only decode from a file path, and this
# board has no SD card. Block I/O uses slice copies (native memcpy); a
# per-byte Python loop costs seconds per frame.

import os

BLOCK = 512


class RamBlockDev:
    def __init__(self, block_size=BLOCK, num_blocks=96):
        self.bs = block_size
        self.nb = num_blocks
        self.data = bytearray(block_size * num_blocks)

    def readblocks(self, n, buf):
        o = n * self.bs
        buf[:] = self.data[o:o + len(buf)]

    def writeblocks(self, n, buf):
        o = n * self.bs
        self.data[o:o + len(buf)] = buf

    def ioctl(self, op, arg):
        if op == 4:
            return self.nb
        if op == 5:
            return self.bs
        return 0


_bd = None


def mount(path='/ram', num_blocks=96):
    """Create and mount a RAM FAT filesystem. Idempotent."""
    global _bd
    if path.strip('/') in os.listdir('/'):
        return path
    _bd = RamBlockDev(BLOCK, num_blocks)
    os.VfsFat.mkfs(_bd)
    os.mount(_bd, path)
    return path


def umount(path='/ram'):
    global _bd
    try:
        os.umount(path)
    except Exception:
        pass
    _bd = None
