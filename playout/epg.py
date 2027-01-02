"""The on-screen programme guide — a grid of every channel against a clock.

Rendered to a PNG and held on screen exactly like a teletext page (see
DirectPlayout.show_epg), because that is already the mechanism for "put a still
on air until the viewer presses something".

Two things drive the design:

**It sizes itself to the station.** Row height is derived from how many
channels exist, so one channel gets a tall readable strip and eight get a dense
grid, with no layout constants to revisit when a channel is added. Below the
minimum readable height it pages instead of shrinking further.

**Times are ABSOLUTE, not time-of-day.** A broadcast day runs past midnight, so
a guide opened at 23:50 has to show tonight running into tomorrow morning —
which lives in a different day's array. Every slot is resolved to a real
datetime first (see _programmes_for), and the grid is then a plain window over
those. The wrap detection itself is imported from direct_playout rather than
reimplemented; there are already five copies of that rule in this codebase and
they have drifted apart before.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

WIDTH, HEIGHT = 1280, 720

# Screen furniture
_TITLE_H = 48          # "Television Guide" + day and clock
_AXIS_H = 32           # the clock across the grid
_CHAN_W = 196          # channel column down the left
_FOOT_H = 36           # the key bar
_SECTION_GAP = 8
_PAD = 10
_GAP = 4               # between blocks
_RADIUS = 7

# A row has to stay legible from a sofa; below this we page rather than shrink.
_ROW_MIN = 58
# ...and above this a row is just wasted screen. Whatever the cap leaves over
# goes to the details panel, which is the useful way to spend it: a two-channel
# station gets a big readable synopsis, an eight-channel one a dense grid and a
# compact strip. Same layout code, no constants to revisit per station.
_ROW_MAX = 126
# The details panel is capped as well, or a two-channel station spends four
# hundred pixels on three lines of text. Whatever neither the rows nor the
# panel want is shared top and bottom, so a sparse guide sits centred instead
# of hanging off the clock.
_DETAILS_MIN = 196
_DETAILS_MAX = 300

def _scroll_back_limit() -> int:
    """How far back the guide will scroll, in minutes (negative).

    Tied to the retention window rather than fixed: there is no point letting
    the viewer scroll into days the archive has already pruned, and no point
    stopping them a day short of days it still holds. Read per call, so
    changing the setting takes effect without a restart."""
    try:
        import guide_config
        return -int(guide_config.history_days()) * 24 * 60
    except Exception:  # noqa: BLE001
        return -7 * 24 * 60

# How much time is on screen at once. Three hours is about the most that stays
# readable at 1280 wide once a title has to fit inside a half-hour block.
_WINDOW_MINUTES = 180
_TICK_MINUTES = 30
# How far either side of the window to look when working out what "the next
# programme" is. A three-hour window can hold two long films, so without this
# the cursor runs out of neighbours almost immediately and right/left stop
# stepping. Cheap — the schedule parse behind it is cached.
_NEIGHBOUR_PAD_H = 12
# How long a keypress will wait for a synopsis off the NAS before going
# without one. Short: a missing line of text is nothing, a stuttering
# cursor is the fault being fixed. See _plot_for.
_PLOT_DEADLINE = 0.12
# ...and how long the INFO banner will. Longer, because that press IS the
# question — see _plot_for. Still bounded: a dead share must not leave the
# viewer holding a button that never answers.
_INFO_PLOT_DEADLINE = 2.0

# Navy and broadcast blue (redesigned 2026-12-13 after a set-top-box guide the
# operator supplied: info and picture on top, rounded blue blocks below).
_BG = (10, 22, 44)
_TITLE_BG = (5, 13, 28)          # header, footer, panels
_AXIS_BG = (13, 29, 56)
_CHAN_BG = (20, 42, 78)
_BLOCK = (23, 47, 86)
_BLOCK_NOW = (31, 61, 108)
_BLOCK_QUIET = (15, 31, 58)      # closedown and other non-programme filler
_BLOCK_SEL = (30, 136, 229)      # under the selection cursor
_TEXT = (236, 242, 252)
_TEXT_DIM = (150, 172, 204)
_LINE = (38, 68, 112)
_NOW = (72, 198, 255)            # the now line, "ON NOW", the live channel
_ACCENT = (110, 178, 255)
# The record light, and the shelf. Red for "this is set to record" is the one
# convention every machine that ever had a timer agreed on.
_REC = (232, 62, 58)
_TAPE = (206, 206, 220)
_REMIND = (255, 193, 7)

_FONT_BOLD = "fonts/clearfacegothic-bold.ttf"
_FONT_MONO = "fonts/Courier-Bold.ttf"
_FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"
_font_cache: Dict[Tuple[str, int], ImageFont.FreeTypeFont] = {}
_families_cache: Dict[str, Any] = {}


def font_families() -> Dict[str, Dict[str, str]]:
    """{family: {style: path}} for every font file in fonts/, by the names the
    files themselves carry ("Barlow" / "SemiBold"). Re-read when the folder
    changes, so a font added from the Producer is offered straight away."""
    try:
        stamp = _FONTS_DIR.stat().st_mtime_ns
    except OSError:
        return {}
    if _families_cache.get("stamp") == stamp:
        return _families_cache["families"]
    fams: Dict[str, Dict[str, str]] = {}
    for f in sorted(_FONTS_DIR.iterdir()):
        if f.suffix.lower() not in (".ttf", ".otf"):
            continue
        try:
            fam, style = ImageFont.truetype(str(f), 12).getname()
        except Exception:  # noqa: BLE001
            continue
        fams.setdefault(fam or f.stem, {})[style or "Regular"] = str(f)
    _families_cache.update(stamp=stamp, families=fams)
    return fams


def _use_guide_font() -> None:
    """Point the guide's two faces at the family chosen in its settings: the
    boldest weight for titles, a regular one for times and text. Falls back to
    the faces it always had if the family is missing."""
    global _FONT_BOLD, _FONT_MONO
    try:
        import guide_config
        want = guide_config.load().get("font") or ""
    except Exception:  # noqa: BLE001
        want = ""
    styles = font_families().get(want) or {}
    bold = next((styles[s] for s in ("Bold", "SemiBold", "Medium", "Regular") if s in styles), None)
    text = next((styles[s] for s in ("Medium", "Regular", "SemiBold", "Bold") if s in styles), None)
    _FONT_BOLD = bold or "fonts/clearfacegothic-bold.ttf"
    _FONT_MONO = text or "fonts/Courier-Bold.ttf"
# path -> (mtime_ns, parsed schedule). See _programmes_for.
_sched_cache: Dict[str, Tuple[int, Dict[str, Any]]] = {}
# media path -> plot, so the details panel does not re-read a sidecar off the
# NAS on every keypress.
_plot_cache: Dict[str, str] = {}


def _clean(title: str) -> str:
    try:
        from title_utils import clean_title
        return clean_title(title) or title
    except Exception:  # noqa: BLE001
        return title


def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    key = (path, size)
    if key not in _font_cache:
        try:
            _font_cache[key] = ImageFont.truetype(path, size)
        except Exception:  # noqa: BLE001
            _font_cache[key] = ImageFont.load_default()
    return _font_cache[key]


# -- Rendered-text cache (2026-12-03) ------------------------------------------
# Rasterising text is most of what a guide repaint costs: ~130 labels per
# frame, ~300 ms on a busy Pi, which made every cursor press feel sticky. Almost
# all of those labels are identical from one press to the next (only the
# cursor and the details panel change), so each one is rasterised once into an
# alpha tile and composited after that. Tiles are built as colour + coverage
# alpha, so compositing gives the same pixels as drawing straight onto the
# guide's opaque background.
from collections import OrderedDict as _OD
_TEXT_TILES: "_OD" = _OD()
_TEXT_TILES_MAX = 4000


def _cached_text(img, orig, xy, text, fill=None, font=None, anchor=None, **kw):
    if kw or font is None or not isinstance(text, str) or not text \
            or not hasattr(font, "getbbox") or img.mode != "RGBA":
        return orig(xy, text, fill=fill, font=font, anchor=anchor, **kw)
    if fill is None:
        fill = (255, 255, 255)
    if isinstance(fill, int) or len(fill) not in (3, 4):
        return orig(xy, text, fill=fill, font=font, anchor=anchor, **kw)
    key = (text, getattr(font, "path", id(font)), getattr(font, "size", 0), tuple(fill), anchor)
    hit = _TEXT_TILES.get(key)
    if hit is None:
        try:
            l, t, r, b = font.getbbox(text, anchor=anchor or "la")
        except Exception:  # noqa: BLE001
            return orig(xy, text, fill=fill, font=font, anchor=anchor, **kw)
        w, h = max(1, int(r - l) + 2), max(1, int(b - t) + 2)
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).text((-l, -t), text, fill=255, font=font, anchor=anchor or "la")
        a = fill[3] if len(fill) == 4 else 255
        if a != 255:
            mask = mask.point(lambda v, a=a: v * a // 255)
        tile = Image.new("RGBA", (w, h), tuple(fill[:3]) + (0,))
        tile.putalpha(mask)
        hit = (tile, int(l), int(t))
        _TEXT_TILES[key] = hit
        if len(_TEXT_TILES) > _TEXT_TILES_MAX:
            _TEXT_TILES.popitem(last=False)
    else:
        _TEXT_TILES.move_to_end(key)
    tile, l, t = hit
    x, y = int(round(xy[0])) + l, int(round(xy[1])) + t
    # alpha_composite takes no negative or out-of-frame offsets: crop to fit.
    cx, cy = max(0, -x), max(0, -y)
    cw = min(tile.width, img.width - x) - cx
    ch = min(tile.height, img.height - y) - cy
    if cw <= 0 or ch <= 0:
        return None
    src = tile if (cx, cy, cw, ch) == (0, 0, tile.width, tile.height) \
        else tile.crop((cx, cy, cx + cw, cy + ch))
    img.alpha_composite(src, (x + cx, y + cy))
    return None


def _caching_draw(img):
    d = ImageDraw.Draw(img)
    orig = d.text
    d.text = lambda xy, text, *a, **kw: (_cached_text(img, orig, xy, text, *a, **kw)
                                         if not a else orig(xy, text, *a, **kw))
    return d


def _fit(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
    """`text` trimmed with an ellipsis until it fits `max_w`. Memoised: the
    same labels are fitted on every guide repaint."""
    if not text:
        return ""
    key = (text, getattr(font, "path", id(font)), getattr(font, "size", 0), int(max_w))
    hit = _FIT_MEMO.get(key)
    if hit is None:
        hit = _fit_uncached(draw, text, font, max_w)
        if len(_FIT_MEMO) > 6000:
            _FIT_MEMO.clear()
        _FIT_MEMO[key] = hit
    return hit


_FIT_MEMO: dict = {}


def _fit_uncached(draw, text: str, font, max_w: int) -> str:
    if draw.textlength(text, font=font) <= max_w:
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + ell, font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return (text[:lo] + ell) if lo else ""


# --------------------------------------------------------------------------- data
def _programmes_for(number: int, window_start: datetime,
                    window_end: datetime) -> List[Dict[str, Any]]:
    """One channel's programmes overlapping the window, as ABSOLUTE times.

    A day's array is two runs — everything up to midnight, then the
    after-midnight tail that finishes that day's night. The tail therefore airs
    on the FOLLOWING calendar date, which is the whole reason this resolves to
    datetimes before doing any layout. Walks the day before, the day of and the
    day after the window so a guide opened near midnight is complete in both
    directions.
    """
    import internet_tv
    if internet_tv.on(number):
        return internet_tv.listings(number, window_start, window_end)
    try:
        import channels
        import json
        from direct_playout import _split_broadcast_day, _slot_secs
    except Exception:  # noqa: BLE001
        logger.exception("EPG: could not load the schedule machinery")
        return []
    # Cached on the file's mtime. Every arrow press re-renders the whole grid,
    # and re-parsing a schedule per channel per press is pure latency on a Pi
    # for a file that changes about once a day.
    try:
        path = channels.config_path("schedule.json", number)
        stamp = path.stat().st_mtime_ns
        hit = _sched_cache.get(str(path))
        if hit and hit[0] == stamp:
            sched = hit[1]
        else:
            with open(path) as f:
                sched = json.load(f)
            _sched_cache[str(path)] = (stamp, sched)
    except Exception:  # noqa: BLE001
        return []

    try:
        import schedule_history
    except Exception:  # noqa: BLE001
        schedule_history = None

    out: List[Dict[str, Any]] = []
    today = datetime.now().date()
    base = window_start.date() - timedelta(days=1)
    # Enough days to cover the whole range asked for, not a fixed three — the
    # neighbour lookup asks for a padded span so that "next programme" can be
    # one that has not come into view yet.
    span = (window_end.date() - base).days + 2
    for day_offset in range(0, span):
        date = base + timedelta(days=day_offset)
        # A PAST date comes from the dated archive where there is one. The live
        # schedule is a week keyed by weekday, so by now its "tuesday" is NEXT
        # Tuesday's plan, not what went out last Tuesday — reading it for a past
        # date would list programmes that never aired and offer catch-up on
        # files that were never played. See schedule_history.
        raw = None
        if date < today and schedule_history is not None:
            raw = schedule_history.load(number, date)
        if raw is None:
            # A one-off schedule for this date (Christmas Day) wins over the
            # weekday — see dated_schedules.py.
            try:
                import dated_schedules
                hit = dated_schedules.get(dated_schedules.path_beside(path), date)
            except Exception:  # noqa: BLE001
                hit = None
            raw = (hit or {}).get("programs") if hit else None
        if raw is None:
            raw = sched.get(date.strftime("%A").lower()) or []
        raw = [s for s in raw
               if not s.get("disabled") and not s.get("epg_hidden")]
        if not raw:
            continue
        head, tail = _split_broadcast_day(raw)
        # head airs on `date`; the tail is that night running into the next.
        for slots, on in ((head, date), (tail, date + timedelta(days=1))):
            for s in slots:
                secs = _slot_secs(s)
                start = datetime.combine(on, datetime.min.time()) + timedelta(seconds=secs)
                mins = int(s.get("duration") or 0)
                if mins <= 0:
                    continue
                end = start + timedelta(minutes=mins)
                if end <= window_start or start >= window_end:
                    continue
                out.append({"start": start, "end": end,
                            # Tidied here too, so archived days written
                            # before a title fix also read cleanly.
                            "title": _clean(s.get("title") or ""), "type": s.get("type") or "",
                            # The file behind it — what makes catch-up possible
                            # for something that has already aired.
                            "media": s.get("media") or s.get("path")})
    out.sort(key=lambda p: p["start"])
    return _tidy(out, window_start, window_end)


def programmes_between(channel: int, start: datetime,
                       end: datetime) -> List[Dict[str, Any]]:
    """What a channel had on between two absolute times — the listings as the
    guide itself would draw them.

    Public so the video recorder can resolve a tape's contents through exactly
    the same reading of the schedule that is on screen (see vcr._programmes).
    Everything hard about the question is already solved in here: the two runs
    either side of midnight, the dated archive for past dates, and the
    closedown trimming. A second implementation would be a sixth copy of the
    broadcast-day rule, and the five that exist have drifted apart before.
    """
    return _programmes_for(int(channel), start, end)


def _name_of(number: Optional[int]) -> str:
    try:
        import channels
        return (channels.get(number) or {}).get("name") or ""
    except Exception:  # noqa: BLE001
        return ""


def _on_number(number: int, start: datetime, end: datetime) -> List[Dict[str, Any]]:
    """A row of the guide: the station's programmes, or all those that share its number."""
    try:
        import channel_share
        if channel_share.guests(number):
            return channel_share.listings(number, start, end)
    except Exception:  # noqa: BLE001
        logger.exception("EPG: could not read who shares channel %s", number)
    return _programmes_for(number, start, end)


