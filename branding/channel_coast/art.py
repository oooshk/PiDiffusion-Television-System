"""Coast, a PiDiffusion station: made up, and drawn entirely by this file.

The mark is two breaking waves, one blue and one gold, whose crests curl over
into a pair of Cs and whose swell runs on underneath. Nothing here is taken from
a real broadcaster, so it can be shipped and shown anywhere.

A stripe is a path that comes in from far off to the right, along the swell,
round the back of the C and over its crest; an ident is six of them arriving.
"""
from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Tuple

W, H, FPS = 1280, 720, 25
FONTS = Path(__file__).resolve().parents[2] / "fonts"
NAME, KIND = "COAST", "A PIDIFFUSION STATION"

BLUES = ((22, 84, 190), (30, 144, 226), (120, 214, 248))        # outermost stripe first
GOLDS = ((226, 134, 20), (250, 186, 44), (255, 230, 140))
NIGHT, DEEP, DAWN = (4, 10, 38), (10, 44, 104), (246, 178, 74)
PALE = (246, 242, 228)

_GAP, _THICK = 0.235, 0.172             # in Cs: 1 is the outermost stripe's radius
_GOLD_AT = (2.02, -3 * _GAP)            # its swell runs just above the blue one's
_TAIL = 3.7                             # where the swell comes to rest
BOX = (-1.12, -1.84, 3.78, 1.14)        # what the mark covers, in the same measure
_FAR = 16.0


def ease(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def ramp(t: float, a: float, b: float) -> float:
    return min(1.0, max(0.0, (t - a) / (b - a)))


@lru_cache(maxsize=8)
def _path(gold: bool, j: int):
    """Stripe `j` as points and the distance along them, far end first; and how
    far along the swell comes to rest."""
    import numpy as np
    cx, cy = _GOLD_AT if gold else (0.0, 0.0)
    r = 1 - _GAP * j
    x = np.linspace(_FAR, cx, 700)
    sea = np.stack([x, np.full_like(x, cy + r)], axis=1)
    tip = math.radians((14, 34, 62)[j])                     # the crest hangs over further out
    a = np.linspace(math.radians(270), tip, 260)
    curl = np.clip((math.radians(120) - a) / (math.radians(120) - tip), 0, 1)
    rr = r * (1 - (0.17, 0.15, 0.12)[j] * curl ** 2)
    c = np.stack([cx + rr * np.cos(a), cy - rr * np.sin(a)], axis=1)
    p = np.concatenate([sea, c[1:]])
    d = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(p, axis=0).T))])
    rest = d[int(np.argmin(np.abs(x - (_TAIL - 0.42 * j - (0.0 if gold else 0.25)))))]
    return p, d, float(rest)


