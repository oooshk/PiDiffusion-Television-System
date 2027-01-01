"""Matinee, for films: the view from the back row of a picture house, with an odd lot
in front of you. Its mark is a reel of film. Made up, and drawn entirely by this file."""
from __future__ import annotations

import math
from functools import lru_cache

from ..badge import star, strap
from ..channel_coast.art import H, KIND, W, ease, font, ramp, spaced

NAME = "MATINEE"
FACE = "BebasNeue-Regular.ttf"
PALE, GOLD, SECOND, DARK = (250, 240, 216), (238, 188, 92), (150, 30, 38), (14, 8, 10)
BANDS = ((40, 14, 16), (92, 20, 26), (150, 30, 38), (150, 104, 44), (238, 188, 92), (255, 236, 184))


def edge(y, t):
    """The holes down the side of a film."""
    import numpy as np
    return 34 * ((y / 48 + t * 0.8) % 1 < 0.5).astype(np.float32)


# ---------------------------------------------------------------- the house
@lru_cache(maxsize=2)
def _house():
    import numpy as np
    x = np.linspace(-1, 1, W)[None, :].astype(np.float32)
    y = np.linspace(0, 1, H)[:, None].astype(np.float32)
    fold = 0.5 + 0.5 * np.sin(x * 74 + 0.8 * np.sin(x * 23))
    return x, y, fold, np.random.default_rng(3).normal(0, 1.2, (H, W, 1)).astype(np.float32)


SCREEN = (640, 292)                         # its middle


def _size(wide: float):
    """The screen, from the old shape (0) to the wide one (1)."""
    return 560 + 560 * wide, 420 + 40 * wide


# Who is in tonight: where they sit, how big, what is on their head, and when they go.
_HOUSE = ((60, 1.10, "", 31), (178, 0.94, "bun", 24), (300, 1.04, "topper", 38), (432, 0.90, "", 28), (548, 1.02, "curls", 34),
          (662, 0.78, "cat", 99), (780, 1.06, "", 21), (900, 0.96, "bobble", 41), (1026, 1.12, "beehive", 26), (1150, 0.92, "", 36), (1254, 1.04, "bun", 30))


