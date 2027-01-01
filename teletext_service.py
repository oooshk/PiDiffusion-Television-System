"""The pages of a channel's teletext service, made from its sections
(teletext_sections.py) in the design it wears (teletext_looks.py).

Everything asks `resolve`: the television, the viewer in the control panel, the
overnight loop. Pages somebody wrote by hand (teletext.load_static_page) stand
beside the made ones.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Any, Dict, List, Optional

import teletext
import teletext_looks as looks
import teletext_sections as sections

logger = logging.getLogger(__name__)
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_FILM = {"film", "films", "movie", "movies"}
_SHOWN = _FILM | {"program", "programs", "programme", "programmes"}


def _t(text: str, colour: str = "white", bg: Optional[str] = None, **more: Any) -> Dict[str, Any]:
    return {"text": text, "color": colour, "bg": bg, **more}


def _row(*spans: Dict[str, Any], big: bool = False) -> Dict[str, Any]:
    """`big`: twice the size, so half as many letters fit."""
    return {"spans": list(spans), "double_height": big, "double_width": big}


HALF = looks.COLS // 2 - 2                # the letters across in big ones


def big(text: str, most: int, colour: str = "white") -> List[Any]:
    """`text` twice the size over as many as `most` lines; if it is too long for
    that, only twice the height."""
    lines = teletext.wrap_text(text, HALF)
    if len(lines) <= most:
        return [r for line in lines for r in (_row(_t(f" {line}", colour), big=True), "")]
    lines = teletext.wrap_text(text, looks.COLS - 2)[:most]
    return [r for line in lines for r in ({"spans": [_t(f" {line}", colour)], "double_height": True}, "")]


def _parts(rows: List[Any], room: int, head: Optional[List[Any]] = None) -> List[List[Any]]:
    """`rows` in as many pages as they need, never leaving a day's name or a
    big line's lower half on its own."""
    head, out, i = head or [], [], 0
    room = max(1, room - len(head))
    while i < len(rows):
        while i < len(rows) and rows[i] == "":
            i += 1
        end = min(len(rows), i + room)
        while end < len(rows) and end > i + 1 and isinstance(rows[end - 1], dict) and (
                rows[end - 1].get("double_height") or rows[end - 1].get("keep")):
            end -= 1
        if end > i:
            out.append(head + rows[i:end])
        i = end
    return out or [list(head)]


def _name(slot: Optional[Dict[str, Any]]) -> str:
    return str((slot or {}).get("title") or (slot or {}).get("type") or "").strip()


def _time(slot: Dict[str, Any]) -> str:
    import listing_times
    if slot.get("away"):            # another station's turn: when it comes on, not the goodnight before
        at = slot["away"]["at"] % 1440
        return f"{at // 60:02d}:{at % 60:02d}"
    return listing_times.round_hhmm(slot.get("time", ""), listing_times.rounding_step())


