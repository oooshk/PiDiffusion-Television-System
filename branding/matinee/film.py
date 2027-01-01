"""Matinee's films. You are in the back row; the leader counts down; the screen goes wide."""
from __future__ import annotations

import math

from .. import kit
from ..channel_coast.art import H, W, ease, faded, font, ramp, spaced
from . import art
from .music import IDENT_LANDS

_MID = art.SCREEN[1]


def _streak(c, t: float, lands: float):
    """What a bright light does to an old lens."""
    import numpy as np
    from PIL import Image
    k = t - lands
    if not 0 <= k < 1.9:
        return c
    y = np.arange(H, dtype=np.float32)[:, None]
    x = np.arange(W, dtype=np.float32)[None, :]
    at = 640 + 300 * (k - 0.6)
    line = np.exp(-np.abs(y - _MID) / (3 + 5 * math.exp(-k * 3))) * np.exp(-((x - at) / 620) ** 2)
    spot = np.exp(-(((x - at) ** 2 + (y - _MID) ** 2) / 70 ** 2)) * 0.8
    a = np.asarray(c).astype(np.float32)
    a[..., :3] += ((line + spot) * math.exp(-k * 2.1))[..., None] * np.array((255, 214, 150), np.float32)
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8), "RGBA")


def _title(c, name: str, kind: str, k: float, shown: float, t: float, glint=None, gone: float = 0.0):
    """The reel on the left and the name beside it: a wide screen wants a wide title."""
    m = kit.mark_at(art, 300, _MID, 380, 330, k=k, t=t, glint=glint)
    c.alpha_composite(faded(m, 1 - gone))
    if shown > 0:
        w = kit._uncovered(kit.lettering(art, 610, 270, name, kind), shown)
        art.put(c, faded(w, 1 - gone), 822, _MID)
    return c


def _flash(im, k: float):
    from PIL import Image
    return im if k <= 0 else Image.blend(im, Image.new(im.mode, im.size, (255, 240, 208) if im.mode == "RGB" else (255, 240, 208, 255)), min(1.0, k))


def _whole(t: float, lands: float, name: str, kind: str, counts, last: float = 0.0):
    """Counting until `lands`, and then the title; at `last` the light catches it once more."""
    if t < lands:
        n, since = next(((n, t - at) for n, at in reversed(counts) if t >= at), (0, 0.0))
        lit = 0.42 if n else 0.10
        flick = 0.94 + 0.06 * math.sin(t * 151)
        blank = art.leader(t, n, min(1.0, since))
        return art.house(t, lit * flick, 0.0, blank)
    k = t - lands
    wide = ease(ramp(k, 0.0, 0.9))
    pic = _flash(art._rays(t, ease(ramp(k, 0, 0.5))), 1 - k / 0.5)
    c = art.house(t, 0.8 + 0.5 * math.exp(-k * 3), wide, pic, jump=math.exp(-k * 5) * abs(math.sin(k * 9)))
    on = ramp(k, 0.10, 0.95)
    glint = ramp(k, 1.9, 3.0)
    _title(c, name, kind, 1 - (1 - on) ** 2.4, ease(ramp(k, 0.55, 1.35)), t, glint if 0 < glint < 1 else None)
    c = _streak(_streak(c, t, lands + 0.1), t, last or 1e9)
    _corn(c, t - last if last else k)
    return c


def _corn(c, k: float):
    """Somebody has jumped and thrown their popcorn in the air."""
    import random
    from PIL import ImageDraw
    if not 0.05 < k < 1.6:
        return
    d, r = ImageDraw.Draw(c), random.Random(8)
    for _ in range(26):
        vx, vy, q = r.uniform(-120, 120), r.uniform(330, 560), k - 0.05
        x, y, s = 900 + vx * q, 650 - vy * q + 420 * q * q, r.uniform(4, 7)
        for dx, dy in ((-0.6, 0), (0.6, 0.1), (0, -0.6)):
            d.ellipse([x + s * dx - s, y + s * dy - s, x + s * dx + s, y + s * dy + s], fill=(252, 238, 196, 255))


# When things happen in the music (music.py): a count every other beat of the long one.
_COUNT = 2 * 60 / 123


def _billed(t: float, began: float, bill, flash: float = 1.0):
    """The screen goes wide at `began`, and on it is what the pictures are for: `bill`, [(when, word)], its last only an end."""
    k = t - began
    pic = _flash(art._rays(t, ease(ramp(k, 0, 0.5))), (1 - k / 0.5) * flash)
    c = art.house(t, 0.8 + 0.5 * math.exp(-k * 3), ease(ramp(k, 0.0, 0.7)), pic, jump=math.exp(-k * 5) * abs(math.sin(k * 9)) * flash)
    for (at, word), (gone, _) in zip(bill, bill[1:]):
        if at <= t < gone:
            w = art._metal(spaced(word, font(190, art.FACE), art.PALE, 16))
            big = 1 + 0.5 * (1 - ease(ramp(t, at, at + 0.14))) + 0.05 * (t - at)
            w = w.resize((round(w.width * big), round(w.height * big)))
            art.put(c, faded(w, ramp(t, at, at + 0.1)), 640, _MID)
    return _streak(c, t, began + 0.1)


