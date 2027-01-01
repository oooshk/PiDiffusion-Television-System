#!/usr/bin/env python3
"""Draw the home-screen icons for the /remote handset (static/icons/*.png).

WHY a generator rather than checked-in art nobody can reproduce: these are a
handful of flat shapes in the same palette remote.html already uses, and the
one thing that would date them is the palette drifting. Re-run this after
changing --accent/--case and the icon follows.

Pillow and ImageMagick are both absent on the station Pi, so this writes the
PNGs directly: shapes are sampled on a supersampled grid (cheap anti-aliasing),
then zlib-deflated into a minimal truecolour PNG.

    python3 scripts/make_remote_icons.py

Three files, which is what Android actually asks for:
  remote-192.png           launcher icon on older/low-density paths
  remote-512.png           splash screen and the install dialog
  remote-maskable-512.png  the same art pulled into the safe circle, so a
                           launcher that crops icons to its own shape (most of
                           them now) doesn't slice the corners off the handset.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

# Straight out of remote.html's :root, so the icon and the page it opens are
# recognisably the same object.
BG = (0x10, 0x10, 0x14)      # --bg
CASE = (0x1C, 0x1C, 0x22)    # --case
LINE = (0x34, 0x34, 0x3E)    # --line
ACCENT = (0x4E, 0xA1, 0xFF)  # --accent
MUTED = (0x8D, 0x8D, 0x9C)   # --muted
RED = (0xD9, 0x48, 0x3B)     # --red

SS = 3  # supersampling factor; 3 is enough to hide the stair-stepping

OUT = Path(__file__).resolve().parent.parent / 'static' / 'icons'


def _rounded_rect(x0, y0, x1, y1, r):
    """Coverage test for a rounded rectangle, in unit (0..1) coordinates."""
    def inside(x, y):
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            return False
        cx = min(max(x, x0 + r), x1 - r)
        cy = min(max(y, y0 + r), y1 - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r
    return inside


def _circle(cx, cy, r):
    def inside(x, y):
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r
    return inside


def _shapes(scale):
    """The handset, drawn painter's-order. `scale` shrinks it about the centre
    so the maskable variant survives a circular crop."""
    def s(v):
        return 0.5 + (v - 0.5) * scale

    shapes = []

    # The case: a tall rounded body, with a hairline edge so it reads as an
    # object rather than a hole in the background at 48px.
    bw, bh = 0.46 * scale, 0.78 * scale
    x0, x1 = 0.5 - bw / 2, 0.5 + bw / 2
    y0, y1 = 0.5 - bh / 2, 0.5 + bh / 2
    r = 0.09 * scale
    shapes.append((_rounded_rect(x0, y0, x1, y1, r), LINE))
    e = 0.008 * scale
    shapes.append((_rounded_rect(x0 + e, y0 + e, x1 - e, y1 - e, r - e), CASE))

    # The readout, in the accent blue. This is the only saturated area, so it
    # is what the eye lands on in a tray of icons.
    sx0, sx1 = x0 + 0.055 * scale, x1 - 0.055 * scale
    sy0 = y0 + 0.06 * scale
    sy1 = sy0 + 0.13 * scale
    shapes.append((_rounded_rect(sx0, sy0, sx1, sy1, 0.022 * scale), ACCENT))

    # Standby, in the one colour every set used for it.
    dot = 0.032 * scale
    row_y = sy1 + 0.085 * scale
    shapes.append((_circle(0.5, row_y, dot), RED))

    # Three columns of keys under it — enough to say "keypad" and no more.
    cols = [s(0.5 - 0.115), 0.5, s(0.5 + 0.115)]
    gap = 0.093 * scale
    for i in range(3):
        cy = row_y + 0.095 * scale + i * gap
        for cx in cols:
            shapes.append((_circle(cx, cy, dot), MUTED))

    return shapes


def _render(size, scale):
    shapes = _shapes(scale)
    n = size * SS
    inv = 1.0 / n
    # Accumulate per-pixel colour sums over the supersampled grid.
    rows = []
    for py in range(size):
        acc = [[0, 0, 0] for _ in range(size)]
        for sy in range(SS):
            y = (py * SS + sy + 0.5) * inv
            for px in range(size):
                a = acc[px]
                for sx in range(SS):
                    x = (px * SS + sx + 0.5) * inv
                    col = BG
                    for test, c in shapes:
                        if test(x, y):
                            col = c
                    a[0] += col[0]
                    a[1] += col[1]
                    a[2] += col[2]
        d = SS * SS
        row = bytearray()
        for a in acc:
            row += bytes((a[0] // d, a[1] // d, a[2] // d))
        rows.append(bytes(row))
    return rows


def _png(path, size, rows):
    raw = b''.join(b'\x00' + r for r in rows)

    def chunk(tag, data):
        return (struct.pack('>I', len(data)) + tag + data
                + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = (b'\x89PNG\r\n\x1a\n'
           + chunk(b'IHDR', struct.pack('>IIBBBBB', size, size, 8, 2, 0, 0, 0))
           + chunk(b'IDAT', zlib.compress(raw, 9))
           + chunk(b'IEND', b''))
    path.write_bytes(png)
    print(f'{path.relative_to(path.parent.parent.parent)}  {size}x{size}  '
          f'{len(png) / 1024:.1f} KB')


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    # 0.78 for maskable: Android's safe zone is the centre 80% circle, and the
    # handset is tall, so it has to come in further than a square mark would.
    for name, size, scale in (('remote-192.png', 192, 1.0),
                              ('remote-512.png', 512, 1.0),
                              ('remote-maskable-512.png', 512, 0.78)):
        _png(OUT / name, size, _render(size, scale))


if __name__ == '__main__':
    main()
