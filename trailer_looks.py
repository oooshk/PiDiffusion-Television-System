"""Animated looks for the promo trailers that somebody has designed: Presentation ›
Producer › Animated trailers.

A design is how the picture changes, what is behind, four colours, a typeface, a word
and how the logo arrives. From that come the same moving parts as the looks that are
built in (playout/promo_looks.py), which asks here for any whose name begins "own-".
Kept per channel in trailer_looks.json; a channel has none until it is given one.

Everything is drawn by a process of its own: python -m trailer_looks '{"do": ...}'.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

FILE = "trailer_looks.json"
OWN = "own-"
MOST = 20
VERSION = 1
SAMPLES = Path("cache/trailer_samples")

MOTIONS = {"sweep": "Sweep across", "wave": "Wave across", "diagonal": "Slash across", "blinds": "Blinds",
           "blocks": "Blocks", "doors": "Doors", "iris": "Circle"}
GROUNDS = {"glow": "A soft moving glow", "plain": "Plain, shaded", "rays": "Turning rays", "stripes": "Moving stripes",
           "dots": "Dots", "picture": "A picture of your own"}
ARRIVALS = {"rise": "Rises", "grow": "Grows", "turn": "Turns round", "drop": "Drops and bounces", "slide": "Slides in"}
COLOURS = {"back": "Background colour", "second": "Second colour", "accent": "Times and lines", "words": "Words"}
_BOLD = "fonts/BarlowSemiCondensed-Bold.ttf"

# A start for somebody with a blank page.
STARTERS: List[Dict[str, Any]] = [
    {"name": "Blue evening", "motion": "sweep", "ground": "glow", "arrival": "rise", "font": "fonts/TitilliumWeb-Bold.ttf",
     "colours": {"back": "#0b1f4b", "second": "#2f6fd6", "accent": "#ffc845", "words": "#ffffff"}},
    {"name": "Saturday lights", "motion": "iris", "ground": "rays", "arrival": "grow", "font": "fonts/Righteous-Regular.ttf",
     "colours": {"back": "#5a0f3c", "second": "#e0417a", "accent": "#ffd23f", "words": "#fff6e5"}},
    {"name": "Building blocks", "motion": "blocks", "ground": "plain", "arrival": "drop", "font": "fonts/RussoOne-Regular.ttf",
     "colours": {"back": "#14213d", "second": "#e63946", "accent": "#ffd60a", "words": "#ffffff"}},
    {"name": "Late film", "motion": "doors", "ground": "glow", "arrival": "rise", "font": "fonts/FiraSansCondensed-Bold.ttf",
     "colours": {"back": "#16080a", "second": "#8c1c26", "accent": "#e0b25b", "words": "#f5ead6"}},
    {"name": "Seaside", "motion": "wave", "ground": "stripes", "arrival": "slide", "font": "fonts/Barlow-Bold.ttf",
     "colours": {"back": "#0a5c6b", "second": "#25b0b5", "accent": "#ffe08a", "words": "#ffffff"}},
    {"name": "Computer age", "motion": "blinds", "ground": "dots", "arrival": "turn", "font": "fonts/VT323-Regular.ttf",
     "colours": {"back": "#101030", "second": "#6a3df0", "accent": "#4df0c0", "words": "#f0f0ff"}},
]

# When things happen, in seconds, as in promo_looks.LOOKS.
TIMES = {"open": {"secs": 3.7, "clear": 3.6}, "wipe": {"secs": 1.7, "shut": 0.45, "opens": 1.07, "clear": 1.6},
         "end": {"secs": 1.6}}


# ------------------------------------------------------------------ kept on disk
_lock = threading.Lock()


def _path() -> Path:
    """This channel's own file, there or not: never another's in its place."""
    import channels
    return Path(channels.config_write_path(FILE))


def designs() -> List[Dict[str, Any]]:
    """This channel's designs, in the order they were made."""
    try:
        raw = json.loads(_path().read_text(encoding="utf-8")).get("looks")
    except (OSError, ValueError, AttributeError):
        return []
    out = []
    for r in raw if isinstance(raw, list) else []:
        try:
            out.append({"id": r["id"], **tidy(r, strict=False)})
        except (ValueError, KeyError, TypeError):
            logger.warning("A trailer design could not be read and is left out")
    return out


def get(look: str) -> Optional[Dict[str, Any]]:
    return next((d for d in designs() if d["id"] == look), None) if str(look).startswith(OWN) else None


