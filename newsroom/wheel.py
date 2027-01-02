"""The news channel's day: a half hour of news, round and round, with a special report every
so often. The schedule says when, and how long the adverts are; which half hour is played
is settled at the moment it begins (live), so it is always the latest there is."""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import desk, looks, studio

logger = logging.getLogger(__name__)

AROUND_A_BREAK = 5.5                        # seconds: the bumpers in and out of the adverts
_LEAST = 5                                  # minutes: a shorter piece of news is not worth its titles


def title(number: int) -> str:
    import channels
    look = desk.look(number)
    name = str((channels.get(number) or {}).get("name") or look.upper())
    return name if "news" in name.lower() else f"{name} {looks.word('programme', look)}"


FILMS = (".mp4", ".mkv", ".avi", ".mov", ".m4v", ".mpg", ".mpeg", ".ts", ".webm", ".wmv")


def folder(where: str) -> List[Dict[str, Any]]:
    """What is in the special reports' own folder, and the folders in it, by name: [{path, title}]."""
    from title_utils import clean_title
    if not where:
        return []
    try:
        films = sorted((f for f in Path(where).rglob("*") if f.suffix.lower() in FILMS and not f.name.startswith(".")), key=lambda f: str(f).lower())
    except OSError as e:
        logger.warning("News: the special reports' folder can't be read: %s", e)
        return []
    return [{"path": str(f), "title": clean_title(f.stem)[:80] or f.stem[:80]} for f in films]


def reports(cfg: Dict[str, Any], today: str) -> List[Dict[str, Any]]:
    """The special reports there are to show on a day, with how long each runs in minutes: those
    chosen one at a time, and as many from their own folder as a day could want, others each day."""
    import duration_cache
    out, mine = [], cfg["reports"]["items"] if cfg["reports"]["on"] else []
    if cfg["reports"]["on"]:
        named = {r["path"] for r in mine}
        more = [f for f in folder(cfg["reports"].get("folder", "")) if f["path"] not in named]
        want = 24 // cfg["reports"]["every_hours"] + 2
        if len(more) > want:
            first = datetime.strptime(today, "%Y-%m-%d").toordinal() * want % len(more)
            more = (more[first:] + more[:first])[:want]
        mine = mine + more
    for r in mine:
        if r.get("until") and r["until"] < today:
            continue
        secs = duration_cache.get_duration(r["path"]) if Path(r["path"]).exists() else None
        if secs:
            out.append({**r, "minutes": math.ceil((secs + 5) / 60)})
    return out


