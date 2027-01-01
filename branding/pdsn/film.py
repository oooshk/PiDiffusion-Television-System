"""PDSN's films. The titles are what its news begins with (newsroom/): a sport to each
phrase of the tune, the globe nearer with every drum, and the letters on the finish."""
from __future__ import annotations

import math
from functools import lru_cache

from .. import kit
from ..channel_coast.art import H, W, ease, faded, ramp
from ..pdnn.film import flash, put
from . import art
from .music import CLOSE, FILL, FINISH, HITS, LAND, LANDS, LAST, ROLL

STAB = FINISH                                   # the newsroom's pages look for the letters there
SHOWN = 9.6                                     # when the ident has everything in place
INK, CREAM = (20, 24, 30), (248, 248, 242)


# ---------------------------------------------- little pictures, drawn large and shrunk
def _ball(n, colour):
    import numpy as np
    from PIL import Image
    y, x = np.mgrid[0:n, 0:n].astype(float)
    x, y = (x - n / 2) / (n / 2 - 1), (y - n / 2) / (n / 2 - 1)
    r = np.hypot(x, y)
    z = np.sqrt(np.clip(1 - r * r, 0, 1))
    lit = np.clip(0.25 + 0.85 * (z * 0.7 - x * 0.4 - y * 0.5), 0.1, 1.15)[..., None]
    shine = np.exp(-((x + 0.35) ** 2 + (y + 0.42) ** 2) / 0.022)[..., None] * 230
    return Image.fromarray(np.dstack([np.array(colour) * lit + shine, np.clip((1 - r) * n / 2, 0, 1) * 255]).clip(0, 255).astype(np.uint8), "RGBA")


def _football(im, d):
    import numpy as np
    from PIL import Image
    n = 560
    y, x = (np.mgrid[0:n, 0:n] - n / 2) / (n / 2 - 1)
    z = np.sqrt(np.clip(1 - x * x - y * y, 0, 1))
    p = np.stack([x, y, z], -1)
    g = (1 + 5 ** 0.5) / 2
    spots = np.array([(0, a, b * g) for a in (-1, 1) for b in (-1, 1)] + [(a, b * g, 0) for a in (-1, 1) for b in (-1, 1)] + [(a * g, 0, b) for a in (-1, 1) for b in (-1, 1)], float)
    spots /= np.linalg.norm(spots, axis=1, keepdims=True)
    c, s = math.cos(0.5), math.sin(0.5)
    spots = spots @ np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]]) @ np.array([[1, 0, 0], [0, math.cos(0.35), -math.sin(0.35)], [0, math.sin(0.35), math.cos(0.35)]])
    near = np.sort(p @ spots.T, axis=-1)
    dark = (near[..., -1] > 0.935) | ((near[..., -1] - near[..., -2] < 0.022) & (near[..., -1] < 0.94))      # its twelve black panels, and the seams
    lit = np.clip(0.30 + 0.85 * (z * 0.7 - x * 0.4 - y * 0.5), 0.15, 1.1)[..., None]
    rgb = np.where(dark[..., None], np.array(INK, float), np.array(CREAM, float)) * lit
    im.alpha_composite(Image.fromarray(np.dstack([rgb, np.clip((1 - np.hypot(x, y)) * n / 2, 0, 1) * 255]).clip(0, 255).astype(np.uint8), "RGBA"), (200, 40))


def _cricket(im, d):
    wood, pale = (226, 184, 110, 255), (250, 222, 160, 255)
    for x in (330, 455, 580):
        d.rounded_rectangle([x, 90, x + 50, 600], 20, fill=wood)
        d.rectangle([x + 8, 104, x + 20, 592], fill=pale)
    for x in (338, 466):
        d.rounded_rectangle([x, 62, x + 150, 92], 14, fill=pale)
    b = _ball(230, (190, 24, 34))
    im.alpha_composite(b, (610, 340))
    for k in (-9, 9):
        d.arc([610 + 60 + k, 340 - 20, 610 + 300 + k, 340 + 250], 115, 245, fill=(250, 232, 210, 255), width=5)


def _flag(im, d):
    d.line([170, 30, 170, 630], fill=(200, 206, 214, 255), width=22)
    q, wave = 62, lambda x: 28 * math.sin((x - 180) / 95)                 # noqa: E731
    for i in range(10):
        for j in range(6):
            x = 180 + i * q
            s = 1 - 0.18 * math.sin((x - 180) / 95 + 0.6)
            d.polygon([(x, 50 + j * q + wave(x)), (x + q, 50 + j * q + wave(x + q)), (x + q, 50 + (j + 1) * q + wave(x + q)), (x, 50 + (j + 1) * q + wave(x))],
                      fill=tuple(int(min(255, v * s)) for v in ((18, 20, 24) if (i + j) % 2 == 0 else (238, 242, 246))) + (255,))


def _snooker(im, d):
    for x, y, c in ((210, 60, (206, 20, 30)), (480, 60, (206, 20, 30)), (345, 290, (206, 20, 30)), (615, 290, (20, 20, 26)), (75, 290, (250, 206, 40))):
        im.alpha_composite(_ball(266, c), (x, y))


