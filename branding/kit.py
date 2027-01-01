"""What every ready-made brand but the first is built from. A brand has an art.py
that draws three things (its ground, its mark and its lettering) and a music.py
with its notes; the films, the pictures and the card designs come from here, so
that all of them do the same jobs at the same moments. Coast came first:
its films are its own, and it shares the designs; the three that tell a story have
their own films too. Every one wears PiDiffusion's star (badge.py).

art: NAME, KIND, FACE, PALE, GOLD, SECOND, DARK, BANDS, EXTENT, edge(y, t),
ground(t, level), mark(size, cx, cy, k, t, glint, box), words(name, kind)."""
from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from .channel_coast.art import H, W, ease, faded, font, ramp, spaced

# film -> its title and the library it belongs in; "" is kept with the pictures.
TITLES = {"ident": ("Ident", "idents"), "short": ("Short ident", "idents"), "out": ("Into the break", "bumpers"),
          "in": ("Out of the break", "bumpers"), "goodnight": ("Goodnight", "")}
MARK_BOX, MARK_MID = (640, 306), 246        # the most room the mark has, and its middle
WORDS_BOX, WORDS_MID = (730, 178), 530


# ----------------------------------------------------------------- pictures
def mark_at(art, cx: float, cy: float, wide: float, tall: float, k: float = 1.0, t: float = 0.0, glint=None, box=(W, H), grow: float = 1.0):
    """The mark with its whole extent centred on (cx, cy), as large as fits."""
    x0, y0, x1, y1 = art.EXTENT
    size = min(wide / (x1 - x0), tall / (y1 - y0)) * grow
    return art.mark(size, cx - (x0 + x1) / 2 * size, cy - (y0 + y1) / 2 * size, k, t, glint, box)


@lru_cache(maxsize=8)
def lettering(art, wide: int, tall: int, name: str, kind: str):
    from PIL import Image
    w = art.words(name, kind)
    k = min(wide / w.width, tall / w.height)
    return w.resize((max(1, round(w.width * k)), max(1, round(w.height * k))), Image.LANCZOS)


