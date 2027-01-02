"""The strip along the bottom of the news: the latest stories, one after another, and the
time. Each starts with the channel's star and is told to its end: the headline, and then what
the feed says of it. It is put over the picture as it is played, so the clock is right and a story that
broke since the half hour was made is there too. Where a page has no room for the strip the
time is in the corner by itself, and on the cards there is a count to when there is news."""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from branding import badge

from . import desk, looks
from .looks import art

logger = logging.getLogger(__name__)

OVERLAY = 4                                 # its place among the player's overlays (direct_playout.py)
_STEP = 0.5


def box(sw: int, sh: int, edges: Any = None) -> Tuple[int, int, int, int]:
    """Where the strip goes on a screen of sw x sh: x, y, w, h. The news is 16:9, and
    `edges` is what the player says is round it (its osd-dimensions): a picture can be made
    smaller than the screen."""
    from .pages import STRIP
    w = min(sw, round(sh * 16 / 9))
    h = round(w * 9 / 16)
    left, over = (sw - w) // 2, (sh - h) // 2
    try:
        l, t = max(0, int(edges["ml"])), max(0, int(edges["mt"]))
        pw, ph = sw - l - max(0, int(edges["mr"])), sh - t - max(0, int(edges["mb"]))
        if pw > sw // 4 and abs(pw / ph - 16 / 9) < 0.06:   # the news, not an advert that has just ended
            left, over, w, h = l, t, pw, ph
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        pass
    top, foot = (round(h * v / 720) for v in STRIP)
    return left, over + top, w, foot - top


def _clock_width(h: int) -> int:
    from branding.channel_coast.art import font
    return round(font(max(10, round(h * 0.52)), art.BOLD).getlength("00:00") + 90 * h / 54)


def draw(text: str, clock: str, w: int, h: int, label: str = "LATEST", star: Optional[bool] = None):
    """One line with its label and the time; no room is kept for a time of "". `star`: whether
    a story starts with it, which has the star before it; None keeps no place for one."""
    from PIL import Image, ImageDraw
    from branding.channel_coast.art import font
    im = Image.new("RGBA", (w, h), art.tone((8, 20, 70, 255)))
    d = ImageDraw.Draw(im)
    k, f = h / 54, font(max(10, round(h * 0.52)), art.BOLD)
    left, right = round(f.getlength(label) + 120 * k), w - _clock_width(h) if clock else w
    d.rectangle([0, 0, left, h], fill=art.RED + (255,))
    if clock:
        d.rectangle([right, 0, w, h], fill=art.tone((4, 10, 40, 255)))
    d.rectangle([0, 0, w, max(1, round(3 * k))], fill=art.GOLD + (255,))
    mid = h * 0.54
    d.text((64 * k, mid), label, font=f, fill=(255, 255, 255, 255), anchor="lm")
    if clock:
        d.text((w - 64 * k, mid), clock, font=f, fill=art.GOLD + (255,), anchor="rm")
    x = left + 26 * k
    if star is not None:
        if star:
            mark = badge.star(round(_STAR * k), 1.5, of=looks.current())
            im.alpha_composite(mark, (round(left + 18 * k), round(h * 0.52 - mark.height / 2)))
        x = left + (26 + _STAR) * k
    room = right - x - (_EDGES - 26) * k
    if f.getlength(text) > room:
        while text and f.getlength(text + "…") > room:
            text = text.rsplit(" ", 1)[0] if " " in text else text[:-1]
        text += "…"
    d.text((x, mid), text, font=f, fill=(255, 255, 255, 255), anchor="lm")
    return im


_EDGES = 48                                 # of a strip 54 high: what is kept clear round the words
_STAR = 42                                  # and how tall the star is


@looks.cached(256)
def parts(text: str, w: int, h: int, clock: bool, label: str = "LATEST") -> List[str]:
    """A line as it is shown: all of it, in as many goes as it needs, with dots while there is
    more of it to come."""
    from branding.channel_coast.art import font
    k, f = h / 54, font(max(10, round(h * 0.52)), art.BOLD)
    room = w - round(f.getlength(label) + 120 * k) - (_clock_width(h) if clock else 0) - (_EDGES + _STAR) * k
    words = text.split()
    wide = f.getlength(" ".join(words))
    if wide <= room:
        return [" ".join(words)]
    goes = math.ceil(wide / room)
    while goes <= len(words):                               # as even as they will go: not one word by itself at the end
        out, row = [], ""
        for i, x in enumerate(words):
            row = f"{row} {x}".strip()
            if len(out) < goes - 1 and i < len(words) - 1 and f.getlength(f"{row} {words[i + 1]}") > wide / goes * 1.08:
                out.append(row)
                row = ""
        out.append(row)
        out = [x for x in out if x]
        out = [x + (" …" if i < len(out) - 1 else "") for i, x in enumerate(out)]
        if all(f.getlength(x) <= room for x in out):
            return out
        goes += 1
    return [text]                                           # one word too long for the line: draw() cuts it


