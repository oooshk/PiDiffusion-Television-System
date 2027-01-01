"""A new channel's first week. It has something on from the moment it is added: the
generic "Programme" and "Advert" (branding/stand_in.py) in every slot of its hours.
Then a week is built from the library and takes their place, wherever there was
anything to put there.

Only ever for a channel with no schedule of its own: once anything of the owner's is
in it, nothing here touches it (is_new)."""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import default_station

logger = logging.getLogger(__name__)

HOME = default_station.HOME / "generic"           # one of the stand-ins' places: see default_station.is_stand_in
PROGRAMME, ADVERT = HOME / "Programme.mp4", HOME / "Advert.mp4"
DAYS = default_station._DAYS
_PROGRAMMES = ("programs", "program", "programme", "films", "film")
_lock, _making = threading.Lock(), threading.Lock()
_state: Dict[int, Dict[str, Any]] = {}

Week = Dict[str, List[Dict[str, Any]]]


def _load(number: int) -> Week:
    import channels
    try:
        week = json.loads(Path(channels.config_path("schedule.json", number)).read_text())
    except (OSError, ValueError):
        return {}
    return {d: week[d] for d in DAYS if isinstance(week.get(d), list)}


def _own(slot: Dict[str, Any]) -> bool:
    media = slot.get("media") or slot.get("path")
    return bool(media) and not default_station.is_stand_in({"path": media})


def is_new(number: int) -> bool:
    """Has it nothing of its own yet?"""
    return not any(_own(s) for day in _load(number).values() for s in day)


def _clips() -> None:
    from branding import stand_in
    with _making:
        for what, out, secs in (("programme", PROGRAMME, default_station.STAND_INS["program"][2]), ("advert", ADVERT, None)):
            default_station.make_clip(stand_in.ready(what), out, secs)


def _mins(slot: Dict[str, Any]) -> int:
    h, m = str(slot["time"]).split(":")
    return int(h) * 60 + int(m)


def fill(built: List[Dict[str, Any]], blank: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A built day, with stand-ins in any half hour of the channel's hours that the
    library had nothing for. `blank` is the day made of stand-ins alone."""
    if not any(s.get("type") in _PROGRAMMES for s in built):
        return blank
    first = _mins(blank[0])

    def when(s):                                   # minutes since the day began, past midnight too
        return (_mins(s) - first) % 1440
    taken = [(when(s), when(s) + float(s.get("duration") or 0)) for s in built]
    spare = [s for s in blank if s.get("type") in _PROGRAMMES
             and all(when(s) + s["duration"] <= a or when(s) >= b for a, b in taken)]
    return sorted(built + spare, key=when)


def put_on(number: int, save: Callable[[str, List[Dict[str, Any]]], bool]) -> Week:
    """Stand-ins all week."""
    _clips()
    week = default_station._week(PROGRAMME, ADVERT, source="")
    for day in DAYS:
        if not save(day, week[day]):
            raise RuntimeError(f"{day} could not be saved")
    return week


def start(number: int, save: Callable[[str, List[Dict[str, Any]]], bool],
          build: Optional[Callable[[Callable], Dict[str, Any]]] = None, why_not: str = "") -> bool:
    """In the background: stand-ins on, then with `build` the week it makes in their
    place. `why_not` says why there is no build. False if it is at it already."""
    with _lock:
        if (_state.get(number) or {}).get("running"):
            return False
        _state[number] = {"running": True, "step": "stand_ins", "error": "", "why_not": why_not}
    s = _state[number]

    def work():
        import channels
        import rebuild_jobs
        try:
            with channels.scoped(number):
                blank = put_on(number, save)
            if not build:
                return

            def keep(result: Dict[str, Any]) -> bool:
                if not is_new(number):             # its owner has been at it meanwhile: theirs to decide
                    return False
                for day in DAYS:
                    if not save(day, fill((result.get("schedule") or {}).get(day) or [], blank[day])):
                        raise RuntimeError(f"{day} could not be saved")
                return True
            s.update(step="building")
            done = threading.Event()
            job = rebuild_jobs.start_week(number, build, keep=keep, after=done.set)
            s.update(job=job["id"])
            done.wait(3600)
            s["error"] = (rebuild_jobs.get(job["id"], with_result=False) or {}).get("error") or ""
        except Exception as e:  # noqa: BLE001 - told on the page
            logger.exception("The first week of channel %s", number)
            s["error"] = str(e) or e.__class__.__name__
        finally:
            s.update(running=False, step="")
    threading.Thread(target=work, daemon=True, name=f"first-week-ch{number}").start()
    return True


def _clock(slot: Dict[str, Any]) -> str:
    return str(slot.get("time") or "")


def on_now(week: Week, now: datetime) -> Dict[str, Any]:
    """What is on, or when it opens: {title, stand_in, since} or {off: True, opens, day}."""
    runs = []
    for back in (1, 0, -1):
        date = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=back)
        last, over = -1, 0
        for slot in week.get(DAYS[date.weekday()]) or []:
            at = _mins(slot)
            over += 1440 if at + over < last else 0
            last = at + over
            runs.append((date + timedelta(minutes=last), slot))
    past = [r for r in runs if r[0] <= now]
    if past and past[-1][1].get("type") != "closedown":
        slot = past[-1][1]
        return {"title": slot.get("title") or "", "stand_in": not _own(slot), "since": _clock(slot)}
    after = [r for r in runs if r[0] > now and r[1].get("type") != "closedown"]
    return {"off": True, "opens": _clock(after[0][1]) if after else "",
            "day": "today" if after and after[0][0].date() == now.date() else "tomorrow"}


def state(number: int) -> Dict[str, Any]:
    import rebuild_jobs
    s = dict(_state.get(number) or {"running": False, "step": "", "error": "", "why_not": ""})
    week = _load(number)
    shows = [x for day in week.values() for x in day if x.get("type") in _PROGRAMMES]
    if s.get("job"):
        job = rebuild_jobs.get(s["job"], with_result=False) or {}
        s.update({k: job.get(k) for k in ("current_day", "done_days", "total_days")})
    return {**s, "new": is_new(number), "programmes": sum(map(_own, shows)), "stand_ins": sum(not _own(x) for x in shows),
            "days": sum(any(x.get("type") in _PROGRAMMES for x in d) for d in week.values()),
            "now": on_now(week, datetime.now()) if shows else None}
