"""Nightwave, for science fiction, cult programmes and late nights: a striped sun
with a signal running through it, over a neon plain. Made up, and drawn entirely
by this file."""
from __future__ import annotations

import math
import random
from functools import lru_cache

from ..badge import star, strap
from ..channel_coast.art import H, KIND, W, ease, font, ramp, spaced

NAME = "NIGHTWAVE"
FACE = "RussoOne-Regular.ttf"
PALE, GOLD, SECOND, DARK = (236, 244, 255), (60, 232, 246), (255, 62, 180), (8, 6, 32)
BANDS = ((36, 16, 92), (96, 30, 160), (190, 40, 190), (255, 62, 180), (40, 150, 230), (60, 232, 246))
_HY = 0.70


def edge(y, t):
    """Steps, like a level meter lying down."""
    import numpy as np
    n = np.floor(y / 30)
    return 74 * np.abs(np.sin(n * 1.9 + np.floor(t * 12) * 0.7))


@lru_cache(maxsize=2)
def _sky():
    import numpy as np
    y = np.linspace(0, 1, H)[:, None].astype(np.float32)
    x = np.linspace(-1, 1, W)[None, :].astype(np.float32)
    up = np.clip(y / _HY, 0, 1)
    low = np.array((7, 5, 30), np.float32) * (1 - up ** 2)[..., None] + np.array((34, 14, 78), np.float32) * (up ** 2)[..., None]
    low = np.broadcast_to(low, (H, W, 3)).copy()
    glow = np.exp(-np.abs(y - _HY) / 0.10) * np.exp(-(x / 0.75) ** 2)
    low[int(H * _HY):] = np.array((9, 5, 30), np.float32)
    return low, glow[..., None], np.random.default_rng(2).normal(0, 1.1, (H, W, 1)).astype(np.float32)


