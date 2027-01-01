"""Coast's films, a frame at a time: the idents, the break bumpers and
the goodnight. Each is drawn to go with the piece of the same name in music.py."""
from __future__ import annotations

import math
from typing import Dict, List, Tuple

from .art import H, KIND, NAME, W, ease, faded, lettering, ramp, sea, stripes

SIZE, CX, CY = 155.0, W / 2, 301.0          # the mark, over the horizon
WORDS_W, WORDS_Y = 700, 566


def _run(x: float) -> float:
    """Fast in, slowing as the crest curls over."""
    x = min(1.0, max(0.0, x))
    return 1 - (1 - x) ** 2.6


def _settle(t: float, when: float) -> float:
    """A little spring as the mark lands."""
    k = t - when
    return 0.0 if k < 0 else 0.030 * math.exp(-k * 4.5) * math.sin(k * 13)


def _light(t: float, a: float, b: float):
    """Where the light passing over the mark is, while there is one."""
    return -2.2 + 7.5 * ramp(t, a, b) if a < t < b else None


def _washed(im, k: float):
    """Uncovered from left to right with a soft edge."""
    import numpy as np
    from PIL import Image, ImageChops
    if k >= 1:
        return im
    x = np.arange(im.width) / im.width
    edge = np.clip((k * 1.25 - x) / 0.25, 0, 1) * 255
    mask = Image.fromarray(np.tile(edge.astype(np.uint8), (im.height, 1)))
    im = im.copy()
    im.putalpha(ImageChops.multiply(im.getchannel("A"), mask))
    return im


def _arriving(t: float, begin: float, lands: float, apart: float) -> List[float]:
    """How far each stripe has come: the blue wave first, the last gold one
    curling over exactly at `lands`."""
    order = (0, 1, 2, 3, 4, 5)
    return [_run((t - begin - apart * n) / (lands - begin - apart * 5)) for n in order]


