"""Yearly seasonal content targeting (Christmas, Easter, Summer, ...) — the
calendar-year sibling of dayparts.json/rules.json's WEEKLY targeting
(config/dayparts.json + config/rules.json, resolved by rules_engine.py).

Each season names a date range (a fixed MM-DD pair, or the movable "easter"
anchor + day offsets) plus which content tags to prioritize, a strength
(0-1: how often to prefer a tagged item over the general pool when one's
available — 1.0 behaves like the weekly system's hard restrict-when-possible,
lower values behave like schedule_generator's existing soft genre-mix bias),
and which of the five content kinds (idents/bumpers/adverts/programs/films)
it applies to. See media_scanner.get_eligible's `content_kind` param and
schedule_generator's bias block for where this actually gets applied.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path("config/seasons.json")

def _resolved_config_path() -> Path:
    """Seasonal boosts for this channel, falling back to the shared file.

    Resolved per CALL, not cached at import: a channel change moves the file,
    and a constant captured at startup would pin the station to whichever
    channel happened to boot first. See channels.config_path."""
    try:
        import channels
        return Path(channels.config_path("seasons.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _CONFIG_PATH


def _write_config_path() -> Path:
    """Where a SAVE goes. Reads fall back to the shared file; a write must not,
    or editing one channel would overwrite another's. See
    channels.config_write_path."""
    try:
        import channels
        return Path(channels.config_write_path("seasons.json"))
    except Exception:  # noqa: BLE001
        return _CONFIG_PATH


ALL_KINDS = ["idents", "bumpers", "adverts", "programs", "films"]


def load_seasons() -> List[dict]:
    """Matches the {"dayparts": [...]}/{"rules": [...]} wrapper convention
    used by config/dayparts.json and config/rules.json."""
    try:
        return json.loads(_resolved_config_path().read_text()).get("seasons", [])
    except Exception:  # noqa: BLE001
        return []


def save_seasons(seasons_list: List[dict]) -> List[dict]:
    _write_config_path().parent.mkdir(parents=True, exist_ok=True)
    _write_config_path().write_text(json.dumps({"seasons": seasons_list}, indent=2))
    return seasons_list


def _easter_sunday(year: int) -> date:
    """Easter Sunday (Gregorian) via the Anonymous/Meeus/Jones/Butcher
    algorithm — accurate for any Gregorian year, no external dependency."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _resolve_range(season: dict, today: date) -> Tuple[date, date]:
    """This season's (start, end) dates for the year `today` falls in —
    handling a fixed MM-DD pair (including a range that wraps New Year's,
    e.g. 12-26..01-02) or a movable "easter" anchor + day offsets."""
    if season.get("anchor") == "easter":
        anchor = _easter_sunday(today.year)
        start = anchor + timedelta(days=int(season.get("offset_start_days", 0)))
        end = anchor + timedelta(days=int(season.get("offset_end_days", 0)))
        return start, end

    # A blank date is "open": no start = from 1 Jan, no end = to 31 Dec.
    # A season saved with the end box left empty used to throw on every
    # single draw ("Bad season config") and was never active at all.
    # (2026-12-02)
    start_md = (season.get("start") or "").strip() or "01-01"
    end_md = (season.get("end") or "").strip() or "12-31"
    sm, sd = (int(x) for x in start_md.split("-"))
    em, ed = (int(x) for x in end_md.split("-"))
    start = date(today.year, sm, sd)
    end = date(today.year, em, ed)
    if end < start:
        # Wraps the year boundary (e.g. Dec 26 -> Jan 2): if today is still
        # in the tail of a range that began last December, the START moved
        # to last year; otherwise (we're in the range's opening month this
        # year) the END belongs to next year.
        if today >= start:
            end = date(today.year + 1, em, ed)
        else:
            start = date(today.year - 1, sm, sd)
    return start, end


def active_seasons(today: Optional[date] = None) -> List[dict]:
    """Every configured season whose resolved date range contains `today`."""
    today = today or date.today()
    out = []
    for season in load_seasons():
        try:
            start, end = _resolve_range(season, today)
            if start <= today <= end:
                out.append(season)
        except Exception:  # noqa: BLE001
            logger.exception("Bad season config: %r", season)
    return out


def boost_tags_for(content_kind: str, today: Optional[date] = None) -> Tuple[List[str], float]:
    """Merged (tags, strength) across every currently-active season that
    applies to `content_kind` — union of tags, max of strength. Returns
    ([], 0.0) the ~300+ days a year nothing's active (the cheap, common
    case callers should treat as a no-op)."""
    tags: set = set()
    strength = 0.0
    for season in active_seasons(today):
        if content_kind not in (season.get("applies_to") or ALL_KINDS):
            continue
        tags.update(season.get("tags") or [])
        s = 1.0 if season.get("exclusive") else float(season.get("strength", 0.0))
        strength = max(strength, s)
    return list(tags), strength


_HIDDEN_CACHE: dict = {}


def hidden_tags(on: Optional[date] = None) -> set:
    """Tags of every season marked `only_in_season` that is NOT active on
    `on` (default today). Items carrying any of these are kept off air
    entirely — Christmas films, adverts and idents stay in their box until
    December. Cached per date for a minute: this is asked once per item on
    every eligibility check."""
    import time as _t
    on = on or date.today()
    hit = _HIDDEN_CACHE.get(on)
    if hit and _t.monotonic() - hit[0] < 60:
        return hit[1]
    active_ids = {s.get("id") for s in active_seasons(on)}
    tags: set = set()
    for season in load_seasons():
        if season.get("only_in_season") and season.get("id") not in active_ids:
            tags.update(t.lower() for t in (season.get("tags") or []))
    if len(_HIDDEN_CACHE) > 64:
        _HIDDEN_CACHE.clear()
    _HIDDEN_CACHE[on] = (_t.monotonic(), tags)
    return tags


def exclusive_tags_for(content_kind: str, today: Optional[date] = None) -> List[str]:
    """Tags of every active season marked `exclusive` that applies to
    `content_kind`. While one is active, ONLY items carrying these tags are
    used for that kind (where this channel has any) — and for idents that
    includes overriding a junction step that names one fixed ident file."""
    tags: set = set()
    for season in active_seasons(today):
        if not season.get("exclusive"):
            continue
        if content_kind not in (season.get("applies_to") or ALL_KINDS):
            continue
        tags.update(season.get("tags") or [])
    return list(tags)
