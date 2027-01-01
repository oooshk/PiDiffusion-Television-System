"""PDNN's picture: a turning globe with a red orbit, and its letters on slabs."""
from __future__ import annotations

import math
from functools import lru_cache

from .. import badge
from ..channel_coast.art import H, W, ease, font, ramp, spaced

NAME, KIND = "PDNN", "A PIDIFFUSION STATION"
WHOLE = "PI DIFFUSION NEWS NETWORK"                 # under the letters, while they are its own
FACE, BOLD = "TitilliumWeb-SemiBold.ttf", "FiraSans-Bold.ttf"
PALE, GOLD, SECOND, DARK = (240, 246, 255), (255, 204, 84), (214, 24, 38), (5, 12, 44)
RED, BLUE = SECOND, (24, 58, 160)
BANDS = ((214, 24, 38), (255, 204, 84), (240, 246, 255), (70, 150, 240), (24, 58, 160), (12, 30, 100))


def edge(y, t):
    """A straight edge, leaning forward."""
    return (360 - y) * 0.22


@lru_cache(maxsize=2)
def _beams():
    """Beams of light on navy, brightest behind the globe; what the light adds is kept apart."""
    import numpy as np
    y, x = np.linspace(0, 1, H)[:, None], np.linspace(-1, 1, W)[None, :]
    dark = np.broadcast_to(np.array(DARK) * (1 - 0.35 * y)[..., None], (H, W, 3))
    light = np.array((14, 62, 170)) * (np.exp(-(x ** 2 / 0.55 + (y - 0.46) ** 2 / 0.16)) * 0.85)[..., None]
    for i in range(7):
        a = i * math.tau / 7 + 0.1
        dx, dy = math.cos(a), math.sin(a)
        off, along = np.abs(x * 1.78 * dy - (y * 2 - 0.92) * dx), x * 1.78 * dx + (y * 2 - 0.92) * dy
        light = light + np.array((30, 90, 190)) * (np.exp(-off / 0.05) * np.clip(along, 0, 1) * 0.38)[..., None]
    lines = np.where(np.arange(H) % 4 == 0, 0.92, 1.0)[:, None, None]
    grain = np.random.default_rng(1).normal(0, 1.2, (H, W, 1))
    return dark.astype(np.float32), light.astype(np.float32), lines.astype(np.float32), grain.astype(np.float32)


@lru_cache(maxsize=24)
def _ground(level: float):
    import numpy as np
    from PIL import Image
    dark, light, lines, grain = _beams()
    return Image.fromarray(((dark * (0.35 + 0.65 * level) + light * level + grain) * lines).clip(0, 255).astype(np.uint8)).convert("RGBA")


def ground(t: float = 2.0, level: float = 1.0):
    return _ground(round(max(0.0, min(1.0, level)), 2)).copy()


# (lat, lon, tall, wide): the continents, roughly, as blobs
_LAND = ((50, -100, 20, 32), (64, -110, 10, 38), (38, -95, 12, 24), (20, -101, 9, 9), (10, -84, 6, 6), (-8, -60, 18, 18), (-28, -64, 18, 9),
         (-46, -71, 9, 4), (72, -40, 10, 14), (50, 12, 11, 20), (62, 18, 8, 10), (54, -3, 5, 4), (40, -4, 5, 6), (58, 60, 14, 48), (62, 110, 12, 50),
         (40, 95, 16, 32), (24, 78, 14, 9), (26, 45, 11, 13), (14, 102, 9, 8), (-2, 113, 5, 14), (16, 8, 17, 24), (2, 24, 16, 14), (-18, 26, 16, 11),
         (-20, 47, 7, 3), (-25, 134, 12, 20), (37, 138, 6, 4), (-42, 172, 5, 5))


@lru_cache(maxsize=1)
def _map():
    import numpy as np
    la, lo = np.mgrid[0:720, 0:1440] / 4.0
    lat, lon, m = 90 - la, lo - 180, np.zeros((720, 1440))
    for a, b, h, w in _LAND:
        m = np.maximum(m, 1 - (((lat - a) / h) ** 2 + (((lon - b + 180) % 360 - 180) / w) ** 2))
    return m > 0


@lru_cache(maxsize=3)
def _sphere(n: int):
    """Where each pixel of a globe n across is on it, and how it is lit."""
    import numpy as np
    s = n * 2
    y, x = (np.mgrid[0:s, 0:s] - s / 2) / (s / 2 * 0.985)
    r = np.hypot(x, y)
    z = np.sqrt(np.clip(1 - r * r, 0, 1))
    lean = math.radians(18)
    up, front = y * math.cos(lean) - z * math.sin(lean), z * math.cos(lean) + y * math.sin(lean)
    lat, lon = np.degrees(np.arcsin(np.clip(-up, -1, 1))), np.degrees(np.arctan2(x, front))
    lit = np.clip(0.30 + 0.85 * (z * 0.75 - x * 0.42 - y * 0.45), 0.12, 1.25)[..., None]
    rim = ((1 - z) ** 3 * 90 * (r < 1))[..., None] * np.array((0.5, 0.8, 1.0))
    return lat, lon, lit, rim, np.clip((1 - r) * s / 4, 0, 1) * 255


