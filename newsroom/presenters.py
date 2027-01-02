"""PDNN's newsreaders, at a standing desk in a newsroom full of screens. Nobody real, and
neither a man nor a woman in particular: they were sculpted and lit by
scripts/draw_newsreaders.py, and come with the code as pictures (people/).

They hardly move: a mouth, a blink, and the head a little from time to time. The room behind
them never does, so a second of them costs a Pi little more than a second of a still page."""
from __future__ import annotations

import hashlib
import math
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from branding.channel_coast.art import H, W, faded, font, ramp
from branding.pdnn import art as news
from . import looks
from .looks import art
from branding.pdnn.film import put

FPS = 25
UNIT = 74                                   # pixels to half a head, in the pictures
WHOLE, HEAD = (-2.0, -1.32, 2.0, 4.72), (-1.02, -1.32, 1.02, 1.30)      # what they show of a person, from the middle of the face
TURNS = (-5, 0, 5)                          # degrees
SHEET = [(m, shut, t) for m, shut in ((0, False), (1, False), (2, False), (3, False), (0, True), (1, True)) for t in TURNS]
WHO = "abcd"
SPORT = "c"                                 # who has the sport, always
_LOOK = 4                                   # one more whenever the room or the desk is drawn differently
TOP = 484                                   # the desk's near edge, at its middle


def cast(voices: List[str], first: str = WHO[0]) -> List[str]:
    """Who is seen reading, for each of these voices: nobody twice, while there are enough."""
    k = WHO.index(first)
    return [WHO[(k + i) % len(WHO)] for i in range(len(voices))]


