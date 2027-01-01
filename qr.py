"""A QR code as an SVG: byte mode, lowest error correction, up to 106 bytes.

That is a link to this station or an authenticator app's key, and it is why this
is a page long: sizes 1 to 5 at level L are one block with no version mark, so
none of the rest of the standard (ISO/IEC 18004) is needed, nor a package.
"""
from __future__ import annotations

from typing import List

_SIZES = {1: (19, 7), 2: (34, 10), 3: (55, 15), 4: (80, 20), 5: (108, 26)}   # data, error correction
LONGEST = _SIZES[5][0] - 2

_EXP = [1] * 512
for _i in range(1, 512):
    _EXP[_i] = _EXP[_i - 1] << 1 ^ (0x11d if _EXP[_i - 1] & 0x80 else 0)
_LOG = {_EXP[_i]: _i for _i in range(255)}


def _times(a: int, b: int) -> int:
    return _EXP[_LOG[a] + _LOG[b]] if a and b else 0


def _correction(data: List[int], count: int) -> List[int]:
    gen = [1]
    for i in range(count):
        gen = [_times(a, _EXP[i]) ^ b for a, b in zip(gen + [0], [0] + gen)]
    gen = gen[::-1]                      # highest power first; gen[0] is 1
    rest = data + [0] * count
    for i in range(len(data)):
        top = rest[i]
        for j, g in enumerate(gen):
            rest[i + j] ^= _times(g, top)
    return rest[len(data):]


_MASKS = (lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0,
          lambda r, c: (r + c) % 3 == 0, lambda r, c: (r // 2 + c // 3) % 2 == 0,
          lambda r, c: r * c % 2 + r * c % 3 == 0, lambda r, c: (r * c % 2 + r * c % 3) % 2 == 0,
          lambda r, c: ((r + c) % 2 + r * c % 3) % 2 == 0)


def _penalty(m: List[List[int]]) -> int:
    n, score = len(m), 0
    for lines in (m, [list(x) for x in zip(*m)]):
        for line in lines:
            run = 1
            for a, b in zip(line, line[1:] + [2]):
                if a == b:
                    run += 1
                else:
                    score += run - 2 if run >= 5 else 0
                    run = 1
            s = "".join(map(str, line))
            score += 40 * sum(s.startswith(p, i) for i in range(n - 10) for p in ("10111010000", "00001011101"))
    score += 3 * sum(m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]
                     for r in range(n - 1) for c in range(n - 1))
    dark = sum(map(sum, m)) * 100 / n / n
    return score + 10 * int(abs(dark - 50) / 5)


def matrix(text: str) -> List[List[int]]:
    """Rows of 0 and 1, without the quiet border. ValueError if it is too long."""
    raw = text.encode()
    version = next((v for v, (d, _e) in _SIZES.items() if len(raw) <= d - 2), None)
    if version is None:
        raise ValueError(f"too long for a QR code here: {len(raw)} bytes, {LONGEST} at most")
    room, extra = _SIZES[version]
    bits = "0100" + f"{len(raw):08b}" + "".join(f"{b:08b}" for b in raw) + "0000"
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[i % 2] for i in range(room - len(data))]
    stream = "".join(f"{b:08b}" for b in data + _correction(data, extra))

    n = 17 + 4 * version
    m = [[0] * n for _ in range(n)]
    fixed = [[False] * n for _ in range(n)]

    def put(r: int, c: int, v: int) -> None:
        if 0 <= r < n and 0 <= c < n:
            m[r][c], fixed[r][c] = int(v), True
    for i in range(n):                                          # the dotted lines
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for r0, c0 in ((3, 3), (3, n - 4), (n - 4, 3)):             # the three big squares
        for r in range(-4, 5):
            for c in range(-4, 5):
                put(r0 + r, c0 + c, max(abs(r), abs(c)) in (0, 1, 3))
    if version > 1:                                             # and the small one
        for r in range(-2, 3):
            for c in range(-2, 3):
                put(n - 7 + r, n - 7 + c, max(abs(r), abs(c)) != 1)

    def marks(mask: int) -> None:
        rest = (1 << 3 | mask) << 10                            # level L is 01
        for i in range(14, 9, -1):
            if rest >> i & 1:
                rest ^= 0x537 << (i - 10)
        word = ((1 << 3 | mask) << 10 | rest) ^ 0x5412
        first = [(8, i) for i in (0, 1, 2, 3, 4, 5, 7, 8)] + [(i, 8) for i in (7, 5, 4, 3, 2, 1, 0)]
        second = [(n - 1 - i, 8) for i in range(7)] + [(8, n - 8 + i) for i in range(8)]
        for where in (first, second):
            for i, (r, c) in enumerate(where):
                put(r, c, word >> (14 - i) & 1)
        put(n - 8, 8, 1)
    marks(0)

    cells, up = [], True
    for right in range(n - 1, 0, -2):
        right -= right <= 6                                     # step over the upright dotted line
        for r in (range(n - 1, -1, -1) if up else range(n)):
            cells += [(r, c) for c in (right, right - 1) if not fixed[r][c]]
        up = not up
    best = None
    for mask, test in enumerate(_MASKS):
        for (r, c), bit in zip(cells, stream.ljust(len(cells), "0")):
            m[r][c] = int(bit) ^ test(r, c)
        marks(mask)
        score = _penalty(m)
        if best is None or score < best[0]:
            best = (score, [row[:] for row in m])
    return best[1]


def svg(text: str, border: int = 4) -> str:
    m = matrix(text)
    side = len(m) + 2 * border
    path = "".join(f"M{c + border} {r + border}h1v1h-1z" for r, row in enumerate(m) for c, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {side} {side}" shape-rendering="crispEdges">'
            f'<rect width="{side}" height="{side}" fill="#fff"/><path d="{path}" fill="#000"/></svg>')
