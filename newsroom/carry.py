"""The news on the station's other channels: a programme of theirs, made by the news channel,
as ITN made ITV's. A fixed slot in a channel's week says when it is, how long, what that
channel calls it, and whose it is:

    {"days": [...], "time": "18:00", "duration_minutes": 15,
     "news": {"from": "pdnn", "title": "ITV National News and Weather", "weather": true}}

It is put together from the pieces of the newest half hour, which are made already: only
its opening and its last page are its own, and those are drawn once. So it costs the Pi
seconds. The schedule names a file that stands in for it, and which is played is settled as
it begins (live), as with the news channel's own (wheel.py)."""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import desk, looks, studio

logger = logging.getLogger(__name__)

MINUTES = (5, 10, 15, 20, 30)               # how long it can be
FOLDER = "carried"                          # under cache/news/
LAST = (5.0, 30.0)                          # the shortest and longest its last page is up
AHEAD = 45                                  # minutes before it is on that it is put together; again if there is newer news
_KEEP = 2 * 86400
_BEFORE = 4.0                               # seconds of the titles' music before the one big chord that the maker's name comes up on


def sources(number: Optional[int] = None) -> List[Dict[str, Any]]:
    """The news channels that another (`number`) could carry the news of: [{id, number, name}]."""
    import channels
    if number is not None and desk.on(number):
        return []                                           # a news channel's day is its own news
    return [{"id": c["id"], "number": c["number"], "name": c["name"], "sport": desk.look(c["number"]) == looks.SPORT}
            for c in channels.list_channels() if c["number"] != number and desk.on(c["number"])]


def clean(asked: Any) -> Dict[str, Any]:
    """What a slot says of the news in it, within bounds."""
    asked = asked if isinstance(asked, dict) else {}
    return {"from": str(asked.get("from") or "")[:60], "title": " ".join(str(asked.get("title") or "").split())[:48] or "News", "weather": bool(asked.get("weather", True))}


def length(what: Any) -> int:
    """The nearest length it can be to what was asked, in minutes."""
    try:
        return min(MINUTES, key=lambda m: abs(m - float(what)))
    except (TypeError, ValueError):
        return 15


def lasts(minutes: int) -> float:
    """Its seconds: the slot less room for what introduces the next programme."""
    return float(round(minutes * 54 - 15))


def _stand_in(number: int, minutes: int) -> Path:
    return (desk.HOME / FOLDER / f"ch{int(number)}" / f"news-{int(minutes)}.mkv").resolve()


def planned(path: Any) -> Optional[float]:
    """The seconds of the news a schedule's file stands in for; None if it is not one."""
    p = Path(str(path))
    if p.parent.parent.name != FOLDER or p.suffix != ".mkv" or not p.stem.startswith("news-"):
        return None
    try:
        return lasts(int(p.stem[5:]))
    except ValueError:
        return None


def slot(rule: Dict[str, Any], at: int, number: int) -> Optional[Dict[str, Any]]:
    """A schedule's row for a fixed slot of news, `at` minutes into the day; None if the
    channel whose news it is has gone, or is not a news channel now."""
    what, minutes = clean(rule.get("news")), length(rule.get("duration_minutes"))
    there = next((c for c in sources(number) if c["id"] == what["from"]), None)
    if not there:
        return None
    f = _stand_in(number, minutes)
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        _link(studio.cards(there["number"]) or studio.standby(there["number"]), f)
    return {"time": f"{at // 60 % 24:02d}:{at % 60:02d}", "duration": minutes, "type": "program", "title": what["title"], "media": str(f), "no_breaks": True,
            "carries": {**what, "minutes": minutes}, "anchor": f"news:{what['from']}", "guide_time": str(rule.get("time") or f"{at // 60 % 24:02d}:{at % 60:02d}")}


def _link(old: Path, new: Path) -> None:
    try:
        os.link(old, new)
    except OSError:
        shutil.copyfile(old, new)


# --------------------------------------------------------------------- when
_read: Dict[int, Tuple[Any, List[Tuple[str, int, Dict[str, Any]]]]] = {}


def _rows(number: int) -> List[Tuple[str, int, Dict[str, Any]]]:
    """(day, minutes past its midnight, slot) of each slot of carried news in a channel's week.
    Asked every few seconds, so a schedule is read once until it changes."""
    import channels
    f = Path(channels.config_path("schedule.json", number))
    try:
        st = f.stat()
        stamp = (str(f), st.st_mtime_ns, st.st_size)
        if (_read.get(number) or (None,))[0] == stamp:
            return _read[number][1]
        week, out = json.loads(f.read_text()), []
    except (OSError, ValueError):
        return []
    for day, slots in week.items() if isinstance(week, dict) else ():
        last, over = -1, 0
        for s in slots if isinstance(slots, list) else ():
            try:
                h, m = str(s["time"]).split(":")
                at = int(h) * 60 + int(m)
            except (KeyError, TypeError, ValueError):
                continue
            over += 1440 if last - at > 720 else 0          # past midnight, and still this day's
            last = at
            if isinstance(s.get("carries"), dict):
                out.append((day, at + over, s))
    _read[number] = (stamp, out)
    return out