def _darts(im, d):
    cx, cy, red, green = 480, 320, (206, 24, 34), (0, 140, 80)
    d.ellipse([cx - 310, cy - 310, cx + 310, cy + 310], fill=(18, 20, 22, 255))
    for r, a, b in ((262, red, green), (240, (24, 26, 28), (240, 228, 200)), (158, red, green), (138, (24, 26, 28), (240, 228, 200))):
        for i in range(20):
            d.pieslice([cx - r, cy - r, cx + r, cy + r], -99 + i * 18, -81 + i * 18, fill=(a if i % 2 == 0 else b) + (255,))
    for r, c in ((32, green), (15, red)):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=c + (255,))
    d.line([cx, cy, cx + 190, cy - 92], fill=(200, 206, 214, 255), width=9)
    d.line([cx + 110, cy - 53, cx + 220, cy - 106], fill=(222, 180, 70, 255), width=20)
    d.polygon([(cx + 205, cy - 99), (cx + 300, cy - 205), (cx + 345, cy - 170), (cx + 345, cy - 120), (cx + 300, cy - 110)], fill=art.ORANGE + (255,))


def _watch(im, d):
    cx, cy = 480, 360
    d.rounded_rectangle([cx - 34, 20, cx + 34, 110], 12, fill=(210, 216, 224, 255))
    for r, c in ((272, (206, 212, 220)), (236, CREAM)):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=c + (255,))
    for i in range(60):
        a, k = math.radians(i * 6), 34 if i % 5 == 0 else 16
        d.line([cx + 226 * math.sin(a), cy - 226 * math.cos(a), cx + (226 - k) * math.sin(a), cy - (226 - k) * math.cos(a)], fill=INK + (255,), width=8 if i % 5 == 0 else 4)
    a = math.radians(48)
    d.line([cx - 50 * math.sin(a), cy + 50 * math.cos(a), cx + 200 * math.sin(a), cy - 200 * math.cos(a)], fill=art.ORANGE + (255,), width=14)
    d.ellipse([cx - 22, cy - 22, cx + 22, cy + 22], fill=INK + (255,))


# when each comes, and goes; its word and its picture, and the side it comes from
CUES = ((0.76, 1.74, "FOOTBALL", _football, 1), (1.74, 2.71, "CRICKET", _cricket, -1), (2.71, 3.93, "RACING", _flag, 1),
        (5.15, 6.12, "SNOOKER", _snooker, -1), (6.12, 7.10, "DARTS", _darts, 1), (7.10, 8.56, "RESULTS", _watch, -1))
DRUMS = (3.93, 4.05, 4.17, 4.30, 4.42, 4.54, 4.66)


@lru_cache(maxsize=8)
def _picture(draw):
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (960, 640), (0, 0, 0, 0))
    draw(im, ImageDraw.Draw(im))
    return im.resize((480, 320), Image.LANCZOS)


@lru_cache(maxsize=1)
def _lanes():
    import random
    r = random.Random(3)
    return [(r.randint(20, 700), r.randint(220, 620), r.uniform(1500, 2900), r.random(), r.randint(5, 14), art.ORANGE if i % 3 else art.GOLD) for i in range(15)]


def _rush(c, t: float, k: float) -> None:
    for y, long, speed, at, tall, colour in _lanes():
        put(c, faded(art.stripe(long, tall, colour), 0.62 * k), ((at * 3000 + t * speed) % 3000) - 900, y)


def _globe(c, n: float, turn: float, cx: float, cy: float) -> None:
    from PIL import Image
    g, k = art.globe(330, turn), max(0.02, n / 330)
    if k != 1:
        g = g.resize((max(2, round(g.width * k)), max(2, round(g.height * k))), Image.LANCZOS)
    put(c, g, cx - g.width / 2, cy - g.height / 2)


def _stripes(c, ks) -> None:
    for k, (down, long) in zip(ks, art.STRIPES):
        if k > 0:
            s = art.stripe(long, 14)
            put(c, s, 498 - long - (1 - k) * 700, 112 + down / 0.30 * 50)


@lru_cache(maxsize=4)
def _name(name: str, kind: str):
    """The letters, and what goes under them; as wide as there is room for."""
    im, top = art.words(name, kind), art.title(name)
    k = min(1.0, 980 / im.width, 250 / im.height)
    im = im if k == 1 else im.resize((round(im.width * k), round(im.height * k)))
    first = min(im.height, round(top.crop(top.getbbox()).height * k) + 4)
    return im, first


