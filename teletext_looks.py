"""The designs a teletext service can wear: PDText, and others to pick from.

Each is a heading for a page, a cover for the contents page, and a few colours,
drawn in the blocks teletext pictures are made of (two across and three down in
every character), so they need no picture files and fit whatever a section is
called. "classic" is the plain coloured bar every page had before there was a
choice, and what a channel that has never chosen still gets.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Tuple

COLS, BODY = 80, 22                      # the characters across, and the rows between the header and the buttons
WIDE = COLS * 2
RAINBOW = ("red", "yellow", "green", "cyan", "blue", "magenta")
LIGHT = {"green", "yellow", "cyan", "white"}


def on(colour: Optional[str]) -> str:
    """The colour that reads best on a block of `colour`."""
    return "black" if colour in LIGHT else "white"


class Blocks:
    """A picture `rows` characters deep, painted a block at a time."""

    def __init__(self, rows: int):
        self.rows, self.high = rows, rows * 3
        self.px: List[List[Optional[str]]] = [[None] * WIDE for _ in range(self.high)]

    def dot(self, x: int, y: int, colour: Optional[str]) -> None:
        if 0 <= x < WIDE and 0 <= y < self.high:
            self.px[y][x] = colour

    def box(self, x: int, y: int, w: int, h: int, colour: Optional[str]) -> None:
        for j in range(y, y + h):
            for i in range(x, x + w):
                self.dot(i, j, colour)

    def shape(self, x: int, y: int, lines: List[str], colours: Dict[str, Optional[str]]) -> None:
        for j, line in enumerate(lines):
            for i, ch in enumerate(line):
                if ch in colours:
                    self.dot(x + i, y + j, colours[ch])

    def write(self, x: int, y: int, text: str, colour: Any, by: int = 1, down: int = 0) -> int:
        """`text` in block letters, `by` times the size. `colour` is one, or one
        for each letter in turn. Returns where it ended."""
        for n, ch in enumerate(text):
            ink = colour if isinstance(colour, str) else colour[n % len(colour)]
            top = y + (down if n % 2 else 0)
            for j, line in enumerate(_letter(ch)):
                for i, lit in enumerate(line):
                    if lit:
                        self.box(x + i * by, top + j * (by if by > 0 else 1), by, by, ink)
            x += 8 * by
        return x

    def row(self) -> Dict[str, Any]:
        """As a page row. It covers as many rows as it is deep."""
        return {"mosaic": {"cols": COLS, "rows": self.rows, "pixels": [[c or "black" for c in r] for r in self.px]}}


@lru_cache(maxsize=256)
def _letter(ch: str) -> Tuple[Tuple[bool, ...], ...]:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("1", (8, 8), 0)
    try:
        ImageDraw.Draw(im).text((0, 0), ch, font=ImageFont.truetype("fonts/PressStart2P-Regular.ttf", 8), fill=1)
    except OSError:
        ImageDraw.Draw(im).text((0, -2), ch, font=ImageFont.load_default(), fill=1)
    return tuple(tuple(bool(im.getpixel((x, y))) for x in range(8)) for y in range(8))


def _fits(text: str, room: int, by: int = 1) -> bool:
    return len(text) * 8 * by <= room


_STAR = ["......o......",
         "......o......",
         ".....ooo.....",
         "ooooooooooooo",
         "..ooooooooo..",
         "...ooooooo...",
         "...ooo.ooo...",
         "..oo.....oo..",
         "............."]
_MOON = ["...oooo.", ".oooo...", "ooo.....", "ooo.....", "ooo.....", "ooo.....", ".oooo..o", "...oooo."]


# --- PDText ---------------------------------------------------------------

def _stripes(c: Blocks, x: int, high: int, width: int = 5, over: Tuple[str, ...] = RAINBOW) -> None:
    for y in range(high):
        for n, colour in enumerate(over):
            c.box(x + n * width + (high - y) // 2, y, width, 1, colour)
        c.box(x + len(over) * width + (high - y) // 2, y, WIDE, 1, None)


def _pd_head(title: str, colour: str) -> Blocks:
    c = Blocks(4)
    c.box(0, 0, WIDE, 9, colour)
    x = 3
    if _fits(title, WIDE - 58):
        _stripes(c, WIDE - 38, 9)
        c.shape(3, 0, _STAR, {"o": on(colour)})
        x = 19
    c.write(x, 1, title, on(colour))
    return c


def _pd_cover(name: str) -> Blocks:
    c = Blocks(7)
    c.box(0, 0, WIDE, 19, "blue")
    if _fits(name, WIDE - 58, 2):
        _stripes(c, WIDE - 43, 19)
        c.shape(3, 5, _STAR, {"o": "yellow"})
        c.write(19, 2, name, "white", 2)
    elif _fits(name, WIDE - 4, 2):
        c.write((WIDE - len(name) * 16) // 2 + 1, 1, name, "white", 2)
        for n, colour in enumerate(RAINBOW * 5):
            c.box(n * 6, 17, 6, 2, colour)
    else:
        c.shape(3, 5, _STAR, {"o": "yellow"})
        c.write(19, 6, name[:17], "white")
    return c


# --- the others -----------------------------------------------------------

def _play_head(title: str, colour: str) -> Blocks:
    c = Blocks(4)
    ink = [k for k in ("yellow", "cyan", "magenta", "green", "red", "white")]
    c.write(3, 0, title, ink, 1, 1)
    for n, x in enumerate(range(len(title) * 8 + 12, WIDE - 4, 9)):
        c.box(x, (n * 5) % 7, 2, 2, ink[(n * 2 + 1) % 6])
    for x in range(0, WIDE, 8):
        c.box(x, 10, 8, 1, colour if x // 8 % 2 else "white")
    return c


def _play_cover(name: str) -> Blocks:
    c = Blocks(7)
    ink = ("yellow", "cyan", "magenta", "green", "red", "white")
    by = 2 if _fits(name, WIDE - 4, 2) else 1
    left = (WIDE - len(name) * 8 * by) // 2 + 1
    for n in range(46 if left > 12 else 0):
        x, y = (n * 37 + 5) % WIDE, (n * 11 + 3) % 18
        if not left - 3 <= x < WIDE - left + 1:
            c.box(x, y, 2, 2, ink[n % 6])
    c.write(left, 1 if by == 2 else 5, name, ink, by, 2)
    for x in range(0, WIDE, 8):
        c.box(x, 19, 8, 2, ink[x // 8 % 6])
    return c


def _bulbs(c: Blocks, y: int) -> None:
    for x in range(1, WIDE, 4):
        c.box(x, y, 2, 1, "yellow" if x // 4 % 2 else "white")


def _picture_head(title: str, colour: str) -> Blocks:
    c = Blocks(4)
    c.box(0, 0, WIDE, 11, "red")
    _bulbs(c, 0)
    _bulbs(c, 10)
    c.write((WIDE - len(title) * 8) // 2 + 1, 2, title, "yellow")
    return c


def _picture_cover(name: str) -> Blocks:
    c = Blocks(7)
    c.box(0, 0, WIDE, 20, "red")
    _bulbs(c, 0)
    _bulbs(c, 19)
    for y in range(3, 18, 3):
        c.box(1, y, 2, 1, "yellow" if y % 2 else "white")
        c.box(WIDE - 3, y, 2, 1, "yellow" if y % 2 else "white")
    by = 2 if _fits(name, WIDE - 10, 2) else 1
    c.write((WIDE - len(name) * 8 * by) // 2 + 1, 2 if by == 2 else 6, name, "yellow", by)
    return c


def _roofs(c: Blocks, base: int, colour: str = "blue") -> None:
    heights, x, n = (4, 6, 3, 5, 7, 3, 4, 6, 2, 5), 0, 0
    while x < WIDE:
        h, w = heights[n % 10], 7 + n * 5 % 6
        c.box(x, base - h, w, h, colour)
        if h > 3:
            for i in range(x + 2, x + w - 2, 3):
                if (i + n) % 2:
                    c.dot(i, base - h + 2, "yellow")
        x, n = x + w, n + 1


def _night_sky(c: Blocks, high: int, clear: int) -> None:
    for n in range(26):
        x = (n * 47 + 11) % WIDE
        if x > clear:
            c.dot(x, (n * 7 + 1) % high, "white" if n % 3 else "cyan")


def _night_head(title: str, colour: str) -> Blocks:
    c = Blocks(4)
    end = len(title) * 8 + 5
    _night_sky(c, 7, end)
    if end < WIDE - 20:
        c.shape(WIDE - 12, 0, _MOON, {"o": "yellow"})
    c.write(3, 0, title, "cyan" if colour in ("blue", "cyan") else colour)
    c.box(0, 9, WIDE, 1, "blue")
    return c


def _night_cover(name: str) -> Blocks:
    c = Blocks(7)
    by = 2 if _fits(name, WIDE - 4, 2) else 1
    end = len(name) * 8 * by + 4
    _night_sky(c, 12, end)
    if end < WIDE - 14:
        c.shape(WIDE - 14, 0, _MOON, {"o": "yellow"})
    _roofs(c, 21)
    c.write(3, 0 if by == 2 else 3, name, "cyan", by)
    return c


def _waves(c: Blocks, y: int) -> None:
    for x in range(WIDE):
        up = x % 8 in (0, 1, 2, 7)
        c.dot(x, y, "white" if up else "blue")
        c.dot(x, y + 1, "cyan" if up else "white")
        c.dot(x, y + 2, None if y + 2 == c.high - 1 and not up else "cyan")


def _sun(c: Blocks, x: int, base: int, r: int) -> None:
    for y in range(-r, 1):
        for i in range(-r, r + 1):
            if i * i + y * y <= r * r + 1:
                c.dot(x + i, base + y, "yellow")


def _sea_head(title: str, colour: str) -> Blocks:
    c = Blocks(4)
    c.box(0, 0, WIDE, 9, colour)
    if _fits(title, WIDE - 34) and colour != "yellow":
        _sun(c, WIDE - 15, 8, 7)
    c.write(3, 1, title, on(colour))
    c.box(0, 9, WIDE, 1, "cyan")
    for x in range(0, WIDE, 8):
        c.box(x, 9, 4, 1, "white")
    return c


def _sea_cover(name: str) -> Blocks:
    c = Blocks(7)
    c.box(0, 0, WIDE, 18, "blue")
    by = 2 if _fits(name, WIDE - 6, 2) else 1
    if _fits(name, WIDE - 40, by):
        _sun(c, WIDE - 19, 17, 13)
    c.write(4, 1 if by == 2 else 5, name, "white", by)
    _waves(c, 18)
    return c


def _drapes(c: Blocks, high: int, width: int) -> None:
    for side in (0, 1):
        for x in range(width):
            i = x if not side else WIDE - 1 - x
            deep = high if x < width * 2 // 3 else high - (x - width * 2 // 3) // 2 - 1
            c.box(i, 0, 1, deep, "red" if x // 2 % 2 else "magenta")


def _variety_head(title: str, colour: str) -> Blocks:
    c = Blocks(4)
    if _fits(title, WIDE - 44):
        _drapes(c, 10, 20)
    c.write((WIDE - len(title) * 8) // 2 + 1, 1, title, "yellow" if colour in ("red", "magenta") else colour)
    c.box(0, 10, WIDE, 1, "yellow")
    return c


def _variety_cover(name: str) -> Blocks:
    c = Blocks(7)
    by = 2 if _fits(name, WIDE - 14, 2) else 1
    _drapes(c, 19, max(5, min(28, (WIDE - len(name) * 8 * by) // 2 - 3)))
    c.write((WIDE - len(name) * 8 * by) // 2 + 1, 2 if by == 2 else 6, name, "yellow", by)
    for x in range(0, WIDE, 6):
        c.box(x, 19, 4, 1, "yellow")
    return c


def _bulletin_head(title: str, colour: str) -> Blocks:
    c = Blocks(4)
    c.box(0, 0, WIDE, 10, "white")
    c.box(0, 0, 14, 10, colour)
    c.box(16, 9, WIDE - 16, 1, colour)
    for i in range(3):
        c.box(3, 2 + i * 2, 8 - i * 2, 1, on(colour))
    c.write(19, 1, title, "black")
    return c


def _bulletin_cover(name: str) -> Blocks:
    c = Blocks(7)
    c.box(0, 0, WIDE, 19, "white")
    c.box(0, 0, WIDE, 2, "red")
    c.box(0, 17, WIDE, 2, "red")
    by = 2 if _fits(name, WIDE - 6, 2) else 1
    c.write(4, 2 if by == 2 else 6, name, "black", by)
    return c


_L = Dict[str, Any]
# head, cover: how they are painted. deep: the rows a heading covers.
# time, label, text: the inks used down the page. numbers: page numbers on the
# contents page in a coloured block, or plain. buttons: blocks along the foot, or words.
LOOKS: Dict[str, _L] = {
    "pdtext": {"label": "PDText", "about": "PiDiffusion’s own: a solid heading in each section’s colour, a star and slanting stripes.",
               "head": _pd_head, "cover": _pd_cover, "time": "yellow", "label_ink": "cyan", "numbers": "block", "buttons": "blocks", "foot": "blue"},
    "bulletin": {"label": "Bulletin", "about": "Black on white, plain and serious. For news.",
                 "head": _bulletin_head, "cover": _bulletin_cover, "time": "cyan", "label_ink": "yellow", "numbers": "block", "buttons": "blocks", "foot": "white"},
    "playtime": {"label": "Playtime", "about": "Every letter a different colour, and confetti. For children.",
                 "head": _play_head, "cover": _play_cover, "time": "green", "label_ink": "magenta", "numbers": "block", "buttons": "blocks", "foot": None},
    "picturehouse": {"label": "Picture house", "about": "A cinema front with the bulbs lit. For films.",
                     "head": _picture_head, "cover": _picture_cover, "time": "yellow", "label_ink": "red", "numbers": "plain", "buttons": "words", "foot": "red"},
    "seaside": {"label": "Seaside", "about": "Sun, sea and a gentle swell.",
                "head": _sea_head, "cover": _sea_cover, "time": "cyan", "label_ink": "yellow", "numbers": "block", "buttons": "words", "foot": "blue"},
    "variety": {"label": "Variety", "about": "Curtains and footlights. For entertainment.",
                "head": _variety_head, "cover": _variety_cover, "time": "yellow", "label_ink": "magenta", "numbers": "plain", "buttons": "blocks", "foot": None},
    "smallhours": {"label": "Small hours", "about": "A moon, a few stars and the rooftops. For late at night.",
                   "head": _night_head, "cover": _night_cover, "time": "cyan", "label_ink": "blue", "numbers": "plain", "buttons": "words", "foot": None},
    "classic": {"label": "Plain bars", "about": "One coloured bar across the top and nothing else, as the service first looked.",
                "head": None, "cover": None, "time": "cyan", "label_ink": "cyan", "numbers": "plain", "buttons": "words", "foot": None},
}
DEFAULT = "pdtext"


def of(cfg: Optional[Dict[str, Any]] = None) -> str:
    """The look this channel's service wears."""
    if cfg is None:
        import teletext_config
        cfg = teletext_config.load_teletext_config()
    look = cfg.get("look")
    return look if look in LOOKS else "classic"