def secs(line: str) -> float:
    """How long a line is up: time to look down at it, and to read it."""
    return max(4.5, 1.5 + len(line) / 13)


def draw_clock(clock: str, w: int, h: int):
    """The time by itself."""
    from PIL import Image, ImageDraw
    from branding.channel_coast.art import font
    im = Image.new("RGBA", (w, h), art.tone((4, 10, 40, 255)))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, w, max(1, round(h / 18))], fill=art.GOLD + (255,))
    d.text((w - 64 * h / 54, h * 0.54), clock, font=font(max(10, round(h * 0.52)), art.BOLD), fill=art.GOLD + (255,), anchor="rm")
    return im


def waiting(due: Optional[datetime], now: float) -> str:
    """What the cards say about when there will be news."""
    if due is None:
        return looks.word("shortly")
    left = max(0, int(due.timestamp() - now + 0.999))
    at = f"{due.hour % 12 or 12}.{due.minute:02d}"
    return f"{looks.word('news')} at {at}" + (f", in {left // 60}:{left % 60:02d}" if left < 3600 else "") if left else looks.word("next")


_MOST = 230                                 # letters of what is said after a headline


def _rest(text: str) -> str:
    """What the feed says of a story, in whole sentences, or "" if it has none that fit."""
    t = re.sub(r"\s+([,.!?;:])", r"\1", " ".join(str(text or "").split()))
    if re.search(r"(?:…|\.\.+|\[…\])\W*$", t):               # the feed stopped in the middle of it
        t = t[:max([m.end() for m in re.finditer(r"(?<=[a-z0-9)])[.!?][\"'”’]?(?=\s)", t)] or [0])]
    if len(t) > _MOST:
        ends = [m.end() for m in re.finditer(r"(?<=[a-z0-9)])[.!?][\"'”’]?(?=\s+[\"'“‘]?[A-Z0-9£$€])", t)]
        t = t[:max([e for e in ends if e <= _MOST] or [0])]
    return t if not t or re.search(r"[.!?][\"'”’)]?$", t) else t + "."


def told(head: str, text: str) -> List[str]:
    """A story on the strip: its headline and what there is to add, or only the second when it
    has all of the headline in it."""
    rest = _rest(text)
    if not rest:
        return [head]
    a, b = desk._gist(head), desk._gist(rest)
    if a and len(a & b) >= 0.65 * len(a):
        return [rest]
    return [head] if b <= a else [head, rest]


def stories(number: int) -> List[List[str]]:
    """What there is to tell. A feed's own headline is given whole: there is room for all of it here."""
    out = []
    for s in desk.running_order(number)[:24]:
        script = s.get("script") or {}
        out.append(told(script["head"] if script and script.get("by") != "feed" else desk.short(s["title"], 200), s.get("text") or ""))
    return out