def coming(source: int, now: datetime, hours: float = 1.0) -> List[Dict[str, Any]]:
    """The programmes of `source`'s news on other channels, on now or within `hours`, the
    first first: [{number, at, ends, slot}]."""
    import channels
    me, out = (channels.get(source) or {}).get("id"), []
    for c in channels.list_channels():
        if c["number"] == source:
            continue
        rows = _rows(c["number"])
        for d in (now - timedelta(days=1), now, now + timedelta(days=1)) if rows else ():
            for day, at, s in rows:
                if day != d.strftime("%A").lower() or s["carries"].get("from") != me:
                    continue
                when = d.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=at)
                ends = when + timedelta(minutes=s["carries"].get("minutes") or 15)
                if ends > now and when <= now + timedelta(hours=hours):
                    out.append({"number": c["number"], "at": when, "ends": ends, "slot": s})
    return sorted(out, key=lambda x: (x["at"], x["number"]))


def wanted(source: int, at: datetime, now: datetime) -> bool:
    """Is there a programme on another channel that the half hour at `at` is for?"""
    return any(at <= x["at"] < at + timedelta(minutes=30) for x in coming(source, now, 2))


# --------------------------------------------------------------- what is in it
def choose(ed: Dict[str, Any], room: float, weather: bool) -> List[Dict[str, Any]]:
    """The pieces of a half hour that fill `room` seconds: its headlines, the reports of
    them, as many of its other reports as there is time for, each section behind its card as
    it was, some news in brief in what is left, and the weather."""
    pieces = [p for p in ed.get("pieces") or [] if Path(p["path"]).exists()]
    kind = lambda p: p["spec"]["kind"]                      # noqa: E731
    once, seen = [], set()
    for p in pieces:                                        # a half hour can go over its reports again
        if kind(p) not in ("titles", "hit", "count") and (kind(p) == "card" or p["path"] not in seen):
            seen.add(p["path"])
            once.append(p)
    heads = next((p for p in once if kind(p) == "heads"), None)
    sky = next((i for i, p in enumerate(once) if kind(p) == "weather"), None)
    last = (([once[sky - 1]] if sky and kind(once[sky - 1]) == "card" else []) + [once[sky]]) if weather and sky is not None else []
    room -= sum(p["secs"] for p in last) + (heads["secs"] if heads else 0)
    told = {x[2] for x in heads["said"]} if heads else set()
    groups: List[Tuple[Optional[Dict[str, Any]], Dict[str, Any]]] = []
    card = None
    for p in once:
        if kind(p) == "card":
            card = p
        elif kind(p) == "story":
            groups.append((card, p))
    lead = [g for g in groups if desk.spoken(g[1]["title"]) in told]
    took: List[int] = []
    carded: set = set()
    for c, p in lead + [g for g in groups if g not in lead]:
        cost = p["secs"] + (c["secs"] if c and id(c) not in carded else 0)
        if cost <= room:
            took.append(id(p))
            carded.add(id(c))
            room -= cost
    out, shown = [heads] if heads else [], None
    for c, p in groups:
        if id(p) in took:
            out += ([c] if c and c is not shown and len(out) > (1 if heads else 0) else []) + [p]
            shown = c
    for p in once:
        if kind(p) == "brief" and p["secs"] <= room:
            out.append(p)
            room -= p["secs"]
    return out + last


def _edition(source: int, at: datetime) -> Optional[Dict[str, Any]]:
    """The newest half hour there is for a programme at `at`."""
    have = [e for e in studio.editions(source) if not e.get("cleared")]
    return next((e for e in have if e["at"] <= studio.stem(at)), None) or (have[0] if have else None)


def _home(number: int, minutes: int) -> Path:
    return desk.HOME / FOLDER / f"ch{int(number)}" / str(int(minutes))


def _made(number: int, minutes: int) -> List[Dict[str, Any]]:
    """Those put together for a channel, the newest first."""
    out = []
    for f in sorted(_home(number, minutes).glob("????-??-??_????.json"), reverse=True):
        try:
            ed = json.loads(f.read_text())
            if Path(ed["file"]).exists():
                out.append(ed)
        except (OSError, ValueError, KeyError):
            continue
    return out


