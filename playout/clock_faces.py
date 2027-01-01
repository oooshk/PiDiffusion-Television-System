"""Clock faces for a clock on a Producer card.

A face is a dial, drawn once and kept, and hands, drawn for each second. Both are
drawn three times over size and brought down, so that edges are smooth. Choose
one in the Producer: the clock's "Face". Adding one: a function that draws its
dial, and a line in FACES.
"""
from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, NamedTuple, Optional, Tuple

from .clock_ident import _bar_polygon, _draw_hands, _draw_ticks, _hand

_OVER = 3
_RED = (200, 32, 32)
_SERIF = ("fonts/clearfacegothic-bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf")
_SANS = ("fonts/FiraSans-Bold.ttf",)
_ROMAN = ("XII", "I", "II", "III", "IIII", "V", "VI", "VII", "VIII", "IX", "X", "XI")
RGB = Tuple[int, int, int]


def _font(paths, px: float):
    from PIL import ImageFont
    for p in paths:
        if Path(p).exists():
            return ImageFont.truetype(p, max(6, int(px)))
    return ImageFont.load_default()


def _at(c: float, r: float, deg: float) -> Tuple[float, float]:
    a = math.radians(deg - 90)
    return c + r * math.cos(a), c + r * math.sin(a)


def _marks(d, c, r, ink, inner, outer, width, every=6, skip=0) -> None:
    for deg in range(0, 360, every):
        if not (skip and deg % skip == 0):
            d.polygon(_bar_polygon(c, c, deg, r * inner, r * outer, r * width), fill=ink)


def _regional(d, c, r, ink) -> None:
    _draw_ticks(d, c, c, r, fill=ink)


def _tvs(d, c, r, ink) -> None:
    """As on the air from TVS, 1982 to 1992: the four quarters alike."""
    for deg in range(0, 360, 30):
        d.polygon(_bar_polygon(c, c, deg, r * 0.63, r * 0.84, r * (0.105 if deg % 90 == 0 else 0.06)), fill=ink)


def _double(d, c, r, ink) -> None:
    for deg in range(0, 360, 30):
        two = deg % 90 == 0
        for off in ((-0.045, 0.045) if two else (0,)):
            a = math.radians(deg)
            x, y = c + r * off * math.cos(a), c + r * off * math.sin(a)
            d.polygon(_bar_polygon(x, y, deg, r * 0.68, r * 0.92, r * (0.055 if two else 0.06)), fill=ink)


def _minutes(d, c, r, ink) -> None:
    _marks(d, c, r, ink, 0.89, 0.95, 0.012, skip=30)
    _marks(d, c, r, ink, 0.76, 0.95, 0.045, every=30)


def _numbers(d, c, r, ink) -> None:
    _marks(d, c, r, ink, 0.92, 0.97, 0.012, skip=30)
    _marks(d, c, r, ink, 0.90, 0.97, 0.035, every=30)
    f = _font(_SANS, r * 0.25)
    for h in range(12):
        d.text(_at(c, r * 0.74, h * 30), str(h or 12), font=f, fill=ink, anchor="mm")


def _roman(d, c, r, ink) -> None:
    from PIL import Image, ImageDraw
    for rr, w in ((0.98, 0.014), (0.90, 0.008)):
        d.ellipse([c - r * rr, c - r * rr, c + r * rr, c + r * rr], outline=ink, width=max(1, int(r * w)))
    _marks(d, c, r, ink, 0.90, 0.97, 0.010, skip=30)
    _marks(d, c, r, ink, 0.90, 0.98, 0.030, every=30)
    f, s = _font(_SERIF, r * 0.19), int(r * 0.5)
    for h, word in enumerate(_ROMAN):       # each stands on the centre, as on a real dial
        t = Image.new("L", (s, s), 0)
        ImageDraw.Draw(t).text((s / 2, s / 2), word, font=f, fill=255, anchor="mm")
        t = t.rotate(-h * 30, resample=Image.BICUBIC)
        x, y = _at(c, r * 0.76, h * 30)
        d._image.paste(ink + (255,), (int(x - s / 2), int(y - s / 2)), t)


def _dots(d, c, r, ink) -> None:
    for deg in range(0, 360, 30):
        x, y = _at(c, r * 0.84, deg)
        p = r * (0.065 if deg % 90 == 0 else 0.04)
        d.ellipse([x - p, y - p, x + p, y + p], fill=ink)


def _station(d, c, r, ink) -> None:
    d.ellipse([c - r, c - r, c + r, c + r], fill=(244, 244, 240, 255))
    dark = (18, 18, 20)
    d.ellipse([c - r, c - r, c + r, c + r], outline=dark, width=int(r * 0.035))
    _marks(d, c, r, dark, 0.86, 0.92, 0.022, skip=30)
    _marks(d, c, r, dark, 0.70, 0.92, 0.060, every=30)


