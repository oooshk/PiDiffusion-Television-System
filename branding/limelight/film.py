"""Limelight's films: a drum roll on the lamps, and the name comes on a letter at a
time with the band."""
from __future__ import annotations

import math
from functools import lru_cache

from .. import kit
from ..channel_coast.art import H, W, ease, faded, font, ramp, spaced
from . import art
from .music import _BEAT, _FROM, CHORD, EARLY, LANDS, LAST, WORD, _on

_NAME, _TIE, _LINE = 224, 470, 640          # how far down each is


@lru_cache(maxsize=12)
def _name(name: str, phase: int, shown: int = 99):
    from PIL import Image
    full = art.title(name, 0)
    x0, y0, x1, y1 = full.getbbox()
    k = min(1090 / (x1 - x0), 300 / (y1 - y0))
    im = art.title(name, phase, shown).crop((x0, y0, x1, y1))
    return im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)


@lru_cache(maxsize=4)
def _strap(kind: str):
    from PIL import Image
    w = art.line(kind)
    k = min(1.0, 900 / w.width)
    return w.resize((round(w.width * k), round(w.height * k)), Image.LANCZOS)


def _kick(t: float, hits) -> float:
    """How lately the brass hit something: 1 as it does, dying away."""
    return max((math.exp(-(t - h) * 6) for h in hits if t >= h), default=0.0)


def _roll(t: float, lands: float, steps):
    """Lamps at random, more and more; two searchlights; and the brass climbing in columns."""
    import numpy as np
    *_, ax, ay, rnd = art._wall()
    k = ramp(t, 0.1, lands)
    twinkle = (np.modf(rnd * 97 + int(t * 14) * 0.618 + rnd * int(t * 14) * 0.37)[0] < 0.03 + 0.10 * k * k) * (0.35 + 0.35 * k)
    lit, warm = np.asarray(twinkle, np.float32), (rnd > 0.5).astype(np.float32)
    for side in (-1, 1):
        x, y = side * 19 * math.cos(t * 1.9 + side * 0.4) * (1 - ease(k) * 0.9), 8 * math.sin(t * 2.6 + side) * (1 - ease(k) * 0.9)
        lit = np.maximum(lit, np.clip(5.6 - np.hypot(ax - x, ay - y), 0, 1) * 0.62 * ramp(t, 0.1, 0.5))
    for i, at in enumerate(steps):
        if t >= at:
            up, w = 5 + 4.5 * i, 64 / (2 * len(steps))
            here = (np.abs(ax) >= 32 - w * (i + 1)) & (np.abs(ax) < 32 - w * i) & (ay > 18 - up)
            lit = np.where(here, np.maximum(lit, 0.42 + 0.5 * math.exp(-(t - at) * 5)), lit)
            warm = np.where(here, (ay < 18 - up + 3).astype(np.float32), warm)
    return art.lamps(lit, warm)


def _show(t: float, lands: float, hits, end: float, name: str, kind: str, first: float = 0.0):
    """After the landing: rings on the beat, the name, the tie and the line."""
    import numpy as np
    k = t - lands
    *_, ax, ay, rnd = art._wall()
    kick = _kick(t, hits)
    quiet = 0.30 + 0.70 * np.clip(np.hypot(ax / 34, ay / 19), 0, 1) ** 1.5      # less behind the writing
    lit = art.rings(k, _BEAT * 2, 0.55) * quiet + 0.42 * kick * (0.35 + 0.65 * quiet) + 0.9 * math.exp(-max(0, k) * 5)
    if t >= end:                            # the big finish: every lamp there is, sparkling
        lit = np.maximum(lit, (0.30 + 0.5 * math.exp(-(t - end) * 2.2)) * quiet * (np.modf(rnd * 53 + int(t * 16) * 0.41 + rnd * int(t * 16) * 0.23)[0] < 0.45))
    c = art.lamps(lit, ((np.hypot(ax, ay * 1.15) / 9.5 - k / (_BEAT * 2)) % 2 < 1).astype(np.float32))
    count = len(name.replace(" ", ""))
    shown = count if first >= 1 else min(count, 1 + int(count * ramp(k, 0.0, 0.72)))
    n = _name(name, int(t * 8) % 3, shown if shown < count else 99)
    if t >= end and int((t - end) * 9) % 2 and t - end < 1.0:
        n = _name(name, 3)
    if kick > 0.05 and shown == count:
        from PIL import Image
        g = 1 + 0.045 * kick
        n = n.resize((round(n.width * g), round(n.height * g)), Image.BILINEAR)
    art.put(c, n, W / 2, _NAME)
    on = 1.0 if first >= 1 else ramp(k, 0.75, 1.45)
    if on > 0:
        spin = 1 - (1 - on) ** 2.2
        wag = 9 * kick * math.sin(t * 31) if on >= 1 else 0.0
        m = kit.mark_at(art, W / 2, _TIE, 400, 214, k=spin, t=t)
        art.put(c, _turned(m, wag), W / 2, H / 2) if abs(wag) > 0.3 else c.alpha_composite(m)
    if kind:
        s = 1.0 if first >= 1 else ease(ramp(k, 1.35, 2.0))
        if s > 0:
            art.put(c, kit._uncovered(_strap(kind), s), W / 2, _LINE)
    return c


