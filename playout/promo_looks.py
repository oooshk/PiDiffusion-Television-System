"""Period looks for the promo trailers (promo_reels.py): the moving parts.

Each goes with one of the ready-made brands (BRANDS, and Coast), and suits any logo.
Looks of somebody's own may be added to them in playout/promo_looks_own.py, which the
public copy never has: LOOKS, MOVES and CARDS as they are here. Those designed on the
page are trailer_looks.py's, and belong to one channel: every() and about() have them too.

A look has up to four moving parts, each a short film with its own cut-out:
  open  over the start of the first programme, whose sound is already heard
  wipe  over the change from one programme to the next
  end   over the line-up
and draws its own caption and line-up. The moving parts are drawn by a process of
their own (python -m playout.promo_looks), a frame at a time, once, and kept until
the logo or this file's VERSION changes: 25 s or so each on the Pi.

A cut-out film is one ordinary H.264 picture twice as high as the screen: the
colour above, how solid it is below. merge() puts the two together again.
"""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
from functools import lru_cache, partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

W, H, FPS = 1280, 720, 25
VERSION = 1
CACHE_DIR = Path("cache/promo_looks")
WORD = "TONIGHT"
PLAIN = "producer"
MIX = "mix"                     # not a look: a different one for each trailer

# secs: how long it runs. For an open, `clear` is when the programme is fully
# seen; for an end, `words` is when the names come up. For a wipe, nothing of either programme is seen between `shut` and
# `opens`, so the change is made there; `clear` as before.
# family: the looks that are mixed together unless the channel says which.
LOOKS: Dict[str, Dict[str, Any]] = {
    PLAIN: {"label": "Plain: still cards, from the Producer"},
    "coast": {"family": "coast", "label": "Coast: gold and blue waves",
              "open": {"secs": 3.7, "clear": 3.6}, "wipe": {"secs": 1.7, "shut": 0.45, "opens": 1.07, "clear": 1.6},
              "end": {"secs": 1.6}},
}
# The other ready-made brands: one set of moves, with each one's own picture,
# colours and edge (branding/<brand>/art.py).
BRANDS = {"matinee": "Matinee: a picture house", "whizzbang": "Whizzbang: a computer game",
          "limelight": "Limelight: lamps, lime and amber", "nightwave": "Nightwave: neon plain",
          "pdnn": "PDNN: the newsroom", "pdsn": "PDSN: a globe at speed"}
for _b, _label in BRANDS.items():
    LOOKS[_b] = {**LOOKS["coast"], "family": _b, "label": _label}

_LIGHT = "fonts/BarlowSemiCondensed-Medium.ttf"
_COND = "fonts/FiraSansCondensed-Regular.ttf"
_TALL = "fonts/BebasNeue-Regular.ttf"
_SLAB = "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"
_BOLD = "fonts/BarlowSemiCondensed-Bold.ttf"
_SPARE = "fonts/clearfacegothic-bold.ttf"


