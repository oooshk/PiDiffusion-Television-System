"""How well a freshly built day holds together, so the nightly rebuild can make
several and keep the best.

Every build already keeps the station's rules (watershed, advert limit, no
repeats, two cartoons in a row). What is left to chance is how neatly the
programmes it drew fit between the fixed slots, and that is what this counts.
It cannot tell a good evening's television from a dull one: a day that matters
is a special day, chosen by a person."""

from __future__ import annotations

from typing import Any, Dict, List

_PROGRAMMES = ("programs", "program", "programme", "films", "film")
_GAP_OK = 4            # minutes a junction may fill with adverts and trailers
_SHORT_SECS = 12 * 60
_LATE_OK = 45          # minutes past the closing hour the last programme may run (as audit_schedule.py)


def _mins(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


def faults(generator, slots: List[Dict[str, Any]]) -> Dict[str, float]:
    """{"over": advert minutes past the hourly limit, "gaps": minutes of gap
    beyond four, "widest": the longest gap, "shorts": items past two short ones
    in a row, "late": minutes the last programme runs on after closing time}."""
    import duration_cache
    from scripts.advert_compliance import advert_rows
    day = [s for s in slots if s.get("type") in _PROGRAMMES and s.get("media")]
    gaps = []
    for a, b in zip(slots, slots[1:]):
        if a in day and b.get("time"):
            gaps.append((_mins(b["time"]) - _mins(a["time"])) % 1440 - int(a.get("duration") or 0))
    gaps = [g for g in gaps if _GAP_OK < g < 720]
    shorts = row = 0
    for s in day:
        secs = duration_cache.get_duration(s["media"], probe=False)
        row = row + 1 if secs and secs < _SHORT_SECS else 0
        shorts += row > 2
    cap = float(generator._advert_rules().get("max_advert_seconds_per_hour") or 0)
    over = 0.0
    if cap > 0:
        hours, _ = advert_rows([r for r in generator.build_day_rundown(slots)
                                if not int(r.get("day_offset") or 0)])
        over = sum(max(0.0, v - cap - 1) for v in hours.values()) / 60
    late = 0
    if day:
        ends = _mins(day[-1]["time"]) + int(day[-1].get("duration") or 0)
        if _mins(day[-1]["time"]) < _mins(day[0]["time"]):
            ends += 1440
        late = max(0, ends - generator._day_end_min() - _LATE_OK)
    return {"over": round(over, 1), "gaps": sum(g - _GAP_OK for g in gaps),
            "widest": max(gaps, default=0), "shorts": shorts, "late": late}


def score(found: Dict[str, float]) -> float:
    """0 is a day with nothing to improve; higher is worse."""
    return (found["over"] * 20 + found["gaps"] + max(0, found["widest"] - 7) * 2
            + found["shorts"] * 3 + found["late"] / 3)