@lru_cache(maxsize=400)
def _globe(n: int, turn: float):
    import numpy as np
    from PIL import Image
    lat, lon, lit, rim, alpha = _sphere(n)
    lon = lon + turn
    land = _map()[((90 - lat) * 4).astype(int).clip(0, 719), (((lon + 180) % 360) * 4).astype(int).clip(0, 1439)]
    rgb = np.where(land[..., None], np.array((255, 214, 110.0)), np.array((22, 84, 206.0))) * lit
    grid = np.minimum(np.abs((lat + 7.5) % 15 - 7.5), np.abs((lon + 7.5) % 15 - 7.5) * np.cos(np.radians(lat))) < 0.55
    rgb = np.where((grid & ~land)[..., None], rgb + np.array((70, 110, 150)) * lit, rgb) + rim
    return Image.fromarray(np.dstack([rgb, alpha]).clip(0, 255).astype(np.uint8), "RGBA").resize((n, n), Image.LANCZOS)


@lru_cache(maxsize=12)
def _ring(n: int, front: bool):
    from PIL import Image, ImageDraw
    w, h, lean = round(n * 1.72), round(n * 1.2), math.radians(-16)
    im = Image.new("RGBA", (w * 2, h * 2), (0, 0, 0, 0))
    d, pts = ImageDraw.Draw(im), []
    for i in range(161):
        a = (0 if front else math.pi) + math.pi * i / 160
        x, y = 1.62 * n * math.cos(a), 0.40 * n * math.sin(a)
        pts.append((w + x * math.cos(lean) - y * math.sin(lean), h + x * math.sin(lean) + y * math.cos(lean), (0.027 + 0.017 * math.sin(a)) * n))
    for x, y, q in pts:
        d.ellipse([x - q, y - q, x + q, y + q], fill=RED + (255,))
    for (x, y, q), (x1, y1, _) in zip(pts, pts[1:]):
        d.line([x, y, x1, y1], fill=RED + (255,), width=max(3, int(q * 2)))
    for (x, y, q), (x1, y1, _) in zip(pts, pts[1:]):
        d.line([x, y - q * 0.35, x1, y1 - q * 0.35], fill=(255, 120, 110, 255), width=max(1, int(q * 0.35)))
    return im.resize((w, h), Image.LANCZOS)