# ------------------------------------------------------------------ small tools
def _ease(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def _ramp(t: float, a: float, b: float) -> float:
    return min(1.0, max(0.0, (t - a) / (b - a)))


def _font(path: str, px: int):
    from PIL import ImageFont
    return ImageFont.truetype(next((p for p in (path, _SPARE) if Path(p).exists()), "fonts/FiraSans-Bold.ttf"), px)


def _gradient(corners: Tuple, w: int = W, h: int = H):
    """A picture shaded between its corners' colours: top left, top right,
    bottom left, bottom right."""
    import numpy as np
    c = np.array(corners, dtype=np.float32).reshape(2, 2, 3)
    x, y = np.linspace(0, 1, w)[None, :, None], np.linspace(0, 1, h)[:, None, None]
    return (c[0, 0] * (1 - x) * (1 - y) + c[0, 1] * x * (1 - y) + c[1, 0] * (1 - x) * y + c[1, 1] * x * y)


def _image(a):
    import numpy as np
    from PIL import Image
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


@lru_cache(maxsize=8)
def _art(path: str, width: int):
    """A logo, trimmed to what is drawn of it, `width` across."""
    from PIL import Image
    try:
        im = Image.open(path).convert("RGBA")
    except OSError:
        return Image.new("RGBA", (width, width // 2), (0, 0, 0, 0))
    im = im.crop(im.getchannel("A").point(lambda v: 255 if v > 24 else 0).getbbox() or (0, 0) + im.size)
    return im.resize((width, max(1, round(im.height * width / im.width))), Image.LANCZOS)


def _tint(im, t: float, strength: float, dark: float = 0.0):
    """Coloured light passing over chrome: a rainbow by height and time."""
    import numpy as np
    a = np.asarray(im).astype(np.float32)
    if strength > 0:
        y = np.linspace(0, 1, a.shape[0])[:, None]
        x = np.linspace(0, 0.35, a.shape[1])[None, :]
        phase = (y * 0.8 + x + t * 0.9) * 2 * math.pi
        hue = np.stack([0.5 + 0.5 * np.cos(phase + k) for k in (0, -2.1, 2.1)], axis=-1)
        light = a[..., :3].max(axis=-1, keepdims=True)
        a[..., :3] = a[..., :3] * (1 - strength) + (light * (0.12 + 0.95 * hue)) * strength
    a[..., :3] *= 1 - dark
    return _image(a)


def _put(canvas, im, cx: float, cy: float, alpha: float = 1.0) -> None:
    from PIL import Image
    if alpha < 1:
        im = im.copy()
        im.putalpha(im.getchannel("A").point(lambda v: int(v * alpha)))
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer.paste(im, (round(cx - im.width / 2), round(cy - im.height / 2)))
    canvas.alpha_composite(layer)


def _shade(im, blur: float, opacity: float):
    """The shadow an object throws on the wall behind it, with room to spread."""
    from PIL import Image, ImageFilter
    m = int(blur * 3)
    a = Image.new("L", (im.width + 2 * m, im.height + 2 * m), 0)
    a.paste(im.getchannel("A"), (m, m))
    out = Image.new("RGBA", a.size, (0, 0, 0, 0))
    out.putalpha(a.filter(ImageFilter.GaussianBlur(blur)).point(lambda v: int(v * opacity)))
    return out


def _turned(im, degrees: float, depth: int = 0, side=(52, 66, 150)):
    """An object turned about its upright middle: narrower, nearer at one side,
    and `depth` pixels thick when seen from the front."""
    import numpy as np
    from PIL import Image
    a = math.radians(degrees)
    w, h = im.size
    nw = max(3, abs(math.cos(a)) * w)
    lean = math.sin(a) * 0.16 * h
    thick = int(abs(math.sin(a)) * depth) if depth else 0
    ow, oh = int(nw + 2 + thick), int(h + 2 * abs(lean) + 2)
    top = abs(lean)

    def seen(dx: float):
        l0, l1 = top - lean, top + lean
        dst = [(dx, l0), (dx + nw, l1), (dx + nw, oh - l1), (dx, oh - l0)]
        src = [(0, 0), (w, 0), (w, h), (0, h)]
        rows, rhs = [], []
        for (x, y), (u, v) in zip(dst, src):
            rows += [[x, y, 1, 0, 0, 0, -u * x, -u * y], [0, 0, 0, x, y, 1, -v * x, -v * y]]
            rhs += [u, v]
        return im.transform((ow, oh), Image.PERSPECTIVE, tuple(np.linalg.solve(np.array(rows, float), np.array(rhs, float))),
                            Image.BICUBIC)
    out = Image.new("RGBA", (ow, oh), (0, 0, 0, 0))
    front = seen(thick if lean > 0 else 0)
    if thick:                       # its body goes back on the side that is nearer
        solid = front.getchannel("A")
        for d in range(thick, 0, -2):
            shade = 0.35 + 0.9 * (1 - d / thick)
            step = Image.new("RGBA", (ow, oh), tuple(min(255, int(v * shade)) for v in side) + (0,))
            alpha = Image.new("L", (ow, oh), 0)
            alpha.paste(solid, (-d if lean > 0 else d, 0))
            step.putalpha(alpha)
            out.alpha_composite(step)
    out.alpha_composite(front)
    return out


def _leaning(im, slant: float = 0.2):
    """Italics, for a face that has none."""
    from PIL import Image
    extra = int(im.height * slant)
    return im.transform((im.width + extra, im.height), Image.AFFINE, (1, slant, -extra, 0, 1, 0), Image.BICUBIC)


def _words(text: str, font, colour, spacing: float = 0, shadow: int = 3, max_w: Optional[int] = None):
    """Text as a picture of its own: spaced out if asked, and narrowed to fit."""
    from PIL import Image, ImageDraw, ImageFilter
    asc, desc = font.getmetrics()
    widths = [font.getlength(ch) + spacing for ch in text] if spacing else [font.getlength(text)]
    w = int(sum(widths)) + 2 * shadow + 6
    im = Image.new("RGBA", (max(1, w), asc + desc + 2 * shadow + 2), colour + (0,))

    def ink(d, dx, dy, fill):
        x = dx + 2
        for ch, cw in (zip(text, widths) if spacing else ((text, 0),)):
            d.text((x, dy), ch, font=font, fill=fill)
            x += cw
    if shadow:
        dark = Image.new("RGBA", im.size, (0, 0, 0, 0))
        ink(ImageDraw.Draw(dark), shadow, shadow, (0, 0, 0, 255))
        im.alpha_composite(dark.filter(ImageFilter.GaussianBlur(shadow * 0.5)))
    top = Image.new("RGBA", im.size, colour + (0,))
    ink(ImageDraw.Draw(top), 0, 0, colour + (255,))
    im.alpha_composite(top)
    if max_w and im.width > max_w:
        im = im.resize((max_w, im.height), Image.LANCZOS)
    return im


def _clear():
    from PIL import Image
    return Image.new("RGBA", (W, H), (0, 0, 0, 0))


# ------------------------------------------------------------------ Coast
_COAST = "fonts/TitilliumWeb-SemiBold.ttf"


def _surge(front: Optional[float], back: Optional[float], t: float):
    """A wave from the right in six colours with deep water behind them. `front`
    and `back` are where its two edges are, in screens from the left; None: past."""
    import numpy as np
    from branding.channel_coast.art import BLUES, DEEP, GOLDS, NIGHT
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    down = y[..., None] / H
    a = np.empty((H, W, 4), np.float32)
    a[..., :3] = np.array(NIGHT, np.float32) * (1 - down) + np.array(DEEP, np.float32) * down
    a[..., 3] = 255
    lip = 120 * np.sin(y / H * 4.4 + 0.7) + 26 * np.sin(y / 61 + t * 7)
    for at, way in ((front, 1), (back, -1)):
        if at is None:
            continue
        d = (x - (at * W + lip)) * way                      # how far inside the wave
        for i, colour in enumerate((*BLUES, *GOLDS)):       # gold at the very edge
            wide = (6 - i) * 46 + 13 * np.sin(y / 97 + i * 0.8 + t * 5)
            a[..., :3] += (np.array(colour, np.float32) - a[..., :3]) * np.clip(wide - d, 0, 1)[..., None]
        a[..., 3] = np.minimum(a[..., 3], np.clip(d + 0.5, 0, 1) * 255)
    return _image(a)


def _open_coast(t: float, logo: str):
    from PIL import ImageDraw
    from branding.channel_coast.art import BLUES, GOLDS, PALE, sea
    c = sea(t, _ease(_ramp(t, 0.0, 1.4)))
    d = ImageDraw.Draw(c)
    for i, colour in enumerate((*BLUES, *GOLDS)):           # six ribbons run in along the horizon
        k = _ease(_ramp(t, 0.05 + 0.09 * i, 1.0 + 0.09 * i))
        calm = 1 - 0.75 * _ease(_ramp(t, 0.8, 2.0))
        xs = [W + 20 - n * (W + 40) * k / 90 for n in range(91)]
        ys = [H * 0.80 - 19 * i + (10 + 34 * calm) * math.sin(v / 210 + t * 3 + i * 0.22) for v in xs]
        if k:
            half = [7.5 * min(1.0, (90 - n) / 14) for n in range(91)]
            d.polygon([(v, w - h) for v, w, h in zip(xs, ys, half)]
                      + [(v, w + h) for v, w, h in reversed(list(zip(xs, ys, half)))], fill=colour + (255,))
    mark = _art(logo, 560)
    if mark.height > 330:
        mark = _art(logo, round(560 * 330 / mark.height))
    k = _ease(_ramp(t, 0.75, 1.45))
    _put(c, mark, W / 2, H * 0.33 + 46 * (1 - k), k)
    word = _words(WORD, _font(_COAST, 58), PALE, 16, 4)
    _put(c, word, W / 2, H * 0.90, _ease(_ramp(t, 1.4, 1.9)))
    away = _ramp(t, 2.75, 3.6)
    if away:
        cut = _surge(None, 1.25 - 1.75 * _ease(away), t)
        whole = cut.copy()
        whole.putalpha(255)
        from PIL import Image
        near = _surge_near(cut, 1.25 - 1.75 * _ease(away), t)
        c = Image.composite(whole, c, near)
        c.putalpha(cut.getchannel("A"))
    return c


def _surge_near(cut, back: float, t: float):
    """Where the coloured edge of a leaving wave is, for laying it over a picture."""
    import numpy as np
    from PIL import Image
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    d = (back * W + 120 * np.sin(y / H * 4.4 + 0.7) + 26 * np.sin(y / 61 + t * 7)) - x
    return Image.fromarray((np.clip(6 * 46 + 13 * np.sin(y / 97 + t * 5) - d, 0, 1) * 255).astype(np.uint8))


def _wipe_coast(t: float, logo: str):
    came, gone = _ease(_ramp(t, 0.0, 0.45)), _ease(_ramp(t, 1.02, 1.6))
    c = _surge(1.12 - 1.35 * came if came < 1 else None, 1.25 - 1.75 * gone if gone else None, t)
    seen = _ramp(t, 0.36, 0.48) * (1 - _ramp(t, 1.0, 1.1))
    if seen:
        mark = _art(logo, 400)
        _put(c, mark if mark.height < 330 else _art(logo, round(400 * 330 / mark.height)), W / 2, H / 2, seen)
    return c


def _coast_line(c, x: int, y: int, w: float, tall: int = 5) -> None:
    """Two strokes of swell, gold over blue."""
    from PIL import ImageDraw
    from branding.channel_coast.art import BLUES, GOLDS
    d = ImageDraw.Draw(c)
    for j, colour in enumerate((GOLDS[1], BLUES[1])):
        n = max(2, int(w / 6))
        up = [(x + w * i / n, y + j * (tall + 5) + 3.2 * math.sin((x + w * i / n) / 34 + j * 0.6)) for i in range(n + 1)]
        d.polygon(up + [(a, b + tall * min(1.0, (n - i) / 10)) for i, (a, b) in reversed(list(enumerate(up)))], fill=colour + (255,))


def _end_coast(t: float, logo: str):
    c = _clear()
    mark = _art(logo, 210)
    if mark.height > 140:
        mark = _art(logo, round(210 * 140 / mark.height))
    k = _ease(_ramp(t, 0.35, 0.95))
    _put(c, mark, W * 0.87 - mark.width / 2, 116 + 20 * (1 - k), k)
    run = _ease(_ramp(t, 0.05, 1.0))
    if run:
        _coast_line(c, round(W * 0.13), 200, W * 0.74 * run)
    return c


def _caption_coast(title: str, when: str):
    from branding.channel_coast.art import GOLDS, PALE
    c = _clear()
    x, y = round(W * 0.12), round(H * 0.72)
    big = _words(title, _font("fonts/TitilliumWeb-Bold.ttf", 58), PALE, 0, 5, max_w=round(W * 0.76))
    small = _words(when, _font(_COAST, 44), GOLDS[1], 2, 4)
    c.alpha_composite(big, (x, y))
    _coast_line(c, x + 2, y + 92, max(260, min(big.width, 620)))
    c.alpha_composite(small, (x, y + 104))
    return c


def _lineup_coast(items: List[Tuple[str, str]], logo: str, still: Optional[str]):
    from branding.channel_coast.art import GOLDS, PALE, sea
    c = sea(2.0, 0.8)
    x = round(W * 0.13)
    c.alpha_composite(_words(WORD, _font("fonts/TitilliumWeb-Bold.ttf", 78), PALE, 10, 4), (x, 70))
    words = _clear()
    f, step = _font(_COAST, 42), min(82, 430 // max(1, len(items)))
    for i, (time, title) in enumerate(items):
        y = 238 + i * step
        t = _words(time, f, GOLDS[1], 0, 4)
        words.alpha_composite(t, (x + 112 - t.width, y))
        words.alpha_composite(_words(title, f, PALE, 0, 4, max_w=W - 2 * x - 150), (x + 150, y))
    return c, words


# ------------------------------------------------------- the other ready-made brands
def _brand(look: str):
    import importlib
    return importlib.import_module(f"branding.{look}.art")


def _band_wipe(look: str, front: Optional[float], back: Optional[float], t: float, near: bool = False):
    """Six bands of the brand's colours with its darkest behind them, crossing from
    the right. `front` and `back` as in _surge(). With `near`, only the bands of a
    leaving one, for laying over a picture."""
    import numpy as np
    art = _brand(look)
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    lip = art.edge(y, t)
    a = np.empty((H, W, 4), np.float32)
    a[..., :3] = np.array(art.DARK, np.float32) * (1.25 - 0.5 * y[..., None] / H)
    a[..., 3] = 255
    for at, way in ((front, 1), (back, -1)):
        if at is None:
            continue
        d = (x - (at * W + lip)) * way
        for i, colour in enumerate(art.BANDS):
            a[..., :3] += (np.array(colour, np.float32) - a[..., :3]) * np.clip((6 - i) * 44 - d, 0, 1)[..., None]
        a[..., 3] = np.minimum(a[..., 3], np.clip(d + 0.5, 0, 1) * 255)
        if near:
            a[..., 3] = np.minimum(a[..., 3], np.clip(6 * 44 - d, 0, 1) * 255)
    return _image(a)


def _sized(logo: str, wide: int, tall: int):
    mark = _art(logo, wide)
    return mark if mark.height <= tall else _art(logo, max(1, round(wide * tall / mark.height)))


def _open_brand(look: str, t: float, logo: str):
    from PIL import Image
    art = _brand(look)
    c = art.ground(t, _ease(_ramp(t, 0.0, 1.2)))
    k = _ease(_ramp(t, 0.45, 1.15))
    _put(c, _sized(logo, 560, 340), W / 2, H * 0.36 + 60 * (1 - k), k)
    _put(c, _words(WORD, _font("fonts/" + art.FACE, 78), art.PALE, 14, 5), W / 2, H * 0.80, _ease(_ramp(t, 1.2, 1.7)))
    away = _ramp(t, 2.75, 3.6)
    if away:
        at = 1.25 - 1.75 * _ease(away)
        c.alpha_composite(_band_wipe(look, None, at, t, near=True))
        whole = _band_wipe(look, None, at, t).getchannel("A")
        c.putalpha(whole)
    return c


def _wipe_brand(look: str, t: float, logo: str):
    came, gone = _ease(_ramp(t, 0.0, 0.45)), _ease(_ramp(t, 1.02, 1.6))
    c = _band_wipe(look, 1.12 - 1.35 * came if came < 1 else None, 1.25 - 1.75 * gone if gone else None, t)
    seen = _ramp(t, 0.36, 0.48) * (1 - _ramp(t, 1.0, 1.1))
    if seen:
        _put(c, _sized(logo, 400, 330), W / 2, H / 2, seen)
    return c


def _brand_line(c, art, x: int, y: int, w: float) -> None:
    from PIL import ImageDraw
    d = ImageDraw.Draw(c)
    if w >= 1:
        d.rectangle([x, y, x + w, y + 4], fill=art.GOLD + (255,))
        d.rectangle([x, y + 9, x + w, y + 13], fill=art.SECOND + (255,))


def _end_brand(look: str, t: float, logo: str):
    c = _clear()
    mark = _sized(logo, 210, 140)
    k = _ease(_ramp(t, 0.35, 0.95))
    _put(c, mark, W * 0.87 - mark.width / 2, 108 + 20 * (1 - k), k)
    _brand_line(c, _brand(look), round(W * 0.13), 196, W * 0.74 * _ease(_ramp(t, 0.05, 1.0)))
    return c


def _caption_brand(look: str, title: str, when: str):
    art = _brand(look)
    c = _clear()
    x, y, face = round(W * 0.12), round(H * 0.72), "fonts/" + art.FACE
    big = _words(title, _font(face, 60), art.PALE, 0, 5, max_w=round(W * 0.76))
    c.alpha_composite(big, (x, y))
    _brand_line(c, art, x + 2, y + 92, max(260, min(big.width, 620)))
    c.alpha_composite(_words(when, _font(face, 44), art.GOLD, 2, 4), (x, y + 108))
    return c


def _lineup_brand(look: str, items: List[Tuple[str, str]], logo: str, still: Optional[str]):
    from PIL import Image
    art = _brand(look)
    c = Image.blend(art.ground(2.0, 0.6), Image.new("RGBA", (W, H), art.DARK + (255,)), 0.55)
    x, face = round(W * 0.13), "fonts/" + art.FACE
    c.alpha_composite(_words(WORD, _font(face, 84), art.PALE, 10, 4), (x, 66))
    words = _clear()
    f, step = _font(face, 42), min(82, 430 // max(1, len(items)))
    for i, (time, title) in enumerate(items):
        y = 238 + i * step
        t = _words(time, f, art.GOLD, 0, 4)
        words.alpha_composite(t, (x + 122 - t.width, y))
        words.alpha_composite(_words(title, f, art.PALE, 0, 4, max_w=W - 2 * x - 160), (x + 160, y))
    return c, words


# ------------------------------------------------------------------ what is used
_MOVES: Dict[Tuple[str, str], Callable[[float, str], Any]] = {
    ("coast", "open"): _open_coast, ("coast", "wipe"): _wipe_coast, ("coast", "end"): _end_coast,
}
_CARDS = {"coast": (_caption_coast, _lineup_coast)}
for _b in BRANDS:
    _MOVES.update({(_b, "open"): partial(_open_brand, _b), (_b, "wipe"): partial(_wipe_brand, _b), (_b, "end"): partial(_end_brand, _b)})
    _CARDS[_b] = (partial(_caption_brand, _b), partial(_lineup_brand, _b))

_own = None
if __name__ != "__main__":          # run as a program, it is the other copy that draws
    try:
        from playout import promo_looks_own as _own
    except ImportError:
        pass
if _own is not None:
    _all = {PLAIN: LOOKS[PLAIN], **_own.LOOKS, **LOOKS}
    LOOKS.clear()
    LOOKS.update(_all)
    _MOVES.update(_own.MOVES)
    _CARDS.update(_own.CARDS)


def every() -> Dict[str, Dict[str, Any]]:
    """All the looks this channel can have: its own designs come after the plain one."""
    import trailer_looks
    own = {d["id"]: trailer_looks.about(d) for d in trailer_looks.designs()}
    return {PLAIN: LOOKS[PLAIN], **own, **LOOKS} if own else LOOKS


def about(look: str) -> Dict[str, Any]:
    """One look's entry; {} if there is none."""
    import trailer_looks
    if look in LOOKS:
        return LOOKS[look]
    d = trailer_looks.get(look)
    return trailer_looks.about(d) if d else {}


def caption(look: str, title: str, when: str, out: Path) -> Path:
    design = about(look).get("design")
    if design:
        import trailer_looks
        im = trailer_looks.caption(design, title, when)
    else:
        im = _CARDS[look][0](title, when)
    im.save(out)
    return out


def lineup(look: str, items: List[Tuple[str, str]], logo: str, ground: Path, words: Path) -> None:
    """The closing line-up in two: the ground, and the words that come up on it."""
    design = about(look).get("design")
    if design:
        import trailer_looks
        a, b = trailer_looks.lineup(design, items)
    else:
        a, b = _CARDS[look][1](items, logo, None)
    a.convert("RGB").save(ground)
    b.save(words)


def _file(look: str, part: str, logo: str) -> Path:
    mine = about(look)
    marks = [str(VERSION), look, part, WORD]
    if mine.get("design"):
        import trailer_looks
        marks.append(trailer_looks.mark(mine["design"]))
    for p in (logo, *mine.get("also", ())):
        try:
            st = Path(p).stat()
            marks.append(f"{p}:{int(st.st_mtime)}:{st.st_size}")
        except OSError:
            marks.append(str(p))
    return CACHE_DIR / f"{look}_{part}_{hashlib.sha1('|'.join(marks).encode()).hexdigest()[:12]}.mp4"


def family(look: str) -> List[str]:
    """The looks of the same channel as `look`: what is mixed unless it is told."""
    mine = about(look).get("family")
    return [k for k, v in every().items() if v.get("family") == mine] if mine else []


def moves(look: str, logo: str, run: Callable[..., subprocess.CompletedProcess]) -> Dict[str, Dict[str, Any]]:
    """The look's moving parts, drawn if they are not there yet. `run` runs a
    command politely (promo_reels._run). RuntimeError if one cannot be made."""
    out, mine = {}, about(look)
    for part in ("open", "wipe", "end"):
        timing = mine.get(part)
        if not timing:
            continue
        f = _file(look, part, logo)
        if not f.exists():
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            r = run([sys.executable, "-m", "playout.promo_looks",
                     json.dumps({"look": look, "part": part, "logo": logo, "out": str(f), "design": mine.get("design")})], 600)
            if r.returncode != 0 or not f.exists():
                raise RuntimeError(f"the {part} of {look} could not be drawn: {(r.stderr or '')[-300:]}")
            for old in CACHE_DIR.glob(f"{look}_{part}_*.mp4"):
                if old != f:
                    old.unlink(missing_ok=True)
        out[part] = {**timing, "path": str(f)}
    return out


def merge(stream: str, label: str, at: float) -> str:
    """The graph that makes a cut-out film of input `stream`, to start at `at`."""
    return (f"[{stream}]split[{label}p][{label}q];[{label}p]crop={W}:{H}:0:0,format=yuv444p[{label}c];"
            f"[{label}q]crop={W}:{H}:0:{H},lutyuv=y='clip((val-16)*255/219,0,255)',extractplanes=y[{label}m];"
            f"[{label}c][{label}m]alphamerge,setpts=PTS-STARTPTS+{at:.3f}/TB[{label}]")


def draw(look: str, part: str, logo: str, out: str, design: Optional[Dict[str, Any]] = None) -> None:
    from PIL import Image
    if design:                      # handed over: this process knows nothing of channels
        import trailer_looks
        paint, secs = partial(trailer_looks.part, design, part), trailer_looks.TIMES[part]["secs"]
    else:
        paint, secs = _MOVES[(look, part)], LOOKS[look][part]["secs"]
    n = round(secs * FPS)
    tmp = Path(out).with_suffix(".part.mp4")
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H * 2}",
                          "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
                          "-pix_fmt", "yuv420p", "-threads", "2", str(tmp)], stdin=subprocess.PIPE)
    for i in range(n):
        im = paint(i / FPS, logo)
        both = Image.new("RGB", (W, H * 2))
        both.paste(im.convert("RGB"), (0, 0))
        both.paste(im.getchannel("A").convert("RGB"), (0, H))
        p.stdin.write(both.tobytes())
    p.stdin.close()
    if p.wait() != 0:
        raise SystemExit("ffmpeg failed")
    tmp.replace(out)


if __name__ == "__main__":
    from playout import promo_looks         # the one that has any added looks
    promo_looks.draw(**json.loads(sys.argv[1]))