def room(look: str) -> int:
    """How many rows a page has below its heading."""
    return BODY - 2 if look == "classic" else BODY - 5


def page(look: str, title: str, number: int, colour: str, body: List[Any], foot: str = "") -> List[Any]:
    """A whole page's rows: heading, `body`, and a line at the foot."""
    import teletext
    title = teletext.expand_station(title)
    lk = LOOKS[look]
    if lk["head"] is None:
        return ([teletext.title_bar(title, str(number), bg=colour, fg=on(colour)), ""] + list(body))[:BODY]
    head = [lk["head"](title.upper()[:19], colour).row(), "", "", ""]
    rows = head + list(body)[:room(look)]
    rows += [""] * (BODY - 1 - len(rows))
    return rows + [_foot(lk, foot, number)]


def _foot(lk: _L, text: str, number: int) -> Dict[str, Any]:
    line = f" {text}"[:COLS - 7].ljust(COLS - 6) + f"P{number} ".rjust(6)
    bg = lk["foot"]
    return {"spans": [{"text": line, "color": on(bg) if bg else lk["time"], "bg": bg}]}


def _entry(lk: _L, s: Dict[str, Any], width: int, note: str = "") -> List[Dict[str, Any]]:
    """A section as it stands on the contents page."""
    import teletext
    name = teletext.nice(teletext.expand_station(s["title"]))
    if lk["numbers"] == "block":
        number = [{"text": f" {s['page']} ", "color": on(s["colour"]), "bg": s["colour"]}, {"text": " ", "color": "white"}]
    else:
        number = [{"text": f" {s['page']}  ", "color": s["colour"]}]
    left = width - 6
    spans = number + [{"text": name[:left], "color": "white"}]
    if note and left - len(name) > 8:
        spans += [{"text": "  " + note[:left - len(name) - 2].ljust(left - len(name) - 2), "color": lk["time"]}]
    elif left > len(name):
        spans += [{"text": " " + "." * (left - len(name) - 3) + "  " if left - len(name) > 3 else " " * (left - len(name)), "color": "blue"}]
    return spans


