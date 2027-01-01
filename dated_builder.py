"""Build a one-off day (see dated_schedules.py) from a running order.

You say what goes out, in order, and which items must start at a set time —
the Queen at 15:00 — and this lays the day out the way the generator lays out
an ordinary one: each programme's slot sized for its own breaks and junction
(_plan_programme_slot), the breaks' adverts booked from the day's seasonal mix
against the hourly ceiling (_resolve_day_adverts / _trim_to_hour_ceiling), and
a closedown to the next day's open.

Rules for fixed times:
  * the slots before a fixed item are stretched to meet it when the gap is small
    (playout fills any gap at the junction anyway; this keeps the listing
    continuous);
  * an item that would run INTO a fixed time is an error, not a silent cut —
    the running order has to change.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# How much spare time before a fixed slot is absorbed by stretching the slot
# before it, rather than listed as a gap.
MAX_STRETCH_MIN = 20

_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class RunningOrderError(ValueError):
    pass


def _tmin(hhmm: str) -> int:
    h, m = map(int, str(hhmm).split(":"))
    return h * 60 + m


def _fmt(minutes: int) -> str:
    minutes %= 24 * 60
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _share_out(programs: List[Dict[str, Any]], first: int, gap: int) -> None:
    """Spread `gap` spare minutes over programmes[first:], the last of them first.
    All of it used to go on the one before the fixed time, which left a single
    hole of eight to fifteen minutes there (Christmas Eve 2026, both channels).
    Starts only ever move later."""
    run = programs[first:]
    each = -(-gap // len(run))
    for slot in reversed(run):
        n = min(each, gap)
        if n:
            slot["duration"] += n
            slot.pop("break_plan", None)    # re-sized: breaks go live/banded
        gap -= n
    t = _tmin(run[0]["time"])
    for slot in run:
        slot["time"] = _fmt(t)
        t += slot["duration"]


def build(generator, on: date, items: List[Dict[str, Any]], next_open: str = "06:00",
          durations: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
    """Slots for `on` from `items`:
        [{"media": path, "title": str, "type": "programs"|"films",
          "at": "HH:MM" (optional fixed start; first item needs one),
          "no_breaks": bool (optional: services, the Queen)}]
    Times past midnight are written as they air ("01:05") and stay in the
    after-midnight tail. `next_open` is when the following day starts, for the
    closing closedown. Call inside channels.scoped(<channel>)."""
    import duration_cache
    from datetime import datetime as _dt

    if not items or not items[0].get("at"):
        raise RunningOrderError("The first item needs a start time")
    day_name = _DAYS[on.weekday()]
    # What generate_day_schedule sets up for a day's build.
    generator.hours = generator._hours_for(day_name)
    generator._gen_day_name = day_name
    generator._season_dt = _dt.combine(on, _dt.min.time())
    from playout.advert_planner import AdvertBag, pif_paths
    generator._day_advert_bag = AdvertBag(generator._channel_items(
        generator.media_scanner.seasonal_mix("adverts", "adverts", generator._season_dt)), pif_paths(generator.media_scanner))
    generator._pending_gap_fill_adverts = None

    start = _tmin(items[0]["at"])

    def anchor_of(i: int) -> Optional[int]:
        at = items[i].get("at")
        if not at:
            return None
        m = _tmin(at)
        return m + 24 * 60 if m < start else m      # after midnight

    programs: List[Dict[str, Any]] = []
    group = 0
    # Every built day carries its own leading closedown from 00:00 to its open
    # (schedule_generator does the same); playout re-bases it onto the end of
    # the previous night.
    if start > 0:
        programs.append({"time": "00:00", "duration": start, "type": "closedown",
                         "title": "Closedown"})
    t = start
    for i, it in enumerate(items):
        a = anchor_of(i)
        if a is not None and i:
            if t > a:
                prev = programs[-1]
                raise RunningOrderError(
                    f"'{prev['title']}' runs to {_fmt(t)}, past {it.get('title')}'s fixed "
                    f"{_fmt(a)} — drop or move something before it")
            gap = a - t
            if 0 < gap <= MAX_STRETCH_MIN and programs and programs[-1]["type"] != "closedown":
                _share_out(programs, group, gap)
            t = a
        if a is not None:
            group = len(programs)       # the run of programmes up to the next fixed time
        media = it["media"]
        secs = (durations or {}).get(media) or duration_cache.get_duration(media)
        if not secs:
            raise RunningOrderError(f"Can't read the length of {media}")
        nxt = next((anchor_of(j) for j in range(i + 1, len(items)) if anchor_of(j) is not None),
                   None)
        no_breaks = bool(it.get("no_breaks"))
        if no_breaks:
            mins, plan = generator._programme_slot_minutes(secs, no_breaks=True, start_min=t), None
        else:
            mins, plan = generator._plan_programme_slot(secs, t, nxt if nxt is not None else 48 * 60)
        typ = it.get("type") or "programs"
        slot = {"time": _fmt(t), "duration": int(mins), "type": typ,
                "source": "films" if typ in ("films", "film") else "programs",
                "media": media, "title": it.get("title") or ""}
        if no_breaks:
            slot["no_breaks"] = True
        if plan is not None:
            slot["break_plan"] = plan
        programs.append(slot)
        t += int(mins)

    # Closedown from the end of the night to the next day's open.
    open_min = _tmin(next_open) + 24 * 60
    if t < open_min:
        programs.append({"time": _fmt(t), "duration": open_min - t,
                         "type": "closedown", "title": "Closedown"})

    generator._resolve_day_adverts(programs)
    generator._trim_to_hour_ceiling(programs)
    return programs


def next_open_for(scheduler, on: date) -> str:
    """When the day after `on` opens: its first non-closedown slot."""
    nd = on + timedelta(days=1)
    slots = scheduler.get_day_schedule(_DAYS[nd.weekday()], on=nd) or []
    # Stored order is broadcast order: the first real slot is the open. The
    # earliest TIME would be the day's after-midnight tail instead.
    return next((s["time"] for s in slots if s.get("type") != "closedown" and s.get("time")),
                "06:00")