def logo(art, width: int, words: bool = True, name: str = "", kind: Optional[str] = None):
    """The mark, with the name under it or without, on nothing."""
    from PIL import Image
    x0, y0, x1, y1 = art.EXTENT
    share = 0.62 if words else 1.0
    tall = round(width * share * (y1 - y0) / (x1 - x0))
    if words and tall > width * 0.46:
        tall = round(width * 0.46)
    im = mark_at(art, width / 2, tall / 2, width * share, tall, box=(width, tall))
    if words:
        w = lettering(art, width, width, name or art.NAME, art.KIND if kind is None else kind)
        both = Image.new("RGBA", (width, tall + round(width * 0.05) + w.height), (0, 0, 0, 0))
        both.alpha_composite(im)
        both.alpha_composite(w, ((width - w.width) // 2, tall + round(width * 0.05)))
        im = both
    return im.crop(im.getbbox())


def starred(mark, star, x: float, y: float, share: float):
    """The mark alone, as it sits in the corner of the picture, with the station's star
    at (x, y) of it, `share` of its width across: there is no line of words there to carry it."""
    from PIL import Image
    side = round(mark.width * share)
    star = star(side) if callable(star) else star.resize((side, side), Image.NEAREST)
    left, top = round(mark.width * x - side / 2), round(mark.height * y - side / 2)
    l, t = max(0, -left), max(0, -top)
    im = Image.new("RGBA", (max(mark.width + l, left + l + side), max(mark.height + t, top + t + side)), (0, 0, 0, 0))
    im.alpha_composite(mark, (l, t))
    im.alpha_composite(star, (left + l, top + t))
    return im.crop(im.getbbox())


def pictures(art, folder: Path, name: str, kind: str, scene=None) -> Dict[str, Path]:
    """The logo, the mark alone, and the ground lit, dimmed and with the logo on it
    (as `scene` arranges it, for a brand with its own idea of that)."""
    folder.mkdir(parents=True, exist_ok=True)
    out = {k: folder / f"{k}.png" for k in ("logo", "mark", "sea", "night", "holder")}
    logo(art, 1000, name=name, kind=kind).save(out["logo"])
    alone = logo(art, 700, words=False)
    star = getattr(art, "ON_MARK", None)                    # where its star goes, if its mark has none in it
    (starred(alone, star[0](), *star[1:]) if star else alone).save(out["mark"])
    art.ground(2.0, 0.85).convert("RGB").save(out["sea"])
    art.ground(2.0, 0.25).convert("RGB").save(out["night"])
    (scene(2.0, 1.0, name, kind) if scene else _scene(art, 2.0, 1.0, name, kind)).convert("RGB").save(out["holder"])
    return out


def _scene(art, t: float, level: float, name: str, kind: str):
    c = art.ground(t, level)
    c.alpha_composite(mark_at(art, W / 2, MARK_MID, *MARK_BOX, t=t))
    w = lettering(art, *WORDS_BOX, name, kind)
    c.alpha_composite(w, ((W - w.width) // 2, round(WORDS_MID - w.height / 2)))
    return c


# -------------------------------------------------------------------- films
def _settle(t: float, when: float) -> float:
    k = t - when
    return 0.0 if k < 0 else 0.05 * math.exp(-k * 4.2) * math.sin(k * 13)


def _dipped(c, k: float):
    from PIL import Image
    return c if k >= 1 else Image.blend(Image.new("RGBA", c.size, (0, 0, 0, 255)), c, max(0.0, k))


def _uncovered(im, k: float):
    """From left to right, with a soft edge."""
    import numpy as np
    from PIL import Image, ImageChops
    if k >= 1:
        return im
    x = np.arange(im.width) / im.width
    a = np.clip((k * 1.25 - x) / 0.25, 0, 1) * 255
    im = im.copy()
    im.putalpha(ImageChops.multiply(im.getchannel("A"), Image.fromarray(np.tile(a.astype(np.uint8), (im.height, 1)))))
    return im


def films(art, lands: Optional[Dict[str, float]] = None, shines: Optional[Dict[str, float]] = None) -> Dict[str, tuple]:
    """film -> (its picture at a moment, its seconds). They land when the music of
    the same name does: see score.py, or `lands` for music of its own, and `shines` for when
    the light goes over an ident's mark."""
    lands = {"ident": 3.6, "short": 1.25, "out": 0.6, "in": 0.6, **(lands or {})}
    shines = shines or {}
    def arriving(t: float, begin: float, lands: float) -> float:
        k = ramp(t, begin, lands)
        return (1 - (1 - k) ** 2.2) if t < lands else 1 + _settle(t, lands)

    def _ident(t, secs, begin, lands, name, kind, level=None, shine=None):
        c = art.ground(t, ease(ramp(t, 0.0, lands)) if level is None else level)
        glint = ramp(t, shine or lands + 1.0, (shine or lands + 1.0) + 1.1)
        c.alpha_composite(mark_at(art, W / 2, MARK_MID, *MARK_BOX, k=arriving(t, begin, lands), t=t, glint=glint if 0 < glint < 1 else None))
        if t > lands - 0.05:
            w = _uncovered(lettering(art, *WORDS_BOX, name, kind), ease(ramp(t, lands - 0.05, lands + 0.7)))
            c.alpha_composite(w, ((W - w.width) // 2, round(WORDS_MID - w.height / 2)))
        return c

    def ident(t, name=art.NAME, kind=art.KIND):
        return _dipped(_ident(t, 9.0, 0.5, lands["ident"], name, kind, shine=shines.get("ident")), min(ramp(t, 0, 0.35), 1 - ramp(t, 8.5, 8.95)))

    def short(t, name=art.NAME, kind=art.KIND):
        return _dipped(_ident(t, 5.0, -0.1, lands["short"], name, kind, shine=shines.get("short")), min(ramp(t, 0, 0.35), 1 - ramp(t, 4.5, 4.95)))

    def out(t, name=art.NAME, kind=art.KIND):
        """The mark comes in and goes again, out of the way of the adverts."""
        c = art.ground(t + 3, 1.0)
        gone = ease(ramp(t, 1.5, 2.1))
        im = mark_at(art, W / 2, H * 0.47, 760, 400, k=arriving(t, -0.25, lands["out"]), t=t, grow=1 + 0.35 * gone)
        c.alpha_composite(faded(im, 1 - gone))
        return _dipped(c, min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))

    def back(t, name=art.NAME, kind=art.KIND):
        return _dipped(_ident(t + 3, 0, 2.75, 3 + lands["in"], name, kind, 1.0), min(ramp(t, 0, 0.12), 1 - ramp(t, 2.15, 2.36)))

    def goodnight(t, name=art.NAME, kind=art.KIND):
        """The lights go down, and it says goodnight."""
        gone = ease(ramp(t, 45, 52))
        c = art.ground(t, 1 - ease(ramp(t, 4, 44)))
        c.alpha_composite(faded(mark_at(art, W / 2, MARK_MID, *MARK_BOX, t=t), 1 - gone))
        w = lettering(art, *WORDS_BOX, name, kind)
        c.alpha_composite(faded(w, 1 - ease(ramp(t, 15, 17))), ((W - w.width) // 2, round(WORDS_MID - w.height / 2)))
        g = spaced("Goodnight", font(74, art.FACE), art.PALE, 5)
        c.alpha_composite(faded(g, ease(ramp(t, 17.5, 19.5)) * (1 - gone)), ((W - g.width) // 2, round(WORDS_MID - g.height / 2)))
        return _dipped(c, min(ramp(t, 0, 1.2), 1 - ease(ramp(t, 54, 63))))

    return {"ident": (ident, 9.0), "short": (short, 5.0), "out": (out, 2.4), "in": (back, 2.4), "goodnight": (goodnight, 64.0)}


# ------------------------------------------------------------------ designs
def _hex(c) -> str:
    return "#%02x%02x%02x" % tuple(c)


def designs(files: Dict[str, str], pale: str, gold: str, second: str, dark: str, bold: str, semi: str, shade: float = 0.35,
            face: str = "double", stroke: str = "lines", middle: bool = False, head: float = 1.0, body: float = 1.0) -> List[Dict[str, Any]]:
    """The cards: the same set for every brand, in its colours and lettering.
    `shade` darkens the ground behind a page of writing. What each has of its own:
    `face`, its clock's; `stroke`, what is under a heading (lines, film, blocks or
    lamps); `middle`, headings in the middle; `head` and `body`, for lettering that
    is wider or narrower than most."""
    def _box(x: float, y: float, w: float, h: float) -> Dict[str, float]:
        return {"x_frac": x, "y_frac": y, "w_frac": w, "h_frac": h}

    def _text(text: str, x, y, w, h, size: int, colour: str = pale, align: str = "left", valign: str = "middle", font: str = semi):
        return {"type": "text", "text": text, "font_file": font, "font_size": round(size * (head if font == bold and bold != semi else body)), "color": colour,
                "align": align, "valign": valign, **_box(x, y, w, h)}

    def _rect(x, y, w, h, colour: str, opacity: float = 1.0):
        return {"type": "rect", "fill_color": colour, "opacity": opacity, **_box(x, y, w, h)}

    def _lines(x, y, w):
        """What goes under a heading."""
        if stroke == "film":                                # its two edges, and the holes
            n = round(w / 0.028)
            return [_rect(x, y, w, 0.020, gold), *[_rect(x + (i + 0.3) * w / n, y + 0.006, 0.4 * w / n, 0.008, dark) for i in range(n)]]
        if stroke == "blocks":
            n = round(w / 0.05)
            return [_rect(x + i * w / n, y, w / n * 0.86, 0.018, (gold, second, pale)[i % 3]) for i in range(n)]
        if stroke == "lamps":
            n = round(w / 0.021)
            return [_rect(x + i * w / n, y + 0.003, 0.0075, 0.0133, (pale, second, gold)[i % 3]) for i in range(n)]
        return [_rect(x, y, w, 0.006, gold), _rect(x, y + 0.012, w, 0.006, second)]

    def _heading(text: str, y: float, h: float, size: int):
        return _text(text, 0.18 if middle else 0.08, y, 0.64 if middle else 0.72, h, size, font=bold, align="center" if middle else "left")

    def on(which: str) -> Dict[str, Any]:
        return {"type": "image", "image_path": files[which], "frame": False}

    def mark(x, y, w, h, which: str = "mark"):
        return {"type": "logo", "fit": "contain", "image_path": files[which], **_box(x, y, w, h)}

    corner = mark(0.83, 0.05, 0.11, 0.12)
    poster = {"type": "image", "source": "poster", "image_path": "", "fit": "cover", "fade_edge": "left", "fade_amount": 0.6}

    def listing(first: int, last: int):
        return {"key": f"day{first}", "name": f"Start-up, programmes {first} to {last}", "kinds": ["startup_more"], "background": on("sea"),
                "elements": [_rect(0, 0, 1, 1, dark, shade), _heading("{day} on {station_name}", 0.06, 0.12, 54),
                             *_lines(0.08, 0.195, 0.84), corner,
                             _text(f"{{listings_{first}_{last}}}", 0.08, 0.25, 0.84, 0.68, 36, valign="top")]}

    promos: List[Dict[str, Any]] = []
    for i in range(5):
        y = 0.30 + i * 0.118
        promos += [_text(f"{{promo{i + 1}_time}}", 0.10, y, 0.13, 0.08, 42, gold), _text(f"{{promo{i + 1}_title}}", 0.24, y, 0.68, 0.08, 42)]
    days: List[Dict[str, Any]] = []
    for i in range(1, 6):
        y = 0.26 + (i - 1) * 0.135
        days += [_text(f"{{day{i}_label}}", 0.08, y, 0.20, 0.11, 42, gold, font=bold), _text(f"{{day{i}_cond}}", 0.30, y, 0.40, 0.11, 42),
                 _text(f"{{day{i}_high}}  {{day{i}_low}}", 0.70, y, 0.22, 0.11, 42, align="right")]
    return [
        {"key": "next", "name": "Coming up next", "kinds": ["break_cap", "promo"], "background": on("sea"),
         "elements": [{**poster, **_box(0.30, 0, 0.70, 1)}, _rect(0, 0.74, 1, 0.26, dark, 0.72), *_lines(0, 0.74, 1),
                      _text("{title}", 0.07, 0.775, 0.86, 0.18, 52, font=bold), mark(0.05, 0.06, 0.16, 0.17)]},
        {"key": "startup", "name": "Start-up", "kinds": ["startup"], "background": on("holder"), "hold": 0.0,
         "elements": [_text("Programmes begin shortly", 0.1, 0.915, 0.8, 0.07, 28, align="center")]},
        listing(1, 9), listing(10, 18), listing(19, 27),
        {"key": "clock", "name": "Clock", "kinds": ["clock"], "background": on("night"), "hold": 0.0,
         "elements": [{"type": "clock", "face": face, "color": pale, **_box(0.33, 0.07, 0.34, 0.604)},
                      mark(0.38, 0.70, 0.24, 0.25, "logo")]},
        {"key": "holder", "name": "Holder", "kinds": ["holder"], "background": on("holder"), "hold": 0.0,
         "elements": [_text(" ", 0.1, 0.92, 0.8, 0.06, 20)]},
        {"key": "catchup", "name": "Catch-up", "kinds": ["catchup"], "background": on("holder"), "hold": 7.0,
         "elements": [_text("Another chance to see", 0.1, 0.915, 0.8, 0.07, 30, gold, "center")]},
        {"key": "strap", "name": "Trailer strap", "kinds": ["promo_strap"], "background": {"type": "transparent"},
         "elements": [_rect(0, 0.80, 1, 0.13, dark, 0.84), *_lines(0, 0.788, 1), _text("{title}", 0.07, 0.80, 0.60, 0.13, 40, font=bold),
                      _text("{time_12h}", 0.66, 0.80, 0.16, 0.13, 40, gold, "right"), mark(0.85, 0.815, 0.09, 0.10)]},
        {"key": "lineup", "name": "Evening line-up", "kinds": ["promo_lineup"], "background": on("sea"),
         "elements": [{**poster, **_box(0.42, 0, 0.58, 1)}, _rect(0, 0, 1, 1, dark, 0.45),
                      _heading("{when} on {station_name}", 0.06, 0.13, 56), *_lines(0.08, 0.215, 0.84), corner, *promos]},
        {"key": "window", "name": "Film in a window", "kinds": ["film_window"], "background": on("night"),
         "elements": [_rect(0.2325, 0.0611, 0.535, 0.7178, gold),
                      {"type": "image", "source": "film", "image_path": "", "fit": "cover", **_box(0.2375, 0.07, 0.525, 0.70)},
                      mark(0.07, 0.81, 0.14, 0.15), _text("Goodnight from {station_name}", 0.22, 0.82, 0.56, 0.13, 50, align="center")]},
        {"key": "chart", "name": "Weather map", "kinds": ["weather_map"], "background": on("sea"), "hold": 12.0,
         "elements": [_heading("Weather", 0.04, 0.12, 58), *_lines(0.08, 0.17, 0.84), corner,
                      {"type": "image", "source": "weather_chart", "image_path": "", "fit": "contain", **_box(0.06, 0.21, 0.88, 0.75)}]},
        {"key": "weather", "name": "Weather", "kinds": ["weather"], "background": on("sea"),
         "elements": [_heading("Weather", 0.04, 0.12, 58), *_lines(0.08, 0.17, 0.84), corner,
                      {"type": "image", "source": "weather_chart", "image_path": "", "fit": "contain", **_box(0.06, 0.21, 0.88, 0.75)}]},
        {"key": "days", "name": "Weather, the days ahead", "kinds": ["weather_5day"], "background": on("sea"), "hold": 12.0,
         "elements": [_rect(0, 0, 1, 1, dark, shade), _heading("{outlook_heading}", 0.04, 0.12, 54),
                      *_lines(0.08, 0.17, 0.84), corner, *days]},
    ]


def sequences(files: Dict[str, str], ids: Dict[str, str], weather: bool = True) -> List[Dict[str, Any]]:
    """`weather`: its map between programmes, for a channel whose teletext has the weather too."""
    def film(what: str) -> Dict[str, Any]:
        return {"type": "bumper", "path": files[what], "title": TITLES[what][0], "voice": "off"}

    def ident(what: str, voice: str) -> Dict[str, Any]:
        return {"type": "ident", "pick": "one", "path": files[what], "title": TITLES[what][0], "voice": voice}

    def card(key: str, hold: float, voice: str = "off", **more) -> Dict[str, Any]:
        return {"type": "card", "pick": "one", "asset_id": ids[key], "hold": hold, "voice": voice, **more}

    fade = {"type": "fade", "seconds": 0.5, "voice": "off"}
    one_of = [{"type": t, "count": 2, "possibility": True, "voice": "off"} for t in ("coming_up", "on_tomorrow")]
    one_of += [card("chart", 12, "default", possibility=True)] if weather else []
    for step in one_of[:-1]:
        step["or_next"] = True
    return [
        {"name": "Break in a programme", "use_at": ["break"],
         "steps": [{"type": "break_end_card", "voice": "off"}, fade, film("out"), {"type": "advert_break", "voice": "off"},
                   film("in"), {"type": "break_resume_card", "voice": "off"}]},
        {"name": "Between programmes", "use_at": ["programme_junction"],
         "steps": [fade, {"type": "advert_break", "voice": "off"}, *one_of, ident("ident", "default")]},
        {"name": "Start-up", "use_at": ["startup"], "music": {"source": "", "path": files["startup"], "volume_db": -6.0, "enabled": True},
         "steps": [{**fade, "seconds": 1.5}, {"type": "startup_caption", "hold": 90, "voice": "off"}, card("day1", 60), card("day10", 60),
                   card("day19", 60), {"type": "clock", "seconds": 12, "voice": "default"}]},
        {"name": "Closedown", "use_at": ["closedown"],
         "steps": [card("clock", 30, "default"), film("goodnight"), {**fade, "seconds": 2},
                   {"type": "teletext", "seconds": 30, "hold": 7200, "voice": "off"},
                   {"type": "standby", "mode": "static", "voice": "off"}]},
    ]