@lru_cache(maxsize=4)
def _person(who: str):
    """(the whole of them, {(mouth, shut, turn): head})"""
    from PIL import Image
    im = Image.open(Path(__file__).with_name("people") / f"{who}.webp").convert("RGBA")
    size = lambda b: (round((b[2] - b[0]) * UNIT), round((b[3] - b[1]) * UNIT))      # noqa: E731
    (w, h), (a, b), n = size(WHOLE), size(HEAD), len(TURNS)
    return im.crop((0, 0, w, h)), {k: im.crop((w + a * (i % n), b * (i // n), w + a * (i % n + 1), b * (i // n + 1))) for i, k in enumerate(SHEET)}


# ------------------------------------------------------------------- the newsroom
def _tilted(im, quad):
    """`im` as it looks on a screen whose corners are at `quad`: top left, top right, bottom right, bottom left."""
    import numpy as np
    from PIL import Image
    xs, ys = [q[0] for q in quad], [q[1] for q in quad]
    x0, y0, x1, y1 = math.floor(min(xs)), math.floor(min(ys)), math.ceil(max(xs)), math.ceil(max(ys))
    rows, to = [], []
    for (u, v), (x, y) in zip(((0, 0), (im.width, 0), (im.width, im.height), (0, im.height)), quad):
        x, y = x - x0, y - y0
        rows += [[x, y, 1, 0, 0, 0, -u * x, -u * y], [0, 0, 0, x, y, 1, -v * x, -v * y]]
        to += [u, v]
    return im.transform((x1 - x0, y1 - y0), Image.PERSPECTIVE, np.linalg.solve(np.array(rows, float), np.array(to, float)), Image.BICUBIC), (x0, y0)


def _tint(im):
    """What is drawn in PDNN's blue and red, in the colours of the channel it is for."""
    return news.green(im) if looks.current() == looks.SPORT else im


def _screens(name: str, side=_tint) -> List[Any]:
    """What is on the screens round the room: nothing that could be taken for today's news.
    `side` colours all but the name."""
    import random
    from PIL import Image, ImageDraw
    out, r = [], random.Random(5)
    size = (480, 270)
    for kind in ("globe", "map", "chart", "name", "lines", "towns", "bars", "wires"):
        im = Image.new("RGBA", size, (9, 30, 86, 255))
        d = ImageDraw.Draw(im, "RGBA")
        for y in range(size[1]):
            d.line([0, y, size[0], y], fill=(10 + y // 14, 36 + y // 6, 104 + y // 4, 255))
        if kind == "globe":
            g = news.globe(230, 30)
            im.alpha_composite(g.crop((0, 0, min(g.width, 480), min(g.height, 270))), ((480 - min(g.width, 480)) // 2, max(0, (270 - g.height) // 2)))
        elif kind == "map":
            g = news.globe(520, 100)
            im.alpha_composite(g.crop(((g.width - 480) // 2, (g.height - 270) // 2, (g.width + 480) // 2, (g.height + 270) // 2)))
        elif kind == "chart":
            at, pts = 190.0, []
            for x in range(20, 470, 15):
                at = min(235, max(40, at + r.uniform(-26, 18)))
                pts.append((x, at))
            for y in range(40, 260, 44):
                d.line([16, y, 464, y], fill=(120, 170, 255, 60), width=2)
            d.polygon(pts + [(pts[-1][0], 262), (20, 262)], fill=(60, 150, 255, 90))
            d.line(pts, fill=(255, 214, 110, 255), width=7, joint="curve")
        elif kind == "name":
            im = side(im)
            n = art.slabs(96, name.upper()) if art.lettered(name) else art.big(name.upper(), 80)
            n = n.resize((min(430, n.width), round(n.height * min(430, n.width) / n.width)))
            im.alpha_composite(n, ((480 - n.width) // 2, (270 - n.height) // 2))
        elif kind == "lines":
            d.rectangle([0, 0, 480, 52], fill=news.RED + (255,))
            d.rectangle([24, 18, 220, 34], fill=(255, 255, 255, 220))
            for i in range(5):
                d.rectangle([24, 78 + i * 37, 24 + r.randint(240, 430), 94 + i * 37], fill=(220, 232, 255, 190 if i else 255))
        elif kind == "towns":
            for i in range(60):
                x, y = r.uniform(20, 460), r.uniform(20, 250)
                d.ellipse([x - 3, y - 3, x + 3, y + 3], fill=(130, 200, 255, 220))
            for i in range(7):
                x, y, a = r.uniform(60, 420), r.uniform(50, 220), r.uniform(60, 130)
                d.arc([x - a, y - a / 2, x + a, y + a / 2], 190, 350, fill=(255, 210, 110, 230), width=4)
        elif kind == "bars":
            for i in range(11):
                h = r.uniform(50, 210)
                d.rectangle([28 + i * 40, 250 - h, 54 + i * 40, 250], fill=(news.GOLD if i == 7 else (86, 168, 255)) + (230,))
        else:
            for i in range(9):
                y = 24 + i * 27
                d.rectangle([20, y, 34, y + 14], fill=(news.RED if i in (0, 4) else (110, 180, 255)) + (255,))
                d.rectangle([48, y + 2, 48 + r.randint(160, 400), y + 12], fill=(190, 212, 250, 190))
        out.append(im if kind == "name" else side(im))
    return out


def _once(draw):
    """What takes a Pi some seconds to draw, drawn once and kept (cache/news/set)."""
    @looks.cached(4)
    def kept(*a):
        from PIL import Image
        mark = hashlib.md5(f"{_LOOK} {looks.current()} {draw.__name__} {a}".encode()).hexdigest()[:12]
        f = Path("cache/news/set") / f"{draw.__name__}-{mark}.png"
        try:
            return Image.open(f).convert("RGBA")
        except OSError:
            pass
        im = draw(*a)
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            part = f.with_name(f".{os.getpid()}-{f.name}")
            im.save(part, compress_level=1)
            part.replace(f)
        except OSError:
            pass
        return im
    return kept


@_once
def room(name: str = news.NAME, wall: int = W // 2, too: str = ""):
    """A newsroom at work, out of focus: a great screen with the globe on it at `wall` across,
    screens round the sides as far as one can see, and light in the ceiling and the floor. With
    `too`, half of it is that channel's."""
    import random
    from PIL import Image, ImageDraw, ImageFilter
    c = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(c, "RGBA")
    for y in range(H):
        k = min(1.0, abs(y - 300) / 330)
        d.line([0, y, W, y], fill=(int(16 - 11 * k), int(44 - 30 * k), int(104 - 66 * k)))
    both = (lambda im: news.green(im, True)) if too else _tint
    c = both(c.convert("RGBA"))
    see = _screens(name)
    beside = _screens(too, news.green) if too else see
    light = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    g = ImageDraw.Draw(light)
    for i in range(5):                                          # rings of light in the ceiling, going away
        a, y, t = 900 - i * 150, -130 + i * 46, 9 - i * 1.4
        g.ellipse([wall - a, y - a * 0.16, wall + a, y + a * 0.16], outline=(150, 205, 255, 235 - i * 30), width=max(2, round(t)))
    light = both(light)
    far = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    f = ImageDraw.Draw(far)
    r = random.Random(3)
    # the walls of screens: each side comes towards us
    for side in (-1, 1):
        for col in range(-3, 4):
            near, far_ = 1 - col * 0.235, 1 - (col + 1) * 0.235 + 0.016
            x = [wall + side * (256 + 554 * v ** 1.5) for v in (far_, near)]
            tall = [62 + 92 * v ** 1.5 for v in (far_, near)]
            for row in range(3):
                mid = [292 + (row - 1.28) * h * 1.10 for h in tall]
                q = [(x[0], mid[0] - tall[0] / 2), (x[1], mid[1] - tall[1] / 2), (x[1], mid[1] + tall[1] / 2), (x[0], mid[0] + tall[0] / 2)]
                q = q if side > 0 else [q[1], q[0], q[3], q[2]]
                if max(p[0] for p in q) < -20 or min(p[0] for p in q) > W + 20:
                    continue
                pic, at = _tilted((beside if side > 0 else see)[(row * 3 + col * 2 + (side > 0) * 3 + 1) % len(see)], q)
                put(far, pic, *at)
    # the great screen, and the people's desks under it with their own screens
    big = both(news.ground(2.0, 1.0).convert("RGBA").resize((500, 282)))
    gl = art.globe(216, 40)
    big.alpha_composite(gl, ((500 - gl.width) // 2, (282 - gl.height) // 2 - 6))
    f.rounded_rectangle([wall - 258, 122, wall + 258, 416], 8, fill=art.tone((4, 12, 40, 255)), outline=art.tone((120, 190, 255, 255)), width=3)
    put(far, big, wall - 250, 128)
    for i in range(26):
        x, y = wall + (i - 12.5) * 62 + r.uniform(-14, 14), 444 + abs(i - 12.5) * 2.6 + r.uniform(-5, 5)
        f.rectangle([x - 22, y - 16, x + 22, y + 12], fill=art.tone(r.choice(((86, 160, 255, 255), (120, 200, 255, 255), (60, 120, 220, 255), (210, 232, 255, 255), (196, 50, 60, 255)))))
        f.rectangle([x - 34, y + 16, x + 34, y + 24], fill=art.tone((8, 18, 48, 255)))
    c.alpha_composite(far.filter(ImageFilter.GaussianBlur(3.2)))
    glow = far.resize((W // 8, H // 8)).filter(ImageFilter.GaussianBlur(6)).resize((W, H), Image.BICUBIC)
    glow.putalpha(glow.getchannel("A").point(lambda v: v * 70 // 255))
    c.alpha_composite(glow)
    c.alpha_composite(light.filter(ImageFilter.GaussianBlur(12)))
    c.alpha_composite(light.filter(ImageFilter.GaussianBlur(2)))
    shade = Image.new("L", (W, H), 0)                           # darker at the edges: they are to be looked at, and it is not
    s = ImageDraw.Draw(shade)
    for y in range(H):
        s.line([0, y, W, y], fill=int(70 * (abs(y - 330) / 390) ** 2 + 26))
    c.paste(Image.new("RGBA", (W, H), art.tone((2, 8, 30, 255))), (0, 0), shade)
    return c


@_once
def counter(name: str = news.NAME, tall: bool = True, too: str = ""):
    """The desk they stand at: glass on top, lit along its edge, and the station's own letters on
    the front. Without `tall`, the front is left for the headline."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter
    n = 2
    x = (np.arange(W * n) + 0.5) / n
    y = (np.arange(H * n) + 0.5)[:, None] / n
    u = (x - W / 2) / (W * 0.56)
    edge = TOP + 30 * u ** 2                                    # the near edge; the far one is flatter
    back = TOP - 30 - 10 * u ** 2
    im = np.zeros((H * n, W * n, 4), np.float32)
    top = (y >= back) & (y < edge)
    k = np.clip((y - back) / (edge - back), 0, 1)
    shine = np.exp(-((u - 0.25) / 0.22) ** 2) * 60 + np.exp(-((u + 0.5) / 0.16) ** 2) * 36
    for i, (a, b) in enumerate(((20, 66), (38, 104), (78, 168))):
        im[..., i] = np.where(top, a + (b - a) * k + shine * (0.35 + 0.65 * k), im[..., i])
    front = y >= edge
    fall = np.clip((y - edge) / 150, 0, 1)
    round_ = np.cos(np.clip(u, -1, 1) * 1.25)
    for i, (a, b) in enumerate(((196, 20), (212, 42), (238, 104))):
        im[..., i] = np.where(front, (a + (b - a) * fall ** 0.8) * (0.52 + 0.48 * round_), im[..., i])
    lip = (y >= edge) & (y < edge + 7)                          # the glass, edge on, with the light in it
    im[lip] = (176, 226, 255, 255)
    strip = (y >= edge + 7) & (y < edge + 13)
    im[strip] = (*news.RED, 255)
    im[..., 3] = np.where(top, 236, np.where(front, 255, 0))
    out = Image.fromarray(np.clip(im, 0, 255).astype(np.uint8), "RGBA").resize((W, H), Image.LANCZOS)
    halo = Image.fromarray(np.where(lip, 255, 0).astype(np.uint8)).resize((W, H)).filter(ImageFilter.GaussianBlur(9))
    lit = Image.new("RGBA", (W, H), (130, 205, 255, 0))
    lit.putalpha(halo.point(lambda v: min(255, int(v * 1.1))))
    out.alpha_composite(lit)
    out = news.green(out, True) if too else _tint(out)
    if tall:
        m = art.slabs(62, name.upper()) if art.lettered(name) else art.big(name.upper(), 50)
        m = m.resize((min(760, m.width), round(m.height * min(760, m.width) / m.width)), Image.LANCZOS)
        d = ImageDraw.Draw(out, "RGBA")
        a, b = (W - m.width) // 2 - 34, (W + m.width) // 2 + 34
        d.rounded_rectangle([a, TOP + 30, b, TOP + 30 + m.height + 20], 10, fill=art.tone((8, 26, 84, 255)), outline=art.GOLD + (255,), width=3)
        out.alpha_composite(m, ((W - m.width) // 2, TOP + 40))
    else:
        d = ImageDraw.Draw(out, "RGBA")
        d.rectangle([0, TOP + 48, W, H], fill=art.tone((6, 18, 62, 236)))
        out = news.green(out, True) if too else out
        d = ImageDraw.Draw(out, "RGBA")
        d.rectangle([0, TOP + 48, W, TOP + 51], fill=art.GOLD + (255,))
    return out


def _stood(c, who: str, x: float, face: float, name: str, too: str = "") -> None:
    """Somebody at the desk, with the station's letters on their jacket."""
    from PIL import Image
    im = _person(who)[0]
    put(c, im, x + WHOLE[0] * UNIT, face + WHOLE[1] * UNIT)
    for name, side in ((name, -1 if too else 1), (too, 1)):
        if not name:
            continue
        pin = art.slabs(60, name.upper()) if art.lettered(name) else art.big(name.upper(), 48)
        k = min(58 / pin.width, 17 / pin.height)
        pin = pin.resize((max(1, round(pin.width * k)), max(1, round(pin.height * k))), Image.LANCZOS)
        put(c, pin, x + side * 0.84 * UNIT - pin.width / 2, face + 2.62 * UNIT - pin.height / 2)


def mouths(path: str) -> List[int]:
    """How far open the mouth is for a recording, twelve and a half times a second."""
    import numpy as np
    from .draw import RATE, read_wav
    x = read_wav(path)
    n = RATE * 2 // FPS
    loud = np.sqrt(np.array([float((x[i:i + n] ** 2).mean()) for i in range(0, len(x), n)] or [0.0]))
    full = max(1e-4, float(np.percentile(loud, 92)))
    out = [0 if v < 0.10 else 1 if v < 0.38 else 2 if v < 0.80 else 3 for v in loud / full]
    for i in range(2, len(out)):                                # never the same wide mouth for long: a held one is a picture, not a voice
        if out[i] > 1 and out[i] == out[i - 1] == out[i - 2]:
            out[i] -= 1
    return out


SEATS = (452, 828)


def _turn(t: float, speaking: bool, n: int, to: int) -> int:
    """Which way the head is: to whoever is speaking, or a little either way for a few seconds at a time."""
    if to:
        return to
    k = math.sin(t * (0.61 if speaking else 0.37) + n * 2.1) + 0.6 * math.sin(t * 1.13 + n)
    return 5 if k > 1.05 else -5 if k < -1.05 else 0


def _blinks(t: float, n: int) -> bool:
    return (t + n * 1.37) % (4.3 + n * 0.7) < 0.14


def at_desk(s: Dict[str, Any], secs: float) -> Callable[[float], Any]:
    """{cast: [who is there], lines: [{who, path, at}], name}, and for one newsreader with the
    story on the screen beside them {views, section, head, until}: what that screen shows in
    turn (pages._shown), and the headline along the desk, up to `until`."""
    from PIL import Image, ImageDraw, ImageFilter
    from . import pages
    alone = "head" in s                     # one of them, with a story
    face = 142 if not alone else 150
    here = [s["cast"][0]] if alone else list(dict.fromkeys(s["cast"]))[:2]
    seats = dict(zip(here, SEATS)) if len(here) > 1 else {here[0]: 318 if alone else W // 2}
    too = s.get("too") or ""              # the other channel it is made for
    c = room(s["name"], 1040 if alone else W // 2, too).copy()
    if alone:                               # the story, on a screen of the set's own
        x, y, w, h = 590, 84, 612, 344
        shots = [pages._seen(p, w, h, 1.04 * near, cx, cy) for p, near, cx, cy in s.get("views") or [(pages._blank(s["section"]), 1.0, 0.5, 0.4)]]
        tag = pages.block(s["section"], 28, art.PALE, art.BOLD)
        glow = Image.new("RGBA", c.size, art.tone((110, 185, 255, 0)))
        ImageDraw.Draw(glow).rounded_rectangle([x - 12, y - 12, x + w + 12, y + h + 12], 12, fill=art.tone((110, 185, 255, 210)))
        c.alpha_composite(glow.filter(ImageFilter.GaussianBlur(13)))
        d = ImageDraw.Draw(c, "RGBA")
        d.rounded_rectangle([x - 9, y - 9, x + w + 9, y + h + 9], 8, fill=art.tone((6, 14, 40, 255)), outline=art.tone((150, 210, 255, 255)), width=2)

        def show(c, shot, x=x, y=y, h=h) -> None:
            c.paste(shot, (x, y))
            ImageDraw.Draw(c, "RGBA").rectangle([x, y + h - 44, x + tag.width + 28, y + h], fill=art.RED + (255,))
            c.alpha_composite(tag, (x + 12, y + h - 42))
        show(c, shots[0])
    bare = c.copy()                         # as it is behind them, for a head that turns
    for who, x in seats.items():
        _stood(c, who, x, face, s["name"], too)
    desk = counter(s["name"], not alone, too)
    c.alpha_composite(desk)
    pages._band(c)
    title = None
    if alone and s["head"]:
        title = pages.block(s["head"], 42, art.PALE, art.BOLD)
        if title.width > 1130:
            title = pages.block(s["head"], 29, art.PALE, art.BOLD, 1130, 1.0, rows=2)
    until, each = s.get("until", secs + 1), secs / (len(shots) if alone else 1)
    talk = [(r["who"], r["at"], mouths(r["path"])) for r in s["lines"]]
    made: Dict[Any, Any] = {}

    def paint(t: float):
        t = int(t * FPS / 2 + 1e-6) * 2 / FPS                   # every other frame, as film of a cartoon is
        now = []
        for n, (who, x) in enumerate(seats.items()):
            m, speaking, to = 0, False, 0
            for w, at, track in talk:
                i = int((t - at) * FPS / 2 + 1e-6)
                if 0 <= i < len(track) and t >= at:
                    if w == who:
                        m, speaking = track[i], True
                    elif w in seats:
                        to = 5 if seats[w] > x else -5
            shut = _blinks(t, n)
            now.append((who, min(m, 1) if shut else m, shut, _turn(t, speaking, n, 0 if speaking else to)))
        up = 1 - ramp(t, until, until + 0.4) if title else 0
        on = min(int(t / each), len(shots) - 1) if alone else 0
        fade = ramp(t, on * each, on * each + 0.5) if on else 1
        key = (up, on, fade, *now)
        if key not in made:
            if len(made) > 40:
                made.clear()
            p = c.copy()
            if on:
                show(p, shots[on] if fade >= 1 else Image.blend(shots[on - 1], shots[on], fade))
            if up:
                put(p, title if up >= 1 else faded(title, up), 72, (TOP + 51 + pages.STRIP[0] - title.height) / 2)
            for who, m, shut, turn in now:
                x, y = round(seats[who] + HEAD[0] * UNIT), round(face + HEAD[1] * UNIT)
                p.paste(bare.crop((x, y, x + round((HEAD[2] - HEAD[0]) * UNIT), y + round((HEAD[3] - HEAD[1]) * UNIT))), (x, y))
                p.alpha_composite(_person(who)[1][(m, shut, turn)], (x, y))
            made[key] = p
        return made[key]
    return paint