def about(d: Dict[str, Any]) -> Dict[str, Any]:
    """A design as an entry of promo_looks.LOOKS."""
    return {**TIMES, "family": "own", "label": f"{d['name']} (your own design)", "design": d}


def mark(d: Dict[str, Any]) -> str:
    """Changes when what is drawn would."""
    what = {k: v for k, v in d.items() if k not in ("id", "name")}
    for k in ("picture", "logo"):
        try:
            what[k + "@"] = int(Path(d[k]).stat().st_mtime) if d.get(k) else 0
        except OSError:
            what[k + "@"] = 0
    return hashlib.sha1(f"{VERSION}{json.dumps(what, sort_keys=True)}".encode()).hexdigest()[:12]


def _own_picture(path: Any, what: str, strict: bool) -> str:
    """A picture on this machine that the Producer could use: under graphics/ only."""
    if not path:
        return ""
    p, root = Path(str(path)), Path("graphics").resolve()
    if not p.resolve().is_relative_to(root) or p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        raise ValueError(f"choose {what} from the list, or send one")
    if strict and not p.is_file():
        raise ValueError(f"{what} is no longer there")
    return str(p)


def tidy(raw: Dict[str, Any], strict: bool = True) -> Dict[str, Any]:
    """A design with nothing in it that cannot be drawn. ValueError, in words."""
    if not isinstance(raw, dict):
        raise ValueError("there is nothing in it")
    name = re.sub(r"\s+", " ", str(raw.get("name") or "")).strip()[:40]
    if not name:
        raise ValueError("give it a name")
    out: Dict[str, Any] = {"name": name}
    for key, known, normal in (("motion", MOTIONS, "sweep"), ("ground", GROUNDS, "glow"), ("arrival", ARRIVALS, "rise")):
        out[key] = raw.get(key, normal)
        if out[key] not in known:
            raise ValueError(f"there is no such {key}")
    given = raw.get("colours") if isinstance(raw.get("colours"), dict) else {}
    out["colours"] = {}
    for key in COLOURS:
        c = str(given.get(key) or STARTERS[0]["colours"][key]).lower()
        if not re.fullmatch(r"#[0-9a-f]{6}", c):
            raise ValueError(f"{c} is not a colour")
        out["colours"][key] = c
    font = str(raw.get("font") or _BOLD)
    if Path(font).parent != Path("fonts") or Path(font).suffix.lower() not in (".ttf", ".otf") or (strict and not Path(font).is_file()):
        raise ValueError("choose a typeface from the list")
    out["font"] = font
    out["word"] = re.sub(r"\s+", " ", str(raw.get("word") or "")).strip()[:20] or "TONIGHT"
    out["picture"] = _own_picture(raw.get("picture"), "the picture", strict)
    out["logo"] = _own_picture(raw.get("logo"), "the logo", strict)
    if out["ground"] == "picture" and not out["picture"]:
        raise ValueError("choose the picture that goes behind")
    try:
        out["dim"] = max(0, min(90, int(raw.get("dim", 45))))
    except (TypeError, ValueError):
        raise ValueError("how dark the picture is must be a number") from None
    return out


def save(raw: Dict[str, Any], look: Optional[str] = None) -> Dict[str, Any]:
    """Keep a new design, or a changed one."""
    d = tidy(raw)
    with _lock:
        have = designs()
        if any(x["name"].lower() == d["name"].lower() and x["id"] != look for x in have):
            raise ValueError(f"there is one called {d['name']} already")
        if look:
            if not any(x["id"] == look for x in have):
                raise ValueError("that design is no longer there")
            have = [{"id": look, **d} if x["id"] == look else x for x in have]
        else:
            if len(have) >= MOST:
                raise ValueError(f"{MOST} is the most a channel can keep: delete one first")
            look = OWN + uuid.uuid4().hex[:8]
            have.append({"id": look, **d})
        _write(have)
    return {"id": look, **d}


def delete(look: str) -> None:
    import promo_reels
    now = promo_reels.settings()
    if look in (now["look"], *(now["mix"] if now["look"] == "mix" else [])):
        raise ValueError("this channel's trailers use it: choose another look for them first")
    with _lock:
        have = designs()
        if not any(x["id"] == look for x in have):
            raise ValueError("that design is no longer there")
        _write([x for x in have if x["id"] != look])


