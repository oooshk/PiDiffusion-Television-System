"""The tape shelf — every cassette the timer has recorded, as a pile of tapes.

The other half of tape mode. The guide is where you set a timer; this is where
you go to watch what one recorded. Deliberately a SEPARATE screen rather than a
page of the grid: a shelf is a stack of cassettes, not a channel against a
clock, and squeezing it into the grid would have meant one of them reading
badly.

**It is drawn as the objects themselves**, not as a list with an icon beside
each row. Cassettes lean on each other at slight angles with hand-written spine
labels, because that is how you find a tape on a real shelf — you read the
spines. The selected one slides out of the pile. It costs a few milliseconds of
compositing per keypress and it is the difference between a menu and a shelf.

Two things about the drawing that are not obvious:

**The angles are DERIVED FROM THE TAPE'S ID, never random.** Every arrow press
re-renders the whole screen, so a random lean would make the pile twitch on
every press — which from a sofa reads as a rendering fault, not as charm. The
same tape leans the same way for ever.

**Everything is composited through rotation**, so each cassette is rendered
square into its own RGBA image and turned. The label is turned again, a degree
off the shell, because a label stuck on perfectly straight is the one detail
that would make the whole thing look drawn rather than photographed.

Blitted onto mpv's OSD exactly like the guide (playout/epg.py); anything about
that mechanism worth knowing is documented over there.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter

from playout.epg import (WIDTH, HEIGHT, _PAD, _BG, _TEXT, _TEXT_DIM,
                         _ACCENT, _NOW, _REC, _font, _fit)

logger = logging.getLogger(__name__)

_TITLE_H = 50
_FOOTER_H = 44

# SYSTEM fonts here, not the station's own faces.
#
# Two reasons, and the second is the one that matters. This is the video
# recorder's screen, not the broadcaster's: the station's brand faces belong on
# the guide and the captions, and a machine in the corner of the room having its
# own plainer typeface is exactly right. And the station faces are incomplete —
# clearfacegothic-bold has no U+25CF and no arrows, so a record light typed as
# "●" came out as an empty box, which reads as a rendering fault from a sofa.
# DejaVu has the lot.
_SYS_BOLD_CANDIDATES = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                        "fonts/clearfacegothic-bold.ttf")
_SYS_CANDIDATES = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                   "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                   "fonts/clearfacegothic-bold.ttf")
_SYS_MONO_CANDIDATES = ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
                        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
                        "fonts/Courier-Bold.ttf")
# The label is written by hand, so it wants the least mechanical face available.
# DejaVu Serif italic is not handwriting, but at label size it reads as
# something somebody wrote rather than as UI text, which is the whole job.
_INK_CANDIDATES = ("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
                   "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                   "fonts/clearfacegothic-bold.ttf")


def _first_present(candidates) -> str:
    """The first font that is actually installed. A box without DejaVu falls
    back to the station's own faces rather than to PIL's bitmap default, which
    at these sizes is unreadable."""
    for path in candidates:
        try:
            if Path(path).exists():
                return path
        except Exception:  # noqa: BLE001
            continue
    return candidates[-1]


_FONT_BOLD = _first_present(_SYS_BOLD_CANDIDATES)
_FONT_PLAIN = _first_present(_SYS_CANDIDATES)
_FONT_MONO = _first_present(_SYS_MONO_CANDIDATES)
_FONT_INK = _first_present(_INK_CANDIDATES)

# ---- the room the shelf is in
_ROOM_TOP = (26, 24, 30)
_ROOM_BOT = (14, 13, 17)
# ---- the cassette itself. Not black: black plastic under a television's own
# light is a very dark warm grey, and true black reads as a hole in the screen.
_SHELL_HI = (58, 58, 66)
_SHELL_LO = (24, 24, 29)
_SHELL_EDGE = (86, 86, 96)
_SHELL_DARK = (12, 12, 15)
# ---- the paper label somebody wrote on
_PAPER = (234, 230, 214)
_PAPER_SHADE = (206, 200, 180)
_PAPER_EDGE = (172, 166, 148)
_INK = (32, 34, 46)
_INK_FADE = (96, 96, 110)

# How much of each cassette the one in front leaves visible. A real pile shows
# you the spine and little else; this is the whole readability budget, and it
# has to clear the label's title AND the line under it — a tape number sliced
# in half by the tape in front is worse than no tape number.
_PITCH = 96
_CASS_W = 760
_CASS_H = 132
_LEAN = 2.6          # degrees, at the extremes
_STACK_X = 200       # where the pile sits, before its lean and the pull-out

# Composited cassettes, keyed by everything drawn on them. Every arrow press
# re-renders the screen and a cassette costs ~90ms to draw, turn and shadow —
# so without this the shelf would be slower per press than the guide, which was
# itself the subject of eleven commits about keeping up with a cursor. Only the
# two tapes whose selection changed are rebuilt on a press; the rest are hits.
_cass_cache: Dict[Any, Image.Image] = {}
_CACHE_MAX = 48
# The room behind the pile never changes, so it is built once.
_bg_cache: Optional[Image.Image] = None


def _hhmm(seconds: float) -> str:
    """A tape counter reads in hours and minutes, so this does too."""
    m = int(max(0, seconds) // 60)
    return f"{m // 60}h{m % 60:02d}" if m >= 60 else f"{m}min"


def _counter(seconds: float) -> str:
    """The counter reading: hours, minutes and seconds from the start of the
    tape. Later machines read like this instead of the four-digit odometer,
    and unlike the odometer the number means something — you can tell how far
    into a six-hour LP tape you are without doing arithmetic."""
    s = int(max(0.0, float(seconds or 0.0)))
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def _jitter(key: str, spread: float) -> float:
    """A stable -spread..+spread for this tape, from its id.

    Stable is the entire point: see the module docstring. A tape leans the same
    way every time it is drawn, so the pile is still between keypresses."""
    h = int(hashlib.sha1(str(key or "x").encode()).hexdigest()[:8], 16)
    return ((h % 2000) / 1000.0 - 1.0) * spread


def _vertical_gradient(size: Tuple[int, int], top, bottom) -> Image.Image:
    """A one-pixel-wide gradient stretched to size — cheaper than shading per
    pixel, and the only lighting this picture needs."""
    w, h = size
    strip = Image.new("RGB", (1, max(1, h)))
    px = strip.load()
    for y in range(max(1, h)):
        t = y / max(1, h - 1)
        px[0, y] = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
    return strip.resize((w, h), Image.BILINEAR).convert("RGBA")


def _label_image(w: int, h: int, tape: Dict[str, Any], when: str) -> Image.Image:
    """The sticky label: cream paper, a ruled line, and a title written on it."""
    lab = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(lab)
    d.rounded_rectangle([0, 0, w - 1, h - 1], radius=2, fill=_PAPER, outline=_PAPER_EDGE)
    # The printed part of a blank label: a coloured header strip with the
    # maker's name, then the ruled space you write in.
    d.rectangle([1, 1, w - 2, 17], fill=(72, 96, 148))
    d.text((7, 9), "VIDEO CASSETTE", font=_font(_FONT_BOLD, 9),
           fill=(226, 230, 240), anchor="lm")
    # WHICH STATION it came off, beside the speed on the printed strip.
    # The deck is box-wide — one machine in the house, whatever the television
    # is tuned to — so a shelf can hold recordings from several channels, and
    # until now they were indistinguishable in the pile: the channel was only
    # on the detail panel, and only for whichever tape the cursor was on. The
    # tape has always CARRIED it (vcr._build_tape records channel and
    # channel_name); it just never said so where you look.
    speed = tape.get("speed") or "SP"
    chan = str(tape.get("channel_name")
               or (f"CH {tape.get('channel')}" if tape.get("channel") else "")).strip()
    head = f"{chan}   {speed}" if chan else speed
    d.text((w - 7, 9), _fit(d, head, _font(_FONT_BOLD, 9), w - 120),
           font=_font(_FONT_BOLD, 9), fill=(226, 230, 240), anchor="rm")
    d.line([6, h - 13, w - 6, h - 13], fill=_PAPER_SHADE, width=1)

    titles = tape.get("titles") or ([tape.get("title")] if tape.get("title") else [])
    written = titles[0] if titles else "Recording"
    if len(titles) > 1:
        written += f"  + {len(titles) - 1} more"
    f_ink = _font(_FONT_INK, 21)
    d.text((8, 34), _fit(d, written, f_ink, w - 16), font=f_ink, fill=_INK, anchor="lm")
    # The number and the date share the line UNDER the title, both hard against
    # the LEFT edge. Two goes at this were wrong: at the foot of the label the
    # tape in front covers them, and right-aligned they sit exactly where the
    # next tape's lean lifts its corner over them. The left end of a label is
    # the only part of a tape in the middle of a pile you can always read.
    num = tape.get("label") or ""
    f_small = _font(_FONT_MONO, 13)
    d.text((8, 60), num, font=f_small, fill=_INK_FADE, anchor="lm")
    d.text((8 + (d.textlength(num, font=f_small) + 14 if num else 0), 60),
           _fit(d, when, _font(_FONT_INK, 13), w - 130), font=_font(_FONT_INK, 13),
           fill=_INK_FADE, anchor="lm")
    # Stuck on by hand, so it is never quite square to the shell.
    return lab.rotate(_jitter(tape.get("id"), 1.1), expand=True,
                      resample=Image.BICUBIC)


def _cassette_image(tape: Dict[str, Any], when: str, selected: bool) -> Image.Image:
    """One VHS cassette, face on, before it is turned.

    The recognisable parts, in the order they read from across a room: a black
    shell wider than it is tall, a big pale label across most of it, two reel
    windows with tape on them, and the flap along the front edge.
    """
    w, h = _CASS_W, _CASS_H
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))

    # ---- shell
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=9, fill=255)
    hi, lo = (_SHELL_HI, _SHELL_LO)
    if selected:
        hi = tuple(min(255, c + 26) for c in hi)
        lo = tuple(min(255, c + 18) for c in lo)
    img.paste(_vertical_gradient((w, h), hi, lo), (0, 0), mask)
    d = ImageDraw.Draw(img)
    # A lit top edge and a dark underside is the whole trick that makes moulded
    # plastic look like plastic rather than like a rectangle.
    d.line([9, 1, w - 10, 1], fill=_SHELL_EDGE, width=2)
    d.line([9, h - 2, w - 10, h - 2], fill=_SHELL_DARK, width=2)
    # A soft diagonal sheen, as a television's own light would lay across a
    # gloss shell. Composited through the shell mask so it cannot spill past
    # the rounded corners, which is what would give it away.
    sheen = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(sheen).polygon(
        [(0, 0), (int(w * 0.42), 0), (int(w * 0.20), h), (0, h)],
        fill=(255, 255, 255, 13))
    ImageDraw.Draw(sheen).polygon(
        [(int(w * 0.44), 0), (int(w * 0.50), 0), (int(w * 0.28), h),
         (int(w * 0.22), h)], fill=(255, 255, 255, 9))
    img.alpha_composite(Image.composite(sheen, Image.new("RGBA", (w, h), (0, 0, 0, 0)),
                                        mask))

    # ---- reel windows, right of the label, with tape wound on the spools
    for cx in (w - 148, w - 62):
        d.ellipse([cx - 34, h / 2 - 34, cx + 34, h / 2 + 34], fill=(16, 16, 20),
                  outline=(70, 70, 80))
        d.ellipse([cx - 27, h / 2 - 27, cx + 27, h / 2 + 27], fill=(44, 34, 30))
        d.ellipse([cx - 13, h / 2 - 13, cx + 13, h / 2 + 13], fill=(150, 150, 158),
                  outline=(90, 90, 98))
        for k in range(6):
            a = 2 + k * 4
            d.arc([cx - 27 + a, h / 2 - 27 + a, cx + 27 - a, h / 2 + 27 - a],
                  0, 360, fill=(58, 44, 38))

    # ---- the flap along the front edge, and its metal hinge line
    d.rounded_rectangle([12, h - 26, w - 12, h - 8], radius=4, fill=(30, 30, 36),
                        outline=(52, 52, 60))
    d.line([16, h - 24, w - 16, h - 24], fill=(74, 74, 84), width=1)

    # ---- label
    lab = _label_image(int(w * 0.62), h - 34, tape, when)
    img.alpha_composite(lab, (16, 14))

    # ---- a moulded VHS mark on the shell above the windows
    d.text((w - 106, 16), "VHS", font=_font(_FONT_BOLD, 13), fill=(96, 96, 106),
           anchor="mm")
    if tape.get("ran_out"):
        # A sticker in the gap between the label and the reel windows, high
        # enough up to survive the pile's overlap — the fact that a tape ran out
        # mid-programme is exactly what you need to know BEFORE playing it.
        gx = int(w * 0.62) + 30
        d.rounded_rectangle([gx, 16, gx + 74, 40], radius=3, fill=_NOW)
        d.text((gx + 37, 28), "RAN OUT", font=_font(_FONT_BOLD, 11),
               fill=(24, 16, 4), anchor="mm")
    return img


def _turned_cassette(tape: Dict[str, Any], when: str, selected: bool) -> Image.Image:
    """A cassette, drawn, turned, and with its own shadow baked in — cached.

    The shadow is what welds the stack together: without it the cassettes read
    as stickers on a background rather than as objects lying on each other. It
    is baked into the same image as the tape so a pile is one composite per
    cassette instead of two."""
    key = (tape.get("id"), selected, tape.get("label"), tape.get("title"),
           tuple(tape.get("titles") or ()), when, tape.get("speed"),
           bool(tape.get("ran_out")))
    hit = _cass_cache.get(key)
    if hit is not None:
        return hit
    cass = _cassette_image(tape, when, selected)
    angle = _jitter(tape.get("id"), _LEAN)
    turned = cass.rotate(angle, expand=True, resample=Image.BICUBIC)
    pad = 16
    out = Image.new("RGBA", (turned.width + pad * 2, turned.height + pad * 2),
                    (0, 0, 0, 0))
    shadow = Image.new("RGBA", turned.size, (0, 0, 0, 0))
    shadow.paste((0, 0, 0, 165 if selected else 130), (0, 0), turned.split()[3])
    out.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(7)),
                        (pad - 5, pad + (11 if selected else 7)))
    out.alpha_composite(turned, (pad, pad))
    if len(_cass_cache) >= _CACHE_MAX:
        _cass_cache.clear()      # a shelf is small; a wipe beats an LRU here
    _cass_cache[key] = out
    return out


# The deck's on-screen display, drawn at this size for a 720p screen and
# scaled to whatever the OSD actually is — see DirectPlayout._tape_osd.
_OSD_W, _OSD_H = 330, 96

_OSD_ICONS = {"play": "▶", "pause": "‖", "ff": "▶▶",
              "rew": "◀◀", "stop": "■", "end": "▶❘"}


def render_counter(state: str, position: float, length: float,
                   label: Optional[str] = None, rate: float = 0.0):
    """The counter, as a small panel to sit in the corner of the picture.

    A real machine kept this on its front panel and put it on screen only when
    you pressed something — so this is drawn on a deck key and taken off a few
    seconds later, rather than living over the programme. It is its own small
    bitmap rather than a full-screen overlay: the guide has to compose the
    whole screen, this has to sit in one corner of it, and blitting 330x96
    costs a fraction of blitting 1920x1080 on every wind tick.
    """
    img = Image.new("RGBA", (_OSD_W, _OSD_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, _OSD_W - 1, _OSD_H - 1], radius=10,
                        fill=(8, 8, 11, 214), outline=(70, 70, 82, 220))
    icon = _OSD_ICONS.get(state, "▶")
    d.text((18, 34), icon, font=_font(_FONT_BOLD, 26),
           fill=_REC if state == "rew" else _TEXT, anchor="lm")
    if rate and state in ("ff", "rew"):
        d.text((18, 62), f"×{int(rate)}", font=_font(_FONT_MONO, 14),
               fill=_TEXT_DIM, anchor="lm")
    d.text((86, 34), _counter(position), font=_font(_FONT_MONO, 30),
           fill=_TEXT, anchor="lm")
    tail = " · ".join(x for x in (label or "",
                                      f"of {_counter(length)}" if length else "") if x)
    d.text((86, 64), _fit(d, tail, _font(_FONT_MONO, 14), _OSD_W - 104),
           font=_font(_FONT_MONO, 14), fill=_TEXT_DIM, anchor="lm")
    # How far along the tape is, under the readout — the one thing the numbers
    # alone don't tell you at a glance.
    if length > 0:
        bx0, bx1, by = 86, _OSD_W - 18, _OSD_H - 12
        d.line([bx0, by, bx1, by], fill=(56, 56, 66), width=3)
        frac = max(0.0, min(1.0, position / length))
        if frac > 0:
            d.line([bx0, by, bx0 + (bx1 - bx0) * frac, by], fill=_ACCENT, width=3)
    return img


# A deck message that is not about POSITION — the record speed, a Plus+ code
# being keyed in. Wider than the counter because it carries words; its own file
# so neither panel ever has to grow or shrink the other's mmap.
_NOTE_W, _NOTE_H = 460, 96


def render_deck_note(heading: str, detail: str = "", sub: str = "",
                     accent: bool = False):
    """The deck talking to the room: "REC SPEED — LP", a code being typed, the
    timer it set. Same corner and the same few seconds as the counter, because
    from the sofa they are the same machine speaking."""
    img = Image.new("RGBA", (_NOTE_W, _NOTE_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, _NOTE_W - 1, _NOTE_H - 1], radius=10,
                        fill=(8, 8, 11, 214),
                        outline=(_REC if accent else (70, 70, 82)))
    d.text((18, 26), _fit(d, heading, _font(_FONT_BOLD, 22), _NOTE_W - 36),
           font=_font(_FONT_BOLD, 22), fill=_REC if accent else _TEXT, anchor="lm")
    if detail:
        d.text((18, 56), _fit(d, detail, _font(_FONT_MONO, 26), _NOTE_W - 36),
               font=_font(_FONT_MONO, 26), fill=_TEXT, anchor="lm")
    if sub:
        d.text((18, 80), _fit(d, sub, _font(_FONT_MONO, 14), _NOTE_W - 36),
               font=_font(_FONT_MONO, 14), fill=_TEXT_DIM, anchor="lm")
    return img


def render_shelf(index: int = 0, tapes: Optional[List[Dict[str, Any]]] = None,
                 timers: Optional[List[Dict[str, Any]]] = None,
                 recording: Optional[Dict[str, Any]] = None,
                 now: Optional[datetime] = None,
                 wind: Optional[str] = None, wind_rate: float = 0.0,
                 position: Optional[float] = None) -> Dict[str, Any]:
    """Draw the shelf with the cursor on `index`.

    Returns the pixels plus what the caller needs to navigate and act: how many
    tapes there are, which one is selected, and the selected tape itself. The
    caller keeps no copy of the list — same contract as render_epg, for the same
    reason: two copies of "which one is highlighted" is how the guide came to
    play the neighbour of what was on screen.

    `wind` ("rew"/"ff") draws the selected tape as WINDING, at `wind_rate`, with
    `position` overriding the counter stored in the library — a wind repaints
    several times a second and writing every one of those through to the file
    would be a lot of disk for a number that is about to change again.
    """
    now = now or datetime.now()
    if tapes is None or timers is None or recording is None:
        try:
            import vcr
            st = vcr.status()
            tapes = st["tapes"] if tapes is None else tapes
            timers = ([t for t in st["timers"] if t.get("status") == "armed"]
                      if timers is None else timers)
            recording = st["recording"] if recording is None else recording
        except Exception:  # noqa: BLE001
            logger.exception("Tape shelf: could not read the library")
            tapes, timers, recording = tapes or [], timers or [], None

    global _bg_cache
    if _bg_cache is None:
        _bg_cache = _vertical_gradient((WIDTH, HEIGHT), _ROOM_TOP, _ROOM_BOT)
    img = _bg_cache.copy()
    d = ImageDraw.Draw(img)
    f_hint = _font(_FONT_BOLD, 16)
    f_meta = _font(_FONT_MONO, 14)

    def _when(t: Dict[str, Any]) -> str:
        # WHEN IT WAS TAPED, not when the tape was written out — the useful
        # thing on a shelf is the evening it came off air.
        raw = t.get("start") or t.get("recorded") or ""
        try:
            return datetime.fromisoformat(str(raw)).strftime("%a %d %b %Y, %H:%M")
        except Exception:  # noqa: BLE001
            return str(raw)[:16]

    # ---- title bar
    d.rectangle([0, 0, WIDTH, _TITLE_H], fill=(10, 10, 13))
    d.line([0, _TITLE_H, WIDTH, _TITLE_H], fill=(48, 48, 56), width=1)
    d.text((_PAD + 6, _TITLE_H / 2), "VIDEO CASSETTES", font=_font(_FONT_BOLD, 28),
           fill=_TEXT, anchor="lm")
    if recording:
        d.ellipse([WIDTH - _PAD - 250, _TITLE_H / 2 - 6, WIDTH - _PAD - 238,
                   _TITLE_H / 2 + 6], fill=_REC)
        d.text((WIDTH - _PAD - 230, _TITLE_H / 2),
               _fit(d, f"RECORDING {recording.get('title') or ''}".strip(), f_hint, 220),
               font=f_hint, fill=_REC, anchor="lm")
    else:
        d.text((WIDTH - _PAD - 6, _TITLE_H / 2),
               f"{len(tapes)} tape{'' if len(tapes) == 1 else 's'}",
               font=_font(_FONT_BOLD, 18), fill=_TEXT_DIM, anchor="rm")

    if not tapes:
        # An empty shelf is the normal state of a station that has just turned
        # tape mode on, so it explains itself rather than looking broken.
        d.text((_PAD + 24, _TITLE_H + 70), "There are no tapes yet.",
               font=_font(_FONT_BOLD, 30), fill=_TEXT, anchor="la")
        for k, line in enumerate((
                "Open the Guide, find a programme and press RECORD to set a timer.",
                "Whatever is on air in that window ends up on a tape you can play here.",
                "Nothing is recorded unless a timer was set before it aired — that is the",
                "whole idea of tape mode. If you would rather it just kept everything,",
                "turn tape mode off in the control room and catch-up comes back.")):
            d.text((_PAD + 24, _TITLE_H + 124 + k * 26), line,
                   font=_font(_FONT_PLAIN, 17), fill=_TEXT_DIM, anchor="la")

    index = max(0, min(int(index), max(0, len(tapes) - 1)))
    # The pile is drawn from the top down and each cassette overlaps the one
    # above it, so what you read is a stack of spines with the last one whole.
    stack_top = _TITLE_H + 26
    panel_y = HEIGHT - _FOOTER_H - 138
    per_page = max(1, int((panel_y - 26 - stack_top - (_CASS_H - _PITCH)) // _PITCH))
    page = index // per_page
    shown = tapes[page * per_page:(page + 1) * per_page]

    # The SELECTED tape is drawn LAST so it lies on top of the pile, pulled
    # half out. Drawn in list order it ended up buried under every tape below
    # it — the cursor was the one thing on screen you could not see, which is
    # the same fault the guide spent eleven commits on in a different form.
    order = [i for i in range(len(shown)) if (page * per_page + i) != index]
    order += [i for i in range(len(shown)) if (page * per_page + i) == index]
    for i in order:
        t = shown[i]
        sel = (page * per_page + i) == index
        # Out of the pile when selected: a tape you are about to play is pulled
        # half out, which is both how you would do it and the clearest possible
        # cursor — no outline needed.
        x = _STACK_X + _jitter(t.get("id"), 9) + (58 if sel else 0)
        y = stack_top + i * _PITCH
        img.alpha_composite(_turned_cassette(t, _when(t), sel), (int(x), int(y)))

    if len(tapes) > per_page:
        # WHERE YOU ARE on the shelf, not just which page. A pile of four with a
        # dim "2/3" beside it does not read as ten tapes; the cursor's own
        # position does, and it is the thing you are actually tracking as you
        # hold the down key. The page count stays for the shape of the shelf.
        d.text((WIDTH - _PAD - 14, panel_y - 22),
               f"TAPE {index + 1} OF {len(tapes)}",
               font=_font(_FONT_BOLD, 17), fill=_TEXT, anchor="rm")
        d.text((WIDTH - _PAD - 14, panel_y - 42),
               f"page {page + 1} of {-(-len(tapes) // per_page)}", font=f_meta,
               fill=_TEXT_DIM, anchor="rm")

    # ---- what is on the tape under the cursor
    sel_tape = tapes[index] if tapes else None
    if sel_tape:
        d.rounded_rectangle([_PAD, panel_y, WIDTH - _PAD, panel_y + 128], radius=6,
                            fill=(18, 18, 23), outline=(52, 52, 62))
        d.rectangle([_PAD, panel_y, WIDTH - _PAD, panel_y + 3], fill=_ACCENT)
        titles = sel_tape.get("titles") or []
        head = f"{sel_tape.get('label') or 'TAPE'}   {sel_tape.get('title') or ''}"
        d.text((_PAD + 18, panel_y + 26), _fit(d, head, _font(_FONT_BOLD, 24), WIDTH - 420),
               font=_font(_FONT_BOLD, 24), fill=_TEXT, anchor="lm")
        used = sum(float(s.get("seconds") or 0) for s in (sel_tape.get("segments") or []))
        cap = sel_tape.get("capacity_minutes")
        meta = (f"{sel_tape.get('channel_name') or 'CH ' + str(sel_tape.get('channel'))}"
                f"   ·   {_when(sel_tape)}   ·   {sel_tape.get('speed') or 'SP'}"
                f"   ·   {_hhmm(used)}" + (f" of {cap // 60}h" if cap else ""))
        d.text((_PAD + 18, panel_y + 56), _fit(d, meta, f_meta, WIDTH - 420),
               font=f_meta, fill=_TEXT_DIM, anchor="lm")
        if sel_tape.get("ran_out"):
            d.text((WIDTH - _PAD - 18, panel_y + 56), "TAPE RAN OUT", font=f_hint,
                   fill=_NOW, anchor="rm")
        # What is actually ON it, in order — a tape with an evening on it is
        # nothing like a tape with one programme, and the shelf should say which
        # this is before you put it in.
        if titles:
            line = "   ▸   ".join(titles[:4]) + ("   …" if len(titles) > 4 else "")
            d.text((_PAD + 18, panel_y + 88), _fit(d, line, _font(_FONT_PLAIN, 15),
                                                   WIDTH - 200),
                   font=_font(_FONT_PLAIN, 15), fill=_TEXT_DIM, anchor="lm")
        # Where this tape is standing. A shelf of tapes somebody has been
        # watching is a shelf of tapes stopped part way through, and the one
        # question you have picking one up is "how far did I get?" — so the
        # counter is on the shelf, not only on the deck.
        pos = (float(position) if position is not None
               else float(sel_tape.get("position") or 0.0))
        pos = max(0.0, min(pos, used))
        x1 = WIDTH - _PAD - 18
        if wind:
            chip = (f"{'◀◀ REWINDING' if wind == 'rew' else '▶▶ FAST FORWARD'}"
                    f"   ×{int(wind_rate)}")
            fill, ink = (_REC if wind == "rew" else _ACCENT), (255, 255, 255)
        elif pos > 1:
            chip, fill, ink = "PRESS OK TO RESUME", _PAPER, (20, 20, 26)
        else:
            chip, fill, ink = "PRESS OK TO PLAY", _PAPER, (20, 20, 26)
        w = d.textlength(chip, font=f_hint)
        d.rounded_rectangle([x1 - w - 24, panel_y + 14, x1, panel_y + 46], radius=16,
                            fill=fill)
        d.text((x1 - 12, panel_y + 30), chip, font=f_hint, fill=ink, anchor="rm")
        # Below the RAN OUT badge, not beside it: at +74 the counter's ascenders
        # ran into that badge's descenders on any tape that had run out, which
        # on a shelf of ten is most of them.
        d.text((x1, panel_y + 84), _counter(pos), font=_font(_FONT_MONO, 26),
               fill=_TEXT if pos > 1 else _TEXT_DIM, anchor="rm")
        # The tape itself, as a bar: how far through it the counter is.
        bx0, bx1, by = _PAD + 18, WIDTH - _PAD - 18, panel_y + 114
        d.line([bx0, by, bx1, by], fill=(52, 52, 62), width=4)
        if used > 0 and pos > 0:
            d.line([bx0, by, bx0 + (bx1 - bx0) * min(1.0, pos / used), by],
                   fill=_REC if wind == "rew" else _ACCENT, width=4)

    # ---- footer: what is set to record, and what the buttons do
    fy = HEIGHT - _FOOTER_H
    d.rectangle([0, fy, WIDTH, HEIGHT], fill=(10, 10, 13))
    d.line([0, fy, WIDTH, fy], fill=(48, 48, 56), width=1)
    nxt = None
    for t in sorted(timers or [], key=lambda x: str(x.get("start") or "")):
        try:
            if datetime.fromisoformat(t["start"]) > now:
                nxt = t
                break
        except Exception:  # noqa: BLE001
            continue
    if nxt:
        try:
            when = datetime.fromisoformat(nxt["start"]).strftime("%a %H:%M")
        except Exception:  # noqa: BLE001
            when = ""
        left = (f"● NEXT TIMER  {when}  {nxt.get('title') or ''}"
                f"  ({nxt.get('channel_name') or ''})")
        colour = _REC
    elif timers:
        left, colour = f"{len(timers)} timer(s) set", _TEXT_DIM
    else:
        left, colour = "No timers set", _TEXT_DIM
    d.text((_PAD + 14, fy + _FOOTER_H / 2), _fit(d, left, f_hint, WIDTH - 520),
           font=f_hint, fill=colour, anchor="lm")
    d.text((WIDTH - _PAD - 14, fy + _FOOTER_H / 2),
           "OK play   ·   ◀◀ ▶▶ wind   ·   BLUE wipe   ·   GUIDE back",
           font=f_hint, fill=_TEXT_DIM, anchor="rm")

    return {"image": img, "index": index, "count": len(tapes),
            "page": page, "per_page": per_page,
            "selected": sel_tape}