def opening(source: int, title: str) -> Dict[str, Any]:
    """What its opening is drawn from: the name the other channel gives it, over the last bars
    of the news's own titles, and whose it is."""
    name = studio._name(source)
    with looks.wearing(looks.of(name)):
        begin = getattr(looks.film, "HIT", looks.film.STAB) - _BEFORE
        secs = round(looks.film.FILMS["titles"][1] - begin, 2)
    return {"kind": "carried", "secs": secs, "title": title, "at": _BEFORE, "music": [{"what": "titles", "from": round(begin, 3)}], **name}


def _last(source: int, secs: float) -> Dict[str, Any]:
    import channels
    c = channels.get(source) or {}
    sport = desk.look(source) == looks.SPORT
    return {"kind": "carried", "secs": secs, "title": "More sport, day and night" if sport else "More news, day and night", "under": f"CHANNEL {c.get('number')}", "end": True,
            "music": [{"what": "bed", "secs": secs}], **studio._name(source)}


def build(source: int, x: Dict[str, Any], stop: Callable[[], bool] = lambda: False) -> Optional[Dict[str, Any]]:
    """Put together one of coming()'s from the newest half hour. None if there is none."""
    what, minutes = x["slot"]["carries"], length(x["slot"]["carries"].get("minutes"))
    ed = _edition(source, x["at"])
    if not ed:
        return None
    first = opening(source, what["title"])
    full = lasts(minutes)
    body = choose(ed, full - first["secs"] - LAST[0], bool(what.get("weather")))
    if not body:
        return None
    left = full - first["secs"] - sum(p["secs"] for p in body)
    last = _last(source, float(round(min(LAST[1], max(LAST[0], left)))))
    pieces = []
    for spec, title in ((first, what["title"]), (None, ""), (last, "The end")):
        if spec is None:
            pieces += [dict(p) for p in body]
            continue
        if stop():
            return None
        pieces.append({**studio._piece(source, spec, title), "path": str(studio.make(source, spec))})
    folder = _home(x["number"], minutes)
    out = studio._join(source, x["at"], pieces, [], stop, 1, folder)
    if out:
        out["of"] = [ed["at"], ed["made"], what["title"], bool(what.get("weather"))]
        desk._write(Path(out["file"]).with_suffix(".json"), out)
        for old in folder.glob("????-??-??_????.*"):
            if time.time() - old.stat().st_mtime > _KEEP:
                old.unlink(missing_ok=True)
    return out


def work(source: int, now: datetime, stop: Callable[[], bool] = lambda: False) -> bool:
    """Put together the next programme that has none, or one that there is newer news for.
    False if there is nothing to do. One that is on is left alone."""
    for x in coming(source, now, AHEAD / 60):
        what = x["slot"]["carries"]
        ed = _edition(source, x["at"])
        if not ed:
            continue
        have = next((e for e in _made(x["number"], length(what.get("minutes"))) if e["at"] == studio.stem(x["at"])), None)
        if have and (have.get("of") == [ed["at"], ed["made"], what["title"], bool(what.get("weather"))] or x["at"] - now < timedelta(seconds=90)):
            continue
        if x["ends"] - now < timedelta(minutes=3) or time.time() - _tried.get((x["number"], studio.stem(x["at"])), 0) < 300:
            continue
        studio._say(source, f"Putting together {what['title']}")
        try:
            return build(source, x, stop) is not None
        except Exception as e:  # noqa: BLE001 - the one before it is shown
            logger.warning("News: %r could not be put together: %s", what["title"], e)
            _tried[(x["number"], studio.stem(x["at"]))] = time.time()
    return False


_tried: Dict[Tuple[int, str], float] = {}


def live(slot_: Dict[str, Any], number: int, now: datetime) -> Tuple[Dict[str, Any], Optional[int]]:
    """The slot as it is to be played, and the channel whose news it is: what was put together
    for it; or the last there was; or that channel's cards, for as long as the slot is."""
    what = slot_.get("carries")
    if not isinstance(what, dict):
        return slot_, None
    try:
        import channels
        source = next((c["number"] for c in channels.list_channels() if c["id"] == what.get("from")), None)
        h, m = str(slot_["time"]).split(":")
        mine = now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
        mine -= timedelta(days=1) if mine > now + timedelta(hours=12) else timedelta(0)
        mine += timedelta(days=1) if mine < now - timedelta(hours=12) else timedelta(0)
        have = _made(number, length(what.get("minutes")))
        ed = next((e for e in have if e["at"] == studio.stem(mine)), None) or (have[0] if have else None)
        if ed:
            return {**slot_, "media": ed["file"], "edition": ed}, source
        whole = _edition(source, now) if source is not None else None
        end = {"media_end": lasts(length(what.get("minutes")))}
        if whole:
            return {**slot_, **(end if whole["secs"] > end["media_end"] else {}), "media": whole["file"], "edition": whole}, source
        return {**slot_, **end}, source
    except Exception:  # noqa: BLE001 - what the schedule names is always there to play
        logger.exception("Could not find the news for another channel")
        return slot_, None
