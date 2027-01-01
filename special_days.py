"""Saved special days: a running order and a date rule, kept per channel and
recalled every year (Christmas Day, Easter Sunday, a bank holiday...).

A saved day is a TEMPLATE. Putting it on air for a year lays it out with
dated_builder and stores the result as that date's one-off schedule
(dated_schedules), which the panel can then edit for that year alone. The
template itself only changes when it is edited in the Special days builder.

`auto` templates are put on air by themselves AUTO_LEAD_DAYS before the date,
if that date has no one-off schedule yet, so next Christmas turns up without
anyone remembering to do it — and can still be edited before it airs.

Stored beside each channel's schedule.json as special_days.json:
  {"days": {"<id>": {"name", "rule", "items": [...], "auto", "updated"}}}
Rules:
  {"type": "fixed", "month": 12, "day": 25}
  {"type": "easter", "offset": -2}          (Good Friday; 0 Sunday, 1 Monday)
  {"type": "nth_weekday", "month": 8, "weekday": 0, "n": -1}
                                            (weekday 0=Monday; n=-1 is the last)
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

FILENAME = "special_days.json"
AUTO_LEAD_DAYS = 21
_lock = threading.Lock()
_DAYNAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"]


# ---------- dates ----------
def easter_sunday(year: int) -> date:
    """Western Easter (anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def date_for(rule: Dict[str, Any], year: int) -> date:
    t = rule.get("type")
    if t == "fixed":
        return date(year, int(rule["month"]), int(rule["day"]))
    if t == "easter":
        return easter_sunday(year) + timedelta(days=int(rule.get("offset") or 0))
    if t == "nth_weekday":
        month, wd, n = int(rule["month"]), int(rule["weekday"]), int(rule["n"])
        if n > 0:
            first = date(year, month, 1)
            return first + timedelta(days=(wd - first.weekday()) % 7 + 7 * (n - 1))
        last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1))
        return last - timedelta(days=(last.weekday() - wd) % 7 + 7 * (-n - 1))
    raise ValueError(f"Unknown date rule {t!r}")


def next_date(rule: Dict[str, Any], today: Optional[date] = None) -> date:
    """The next date the rule falls on, counting today."""
    today = today or datetime.now().date()
    for y in (today.year, today.year + 1):
        d = date_for(rule, y)
        if d >= today:
            return d
    return date_for(rule, today.year + 2)


def describe(rule: Dict[str, Any]) -> str:
    t = rule.get("type")
    if t == "fixed":
        return f"{int(rule['day'])} {_MONTHS[int(rule['month']) - 1]} every year"
    if t == "easter":
        off = int(rule.get("offset") or 0)
        named = {-2: "Good Friday", -1: "Holy Saturday (Easter Eve)", 0: "Easter Sunday",
                 1: "Easter Monday", -7: "Palm Sunday", -21: "Mothering Sunday"}.get(off)
        return named or f"{abs(off)} day(s) {'after' if off > 0 else 'before'} Easter Sunday"
    if t == "nth_weekday":
        n = int(rule["n"])
        which = {1: "First", 2: "Second", 3: "Third", 4: "Fourth", -1: "Last"}.get(n, str(n))
        return f"{which} {_DAYNAMES[int(rule['weekday'])]} in {_MONTHS[int(rule['month']) - 1]}"
    return "?"


def validate_rule(rule: Dict[str, Any]) -> Dict[str, Any]:
    t = (rule or {}).get("type")
    if t == "fixed":
        out = {"type": t, "month": int(rule["month"]), "day": int(rule["day"])}
        date_for(out, 2028)                       # 29 Feb is fine in a leap year
    elif t == "easter":
        out = {"type": t, "offset": int(rule.get("offset") or 0)}
    elif t == "nth_weekday":
        out = {"type": t, "month": int(rule["month"]), "weekday": int(rule["weekday"]),
               "n": int(rule["n"])}
        if out["n"] not in (1, 2, 3, 4, -1) or not 0 <= out["weekday"] <= 6:
            raise ValueError("n must be 1-4 or -1, weekday 0-6")
        date_for(out, 2026)
    else:
        raise ValueError("Unknown date rule")
    return out