def globe(n: int, turn: float = -8.0):
    """The globe n across, with its orbit passing behind it and in front."""
    im, g = _ring(n, False).copy(), _globe(n, round(turn * 2) / 2)
    im.alpha_composite(g, ((im.width - n) // 2, (im.height - n) // 2))
    im.alpha_composite(_ring(n, True))
    return im


def tone(colour):
    """A blue of the pages', as this station has it: the sports channel has its own (pdsn/art.py)."""
    return colour


EXTENT = (-0.86, -0.60, 0.86, 0.60)


def mark(size: float, cx: float, cy: float, k: float = 1.0, t: float = 0.0, glint=None, box=(W, H)):
    """The globe `size` across. It turns as it arrives (k), and goes on turning gently."""
    from PIL import Image
    im = Image.new("RGBA", box, (0, 0, 0, 0))
    n = max(4, round(size))
    near = max(0.05, 0.30 + 0.70 * k)
    g = globe(n, -8 - (1 - min(1.0, k)) * 200 + max(0.0, t - 3.4) * 9)
    if near != 1.0:
        g = g.resize((max(1, round(g.width * near)), max(1, round(g.height * near))), Image.LANCZOS)
    x, y = round(cx - g.width / 2), round(cy - g.height / 2)
    left, top = max(0, -x), max(0, -y)
    part = g.crop((left, top, min(g.width, box[0] - x), min(g.height, box[1] - y)))
    im.alpha_composite(part, (x + left, y + top))
    return im


SPORT = "PDSN"                              # its sister, the sports channel: green, and orange
GREEN, ORANGE = (0, 128, 82), (236, 120, 10)


def green(im, across: bool = False):
    """`im` in the sports channel's green and orange where it is this one's blue and red; with
    `across`, from the one at the left to the other at the right, for what both of them show."""
    import numpy as np
    from PIL import Image
    a = np.asarray(im.convert("RGBA")).astype(np.float32)
    k, hot = np.clip((a[..., 2] - a[..., 0]) / 40, 0, 1), np.clip((a[..., 0] - a[..., 1] - 70) / 60, 0, 1)
    if across:
        x = np.clip((np.arange(im.width) / im.width - 0.30) / 0.40, 0, 1)
        x = x * x * (3 - 2 * x)
        k, hot = k * x, hot * x
    fire = np.stack([a[..., 0] * 1.06, a[..., 0] * 0.55 + a[..., 1] * 0.3, a[..., 2] * 0.4], -1)
    fire = fire * hot[..., None] + a[..., :3] * (1 - hot[..., None])
    sea = np.stack([a[..., 0] * 0.6, a[..., 2] * 0.74, a[..., 1] * 0.9], -1)
    a[..., :3] = fire + (sea - fire) * k[..., None]
    return Image.fromarray(a.clip(0, 255).astype(np.uint8), "RGBA")


@lru_cache(maxsize=12)
def slabs(tall: int, letters: str = NAME, colours=None):
    """Each letter white on a slab of its own, leaning forward: the first half blue, the rest red;
    the sports channel's green and orange."""
    from PIL import Image, ImageDraw
    f, lean, step = font(int(tall * 0.98), BOLD), 0.16 * tall, tall * 1.13
    first, rest = colours or ((GREEN, ORANGE) if letters == SPORT else (BLUE, RED))
    out = Image.new("RGBA", (round(step * len(letters) + tall * 0.4), round(tall * 1.2)), (0, 0, 0, 0))
    for i, ch in enumerate(letters):
        x, colour = lean + i * step + 4, first if i < len(letters) / 2 else rest
        slab = Image.new("RGBA", out.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(slab)
        for y in range(tall):
            off = lean * (1 - y / tall)
            d.line([x + off, y + 4, x + off + tall, y + 4], fill=tuple(min(255, int(v * (1.25 - 0.6 * y / tall))) for v in colour) + (255,))
        d.line([x + lean, 4, x + lean + tall, 4], fill=(255, 255, 255, 190), width=max(1, tall // 45))
        b, g = f.getbbox(ch), Image.new("RGBA", out.size, (0, 0, 0, 0))
        at = (x + lean / 2 + (tall - (b[2] - b[0])) / 2 - b[0], 4 + (tall - (b[3] - b[1])) / 2 - b[1])
        ImageDraw.Draw(g).text(at, ch, font=f, fill=(255, 255, 255, 255))
        g = g.transform(g.size, Image.AFFINE, (1, 0.16, -0.16 * (4 + tall / 2), 0, 1, 0), Image.BICUBIC)
        shadow = Image.new("RGBA", out.size, (0, 0, 0, 0))
        shadow.paste((0, 0, 0, 120), (3, 4), g)
        for part in (slab, shadow, g):
            out.alpha_composite(part)
    return out.crop(out.getbbox())


def big(text: str, size: int = 128):
    """A word leaning forward, with a red rule and a gold one under it."""
    from PIL import Image, ImageDraw
    im = spaced(text, font(size, BOLD), (255, 255, 255), round(size * 0.08))
    im = im.transform((round(im.width + im.height * 0.3), im.height), Image.AFFINE, (1, 0.2, -0.2 * im.height, 0, 1, 0), Image.BICUBIC)
    both = Image.new("RGBA", (im.width + 60, im.height + 26), (0, 0, 0, 0))
    d = ImageDraw.Draw(both)
    d.rectangle([0, im.height + 6, both.width, im.height + 14], fill=RED + (255,))
    d.rectangle([0, im.height + 16, both.width, im.height + 19], fill=GOLD + (255,))
    both.alpha_composite(im, (20, 0))
    return both


def lettered(name: str) -> bool:
    """Whether a name is short enough to go on slabs."""
    return 1 < len(name) <= 6 and name.isalnum()


@lru_cache(maxsize=8)
def title(name: str = NAME, tall: int = 136):
    return slabs(tall, name.upper()) if lettered(name) else big(name.upper())


def words(name: str, kind: str):
    from PIL import Image
    rows = [title(name)]
    if name == NAME:
        rows.append(spaced(WHOLE, font(40, "TitilliumWeb-Bold.ttf"), PALE, 7))
    if kind:
        rows.append(badge.strap(spaced(kind.upper(), font(24, "TitilliumWeb-Bold.ttf"), GOLD, 5), kind, tall=2.0, of="pdnn"))
    rows = [r.crop(r.getbbox()) for r in rows]
    gap = 20
    im = Image.new("RGBA", (max(r.width for r in rows), sum(r.height for r in rows) + gap * (len(rows) - 1)), (0, 0, 0, 0))
    y = 0
    for r in rows:
        im.alpha_composite(r, ((im.width - r.width) // 2, y))
        y += r.height + gap
    return im


def _star():
    return lambda n: badge.star(n, 1.3, of="pdnn")


ON_MARK = (_star, 0.86, 0.80, 0.19)                     # by the end of its orbit, clear of the globe
