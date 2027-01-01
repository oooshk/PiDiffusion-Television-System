"""Whizzbang's films, which are a game being played: it collects four stars, goes off
bang, and the name falls out of the sky."""
from __future__ import annotations

import math
import random

from .. import kit
from ..channel_coast.art import ease, ramp
from . import art
from .art import FLOOR, LH, LW, dots, own_star, pixel_star, put, ship
from .music import _BEAT, BANG, STARS

_YELLOW, _WHITE, _RED = art.GOLD, art.PALE, art.SECOND
# Where in the tune each letter comes down (music._CHEER).
_NOTES = (0, .5, 1, 1.5, 2.5, 3, 3.5)


def _score(im, points: int, lives: int = 3):
    put(im, dots("1UP", _RED, art.DARK), 12, 6)
    put(im, dots(f"{points:06d}", _WHITE, art.DARK), 12, 16)
    h = dots("HI-SCORE", _RED, art.DARK)
    put(im, h, (LW - h.width) // 2, 6)
    p = dots("198500" if points < 198500 else f"{points:06d}", _WHITE, art.DARK)
    put(im, p, (LW - p.width) // 2, 16)
    for i in range(lives):
        put(im, pixel_star(0, 5), LW - 24 - i * 14, 9)


def _path(t: float, stars) -> tuple:
    """Where the rocket is: a star every time there is a note for one."""
    x = -40 + (t - stars[0] + 0.75) * 92 if t < stars[-1] + 0.2 else -40 + 0.95 * 92 + (stars[-1] - stars[0]) * 92
    return x, 92 + 26 * math.sin((t - stars[0]) / (stars[1] - stars[0]) * math.pi / 2 * 1.0)


def _flight(t: float, stars, bang: float):
    im = art.space(t)
    for i, at in enumerate(stars):
        x, y = _path(at, stars)
        if t < at:
            put(im, pixel_star(int(t * 8) % 4, 7), x + 46 + (at - t) * 60, y + 1 + round(math.sin(t * 6 + i)))
        elif t < at + 0.55:
            put(im, dots(str(100 * 2 ** i), _YELLOW, art.DARK), x + 40, y - 8 - (t - at) * 26)
    x, y = _path(t, stars)
    up = ramp(t, stars[-1] + 0.2, bang)
    if up > 0:                              # up, up, and
        x, y = x + 20 * up, y + (52 - y) * ease(up)
        x += round(random.Random(int(t * 25)).uniform(-2, 2) * up * 1.6)
    put(im, ship(int(t * 14) % 4), x - 10, y - 9)
    _score(im, sum(100 * 2 ** i for i, at in enumerate(stars) if t >= at))
    return im, (x + 24, y)


def _burst(im, k: float, where):
    """Everything it had collected, all at once."""
    from PIL import ImageDraw
    d, r = ImageDraw.Draw(im), random.Random(3)
    for i in range(90):
        a, v = r.uniform(0, math.tau), r.uniform(30, 210)
        q = k * (1 - 0.25 * k)
        x, y, s = where[0] + v * q * math.cos(a), where[1] + v * q * math.sin(a) + 70 * k * k, r.choice((1, 2, 3)) * (1 - k * 0.5)
        if k < 0.5 + 0.5 * r.random():
            d.rectangle([x - s, y - s, x + s, y + s], fill=art._RAYS[i % 10] + (255,))
    for i in range(6):
        a = i * math.tau / 6 + 0.4
        put(im, pixel_star(int(k * 16) % 4, 7), where[0] + 190 * k * math.cos(a) - 7, where[1] + 190 * k * math.sin(a) + 60 * k * k - 7)


def _home(t: float, tune: float, name: str, kind: str, points: int, sky: float = 1.0, all_down: bool = False):
    """The daylight, with the name coming down a letter to a note; the rocket goes
    along the ground under it."""
    im = art.world(t, sky)
    parts, wide = art.title(name)
    # As large as it goes, in whole dots, and in a size the strapline fits under.
    k = max(1, min(4, (LW - 24) // max(1, wide)))
    x0, y0, last = (LW - wide * k) // 2, 74 - 6 * k, tune
    from PIL import Image
    for i, (s, x) in enumerate(parts):
        n = i * (len(_NOTES) - 1) / max(1, len(parts) - 1)
        lo = int(n)
        at = tune + (_NOTES[lo] + (_NOTES[min(lo + 1, len(_NOTES) - 1)] - _NOTES[lo]) * (n - lo)) * _BEAT * 0.9
        last = max(last, at)
        q = t - at + 0.22
        if all_down:
            q = 9.0
        if q < 0:
            continue
        drop = -110 * (1 - q / 0.22) ** 1.0 if q < 0.22 else -11 * abs(math.sin((q - 0.22) * 11)) * math.exp(-(q - 0.22) * 6)
        hop = -4 if q > 1 and int(t / _BEAT * 2) % (len(parts) + 5) == i else 0        # a wave goes along it
        put(im, s.resize((s.width * k, s.height * k), Image.NEAREST), x0 + x * k, y0 + drop + hop)
    if (t > last + 0.15 or all_down) and kind:
        w = _line(kind)
        put(im, w, (LW - w.width) // 2, y0 + 13 * k + 8)
    return im


def _line(kind: str):
    from PIL import Image
    text = dots(kind.upper()[:36], _WHITE, art.DARK)        # as much as the screen has room for
    if "PIDIFFUSION" not in kind.upper():
        return text
    s = own_star()
    im = Image.new("RGBA", (s.width + 3 + text.width, s.height), (0, 0, 0, 0))
    im.alpha_composite(s, (0, 0))
    im.alpha_composite(text, (s.width + 3, (s.height - text.height) // 2))
    return im


def _run(im, t: float, x: float):
    """It bounces along on the beat."""
    put(im, ship(int(t * 14) % 4), x, FLOOR - 19 - abs(math.sin(t / _BEAT * math.pi)) * 9)


def _game(t: float, stars, bang: float, tune: float, name: str, kind: str):
    if t < bang:
        return _flight(t, stars, bang)[0]
    im = _home(t, tune, name, kind, 0)
    k = t - bang
    where = _flight(bang - 0.01, stars, bang)[1]
    if k < 0.12:
        from PIL import Image
        return Image.new("RGBA", (LW, LH), ((255, 255, 255), (255, 224, 56), (255, 255, 255))[int(k / 0.04) % 3] + (255,))
    if k < 1.3:
        _burst(im, k / 1.3, where)
    _run(im, t, -62 + 62 * 3.1 * ease(ramp(k, 0.3, 2.6)) + (t - bang) * 6)
    _score(im, 198600 + 50 * min(20, int(k * 10)))
    return im


def ident(t, name=art.NAME, kind=art.KIND):
    im = art.big(_game(t, STARS, BANG, BANG + 0.55, name, kind))
    return kit._dipped(im, min(ramp(t, 0, 0.3), 1 - ramp(t, 8.5, 8.95)))


def short(t, name=art.NAME, kind=art.KIND):
    im = art.big(_game(t, (0.25, 0.55), 0.95, 1.25, name, kind))
    return kit._dipped(im, min(ramp(t, 0, 0.15), 1 - ramp(t, 4.5, 4.95)))


def _sign(im, t: float, text: str, colour, y: int, size: int = 16):
    from PIL import Image
    w = dots(text, colour, art.DARK)
    w = w.resize((w.width * size // 8, w.height * size // 8), Image.NEAREST)
    put(im, w, (LW - w.width) // 2, y)


def out(t, name=art.NAME, kind=art.KIND):
    """Paused: go and get a drink."""
    still = min(t, 0.55)
    im = art.world(3 + still, 1.0)
    x = -58 + 200 * ease(ramp(t, 0.0, 0.55)) * 0.94
    put(im, ship(int(t * 14) % 4 if t < 0.55 else 1), x, FLOOR - 19 - abs(math.sin(still / 0.22 * math.pi)) * 16)
    if t > 0.55:
        from PIL import ImageDraw
        d = ImageDraw.Draw(im)
        d.rectangle([72, 54, 248, 100], fill=art.DARK + (255,))
        d.rectangle([74, 56, 246, 98], outline=_WHITE + (255,))
        if int((t - 0.55) * 4) % 4 != 3:
            _sign(im, t, "PAUSED", _YELLOW, 66, 24)
    return kit._dipped(art.big(im), min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))


def back(t, name=art.NAME, kind=art.KIND):
    im = _home(3.55 + t, 0.0, name, kind, 0, all_down=t > 0.55)
    if t <= 0.55:
        im = art.world(3.55 + t, 1.0)
        _sign(im, t, "READY!", _YELLOW, 66, 24)
    _run(im, t, 20 + t * 90)
    return kit._dipped(art.big(im), min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))


def goodnight(t, name=art.NAME, kind=art.KIND):
    """The sun goes down over it, and the pilot parks."""
    sky = 1 - ramp(t, 4, 40)
    im = _home(t, 0.0, name, kind, 0, sky, all_down=True) if t < 16 else art.world(t if t < 44 else 44 + (t - 44) * 0.2, sky, 22.0)
    if t >= 16.5:
        _sign(im, t, "GOODNIGHT", _YELLOW, 50, 24)
        if t > 20:
            _sign(im, t, "GAME SAVED", _WHITE, 84, 8)
    x = 131
    if t < 42:
        put(im, ship(int(t * 6) % 4), x, FLOOR - 19 - abs(math.sin(t * 1.23 * math.pi)) * 7)
    else:
        s = ship(0).crop((17, 0, 58, 18))
        put(im, s, x + 17, FLOOR - 17)
        for i in range(3):                  # asleep already
            q = (t * 0.5 + i / 3) % 1
            put(im, dots("Z", _WHITE), x + 44 + 16 * q, FLOOR - 24 - 34 * q)
    return kit._dipped(art.big(im), min(ramp(t, 0, 1.2), 1 - ease(ramp(t, 55, 63))))


FILMS = {"ident": (ident, 9.0), "short": (short, 5.0), "out": (out, 2.4), "in": (back, 2.4), "goodnight": (goodnight, 64.0)}


def scene(t: float, level: float, name: str, kind: str):
    im = _home(t, 0.0, name, kind, 0, level, all_down=True)
    put(im, ship(1), 131, FLOOR - 19)
    return art.big(im)
