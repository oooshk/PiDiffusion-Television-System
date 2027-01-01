"""Hold every coming day to the hourly advert limit, however it was made.

The generator and the special-day builder trim the days they build
(schedule_generator._trim_to_hour_ceiling). Nothing looked at a day edited by
hand, or saved before that limit worked: both Christmas Days of 2026 were laid
out that way. One had no junction adverts booked at all, so playout drew about
24 minutes of them live, on top of full breaks.

This looks at the next six days of a channel, as they will really go out (a
one-off date wins over the regular week), and trims any that are over. It only
takes adverts away: no programme, order or start time ever changes. Today is
left alone, because it is already on air."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DAYS_AHEAD = 6
_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_PROGRAMMES = ("programs", "program", "programme", "films", "film")
_checked: Dict[Any, str] = {}       # (channel, date) -> the day as last found or left


def _mark(slots: List[Dict[str, Any]]) -> str:
    return hashlib.sha1(json.dumps(slots, sort_keys=True).encode()).hexdigest()


def hold_day(generator, slots: List[Dict[str, Any]], on: date) -> Tuple[List[Dict[str, Any]], int]:
    """(the day within the limit, how many changes). `slots` is not touched."""
    import duration_cache
    day = copy.deepcopy(slots)
    generator._season_dt = datetime.combine(on, datetime.min.time())
    # The rundown never opens a file: one it has no length for is taken to fill
    # its slot, and can be given a break it is too short to have (a 24:50
    # programme in a 29 minute slot, 2026-12-25). Measure those first.
    for s in day:
        if s.get("type") in _PROGRAMMES and s.get("media"):
            duration_cache.get_duration(s["media"])
    if not _over(generator, day) and not generator._trim_to_hour_ceiling(copy.deepcopy(day)):
        return slots, 0
    changes = _close_unplanned(generator, day)
    for _ in range(5):                      # each call gives up after a dozen rounds
        n = generator._trim_to_hour_ceiling(day)
        changes += n
        if not n:
            break
    return (day, changes) if changes else (slots, 0)


def _close_unplanned(generator, day: List[Dict[str, Any]]) -> int:
    """A break with nothing booked is drawn live, outside any limit, and the
    trim cannot shorten a list that is not there. Book each one as empty."""
    import duration_cache
    rules, closed = generator._advert_rules(), 0
    for s in day:
        if s.get("type") not in _PROGRAMMES or s.get("no_breaks"):
            continue
        if s.get("junction_adverts") is None:
            s["junction_adverts"] = []
            closed += 1
        if not s.get("break_plan"):
            secs = duration_cache.get_duration(s.get("media"), probe=False) or 0
            booked = list(s.get("banded_adverts") or [])
            missing = len(generator._banded_break_times(s.get("media"), secs, rules)) - len(booked)
            if missing > 0:
                s["banded_adverts"] = booked + [[] for _ in range(missing)]
                closed += missing
    return closed


def _over(generator, slots: List[Dict[str, Any]]) -> bool:
    from scripts.advert_compliance import advert_rows
    cap = float(generator._advert_rules().get("max_advert_seconds_per_hour") or 0)
    if cap <= 0:
        return False
    per_hour, _ = advert_rows([r for r in generator.build_day_rundown(slots)
                               if not int(r.get("day_offset") or 0)])
    return any(v > cap + 1 for v in per_hour.values())


def check_channel(generator, scheduler, number: Optional[int], today: Optional[date] = None) -> List[str]:
    """Check the coming days of the channel in scope and save any that had to
    be trimmed. Returns the dates changed."""
    import dated_schedules
    today = today or datetime.now().date()
    done = []
    for off in range(1, DAYS_AHEAD + 1):
        on = today + timedelta(days=off)
        name = _DAYS[on.weekday()]
        slots = scheduler.get_day_schedule(name, on=on) or []
        if not slots or _checked.get((number, on)) == _mark(slots):
            continue
        before = _mark(slots)
        day, changes = hold_day(generator, slots, on)
        if changes:
            if _mark(scheduler.get_day_schedule(name, on=on) or []) != before:
                continue                    # edited meanwhile: look again next time
            hit = scheduler.dated_for(name, on=on)
            if hit:
                dated_schedules.put(scheduler._dated_path(), on, day, hit[1].get("label") or "")
            elif not scheduler.update_day_schedule(name, day, weekly=True):
                logger.error("Advert check: could not save %s", on)
                continue
            logger.info("Advert check: channel %s, %s was over the hourly limit; %d change(s), "
                        "no programme moved", number, on, changes)
            done.append(on.isoformat())
        _checked[(number, on)] = _mark(day)
    for k in [k for k in _checked if k[1] <= today]:
        _checked.pop(k)
    return done