def _named(t: float, title: float, last: float, name: str, kind: str):
    """The title, at `title`; at `last` the light catches it."""
    k = t - title
    c = art.house(t, 0.8 + 0.3 * math.exp(-k * 3), 1.0, art._rays(t, 1.0), jump=0.0)
    on, glint = ramp(k, 0.0, 0.85), ramp(k, 2.2, 3.3)
    _title(c, name, kind, 1 - (1 - on) ** 2.4, ease(ramp(k, 0.45, 1.25)), t, glint if 0 < glint < 1 else None)
    c = _streak(c, t, last)
    _corn(c, t - last)
    return c


def ident(t, name=art.NAME, kind=art.KIND):
    """What the pictures are for, two beats to each, and on the chord, the title. The short one counts it in."""
    beat, lands = 60 / 121.8, IDENT_LANDS
    c = _billed(t, 0.0, ((0.03, "ADVENTURE"), (0.03 + 2 * beat, "ROMANCE"), (0.03 + 4 * beat, "LAUGHTER"), (lands, ""))) if t < lands else _named(t, lands, lands, name, kind)
    return kit._dipped(c, min(ramp(t, 0, 0.12), 1 - ramp(t, 8.5, 8.95)))


_BILL = ((7.86, "ADVENTURE"), (8.83, "ROMANCE"), (9.81, "MYSTERY"), (10.78, "LAUGHTER"), (11.76, ""))


def countdown(t, name=art.NAME, kind=art.KIND):
    """The long one, before a big film: from seven, then what the pictures are for, then the title."""
    lands, title, last = 7.12, _BILL[-1][0], 16.11
    if t < lands:
        c = _whole(t, lands, name, kind, tuple((7 - i, 0.55 + i * _COUNT) for i in range(7)))
    elif t < title:
        c = _billed(t, lands, _BILL)
    else:
        c = _named(t, title, last, name, kind)
    return kit._dipped(c, min(ramp(t, 0, 0.12), 1 - ramp(t, 19.2, 19.9)))


def short(t, name=art.NAME, kind=art.KIND):
    return kit._dipped(_whole(t, 0.77, name, kind, ((1, 0.04),)), min(ramp(t, 0, 0.12), 1 - ramp(t, 4.5, 4.95)))


def out(t, name=art.NAME, kind=art.KIND):
    """The reel rolls through, and is gone: time for an ice cream."""
    k = ramp(t, 0.0, 0.62)
    c = art.house(t + 3, 0.9, 1.0, art._rays(t + 3, 0.9))
    x = 640 + 1100 * ease(ramp(t, 1.45, 2.15))
    away = max(0.0, t - 1.45)
    art.put(c, kit.mark_at(art, 640, _MID, 560, 380, k=1 - (1 - k) ** 2.4, t=t + away * 11), x, H / 2)
    return kit._dipped(c, min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))


def back(t, name=art.NAME, kind=art.KIND):
    """And here they are again, in their seats."""
    k = ramp(t, 0.0, 0.62)
    c = art.house(t + 3, 0.9, 1.0, art._rays(t + 3, 0.9))
    _title(c, name, kind, 1 - (1 - k) ** 2.4, ease(ramp(t, 0.35, 0.85)), t)
    return kit._dipped(_streak(c, t, 0.5), min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))


def goodnight(t, name=art.NAME, kind=art.KIND):
    """They get up one at a time and go home, all but one."""
    from PIL import Image
    down = 1 - 0.86 * ease(ramp(t, 6, 44))
    c = art.house(t, 0.9 * down, 1.0, Image.blend(Image.new("RGB", tuple(map(round, art._size(1.0))), (0, 0, 0)), art._rays(t, 0.9), down), going=t)
    gone = ease(ramp(t, 46, 53))
    c.alpha_composite(faded(kit.mark_at(art, 300, _MID, 380, 330, t=t * 0.5), 1 - gone))
    art.put(c, faded(kit.lettering(art, 610, 270, name, kind), 1 - ease(ramp(t, 15, 17))), 822, _MID)
    g = art._metal(spaced("GOODNIGHT", font(150, art.FACE), art.PALE, 14))
    art.put(c, faded(g, ease(ramp(t, 17.5, 19.5)) * (1 - gone)), 822, _MID)
    return kit._dipped(c, min(ramp(t, 0, 1.2), 1 - ease(ramp(t, 55, 63))))


FILMS = {"ident": (ident, 9.0), "short": (short, 5.0), "out": (out, 2.4), "in": (back, 2.4), "goodnight": (goodnight, 64.0),
         "countdown": (countdown, 20.0)}


def scene(t: float, level: float, name: str, kind: str):
    """The title on the screen, standing still."""
    return _title(art.house(t, level, 1.0, art._rays(t, level)), name, kind, 1.0, 1.0, t)