def _tidy(items: List[Dict[str, Any]], window_start: datetime,
          window_end: datetime) -> List[Dict[str, Any]]:
    """Make a row's blocks non-overlapping, the way they actually air.

    Two things need it, and both would otherwise draw one programme on top of
    another:

    * Every day carries a leading 00:00 CLOSEDOWN as a safety net, and it
      claims the whole run-up to that day's opening hour — hours the PREVIOUS
      day's night still owns. Listed whole it covers the late film it is
      supposed to follow. direct_playout._running_order re-bases the same row
      onto the end of yesterday's tail, and script.js trims it against
      prevDayCoversUntil; this is that rule again, expressed on absolute times
      so it cannot drift out of step with them.
    * Slot durations are what the scheduler budgeted, not what the file runs
      to, so a programme can nominally overrun the next one's start by a
      minute or two. Playout truncates at the next slot's boundary — the guide
      shows the same thing rather than a sliver of overlap.
    """
    real = [p for p in items if p["type"] not in ("closedown", "testcard")]
    kept: List[Dict[str, Any]] = []
    for p in items:
        if p["type"] in ("closedown", "testcard"):
            # Give way to any real programme still running over its start.
            for r in real:
                if r["start"] <= p["start"] < r["end"]:
                    p = {**p, "start": r["end"]}
            if p["start"] >= p["end"] or p["start"] >= window_end:
                continue
        kept.append(p)
    kept.sort(key=lambda p: p["start"])
    for i, p in enumerate(kept[:-1]):
        nxt = kept[i + 1]["start"]
        if p["end"] > nxt:
            p["end"] = nxt
    return [p for p in kept if p["end"] > p["start"] and p["end"] > window_start]


