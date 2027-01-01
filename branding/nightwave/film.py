"""Nightwave's films: the shared ones, with its own pictures, landing where its own music does."""
from .. import kit
from ..channel_coast.art import H, W, ease, faded, font, ramp, spaced
from . import art
from .music import _BEAT, EARLY, LANDS, LAST, STARTS

_at = lambda what, moment: moment - STARTS[what] + EARLY
FILMS = kit.films(art, {"ident": _at("ident", LANDS), "short": _at("short", LANDS), "out": _BEAT + 0.02, "in": _at("in", LAST)},
                  {"ident": _at("ident", LAST), "short": _at("short", LAST)})
_landing = FILMS["ident"][0]
_ROAD = ((0.73, "OTHER WORLDS"), (2.15, "STRANGE CASES"), (5.34, "AFTER DARK"), (7.65, ""))


def whole(t, name=art.NAME, kind=art.KIND):
    """The long one: words along the road, and then what was over the horizon."""
    from PIL import Image
    if t >= 7.65:                           # the ident, from its fill on
        return kit._dipped(_landing(_at("ident", t), name, kind), 1 - ramp(t, 13.2, 13.9))
    c = art.ground(t, 0.25 + 0.35 * ramp(t, 0, 7.65))
    for (at, word), (gone, _) in zip(_ROAD, _ROAD[1:]):
        if at <= t < gone:                  # each comes up out of the distance, and passes
            k, left = t - at, ramp(t, gone - 0.35, gone)
            w = spaced(word, font(104, art.FACE), art.PALE, 8)
            g = 0.55 + 0.45 * ease(ramp(k, 0, 0.35)) + 0.05 * k + 0.9 * left ** 2
            w = w.resize((round(w.width * g), round(w.height * g)), Image.BILINEAR)
            glow = Image.new("RGBA", w.size, art.SECOND + (0,))
            glow.putalpha(w.getchannel("A"))
            x, y, on = (W - w.width) // 2, round(H * 0.42 - w.height / 2), ease(ramp(k, 0, 0.25)) * (1 - left)
            for im, dx, much in ((glow, 5, 0.85), (w, 0, 1.0)):
                im = faded(im, on * much)
                cut_x = max(0, -(x + dx))
                c.alpha_composite(im.crop((cut_x, 0, min(im.width, cut_x + W), im.height)), (max(0, x + dx), y + dx // 2))
    return kit._dipped(c, ramp(t, 0, 0.15))


def ident(t, name=art.NAME, kind=art.KIND):
    """The end of the long one: what comes up the road, and what it was. The short one only lands."""
    return kit._dipped(whole(t + STARTS["ident"] - EARLY, name, kind), min(ramp(t, 0, 0.35), 1 - ramp(t, 8.5, 8.95)))


FILMS.update({"long": (whole, 14.0), "ident": (ident, 9.0)})