def _seen(slots: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [s for s in slots or [] if not s.get("epg_hidden") and _name(s)]


def _clock() -> dt.datetime:
    return dt.datetime.now()


def _today() -> dt.date:
    """The day whose programmes these are: until five in the morning, the night before's."""
    return (_clock() - dt.timedelta(hours=5)).date()


def _minutes(hhmm: Any) -> int:
    """From five in the morning, so that a quarter past midnight comes after a quarter to."""
    try:
        h, m = str(hhmm).split(":")[:2]
        return (int(h) * 60 + int(m) - 300) % 1440
    except ValueError:
        return 0


def _day(scheduler: Any, day: dt.date) -> List[Dict[str, Any]]:
    return _seen(scheduler.get_day_schedule(DAYS[day.weekday()], day))


def _begun(slots: List[Dict[str, Any]]) -> int:
    """How many of today's have begun."""
    now = _minutes(f"{_clock():%H:%M}")
    return sum(1 for x in slots if _minutes(x.get("time")) <= now)


# --- each kind of section: its pages, without the heading -------------------

def _now_next(s: Dict[str, Any], c: "_Ask") -> List[List[Any]]:
    now, coming = c.on_air()
    lk = looks.LOOKS[c.look]
    rows: List[Any] = [_row(_t(" NOW  ", looks.on(lk["label_ink"]), lk["label_ink"])),
                       "", *big(_name(now) or "Nothing is on at the moment", 2)]
    if now and now.get("time"):
        rows.append(_row(_t(f" Began at {_time(now)}", lk["time"])))
    rows += ["", _row(_t(" NEXT ", looks.on(lk["label_ink"]), lk["label_ink"])), ""]
    for p in coming[:6]:
        rows.append(_row(_t(f" {_time(p)}  ", lk["time"]), _t(_name(p)[:looks.COLS - 9])))
    return [rows]


def _listings(s: Dict[str, Any], c: "_Ask") -> List[List[Any]]:
    if c.scheduler is None:
        return []
    day = _today()
    slots = _day(c.scheduler, day)
    lk = looks.LOOKS[c.look]
    begun = _begun(slots)
    if begun == len(slots) and _clock().hour < 5:           # closed down: what the morning brings
        day += dt.timedelta(days=1)
        slots, begun = _day(c.scheduler, day), 0
    on = slots[begun - 1] if begun else None
    rows = [_row(_t(f" {_time(x)} ", *((looks.on(lk["time"]), lk["time"]) if x is on else (lk["time"],))),
                 _t(f" {_name(x)}"[:looks.COLS - 8], "yellow" if x is on and lk["time"] != "yellow" else "white")) for x in slots]
    head = [_row(_t(f" {day:%A %d %B}".replace(" 0", " "), lk["time"])), ""]
    return _parts(rows or [" Nothing is listed for today."], looks.room(c.look), head)


def _highlights(s: Dict[str, Any], c: "_Ask") -> List[List[Any]]:
    if c.scheduler is None:
        return []
    lk = looks.LOOKS[c.look]
    today, rows = _today(), []
    words = [w.lower() for w in s["words"]]
    for ahead in range(7):
        day = today + dt.timedelta(days=ahead)
        found = []
        slots = _day(c.scheduler, day)
        for x in slots if ahead else slots[_begun(slots):]:
            at, kind = str(x.get("time", "")), str(x.get("type", "")).lower()
            if kind not in _SHOWN:
                continue
            if (kind in _FILM if s["what"] == "films" else at >= "18:00" if s["what"] == "evenings" else any(w in _name(x).lower() for w in words)):
                found.append(x)
        if found:
            rows += [""] if rows else []
            rows.append({**_row(_t(f" {'Today' if not ahead else 'Tomorrow' if ahead == 1 else DAYS[day.weekday()].title()}", lk["label_ink"])), "keep": True})
            rows += [_row(_t(f"  {_time(x)}  ", lk["time"]), _t(_name(x)[:looks.COLS - 10])) for x in found]
    return _parts(rows or ["", " Nothing to pick out this week."], looks.room(c.look))


def _daily(s: Dict[str, Any], c: "_Ask") -> List[List[Any]]:
    if not s["items"]:
        return [["", " Nothing has been written here yet."]]
    lk = looks.LOOKS[c.look]
    text, answer = s["items"][dt.date.today().toordinal() % len(s["items"])]
    rows: List[Any] = [_row(_t(f" {dt.date.today():%A %d %B}".replace(" 0", " "), lk["time"])), ""]
    rows += big(text, 5)
    if answer:
        for line in teletext.wrap_text(answer, HALF)[:2]:
            rows += [_row(_t(" "), _t(line, lk["time"], conceal=True), big=True), ""]
        rows += ["", _row(_t(" Press REVEAL for the answer", lk["label_ink"]))]
    return [rows]


def _weather(s: Dict[str, Any], c: "_Ask") -> List[List[Any]]:
    import teletext_feeds
    out = [teletext_feeds.weather_rows(looks.LOOKS[c.look], s["map"])]
    return out + [teletext_feeds.weather_map()] if s["map"] else out


def _about(s: Dict[str, Any], c: "_Ask") -> List[List[Any]]:
    import station_identity
    import teletext_config
    lk = looks.LOOKS[c.look]
    rows: List[Any] = big(station_identity.name(), 1)
    try:
        import channel_share
        import channels
        rows.append(_row(_t(" Channel  ", lk["time"]), _t(str(channel_share.host(channels.editing_number())))))
    except Exception:  # noqa: BLE001
        pass
    slots = _seen(c.scheduler.get_day_schedule(c.scheduler.get_day_name())) if c.scheduler else []
    if slots:
        rows.append(_row(_t(" Today    ", lk["time"]), _t(f"from {_time(slots[0])}; the last programme is at {_time(slots[-1])}")))
    rows += [""] + [f" {line}" if line else "" for line in s["text"]] + ([""] if s["text"] else [])
    rows.append(_row(_t(" Using this service", lk["label_ink"])))
    rows += [" Type a page's three numbers, or press a coloured button.",
             " Pages in several parts turn over by themselves.",
             " Text again takes you back to the programme."]
    subtitles = teletext_config.subtitles_page(c.cfg)
    if subtitles:
        rows.append(f" Page {subtitles} turns the subtitles on and off.")
    return _parts(rows, looks.room(c.look))


_MADE = {"now_next": _now_next, "listings": _listings, "highlights": _highlights, "daily": _daily, "weather": _weather, "about": _about}


class _Ask:
    """One request for a page, and what is needed to answer it."""

    def __init__(self, scheduler: Any, live: Optional[tuple]):
        import teletext_config
        self.cfg = teletext_config.load_teletext_config()
        self.look = looks.of(self.cfg)
        self.scheduler, self._live = scheduler, live

    def on_air(self) -> tuple:
        """(what is on, what follows): from playout where it was given, else from the schedule."""
        if self._live is not None:
            return self._live
        if self.scheduler is None:
            return None, []
        try:
            slots = _day(self.scheduler, _today())
            begun = _begun(slots)
            coming = slots[begun:]
            if len(coming) < 6:
                coming = coming + _day(self.scheduler, _today() + dt.timedelta(days=1))
            return (slots[begun - 1] if begun else None), coming[:6]
        except Exception:  # noqa: BLE001 — a page without it is still a page
            logger.debug("Teletext: could not tell what is on", exc_info=True)
            return None, []


def service_name(cfg: Dict[str, Any]) -> str:
    """What it is called: its own name, else the channel's with TEXT after it. A
    channel that has not been named yet has the software's own service, PDText."""
    import station_identity
    unnamed = station_identity.name() in ("", "PiDiffusion", "My TV Station", station_identity.DEFAULT_NAME)
    return str(cfg.get("header_text") or "").strip() or ("PDTEXT" if unnamed else f"{station_identity.short()} TEXT")


def own_contents(cfg: Dict[str, Any]) -> bool:
    """Whether page 100 is one somebody wrote, and not made from the sections.
    One written before there were looks goes on showing until a look is chosen."""
    said = cfg.get("own_contents")
    return (said if isinstance(said, bool) else not cfg.get("look")) and teletext.load_static_page(sections.CONTENTS) is not None


def resolve(page: int, subpage: int = 1, scheduler: Any = None, live: Optional[tuple] = None) -> Optional[Dict[str, Any]]:
    """{title, rows, total_subpages, fastext, fastext_labels} for a page, or
    None if this channel has no such page (or no teletext). `live` is what
    playout says is on and coming, where that is known."""
    c = _Ask(scheduler, live)
    if c.cfg.get("enabled", True) is False:
        return None
    s = sections.at(page, c.cfg)
    if s is None and page == sections.CONTENTS and not own_contents(c.cfg):
        return _contents(c)
    if s is None or s["kind"] == "page":
        return _written(page, subpage, c)
    if s["kind"] == "quiz":
        import teletext_quiz
        return teletext_quiz.page(page, s, c.look, service_name(c.cfg))
    title, extra = s["title"], None
    if s["kind"] == "feed":
        import teletext_feeds
        if page == s["page"]:
            parts = teletext_feeds.headlines(s, looks.LOOKS[c.look], looks.room(c.look))
        else:
            parts = teletext_feeds.story(s, page - s["page"], looks.LOOKS[c.look], looks.room(c.look))
        extra = teletext_feeds.story_links(s, page - s["page"])
    else:
        parts = _MADE[s["kind"]](s, c)
    if not parts:
        return None
    at = max(0, min(subpage - 1, len(parts) - 1))
    if s["kind"] == "weather" and at == 1:
        import teletext_feeds
        title = teletext_feeds.map_title((c.cfg.get("weather_map") or {}).get("title"))
    links, words = sections.links(page, c.cfg)
    if extra:
        links.update(extra[0])
        words.update(extra[1])
    more = f"   {at + 1} of {len(parts)}" if len(parts) > 1 else ""
    return {"title": title, "rows": looks.page(c.look, title, page, s["colour"], parts[at], service_name(c.cfg) + more),
            "total_subpages": len(parts), "fastext": links, "fastext_labels": words}


def _contents(c: _Ask) -> Dict[str, Any]:
    now, coming = c.on_air()
    listed = [s for s in sections.showing(c.cfg) if s["listed"]]
    then = f"{_time(coming[0])} {_name(coming[0])}" if coming else ""
    links, words = sections.links(sections.CONTENTS, c.cfg)
    return {"title": service_name(c.cfg), "total_subpages": 1, "fastext": links, "fastext_labels": words,
            "rows": looks.contents(c.look, service_name(c.cfg), str(c.cfg.get("strapline") or ""), listed, _name(now), then)}


def _written(number: int, subpage: int, c: _Ask) -> Optional[Dict[str, Any]]:
    """A page somebody wrote."""
    page = teletext.load_static_page(number)
    if not page:
        return None
    parts = page.get("subpages") or [{"rows": []}]
    at = max(0, min(subpage - 1, len(parts) - 1))
    title, rows = page.get("title", f"PAGE {number}"), parts[at].get("rows", [])
    return {"title": title, "total_subpages": len(parts), **dress(number, title, rows, page, c.cfg, at + 1, len(parts))}


def dress(number: int, title: str, rows: List[Any], page: Dict[str, Any], cfg: Dict[str, Any], part: int = 1, parts: int = 1) -> Dict[str, Any]:
    """A written page's rows in its template (or the service's own design), and its buttons."""
    fastext, words = dict(page.get("fastext") or {}), dict(page.get("fastext_labels") or {})
    name = page.get("template") or ""
    if name == teletext.OWN_LOOK:
        s = next((x for x in sections.showing(cfg) if x["kind"] == "page" and x["page"] == number), None)
        colour = page.get("colour") if page.get("colour") in sections.COLOURS else s["colour"] if s else "blue"
        more = f"   {part} of {parts}" if parts > 1 else ""
        rows = looks.page(looks.of(cfg), title, number, colour, rows, service_name(cfg) + more)
    elif name:
        t = teletext.load_template(name)
        if t:
            rows = teletext.apply_template(number, title, rows, t)
            fastext, words = fastext or dict(t.get("fastext") or {}), words or dict(t.get("fastext_labels") or {})
    if not fastext:
        fastext, usual = sections.links(number, cfg)
        words = {**usual, **words}
    return {"rows": rows, "fastext": fastext, "fastext_labels": words}