def _plot_for(media: str, deadline: Optional[float] = None) -> str:
    """The synopsis for `media`, but never at the cost of a slow keypress.

    The sidecar lives beside the file on the NAS, and a cold read over CIFS
    measured 600-800ms — which showed up as exactly the stutter this whole
    change is about, on the presses that happened to land on a film nobody had
    looked at yet. So the read is bounded and done off the drawing thread: if
    it does not answer quickly the panel goes out without a synopsis this time
    and the answer is cached for the next press, by which point it is instant.

    `deadline` overrides how long to wait, because the two callers are asking
    different questions. Moving the guide cursor is a sweep — dropping a line of
    text off one frame of it is nothing, and 0.12s is what keeps that sweep
    smooth. Pressing INFO is a single deliberate press that means "tell me about
    this", and answering it with "no synopsis for this one yet" when there is
    one, purely because the share was cold, is the wrong trade in that
    direction (see render_info_banner).

    A daemon thread, deliberately, so a wedged share cannot hold up shutdown —
    the same reasoning as the poster lookup behind the 2026-08-09 break stall."""
    if not media:
        return ""
    if media in _plot_cache:
        # A file with no plot of its own may since have had a fuller synopsis
        # looked up (see synopsis.py) — that is an in-memory read, so it is
        # checked every time rather than cached as "nothing" here.
        return _plot_cache[media] or _synopsis_for(media)
    result: Dict[str, str] = {}

    def _read():
        try:
            from playout.llm_script import sidecar
            sc = sidecar(media) or {}
            result["plot"] = (sc.get("plot") or "").strip()
            try:
                import synopsis
                _syn_info[media] = synopsis.describe(media, None, sc)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            result["plot"] = ""
        _plot_cache[media] = result["plot"]

    t = threading.Thread(target=_read, daemon=True, name="epg-plot")
    t.start()
    t.join(_PLOT_DEADLINE if deadline is None else float(deadline))
    return result.get("plot", "") or _synopsis_for(media)


# What synopsis.py needs to find a file's looked-up synopsis, kept from the
# sidecar read above so the guide never reads the sidecar twice.
_syn_info: Dict[str, Dict[str, Any]] = {}
_pic_cache: Dict[Tuple[str, int, int], Any] = {}
_ROOT_DIR = Path(__file__).resolve().parent.parent


def _bell(d, cx: float, cy: float, fill) -> None:
    """A small bell, the reminder mark. Drawn, as no bundled face has one."""
    d.pieslice([cx - 7, cy - 8, cx + 7, cy + 6], 180, 360, fill=fill)
    d.polygon([(cx - 7, cy - 1), (cx + 7, cy - 1), (cx + 9, cy + 5), (cx - 9, cy + 5)], fill=fill)
    d.ellipse([cx - 2, cy + 5, cx + 2, cy + 9], fill=fill)


def _confirm_box(img, d, mode: str, prog: Dict[str, Any], channel_name: str) -> None:
    """The "set a reminder?" question, dimming the guide behind it."""
    img.alpha_composite(Image.new("RGBA", img.size, (0, 0, 0, 150)))
    w, h = 640, 236
    x0, y0 = (WIDTH - w) // 2, (HEIGHT - h) // 2
    d.rounded_rectangle([x0, y0, x0 + w, y0 + h], radius=14, fill=_TITLE_BG,
                        outline=_REMIND, width=3)
    _bell(d, x0 + 36, y0 + 40, _REMIND)
    head = "Set a reminder?" if mode == "set" else "Cancel this reminder?"
    d.text((x0 + 60, y0 + 40), head, font=_font(_FONT_BOLD, 28), fill=_TEXT, anchor="lm")
    title = _clean(prog["title"]) or prog["type"].title()
    f_t = _font(_FONT_BOLD, 26)
    d.text((x0 + 28, y0 + 92), _fit(d, title, f_t, w - 56), font=f_t, fill=_TEXT, anchor="lm")
    when = f"{prog['start']:%a %d %b}  {prog['start']:%H:%M} – {prog['end']:%H:%M}"
    if channel_name:
        when += f"  ·  {channel_name}"
    f_w = _font(_FONT_MONO, 19)
    d.text((x0 + 28, y0 + 126), _fit(d, when, f_w, w - 56), font=f_w, fill=_ACCENT, anchor="lm")
    f_k = _font(_FONT_BOLD, 17)
    by = y0 + h - 44
    yes = "Set reminder" if mode == "set" else "Cancel reminder"
    buttons = (((76, 175, 80), "OK", yes), ((150, 172, 204), "<", "Back"))
    for k, (col, key, what) in enumerate(buttons):
        bx = x0 + 28 + k * 300
        kw = 46
        d.rounded_rectangle([bx, by - 14, bx + kw, by + 14], radius=7, fill=col)
        if key == "<":
            d.polygon([(bx + kw / 2 + 5, by - 7), (bx + kw / 2 + 5, by + 7),
                       (bx + kw / 2 - 7, by)], fill=(6, 14, 30))
        else:
            d.text((bx + kw / 2, by), key, font=f_k, fill=(6, 14, 30), anchor="mm")
        d.text((bx + kw + 12, by), what, font=f_k, fill=_TEXT, anchor="lm")


def _key_arrows(d, cx: float, cy: float, sideways: bool, fill) -> None:
    """Two small triangles, left/right or up/down, centred on (cx, cy)."""
    r = 5
    if sideways:
        d.polygon([(cx - 4, cy - r), (cx - 4, cy + r), (cx - 4 - 2 * r, cy)], fill=fill)
        d.polygon([(cx + 4, cy - r), (cx + 4, cy + r), (cx + 4 + 2 * r, cy)], fill=fill)
    else:
        d.polygon([(cx - 4 - 2 * r, cy + 3), (cx - 4, cy + 3), (cx - 4 - r, cy - 7)], fill=fill)
        d.polygon([(cx + 4, cy - 3), (cx + 4 + 2 * r, cy - 3), (cx + 4 + r, cy + 7)], fill=fill)


def _picture_for(media: str, w: int, h: int):
    """The programme's library thumbnail, cropped to fill w x h, or None.
    Thumbnails are local files (thumbnails/<source>/<relative path>.jpg), so
    this is quick; the answer is cached, a miss included, so a programme with
    no thumbnail costs one look and no more."""
    if not media:
        return None
    key = (media, int(w), int(h))
    if key in _pic_cache:
        return _pic_cache[key]
    pic = None
    try:
        import json as _json
        import thumbnails
        srcs = _json.loads((_ROOT_DIR / "config" / "media_sources.json").read_text()).get("sources") or []
        for src in srcs:
            root = (src or {}).get("path") or ""
            if root and media.startswith(root.rstrip("/") + "/"):
                tp = _ROOT_DIR / thumbnails.thumbnail_path(src.get("name"), root, media)
                if tp.is_file():
                    im = Image.open(tp).convert("RGB")
                    scale = max(w / im.width, h / im.height)
                    im = im.resize((max(w, int(im.width * scale + 0.5)),
                                    max(h, int(im.height * scale + 0.5))), Image.BILINEAR)
                    l, t = (im.width - w) // 2, (im.height - h) // 2
                    pic = im.crop((l, t, l + w, t + h)).convert("RGBA")
                break
    except Exception:  # noqa: BLE001 — a picture is never worth the guide
        logger.debug("No guide picture for %s", media, exc_info=True)
    if len(_pic_cache) > 64:
        _pic_cache.clear()
    _pic_cache[key] = pic
    return pic


def _synopsis_for(media: str) -> str:
    info = _syn_info.get(media)
    if not info:
        return ""
    try:
        import synopsis
        return (synopsis.cached(info) or {}).get("text") or ""
    except Exception:  # noqa: BLE001
        return ""