@lru_cache(maxsize=16)
def _head(what: str, size: int):
    from PIL import Image, ImageDraw
    o, r = 2, size * 2 * 0.40
    w, h = int(size * 2.6) * o, int(size * 3.3) * o
    im = Image.new("RGBA", (w, h), (8, 4, 6, 0))
    d, c, y = ImageDraw.Draw(im), w / 2, h * 0.52
    ink = (8, 4, 6, 255)
    e = lambda x0, y0, a, b: d.ellipse([x0 - a, y0 - b, x0 + a, y0 + b], fill=ink)
    if what == "cat":                       # nobody has asked it to leave
        e(c, y + r * 0.5, r * 0.95, r * 0.80)
        for s in (-1, 1):
            d.polygon([(c + s * r * 0.92, y - r * 0.75), (c + s * r * 0.95, y + r * 0.4), (c + s * r * 0.12, y - r * 0.1)], fill=ink)
        e(c, h + r * 0.2, r * 1.5, r * 1.6)
    else:
        e(c, y, r * 0.86, r * 1.05)
        d.rectangle([c - r * 0.4, y, c + r * 0.4, h], fill=ink)
        e(c, h + r * 0.75, r * 2.1, r * 1.9)
        for s in (-1, 1):
            e(c + s * r * 0.88, y + r * 0.1, r * 0.18, r * 0.28)
    if what == "topper":
        d.rectangle([c - r * 0.80, y - r * 2.7, c + r * 0.80, y - r * 0.5], fill=ink)
        d.rounded_rectangle([c - r * 1.4, y - r * 0.80, c + r * 1.4, y - r * 0.55], r * 0.1, fill=ink)
    elif what == "bun":
        e(c, y - r * 1.25, r * 0.50, r * 0.46)
    elif what == "curls":
        for i in range(11):
            a = math.pi * (0.95 + i * 0.11)
            e(c + r * 1.02 * math.cos(a), y + r * 1.05 * math.sin(a), r * 0.36, r * 0.36)
    elif what == "bobble":
        e(c, y - r * 0.35, r * 0.95, r * 0.95)
        e(c, y - r * 1.42, r * 0.34, r * 0.34)
    elif what == "beehive":
        e(c, y - r * 0.85, r * 0.92, r * 1.55)
    return im.resize((w // o, h // o), Image.LANCZOS)


def house(t: float, level: float = 1.0, wide: float = 1.0, picture=None, going: float = 0.0, jump: float = 0.0):
    """The room by the light of its screen, which has `picture` on it. `going`: seconds
    into the end of the evening, when they get up and leave; `jump`: how startled they are."""
    import numpy as np
    from PIL import Image
    x, y, fold, grain = _house()
    sw, sh = _size(wide)
    dx = np.clip(np.abs(x) * W / 2 - sw / 2, 0, None) / 330
    dy = np.clip(np.abs(y * H - SCREEN[1]) - sh / 2, 0, None) / 210
    spill = np.exp(-(dx + dy) * 1.5)
    a = (0.05 + 0.74 * level * spill * (0.35 + 0.65 * fold))[..., None] * np.array((176, 30, 40), np.float32)
    top = (np.exp(-((y * H - (SCREEN[1] - sh / 2 - 20)) / 26) ** 2) * (0.6 + 0.4 * np.sin(x * 60)) * np.exp(-(np.clip(np.abs(x) * W / 2 - sw / 2, 0, None) / 60)))
    a = a + (top * 0.55 * level)[..., None] * np.array(GOLD, np.float32) * 0.6
    c = Image.fromarray(np.clip(a + grain, 0, 255).astype(np.uint8)).convert("RGBA")
    if picture is not None:
        p = picture.resize((round(sw), round(sh)), Image.BILINEAR) if picture.size != (round(sw), round(sh)) else picture
        c.paste(p.convert("RGBA"), (round(SCREEN[0] - sw / 2), round(SCREEN[1] - sh / 2)))
    # The beam overhead, with the dust in it.
    half = 0.02 + (sw / W) * np.clip(y * H / (SCREEN[1] - sh / 2 + 60), 0, 1)
    cone = np.clip(1 - np.abs(x) / half, 0, 1) ** 0.5 * np.clip(1 - y / 0.42, 0, 1) * 34 * level
    b = np.asarray(c).astype(np.float32)
    b[..., :3] += cone[..., None] * np.array((1.0, 0.92, 0.74), np.float32)
    c = Image.fromarray(np.clip(b, 0, 255).astype(np.uint8), "RGBA")
    crowd(c, t, going, jump)
    return c


def crowd(c, t: float, going: float = 0.0, jump: float = 0.0, low: float = 0.0):
    for i, (px, size, what, leaves) in enumerate(_HOUSE):
        up = max(0.0, going - leaves)
        im = _head(what, round(96 * size))
        lift = -26 * min(1.0, up * 2) + max(0.0, up - 0.5) * 70
        px += (-1 if px < W / 2 else 1) * max(0.0, up - 0.4) * 190
        yy = H - im.height * 0.72 + low + lift + 2.5 * math.sin(t * (0.7 + 0.13 * i) + i * 2) - jump * (14 + 10 * math.sin(i * 5))
        xx = px - im.width / 2 + 3 * math.sin(t * 0.5 + i)
        if yy < H and -im.width < xx < W:
            put(c, im, round(xx) + im.width / 2, round(yy) + im.height / 2)


def ground(t: float = 2.0, level: float = 1.0):
    """The house with a plain screen: what the cards are written on."""
    return house(t, 0.25 + 0.75 * level, 1.0, _rays(t, level))


@lru_cache(maxsize=2)
def _fan():
    import numpy as np
    y, x = np.mgrid[0:230, 0:560].astype(np.float32)
    x, y = (x - 280) / 280, (y - 250) / 230
    return np.arctan2(y, x), np.hypot(x * 0.8, y)


def _rays(t: float, level: float = 1.0):
    """Gold rays behind the title, turning."""
    import numpy as np
    from PIL import Image
    a, r = _fan()
    ray = np.clip(np.sin((a + t * 0.05) * 16) * 6 + 0.5, 0, 1)
    lit = (np.exp(-r * 1.5) * (0.62 + 0.38 * ray))[..., None] * level
    p = lit * np.array((250, 158, 60), np.float32) + (lit ** 3) * np.array((60, 70, 60), np.float32) + np.array((20, 8, 8), np.float32)
    return Image.fromarray(np.clip(p, 0, 255).astype(np.uint8)).resize(tuple(map(round, _size(1.0))), Image.BICUBIC)


def leader(t: float, n: int, k: float):
    """The end of the leader: `n` in its circle (0: not there yet), and the hand `k` of the way round."""
    import random
    from PIL import Image, ImageDraw
    r = random.Random(int(t * 25))
    im = Image.new("RGB", (560, 420), (112, 106, 94) if n else (16, 15, 14))
    d = ImageDraw.Draw(im)
    if not n:                               # nothing yet but the dust on it
        for _ in range(5):
            q, w = r.uniform(0, 560), r.uniform(0, 420)
            d.ellipse([q - 2, w - 2, q + 2, w + 2], fill=(90, 86, 76))
        return im
    x, y = 280 + r.uniform(-2, 2), 210 + r.uniform(-2.5, 2.5)
    d.pieslice([x - 420, y - 420, x + 420, y + 420], -90, -90 + 360 * k, fill=(84, 79, 70))
    ink = (34, 30, 28)
    d.line([x, 0, x, 420], fill=ink, width=2)
    d.line([0, y, 560, y], fill=ink, width=2)
    a = math.radians(360 * k - 90)
    d.line([x, y, x + 420 * math.cos(a), y + 420 * math.sin(a)], fill=ink, width=3)
    for q in (176, 156):
        d.ellipse([x - q, y - q, x + q, y + q], outline=(214, 206, 188), width=5)
    d.text((x, y + 8), str(n), font=font(300, FACE), fill=ink, anchor="mm")
    for _ in range(3):                                      # it has been round the circuit
        q = r.uniform(0, 560)
        d.line([q, 0, q + r.uniform(-5, 5), 420], fill=(190, 184, 168) if r.random() < 0.6 else ink, width=1)
    for _ in range(7):
        q, w, s = r.uniform(0, 560), r.uniform(0, 420), r.uniform(1, 4)
        d.ellipse([q - s, w - s, q + s, w + s], fill=ink)
    if n == 1 and 0.3 < k < 0.62:                           # the mark that says change over
        s = star(64, 1.4, of="matinee")
        im.paste(s, (470, 22), s)
    return im


# ---------------------------------------------------------------- the mark
@lru_cache(maxsize=6)
def _reel(r: int):
    """A full reel, `r` in radius, before it is turned."""
    from PIL import Image, ImageDraw
    o = 2
    n = r * 2 * o
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d, c, s = ImageDraw.Draw(im), n / 2, r * o
    disc = lambda x, y, q, f: d.ellipse([x - q, y - q, x + q, y + q], fill=f)
    disc(c, c, s - 1, (146, 96, 34, 255))
    disc(c, c, s * 0.965, GOLD + (255,))
    disc(c, c, s * 0.90, (255, 226, 150, 255))
    disc(c, c, s * 0.87, (226, 168, 70, 255))
    for i in range(5):
        a = i * math.tau / 5 - math.pi / 2
        x, y = c + s * 0.56 * math.cos(a), c + s * 0.56 * math.sin(a)
        disc(x, y, s * 0.262, (146, 96, 34, 255))
        disc(x, y, s * 0.235, (46, 20, 18, 255))
        d.arc([x - s * 0.15, y - s * 0.15, x + s * 0.15, y + s * 0.15], 200, 300, fill=(96, 48, 40, 255), width=int(s * 0.03))
    return im.resize((2 * r, 2 * r), Image.LANCZOS)


def mark(size: float, cx: float, cy: float, k: float = 1.0, t: float = 0.0, glint=None, box=(W, H)):
    """The reel, `size` in radius, with its film running out behind it and PiDiffusion's
    star for a hub. It rolls in from the left as `k` goes to 1."""
    import numpy as np
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", box, (0, 0, 0, 0))
    if k <= 0.01:
        return im
    o, e = 2, min(1.0, k) + max(0.0, k - 1) * 0.6
    x = cx - (1 - e) * (cx + size * 1.2)
    film = Image.new("RGBA", (box[0] * o, box[1] * o), (0, 0, 0, 0))
    d = ImageDraw.Draw(film)
    s, wide = size * o, size * o * 0.36
    u = np.linspace(0, 1, 60) * max(0.0, min(1.0, (k - 0.3) / 0.7)) * 1.30
    px = x * o + u * s * 1.25
    py = cy * o + s * (0.80 - 0.10 * np.sin(u * 4.4 + t * 1.3)) + u * 0
    if u[-1] > 0.05:
        d.polygon([(a, b - wide / 2) for a, b in zip(px, py)] + [(a, b + wide / 2) for a, b in reversed(list(zip(px, py)))], fill=(46, 20, 18, 255))
        for a, b in zip(px[3::4], py[3::4]):                # its holes
            for side in (-1, 1):
                d.rectangle([a - s * 0.028, b + side * wide * 0.37 - s * 0.026, a + s * 0.028, b + side * wide * 0.37 + s * 0.026], fill=PALE + (255,))
        for a, b, a1, b1 in list(zip(px[1::8], py[1::8], px[7::8], py[7::8])):
            d.polygon([(a, b - wide * 0.23), (a1, b1 - wide * 0.23), (a1, b1 + wide * 0.23), (a, b + wide * 0.23)], fill=GOLD + (255,))
    im.alpha_composite(film.resize(box, Image.LANCZOS))
    r = max(4, round(size))
    turned = _reel(r).rotate(-math.degrees((x - cx) / size) - t * 14, Image.BICUBIC)
    if glint is not None:
        w = np.arange(2 * r)[None, :] + np.arange(2 * r)[:, None] * 0.5
        g = np.exp(-((w - glint * 3 * r) / (0.22 * r)) ** 2)[..., None] * 0.75
        q = np.asarray(turned).astype(np.float32)
        q[..., :3] += (255 - q[..., :3]) * g
        turned = Image.fromarray(q.astype(np.uint8), "RGBA")
    put(im, turned, x, cy)
    put(im, star(max(8, round(size * 0.74)), 1.25, of="matinee"), x, cy)
    return im


def put(c, im, x: float, y: float):
    """Laid on with its middle there, whatever hangs over the side."""
    x, y = round(x - im.width / 2), round(y - im.height / 2)
    l, u = max(0, -x), max(0, -y)
    if l < im.width and u < im.height and x < c.width and y < c.height:
        c.alpha_composite(im.crop((l, u, im.width, im.height)), (x + l, y + u))


EXTENT = (-1.0, -1.0, 1.62, 1.08)


def _metal(im):
    """Lettering turned to gold: light at the top, a dark line across the middle."""
    import numpy as np
    from PIL import Image
    v = np.linspace(0, 1, im.height)
    stops = ((0, (255, 248, 214)), (0.42, (244, 196, 96)), (0.50, (150, 92, 28)), (0.56, (226, 160, 64)), (1, (255, 230, 160)))
    rgb = np.stack([np.interp(v, [s for s, _ in stops], [c[i] for _, c in stops]) for i in range(3)], 1)
    a = np.zeros((im.height, im.width, 4), np.uint8)
    a[..., :3], a[..., 3] = rgb[:, None, :], np.asarray(im.getchannel("A"))
    return Image.fromarray(a, "RGBA")


def words(name: str, kind: str):
    """The name in gold and its line, on nothing."""
    from PIL import Image
    big = spaced(name.upper(), font(190, FACE), PALE, 22)
    big = _metal(big.crop(big.getbbox()))
    small = spaced(kind.upper(), font(54, FACE), PALE, 11) if kind else None
    small = small and strap(small.crop(small.getbbox()), kind, tall=2.4, of="matinee")
    wide = max(big.width, small.width if small else 0)
    im = Image.new("RGBA", (wide, big.height + (18 + small.height if small else 0)), (0, 0, 0, 0))
    im.alpha_composite(big, ((wide - big.width) // 2, 0))
    if small:
        im.alpha_composite(small, ((wide - small.width) // 2, big.height + 18))
    return im