def lay_out(start: int, end: int, cfg: Dict[str, Any], films: List[Dict[str, Any]], turn: int = 0) -> List[Dict[str, Any]]:
    """The day in minutes: [{at, minutes, report?}]. News on the hour and half hour; a report
    at its time, and what is left of its last half hour is a short bulletin."""
    half, out, at = 30, [], start
    every, minute = cfg["reports"]["every_hours"], cfg["reports"]["minute"]
    while at < end:
        if films and at % 60 == minute and (at // 60) % every == 0:
            r = films[turn % len(films)]
            turn += 1
            if at + r["minutes"] <= end:
                out.append({"at": at, "minutes": r["minutes"], "report": r})
                at += r["minutes"]
                left = -at % half
                if 0 < left < _LEAST:                       # no room for a bulletin: the next one is longer
                    left += half
                left = min(left, end - at)
                if left > 0:
                    out.append({"at": at, "minutes": left})
                    at += left
                continue
        n = min(half - at % half, end - at)
        out.append({"at": at, "minutes": n})
        at += n
    return out


def day(generator: Any, day_name: str, start: int, end: int, date: datetime, number: Optional[int] = None) -> List[Dict[str, Any]]:
    """The slots from `start` to `end` (minutes past midnight, on into the next morning),
    their adverts picked from the day's own shuffled bag."""
    import channels
    import duration_cache
    from playout.advert_planner import pick_adverts
    number = number or channels.editing_number()
    cfg, media, called = desk.load(number), str(studio.standby(number)), title(number)
    rules = generator._advert_rules()
    films = reports(cfg, date.strftime("%Y-%m-%d"))
    out = []
    for piece in lay_out(start, end, cfg, films, date.toordinal() * 3):
        slot = {"time": f"{piece['at'] // 60 % 24:02d}:{piece['at'] % 60:02d}", "duration": piece["minutes"], "type": "programs"}
        if piece.get("report"):
            r = piece["report"]
            out.append({**slot, "title": r["title"], "media": r["path"], "news": "report", "no_breaks": True})
            continue
        n = min(cfg["breaks"], piece["minutes"] // 10) if rules.get("enabled", True) else 0
        plan = []
        for i in range(n):
            picked = pick_adverts(generator._day_advert_bag, cfg["break_seconds"], rules.get("max_advert_seconds") or 0, max_pifs=1)
            if picked:
                secs = sum(duration_cache.get_duration(p) or 0.0 for p in picked)
                plan.append({"at": round(piece["minutes"] * 60 * (i + 1) / (n + 1), 1), "target": round(secs + AROUND_A_BREAK, 1), "adverts": picked})
        out.append({**slot, "title": called, "media": media, "news": "bulletin", "break_plan": plan})
    return out


def _slots(number: int, date: datetime) -> List[Dict[str, Any]]:
    import channels
    try:
        week = json.loads(Path(channels.config_path("schedule.json", number)).read_text())
        return week.get(date.strftime("%A").lower()) or []
    except (OSError, ValueError, AttributeError):
        return []


def _seconds(slot: Dict[str, Any]) -> Tuple[float, int]:
    """How long the bulletin itself must be for this slot, and how many breaks are in it."""
    plan = [b for b in slot.get("break_plan") or [] if b.get("adverts")]
    return slot["duration"] * 60 - sum(float(b.get("target") or 0) for b in plan), len(plan)


def _bulletins(number: int, now: datetime) -> List[Tuple[datetime, Dict[str, Any], Optional[Dict[str, Any]]]]:
    """(when, slot, the slot after it) of every bulletin from yesterday to tomorrow, in order."""
    out = []
    for d in (now - timedelta(days=1), now, now + timedelta(days=1)):
        slots, over, last = _slots(number, d), 0, -1
        rows = []
        for s in slots:
            h, m = str(s["time"]).split(":")
            at = int(h) * 60 + int(m)
            over += 1440 if last - at > 720 else 0          # past midnight, and still this day's
            last = at
            rows.append((d.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=at + over), s))
        out += [(at, s, rows[i + 1][1] if i + 1 < len(rows) else None) for i, (at, s) in enumerate(rows) if s.get("news") == "bulletin"]
    return sorted(out, key=lambda x: x[0])


def news_slots(number: int, now: datetime) -> List[Dict[str, Any]]:
    """The bulletins on now and to come today and tomorrow: [{at, ends, need, breaks, then}]."""
    out = []
    for at, s, nxt in _bulletins(number, now):
        if at + timedelta(minutes=s["duration"]) <= now:
            continue
        need, n = _seconds(s)
        then = {"what": "SPECIAL REPORT", "next": nxt.get("title") or ""} if nxt and nxt.get("news") == "report" else None
        out.append({"at": at, "ends": at + timedelta(minutes=s["duration"]), "need": need, "breaks": n, "then": then})
    return out


def _seen(number: int) -> Dict[str, str]:
    """What each bulletin somebody was there for showed: {its time: the half hour's, or "" for the cards}."""
    try:
        return dict(json.loads((desk.home(number) / "seen.json").read_text()))
    except (OSError, ValueError, TypeError):
        return {}


def _note(number: int, at: datetime, ed: Optional[Dict[str, Any]]) -> None:
    was, key = _seen(number), studio.stem(at)
    of = ed["at"] if ed else was.get(key, "")           # the cards after the news, in the same half hour, are not all it had
    if was.get(key) != of:
        desk._write(desk.home(number) / "seen.json", dict(sorted({**was, key: of}.items())[-50:]))


def _times_shown(number: int, ed: Dict[str, Any], at: datetime, now: datetime) -> int:
    """How many bulletins before `at` showed this half hour, one after another, to somebody. Those
    that went by while another channel was on do not count: whoever turns over has not seen it."""
    seen, n = _seen(number), 0
    for s, _, _ in reversed(_bulletins(number, at)):
        if s >= at or s > now:
            continue
        if studio.stem(s) not in seen:
            break
        n += seen[studio.stem(s)] == ed["at"]
    return n


def edition_for(number: int, at: datetime, now: datetime, have: List[Dict[str, Any]], cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What the bulletin at `at` shows: the half hour made for it; or the latest there is, as
    often as the settings let one be repeated to whoever is watching. None for the cards."""
    late, have = cfg["late"], [e for e in have if not e.get("cleared")]
    past = [e for e in have if e["at"] <= studio.stem(max(at, now) + timedelta(minutes=2))] or have
    ed = next((e for e in have if e["at"] == studio.stem(at)), None)
    if ed or not past:
        return ed
    ed = past[0]
    if late == "repeat":
        return ed
    return ed if _times_shown(number, ed, at, now) <= (late == "once") + studio.is_repeat(at, cfg) else None


def live(slot: Dict[str, Any], number: int, now: datetime) -> Dict[str, Any]:
    """The slot as it is to be played: the half hour made for it, or the latest there is,
    with its adverts where that one has room for them."""
    if slot.get("news") != "bulletin":
        return slot
    try:
        have = studio.editions(number)
        h, m = str(slot["time"]).split(":")
        mine = now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
        mine -= timedelta(days=1) if mine > now + timedelta(hours=12) else timedelta(0)
        ed = edition_for(number, mine, now, have, desk.load(number))
        _note(number, mine, ed)
        if not ed:                          # no adverts: the cards are so short that the breaks would run one after another
            f = studio.cards(number)        # not the file the next half hour will replace
            return {**slot, "break_plan": [], **({"media": str(f)} if f else {})}
        plan = [b for b in slot.get("break_plan") or [] if b.get("adverts")]
        ats = [a for a in ed["breaks"] if a < ed["secs"] - 20]
        return {**slot, "media": ed["file"], "break_plan": [{**b, "at": a} for a, b in zip(ats, plan)], "edition": ed}
    except Exception:  # noqa: BLE001 - what the schedule names is always there to play
        logger.exception("Could not find the latest news")
        return slot