# ---------- storage ----------
def path_beside(schedule_path) -> Path:
    return Path(schedule_path).parent / FILENAME


def load(path) -> Dict[str, Any]:
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("days"), dict):
            return data
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        logger.exception("Could not read %s", path)
    return {"days": {}}


def _save(path, data) -> None:
    p = Path(path)
    tmp = p.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(p)


def clean_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for it in items or []:
        media = (it.get("media") or "").strip()
        if not media:
            continue
        c = {"media": media, "title": (it.get("title") or "").strip() or Path(media).stem,
             "type": "films" if it.get("type") in ("films", "film") else "programs"}
        at = (it.get("at") or "").strip()
        if at:
            h, m = map(int, at.split(":"))
            c["at"] = f"{h:02d}:{m:02d}"
        if it.get("no_breaks"):
            c["no_breaks"] = True
        out.append(c)
    return out


def upsert(path, day_id: Optional[str], name: str, rule: Dict[str, Any],
           items: List[Dict[str, Any]], auto: bool = False) -> str:
    with _lock:
        data = load(path)
        day_id = day_id or uuid.uuid4().hex[:10]
        data["days"][day_id] = {"name": (name or "").strip() or "Special day",
                                "rule": validate_rule(rule), "items": clean_items(items),
                                "auto": bool(auto), "updated": time.time()}
        _save(path, data)
    return day_id


def delete(path, day_id: str) -> bool:
    with _lock:
        data = load(path)
        if data["days"].pop(day_id, None) is None:
            return False
        _save(path, data)
    return True


# ---------- putting it on air ----------
def build_for(generator, scheduler, entry: Dict[str, Any], on: date) -> List[Dict[str, Any]]:
    """Lay the saved running order out for `on` (dated_builder). Raises
    dated_builder.RunningOrderError with something a person can act on —
    including when a file has gone."""
    import os
    import dated_builder
    missing = [it["media"] for it in entry.get("items") or [] if not os.path.exists(it["media"])]
    if missing:
        raise dated_builder.RunningOrderError(
            "Not found any more: " + "; ".join(Path(m).name for m in missing[:5])
            + (f" and {len(missing) - 5} more" if len(missing) > 5 else ""))
    return dated_builder.build(generator, on, entry["items"],
                               next_open=dated_builder.next_open_for(scheduler, on))


def auto_apply(generator, scheduler, today: Optional[date] = None) -> List[str]:
    """For the channel `scheduler` belongs to (call inside channels.scoped):
    put every `auto` day on air whose date is within AUTO_LEAD_DAYS and has no
    one-off schedule yet. Returns what it did, for the log."""
    import dated_builder
    import dated_schedules
    today = today or datetime.now().date()
    done = []
    dpath = dated_schedules.path_beside(scheduler.schedule_path)
    for day_id, entry in load(path_beside(scheduler.schedule_path))["days"].items():
        if not entry.get("auto"):
            continue
        try:
            on = next_date(entry["rule"], today)
        except Exception:  # noqa: BLE001
            continue
        if (on - today).days > AUTO_LEAD_DAYS or dated_schedules.get(dpath, on):
            continue
        try:
            slots = build_for(generator, scheduler, entry, on)
        except dated_builder.RunningOrderError as e:
            logger.error("Special day '%s' (%s) could not be put on air: %s", entry.get("name"), on, e)
            continue
        dated_schedules.put(dpath, on, slots, entry.get("name") or "")
        logger.info("Special day '%s' put on air for %s (%d slots)", entry.get("name"), on, len(slots))
        done.append(f"{entry.get('name')} {on}")
    return done