def _ident(t: float, secs: float, begin: float, lands: float, apart: float, name: str, kind: str, again: float = 99.0):
    """`again`: when the light goes over it a second time, with the last chord."""
    c = sea(t, ease(ramp(t, 0.0, lands)))
    heads = _arriving(t, begin, lands, apart)
    c.alpha_composite(stripes(SIZE * (1 + _settle(t, lands) + _settle(t, again)), CX, CY, heads, ease(ramp(t, lands - 1.1, lands + 0.5)), t,
                              swell=1 - ease(ramp(t, lands - 1.0, lands + 0.9)),
                              glint=_light(t, lands + 1.05, lands + 2.2) or _light(t, again, again + 1.15)))
    w = _washed(lettering(WORDS_W, name, kind), ease(ramp(t, lands - 0.05, lands + 0.75)))
    if t > lands - 0.05:
        c.alpha_composite(w, ((W - w.width) // 2, WORDS_Y))
    return _dipped(c, min(ramp(t, 0, 0.35), 1 - ramp(t, secs - 0.5, secs - 0.05)))


def _dipped(c, k: float):
    from PIL import Image
    return c if k >= 1 else Image.blend(Image.new("RGBA", c.size, (0, 0, 0, 255)), c, max(0.0, k))


# In the ident's music (music.py): the calm begins, a bar later the mark is whole, and the last chord.
LANDS, LAST = 3.147 + 4 * 60 / 154, 6.263


def ident(t: float, name: str = NAME, kind: str = KIND):
    """The lighthouse, and what its light turns into."""
    from . import lighthouse
    c = sea(t, 0.15 + 0.85 * ease(ramp(t, 1.0, LANDS)))
    whole_by = ramp(t, LANDS + 0.35, LANDS + 0.75)     # the last of the bands' far ends is in
    mark = None
    if whole_by > 0:
        mark = stripes(SIZE * (1 + _settle(t, LAST)), CX, CY, 1.0, 1.0, t, swell=1 - ease(ramp(t, LANDS - 1.0, LANDS + 0.9)), glint=_light(t, LAST - 0.25, LAST + 0.9))
    c = lighthouse.scene(c, t, 0.35, LANDS, SIZE, CX, CY, mark, whole_by)
    w = _washed(lettering(WORDS_W, name, kind), ease(ramp(t, LANDS - 0.05, LANDS + 0.75)))
    if t > LANDS - 0.05:
        c.alpha_composite(w, ((W - w.width) // 2, WORDS_Y))
    return _dipped(c, min(ramp(t, 0, 0.35), 1 - ramp(t, 8.5, 8.95)))


def short(t: float, name: str = NAME, kind: str = KIND):
    return _ident(t, 5.0, 0.0, 1.58, 0.08, name, kind)


def whole(t: float, name: str = NAME, kind: str = KIND):
    """The long one: a wave to a bar, then the name in the calm, and the light with the last chord."""
    bar, calm, last = 4 * 60 / 154, 12.71, 15.82
    c = sea(t, ease(ramp(t, 0.0, calm)))
    heads = [_run((t - 0.24 - bar * n) / (bar * 1.6)) for n in range(6)]
    c.alpha_composite(stripes(SIZE * (1 + _settle(t, calm) + _settle(t, last)), CX, CY, heads, ease(ramp(t, 9.6, calm)), t,
                              swell=1 - ease(ramp(t, 9.0, calm)), glint=_light(t, calm + 0.9, calm + 2.0) or _light(t, last, last + 1.15)))
    w = _washed(lettering(WORDS_W, name, kind), ease(ramp(t, calm - 0.05, calm + 0.75)))
    if t > calm - 0.05:
        c.alpha_composite(w, ((W - w.width) // 2, WORDS_Y))
    return _dipped(c, min(ramp(t, 0, 0.15), 1 - ramp(t, 18.2, 18.9)))


def bumper_out(t: float, name: str = NAME, kind: str = KIND):
    """The mark rolls in and runs on through, out of the way of the adverts."""
    c = sea(t + 3, 1.0)
    away = [ramp(t, 1.35 + 0.05 * n, 2.0 + 0.05 * n) for n in range(6)]
    im = stripes(SIZE * 1.15, CX, H / 2, _arriving(t, -0.25, 0.6, 0.05), ease(ramp(t, 0.2, 0.9)), t,
                 swell=1 - ease(ramp(t, 0.2, 0.9)), glint=_light(t, 0.75, 1.35))
    c.alpha_composite(_gone(im, ease(sum(away) / 6)))
    return _dipped(c, min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))


def _gone(im, k: float):
    """Washed away from the left."""
    import numpy as np
    from PIL import Image, ImageChops
    if k <= 0:
        return im
    x = np.arange(im.width) / im.width
    edge = np.clip((x - (k * 1.2 - 0.1)) / 0.1, 0, 1) * 255
    im.putalpha(ImageChops.multiply(im.getchannel("A"), Image.fromarray(np.tile(edge.astype(np.uint8), (im.height, 1)))))
    return im


def bumper_in(t: float, name: str = NAME, kind: str = KIND):
    """And back again, with the name."""
    c = sea(t + 3, 1.0)
    c.alpha_composite(stripes(SIZE * (1 + _settle(t, 0.6)), CX, CY, _arriving(t, -0.25, 0.6, 0.05), ease(ramp(t, 0.2, 0.9)), t,
                              swell=1 - ease(ramp(t, 0.2, 0.9)), glint=_light(t, 1.0, 1.7)))
    w = _washed(lettering(WORDS_W, name, kind), ease(ramp(t, 0.5, 1.0)))
    c.alpha_composite(w, ((W - w.width) // 2, WORDS_Y))
    return _dipped(c, min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))


def goodnight(t: float, name: str = NAME, kind: str = KIND):
    """The sun goes down behind the mark, and the last wave runs out to sea."""
    from PIL import Image
    from .art import GOLDS, PALE, font, spaced
    down = ease(ramp(t, 4, 44))
    c = sea(t, 1 - down)
    out = ease(ramp(t, 45, 52))
    c.alpha_composite(faded(stripes(SIZE, CX, CY, 1.0, 1.0, t, swell=0.10 + 0.5 * out), 1 - out))
    w = lettering(WORDS_W, name, kind)
    c.alpha_composite(faded(w, 1 - ease(ramp(t, 15, 17))), ((W - w.width) // 2, WORDS_Y))
    g = spaced("Goodnight", font(64), PALE, 5)
    c.alpha_composite(faded(g, ease(ramp(t, 17.5, 19.5)) * (1 - out)), ((W - g.width) // 2, WORDS_Y + 10))
    return _dipped(c, min(ramp(t, 0, 1.2), 1 - ease(ramp(t, 54, 63))))


def _notice(t: float, word: str, under: str, colour, sun: float = 1.0):
    """One big word over the sea, saying what belongs here."""
    from .art import PALE, font, spaced
    c = sea(t, sun)
    c.alpha_composite(stripes(62, CX, 150, 1.0, 1.0, t, swell=0.12))
    big = spaced(word, font(150, "TitilliumWeb-Bold.ttf"), colour, 16)
    small = spaced(under, font(40), PALE, 3)
    c.alpha_composite(big, ((W - big.width) // 2, 215))
    c.alpha_composite(small, ((W - small.width) // 2, 560))
    return c


def programme(t: float, name: str = NAME, kind: str = KIND):
    """Holds a programme's place until there are real ones. Its end runs into its
    beginning, so it can go round for as long as a programme lasts."""
    from PIL import Image
    from .art import PALE
    secs, over = 20.0, 1.5
    now = _notice(t, "PROGRAMME", "Your own programmes go here", PALE)
    k = ramp(t, secs - over, secs)
    return now if k <= 0 else Image.blend(now, _notice(t - secs, "PROGRAMME", "Your own programmes go here", PALE), k)


def advert(t: float, name: str = NAME, kind: str = KIND):
    """And an advert's."""
    from .art import GOLDS
    return _dipped(_notice(t, "ADVERT", "Your own adverts go here", GOLDS[1], 0.45), min(ramp(t, 0, 0.3), 1 - ramp(t, 26.4, 26.9)))


FILMS: Dict[str, Tuple] = {                 # the film, its seconds
    "ident": (ident, 9.0), "short": (short, 5.0), "out": (bumper_out, 2.4), "in": (bumper_in, 2.4),
    "goodnight": (goodnight, 64.0), "programme": (programme, 20.0), "advert": (advert, 27.0), "long": (whole, 19.0)}