def ground(t: float = 2.0, level: float = 1.0):
    """The plain, its lines rolling towards the viewer."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter
    low, glow, grain = _sky()
    a = low + glow * np.array((190, 34, 150), np.float32) * (0.18 + 0.62 * level) + grain
    c = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).convert("RGBA")
    d0 = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(d0)
    rnd = random.Random(21)
    for i in range(110):
        x, y, s = rnd.random() * W, rnd.random() ** 1.3 * H * (_HY - 0.06), 0.6 + rnd.random() * 1.3
        d.ellipse([x - s, y - s, x + s, y + s], fill=(214, 224, 255, int(200 * (0.55 + 0.45 * math.sin(t * (0.6 + rnd.random()) + i)))))
    hy, on = H * _HY, 0.25 + 0.75 * level
    for i in range(-24, 25):
        d.line([W / 2 + i * 34, hy, W / 2 + i * 300, H], fill=(196, 54, 214, int(190 * on)), width=2)
    for i in range(18):
        z = i + 1 - (t * 0.9) % 1
        y = hy + (H - hy) * 1.15 / z
        if y < H + 3:
            d.line([0, y, W, y], fill=(228, 70, 220, int(230 * on * min(1, 4 / z))), width=max(1, round(5 / z)))
    c.alpha_composite(d0.filter(ImageFilter.GaussianBlur(5)))
    c.alpha_composite(d0)
    ImageDraw.Draw(c).line([0, hy, W, hy], fill=tuple(int(v * on) for v in (255, 130, 230)) + (255,), width=2)
    return c


def mark(size: float, cx: float, cy: float, k: float = 1.0, t: float = 0.0, glint=None, box=(W, H)):
    """The sun, `size` in radius, coming up as `k` goes to 1, then the signal."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter
    over = 2
    if k <= 0.01:
        return Image.new("RGBA", box, (0, 0, 0, 0))
    e = min(1.0, k)
    s = size * over * (1 + max(0.0, k - 1))
    y, x = np.mgrid[0:box[1] * over, 0:box[0] * over].astype(np.float32)
    x, y = (x - cx * over) / s, (y - cy * over) / s
    up = ease(e / 0.75)
    sunk = (1 - up) * 1.9
    v = np.clip((y - sunk + 1) / 2, 0, 1)
    top, mid, low = (np.array(q, np.float32) for q in ((255, 214, 92), (255, 92, 130), (214, 40, 200)))
    rgb = np.where(v[..., None] < 0.5, top + (mid - top) * (v * 2)[..., None], mid + (low - mid) * (v * 2 - 1)[..., None])
    a = np.clip((1 - np.hypot(x, y - sunk)) * s / over + 0.5, 0, 1) * np.clip((0.985 - y) * s / over, 0, 1)
    for i in range(5):                                      # the slots, wider the lower they are
        at, tall = 0.10 + 0.19 * i, 0.022 + 0.017 * i
        a = a * np.clip((np.abs(y - sunk - at) - tall) * s / over + 0.5, 0, 1)
    im = Image.fromarray(np.dstack([rgb, a * 255]).clip(0, 255).astype(np.uint8), "RGBA")
    run = ease((e - 0.45) / 0.55)
    if run > 0:
        far = 1.72
        xs = np.linspace(-far, -far + 2 * far * run, max(2, int(260 * run)))
        env = np.exp(-(xs / 0.72) ** 2)
        ys = -0.06 + env * (0.40 * np.sin(xs * 9.5 + t * 2.4 * 0 + 0.4) + 0.16 * np.sin(xs * 21 + 1.1 + 0.25 * math.sin(t * 3)))
        pts = [(cx * over + float(u) * s, cy * over + float(w) * s) for u, w in zip(xs, ys)]
        cut = Image.new("L", im.size, 0)
        ImageDraw.Draw(cut).line(pts, fill=255, width=max(3, int(s * 0.155)), joint="curve")
        im.putalpha(Image.fromarray((np.asarray(im.getchannel("A")).astype(np.float32) * (1 - np.asarray(cut) / 255)).astype(np.uint8)))
        line = Image.new("RGBA", im.size, (0, 0, 0, 0))
        col = GOLD
        if glint is not None:
            col = tuple(int(q + (255 - q) * 0.7) for q in GOLD)
        ld = ImageDraw.Draw(line)
        ld.line(pts, fill=col + (255,), width=max(2, int(s * 0.070)), joint="curve")
        r = s * 0.035
        for px, py in (pts[0], pts[-1]):
            ld.ellipse([px - r, py - r, px + r, py + r], fill=col + (255,))
        im.alpha_composite(line)
    return im.resize(box, Image.LANCZOS)


EXTENT = (-1.78, -1.02, 1.78, 1.02)


def words(name: str, kind: str):
    from PIL import Image, ImageFilter
    big = spaced(name.upper(), font(150, FACE), PALE, 16)
    b = big.getbbox()
    big = big.crop((b[0], b[1], b[2], b[3]))
    small = spaced(kind.upper(), font(50, FACE), GOLD, 9) if kind else None
    small = small and strap(small.crop(small.getbbox()), kind, tall=2.3, of="nightwave")
    pad = 26
    wide = max(big.width, small.width if small else 0) + 2 * pad
    im = Image.new("RGBA", (wide, big.height + 2 * pad + (small.height + 4 if small else 0)), (0, 0, 0, 0))
    glow = Image.new("RGBA", im.size, SECOND + (0,))
    glow.paste(Image.new("RGBA", big.size, SECOND + (255,)), ((wide - big.width) // 2, pad), big)
    im.alpha_composite(glow.filter(ImageFilter.GaussianBlur(9)))
    im.alpha_composite(big, ((wide - big.width) // 2, pad))
    if small:
        im.alpha_composite(small, ((wide - small.width) // 2, big.height + pad + 24))
    return im.crop(im.getbbox())


def _star():
    return lambda n: star(n, 1.3, of="nightwave")


ON_MARK = (_star, 0.80, 0.15, 0.19)                     # up in the sky, clear of the sun
