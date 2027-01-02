"""One-off schedules for particular DATES — Christmas Day, say.

The station's schedule is a week keyed by weekday, so on its own it cannot say
"this Friday is different": anything put on Friday airs every Friday, and the
nightly rebuild overwrites it. A dated schedule sits beside the week in
`dated_schedules.json` (next to each channel's own schedule.json) and, for its
date only, replaces that weekday:

  * playout asks by actual date (ScheduleManager.get_day_schedule(day, on=...));
  * the panel, rundown, teletext and the advert planner ask for a weekday by
    name, which means its NEXT occurrence (today .. today+6) — so the Friday
    tab shows Christmas Day during Christmas week and the ordinary Friday
    otherwise, and saving from the panel edits what it shows. Yesterday stays
    yesterday until its listing has run out (ScheduleManager.last_night): at
    two in the morning last night's page is what is on air;
  * rebuilds and the nightly auto-build write the regular week only
    (update_day_schedule(..., weekly=True)), so they can never overwrite it;
  * the on-screen guide looks each date up here first.

A date is kept for two days after it airs (its after-midnight tail, and the
day's history archive) and then dropped, so the regular weekday simply resumes.

File shape: {"dates": {"2026-12-25": {"label": "Christmas Day",
                                       "programs": [...slots...]}}}
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

FILENAME = "dated_schedules.json"
KEEP_DAYS_AFTER = 2
_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

_lock = threading.Lock()
_cache: Dict[str, tuple] = {}


def path_beside(schedule_path) -> Path:
    """Always the folder of THIS channel's own schedule.json — never the shared
    read fallback, or one station's Christmas would leak onto the other."""
    return Path(schedule_path).parent / FILENAME


def upcoming_date(day_name: str, today: Optional[date] = None) -> date:
    """The date a weekday name means to the panel: its next occurrence,
    counting today."""
    today = today or datetime.now().date()
    want = _DAYS.index(day_name.lower())
    return today + timedelta(days=(want - today.weekday()) % 7)


def runs_until(programs) -> int:
    """Minutes past midnight to which a day's listing runs on into the next
    morning, its closedown included; 0 when it is over by midnight. The order
    is the stored one: the clock goes backwards once, at midnight (see
    direct_playout._split_broadcast_day)."""
    prev, wrapped, end = None, False, 0
    for s in programs or []:
        h, m = str(s.get("time") or "00:00").split(":")[:2]
        start = int(h) * 60 + int(m)
        if prev is not None and start < prev and prev >= 720 > start:
            wrapped = True
        prev = start
        end = max(end, start + (1440 if wrapped else 0) + int(s.get("duration") or 0))
    return max(0, end - 1440)


def closes_at(programs) -> Optional[int]:
    """Minutes past the midnight a day's listing ends on at which its closedown begins,
    less than 0 if before it; None if it does not end in one."""
    rows = list(programs or [])
    if not rows or rows[-1].get("type") != "closedown":
        return None
    until = runs_until(rows)
    return until - int(rows[-1].get("duration") or 0) if until else None


def load(path) -> Dict[str, Any]:
    p = Path(path)
    try:
        stamp = p.stat().st_mtime_ns
    except OSError:
        return {"dates": {}}
    with _lock:
        hit = _cache.get(str(p))
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        with open(p) as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("dates"), dict):
            raise ValueError("no 'dates' map")
    except Exception:  # noqa: BLE001 — a bad file must not take the schedule down
        logger.exception("Could not read %s — ignoring dated schedules", p)
        data = {"dates": {}}
    with _lock:
        _cache[str(p)] = (stamp, data)
    return data


def get(path, on: date) -> Optional[Dict[str, Any]]:
    return load(path)["dates"].get(on.isoformat())


def save(path, data: Dict[str, Any], today: Optional[date] = None) -> None:
    """Write atomically, dropping dates more than KEEP_DAYS_AFTER days past."""
    today = today or datetime.now().date()
    cutoff = (today - timedelta(days=KEEP_DAYS_AFTER)).isoformat()
    data = {"dates": {k: v for k, v in (data.get("dates") or {}).items() if k >= cutoff}}
    p = Path(path)
    tmp = p.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(p)
    with _lock:
        _cache.pop(str(p), None)


def put(path, on: date, programs, label: str = "") -> None:
    data = load(path)
    dates = dict(data.get("dates") or {})
    dates[on.isoformat()] = {"label": label or on.strftime("%A %-d %B"), "programs": list(programs)}
    save(path, {"dates": dates})


def remove(path, on: date) -> bool:
    data = load(path)
    dates = dict(data.get("dates") or {})
    if dates.pop(on.isoformat(), None) is None:
        return False
    save(path, {"dates": dates})
    return True