def _write(looks: List[Dict[str, Any]]) -> None:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps({"looks": looks}, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def hard_to_read(d: Dict[str, Any]) -> str:
    """What is wrong with the colours, if the words will not show up on them."""
    def light(c: str) -> float:
        v = [int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        v = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
        return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]

    def apart(a: str, b: str) -> float:
        hi, lo = sorted((light(a), light(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)
    c = d["colours"]
    bad = [n for n, k in (("words", "words"), ("times", "accent")) if apart(c[k], c["back"]) < 3]
    return f"The {' and the '.join(bad)} will be hard to read on that background." if bad else ""


# ------------------------------------------------------------------ drawing
def _rgb(c: str) -> Tuple[int, int, int]:
    return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)


@lru_cache(maxsize=1)
def _grid():
    import numpy as np
    from playout.promo_looks import H, W
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    return x / W, y / H


_BAND = 0.26        # how wide the colours at the edge are, of the whole journey


def _order(motion: str, leaving: bool, t: float):
    """When each point of the screen is covered (or uncovered), from 0 to 1."""
    import numpy as np
    x, y = _grid()
    if motion == "wave":
        lip = 0.055 * np.sin(y * 7.0 + t * 5) + 0.02 * np.sin(y * 19 + t * 8)
        return np.clip((1 - x + lip + 0.075) / 1.15, 0, 1)
    if motion == "diagonal":
        return (1 - x) * 0.68 + y * 0.32
    if motion == "blinds":
        return ((y * 6) % 1.0) * 0.72 + (1 - x) * 0.28
    if motion == "blocks":
        from playout.promo_looks import H, W
        n = np.random.default_rng(7 if leaving else 3).permutation(9 * 16).reshape(9, 16) / 143.0
        f = np.repeat(np.repeat(n, H // 9, 0), W // 16, 1).astype(np.float32)
        return f * 0.7 + (1 - x) * 0.3
    if motion == "doors":
        f = np.abs(2 * x - 1)
        return f if leaving else 1 - f
    if motion == "iris":
        r = np.hypot((x - 0.5) * 16, (y - 0.5) * 9) / math.hypot(8, 4.5)
        return r if leaving else 1 - r
    return 1 - x


def _bands(colour, depth, d: Dict[str, Any]) -> None:
    """The colours at a moving edge, on top of `colour`: `depth` is how far in from it."""
    import numpy as np
    c = d["colours"]
    for upto, k in ((3, "second"), (2, "words"), (1, "accent")):
        reach = _BAND * upto / 3 if k != "words" else _BAND * 0.42
        on = np.clip((reach - depth) * 260, 0, 1)[..., None]
        colour += (np.array(_rgb(c[k]), np.float32) - colour) * on


@lru_cache(maxsize=2)
def _picture(path: str, dim: int):
    """A picture filling a little more than the screen, darkened."""
    import numpy as np
    from PIL import Image, ImageOps
    from playout.promo_looks import H, W
    try:
        im = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    except OSError:
        im = Image.new("RGB", (W, H), (40, 40, 40))
    im = ImageOps.fit(im, (W + 96, H + 54), Image.LANCZOS)
    return np.asarray(im).astype(np.float32) * (1 - dim / 100)


def ground(d: Dict[str, Any], t: float):
    """What is behind, as an array of colours."""
    import numpy as np
    from playout.promo_looks import H, W
    x, y = _grid()
    kind, c = d["ground"], d["colours"]
    if kind == "picture":
        a = _picture(d["picture"], d["dim"])
        k = min(1.0, t / 4)
        ox, oy = int(48 + 44 * k), int(27 - 20 * k)
        return a[oy:oy + H, ox:ox + W].copy()
    back, second = np.array(_rgb(c["back"]), np.float32), np.array(_rgb(c["second"]), np.float32)
    a = back * (1.28 - 0.56 * y)[..., None]
    if kind == "glow":
        cx, cy = 0.5 + 0.24 * math.cos(t * 0.8), 0.40 + 0.10 * math.sin(t * 1.1)
        k = np.exp(-(((x - cx) * 1.9) ** 2 + ((y - cy) * 1.5) ** 2) * 2.4) * 0.62
    elif kind == "rays":
        turn = np.arctan2(y - 1.12, (x - 0.5) * 16 / 9) / math.pi * 12 + t * 0.5
        k = np.clip((np.abs(turn % 2 - 1) - 0.5) * 40 + 0.5, 0, 1) * 0.38 * (1.15 - np.abs(y - 0.5))
    elif kind == "stripes":
        k = np.clip((np.abs((x * 16 / 9 + y + t * 0.05) * 7 % 2 - 1) - 0.5) * 50 + 0.5, 0, 1) * 0.30
    elif kind == "dots":
        u, v = (x * 48 + t * 0.6) % 1 - 0.5, (y * 27) % 1 - 0.5
        size = 0.06 + 0.40 * np.clip(y * 1.1 - 0.1 + 0.18 * math.sin(t), 0, 1)
        k = np.clip((size - np.hypot(u, v)) * 14, 0, 1) * 0.60
    else:
        return a
    return a + (second - a) * k[..., None]


def _sized(path: str, wide: int, tall: int):
    from playout.promo_looks import _art
    m = _art(path, wide)
    return m if m.height <= tall else _art(path, max(1, round(wide * tall / m.height)))


def _arrive(c, mark, d: Dict[str, Any], k: float, cx: float, cy: float) -> None:
    """The logo, `k` of the way in."""
    from PIL import Image
    from playout.promo_looks import W, _ease, _put, _turned
    if k <= 0:
        return
    how, e, seen = d["arrival"], _ease(k), min(1.0, k * 2.5)
    if how == "grow" and k < 1:
        s = 0.25 + 0.75 * (e + 0.10 * math.sin(e * math.pi))
        mark = mark.resize((max(1, round(mark.width * s)), max(1, round(mark.height * s))), Image.BILINEAR)
    elif how == "turn" and k < 1:
        mark = _turned(mark, 88 * (1 - e))
    elif how == "drop":
        fall = (k / 0.55) ** 2 if k < 0.55 else 1 - 0.13 * math.sin((k - 0.55) / 0.45 * math.pi)
        cy -= (1 - fall) * (cy + mark.height / 2)
        seen = 1.0
    elif how == "slide":
        cx += (1 - e) * (W - cx + mark.width / 2)
        seen = 1.0
    elif how == "rise":
        cy += 70 * (1 - e)
    _put(c, mark, cx, cy, seen)


def _line(c, d: Dict[str, Any], x: float, y: float, w: float) -> None:
    from PIL import ImageDraw
    if w >= 1:
        p = ImageDraw.Draw(c)
        p.rectangle([x, y, x + w, y + 4], fill=_rgb(d["colours"]["accent"]) + (255,))
        p.rectangle([x, y + 9, x + w, y + 12], fill=_rgb(d["colours"]["second"]) + (255,))


@lru_cache(maxsize=16)
def _evened(font: str, px: int):
    """A typeface at the size where its capitals are as tall as the others'."""
    from playout.promo_looks import _font
    box = _font(font, 100).getbbox("H")
    return _font(font, max(8, min(px * 2, round(px * 70 / max(20, box[3] - box[1])))))


def _face(d: Dict[str, Any], px: int):
    return _evened(d["font"], px)


def _word(d: Dict[str, Any], px: int, most: int):
    from playout.promo_looks import _words
    return _words(d["word"], _face(d, px), _rgb(d["colours"]["words"]), 8, 5, max_w=most)


def part(d: Dict[str, Any], which: str, t: float, logo: str):
    """One moment of a moving part: a picture, and how solid it is."""
    import numpy as np
    from playout.promo_looks import H, W, _clear, _ease, _image, _put, _ramp
    logo, c = d.get("logo") or logo, d["colours"]
    if which == "end":
        im = _clear()
        m = _sized(logo, 210, 130)
        _arrive(im, m, d, _ramp(t, 0.35, 1.0), W * 0.87 - m.width / 2, 108)
        _line(im, d, round(W * 0.13), 196, W * 0.74 * _ease(_ramp(t, 0.05, 1.0)))
        return im
    a = ground(d, t)
    solid = None
    if which == "open":
        im = _image(np.dstack([a * _ramp(t, -0.2, 0.5), np.full(a.shape[:2], 255.0, np.float32)]))
        _arrive(im, _sized(logo, 560, 330), d, _ramp(t, 0.45, 1.2), W / 2, H * 0.37)
        k = _ramp(t, 1.2, 1.7)
        if k:
            word = _word(d, 84, round(W * 0.84))
            _put(im, word, W / 2, H * 0.79, _ease(k))
            _line(im, d, W / 2 - 170 * _ease(k), H * 0.79 + word.height / 2 + 8, 340 * _ease(k))
        gone = _ramp(t, 2.75, 3.6)
    else:
        came = _ease(_ramp(t, 0.0, 0.43))
        if came < 1:
            depth = came * (1 + _BAND) - _order(d["motion"], False, t)
            _bands(a, depth, d)
            solid = np.clip(depth * 400, 0, 1)
        im = _image(np.dstack([a, np.full(a.shape[:2], 255.0, np.float32)]))
        seen = _ramp(t, 0.36, 0.48) * (1 - _ramp(t, 1.0, 1.12))
        if seen:
            _put(im, _sized(logo, 400, 320), W / 2, H / 2, seen)
        gone = _ramp(t, 1.04, 1.6)
    if gone:
        depth = _order(d["motion"], True, t) - (_ease(gone) * (1.02 + _BAND) - _BAND)
        b = np.asarray(im).astype(np.float32)
        colour = b[..., :3].copy()
        _bands(colour, depth, d)
        im = _image(np.dstack([colour, np.clip(depth * 400, 0, 1) * 255]))
    elif solid is not None:
        im.putalpha(_image(solid * 255))
    return im


def caption(d: Dict[str, Any], title: str, when: str):
    from playout.promo_looks import H, W, _clear, _words
    im, x, y, c = _clear(), round(W * 0.12), round(H * 0.72), d["colours"]
    big = _words(title, _face(d, 58), _rgb(c["words"]), 0, 5, max_w=round(W * 0.76))
    im.alpha_composite(big, (x, y))
    _line(im, d, x + 2, y + 92, max(260, min(big.width, 620)))
    im.alpha_composite(_words(when, _face(d, 44), _rgb(c["accent"]), 2, 4), (x, y + 108))
    return im


def lineup(d: Dict[str, Any], items: List[Tuple[str, str]]):
    from playout.promo_looks import W, _clear, _image, _words
    import numpy as np
    c, x = d["colours"], round(W * 0.13)
    a = ground(d, 2.0) * 0.55 + np.array(_rgb(c["back"]), np.float32) * 0.36
    im = _image(np.dstack([a, np.full(a.shape[:2], 255.0, np.float32)]))
    im.alpha_composite(_word(d, 84, W - 2 * x - 240), (x, 66))
    words, f, step = _clear(), _face(d, 42), min(82, 430 // max(1, len(items)))
    for i, (time, title) in enumerate(items):
        y, when = 238 + i * step, _words(time, f, _rgb(c["accent"]), 0, 4, max_w=132)
        words.alpha_composite(when, (x + 132 - when.width, y))
        words.alpha_composite(_words(title, f, _rgb(c["words"]), 0, 4, max_w=W - 2 * x - 170), (x + 170, y))
    return im, words


# ------------------------------------------------------------------ trying one out
_LIST = [("7.00", "The first programme"), ("8.30", "A comedy"), ("9.00", "The big film"), ("11.05", "Something late")]


@lru_cache(maxsize=2)
def _stand_in(second: bool):
    """Something to stand for a programme."""
    from playout.promo_looks import H, W, _font, _gradient, _image, _put, _words
    a = _image(_gradient(((196, 142, 96), (232, 196, 140), (86, 78, 70), (120, 88, 70)) if second else
                         ((120, 168, 190), (170, 200, 204), (66, 96, 74), (96, 122, 84)))).convert("RGBA")
    _put(a, _words("The next programme" if second else "A programme", _font(_BOLD, 54), (255, 255, 255), 0, 4), W / 2, H * 0.4, 0.75)
    return a


def _over(under, im):
    out = under.copy()
    out.alpha_composite(im)
    return out


def stills(d: Dict[str, Any], logo: str, out: str) -> None:
    """Four moments of it on one picture."""
    from PIL import Image
    a = _stand_in(False)
    g, w = lineup(d, _LIST)
    four = [part(d, "open", 2.3, logo), _over(a, part(d, "wipe", 0.24, logo)), _over(a, caption(d, "A programme", "7.00")),
            _over(_over(g, w), part(d, "end", 1.5, logo))]
    sheet = Image.new("RGB", (1288, 728), (255, 255, 255))
    for i, im in enumerate(four):
        sheet.paste(im.convert("RGB").resize((640, 360), Image.BILINEAR), (648 * (i % 2), 368 * (i // 2)))
    sheet.save(out, "JPEG", quality=86)


_FILM_FPS = 12.5


def film(d: Dict[str, Any], logo: str, out: str) -> None:
    """A quarter of a minute of it, without sound: the opening, a change and the line-up."""
    from PIL import Image
    from playout.promo_looks import _ramp
    a, b = _stand_in(False), _stand_in(True)
    ca, cb = _over(a, caption(d, "A programme", "7.00")), _over(b, caption(d, "The next programme", "8.30"))
    g, w = lineup(d, _LIST)
    whole = _over(g, w)
    tmp = Path(out).with_suffix(".part.mp4")
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "640x360", "-r", str(_FILM_FPS),
                          "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-r", "25",
                          "-threads", "2", "-movflags", "+faststart", str(tmp)], stdin=subprocess.PIPE)
    last, was = b"", None
    for i in range(round(13.0 * _FILM_FPS)):
        t, what = i / _FILM_FPS, None
        if t < 3.7:
            im = _over(a, part(d, "open", t, logo))
        elif t < 5.6:
            im, what = (a, "a") if t < 3.9 else (ca, "ca")
        elif t < 7.3:
            im = _over(ca if t < 6.3 else b, part(d, "wipe", t - 5.6, logo))
        elif t < 9.4:
            im, what = (b, "b") if t < 7.6 else (cb, "cb")
        elif t < 11.0:
            im = Image.blend(g, whole, _ramp(t, 9.8, 10.4))
            im = _over(im, part(d, "end", t - 9.4, logo))
        else:
            im, what = None, "end"
        if what is None or what != was:
            if im is None:
                im = _over(whole, part(d, "end", 1.6, logo))
            last = im.convert("RGB").resize((640, 360), Image.BILINEAR).tobytes()
        was = what
        p.stdin.write(last)
    p.stdin.close()
    if p.wait() != 0:
        raise SystemExit("ffmpeg failed")
    tmp.replace(out)


def _command(do: str, d: Dict[str, Any], logo: str, out: Path) -> List[str]:
    return [sys.executable, "-m", "trailer_looks", json.dumps({"do": do, "design": d, "logo": logo, "out": str(out)})]


def sheet(d: Dict[str, Any], logo: str) -> Path:
    """The stills, drawn now. A second or two."""
    f = SAMPLES / f"{mark(d)}-{hashlib.sha1(logo.encode()).hexdigest()[:6]}.jpg"
    if not f.exists():
        SAMPLES.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["nice", "-n", "19", *_command("stills", d, logo, f)], capture_output=True, text=True, timeout=60)
        if r.returncode != 0 or not f.exists():
            raise RuntimeError((r.stderr or "nothing was drawn")[-300:])
        _clear_out()
    return f


_making: Dict[str, str] = {}            # the film being made: {"name"}; and the last that failed: {"failed"}


def film_name(d: Dict[str, Any], logo: str) -> str:
    return f"{mark(d)}-{hashlib.sha1(logo.encode()).hexdigest()[:6]}"


def start_film(d: Dict[str, Any], logo: str, run: Callable[..., subprocess.CompletedProcess]) -> Tuple[str, str]:
    """(its name, "ready", "making" or "busy": one at a time)."""
    name = film_name(d, logo)
    with _lock:
        if (SAMPLES / f"{name}.mp4").exists():
            return name, "ready"
        if _making.get("name"):
            return name, "making" if _making["name"] == name else "busy"
        _making.clear()
        _making["name"] = name

    def make() -> None:
        ok = False
        try:
            SAMPLES.mkdir(parents=True, exist_ok=True)
            out = SAMPLES / f"{name}.mp4"
            r = run(_command("film", d, logo, out), 300)
            ok = r.returncode == 0 and out.exists()
            if not ok:
                logger.warning("The trailer sample could not be made: %s", (r.stderr or "")[-300:])
            _clear_out()
        except Exception:  # noqa: BLE001 - the page says so
            logger.exception("The trailer sample could not be made")
        finally:
            with _lock:
                _making.clear()
                if not ok:
                    _making["failed"] = name
    threading.Thread(target=make, daemon=True, name="trailer-sample").start()
    return name, "making"


def film_state(name: str) -> str:
    if (SAMPLES / f"{name}.mp4").exists():
        return "ready"
    return "making" if _making.get("name") == name else "failed"


def film_file(name: str) -> Optional[Path]:
    p = SAMPLES / f"{name}.mp4"
    return p if re.fullmatch(r"[0-9a-f]{12}-[0-9a-f]{6}", name) and p.exists() else None


def _clear_out(keep: int = 12) -> None:
    for kind in ("*.jpg", "*-??????.mp4"):
        for old in sorted(SAMPLES.glob(kind), key=lambda p: p.stat().st_mtime, reverse=True)[keep:]:
            old.unlink(missing_ok=True)


if __name__ == "__main__":
    _a = json.loads(sys.argv[1])
    {"stills": stills, "film": film}[_a["do"]](_a["design"], _a["logo"], _a["out"])