def _turned(m, wag: float):
    from PIL import Image
    return m.rotate(wag, Image.BILINEAR, center=(W / 2, _TIE))


_SWING = (9.49, 10.02, 10.28, 11.07, 11.60)          # the band, over the long chord
_WORD = (WORD, WORD + 0.15, WORD + 0.28, LAST)        # and its last word


def _billed(t, beat, bill):
    """What is on: a word of `bill`, [(beat, word)], with the lamps going round it."""
    import numpy as np
    from PIL import Image
    start, word = next((b, w) for b, w in reversed(bill) if beat >= b or b == bill[0][0])
    since = max(0.0, (beat - start) * _BEAT)
    kick = math.exp(-(beat % 1) * _BEAT * 7)
    *_, ax, ay, _rnd = art._wall()
    quiet = 0.30 + 0.70 * np.clip(np.hypot(ax / 34, ay / 19), 0, 1) ** 1.5
    c = art.lamps(art.rings(since, _BEAT * 2, 0.55) * quiet + 0.40 * kick * quiet + 0.7 * math.exp(-since * 6),
                  ((np.hypot(ax, ay * 1.15) / 9.5 - since / (_BEAT * 2) + start / 4) % 2 < 1).astype(np.float32))
    n = _name(word, int(t * 8) % 3)
    g = 1 + 0.04 * kick + 0.5 * (1 - ease(ramp(since, 0, 0.13)))
    art.put(c, n.resize((round(n.width * g), round(n.height * g)), Image.BILINEAR), W / 2, H / 2)
    return c


def ident(t, name=art.NAME, kind=art.KIND):
    """What is on the bill, two beats to each, and whose bill it is. The short one has only the name."""
    at = lambda x: x - _FROM + EARLY        # a moment of the tune, in the film
    if t < LANDS:
        c = _billed(t, (t + _FROM - EARLY - _on(0)) / _BEAT, ((9, "COMEDY"), (11, "QUIZZES"), (13, "LAUGHS")))
    else:
        c = _show(t, LANDS, [LANDS, *map(at, _SWING + _WORD)], at(LAST), name, kind)
    return kit._dipped(c, min(ramp(t, 0, 0.15), 1 - ramp(t, 8.5, 8.95)))


def short(t, name=art.NAME, kind=art.KIND):
    lands = CHORD - _on(14) + EARLY
    word = 4 * _BEAT + EARLY - _on(22)      # after the join
    if t < lands:
        c = _roll(t, lands, (EARLY, EARLY + _BEAT / 2, EARLY + _BEAT))
    else:
        c = _show(t, lands, [lands, *(x + word for x in _WORD)], LAST + word, name, kind)
    return kit._dipped(c, min(ramp(t, 0, 0.12), 1 - ramp(t, 4.5, 4.95)))


_BILL = ((0, "COMEDY"), (4, "QUIZZES"), (8, "VARIETY"), (12, "LAUGHS"))


