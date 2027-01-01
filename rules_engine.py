"""Declarative rules engine — dayparts, watershed and programme-selection rules
(blueprint section 3.3/3.4): which programmes may air in which daypart, and the
9pm watershed by rating. (What plays AT a junction is scheduled per-sequence in
the Sequence Builder now — see saved_sequences.sequence_for_moment.)

Config files (all hot-reloaded, no restart needed):
  config/dayparts.json  - named time-of-day/day windows
  config/rules.json     - declarative rules (blueprint 3.3)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_DAYPARTS_PATH = Path("config/dayparts.json")

def _resolved_dayparts_path() -> Path:
    """The dayparts for this channel, falling back to the shared file.

    Resolved per CALL, not cached at import: a channel change moves the file,
    and a constant captured at startup would pin the station to whichever
    channel happened to boot first. See channels.config_path."""
    try:
        import channels
        return Path(channels.config_path("dayparts.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _DAYPARTS_PATH

_RULES_PATH = Path("config/rules.json")

def _resolved_rules_path() -> Path:
    """The scheduling rules for this channel, falling back to the shared file.

    Resolved per CALL, not cached at import: a channel change moves the file,
    and a constant captured at startup would pin the station to whichever
    channel happened to boot first. See channels.config_path."""
    try:
        import channels
        return Path(channels.config_path("rules.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _RULES_PATH

_VIOLATIONS_LOG = Path("logs/rule_violations.log")

_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


# Before this the station is still on the previous evening's broadcast day, so
# the small hours count as after the watershed.
DAY_START_MIN = 5 * 60


def _tmin(time_str: str) -> int:
    try:
        h, m = map(int, str(time_str).split(":"))
        return h * 60 + m
    except Exception:  # noqa: BLE001
        return 0


def _in_range(now_min: int, time_range: str) -> bool:
    start, end = time_range.split("-")
    s, e = _tmin(start), _tmin(end)
    if s <= e:
        return s <= now_min < e
    return now_min >= s or now_min < e  # wraps past midnight


def _load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return default


# A rule check runs once per CANDIDATE item, and each one used to re-read
# channels.json, rules.json and dayparts.json from disk (about eight reads and
# JSON parses per item). Harmless while the programme pool was empty; with
# PiNAS Programmes behind it (~1,600 items a slot) a weekly rebuild sat on
# Monday for minutes at 120% CPU (2026-11-16). Kept for a couple of seconds,
# per channel scope, so edits still apply almost at once ("hot-reloaded").
_MEMO: Dict[tuple, tuple] = {}
_MEMO_TTL = 2.0


def _memo(kind: str, loader):
    import time as _time
    try:
        import channels
        scope = channels._editing.get()
    except Exception:  # noqa: BLE001
        scope = None
    key = (kind, scope)
    now = _time.monotonic()
    hit = _MEMO.get(key)
    if hit is not None and now - hit[0] < _MEMO_TTL:
        return hit[1]
    val = loader()
    _MEMO[key] = (now, val)
    return val


def load_dayparts() -> List[dict]:
    return _memo("dayparts", lambda: _load_json(_resolved_dayparts_path(), {}).get("dayparts", []))


def load_rules() -> List[dict]:
    return _memo("rules", lambda: _load_json(_resolved_rules_path(), {}).get("rules", []))


# How many times one show may air in a day (operator, 2026-12-08: "coast to
# coast only aired once a day ... stop things being scheduled more than once a
# day (or X a day) - same or different episodes"). Lives beside the rules in
# rules.json as {"max_per_day": {"default": 1, "min_minutes": 15,
# "shows": {"<show>": N}}}. Items shorter than min_minutes (cartoons, shorts)
# are not limited unless named in "shows". default 0 = no limit.
MAX_PER_DAY_DEFAULTS = {"default": 1, "min_minutes": 15, "shows": {}}


def load_max_per_day() -> dict:
    raw = _memo("max_per_day", lambda: _load_json(_resolved_rules_path(), {}).get("max_per_day"))
    cfg = dict(MAX_PER_DAY_DEFAULTS)
    if isinstance(raw, dict):
        cfg.update({k: v for k, v in raw.items() if k in cfg})
    cfg["shows"] = {str(k).strip().lower(): int(v) for k, v in (cfg.get("shows") or {}).items()}
    return cfg


def current_daypart(day_name: str, now_min: int, dayparts: Optional[List[dict]] = None) -> Optional[str]:
    """Resolve the active daypart name. Day-specific dayparts (e.g. Saturday
    morning kids) take priority over generic ones covering the same time."""
    dayparts = dayparts if dayparts is not None else load_dayparts()
    day_specific = [d for d in dayparts if d.get("day") == day_name]
    generic = [d for d in dayparts if not d.get("day")]
    for d in day_specific + generic:
        if _in_range(now_min, d.get("time_range", "00:00-24:00")):
            return d["name"]
    return None


def log_violation(kind: str, detail: str):
    try:
        _VIOLATIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(_VIOLATIONS_LOG, "a") as f:
            import datetime
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')}  {kind}: {detail}\n")
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not write rule violation log: %s", e)


def read_recent_violations(limit: int = 50) -> List[str]:
    """Most recent rule-violation log lines, newest first."""
    if not _VIOLATIONS_LOG.exists():
        return []
    try:
        lines = _VIOLATIONS_LOG.read_text().strip().splitlines()
    except Exception:  # noqa: BLE001
        return []
    lines = lines[-limit:]
    lines.reverse()
    return lines


def watershed_ok(rating: Optional[str], now_min: int, rules: Optional[List[dict]] = None,
                  watershed: Optional[str] = None) -> bool:
    """Check the item's own watershed field (after_21/before_19/any_time) and
    any 'only_after_time'/'only_before_time' rating rules against the proposed
    air time. Unrated, unrestricted content always passes (most of a real
    library won't be tagged until someone edits it via the Library UI)."""
    now_min %= 24 * 60
    small_hours = now_min < DAY_START_MIN     # still last night's broadcast
    if watershed == "after_21" and now_min < _tmin("21:00") and not small_hours:
        return False
    if watershed == "before_19" and (now_min >= _tmin("19:00") or small_hours):
        return False
    if not rating:
        return True
    rules = rules if rules is not None else load_rules()
    for r in rules:
        if r.get("when") != "rating" or str(r.get("rating")) != str(rating):
            continue
        action = r.get("action")
        if action == "only_after_time":
            after = _tmin(r.get("time", "21:00"))
            if now_min < after and not (small_hours and after >= DAY_START_MIN):
                return False
        if action == "only_before_time" and now_min >= _tmin(r.get("time", "06:00")):
            return False
    return True


def watershed_reason(meta: Optional[dict], now_min: int,
                     rules: Optional[List[dict]] = None) -> Optional[str]:
    """None if the item may air at `now_min`, else why not. The ONE hard
    content check, shared by the schedule build, the fixed slots and the live
    gap filler, so none of them can let through what another refuses."""
    meta = meta or {}
    now_min %= 24 * 60
    if not watershed_ok(meta.get("rating"), now_min, rules, watershed=meta.get("watershed")):
        return (f"watershed violation (rating={meta.get('rating')}, "
                f"watershed={meta.get('watershed')})")
    if DAY_START_MIN <= now_min < _tmin("21:00"):
        tags = {str(t).strip().lower() for t in (meta.get("tags") or [])}
        # Plenty of the horror has no rating, or a 12, so it passed for an
        # afternoon film (Wishmaster 2 at 14:00, rehearsed 2026-12-09).
        if "horror" in tags:
            return "watershed violation (horror before 21:00)"
        # Nothing says what an unrated film contains, so it waits for 21:00
        # unless someone has marked it as family viewing.
        if "film" in tags and not meta.get("rating") and meta.get("watershed") != "before_19":
            return "watershed violation (film with no rating before 21:00)"
    return None


_CHILDRENS_TAGS = {"kids", "cartoon", "cartoons"}


def childrens_too_late(meta: Optional[dict], now_min: int) -> bool:
    """Children's material as FILLER between 21:00 and 05:00 (The Magic
    Roundabout went out at 22:42, 2026-12)."""
    now_min %= 24 * 60
    if DAY_START_MIN <= now_min < _tmin("21:00"):
        return False
    return bool(_CHILDRENS_TAGS & {str(t).strip().lower() for t in ((meta or {}).get("tags") or [])})


def restricted_tag(day_name: str, now_min: int, rules: Optional[List[dict]] = None,
                    dayparts: Optional[List[dict]] = None) -> Optional[str]:
    """If the current daypart restricts content to one tag (e.g. Saturday
    morning -> 'kids'), return that tag; else None (no restriction)."""
    daypart = current_daypart(day_name, now_min, dayparts)
    if not daypart:
        return None
    rules = rules if rules is not None else load_rules()
    for r in rules:
        if r.get("when") == "daypart" and r.get("daypart") == daypart and r.get("action") == "restrict_to_tag":
            return r.get("target_tag")
    return None


def tag_list(value: Any) -> List[str]:
    """A rule's target tag as a list. A rule may name SEVERAL tags, comma
    separated -- "kids, cartoon" -- meaning any of them (2026-11-16: the
    operator's "kids, cartoons" and "entertainment, comedy" rules were being
    compared as one literal tag with a comma in it, so nothing ever matched and
    the daypart quietly took anything)."""
    if not value:
        return []
    parts = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return [str(p).strip() for p in parts if p is not None and str(p).strip()]


def tags_match(item_tags: Any, target: Any) -> bool:
    """Does an item carry ANY of the rule's target tags? (Case-insensitive.)"""
    want = [w.lower() for w in tag_list(target)]
    if not want:
        return True
    have = {str(t).strip().lower() for t in (item_tags or [])}
    return any(w in have for w in want)


def exclusive_dayparts(rules: Optional[List[dict]] = None) -> Dict[str, List[str]]:
    """{tag: [daypart, ...]} for every restrict_to_tag rule marked `exclusive`
    ("Only at this time" in the rule editor): content with that tag belongs to
    those dayparts and nowhere else.

    A plain restrict_to_tag only says what may air INSIDE its daypart; it never
    kept the tag out of the rest of the day, so "local news 18:00-19:00" still
    let Coast to Coast turn up at 14:00 (2026-11-16)."""
    rules = rules if rules is not None else load_rules()
    out: Dict[str, List[str]] = {}
    for r in rules:
        if (r.get("when") == "daypart" and r.get("action") == "restrict_to_tag"
                and r.get("exclusive") and r.get("daypart")):
            for t in tag_list(r.get("target_tag")):
                out.setdefault(t.lower(), []).append(r["daypart"])
    return out


def exclusive_tags(rules: Optional[List[dict]] = None) -> set:
    """Every tag some "only at this time" rule keeps to its own daypart."""
    return set(exclusive_dayparts(rules))


def exclusive_violation(item_tags: Any, day_name: str, now_min: int,
                        rules: Optional[List[dict]] = None,
                        dayparts: Optional[List[dict]] = None) -> Optional[str]:
    """Why an item may not air now under an "only at this time" rule, or None."""
    excl = exclusive_dayparts(rules)
    if not excl:
        return None
    have = {str(t).strip().lower() for t in (item_tags or [])}
    hit = [t for t in have if t in excl]
    if not hit:
        return None
    cur = current_daypart(day_name, now_min, dayparts)
    for t in hit:
        if cur not in excl[t]:
            return (f"'{t}' is kept to {', '.join(excl[t])} (only at that time), "
                    f"and it is {cur or 'outside every daypart'} now")
    return None


def weekend_bumper_tag(day_name: str, rules: Optional[List[dict]] = None) -> Optional[str]:
    rules = rules if rules is not None else load_rules()
    for r in rules:
        if (r.get("when") == "day" and day_name in (r.get("day") or [])
                and r.get("action") == "insert_bumper_with_tag"):
            return r.get("target_tag")
    return None


def sequence_target_tag(programme_tags: List[str], rules: Optional[List[dict]] = None) -> Optional[str]:
    """If a just-aired programme's tags match an 'after_programme' rule,
    return the tag the NEXT programme should preferably carry."""
    rules = rules if rules is not None else load_rules()
    tags = set(programme_tags or [])
    for r in rules:
        if (r.get("when") == "after_programme" and r.get("programme_tag") in tags
                and r.get("action") == "play_next_with_tag"):
            return r.get("target_tag")
    return None


