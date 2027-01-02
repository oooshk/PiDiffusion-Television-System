"""What the news looks like: one painter for each kind of thing on it. A painter is given
what it is to show (see studio.py) and returns paint(seconds) -> a picture.

They are drawn on the Pi itself, behind whatever is on, so each keeps what does not move
and draws only what does. The bottom of the screen, y 606 to 660, is left plain: the
latest headlines go there, live (strip.py)."""
from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from branding.channel_coast.art import H, W, ease, faded, font, ramp
from . import looks
from .looks import art, film
from branding.pdnn.film import put

BOLD, SEMI, WHITE = art.BOLD, art.FACE, (255, 255, 255)
STRIP = (606, 660)
PAPER, INK = (236, 242, 250), (10, 20, 60)


def wrap(text: str, f, wide: float) -> List[str]:
    out: List[str] = []
    for word in text.split():
        if out and f.getlength(f"{out[-1]} {word}") <= wide:
            out[-1] += " " + word
        else:
            out.append(word)
    return out


def block(text: str, size: int, colour=WHITE, face: str = SEMI, wide: Optional[int] = None, lead: float = 1.12, rows: int = 0):
    """Lettering on nothing, over as many rows as it needs. With `rows`, smaller if it needs more."""
    from PIL import Image, ImageDraw
    while True:
        f = font(size, face)
        lines = wrap(text, f, wide) if wide else [text]
        if not rows or size <= 22 or (len(lines) <= rows and all(f.getlength(x) <= (wide or 1e9) for x in lines)):
            break
        size -= 2
    im = Image.new("RGBA", (int(max([f.getlength(x) for x in lines] or [1])) + 10, int(len(lines) * size * lead + size * 0.42)), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    for i, x in enumerate(lines):
        d.text((5, 2 + i * size * lead), x, font=f, fill=(0, 0, 0, 150))
        d.text((3, i * size * lead), x, font=f, fill=colour + (255,))
    return im


@looks.cached(4)
def _bug(name: str):
    if art.lettered(name):
        return art.slabs(44, name.upper())
    im = art.big(name.upper(), 40)
    return im if im.width <= 360 else im.resize((360, round(im.height * 360 / im.width)))


def _ground(name: str, too: str = ""):
    """With `too`, it is that channel's as well."""
    c, b = art.ground(), _bug(name)
    if too:
        c, other = art.green(c, True), _bug(too)
        c.alpha_composite(other, (W - 64 - other.width, 54))
        c.alpha_composite(b, (W - 64 - other.width - 22 - b.width, 54))
        return c
    c.alpha_composite(b, (W - 64 - b.width, 54))
    return c


def _band(c) -> None:
    """Where the headlines run, for a set that shows it without them."""
    from PIL import ImageDraw
    d = ImageDraw.Draw(c, "RGBA")
    d.rectangle([0, STRIP[0], W, STRIP[1]], fill=art.tone((8, 20, 70, 235)))
    d.rectangle([0, STRIP[0], W, STRIP[0] + 3], fill=art.GOLD + (255,))


@lru_cache(maxsize=8)
def _photo(path: str):
    """A story's picture at a handy size, or None."""
    from PIL import Image
    try:
        im = Image.open(path)
        im.draft("RGB", (1280, 720))
        im = im.convert("RGB")
        k = max(1.0, 1400 / im.width)
        return im if k == 1.0 or im.width > 700 else im.resize((round(im.width * k), round(im.height * k)), Image.BICUBIC)
    except Exception:  # noqa: BLE001 - a picture that will not open is a page without one
        return None


def _seen(im, w: int, h: int, zoom: float, cx: float = 0.5, cy: float = 0.4):
    """Part of a picture, filling w x h, `zoom` times nearer than it need be."""
    from PIL import Image
    s = min(im.width / w, im.height / h) / zoom
    a, b = w * s, h * s
    x, y = (im.width - a) * cx, (im.height - b) * cy
    return im.resize((w, h), Image.BILINEAR, (x, y, x + a, y + b)).convert("RGBA")


@looks.cached(6)
def _blank(section: str):
    """For a story with no picture: the globe, and the name of its section if there is one."""
    from PIL import Image
    c = Image.new("RGB", (976, 550), art.tone((10, 34, 110)))
    c.paste(art.ground().convert("RGB").crop((152, 60, 1128, 610)), (0, 0))
    g = art.globe(300)
    c.paste(g, ((976 - g.width) // 2, 70), g)
    if section:
        w = art.big(section, 74)
        c.paste(w, ((976 - w.width) // 2, 400), w)
    return c


# --------------------------------------------------------------------- stories
CHANGE = 11.0                               # seconds a picture is up for, at least, before the next one (longer than MOVES)
_FADE = 0.5


def _shown(photos: List[Any], opening: float, middle: float) -> List[List[Any]]:
    """What is seen at the desk to begin with, on the page, and at the desk again, one after
    another: [(picture, how near, across, down)]. One picture on its own is seen nearer to, and
    then whole again, if there is enough of it for that."""
    n = max(1, int(middle / CHANGE))
    if len(photos) > 1:
        each = [(p, 1.0, 0.5, 0.4) for p in photos]
        first = 2 if len(photos) > 2 and opening >= 8 else 1 if opening else 0
        turn = [each[i % len(each)] for i in range(first + n + 1)]
        return [turn[:first], turn[first:first + n], turn[first + n:]]
    whole = (photos[0], 1.0, 0.5, 0.4)
    near = (photos[0], 1.35, 0.5, 0.08)           # from the top: a head is there, as a rule
    return [[whole], [(whole, near)[i % 2] for i in range(n)] if photos[0].width >= 900 else [whole], [whole]]


def story(s: Dict[str, Any], secs: float) -> Callable[[float], Any]:
    """{section, head, facts, text, picture, pictures, source, name}: the picture, drawing slowly
    nearer, and any others there are after it; the headline, and the facts as they come up."""
    from PIL import Image, ImageDraw
    w, h, x, y = 568, 320, 64, 150
    first, last = s.get("desk"), s.get("back")              # {secs, cast, lines}: its newsreader, before any of this, and again after it
    begun, ended = first["secs"] if first else 0.0, secs - (last["secs"] if last else 0.0)
    secs = ended - begun
    photos = [p for p in map(_photo, s.get("pictures") or [s.get("picture") or ""]) if p]
    blank = _blank(s["section"])
    opening, views, closing = _shown(photos, begun, secs) if photos else [[(blank, 1.0, 0.5, 0.4)]] * 3
    every = secs / len(views)
    if first:
        from . import presenters
        same = {k: s.get(k) for k in ("name", "too", "section")}
        reader = presenters.at_desk({**first, **same, "head": s["head"], "views": opening}, begun)
        again = presenters.at_desk({**last, **same, "head": "", "views": closing}, last["secs"]) if last else None
    tag = block(s["section"], 30, WHITE, BOLD)
    head = block(s["head"], 50, WHITE, BOLD, 500, 1.08, rows=4)
    facts = [block(f, 32, art.PALE, SEMI, 515, 1.1) for f in s.get("facts") or []]
    if not facts and s.get("text"):
        facts = [block(s["text"], 30, art.PALE, SEMI, 515, 1.16, rows=max(2, int((540 - 142 - head.height) / 35)))]
    base = _ground(s["name"], s.get("too") or "")
    _band(base)
    d = ImageDraw.Draw(base, "RGBA")
    still = base.copy()                     # everything but the picture and the words
    d = ImageDraw.Draw(still, "RGBA")
    d.rectangle([x + 10, y + 12, x + w + 10, y + h + 12], fill=(0, 0, 0, 90))
    d.rectangle([x - 5, y - 5, x + w + 5, y + h + 5], fill=art.PALE + (255,))
    d.rectangle([x - 5, y + h + 5, x + w + 5, y + h + 11], fill=art.RED + (255,))
    d.rectangle([x - 5, y - 47, x + tag.width + 26, y - 5], fill=art.RED + (255,))
    still.alpha_composite(tag, (x + 10, y - 46))
    if s.get("source"):
        still.alpha_composite(block(f"Source: {s['source']}", 22, art.tone((170, 196, 236))), (x - 3, y + h + 18))
    top = 142 + head.height + 18
    each = max(1.5, (secs - 3.0) / max(1, len(facts)))
    whole: Dict[int, Any] = {}              # how many facts are up -> the page with them
    rest: Dict[Any, Any] = {}               # and the same, with a picture where it comes to rest
    resting: Dict[int, Any] = {}

    def view(i: int):
        if i not in resting:
            p, near, cx, cy = views[i]
            resting[i] = _seen(p, w, h, 1.04 * near if i else 1.18, cx, cy)
        return resting[i]

    def up(n: int):
        if n not in whole:
            c = still.copy()
            c.alpha_composite(head, (668, 142))
            at, dd = top, ImageDraw.Draw(c, "RGBA")
            for f in facts[:n]:
                dd.rectangle([668, at + 10, 676, at + f.height - 10], fill=art.GOLD + (255,))
                put(c, f, 690, at)
                at += f.height + 8
            whole[n] = c
        return whole[n]

    def page(t: float):
        i = min(len(views) - 1, int(t / every + 1e-6))
        going = min(t, MOVES) / MOVES if not i else ramp(t, i * every, i * every + _FADE)
        n = sum(t >= 1.95 + j * each for j in range(len(facts)))
        coming = n < len(facts) and t >= 1.6 + n * each
        if going >= 1 and not coming:                       # nothing moves: the same one again, which costs draw.make() next to nothing
            if (n, i) not in rest:
                rest[n, i] = up(n).copy()
                rest[n, i].paste(view(i), (x, y))
            return rest[n, i]
        if going >= 1:
            look = view(i)
        else:
            look = Image.blend(view(i - 1), view(i), ease(going)) if i else _seen(views[0][0], w, h, 1.02 + 0.16 * math.sin(going * math.pi / 2))
        arriving = ease(ramp(t, 0, 0.4))
        if t < 0.65:
            c, q = base.copy(), ease(ramp(t, 0.2, 0.6))
            side = still.crop((x - 5, y - 47, x + w + 11, 520))
            side.paste(look, (5, 47))
            put(c, side, x - 5 - (1 - arriving) * 700, y - 47)
            if q > 0:
                put(c, faded(head, q), 668 + (1 - q) * 200, 142)
            return c
        c = up(n).copy()
        c.paste(look, (x, y))
        if coming:                                          # the next fact is on its way
            q, at = ease(ramp(t, 1.6 + n * each, 1.95 + n * each)), top + sum(f.height + 8 for f in facts[:n])
            ImageDraw.Draw(c, "RGBA").rectangle([668, at + 10, 676, at + facts[n].height - 10], fill=art.GOLD + (int(255 * q),))
            put(c, faded(facts[n], q), 690 + (1 - q) * 120, at)
        return c
    if not first:
        return page

    def whole_of_it(t: float):
        if t < begun - 1e-6:
            return reader(t)
        return page(t - begun) if not last or t < ended - 1e-6 else again(t - ended)
    return whole_of_it


def board(rows: List[str], name: str, ins: List[float]) -> Callable[[float], Any]:
    """The HEADLINES board: a red bar, and under it each headline coming in at its time of `ins`."""
    from PIL import ImageDraw
    x, r, top = 70, W - 70, 178
    each = min(104.0, (STRIP[1] - top) / max(1, len(rows)))
    tall = int(each) - 14
    base = art.ground()
    d = ImageDraw.Draw(base, "RGBA")
    d.rectangle([x, 60, r, 146], fill=art.RED + (255,))
    d.rectangle([x, 146, r, 152], fill=art.GOLD + (255,))
    base.alpha_composite(block("HEADLINES", 58, WHITE, BOLD), (x + 26, 66))
    bug = _bug(name)
    base.alpha_composite(bug, (r - 22 - bug.width, 103 - bug.height // 2))
    strips = []
    for text in rows:
        from PIL import Image
        o = Image.new("RGBA", (r - x, tall), art.tone((6, 16, 58, 225)))
        ImageDraw.Draw(o).rectangle([0, 0, 14, tall], fill=art.GOLD + (255,))
        long = tall >= 84 and font(36, SEMI).getlength(text) > r - x - 80
        im = block(text, 34 if long else 42, art.PALE, SEMI, r - x - 80, 1.05, rows=2 if long else 1)
        o.alpha_composite(im, (42, max(0, (tall - im.height) // 2)))
        strips.append(o)
    there: Dict[int, Any] = {}

    def paint(t: float):
        up = sum(t >= at + 0.35 for at in ins)              # those that have come to rest
        if up not in there:
            c = there[up - 1].copy() if up - 1 in there else base.copy()
            for i in range(up - 1 if up - 1 in there else 0, up):
                c.alpha_composite(strips[i], (x, top + round(i * each)))
            there[up] = c
        coming = [i for i in range(up, len(ins)) if t >= ins[i]]
        if not coming:                                      # nothing moves: the same one again, which costs a Pi nothing
            return there[up]
        c = there[up].copy()
        for i in coming:
            put(c, strips[i], x - (1 - ease(ramp(t, ins[i], ins[i] + 0.35))) * W, top + round(i * each))
        return c
    return paint


def seated(s: Dict[str, Any]) -> float:
    """When the headlines take over from whoever opens them, in seconds."""
    return min([r["at"] - 0.35 for r in s["stories"]] + [s["board"]["at"]] * bool(s.get("board")) + [s["secs"]])


def heads(s: Dict[str, Any], secs: float) -> Callable[[float], Any]:
    """{stories: [{head, picture, section, at}], name}: each headline over its picture, the
    whole screen of it, as it is read. Before the first, the station's name. `board` is {at, ins}:
    when the board of them all comes up, and when each comes in on it."""
    from PIL import Image, ImageDraw
    rows, name = s["stories"], s["name"]
    photos = [_photo(r.get("picture") or "") or _blank("") for r in rows]     # its strap would cover the section's name
    bug, straps = _bug(name), []
    for r in rows:
        im = block(r["head"], 58, WHITE, BOLD, 1100, 1.05, rows=2)
        o = Image.new("RGBA", (W, im.height + 34), (0, 0, 0, 0))
        d = ImageDraw.Draw(o)
        for q in range(o.height):
            d.line([0, q, W, q], fill=tuple(int(v * (1.1 - 0.45 * q / o.height)) for v in art.RED) + (238,))
        d.rectangle([0, 0, W, 5], fill=art.GOLD + (255,))
        o.alpha_composite(im, (70, 20))
        straps.append(o)
    opening = film.titles(film.STAB + 1.5, name, "") if name != art.NAME else film.titles(film.STAB + 1.5)
    greet = None
    if s.get("desk"):                       # {cast, lines}: whoever reads the news is there to begin it
        from . import presenters
        greet = presenters.at_desk({**s["desk"], "name": name}, secs)

    from . import clips
    films = [clips.Film(r["clip"]) if r.get("clip") and exists(r["clip"]) else None for r in rows]
    label = block("LIBRARY PICTURES", 20, art.PALE, BOLD)

    def look(j: int, u: float):
        im = films[j].frame(u) if films[j] else None
        if im is None:
            return _seen(photos[j], W, H, 1.02 + 0.02 * u)
        im.alpha_composite(label, (64, 58))
        return im
    b = s.get("board")
    all_ = board([r["head"] for r in rows], name, b["ins"]) if b else None

    def paint(t: float):
        if b and t >= b["at"]:
            return all_(t) if t >= b["at"] + 0.3 else Image.blend(shown(b["at"]).convert("RGB"), all_(t).convert("RGB"), ramp(t, b["at"], b["at"] + 0.3)).convert("RGBA")
        return shown(t)

    def shown(t: float):
        j = sum(t >= r["at"] - 0.35 for r in rows) - 1
        if j < 0:
            return greet(t) if greet else opening.copy()
        u = t - rows[j]["at"] + 0.35
        c = look(j, u)
        if u < 0.3:
            c = Image.blend((greet(t) if greet else opening) if j == 0 else look(j - 1, t - rows[j - 1]["at"] + 0.35), c, ramp(u, 0, 0.3))
        put(c, straps[j], -(1 - ease(ramp(u, 0.1, 0.45))) * W, 636 - straps[j].height)
        c.alpha_composite(bug, (W - 64 - bug.width, 54))
        return c
    return paint


MOVES = 10.0                                # seconds a story's picture draws nearer. Then it rests: all through a minute's story, a Pi would be eight making it


def held(row: Dict[str, Any]) -> float:
    """How long a page of news in brief stays up: to be read aloud without hurrying, in whole bars of the bed."""
    if row.get("secs"):                                     # as long as it takes the newsreader
        return float(row["secs"])
    words = len(f"{row.get('head') or ''} {row.get('text') or ''}".split())
    return min(26.0, max(12.0, 2.0 * math.ceil((4.0 + words / 2.5) / 2)))


def brief(s: Dict[str, Any], secs: float) -> Callable[[float], Any]:
    """{stories: [{section, head, text}], name}: a story a page, with music under them and, if there is time to record it, a newsreader."""
    from PIL import ImageDraw
    base = _ground(s["name"])
    _band(base)
    d = ImageDraw.Draw(base, "RGBA")
    d.rectangle([64, 60, 76, 124], fill=art.RED + (255,))
    base.alpha_composite(block(looks.word("brief"), 54, WHITE, BOLD), (92, 58))
    made: Dict[int, Any] = {}
    ends: List[float] = []
    for r in s["stories"]:
        ends.append((ends[-1] if ends else 0.0) + held(r))

    def page(i: int):
        if i not in made:
            made.clear()
            r = s["stories"][i % len(s["stories"])]
            c = base.copy()
            dd = ImageDraw.Draw(c, "RGBA")
            dd.rectangle([64, 166, W - 64, 572], fill=art.tone((6, 16, 58, 215)))
            dd.rectangle([64, 166, 76, 572], fill=art.GOLD + (255,))
            tag = block(r["section"], 28, WHITE, BOLD)
            dd.rectangle([104, 190, 104 + tag.width + 22, 230], fill=art.RED + (255,))
            c.alpha_composite(tag, (115, 191))
            head = block(r["head"], 50, WHITE, BOLD, 1060, 1.06, rows=2)
            c.alpha_composite(head, (102, 244))
            c.alpha_composite(block(r.get("text") or "", 34, art.PALE, SEMI, 1060, 1.18, rows=max(1, int((556 - 252 - head.height) / 40))), (102, 252 + head.height))
            made[i] = c
        return made[i]

    def paint(t: float):
        i = min(len(ends) - 1, sum(t >= e for e in ends))
        u = t - (ends[i - 1] if i else 0.0)
        k = ease(ramp(u, 0, 0.35))
        if k >= 1:
            return page(i)                                  # the same one again: draw.make() need not turn it into bytes twice
        c = base.copy()
        put(c, page(i).crop((64, 166, W - 64, 572)), 64 + (1 - k) * W, 166)
        return c
    return paint


def card(s: Dict[str, Any], secs: float) -> Callable[[float], Any]:
    """{title, name, under}: one word in large letters, between two kinds of news."""
    from PIL import Image
    base, word = art.ground(), art.big(s["title"], 128 if len(s["title"]) < 13 else 96)
    under = block(s["under"], 40, art.PALE, SEMI, 1100, rows=2) if s.get("under") else None
    white = Image.new("RGBA", (W, H), (255, 255, 255, 255))

    def paint(t: float):
        c = base.copy()
        g = art.globe(330, t * 40 - 40)
        put(c, g, W / 2 - g.width / 2, 240 - g.height / 2)
        put(c, word, W / 2 - word.width / 2 + (1 - ease(ramp(t, 0, 0.2))) * 1300, 510 - word.height / 2)
        k = ease(ramp(t, 0.5, 0.9))
        if under and k > 0:
            put(c, faded(under, k), W / 2 - under.width / 2, 610)
        flash = max(0.0, 1 - t / 0.3) * 0.4
        return Image.blend(c, white, flash) if flash else c
    return paint


def carried(s: Dict[str, Any], secs: float) -> Callable[[float], Any]:
    """{title, name, at, end, under}: the news on another channel, by the name it has there, and
    "provided by" whoever makes it, which comes up at `at`. With `end` it is the last page:
    where there is more of it. The world stops going round once everything is there, so that
    the rest of it is one picture."""
    from PIL import Image, ImageDraw
    base, last = art.ground(), bool(s.get("end"))
    words, rows, size = s["title"].upper().split(), [], 104
    while True:                                             # two lines if they will do, as large as there is room for
        f = font(size, BOLD)
        rows = wrap(" ".join(words), f, 940 - size)
        if size <= 46 or len(rows) <= (2 if size > 70 else 3) and max(f.getlength(r) + size * 0.08 * len(r) for r in rows) <= 1000:
            break
        size -= 6
    if last:
        rows = [block(s["title"], 52, WHITE, BOLD, 1000, rows=2)]
    else:
        rows = [art.big(r, size) for r in rows]             # the rules only under the last of them
        rows = [r.crop((0, 0, r.width, r.height - 22)) for r in rows[:-1]] + rows[-1:]
    by, name = block("PROVIDED BY", 30, art.GOLD, BOLD), art.title(s["name"], 92 if not last else 128)
    under = block(s["under"], 44, art.GOLD, BOLD) if s.get("under") else None
    at, tall = float(s.get("at", 0.5)), sum(r.height for r in rows)
    top = 350 - tall / 2 if not last else 170
    settle = at + 1.2
    white = Image.new("RGBA", (W, H), (255, 255, 255, 255))
    done: List[Any] = []

    def page(t: float):
        c = base.copy()
        g = art.globe(430, t * 22 - 40)
        put(c, faded(g, 0.5), W / 2 - g.width / 2, 330 - g.height / 2)
        y = top
        for i, r in enumerate(rows):
            k = ease(ramp(t, 0.15 + 0.55 * i, 0.6 + 0.55 * i))
            if k > 0:
                put(c, r, W / 2 - r.width / 2 + (1 if i % 2 else -1) * (1 - k) * 1300, y)
            y += r.height
        k = ease(ramp(t, at, at + 0.3))
        if k > 0:
            if last:
                put(c, faded(name, k), W / 2 - name.width / 2, 330)
                if under:
                    put(c, faded(under, k), W / 2 - under.width / 2, 348 + name.height)
            else:
                wide = by.width + 26 + name.width
                put(c, faded(by, k), W / 2 - wide / 2, 596 - by.height / 2)
                put(c, faded(name, k), W / 2 - wide / 2 + by.width + 26, 596 - name.height / 2)
        flash = max(0.0, 1 - (t - at) / 0.4) * 0.45 if t >= at and not last else 0.0
        return Image.blend(c, white, flash) if flash else c

    def paint(t: float):
        if t < settle:
            return page(t)
        if not done:
            done.append(page(settle))
        return done[0]
    return paint


HELD = 16.0                                 # seconds of each: eight bars of the bed


def holding(s: Dict[str, Any], secs: float) -> Callable[[float], Any]:
    """{name, cards: [[title, line]], from}: until there is news to show. The world goes round
    five times to three cards, so a film of any number of threes joins up with itself."""
    from PIL import ImageDraw
    base = art.ground()
    bug = art.title(s["name"], 92)
    base.alpha_composite(bug, (560, 120))
    d = ImageDraw.Draw(base, "RGBA")
    d.rectangle([560, 262, W - 64, 266], fill=art.GOLD + (255,))
    d.rectangle([0, 604, W, 664], fill=art.tone((8, 20, 70, 235)))
    d.rectangle([0, 604, W, 607], fill=art.GOLD + (255,))
    foot = block("PLEASE STAND BY", 30, WHITE, BOLD)
    d.rectangle([0, 607, 64 + foot.width + 30, 664], fill=art.RED + (255,))
    base.alpha_composite(foot, (64, 618))
    base.alpha_composite(block(looks.word("shortly"), 30, art.PALE, SEMI), (64 + foot.width + 56, 618))
    made: Dict[int, Any] = {}

    def paint(t: float):
        i, u = int(t // HELD) % len(s["cards"]), t % HELD
        if i not in made:
            made.clear()
            head, line = s["cards"][i]
            made[i] = block(head, 62, WHITE, BOLD, 640, 1.05, rows=2), block(line, 38, art.PALE, SEMI, 640, 1.2, rows=3)
        c = base.copy()
        g = art.globe(350, ((s.get("from", 0) + t) * 37.5) % 360 - 40)
        put(c, g, 296 - g.width / 2, 320 - g.height / 2)
        out = 1 - ease(ramp(u, HELD - 0.4, HELD))
        for im, y, at in ((made[i][0], 300, 0.1), (made[i][1], 316 + made[i][0].height, 0.35)):
            k = ease(ramp(u, at, at + 0.5)) * out
            if k > 0:
                put(c, faded(im, k), 560 + (1 - ease(ramp(u, at, at + 0.5))) * 90, y)
        return c
    return paint


def count(s: Dict[str, Any], secs: float) -> Callable[[float], Any]:
    """{name, what, next, of}: the seconds to the next half hour, for the end of this one. `of`
    is how long the count lasts; the film may be a little longer, and stands at nought."""
    from PIL import ImageDraw
    base = _ground(s["name"])
    _band(base)
    base.alpha_composite(art.globe(250), (100, 190))
    said = block(s.get("what") or "THE HEADLINES", 64, WHITE, BOLD, 600, rows=1), block(s.get("next") or "in a moment", 46, art.GOLD, BOLD, 600, rows=2)
    base.alpha_composite(said[0], (620, 150))
    base.alpha_composite(said[1], (620, 228))
    made: Dict[int, Any] = {}

    def paint(t: float):
        left = max(0, math.ceil(s["of"] - t))
        if left not in made:
            made.clear()
            c, d = base.copy(), None
            d = ImageDraw.Draw(c, "RGBA")
            for i in range(20):
                lit = i < math.ceil(left / max(1.0, s["of"]) * 20)
                d.rectangle([622 + i * 26, 470, 640 + i * 26, 496], fill=(art.RED if lit else art.tone((30, 52, 120))) + (255,))
            c.alpha_composite(block(f"{left // 60}:{left % 60:02d}", 96, WHITE, BOLD), (618, 348))
            made[left] = c
        return made[left]
    return paint


# --------------------------------------------------------------------- weather
@lru_cache(maxsize=8)
def _symbol(kind: str):
    from PIL import Image, ImageDraw
    from playout import weather_chart
    im = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    weather_chart.draw_symbol(ImageDraw.Draw(im, "RGBA"), kind, 100, 100, 70)
    return im.resize((92, 92), Image.LANCZOS)


@lru_cache(maxsize=40)
def _disc(v: int):
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
    d, f = ImageDraw.Draw(im), font(66 if len(str(v)) < 3 else 48, BOLD)
    d.ellipse([4, 4, 116, 116], fill=((70, 130, 230) if v <= 3 else (40, 160, 190) if v <= 9 else (70, 170, 90) if v <= 15 else (230, 170, 40) if v <= 24 else (226, 84, 50)) + (255,),
              outline=(255, 255, 255, 255), width=6)
    b = f.getbbox(str(v))
    d.text((60 - (b[0] + b[2]) / 2, 60 - (b[1] + b[3]) / 2), str(v), font=f, fill=(255, 255, 255, 255))
    return im.resize((60, 60), Image.LANCZOS)


def weather(s: Dict[str, Any], secs: float) -> Callable[[float], Any]:
    """{towns: weather.forecast(), pages: [when each begins], days: [today's name, tomorrow's], name}:
    the sky today, the temperatures, and tomorrow, on a map of Britain if that is where the
    towns are, and in a table if not."""
    from PIL import Image, ImageDraw
    from playout import weather_chart
    from . import ukmap
    towns, begins = s["towns"], s["pages"]
    titles = (("TODAY", s["days"][0]), ("TEMPERATURES", "Today's highest, in Celsius"), ("TOMORROW", s["days"][1]))
    mapped = ukmap.fits(towns)
    scale, mx, my = 57, 610, 24
    bases = []
    for i, (big, small) in enumerate(titles):
        c = _ground(s["name"])
        if mapped:
            c.alpha_composite(ukmap.draw(scale), (mx, my))
        d = ImageDraw.Draw(c, "RGBA")
        a, b = block(big, 54, WHITE, BOLD, 460, 1.05), block(small, 32, art.GOLD)
        d.rectangle([64, 64, 76, 60 + a.height + b.height], fill=art.RED + (255,))
        c.alpha_composite(a, (92, 58))
        c.alpha_composite(b, (92, 54 + a.height))
        _band(c)
        bases.append(c)
    spots = [(mx + x, my + y) for x, y in (ukmap.xy(t["lon"], t["lat"], scale) for t in towns)] if mapped else []
    picked = towns[::max(1, math.ceil(len(towns) / 5))][:5] if mapped else towns[:10]
    settled: Dict[int, Any] = {}

    def row(t: Dict[str, Any], day: int, wide: int = 430):
        x = t["days"][day]
        im = Image.new("RGBA", (wide, 58), art.tone((6, 16, 58, 215)))
        ImageDraw.Draw(im).rectangle([0, 0, 8, 58], fill=art.GOLD + (255,))
        if not mapped:
            im.alpha_composite(_symbol(weather_chart.symbol_for(x["code"], x["high"])).resize((56, 56)), (wide - 260, 1))
        im.alpha_composite(block(t["name"], 34, art.PALE, SEMI, wide - 200, rows=1), (24, 4))
        im.alpha_composite(block(f"{x['high']}°", 38, WHITE, BOLD), (wide - 160, 4))
        im.alpha_composite(block(f"{x['low']}°", 32, (130, 190, 255)), (wide - 78, 8))
        return im
    rows = {(i, day): row(t, day, 430 if mapped else 560) for i, t in enumerate(picked) for day in (0, 1)}

    def page(i: int, u: float):
        c, day = bases[i].copy(), 1 if i == 2 else 0
        for j, (t, (x, y)) in enumerate(zip(towns, spots)):
            k = ease(ramp(u, 0.25 + j * 0.09, 0.5 + j * 0.09))
            if k > 0:
                w = t["days"][day]
                im = _disc(w["high"]) if i == 1 else _symbol(weather_chart.symbol_for(w["code"], w["high"]))
                im = im if k >= 1 else im.resize((max(2, int(im.width * k)), max(2, int(im.height * k))))
                put(c, im, x - im.width / 2, y - im.height / 2)
        if mapped and i == 1:
            return c
        for j in range(len(picked)):
            k = ease(ramp(u, 0.6 + j * 0.15, 0.9 + j * 0.15))
            if k > 0:
                r = rows[(j, day)]
                x, y = (64, 236 + j * 66) if mapped else (64 + (j // 5) * 588, 220 + (j % 5) * 70)
                put(c, r if k >= 1 else faded(r, k), x - (1 - k) * 200, y)
        return c

    def paint(t: float):
        i = max(0, sum(t >= b for b in begins) - 1)
        u = t - begins[i]
        if u > 2.6:
            if i not in settled:
                settled[i] = page(i, 9.0)
            return settled[i].copy()
        return page(i, u)
    return paint


PAINTERS = {"story": story, "heads": heads, "brief": brief, "card": card, "holding": holding, "count": count, "weather": weather, "carried": carried}


def painter(spec: Dict[str, Any]) -> Callable[[float], Any]:
    """For anything the studio makes, the station's own films among them, in the look it is for."""
    look = looks.of(spec)
    with looks.wearing(look):
        paint = _painter(spec)
    if look == looks.current():
        return paint

    def worn(t: float):
        with looks.wearing(look):
            return paint(t)
    return worn


def _painter(spec: Dict[str, Any]) -> Callable[[float], Any]:
    if spec["kind"] in ("titles", "hit"):
        f = film.FILMS[spec["kind"]][0]
        return lambda t: f(t, spec.get("name") or art.NAME, spec.get("under", art.KIND))
    return PAINTERS[spec["kind"]](spec, float(spec["secs"]))


def still(spec: Dict[str, Any], at: Optional[float] = None):
    """One frame of it, for the page to show."""
    return painter(spec)(spec["secs"] * 0.9 if at is None else at)


def exists(path: Any) -> bool:
    try:
        return bool(path) and Path(path).is_file()
    except OSError:
        return False
