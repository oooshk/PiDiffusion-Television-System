"""Limelight, for comedy, quizzes and variety: a wall of lamps, a name in lights and a
bow tie that cannot keep still. Made up, and drawn entirely by this file."""
from __future__ import annotations

import math
from functools import lru_cache

from ..badge import star, strap
from ..channel_coast.art import H, KIND, W, ease, font, ramp, spaced

NAME = "LIMELIGHT"
FACE = "Righteous-Regular.ttf"
PALE, GOLD, SECOND, DARK = (255, 252, 232), (190, 242, 60), (255, 150, 40), (8, 20, 10)
BANDS = ((10, 40, 18), (24, 96, 36), (90, 176, 40), (190, 242, 60), (255, 196, 60), (255, 128, 36))
LAMP = 20                                   # a lamp's square: 64 of them by 36
AX, AY = W // LAMP, H // LAMP


def edge(y, t):
    """Lamps, end to end."""
    import numpy as np
    p = ((y / 60 + t * 0.4) % 1) * 2 - 1
    return 34 * np.sqrt(np.clip(1 - p * p, 0, 1))


# ------------------------------------------------------------------ the wall
@lru_cache(maxsize=1)
def _wall():
    """A lamp when it is on and when it is off, over the whole wall; and where each is."""
    import numpy as np
    y, x = np.mgrid[0:LAMP, 0:LAMP].astype(np.float32)
    r = np.hypot(x - (LAMP - 1) / 2, y - (LAMP - 1) / 2)
    on = np.clip(7.0 - r, 0, 1) + np.exp(-(r / 8.0) ** 2) * 0.35
    core = np.exp(-(r / 3.6) ** 2)
    off = np.clip(7.0 - r, 0, 1) * 0.55 + np.clip(1 - np.abs(r - 7.2), 0, 1) * 0.5
    ay, ax = np.mgrid[0:AY, 0:AX].astype(np.float32)
    tile = lambda a: np.tile(a, (AY, AX)).astype(np.float32)
    return tile(on), tile(core), tile(off), ax - (AX - 1) / 2, ay - (AY - 1) / 2, np.random.default_rng(6).random((AY, AX)).astype(np.float32)


def lamps(level, warm):
    """The wall with every lamp lit by `level` (0 to 1), lime where `warm` is 0 and
    amber where it is 1."""
    import numpy as np
    from PIL import Image
    on, core, off, *_ = _wall()
    big = lambda a: np.repeat(np.repeat(np.clip(a, 0, 1).astype(np.float32), LAMP, 0), LAMP, 1)
    v, w = big(level), big(warm)[..., None]
    tint = np.array((168, 236, 44), np.float32) * (1 - w) + np.array((255, 160, 44), np.float32) * w
    a = np.array((7, 13, 8), np.float32) + off[..., None] * np.array((24, 34, 22), np.float32)
    a = a + (v * on)[..., None] * tint * 0.92 + (v * v * core)[..., None] * np.array((110, 90, 130), np.float32)
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).convert("RGBA")


def rings(t: float, beat: float, power: float = 1.0):
    """Rings going out from the middle, one a beat: how bright each lamp is."""
    import numpy as np
    *_, ax, ay, _ = _wall()
    r = np.hypot(ax, ay * 1.15)
    d = (r / 9.5 - t / beat) % 1
    return power * np.exp(-(1 - d) * 3.2) * np.exp(-r / 60)


def chase(t: float):
    """Stripes going up and across, slowly."""
    import numpy as np
    *_, ax, ay, _ = _wall()
    return 0.5 + 0.5 * np.sin((ax * 0.7 + ay) * 0.42 - t * 1.5)


def ground(t: float = 2.0, level: float = 1.0):
    """The wall ticking over: brighter round the edges, and quiet where there is writing."""
    import numpy as np
    *_, ax, ay, rnd = _wall()
    far = np.clip(np.hypot(ax / 32, ay / 18), 0, 1.3)
    s = chase(t)
    lit = (0.05 + 0.62 * s ** 3 * (0.22 + 0.78 * far ** 2)) * level + 0.35 * level * (np.sin(t * 2 + rnd * 40) > 0.985)
    return lamps(lit, (np.sin(ax * 0.10 + t * 0.4) > 0.25).astype(np.float32))