def stripes(size: float, cx: float, cy: float, heads=1.0, rest: float = 1.0, t: float = 0.0,
            swell: float = 0.0, glint: Optional[float] = None, box: Tuple[int, int] = (W, H), flat=None):
    """The mark with one C `size` pixels in radius, its middle at (cx, cy).
    `heads`: how far each stripe has come (one figure, or six: blue then gold);
    `rest`: how far their far ends have drawn in after them; `swell`: how much
    the sea moves; `glint`: where along it a light is passing; `flat`: one colour."""
    import numpy as np
    from PIL import Image, ImageDraw
    over = 2
    im = Image.new("RGBA", (box[0] * over, box[1] * over), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    mx, my = (BOX[0] + BOX[2]) / 2, (BOX[1] + BOX[3]) / 2
    heads = [heads] * 6 if isinstance(heads, (int, float)) else list(heads)
    for n in range(6):
        gold, j = n >= 3, n % 3
        p, dist, stop = _path(gold, j)
        begin, end = stop * rest, dist[-1] * heads[n]
        if end - begin < 0.02:
            continue
        s = np.linspace(begin, end, 420)
        x, y = np.interp(s, dist, p[:, 0]), np.interp(s, dist, p[:, 1])
        out = np.clip((x - (2.0 if gold else 0.0)) / 3.0, 0, 1)      # still where the C begins
        y = y + out * (0.045 + 0.30 * swell) * np.sin(x * 1.5 - t * 3.4 + 0.25 * j + (0.5 if gold else 0))
        dx, dy = np.gradient(x), np.gradient(y)
        ln = np.maximum(np.hypot(dx, dy), 1e-6)
        k = (s - begin) / (end - begin)
        length = end - begin
        taper = np.clip(k * length / 2.1, 0, 1) ** 0.7 * np.clip((1 - k) * length / 0.8, 0, 1) ** 0.75
        half = _THICK / 2 * taper
        lx, ly, rx, ry = x - dy / ln * half, y + dx / ln * half, x + dy / ln * half, y - dx / ln * half
        to = lambda a, m, c: ((a - m) * size + c) * over
        L, R = np.stack([to(lx, mx, cx), to(ly, my, cy)], 1), np.stack([to(rx, mx, cx), to(ry, my, cy)], 1)
        base = np.array(flat or (GOLDS if gold else BLUES)[j], np.float32)
        step = 6 if glint is None else 2
        for i in range(0, len(s) - 1, step):
            e = min(len(s) - 1, i + step + 1)
            c = base
            if flat is None:
                # Lit from above and to the right, as a wave is by a low sun.
                up = float(-dy[i] / ln[i]) * 0.10 + float(max(0.0, -y[i])) * 0.05
                c = base * (0.90 + up) + 255 * max(0.0, up) * 0.35
                if glint is not None:
                    c = c + (255 - c) * 0.85 * math.exp(-((x[i] - glint) / 0.34) ** 2)
            poly = [tuple(v) for v in L[i:e + 1]] + [tuple(v) for v in R[i:e + 1][::-1]]
            d.polygon(poly, fill=tuple(int(max(0, min(255, v))) for v in c) + (255,))
    return im.resize(box, Image.LANCZOS)


def font(px: int, name: str = "TitilliumWeb-SemiBold.ttf"):
    from PIL import ImageFont
    return ImageFont.truetype(str(FONTS / name), px)


def spaced(text: str, f, colour, gap: float):
    """Lettering set wide."""
    from PIL import Image, ImageDraw
    widths = [f.getlength(c) + gap for c in text]
    asc, desc = f.getmetrics()
    im = Image.new("RGBA", (max(1, int(sum(widths) - gap) + 4), asc + desc), colour + (0,))
    d, x = ImageDraw.Draw(im), 1.0
    for c, w in zip(text, widths):
        d.text((x, 0), c, font=f, fill=colour + (255,))
        x += w
    return im


def faded(im, a: float):
    if a >= 1:
        return im
    im = im.copy()
    im.putalpha(im.getchannel("A").point(lambda v: int(v * max(0.0, a))))
    return im


@lru_cache(maxsize=8)
def lettering(width: int, name: str = NAME, kind: str = KIND):
    """The name with a line under it, `width` across."""
    from PIL import Image
    from ..badge import strap
    small = spaced(kind.upper(), font(54), GOLDS[1], 17) if kind else None
    small = small and strap(small.crop(small.getbbox()), kind, tall=2.3, of="coast")
    f, gap = font(150 if len(name) < 9 else 120, "TitilliumWeb-Bold.ttf"), 14
    if small:                               # a short name is set wide, to stand over its line
        gap = max(gap, min(76, (small.width * 0.80 - f.getlength(name.upper())) / max(1, len(name))))
    big = spaced(name.upper(), f, PALE, gap)
    big = big.crop(big.getbbox())
    wide = max(big.width, small.width if small else 0)
    im = Image.new("RGBA", (wide, big.height + (18 + small.height if small else 0)), (0, 0, 0, 0))
    im.alpha_composite(big, ((wide - big.width) // 2, 0))
    if small:
        im.alpha_composite(small, ((wide - small.width) // 2, big.height + 18))
    return im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)


def logo(width: int = 1200, words: bool = True, flat=None, name: str = NAME, kind: str = KIND):
    """The mark, with the name under it or without, on nothing."""
    from PIL import Image
    uw, uh = BOX[2] - BOX[0], BOX[3] - BOX[1]
    size = width / uw
    mh = round(uh * size)
    im = Image.new("RGBA", (width, mh + (round(width * 0.27) if words else 0)), (0, 0, 0, 0))
    im.alpha_composite(stripes(size, width / 2, mh / 2, box=(width, mh), flat=flat))
    if words:
        w = lettering(round(width * 0.94), name, kind)
        im.alpha_composite(w, ((width - w.width) // 2, mh + round(width * 0.055)))
    return im.crop(im.getbbox())


@lru_cache(maxsize=2)
def _sky(level: int = 10):
    """Night over the sea with the sun just under it: `level` tenths risen."""
    import numpy as np
    from PIL import Image
    k = level / 10
    hy = 0.70
    y = np.linspace(0, 1, H)[:, None]
    x = np.linspace(-1, 1, W)[None, :]
    sky = np.clip(y / hy, 0, 1)[..., None] ** 1.7
    a = np.array(NIGHT, np.float32) * (1 - sky) + np.array(DEEP, np.float32) * sky
    a = np.broadcast_to(a, (H, W, 3)).copy()
    glow = np.exp(-(np.abs(y - hy) / (0.05 + 0.09 * k)) ** 1.1) * np.exp(-(x / (0.42 + 0.28 * k)) ** 2) * k
    glow = np.where(y > hy, glow * 0.55, glow)[..., None]
    a = a * (1 - 0.75 * glow) + np.array(DAWN, np.float32) * 0.75 * glow
    sea = (y > hy)[..., None]
    depth = np.clip((y - hy) / (1 - hy), 0, 1)[..., None]
    a = np.where(sea, a * (0.80 - 0.50 * depth), a)
    a += np.random.default_rng(7).normal(0, 1.2, (H, W, 1))
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).convert("RGBA")


def sea(t: float, sun: float = 1.0):
    """The background: the sky, and the sun's path broken up on the water."""
    from PIL import Image, ImageDraw
    sun = min(1.0, max(0.0, sun))
    c = Image.blend(_sky(0), _sky(10), sun)
    over = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(over)
    import random
    r = random.Random(4)
    for i in range(170):
        k = r.random() ** 1.5
        y = H * (0.705 + 0.29 * k)
        x = W / 2 + (r.random() - 0.5) * W * (0.22 + 0.9 * k) + 26 * math.sin(t * (0.5 + r.random()) + i)
        w = (10 + 90 * k) * (0.5 + r.random())
        b = max(0.0, math.sin(t * (1.1 + 1.6 * r.random()) + i * 1.7))
        near = math.exp(-((x - W / 2) / (W * (0.16 + 0.22 * k))) ** 2)
        colour = tuple(int(u * near + v * (1 - near)) for u, v in zip((255, 214, 130), (96, 170, 230)))
        d.ellipse([x - w, y - 1 - 1.6 * k, x + w, y + 1 + 1.6 * k], fill=colour + (int(120 * b * (0.25 + 0.75 * near) * sun),))
    c.alpha_composite(over)
    return c