def whole(t, name=art.NAME, kind=art.KIND):
    """The long one: what is on the bill, a bar to each, and then whose bill it is."""
    if t < _on(0):
        c = _roll(t + 0.4, 0.9, (0.53, 0.66, 0.80))
    elif t < CHORD:
        c = _billed(t, (t - _on(0)) / _BEAT, _BILL)
    else:
        c = _show(t, CHORD, [CHORD, *_SWING, *_WORD], LAST, name, kind)
    return kit._dipped(c, min(ramp(t, 0, 0.1), 1 - ramp(t, 13.75, 14.2)))


_TURN = (0.40, 0.94)                        # the first two beats, into a break
_BACK = tuple(x - 12.17 + EARLY for x in _WORD)                 # the last word, out of it


def out(t, name=art.NAME, kind=art.KIND):
    """The tie takes a bow, and drops off with the brass."""
    import numpy as np
    from PIL import Image
    kick = _kick(t, _TURN)
    *_, ax, ay, rnd = art._wall()
    r = np.hypot(ax, ay * 1.15)
    shut = ramp(t, 1.55, 2.15)              # the wall goes out from the edge to the middle
    c = art.lamps((art.rings(t, _BEAT * 2, 0.6) + 0.5 * kick) * (r < 38 * (1 - shut)), (r / 9.5 - t / (_BEAT * 2)) % 2 < 1)
    fall = max(0.0, t - 1.42)
    m = kit.mark_at(art, W / 2, H / 2, 720, 420, k=1 - (1 - ramp(t, 0.0, 0.55)) ** 2.2, t=t)
    if kick > 0.03 or fall:
        m = m.rotate(10 * kick * math.sin(t * 31) + 150 * fall ** 1.5, Image.BILINEAR)
    art.put(c, m, W / 2 + 120 * fall, H / 2 + 1500 * fall * fall)
    return kit._dipped(c, min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))


def back(t, name=art.NAME, kind=art.KIND):
    if t < _BACK[0]:
        c = _roll(t + 0.3, 0.3 + _BACK[0], (0.35, 0.5, 0.65, 0.78))
    else:
        c = _show(t, _BACK[0], _BACK, _BACK[3], name, kind, first=1.0)
    return kit._dipped(c, min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))


def goodnight(t, name=art.NAME, kind=art.KIND):
    """The lamps are turned off a few at a time, by somebody going round with a list."""
    import numpy as np
    from PIL import Image
    *_, ax, ay, rnd = art._wall()
    left = rnd > ramp(t, 5, 43)
    lit = (0.12 + 0.40 * art.chase(t * 0.5) ** 2) * left
    c = art.lamps(lit, (np.sin(ax * 0.10 + t * 0.2) > 0.25).astype(np.float32))
    gone = ease(ramp(t, 47, 54))
    art.put(c, faded(_name(name, int(t * 2) % 3), 1 - ease(ramp(t, 15, 17))), W / 2, _NAME)
    g = _name("GOODNIGHT", int(t * 2) % 3 if t < 45 else 0)
    art.put(c, faded(g, ease(ramp(t, 17.5, 19.5)) * (1 - gone)), W / 2, _NAME)
    m = kit.mark_at(art, W / 2, _TIE, 400, 214, t=t * 0.25)
    droop = 24 * ease(ramp(t, 40, 47))      # undone, at the end of the night
    art.put(c, faded(m.rotate(-droop, Image.BICUBIC, center=(W / 2, _TIE)) if droop > 0.2 else m, 1 - gone), W / 2, H / 2)
    if kind:
        art.put(c, faded(_strap(kind), 1 - ease(ramp(t, 15, 17))), W / 2, _LINE)
    return kit._dipped(c, min(ramp(t, 0, 1.2), 1 - ease(ramp(t, 55, 63))))


FILMS = {"ident": (ident, 9.0), "short": (short, 5.0), "out": (out, 2.4), "in": (back, 2.4), "goodnight": (goodnight, 64.0), "long": (whole, 14.3)}


def scene(t: float, level: float, name: str, kind: str):
    c = art.ground(t, level * 0.8)
    art.put(c, _name(name, 0), W / 2, _NAME)
    c.alpha_composite(kit.mark_at(art, W / 2, _TIE, 400, 214, t=0))
    if kind:
        art.put(c, _strap(kind), W / 2, _LINE)
    return c
