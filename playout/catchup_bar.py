"""The bar catch-up puts along the bottom of the picture when a skip, pause or
play key is pressed: what is on, how far in it is and how long is left, with a
mark where each advert break is still to come."""

from __future__ import annotations

from typing import List

from PIL import Image, ImageDraw

from playout.epg import _ACCENT, _TEXT, _TEXT_DIM, _fit, _font
from playout.tape_shelf import _FONT_BOLD

W, H = 1040, 104
_MARK = (250, 204, 21)


def clock(seconds: float) -> str:
    s = int(max(0.0, seconds or 0.0))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def left(seconds: float) -> str:
    m = int(round(max(0.0, seconds) / 60))
    if m < 1:
        return "less than a minute left"
    return f"{m // 60} hr {m % 60} min left" if m >= 60 else f"{m} min left"


def _icon(d: ImageDraw.ImageDraw, state: str, x: int, y: int) -> None:
    """Drawn, not typed: a missing character would come out as a box."""
    def tri(at, way=1):
        d.polygon([(at, y - 11), (at, y + 11), (at + 16 * way, y)], fill=_TEXT)
    if state in ("pause", "ads"):
        d.rectangle([x + 4, y - 11, x + 10, y + 11], fill=_TEXT)
        d.rectangle([x + 18, y - 11, x + 24, y + 11], fill=_TEXT)
    elif state == "rew":
        tri(x + 15, -1)
        tri(x + 31, -1)
    elif state == "ff":
        tri(x)
        tri(x + 16)
    else:
        tri(x + 6)


def render_bar(state: str, title: str, pos: float, dur: float, breaks: List[float], note: str = ""):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, W - 1, H - 1], radius=12, fill=(8, 8, 11, 220), outline=(70, 70, 82, 220))
    if state == "ads":
        d.rounded_rectangle([22, 22, 34, 46], radius=3, fill=_MARK)
    else:
        _icon(d, state, 20, 34)
    big, small = _font(_FONT_BOLD, 24), _font(_FONT_BOLD, 18)
    right = left(dur - pos) if dur > 0 else ""
    rw = d.textlength(right, font=small)
    d.text((W - 24, 34), right, font=small, fill=_TEXT_DIM, anchor="rm")
    d.text((66, 34), _fit(d, note or title, big, int(W - 66 - 24 - rw - 24)), font=big,
           fill=_MARK if note else _TEXT, anchor="lm")
    d.text((24, 76), clock(pos), font=small, fill=_TEXT, anchor="lm")
    if dur > 0:
        d.text((W - 24, 76), clock(dur), font=small, fill=_TEXT_DIM, anchor="rm")
        x0, x1, y = 116, W - 116, 76
        d.rounded_rectangle([x0, y - 5, x1, y + 5], radius=5, fill=(66, 66, 78))
        at = x0 + (x1 - x0) * max(0.0, min(1.0, pos / dur))
        if at > x0 + 10:
            d.rounded_rectangle([x0, y - 5, at, y + 5], radius=5, fill=_ACCENT)
        for b in breaks:
            bx = x0 + (x1 - x0) * max(0.0, min(1.0, b / dur))
            d.rectangle([bx - 2, y - 5, bx + 2, y + 5], fill=_MARK)
        d.ellipse([at - 9, y - 9, at + 9, y + 9], fill=_TEXT)
    return img