class Strip:
    """Follows one half hour of news on the player. `playing()` gives what is on: (the edition,
    its channel), (None, its channel) for the cards, or None when it is something else."""

    def __init__(self, mpv: Any, stage, playing):
        self.mpv, self.stage, self.playing = mpv, stage, playing
        self.up: Optional[tuple] = None
        self._number: Optional[int] = None
        self._stories: List[List[str]] = []
        self._shown: Dict[str, int] = {}                    # a story -> when it was last told to its end: first, second...
        self._on: Optional[Dict[str, Any]] = None           # the one that is being told
        self._cfg: Dict[str, Any] = {}
        self._due: Optional[datetime] = None
        self._read, self._asked = 0.0, 0.0

    def wanted(self) -> Optional[Dict[str, Any]]:
        """{number, what: strip, heads or cards}, or None for nothing."""
        on = self.playing()
        if not on:
            return None
        if on[0] is None:
            import standby                                  # one with its own countdown has no need of this
            return None if standby.is_one(self.mpv.last_file) and standby.counts(self.mpv.last_file) else {"number": on[1], "what": "cards"}
        pos = self.mpv.get("time-pos")
        if pos is None:
            return None
        left = next((b - pos for a, b in on[0].get("strips") or [] if a <= pos < b), None)
        if left is not None:
            return {"number": on[1], "what": "strip", "left": left}
        if any(r["kind"] == "heads" and r["at"] + 0.3 <= pos < r["at"] + r["secs"] - 0.8 for r in on[0].get("rows") or []):
            return {"number": on[1], "what": "heads"}
        return None

    def _line(self, now: float, left: float, size: tuple) -> Tuple[str, bool]:
        """(the line that is up now, whether a story starts with it). A story is begun only if
        there is time to finish it: the strip goes in `left` seconds."""
        on = self._on
        if on and (on["size"] != size or not on["since"] <= now < on["since"] + 60):
            on = self._on = None
        if on and now >= on["since"] + secs(on["lines"][on["i"]]):
            if on["i"] + 1 < len(on["lines"]):
                on["i"], on["since"] = on["i"] + 1, now
            else:
                on = self._next(now, left, size) or dict(on)            # no time for another: this one stays
        elif not on:
            on = self._next(now, left, size)
            if not on:                                                  # a few seconds of it: a headline
                return next((x[0] for x in self._stories if len(parts(x[0], *size)) == 1), ""), True
        self._on = on
        if on["i"] == len(on["lines"]) - 1 and not on["told"]:
            on["told"] = True
            self._shown[on["story"]] = max(self._shown.values(), default=0) + 1
        return on["lines"][on["i"]], on["i"] == 0

    def _next(self, now: float, left: float, size: tuple) -> Optional[Dict[str, Any]]:
        """The story there is time for that was shown longest ago: a new one before any."""
        for x in sorted(self._stories, key=lambda x: self._shown.get(x[0], 0)):
            lines = [p for part in x for p in parts(part, *size)]
            if sum(secs(p) + _STEP for p in lines) <= left:
                return {"story": x[0], "lines": lines, "i": 0, "since": now, "size": size, "told": False}
        return None

    def _look(self, want: Dict[str, Any], now: float, w: int = 1280, h: int = 54) -> Optional[Tuple[str, str, str, Optional[bool]]]:
        """(what, its words, the time, whether a story starts with them), or None for nothing."""
        number = want["number"]
        if number != self._number:                          # the other news channel: none of this one's stories there
            self._number, self._read, self._asked, self._due = number, 0.0, 0.0, None
            self._shown, self._on = {}, None
        if want["what"] != "strip":
            self._on = None
        if now - self._read > 60 or now < self._read:
            self._read, self._cfg = now, desk.load(number)
            self._stories = stories(number) if self._cfg["strip"] and want["what"] != "cards" else []
            have = {x[0] for x in self._stories}
            self._shown = {x: n for x, n in self._shown.items() if x in have} if have else self._shown
        clock = datetime.fromtimestamp(now).strftime("%H:%M") if self._cfg.get("clock") else ""
        if want["what"] == "cards":
            self._read = 0.0                                # the stories are wanted as soon as there is news
            if now - self._asked > 10 or now < self._asked:
                from . import studio
                self._asked, self._due = now, studio.due(number, datetime.fromtimestamp(now), self._due)
            return "cards", waiting(self._due, now), clock, None
        if want["what"] == "strip" and self._stories:
            text, first = self._line(now, want["left"], (w, h, bool(clock)))
            return "strip", text, clock, first
        return (want["what"] if want["what"] == "heads" else "clock", "", clock, None) if clock else None

    def tick(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        want = self.wanted()
        with looks.wearing(desk.look(want["number"]) if want else looks.NEWS):
            self._tick(want, now)

    def _tick(self, want: Optional[Dict[str, Any]], now: float) -> None:
        if want:
            sw, sh = int(self.mpv.get("osd-width") or 1920), int(self.mpv.get("osd-height") or 1080)
            x, y, w, h = box(sw, sh, self.mpv.get("osd-dimensions"))
        look = self._look(want, now, w, h) if want else None
        if not look:
            if not want:
                self._on = None                             # an unfinished story is told again from its start
            self.down()
            return
        put = (*look, x, y, w, h)
        if put == self.up:
            return
        what, text, clock, star = look
        if what in ("heads", "clock"):
            cw = _clock_width(h)
            x, w = x + w - cw, cw
            y += round(h * 42 / 54) if what == "heads" else 0          # under the headline
            im = draw_clock(clock, w, h)
        else:
            im = draw(text, clock, w, h, "PLEASE STAND BY") if what == "cards" else draw(text, clock, w, h, star=star)
        raw = self.stage("/tmp/tvstation-newsstrip.bgra", im.tobytes("raw", "BGRA"))
        if (self.wanted() or {}).get("what") == want["what"]:       # still, after the drawing of it
            self.mpv.command("overlay-add", OVERLAY, x, y, raw, 0, "bgra", w, h, w * 4)
            self.up = put

    def down(self) -> None:
        if self.up is not None:
            self.mpv.command("overlay-remove", OVERLAY)
            self.up = None

    def run(self, stop: threading.Event) -> None:
        while not stop.wait(_STEP if self.playing() or self.up else 1.0):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - never at the cost of the picture
                logger.exception("The strip of headlines")
                stop.wait(10)