def _plain_hands(d, c, r, ink, dt, secs) -> None:
    _draw_hands(d, c, c, r, dt.hour, dt.minute, dt.second, fill=ink, show_seconds=secs)


def _red_hands(ink_for: Optional[RGB] = None, disc: bool = False) -> Callable:
    """The same hands with a red second hand, and a disc near its tip if asked."""
    def hands(d, c, r, ink, dt, secs) -> None:
        _draw_hands(d, c, c, r, dt.hour, dt.minute, dt.second, fill=ink_for or ink, show_seconds=False)
        if secs:
            deg = dt.second * 6
            _hand(d, c, c, deg, -r * 0.2, r * (0.62 if disc else 0.88), r * 0.022, _RED)
            if disc:
                x, y = _at(c, r * 0.62, deg)
                d.ellipse([x - r * 0.07, y - r * 0.07, x + r * 0.07, y + r * 0.07], fill=_RED)
            d.ellipse([c - r * 0.045, c - r * 0.045, c + r * 0.045, c + r * 0.045], fill=_RED)
    return hands


def _four(d, c, r, ink) -> None:
    """Channel 4's own, 1982 on: thin marks, the upright ones a little longer."""
    for deg in range(0, 360, 30):
        d.polygon(_bar_polygon(c, c, deg, r * (0.72 if deg % 180 == 0 else 0.76), r * 0.94, r * 0.040), fill=ink)


def _four_hands(d, c, r, ink, dt, secs) -> None:
    """Square ended, each a colour of the 4, and each running on past the middle."""
    minute = dt.minute + dt.second / 60
    for deg, out, wide, colour in ((dt.hour % 12 * 30 + minute * 0.5, 0.56, 0.075, (40, 110, 235)),
                                   (minute * 6, 0.92, 0.060, (226, 32, 32)),
                                   (dt.second * 6, 0.92, 0.036, (240, 226, 60))):
        if colour[2] != 60 or secs:
            d.polygon(_bar_polygon(c, c, deg, -r * 0.22, r * out, r * wide), fill=colour)


def _digital(d, c, r, ink, dt, secs) -> None:
    text = dt.strftime("%H:%M:%S" if secs else "%H:%M")
    f = _font(("fonts/ShareTechMono-Regular.ttf",) + _SANS, r * (0.44 if secs else 0.70))
    d.text((c, c), text, font=f, fill=ink, anchor="mm")


class Face(NamedTuple):
    label: str
    dial: Optional[Callable]
    hands: Callable = _plain_hands


DEFAULT = "regional"
FACES: Dict[str, Face] = {
    "regional": Face("ITV regional (long bar at 12)", _regional),
    "tvs": Face("TVS (bold bars at the quarters)", _tvs),
    "double": Face("Double bars at the quarters", _double),
    "minutes": Face("Fine minute marks, red second hand", _minutes, _red_hands()),
    "numbers": Face("Numbers 1 to 12", _numbers, _red_hands()),
    "roman": Face("Roman numerals", _roman),
    "dots": Face("Dots", _dots),
    "station": Face("Railway station (white dial)", _station, _red_hands((18, 18, 20), disc=True)),
    "four": Face("Channel 4, 1982 (coloured hands)", _four, _four_hands),
    "digital": Face("Digital", None, _digital),
}


@lru_cache(maxsize=16)
def _dial(face: str, size: int, ink: RGB):
    from PIL import Image, ImageDraw
    # See-through, but of the ink's own colour, or edges would come out dark.
    img = Image.new("RGBA", (size * _OVER, size * _OVER), ink + (0,))
    dial = FACES[face].dial
    if dial:
        dial(ImageDraw.Draw(img), size * _OVER / 2, size * _OVER / 2, ink)
    return img


def draw(img, box: Tuple[int, int, int, int], face: Optional[str], ink: RGB, dt, seconds: bool) -> None:
    """The clock at `dt` in the middle of `box`, straight onto `img`."""
    from PIL import ImageDraw
    face = face if face in FACES else DEFAULT
    x0, y0, x1, y1 = box
    size = max(8, min(x1 - x0, y1 - y0))
    big = _dial(face, size, tuple(ink)).copy()
    FACES[face].hands(ImageDraw.Draw(big), size * _OVER / 2, size * _OVER / 2, tuple(ink), dt, seconds)
    small = big.reduce(_OVER)
    at = (int((x0 + x1 - size) / 2), int((y0 + y1 - size) / 2))
    if img.mode == "RGBA":
        img.alpha_composite(small, (max(0, at[0]), max(0, at[1])))
    else:
        img.paste(small, at, small)