def _channel_rows(when: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Every channel, in the order the remote steps through them."""
    try:
        import channel_share
        import channels
        # One row for each number. Where stations share one, it has the name of whoever is on.
        names = {c["number"]: c["name"] for c in channels.list_channels()}
        return [{"number": c["number"], "name": names[channel_share.on_now(c["number"], when)]}
                for c in channel_share.dials()]
    except Exception:  # noqa: BLE001
        logger.exception("EPG: could not read the channel list")
        return []


# --------------------------------------------------------------------------- render
def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int,
          max_lines: int) -> List[str]:
    """`text` broken to fit `max_w`, at most `max_lines`, last line elided."""
    words, lines, cur = (text or "").split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= max_w:
            cur = trial
            continue
        if cur:
            lines.append(cur)
        cur = w
        if len(lines) == max_lines:
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if lines and len(lines) == max_lines:
        remaining = " ".join(words[sum(len(l.split()) for l in lines):])
        if remaining:
            lines[-1] = _fit(draw, lines[-1] + " " + remaining, font, max_w)
    return lines


def render_info_banner(title: str, media: str = "", start: Optional[datetime] = None,
                       end: Optional[datetime] = None, now: Optional[datetime] = None,
                       channel_name: str = "", sw: int = WIDTH, sh: int = HEIGHT,
                       unlisted: bool = False, overrunning: bool = False, live: bool = False):
    """The INFO banner: what is on, when it started and finishes, how far
    through it is, and what it is about.

    What a viewer presses `i` for. Lives here rather than beside the aston
    because everything it needs is already here — the synopsis lookup with its
    NAS timeout, the fonts, and the guide's own palette, so pressing `i` and
    pressing GUIDE do not look like two different televisions.

    Drawn as a band across the bottom on a transparent frame, so it composites
    over the picture as an overlay rather than replacing it — an info banner
    that took the programme off screen would be a strange thing to offer.

    Returns a full-size RGBA image, or None if it cannot draw one."""
    title = _clean(title or "")
    _use_guide_font()
    try:
        now = now or datetime.now()
        img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        scale = max(0.5, sh / float(HEIGHT))
        pad = int(22 * scale)
        # Waited for properly, not sampled: a single deliberate press deserves
        # the sidecar read the guide's cursor sweep cannot afford. See _plot_for.
        plot = _plot_for(media or "", deadline=_INFO_PLOT_DEADLINE)
        if not plot and (media or title) and not unlisted and not live:
            # Nothing in the library — give the lookup a moment (see
            # synopsis.py). A press that misses it still starts it, so the
            # next INFO has it.
            try:
                import synopsis
                plot = (synopsis.lookup(synopsis.describe(media, title),
                                        deadline=1.5) or {}).get("text") or ""
            except Exception:  # noqa: BLE001
                plot = ""
        # The band is sized to what it actually has to say. A fixed height left
        # a third of it empty under a programme with no synopsis, which reads as
        # a graphic that failed to finish drawing rather than as a caption.
        f_body_probe = _font(_FONT_BOLD, max(12, int(21 * scale)))
        inner_probe = sw - (pad + int(44 * scale)) - pad
        plot_lines = _wrap(d, plot, f_body_probe, inner_probe, 3) if plot else []
        band_h = int((104 + 28) * scale) + int(24 * scale) * max(1, len(plot_lines))
        top = sh - band_h - int(28 * scale)
        # The band itself: the guide's own panel colour, a little transparent so
        # the picture reads through it the way a real DOG-era banner did.
        d.rounded_rectangle([pad, top, sw - pad, top + band_h],
                            radius=int(10 * scale), fill=(*_TITLE_BG, 232))
        # A rule of the "on now" orange down the left edge — the same colour the
        # guide uses for what is airing, so the two agree at a glance.
        d.rounded_rectangle([pad, top, pad + int(6 * scale), top + band_h],
                            radius=int(3 * scale), fill=_NOW)
        x = pad + int(22 * scale)
        y = top + int(16 * scale)
        f_eyebrow = _font(_FONT_BOLD, max(12, int(19 * scale)))
        f_title = _font(_FONT_BOLD, max(18, int(34 * scale)))
        f_body = _font(_FONT_BOLD, max(12, int(21 * scale)))
        inner = sw - x - pad - int(22 * scale)
        eyebrow = " · ".join([p for p in ("NOW ON", channel_name.upper()) if p])
        d.text((x, y), eyebrow, font=f_eyebrow, fill=_NOW if not unlisted else _TEXT_DIM,
               anchor="la")
        y += int(26 * scale)
        d.text((x, y), _fit(d, title or "Not listed", f_title, inner), font=f_title,
               fill=_TEXT, anchor="la")
        y += int(40 * scale)
        # Times, and how far in — the two facts a viewer who has just walked in
        # actually wants, which is why they are above the synopsis rather than
        # tucked under it.
        when = "Live from the internet" if live else ""
        if start and end and not live:
            when = f"{start.strftime('%H:%M')} – {end.strftime('%H:%M')}"
            total = max(1.0, (end - start).total_seconds())
            gone = min(max((now - start).total_seconds(), 0.0), total)
            when += f"   ·   {int(gone // 60)} min in of {int(total // 60)}"
            if overrunning:
                # Past its listed end and still on. Say so plainly: it is the
                # honest answer to "why does the guide say this finished", and
                # a film with a break spliced into it does it routinely.
                over = int(max(0.0, (now - end).total_seconds()) // 60)
                when += f"   ·   running {over} min over" if over else "   ·   running over"
            else:
                left = int((total - gone) // 60)
                when += f"   ·   {left} min left" if left > 0 else "   ·   ending"
        if not when and unlisted:
            # Say WHY there are no times rather than leaving a gap where they
            # should be. The listings ran out, or this is something the Control
            # Desk put up — either way the viewer is owed the sentence.
            when = "Not in tonight's listings"
        if when:
            d.text((x, y), when, font=f_body, fill=_TEXT_DIM, anchor="la")
            y += int(28 * scale)
        # The synopsis, measured above so the band could be sized to it.
        if plot_lines:
            for k, line in enumerate(plot_lines):
                d.text((x, y + k * int(24 * scale)), line, font=f_body,
                       fill=_TEXT, anchor="la")
        elif not live:
            d.text((x, y), "No synopsis for this one yet.", font=f_body,
                   fill=_TEXT_DIM, anchor="la")
        return img
    except Exception:  # noqa: BLE001 — a banner is never worth the picture
        logger.exception("Info banner render failed")
        return None


def render_epg(out_path: Optional[Path], now: Optional[datetime] = None, page: int = 0,
               on_air: Optional[int] = None,
               channels_override: Optional[List[Dict[str, Any]]] = None,
               scroll_minutes: int = 0,
               focus_row: int = 0,
               focus_at: Optional[datetime] = None,
               confirm: Optional[str] = None,
               focus_channel: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Draw the guide to `out_path`.

    `confirm` ("set" or "cancel") draws the reminder question over the guide,
    for the programme under the cursor: the first OK on a programme still to
    come asks, the second sets it (see DirectPlayout.epg_select).

    `page` selects which band of channels to show when there are more than fit
    at a readable height. `scroll_minutes` shifts the window, forwards or back.
    `focus_row` picks the channel and `focus_at` the programme STARTING at that
    time — the one the details panel describes and Select acts on. A programme
    rather than a grid position, so the window can follow the cursor instead of
    the cursor being an index into whatever the window happens to hold.

    Returns what the caller needs to navigate: how many pages and rows there
    are, how many programmes are in the focused row (so it can clamp), and the
    focused programme itself (so it can play it). None if it could not draw.
    """
    now = now or datetime.now()
    rows_all = channels_override if channels_override is not None else _channel_rows()
    if not rows_all:
        return None

    # The window starts on the half hour BEFORE now, so the current programme
    # is always visible with its start time rather than clipped off the left.
    anchor = now.replace(second=0, microsecond=0)
    anchor -= timedelta(minutes=anchor.minute % _TICK_MINUTES)
    scroll_minutes = max(_scroll_back_limit(), int(scroll_minutes))
    win_start = anchor + timedelta(minutes=scroll_minutes)
    # The cursor is a PROGRAMME, not a grid position, so the window follows it
    # rather than the other way round. Selecting something off the edge simply
    # brings it into view — which is what makes "right" always feel like "next
    # programme" instead of sometimes moving the highlight and sometimes
    # sliding the whole grid under a highlight that stays put.
    if focus_at is not None and not (win_start <= focus_at < win_start
                                     + timedelta(minutes=_WINDOW_MINUTES - _TICK_MINUTES)):
        win_start = focus_at.replace(second=0, microsecond=0)
        win_start -= timedelta(minutes=win_start.minute % _TICK_MINUTES)
        scroll_minutes = int((win_start - anchor).total_seconds() // 60)
    win_end = win_start + timedelta(minutes=_WINDOW_MINUTES)

    _use_guide_font()
    # Top to bottom: header, the details panel (text left, picture right),
    # the clock axis, the channel rows, the key bar. Row height still follows
    # the channel count, and below the readable minimum the guide pages;
    # whatever the rows do not need goes to the details panel, up to its cap.
    grid_x = _CHAN_W
    px_per_min = (WIDTH - grid_x - _PAD) / _WINDOW_MINUTES
    fixed = _TITLE_H + _AXIS_H + _FOOT_H + 3 * _SECTION_GAP
    usable = HEIGHT - fixed - _DETAILS_MIN
    per_page = len(rows_all)
    row_h = usable / max(1, per_page)
    if row_h < _ROW_MIN:
        per_page = max(1, int(usable // _ROW_MIN))
        row_h = usable / per_page
    row_h = min(row_h, _ROW_MAX)
    pages = max(1, -(-len(rows_all) // per_page))
    if focus_channel is not None:
        # Open on the channel being watched: its page, its row. With no
        # focus_at the cursor then lands on what that channel has on now.
        idx = next((k for k, c in enumerate(rows_all) if c["number"] == focus_channel), None)
        if idx is not None:
            page, focus_row = idx // per_page, idx % per_page
    page = max(0, min(page, pages - 1))
    rows = rows_all[page * per_page:(page + 1) * per_page]
    rows_h = row_h * max(1, per_page if pages > 1 else len(rows))
    details_y = _TITLE_H + _SECTION_GAP
    details_h = max(_DETAILS_MIN, min(_DETAILS_MAX, HEIGHT - fixed - rows_h))
    axis_y = details_y + details_h + _SECTION_GAP
    grid_y = axis_y + _AXIS_H
    top = grid_y + _GAP
    foot_y = HEIGHT - _FOOT_H

    # RGBA from the outset: the overlay path wants BGRA bytes, and
    # converting a 1920x1080 image afterwards is a whole extra pass over
    # two million pixels on every keypress.
    img = Image.new("RGBA", (WIDTH, HEIGHT), _BG + (255,))
    d = _caching_draw(img)

    # ---- what the video recorder has to say about what is on screen
    # One read for the whole frame, not one per block: see vcr.snapshot, which
    # is written for this path and does no listing work unless a timer has
    # actually come due. With tape mode off none of this is read at all and the
    # guide is exactly what it was.
    tape_mode = False
    _timers: List[Dict[str, Any]] = []
    _tapes: List[Dict[str, Any]] = []
    try:
        import vcr
        tape_mode = vcr.enabled()
        if tape_mode:
            snap = vcr.snapshot()
            _timers, _tapes = snap["timers"], snap["tapes"]
    except Exception:  # noqa: BLE001 — the recorder is never worth the guide
        logger.debug("Could not read the tape library for the guide", exc_info=True)

    try:
        import reminders as _reminders_mod
        _reminded = {(int(r["channel"]), r["start"]) for r in _reminders_mod.all_reminders()}
    except Exception:  # noqa: BLE001
        _reminded = set()

    def _reminder_on(number: Optional[int], p: Dict[str, Any]) -> bool:
        return number is not None and (int(number), p["start"].isoformat()) in _reminded

    def _timer_on(number: int, p: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The armed timer covering this programme, if any. Overlap rather than
        an exact start match, because a timer set by hand in the control room
        is a WINDOW — record 21:00-23:00 and both programmes in it are being
        recorded, which is what the viewer needs to see on the grid."""
        for t in _timers:
            try:
                if int(t.get("channel", -1)) != int(number):
                    continue
                ts = datetime.fromisoformat(t["start"])
                te = datetime.fromisoformat(t["end"])
            except Exception:  # noqa: BLE001
                continue
            if ts < p["end"] and p["start"] < te:
                return t
        return None

    def _tape_on(number: int, p: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], int]]:
        """(tape, segment) holding this programme, if it was taped."""
        for t in _tapes:
            if int(t.get("channel", -1)) != int(number):
                continue
            for i, seg in enumerate(t.get("segments") or []):
                try:
                    ss = datetime.fromisoformat(seg["start"])
                    se = datetime.fromisoformat(seg["end"])
                except Exception:  # noqa: BLE001
                    continue
                if ss < p["end"] and p["start"] < se:
                    return t, i
        return None

    f_head = _font(_FONT_BOLD, 26)
    f_day = _font(_FONT_MONO, 20)
    f_clock = _font(_FONT_MONO, 17)
    f_chan = _font(_FONT_BOLD, 22)
    f_chan_no = _font(_FONT_BOLD, 18)
    f_prog = _font(_FONT_BOLD, 20)
    f_time = _font(_FONT_MONO, 15)
    f_body = _font(_FONT_MONO, 18)
    f_key = _font(_FONT_MONO, 16)

    # ---- header: what this is, and when it is
    d.rectangle([0, 0, WIDTH, _TITLE_H], fill=_TITLE_BG)
    d.rectangle([0, _TITLE_H - 2, WIDTH, _TITLE_H], fill=_LINE)
    # Not the station's name: the guide spans every channel on the box.
    d.text((_PAD + 12, _TITLE_H / 2), "Television Guide", font=f_head, fill=_TEXT, anchor="lm")
    d.text((WIDTH - _PAD - 12, _TITLE_H / 2), now.strftime("%a %d %b  %H:%M"),
           font=f_day, fill=_TEXT, anchor="rm")

    # ---- the clock axis, with the day where the channel names are
    d.rectangle([0, axis_y, WIDTH, grid_y], fill=_AXIS_BG)
    day_label = ("Today" if win_start.date() == now.date() else
                 "Tomorrow" if win_start.date() == (now + timedelta(days=1)).date() else
                 "Yesterday" if win_start.date() == (now - timedelta(days=1)).date() else
                 win_start.strftime("%a %d %b"))
    d.text((_PAD + 12, axis_y + _AXIS_H / 2), day_label, font=f_clock, fill=_TEXT, anchor="lm")
    t = win_start
    while t < win_end:
        x = grid_x + (t - win_start).total_seconds() / 60 * px_per_min
        d.line([x, axis_y + 8, x, grid_y - 2], fill=_LINE, width=1)
        d.text((x + 7, axis_y + _AXIS_H / 2), t.strftime("%H:%M"),
               font=f_clock, fill=_TEXT_DIM, anchor="lm")
        t += timedelta(minutes=_TICK_MINUTES)

    # ---- channel rows
    focus_row = max(0, min(focus_row, len(rows) - 1)) if rows else 0
    focused: Optional[Dict[str, Any]] = None
    focus_count = 0
    focus_prev: Optional[datetime] = None
    focus_next: Optional[datetime] = None
    grid_r = WIDTH - _PAD
    for i, ch in enumerate(rows):
        y0 = top + i * row_h
        y1 = y0 + row_h - _GAP
        live = on_air is not None and ch["number"] == on_air
        mine = i == focus_row
        d.rounded_rectangle([_PAD, y0, _CHAN_W - _GAP - 2, y1], radius=_RADIUS,
                            fill=_BLOCK_SEL if mine else _CHAN_BG)
        if live:
            d.rounded_rectangle([_PAD, y0, _PAD + 5, y1], radius=2, fill=_NOW)
        cy = (y0 + y1) / 2
        d.text((_PAD + 16, cy), f"{ch['number']:02d}", font=f_chan_no,
               fill=_TEXT if mine else (_NOW if live else _ACCENT), anchor="lm")
        d.text((_PAD + 52, cy), _fit(d, ch["name"], f_chan, _CHAN_W - _PAD - 66),
               font=f_chan, fill=_TEXT, anchor="lm")

        # Fetched with a wide pad and then narrowed to the window. The pad is
        # what lets left/right step onto a programme that is not on screen yet.
        # Snapped to WHOLE DAYS, so the padded range does not shift with the
        # window: "the programme before this one" must not change identity
        # between renders, or OK plays a neighbour of what was highlighted.
        pad_from = datetime.combine((win_start - timedelta(hours=_NEIGHBOUR_PAD_H)).date(),
                                    datetime.min.time())
        pad_to = datetime.combine((win_end + timedelta(hours=_NEIGHBOUR_PAD_H)).date(),
                                  datetime.min.time()) + timedelta(days=1)
        around = _on_number(ch["number"], pad_from, pad_to)
        shown = [p for p in around if p["end"] > win_start and p["start"] < win_end]
        if not shown:
            # Say so, rather than leaving a blank strip that reads as a fault.
            d.rounded_rectangle([grid_x, y0, grid_r, y1], radius=_RADIUS, fill=_BLOCK_QUIET)
            d.text((grid_x + 14, cy), "No schedule", font=f_prog, fill=_TEXT_DIM, anchor="lm")
        sel_start: Optional[datetime] = None
        if i == focus_row and around:
            focus_count = len(shown)
            # Chosen from the PADDED list, so the cursor can sit just outside
            # the window and the render scrolls to it; the fallbacks search
            # only what is VISIBLE, so the panel never describes a programme
            # from another evening than the one on the grid.
            pick = next((p for p in around if p["start"] == focus_at), None) \
                or next((p for p in around if focus_at and p["start"] <= focus_at < p["end"]), None) \
                or next((p for p in shown if p["start"] <= now < p["end"]), None) \
                or (shown[0] if shown else around[0])
            sel_start = pick["start"]
            # Settled HERE, not while drawing: what is selected must not depend
            # on whether its block is wide enough to draw.
            focused = pick
            k = around.index(pick)
            focus_prev = around[k - 1]["start"] if k > 0 else None
            focus_next = around[k + 1]["start"] if k + 1 < len(around) else None
        for p in shown:
            x0 = grid_x + max(0.0, (p["start"] - win_start).total_seconds() / 60) * px_per_min
            x1 = grid_x + min(float(_WINDOW_MINUTES),
                              (p["end"] - win_start).total_seconds() / 60) * px_per_min
            x1 = min(x1, grid_r + _GAP)
            if x1 - x0 < _GAP + 1:      # nothing left once the gap is taken off
                continue
            airing = p["start"] <= now < p["end"]
            quiet = p["type"] in ("closedown", "testcard")
            sel = (i == focus_row and sel_start is not None and p["start"] == sel_start)
            fill = _BLOCK_SEL if sel else \
                (_BLOCK_NOW if airing else (_BLOCK_QUIET if quiet else _BLOCK))
            rad = min(_RADIUS, max(1, int((x1 - _GAP - x0) / 2)))
            d.rounded_rectangle([x0, y0, x1 - _GAP, y1], radius=rad, fill=fill)
            if sel:
                # Findable at a glance from the sofa: bright fill AND a light rim.
                d.rounded_rectangle([x0, y0, x1 - _GAP, y1], radius=rad,
                                    outline=(214, 234, 255), width=2)
            elif airing and x1 - _GAP - x0 >= 8:     # no room for the bar on a sliver
                d.rounded_rectangle([x0 + 3, y1 - 4, x1 - _GAP - 3, y1 - 1], radius=1, fill=_NOW)
            # Tape-mode markers inside the block's right edge: a red dot for
            # "set to record", a pale cassette for "this is on a tape". Drawn
            # before the title so the title's room is reduced by them.
            marker_w = 0
            if not quiet and p["end"] > now and _reminder_on(p.get("channel", ch["number"]), p) \
                    and (x1 - _GAP) - x0 > 40:
                _bell(d, (x1 - _GAP) - 13, y0 + 14, _REMIND)
                marker_w = 18
            if tape_mode and not quiet:
                mk_r = 5
                mx = (x1 - _GAP) - 12 - marker_w
                my = y0 + 13
                if _timer_on(p.get("channel", ch["number"]), p) is not None:
                    d.ellipse([mx - mk_r, my - mk_r, mx + mk_r, my + mk_r], fill=_REC)
                    marker_w = 18
                elif _tape_on(p.get("channel", ch["number"]), p) is not None:
                    d.rectangle([mx - 7, my - 4, mx + 6, my + 4], fill=_TAPE)
                    d.rectangle([mx - 4, my - 2, mx - 1, my + 2], fill=_BG)
                    d.rectangle([mx + 1, my - 2, mx + 4, my + 2], fill=_BG)
                    marker_w = 20
            inner = (x1 - _GAP) - x0 - 16 - marker_w
            if inner < 22:
                continue
            label = _clean(p["title"]) or p["type"].title()
            two_line = row_h >= 70
            ty = cy - 11 if two_line else cy
            d.text((x0 + 10, ty), _fit(d, label, f_prog, inner), font=f_prog,
                   fill=_TEXT if not quiet else _TEXT_DIM, anchor="lm")
            if two_line:
                d.text((x0 + 10, cy + 14), p["start"].strftime("%H:%M"), font=f_time,
                       fill=(225, 238, 255) if sel else _TEXT_DIM, anchor="lm")

    # ---- the now line: a marker on the axis and a line down the rows
    if win_start <= now <= win_end:
        nx = grid_x + (now - win_start).total_seconds() / 60 * px_per_min
        d.line([nx, axis_y + _AXIS_H - 6, nx, top + row_h * len(rows) - _GAP], fill=_NOW, width=2)
        d.polygon([(nx - 7, axis_y + _AXIS_H - 12), (nx + 7, axis_y + _AXIS_H - 12),
                   (nx, axis_y + _AXIS_H - 3)], fill=_NOW)

    # ---- details panel: the programme under the cursor, text left, picture right
    d.rounded_rectangle([_PAD, details_y, WIDTH - _PAD, details_y + details_h],
                        radius=_RADIUS + 3, fill=_TITLE_BG, outline=_LINE, width=1)
    pic_h = details_h - 24
    pic_w = min(int(pic_h * 16 / 9), int(WIDTH * 0.40))
    pic_h = int(pic_w * 9 / 16)
    pic_x = WIDTH - _PAD - 12 - pic_w
    pic_y = details_y + (details_h - pic_h) // 2
    dx, dy = _PAD + 20, details_y + 18
    text_w = pic_x - 24 - dx
    here_no = rows[focus_row]["number"] if rows and focus_row < len(rows) else None
    here_name = rows[focus_row]["name"] if rows and focus_row < len(rows) else None
    # Whose programme it is, where the number is shared. The badge keeps the number.
    whose = (focused or {}).get("channel", here_no)
    if whose != here_no:
        here_name = _name_of(whose) or here_name
    if focused:
        name = _clean(focused["title"]) or focused["type"].title()
        ended = focused["end"] <= now
        airing = focused["start"] <= now < focused["end"]
        mins = int((focused["end"] - focused["start"]).total_seconds() // 60)
        _timer = _timer_on(whose, focused) if (tape_mode and here_no is not None) else None
        _tape_hit = _tape_on(whose, focused) if (tape_mode and here_no is not None) else None
        # Channel badge, then the channel's name, as the reference puts it.
        badge = f"{here_no:02d}" if here_no is not None else "--"
        bw = d.textlength(badge, font=f_chan_no) + 20
        d.rounded_rectangle([dx, dy, dx + bw, dy + 30], radius=6, fill=_BLOCK_SEL)
        d.text((dx + bw / 2, dy + 15), badge, font=f_chan_no, fill=_TEXT, anchor="mm")
        d.text((dx + bw + 12, dy + 15), _fit(d, here_name or "", f_chan, text_w - bw - 140),
               font=f_chan, fill=_TEXT, anchor="lm")
        state, colour = ("ON NOW", _NOW) if airing else \
                        (("ENDED", _TEXT_DIM) if ended else ("LATER", _ACCENT))
        d.text((dx + text_w, dy + 15), state, font=_font(_FONT_BOLD, 17), fill=colour, anchor="rm")
        # Genre and the like, where the library knows them.
        info = _syn_info.get(focused.get("media") or "") or {}
        tags = _viewer_tags(info)[:4]
        meta = [f"{mins} min"] + [t.title() for t in tags]
        if tape_mode and here_no is not None and focused["end"] > now:
            try:
                import vcr
                meta.append(f"PLUS+ {vcr.plus_code(whose, focused['start'], mins)}")
            except Exception:  # noqa: BLE001
                pass
        d.text((dx, dy + 46), _fit(d, "  |  ".join(meta), f_time, text_w), font=f_time,
               fill=_TEXT_DIM, anchor="lm")
        # "21:00 - 22:59 | Title", the line the reference leads with.
        when = f"{focused['start']:%H:%M} – {focused['end']:%H:%M}"
        if focused["start"].date() != now.date():
            when = f"{focused['start']:%a} {when}"
        f_big = _font(_FONT_BOLD, 28)
        ww = d.textlength(when + "  |  ", font=f_big)
        d.text((dx, dy + 80), when + "  |  ", font=f_big, fill=_ACCENT, anchor="lm")
        d.text((dx + ww, dy + 80), _fit(d, name, f_big, text_w - ww), font=f_big,
               fill=_TEXT, anchor="lm")
        # Synopsis, where enrichment found one.
        plot = _plot_for(focused.get("media") or "")
        hy = details_y + details_h - 40
        body_top = dy + 106
        room = int((hy - 8 - body_top) // 23)
        if plot and room >= 1:
            for k, line in enumerate(_wrap(d, plot, f_body, text_w, max(1, min(room, 5)))):
                d.text((dx, body_top + k * 23), line, font=f_body, fill=_TEXT_DIM, anchor="la")
        # Whether OK will do anything with THIS programme, and if not, why —
        # mirrors the checks in DirectPlayout.epg_select exactly.
        catchup_on = True
        try:
            import guide_config
            catchup_on = guide_config.catchup_enabled()
        except Exception:  # noqa: BLE001
            pass
        has_file = bool(focused.get("media"))
        if airing:
            on_this = here_no is None or here_no == on_air
            label = "PRESS OK TO WATCH" if on_this else "PRESS OK TO SWITCH OVER"
            tone = _NOW
        elif not ended:
            if _reminder_on(whose, focused):
                label, tone = "REMINDER SET  ·  OK TO CANCEL", _REMIND
            else:
                label, tone = "PRESS OK FOR A REMINDER", _ACCENT
        elif tape_mode:
            if _tape_hit:
                label = f"{_tape_hit[0].get('label') or 'TAPE'}  ·  PRESS OK TO PLAY"
                tone = _TAPE
            else:
                label, tone = "NOT RECORDED", None
        elif not has_file:
            label, tone = "NO RECORDING", None
        elif not catchup_on:
            label, tone = "CATCH-UP IS SWITCHED OFF", None
        else:
            label, tone = "CATCH-UP  ·  PRESS OK TO VIEW", _ACCENT
        f_hint = _font(_FONT_BOLD, 16)
        if tape_mode:
            if _timer:
                # The dot is DRAWN, not typed: a missing glyph renders as a box.
                d.ellipse([dx, hy + 8, dx + 10, hy + 18], fill=_REC)
                rec_text, rec_col = "     TIMER SET  ·  RECORD to cancel", _REC
            elif focused["end"] > now:
                rec_text, rec_col = "RECORD to tape this", _TEXT_DIM
            elif _tape_hit:
                t0 = _tape_hit[0]
                rec_text, rec_col = (f"Taped at {t0.get('speed') or 'SP'}"
                                     f"{'  ·  tape ran out' if t0.get('ran_out') else ''}",
                                     _TEXT_DIM)
            else:
                rec_text, rec_col = "No timer was set for this", _TEXT_DIM
            d.text((dx, hy + 13), rec_text, font=f_hint, fill=rec_col, anchor="lm")
        if tone:
            w = d.textlength(label, font=f_hint)
            x1 = dx + text_w
            d.rounded_rectangle([x1 - w - 24, hy, x1, hy + 28], radius=14, fill=tone)
            d.text((x1 - 12, hy + 14), label, font=f_hint, fill=(6, 14, 30), anchor="rm")
        else:
            d.text((dx + text_w, hy + 14), label, font=f_hint, fill=_TEXT_DIM, anchor="rm")
    else:
        # Name the channel rather than "Nothing selected", which reads as a fault.
        d.text((dx, dy + 20),
               f"{here_name} has nothing scheduled" if here_name else "Nothing to show",
               font=_font(_FONT_BOLD, 25), fill=_TEXT_DIM, anchor="la")
        if here_name:
            d.text((dx, dy + 56),
                   "Build it a schedule in the control room, or press Guide to go back.",
                   font=f_body, fill=_TEXT_DIM, anchor="la")
    # The picture: the programme's own thumbnail, else the channel's name.
    pic = _picture_for((focused or {}).get("media") or "", pic_w, pic_h)
    if pic is not None:
        mask = Image.new("L", (pic_w, pic_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, pic_w - 1, pic_h - 1], radius=_RADIUS, fill=255)
        img.paste(pic, (pic_x, pic_y), mask)
        shade = Image.new("RGBA", (pic_w, 44), (0, 0, 0, 0))
        sd = ImageDraw.Draw(shade)
        for k in range(44):
            sd.line([0, k, pic_w, k], fill=(0, 0, 0, int(170 * k / 44)))
        img.alpha_composite(shade, (pic_x, pic_y + pic_h - 44))
        if focused:
            d.text((pic_x + 12, pic_y + pic_h - 14),
                   _fit(d, _clean(focused["title"]) or "", f_prog, pic_w - 24),
                   font=f_prog, fill=_TEXT, anchor="ls")
    else:
        d.rounded_rectangle([pic_x, pic_y, pic_x + pic_w, pic_y + pic_h], radius=_RADIUS,
                            fill=_CHAN_BG)
        d.text((pic_x + pic_w / 2, pic_y + pic_h / 2), here_name or "",
               font=_font(_FONT_BOLD, 34), fill=_TEXT_DIM, anchor="mm")

    # ---- the key bar
    d.rectangle([0, foot_y, WIDTH, HEIGHT], fill=_TITLE_BG)
    d.rectangle([0, foot_y, WIDTH, foot_y + 1], fill=_LINE)
    # Arrows are DRAWN (see _key_arrows): these faces have no arrow glyphs,
    # and a missing glyph is an empty box on screen.
    keys = [((76, 175, 80), "OK", "Watch"), ((30, 136, 229), "<>", "Programmes"),
            ((30, 136, 229), "^v", "Channels"), ((255, 193, 7), "INFO", "Details"),
            ((229, 57, 53), "GUIDE", "Close")]
    if pages > 1:
        keys.append(((150, 172, 204), f"{page + 1}/{pages}", "Page"))
    slot_w = (WIDTH - 2 * _PAD) / len(keys)
    fy = foot_y + _FOOT_H / 2
    for k, (col, key, what) in enumerate(keys):
        kx = _PAD + slot_w * k + slot_w / 2
        arrows = key in ("<>", "^v")
        kw = 46 if arrows else d.textlength(key, font=f_key) + 16
        tw = d.textlength(what, font=f_key)
        x0 = kx - (kw + 8 + tw) / 2
        d.rounded_rectangle([x0, fy - 11, x0 + kw, fy + 11], radius=6, fill=col)
        if arrows:
            _key_arrows(d, x0 + kw / 2, fy, key == "<>", (6, 14, 30))
        else:
            d.text((x0 + kw / 2, fy), key, font=f_key, fill=(6, 14, 30), anchor="mm")
        d.text((x0 + kw + 8, fy), what, font=f_key, fill=_TEXT_DIM, anchor="lm")

    if confirm and focused:
        _confirm_box(img, d, confirm, focused, here_name or "")

    # What the cursor is on, as the caller needs it. Built ONCE and shared by
    # both returns below: the two used to carry their own copy of this dict,
    # and every field added to the guide since has had to be added twice.
    focused_payload = None
    if focused:
        _ch_no = whose if rows else None
        focused_payload = {
            "title": focused["title"], "media": focused.get("media"),
            "start": focused["start"].isoformat(),
            "end": focused["end"].isoformat(),
            "ended": focused["end"] <= now,
            "airing": focused["start"] <= now < focused["end"],
            # Which CHANNEL the cursor is on, so Select can tune to it when
            # the programme is already on air.
            "channel": _ch_no,
            # The recorder's view of it, resolved here where the timers and
            # tapes are already in hand — so OK and RECORD act on exactly what
            # the panel said they would, rather than reading the library again
            # a moment later and possibly disagreeing with the screen.
            "tape_mode": tape_mode,
            # Whether OK on it would CANCEL a reminder rather than set one.
            "reminder": _reminder_on(_ch_no, focused),
            "timer_id": (_timer or {}).get("id") if tape_mode else None,
            "tape_id": _tape_hit[0].get("id") if (tape_mode and _tape_hit) else None,
            "tape_label": _tape_hit[0].get("label") if (tape_mode and _tape_hit) else None,
            "tape_segment": _tape_hit[1] if (tape_mode and _tape_hit) else None,
        }

    if out_path is None:
        # Straight back to the caller as pixels — for the OSD overlay path,
        # which never wants a file at all. See DirectPlayout._epg_overlay.
        return {"pages": pages, "page": page, "per_page": per_page, "rows": len(rows),
                "scroll_minutes": scroll_minutes, "image": img,
                "focus_row": focus_row, "focus_count": focus_count,
                "focus_prev": focus_prev.isoformat() if focus_prev else None,
                "focus_next": focus_next.isoformat() if focus_next else None,
                "focus_at": (focused["start"] if focused else focus_at).isoformat()
                            if (focused or focus_at) else None,
                "window_start": win_start.isoformat(), "window_end": win_end.isoformat(),
                "focused": focused_payload}
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # BMP, not PNG. Nothing keeps this frame — mpv reads it back
        # immediately and it is rewritten on the next keypress — so every
        # millisecond spent compressing it is latency between pressing an arrow
        # and the screen changing. Measured on this Pi at 1280x720: PNG 44ms,
        # BMP 5.6ms, which was half the render. The 2.7MB it costs instead
        # lands on tmpfs (see DirectPlayout.show_epg), so it never touches the
        # disk. mpv reads BMP through the same libavformat as everything else;
        # verified before relying on it.
        # Write-then-rename. mpv is reading this exact path while the next
        # keypress rewrites it, and an uncompressed 1280x720 frame is 2.7MB —
        # far too big to land in one go. Saving in place therefore hands mpv a
        # half-written file now and then, which it cannot decode: the screen
        # goes black and the watchdog picks up the pieces. A rename is atomic,
        # so mpv gets the old frame or the new one and never a torn one.
        tmp = out_path.with_name(out_path.name + ".part")
        img.save(tmp, format="BMP")
        os.replace(tmp, out_path)
    except Exception:  # noqa: BLE001
        logger.exception("EPG: could not save %s", out_path)
        return None
    return {"pages": pages, "page": page, "per_page": per_page, "rows": len(rows),
            "scroll_minutes": scroll_minutes,
            "focus_row": focus_row, "focus_count": focus_count,
            # Where "left" and "right" go from here, so the caller steps by
            # PROGRAMME without needing its own copy of the row.
            "focus_prev": focus_prev.isoformat() if focus_prev else None,
            "focus_next": focus_next.isoformat() if focus_next else None,
            # Falls back to what was ASKED for when the row has nothing to
            # focus, so moving through a channel with no schedule and back
            # again returns to the programme you were on rather than losing it.
            "focus_at": (focused["start"] if focused else focus_at).isoformat()
                        if (focused or focus_at) else None,
            "window_start": win_start.isoformat(), "window_end": win_end.isoformat(),
            "focused": focused_payload}


# ------------------------------------------------------------ INFO on the guide
# Scheduling tags that mean nothing to a viewer — they say WHEN something may
# air, not what it is.
_HIDDEN_TAGS = {"morning", "daytime", "afternoon", "evening", "late_night", "overnight",
                "primetime", "after_21", "restricted", "watershed", "filler", "short",
                "programme", "programmes", "film", "films"}


def _viewer_tags(details: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for t in list(details.get("genres") or []) + list(details.get("tags") or []):
        t = str(t or "").strip()
        k = t.lower()
        if not t or k in _HIDDEN_TAGS or any(ch.isdigit() for ch in t):
            continue
        label = t.replace("_", " ").title()
        if label not in out:
            out.append(label)
    return out[:5]


def render_programme_card(base, focused: Dict[str, Any], details: Dict[str, Any],
                          entry: Optional[Dict[str, Any]], channel_name: str = "",
                          now: Optional[datetime] = None):
    """INFO pressed on the guide: the programme under the cursor, in full.

    The guide's own strip has room for three lines of synopsis under the grid;
    this is the "tell me about it" that a viewer presses INFO for — when and
    where, which episode, what kind of programme, and as much of the synopsis
    as there is. Drawn over the guide (dimmed behind it) rather than instead of
    it, so INFO again drops straight back to where the cursor was. Asked for
    2026-11-16.

    `entry` is synopsis.py's answer: a dict with "text" (maybe empty), or None
    while it is still being looked up. Returns the composed WIDTH x HEIGHT
    RGBA frame, or None if it cannot draw."""
    _use_guide_font()
    try:
        now = now or datetime.now()
        if base is not None:
            img = base.convert("RGBA") if base.mode != "RGBA" else base.copy()
            if img.size != (WIDTH, HEIGHT):
                img = img.resize((WIDTH, HEIGHT))
        else:
            img = Image.new("RGBA", (WIDTH, HEIGHT), (*_BG, 255))
        img.alpha_composite(Image.new("RGBA", img.size, (0, 0, 0, 160)))
        d = ImageDraw.Draw(img)

        start = datetime.fromisoformat(focused["start"]) if focused.get("start") else None
        end = datetime.fromisoformat(focused["end"]) if focused.get("end") else None
        airing = bool(start and end and start <= now < end)
        ended = bool(end and end <= now)
        state, colour = ("ON NOW", _NOW) if airing else \
                        (("ENDED", _TEXT_DIM) if ended else ("LATER", _ACCENT))

        # Everything is measured first so the card can be sized to what it has
        # to say — a two-line synopsis in a panel built for twelve reads as a
        # graphic that failed to finish drawing.
        x0, x1 = 140, WIDTH - 140
        x, right = x0 + 38, x1 - 34
        inner = right - x
        f_eyebrow = _font(_FONT_BOLD, 18)
        f_title = _font(_FONT_BOLD, 40)
        f_sub = _font(_FONT_BOLD, 23)
        f_tags = _font(_FONT_BOLD, 18)
        f_body = _font(_FONT_BOLD, 21)
        f_hint = _font(_FONT_BOLD, 16)
        line_h = 29

        bits = [channel_name.upper()] if channel_name else []
        if start and end:
            mins = int((end - start).total_seconds() // 60)
            bits += [start.strftime("%a %d %b").upper(),
                     f"{start:%H:%M}–{end:%H:%M}", f"{mins} MIN"]
        series = details.get("series") or ""
        ep_name = (entry or {}).get("episode_title") or details.get("episode_title") or ""
        name = series if (series and (details.get("episode") or ep_name)) \
            else (details.get("title") or focused.get("title") or "Not listed")
        sub = []
        if details.get("season") and details.get("episode"):
            sub.append(f"Series {details['season']}, Episode {details['episode']}")
        if ep_name:
            sub.append(f"\u201c{ep_name}\u201d")
        if details.get("year"):
            sub.append(str(details["year"]))
        tags = _viewer_tags(details)

        head_h = 34 + 54 + (34 if sub else 0) + (30 if tags else 0) + 24
        max_body = (HEIGHT - 2 * 48) - 26 - head_h - 56
        room = max(2, int(max_body // line_h))

        text = (entry or {}).get("text") or ""
        plot = details.get("plot") or ""
        if len(plot) > len(text):
            text = plot
        lines: List[str] = []
        extra: List[str] = []
        if text:
            lines = _wrap(d, text, f_body, inner, room)
            series_text = (entry or {}).get("series_text") or ""
            if series_text and room - len(lines) >= 3:
                extra = _wrap(d, "About the series: " + series_text, f_body, inner,
                              room - len(lines) - 1)
        body_lines = len(lines) + ((len(extra) + 1) if extra else 0) or 1
        panel_h = 26 + head_h + body_lines * line_h + 12 + 44
        panel_h = max(300, min(panel_h, HEIGHT - 2 * 48))
        y0 = (HEIGHT - panel_h) // 2
        y1 = y0 + panel_h

        d.rounded_rectangle([x0, y0, x1, y1], radius=14, fill=(*_TITLE_BG, 250),
                            outline=(62, 62, 74), width=1)
        d.rounded_rectangle([x0, y0, x0 + 8, y1], radius=4, fill=colour)
        y = y0 + 26
        d.text((x, y), "  ·  ".join(bits), font=f_eyebrow, fill=colour, anchor="la")
        d.text((right, y), state, font=f_eyebrow, fill=colour, anchor="ra")
        y += 34
        d.text((x, y), _fit(d, name, f_title, inner), font=f_title, fill=_TEXT, anchor="la")
        y += 54
        if sub:
            d.text((x, y), _fit(d, "  ·  ".join(sub), f_sub, inner), font=f_sub,
                   fill=_TEXT, anchor="la")
            y += 34
        if tags:
            d.text((x, y), "  ·  ".join(tags), font=f_tags, fill=_ACCENT, anchor="la")
            y += 30
        y += 6
        d.line([x, y, right, y], fill=(62, 62, 74), width=2)
        y += 18

        if lines:
            for k, line in enumerate(lines):
                d.text((x, y + k * line_h), line, font=f_body, fill=_TEXT, anchor="la")
            for k, line in enumerate(extra):
                d.text((x, y + (len(lines) + 1 + k) * line_h), line, font=f_body,
                       fill=_TEXT_DIM, anchor="la")
        elif entry is None:
            d.text((x, y), "Looking up a synopsis\u2026", font=f_body, fill=_TEXT_DIM,
                   anchor="la")
        elif entry.get("error"):
            d.text((x, y), "Couldn't reach the programme listings service just now.",
                   font=f_body, fill=_TEXT_DIM, anchor="la")
        else:
            d.text((x, y), "No synopsis found for this one.", font=f_body,
                   fill=_TEXT_DIM, anchor="la")

        foot_y = y1 - 44
        src = (entry or {}).get("source") if (entry or {}).get("text") and \
            len((entry or {}).get("text") or "") >= len(plot) else ""
        if src:
            d.text((x, foot_y + 14), f"Synopsis: {src}", font=f_hint, fill=_TEXT_DIM,
                   anchor="lm")
        d.text((right, foot_y + 14), "PRESS INFO TO CLOSE", font=f_hint, fill=_TEXT_DIM,
               anchor="rm")
        return img
    except Exception:  # noqa: BLE001 — a card is never worth the guide
        logger.exception("Programme card render failed")
        return None


def render_reminder_popup(mode: str, title: str, channel_name: str, number: Optional[int],
                          start: datetime, end: Optional[datetime], media: str,
                          sw: int, sh: int, buttons: Optional[List[Tuple[str, str]]] = None):
    """The reminder pop-up, a full-screen RGBA overlay with a panel low down.

    mode "soon": a minute's warning. mode "start": it is starting now, with
    `buttons` such as [("OK", "Switch"), ("<", "Cancel")] when there is a
    choice to make. Drawn at 1280x720 and scaled, like the rest of the OSD."""
    _use_guide_font()
    img = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    w, h = 820, 176
    x0, y0 = (WIDTH - w) // 2, HEIGHT - h - 54
    shadow = Image.new("RGBA", (w + 24, h + 24), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle([0, 0, w + 23, h + 23], radius=20,
                                             fill=(0, 0, 0, 110))
    img.alpha_composite(shadow, (x0 - 12, y0 - 6))
    d.rounded_rectangle([x0, y0, x0 + w, y0 + h], radius=14, fill=(*_TITLE_BG, 245),
                        outline=_REMIND, width=3)
    pw, ph = 224, 126
    px, py = x0 + 24, y0 + (h - ph) // 2
    pic = _picture_for(media, pw, ph) if media else None
    if pic is not None:
        mask = Image.new("L", (pw, ph), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, pw - 1, ph - 1], radius=_RADIUS, fill=255)
        img.paste(pic, (px, py), mask)
    else:
        d.rounded_rectangle([px, py, px + pw, py + ph], radius=_RADIUS, fill=_CHAN_BG)
        if number is not None:
            d.text((px + pw / 2, py + ph / 2), f"{number:02d}", font=_font(_FONT_BOLD, 44),
                   fill=_TEXT_DIM, anchor="mm")
    tx = px + pw + 24
    tw = x0 + w - 24 - tx
    _bell(d, tx + 9, y0 + 34, _REMIND)
    if mode == "soon":
        mins = max(1, round((start - datetime.now()).total_seconds() / 60))
        head = f"Starting in {mins} minute{'s' if mins != 1 else ''}"
    else:
        head = "Starting now"
    if channel_name:
        head += f" on {channel_name}"
    f_h = _font(_FONT_BOLD, 20)
    d.text((tx + 28, y0 + 34), _fit(d, head, f_h, tw - 28), font=f_h, fill=_REMIND, anchor="lm")
    f_t = _font(_FONT_BOLD, 30)
    d.text((tx, y0 + 74), _fit(d, _clean(title) or title or "", f_t, tw), font=f_t,
           fill=_TEXT, anchor="lm")
    when = f"{start:%H:%M}" + (f" – {end:%H:%M}" if end else "")
    if number is not None:
        when = f"{number:02d}  ·  {when}"
    f_w = _font(_FONT_MONO, 18)
    d.text((tx, y0 + 106), when, font=f_w, fill=_ACCENT, anchor="lm")
    by = y0 + h - 30
    f_k = _font(_FONT_BOLD, 17)
    bx = tx
    for key, what in (buttons or []):
        col = (76, 175, 80) if key == "OK" else (150, 172, 204)
        kw = 46
        d.rounded_rectangle([bx, by - 14, bx + kw, by + 14], radius=7, fill=col)
        if key == "<":
            d.polygon([(bx + kw / 2 + 5, by - 7), (bx + kw / 2 + 5, by + 7),
                       (bx + kw / 2 - 7, by)], fill=(6, 14, 30))
        else:
            d.text((bx + kw / 2, by), key, font=f_k, fill=(6, 14, 30), anchor="mm")
        d.text((bx + kw + 10, by), what, font=f_k, fill=_TEXT, anchor="lm")
        bx += kw + 10 + d.textlength(what, font=f_k) + 40
    if (sw, sh) != (WIDTH, HEIGHT):
        img = img.resize((sw, sh), Image.BILINEAR)
    return img