def contents(look: str, name: str, strapline: str, sections: List[Dict[str, Any]], now: str = "", then: str = "") -> List[Any]:
    """Page 100, made from the sections there are."""
    import teletext
    lk = LOOKS[look]
    name = teletext.expand_station(name).strip().upper()
    if lk["cover"] is None:
        rows: List[Any] = [teletext.title_bar(name, "100", bg="blue", fg="white"), ""]
    else:
        cover = lk["cover"](name[:19])
        rows = [cover.row()] + [""] * (cover.rows - 1)
    if strapline:
        rows.append({"spans": [{"text": teletext.expand_station(strapline)[:COLS - 2].center(COLS - 1), "color": lk["time"]}]})
    for word, title in (("NOW ", now), ("NEXT", then)):
        if title:
            ink = lk["label_ink"]
            rows.append({"spans": [{"text": f" {word} ", "color": on(ink), "bg": ink}, {"text": f" {title}"[:COLS - 8], "color": "white"}]})
    rows.append("")
    last = BODY if lk["cover"] is None else BODY - 1
    free = last - len(rows)
    n = len(sections)
    if n * 2 <= free:
        lines = [_entry(lk, s, COLS - 2, _NOTES.get(s["kind"], "")) for s in sections]
        gap = True
    else:
        half = (n + 1) // 2
        blank = [{"text": "", "color": "white"}]
        lines = [_entry(lk, sections[i], COLS // 2) + (_entry(lk, sections[i + half], COLS // 2) if i + half < n else blank) for i in range(half)]
        gap = half * 2 <= free
    for line in lines:
        rows.append({"spans": line})
        if gap:
            rows.append("")
    rows = rows[:last]
    if lk["cover"] is not None:
        rows += [""] * (last - len(rows)) + [_foot(lk, "Type a page number, or press a coloured button", 100)]
    return rows


_NOTES = {"now_next": "what is on, and what follows", "listings": "the whole day", "highlights": "picked from the schedule",
          "feed": "the latest headlines", "weather": "the forecast and the map", "quiz": "play with the coloured buttons",
          "daily": "a new one each day", "about": "hours, and how to use this service", "page": ""}


def buttons(look: str, fastext: Dict[str, int], words: Dict[str, str]) -> List[Dict[str, Any]]:
    """The coloured buttons along the foot of a page."""
    quarter = COLS // 4
    blocks = LOOKS[look]["buttons"] == "blocks"
    spans = []
    for colour in ("red", "green", "yellow", "blue"):
        target = fastext.get(colour)
        label = words.get(colour) or (str(target) if target else "")
        if blocks and label:
            spans += [{"text": f" {label}".ljust(quarter - 1)[:quarter - 1], "color": on(colour), "bg": colour}, {"text": " ", "color": "white"}]
        else:
            spans.append({"text": f" {label}".ljust(quarter)[:quarter], "color": colour, "bg": None})
    return spans
