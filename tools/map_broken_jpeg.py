#!/usr/bin/env python3
"""Shows how a damaged picture from tools/catch_broken_jpeg.py is put together. Prints numbers only, no picture content.

    python3 tools/map_broken_jpeg.py broken/*_bad.jpg

The camera's data arrives in pieces of 1 KB. For each piece this prints which block group (MCU) of a picture it belongs
to, found in two ways: counted from the start, and counted back from the end. In a whole picture both agree. Where the
data of two pictures was joined, the first is right up to the seam and the second is right behind it.
"""
import sys

PIECE = 1024


class Jpeg:
    def __init__(self, d):
        self.d, i, self.tab, hv, tables = d, 2, {}, {}, {}
        while True:
            m, n = d[i + 1], d[i + 2] << 8 | d[i + 3]
            p = d[i + 4:i + 2 + n]
            if m == 0xC0:
                h, w, order = p[1] << 8 | p[2], p[3] << 8 | p[4], [p[6 + 3 * c] for c in range(p[5])]
                hv = {p[6 + 3 * c]: (p[7 + 3 * c] >> 4, p[7 + 3 * c] & 15) for c in range(p[5])}
            elif m == 0xC4:
                while p:
                    code, k, t = 0, 17, {}
                    for ln in range(1, 17):
                        for _ in range(p[ln]):
                            t[ln, code] = p[k]
                            code, k = code + 1, k + 1
                        code <<= 1
                    fast = [None] * 65536
                    for (ln, c), v in t.items():
                        fast[c << 16 - ln:(c + 1) << 16 - ln] = [(ln, v)] * (1 << 16 - ln)
                    self.tab[p[0]] = fast
                    p = p[k:]
            elif m == 0xDA:
                tables = {p[1 + 2 * c]: (p[2 + 2 * c] >> 4, 16 | p[2 + 2 * c] & 15) for c in range(p[0])}
                break
            i += 2 + n
        self.start = i + 2 + n
        hm, vm = max(a for a, _ in hv.values()), max(b for _, b in hv.values())
        self.mcus = -(-w // (8 * hm)) * -(-h // (8 * vm))
        self.blocks = [tables[c] for c in order for _ in range(hv[c][0] * hv[c][1])]
        # the data without the zero that follows each FF, and where each byte was in the file
        out, self.raw, i = bytearray(), [], self.start
        while i < len(d) - 2:
            out.append(d[i])
            self.raw.append(i)
            i += 2 if d[i] == 0xFF and d[i + 1] == 0 else 1
        self.bits = int.from_bytes(bytes(out) + b"\0\0\0\0", "big")
        self.data, self.n = bytes(out) + b"\0\0\0\0", 8 * len(out)
        self.index = {r: k for k, r in enumerate(self.raw)}

    def mcu(self, pos):
        """Bit position behind the MCU that starts at pos; None at an impossible code or behind the end."""
        d = self.data
        for dc, ac in self.blocks:
            k = 0
            while k < 64:
                if pos >= self.n:
                    return None
                b = pos >> 3
                e = self.tab[ac if k else dc][((d[b] << 16 | d[b + 1] << 8 | d[b + 2]) >> 8 - (pos & 7)) & 0xFFFF]
                if e is None:
                    return None
                ln, v = e
                if not k:
                    pos, k = pos + ln + v, 1
                elif v == 0:
                    pos, k = pos + ln, 64
                else:
                    pos, k = pos + ln + (v & 15), k + (v >> 4) + 1
                    if k > 64:
                        return None
        return pos

    def from_start(self):
        """{piece: MCU} counted from the start, as far as the codes make sense or until the picture is full"""
        out, pos, m = {}, 0, 0
        while pos is not None and m < self.mcus:
            out.setdefault(self.raw[min(pos >> 3, len(self.raw) - 1)] // PIECE, m)
            pos, m = self.mcu(pos), m + 1
        return out, m, None if pos is None else self.raw[min(pos >> 3, len(self.raw) - 1)]

    def from_end(self):
        """{piece: MCU} counted back from the end. Decoding from the middle of nowhere falls into step by itself."""
        left, out = {}, {}
        for piece in range((len(self.d) - 3) // PIECE, self.start // PIECE, -1):
            at = next((self.index[r] for r in range(piece * PIECE, piece * PIECE + 8) if r in self.index), None)
            if at is None:
                continue
            for skip in range(0, 64, 3):            # a wrong start can also run into an impossible code: try further on
                path, pos = [], 8 * at + skip
                while pos is not None and pos not in left and self.n - pos >= 8:
                    path.append(pos)
                    pos = self.mcu(pos)
                if pos is None:
                    continue
                rest = left.get(pos, 0)
                for k, q in enumerate(reversed(path)):
                    left[q] = rest + k + 1
                out[piece] = self.mcus - rest - len(path)
                break
        return out


def main():
    for f in sys.argv[1:]:
        d = open(f, "rb").read()
        print(f"\n{f.split('/')[-1]}: {len(d)} bytes")
        zeros, i = [], 0
        while i < len(d):
            if d[i]:
                i += 1
                continue
            j = i
            while j < len(d) and not d[j]:
                j += 1
            if j - i >= 16:
                zeros.append((i, j - i))
            i = j
        print("  zeros (from, how many):", zeros or "none")
        print("  markers inside:", [(k, "%02X" % d[k + 1]) for k in range(600, len(d) - 2) if d[k] == 0xFF and d[k + 1]] or "none")
        try:
            j = Jpeg(d)
            a, m, end = j.from_start()
            b = j.from_end()
        except (IndexError, KeyError, ValueError) as e:
            print("  can't be read:", repr(e))
            continue
        print(f"  {j.mcus} MCUs in a picture. From the start: {m} MCUs, then", "an impossible code" if end is None else f"full at byte {end}")
        print("  piece:from start/from end ", " ".join(f"{p}:{a.get(p, '-')}/{b.get(p, '-')}" for p in range((len(d) - 1) // PIECE + 1)))


if __name__ == "__main__":
    main()
