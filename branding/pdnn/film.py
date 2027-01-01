"""PDNN's films. The titles are what its news begins with (newsroom/): a word to each bar
of the tune, then the letters on the hit."""
from __future__ import annotations

from functools import lru_cache

from .. import kit
from ..channel_coast.art import H, W, ease, faded, ramp
from . import art
from .music import HIT, LANDS, SHINES, STAB

WORDS = ((2.04, "BRITAIN", 1), (4.04, "THE WORLD", -1), (6.04, "BUSINESS", 1), (8.04, "SPORT", -1), (10.04, "WEATHER", 1))
_big = lru_cache(maxsize=12)(art.big)


def put(c, im, x: float, y: float) -> None:
    """`im` at (x, y) of c, whatever part of it is on the screen."""
    x, y = int(x), int(y)
    left, top = max(0, -x), max(0, -y)
    right, bottom = min(im.width, c.width - x), min(im.height, c.height - y)
    if right > left and bottom > top:
        c.alpha_composite(im.crop((left, top, right, bottom)), (x + left, y + top))


def flash(c, t: float, *whens):
    """A blink of white at each of `whens`: (moment, how strong)."""
    from PIL import Image
    k = max([max(0.0, 1 - (t - at) / 0.3) * much for at, much in whens if t >= at - 0.001] or [0])
    return Image.blend(c, Image.new("RGBA", c.size, (255, 255, 255, 255)), k) if k else c


def _globe(c, t: float, hit: float) -> None:
    """It spins up towards the hit, pulsing on the beat, and turns gently after it."""
    from PIL import Image
    k, up = ease(ramp(t, hit - 12, hit - 0.5)), ease(ramp(t, hit - 0.6, hit))
    beat = 1 + 0.05 * max(0.0, 1 - ((t - hit) % 1) / 0.25) if t < hit - 0.5 else 1
    g, size = art.globe(330, -8 + (t - hit) * (14 if t >= hit else 40)), (0.30 + 0.70 * k) * beat
    if size != 1:
        g = g.resize((round(g.width * size), round(g.height * size)), Image.LANCZOS)
    put(c, g, W / 2 - g.width / 2, 330 - 108 * up - g.height / 2)


def _letters(c, t: float, hit: float, name: str, kind: str) -> None:
    """The name, a slab at a time, and under it what it stands for."""
    im = art.words(name, kind) if (name, kind) not in _done else _done[(name, kind)]
    _done[(name, kind)] = im
    k = min(1.0, 980 / im.width, 250 / im.height)
    if k < 1:
        im = im.resize((round(im.width * k), round(im.height * k)))
    first = min(im.height, round(art.title(name).height * k) + 4)
    x, y, n = W / 2 - im.width / 2, 526 - im.height / 2 + 12, 4
    for i in range(n):
        a = ease(ramp(t, hit - 0.24 + i * 0.05, hit - 0.05 + i * 0.05))
        if a > 0:
            part = im.crop((im.width * i // n, 0, im.width * (i + 1) // n, first))
            put(c, faded(part, min(1, a * 1.4)), x + im.width * i // n, y + (1 - a) * 200)
    k = ease(ramp(t, hit + 0.9, hit + 2.0))
    if k > 0 and im.height > first:
        put(c, im.crop((0, first, max(1, round(im.width * k)), im.height)), x, y + first)


_done = {}


def titles(t, name=art.NAME, kind=art.KIND, words=WORDS):
    c = art.ground()
    _globe(c, t, HIT)
    for at, word, side in words:                # each sweeps in on its bar, and is gone by the next
        if at - 0.16 < t < at + 1.9:
            w, come, go = _big(word), ease(ramp(t, at - 0.16, at + 0.10)), ramp(t, at + 1.55, at + 1.86) ** 2
            put(c, w, W / 2 - w.width / 2 + side * ((1 - come) * 1300 - (t - at) * 26 - go * 1400), 520 - w.height / 2)
    _letters(c, t, HIT, name, kind)
    return kit._dipped(flash(c, t, (HIT, 0.65), (STAB, 0.35)), ramp(t, 0, 0.08))


def hit(t, name=art.NAME, kind=art.KIND):
    return titles(HIT + t, name, kind)


def _short(t, lands, shines, secs, name, kind, near=6.0):
    c = art.ground(level=ease(ramp(t, 0, max(0.3, lands))) if secs > 3 else 1.0)
    _globe(c, lands - (lands - t) * near if t < lands else t, lands)
    _letters(c, t, lands, name, kind)
    c = flash(c, t, (lands, 0.5), *([(shines, 0.3)] if shines else []))
    return kit._dipped(c, min(ramp(t, 0, 0.2), 1 - ramp(t, secs - 0.5, secs - 0.05)))


def ident(t, name=art.NAME, kind=art.KIND):
    """The end of the titles, two words and the letters; the short one is the letters alone."""
    at = HIT - LANDS["ident"]
    c = titles(at + t, name, kind, ((at + 0.03, "BRITAIN", 1), (at + 2.03, "THE WORLD", -1)))
    return kit._dipped(c, min(ramp(t, 0, 0.2), 1 - ramp(t, 8.5, 8.95)))


def short(t, name=art.NAME, kind=art.KIND):
    return _short(t, LANDS["short"], SHINES["short"], 5.0, name, kind)


FILMS = {**kit.films(art, LANDS), "ident": (ident, 9.0), "short": (short, 5.0), "titles": (titles, 18.0), "hit": (hit, 5.6)}