# ---------------------------------------------------------------- the bow tie
@lru_cache(maxsize=1)
def _halo():
    import numpy as np
    from PIL import Image
    y, x = np.mgrid[-32:33, -32:33].astype(np.float32) / 32
    a = np.zeros((65, 65, 4), np.uint8)
    a[..., :3], a[..., 3] = (255, 236, 150), np.clip(1 - np.hypot(x, y), 0, 1) ** 2 * 170
    return Image.fromarray(a, "RGBA")


def _wing(side: int):
    """One half of the bow, its outline: in units of its height."""
    pts = []
    for i in range(25):                     # out along the top, round, and back underneath
        u = i / 24
        pts.append((0.16 + 1.52 * u, -(0.20 + 0.74 * math.sin(u * math.pi / 2) ** 1.5)))
    for i in range(1, 12):
        v = i / 12
        pts.append((1.68 - 0.13 * math.sin(v * math.pi), -0.94 + 1.88 * v))
    pts += [(x, -y) for x, y in reversed(pts[:25])]
    return [(side * x, y) for x, y in pts]


@lru_cache(maxsize=24)
def _bow(size: int, phase: int, lit: int = 99):
    """The bow tie, `size` from its middle to its top, with every third lamp out."""
    from PIL import Image, ImageDraw
    o, s = 2, size * 2
    w, h = int(size * 3.8), int(size * 2.4)
    im = Image.new("RGBA", (w * o, h * o), (0, 0, 0, 0))
    d, cx, cy = ImageDraw.Draw(im), w * o / 2, h * o / 2
    n, halo = 0, _halo().resize((max(3, int(s * 0.34)),) * 2)
    for side in (-1, 1):
        pts = _wing(side)
        to = lambda k: [(cx + s * (side * 0.95 + (x - side * 0.95) * k), cy + s * y * k) for x, y in pts]
        d.polygon(to(1.04), fill=(8, 20, 10, 255))
        d.polygon(to(0.98), fill=(46, 126, 38, 255))
        d.polygon(to(0.80), fill=(126, 204, 44, 255))
        for a in (-0.34, 0.0, 0.34):        # the folds
            d.polygon([(cx + side * s * 0.2, cy + s * a * 0.3), (cx + side * s * 1.15, cy + s * (a * 1.35 - 0.05)), (cx + side * s * 1.15, cy + s * (a * 1.35 + 0.05))], fill=(74, 158, 40, 255))
        edge_ = to(0.89)
        length = [math.dist(edge_[i], edge_[(i + 1) % len(edge_)]) for i in range(len(edge_))]
        total, count = sum(length), 18
        for j in range(count):
            want, i = total * j / count, 0
            while want > length[i]:
                want -= length[i]
                i += 1
            a, b, f = edge_[i], edge_[(i + 1) % len(edge_)], want / length[i]
            x, y, r = a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, s * 0.052
            on = n < lit and (n + phase) % 3 != 0
            if on and x > halo.width and y > 0:
                im.alpha_composite(halo, (max(0, int(x - halo.width / 2)), max(0, int(y - halo.height / 2))))
            d.ellipse([x - r, y - r, x + r, y + r], fill=((255, 252, 224) if on else (166, 126, 46)) + (255,))
            n += 1
    r = s * 0.40
    d.ellipse([cx - r * 1.08, cy - r * 1.08, cx + r * 1.08, cy + r * 1.08], fill=(8, 20, 10, 255))
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(20, 58, 24, 255))
    im = im.resize((w, h), Image.LANCZOS)
    st = star(max(8, round(size * 0.80)), 1.35, of="limelight")
    im.alpha_composite(st, ((w - st.width) // 2, (h - st.height) // 2))
    return im


def put(c, im, x: float, y: float):
    x, y = round(x - im.width / 2), round(y - im.height / 2)
    l, u = max(0, -x), max(0, -y)
    if l < im.width and u < im.height and x < c.width and y < c.height:
        c.alpha_composite(im.crop((l, u, im.width, im.height)), (x + l, y + u))


def mark(size: float, cx: float, cy: float, k: float = 1.0, t: float = 0.0, glint=None, box=(W, H)):
    """The bow tie, `size` from its middle to its top, with PiDiffusion's star for a
    knot. It spins on as `k` goes to 1, and the lamps round it chase."""
    from PIL import Image
    im = Image.new("RGBA", box, (0, 0, 0, 0))
    if k <= 0.01:
        return im
    e = min(1.0, k)
    b = _bow(max(4, round(size)), int(t * 8) % 3)
    turn = (1 - e) * 560 + max(0.0, k - 1) * 140 + (5 * math.sin(glint * math.pi * 6) * (1 - glint) if glint is not None else 0)
    if e < 1:
        g = 0.15 + 0.85 * e
        b = b.resize((max(1, round(b.width * g)), max(1, round(b.height * g))), Image.BILINEAR)
    if abs(turn) > 0.05:
        b = b.rotate(turn, Image.BICUBIC, expand=True)
    put(im, b, cx, cy)
    return im


EXTENT = (-1.82, -1.06, 1.82, 1.06)


# ------------------------------------------------------------- the name in lights
@lru_cache(maxsize=256)
def _letter(ch: str, phase: int):
    """A letter as a sign-maker would do it: a deep case, a pale face, and lamps in it."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter
    f = font(236, FACE)
    b = f.getbbox(ch)
    w, h = b[2] - b[0] + 44, 264
    face = Image.new("L", (w, h), 0)
    ImageDraw.Draw(face).text((14 - b[0], -18), ch, font=f, fill=255)
    fat = face.filter(ImageFilter.MaxFilter(9))
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    for i in range(14, -1, -1):             # the case, going back into the wall
        im.paste((14 + i, 52 - i, 18, 255) if i else (8, 20, 10, 255), (0, 0), ImageChops.offset(fat, i, i) if i else fat)
    im.paste((255, 226, 130, 255), (0, 0), fat.filter(ImageFilter.MinFilter(3)))
    im.paste((226, 98, 16, 255), (0, 0), face)
    d, deep = ImageDraw.Draw(im), face.filter(ImageFilter.MinFilter(15))
    halo, n = _halo().resize((46, 46)), 0
    for j, y in enumerate(range(6, h, 19)):
        for x in range(8 + (j % 2) * 10, w, 20):
            if deep.getpixel((x, y)) > 128:
                on = phase == 3 or (n + phase) % 3 != 0     # 3: every one of them
                if on:
                    put(im, halo, x, y)
                r = 6.2
                d.ellipse([x - r, y - r, x + r, y + r], fill=((255, 252, 224) if on else (150, 58, 10)) + (255,))
                n += 1
    return im


def _set(name: str):
    """Every letter of the name: (it, the middle of where it goes, how far it leans)."""
    x, out = 0, []
    for ch in name.upper():
        if ch == " ":
            x += 80
            continue
        w = _letter(ch, 0).width - 34
        out.append((ch, x + w / 2))
        x += w
    return [(ch, m, (m - x / 2) / max(1, x / 2)) for ch, m in out], max(1, x)


@lru_cache(maxsize=12)
def title(name: str, phase: int = 0, shown: int = 99):
    """The name over an arch, `shown` letters of it."""
    from PIL import Image
    parts, wide = _set(name)
    bend = min(96, wide * 0.075)
    im = Image.new("RGBA", (round(wide) + 100, 290 + round(bend)), (0, 0, 0, 0))
    for i, (ch, m, u) in enumerate(parts):
        if i < shown:
            put(im, _letter(ch, phase).rotate(-u * 9 * min(1, wide / 900), Image.BICUBIC, expand=True), m + 50, 145 + bend * u * u)
    return im


def line(kind: str, px: int = 52):
    s = spaced(kind.upper(), font(px, FACE), PALE, 7)
    return strap(s.crop(s.getbbox()), kind, tall=2.4, of="limelight")


def words(name: str, kind: str):
    from PIL import Image
    big = title(name)
    big = big.crop(big.getbbox())
    small = line(kind, 78) if kind else None
    wide = max(big.width, small.width if small else 0)
    im = Image.new("RGBA", (wide, big.height + (10 + small.height if small else 0)), (0, 0, 0, 0))
    im.alpha_composite(big, ((wide - big.width) // 2, 0))
    if small:
        im.alpha_composite(small, ((wide - small.width) // 2, big.height + 10))
    return im