def _letters(c, ks, under: float, name: str, kind: str) -> None:
    im, first = _name(name, kind)
    x, y = W / 2 - im.width / 2, 538 - im.height / 2
    for i, k in enumerate(ks):
        if k > 0:
            part = im.crop((im.width * i // 4, 0, im.width * (i + 1) // 4, first))
            put(c, faded(part, min(1, k * 1.5)), x + im.width * i // 4, y + (1 - k) * 200)
    if under > 0 and im.height > first:
        put(c, im.crop((0, first, max(1, round(im.width * under)), im.height)), x, y + first)


def _finish(c, t: float, name: str, kind: str) -> None:
    """From the roll on the drums to the end: the globe comes up, and the letters land."""
    k = ease(ramp(t, ROLL, FINISH - 0.5))
    _stripes(c, [ease(ramp(t, FINISH - 0.04 + i * 0.03, FINISH + 0.16 + i * 0.03)) for i in range(5)])
    _globe(c, 40 + 290 * k, -8 + (t - FINISH) * (14 if t > FINISH else 60), W / 2, 222 + 110 * (1 - k))
    _letters(c, [ease(ramp(t, FINISH - 0.6 + i * 0.12, FINISH - 0.47 + i * 0.12)) for i in range(4)], ease(ramp(t, FINISH, FINISH + 0.7)), name, kind)


def titles(t, name=art.NAME, kind=art.KIND):
    from PIL import Image
    c = art.ground()
    if t >= ROLL:
        _finish(c, t, name, kind)
    else:
        _rush(c, t, ease(ramp(t, 0.2, 0.7)))
        if t < CUES[0][0]:
            _globe(c, 60 + 900 * ramp(t, 0.05, 0.76) ** 3, -60 + t * 90, W / 2, 330)
        if DRUMS[0] <= t < CUES[3][0]:                  # nearer on every beat
            n = sum(t >= q for q in DRUMS)
            _globe(c, 150 + n * 46, -90 + n * 26 + (t - DRUMS[0]) * 10, W / 2, 350)
        for a, b, text, draw, s in CUES:
            if a - 0.1 < t < b + 0.02:
                i, o, im, w = ease(ramp(t, a - 0.10, a + 0.06)), ramp(t, b - 0.14, b + 0.02) ** 2, _picture(draw), art.big(text)
                z = 1 + 0.10 * max(0, 1 - abs(t - a) / 0.2) if t >= a else 1
                im = im if z == 1 else im.resize((round(im.width * z), round(im.height * z)), Image.LANCZOS)
                put(c, im, W / 2 - im.width / 2 - s * (1 - i) * 1100 + s * o * 1200, 240 - im.height / 2)
                put(c, w, W / 2 - w.width / 2 + s * (1 - i) * 1300 - s * o * 1400 - s * (t - a) * 24, 530 - w.height / 2)
    return kit._dipped(flash(c, t, (CUES[0][0], 0.35), (FINISH, 0.6)), ramp(t, 0, 0.08))


def hit(t, name=art.NAME, kind=art.KIND):
    return titles(FINISH - 0.62 + t, name, kind)


def ident(t, name=art.NAME, kind=art.KIND):
    """A letter as large as the screen to each great hit, a stripe to each drum, and the globe home."""
    from PIL import Image
    c, big = art.ground(), name.upper()[:4] if art.lettered(name) else ""
    for i, (a, ch) in enumerate(zip(HITS, big)):
        b = HITS[i + 1] if i + 1 < len(big) else 4.9
        if a - 0.08 <= t < b:
            q = ease(ramp(t, a - 0.08, a + 0.06))
            im, z = _great(ch, i < len(big) / 2), (1.9 - 0.9 * q) * (1 + 0.035 * (t - a))
            im = im.resize((round(im.width * z), round(im.height * z)), Image.BICUBIC)
            put(c, faded(im, min(1, q * 1.3) * (1 - ramp(t, 4.6, 4.9))), W / 2 - im.width / 2, H / 2 - im.height / 2)
    _stripes(c, [ease(ramp(t, a - 0.1, a + 0.08)) for a in FILL])
    if t > 4.7:
        k = ease(ramp(t, 4.7, 6.4))
        _globe(c, 30 + 300 * k, -8 + (t - LAND) * (14 if t > LAND else 55), W / 2 - (1 - k) * 560, 222)
        _letters(c, [ease(ramp(t, a - 0.12, a + 0.03)) for a in (6.20, 6.41, 6.62, 6.80)], ease(ramp(t, LAND + 0.1, LAND + 1.3)), name, kind)
    c = flash(c, t, *((a, 0.45) for a in HITS[:len(big)]), (LAND, 0.55), (LAST, 0.2))
    return kit._dipped(c, min(ramp(t, 0, 0.08), 1 - ramp(t, CLOSE - 0.55, CLOSE - 0.08)))


@lru_cache(maxsize=6)
def _great(letter: str, first: bool):
    return art.news.slabs(430, letter, (art.GREEN,) * 2 if first else (art.ORANGE,) * 2)


def short(t, name=art.NAME, kind=art.KIND):
    return kit._dipped(titles(FINISH - LANDS["short"] + min(t, 2.7), name, kind), min(ramp(t, 0, 0.2), 1 - ramp(t, 4.5, 4.95)))


FILMS = {**kit.films(art, LANDS), "ident": (ident, CLOSE), "short": (short, 5.0), "titles": (titles, 12.8), "hit": (hit, 4.96)}
