"""Synthesise tomorrow's continuity overnight, while nothing is on air.

WHY THIS EXISTS. A cold Kokoro synthesis on this Pi costs 45-90s (median 59s
measured 2026-11-19) and synthesis is process-wide serial — see the comment
block at the top of continuity_tts. The daytime primers fire nine at a time at
the START of each programme, so a programme junction can need a line that is
still eleventh in a queue draining at one line a minute. Measured the same day:
16 voice-overs dropped outright, and junction steps waiting 2s, 45s and 80s on
a blank holder because their clips "were not pre-built in time".

The throughput is not actually short. Over 33 hours the synthesiser was BUSY
for 68 minutes — a 3.4% duty cycle, arriving in ten-minute bursts with 45-minute
holes between them. The work is not too much; it is in the wrong place.

So this moves it. Tomorrow's schedule is already known, and overnight the
station is in closedown with nothing to starve, which is exactly when the
operator pointed out the box is idle. This walks the next broadcast day and:

  * DECIDES each line (the phrasings are random per call, and the LLM path is
    not reproducible at all, so a line generated here would not be the line
    generated tomorrow — the plan is therefore AUTHORITATIVE, stored as text
    and consumed by the daytime builders rather than merely warming the cache);
  * synthesises it, so cache/tts already holds the audio before it is wanted;
  * writes the result to a plan file the primers read (see `planned`).

PACING, as in transcode_queue: off by default, only inside the overnight window
or under a load cap, one line at a time at background priority, never started
while a junction is building, and with a budget so a huge schedule cannot run
into the morning.

The one thing it does that no daytime job may: during closedown it lifts the
2-of-4-core reservation continuity_tts keeps for MPV (see `_RESERVED_CORES`
there). That reservation exists because synthesis once starved the picture down
to 9% of real speed. With no picture to starve, the reservation buys nothing
and costs roughly half the throughput. It is put back the moment the window
ends or anything comes on air.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path("config/tts_prime_config.json")
_STATUS_PATH = Path("config/tts_prime_status.json")


def _config_path() -> Path:
    """This channel's settings, falling back to the shared file. Resolved per
    CALL, never cached at import — same reason as transcode_queue._config_path:
    a channel change moves which file is live."""
    try:
        import channels
        return Path(channels.config_path("tts_prime_config.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _CONFIG_PATH


def _write_config_path() -> Path:
    try:
        import channels
        return Path(channels.config_write_path("tts_prime_config.json"))
    except Exception:  # noqa: BLE001
        return _CONFIG_PATH


def _plan_path(day: str) -> Path:
    """Where one day's plan lives.

    Per DAY, because the pass that builds Sunday runs at one in the morning —
    by which time Saturday's plan is not finished with: the hours either side
    of midnight still belong to Saturday's broadcast day and are still being
    announced from it. One file per day lets the new plan be written without
    taking the live one away mid-evening.

    Per CHANNEL too — the lines name that channel's programmes and its station
    identity, so one channel's plan spoken on another would announce the wrong
    listings (the mistake the primed junction slides had to be stamped against;
    see direct_playout's channel guard there)."""
    suffix = ""
    try:
        import channels
        n = channels.editing_number()     # the one on air unless scoped
        if n and not channels.is_default(n):
            suffix = f"-ch{n}"
    except Exception:  # noqa: BLE001
        pass
    return Path(f"cache/tts_plan-{day}{suffix}.json")


_DEFAULTS = {
    "enabled": False,
    # Overnight window (24h clock). Inside it the station is in closedown, so
    # load is ignored and the pass simply runs.
    "night_start_hour": 1,
    "night_end_hour": 6,
    # Outside that window, only run when the 1-minute load average is below
    # this. Synthesis is nice'd and core-capped, but the junction queue is the
    # thing we are trying to keep clear — adding speculative work to a busy box
    # is the fault this feature exists to fix.
    "max_load": 1.0,
    # Confine the pass to the overnight window by default, for the same reason
    # transcode_queue does: a daytime lull is not a promise that the next
    # half-hour is quiet, and this is the one job that must never be the reason
    # a junction's own line waits.
    "run_when_idle": False,
    # Lines per pass. At ~60s each (or ~35s with the core cap lifted) 200 is
    # about two hours — a full day's continuity for a typical schedule, with
    # room inside a 01:00-06:00 window and a hard stop well before the open.
    "lines_budget": 200,
    # Stop the pass this many minutes before the window closes, whatever the
    # budget says. The point is to be finished before the station opens, not to
    # be synthesising through the first junction of the day.
    "stop_before_window_end_minutes": 20,
    # Let synthesis use every core while nothing is on air. See the module
    # docstring; the reservation is restored on leaving the window.
    "lift_core_cap": True,
    "check_interval_minutes": 30,
    # How many of tomorrow's programmes the "on tomorrow" preview names, and
    # the evening round-up — read from the live advert rules when available,
    # these are only the fallback.
    "lineup_count": 3,
}

_STATUS_DEFAULTS = {
    "running": False,
    "last_run": None,
    "last_run_for": None,
    "last_synthesised": 0,
    "last_cached": 0,
    "last_seconds": 0,
    "last_error": None,
    "planned_lines": 0,
}

_wake_event = threading.Event()
_worker_lock = threading.Lock()
_BUSY_YIELD_MAX_SECS = 180.0


# --------------------------------------------------------------- config/status
def load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        data = json.loads(_config_path().read_text())
        for k in _DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    # Same HHMM-typed-into-an-hour-box normalisation transcode_queue needs, and
    # for the same reason — reuse its parser rather than own a second copy.
    try:
        import transcode_queue
        cfg["night_start_hour"] = transcode_queue._hour(
            cfg.get("night_start_hour"), _DEFAULTS["night_start_hour"])
        cfg["night_end_hour"] = transcode_queue._hour(
            cfg.get("night_end_hour"), _DEFAULTS["night_end_hour"])
    except Exception:  # noqa: BLE001
        pass
    return cfg


def save_config(patch: dict) -> dict:
    cfg = load_config()
    for k, v in (patch or {}).items():
        if k in _DEFAULTS:
            cfg[k] = v
    try:
        import transcode_queue
        cfg["night_start_hour"] = transcode_queue._hour(
            cfg.get("night_start_hour"), _DEFAULTS["night_start_hour"])
        cfg["night_end_hour"] = transcode_queue._hour(
            cfg.get("night_end_hour"), _DEFAULTS["night_end_hour"])
    except Exception:  # noqa: BLE001
        pass
    try:
        p = _write_config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, indent=2))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save TTS prime config: %s", e)
    _wake_event.set()
    return cfg


def load_status() -> dict:
    st = dict(_STATUS_DEFAULTS)
    try:
        data = json.loads(_STATUS_PATH.read_text())
        for k in _STATUS_DEFAULTS:
            if k in data:
                st[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return st


def _save_status(patch: dict) -> dict:
    st = load_status()
    st.update(patch)
    try:
        _STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _STATUS_PATH.write_text(json.dumps(st, indent=2))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save TTS prime status: %s", e)
    return st


# ------------------------------------------------------------------- the plan
def _load_plan(day: Optional[str] = None) -> dict:
    try:
        return json.loads(_plan_path(day or _broadcast_day_name()).read_text()) or {}
    except Exception:  # noqa: BLE001
        return {}


def plan_key(kind: str, *parts: Any) -> str:
    """The identity a planned line is filed under. Deliberately built from the
    same things the daytime primer keys its own store on (a title, a day, a
    break time), so the two agree without either having to know about the
    other's internals."""
    return "|".join([kind] + [str(p or "") for p in parts])


def planned(kind: str, *parts: Any) -> Optional[Any]:
    """The line (or list of lines) the overnight pass decided for this slot,
    or None if there isn't one.

    Read for the BROADCAST day on air, which before ~05:00 is still yesterday.
    A plan from a week ago under the same day name names programmes that are no
    longer scheduled, so it is also checked for age — a line that is merely
    CACHED is worth nothing if it is also wrong, the same judgement
    _primed_weather_line makes about a stale forecast."""
    today = _broadcast_day_name()
    plan = _load_plan(today)
    if not plan or plan.get("for_day") != today:
        return None
    if not _plan_is_current(plan):
        return None
    return (plan.get("lines") or {}).get(plan_key(kind, *parts))


def _plan_is_current(plan: dict) -> bool:
    """Was this plan built for THIS week's instance of its day? A file named
    for a weekday is reused every seven days, so without this a plan nobody
    rebuilt would quietly come back a week later announcing the wrong
    programmes."""
    try:
        built = datetime.fromisoformat(plan.get("built_at") or "")
    except (TypeError, ValueError):
        return False
    return (datetime.now() - built).total_seconds() < 48 * 3600


def plan_info() -> dict:
    """What the stored plan covers, for the settings panel."""
    today = _broadcast_day_name()
    plan = _load_plan(today)
    lines = plan.get("lines") or {}
    kinds: Dict[str, int] = {}
    for k in lines:
        kinds[k.split("|", 1)[0]] = kinds.get(k.split("|", 1)[0], 0) + 1
    return {"for_day": plan.get("for_day") or today, "built_at": plan.get("built_at"),
            "lines": len(lines), "by_kind": kinds,
            "live": bool(plan and plan.get("for_day") == today and _plan_is_current(plan))}


def _broadcast_day_name(now: Optional[datetime] = None) -> str:
    """Which day's running order is on air. Before ~05:00 that is still
    YESTERDAY's broadcast day — the after-midnight tail of the evening that
    just finished. Getting this wrong is how every continuity surface on the
    station once read a full day out (see direct_playout._todays_slots_now_idx);
    a plan filed under the wrong day is simply never used."""
    now = now or datetime.now()
    if now.hour < 5:
        now = now - timedelta(days=1)
    return now.strftime("%A").lower()


# --------------------------------------------------------------- when it may run
def _in_night_window(cfg: dict, now: Optional[datetime] = None) -> bool:
    try:
        import transcode_queue
        return transcode_queue._in_night_window(cfg, now)
    except Exception:  # noqa: BLE001
        return False


def _load_average() -> Optional[float]:
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return None


def may_run_now(cfg: Optional[dict] = None, now: Optional[datetime] = None) -> Tuple[bool, str]:
    """(allowed, why) — whether a priming pass may START right now."""
    cfg = cfg or load_config()
    if not cfg.get("enabled", False):
        return False, "disabled in settings"
    if _in_night_window(cfg, now):
        return True, "overnight window"
    if not cfg.get("run_when_idle", False):
        return False, "outside the overnight window"
    la = _load_average()
    if la is None:
        return False, "load average unavailable"
    cap = float(cfg.get("max_load", 1.0))
    if la < cap:
        return True, f"load {la:.2f} is below {cap:.2f}"
    return False, f"load {la:.2f} is above {cap:.2f}"


def _window_deadline(cfg: dict, now: Optional[datetime] = None) -> Optional[float]:
    """time.monotonic() after which the pass must stop, so it is finished
    before the station opens. None outside the overnight window (the load gate
    is the control there, and it is re-checked per line)."""
    now = now or datetime.now()
    if not _in_night_window(cfg, now):
        return None
    try:
        end_h = int(cfg.get("night_end_hour", 6)) % 24
    except (TypeError, ValueError):
        return None
    end = now.replace(hour=end_h, minute=0, second=0, microsecond=0)
    if end <= now:
        end = end + timedelta(days=1)
    margin = max(0, int(cfg.get("stop_before_window_end_minutes", 20))) * 60
    return time.monotonic() + max(60.0, (end - now).total_seconds() - margin)


# ------------------------------------------------------------- building the plan
def _lineup_count(cfg: dict, key: str, default: int) -> int:
    """How many programmes a line-up names, read from the LIVE advert rules so
    the plan builds the same set the junction will ask for. The 2026-07-29 bug
    this guards against is in _junction_step_count's docstring: the primer
    defaulted to 3 while the sequence asked for 2, so nothing ever matched."""
    try:
        from direct_playout import _load_advert_rules
        v = int((_load_advert_rules() or {}).get(key, default))
        return max(2, min(4, v))
    except Exception:  # noqa: BLE001
        return max(2, min(4, int(cfg.get("lineup_count", default))))


def _slot_minutes(slot: dict) -> int:
    try:
        h, m = (int(x) for x in str(slot.get("time") or "0:0").split(":")[:2])
        return h * 60 + m
    except (ValueError, TypeError):
        return 0


def build_plan(player, cfg: Optional[dict] = None,
               day: Optional[str] = None) -> List[Tuple[str, Any, Optional[datetime]]]:
    """Decide every continuity line the next broadcast day will want.

    Returns [(plan_key, text_or_lines, airs_at)] in the order they will be
    WANTED, so a budget that runs out costs the end of the day rather than a
    random half. `airs_at` is when the line will be SPOKEN — the voice is
    resolved against it, because a shift rota makes the voice part of the
    cache key. See _synthesise.

    `player` is the live DirectPlayer — the schedule is read through its
    `_live_day_slots`/`_upcoming_programme_slots` rather than reimplemented
    here, because the broadcast-day wrap is already reimplemented in five
    places on this station and a sixth copy is how they drift apart."""
    cfg = cfg or load_config()
    day = day or _next_day_name(_broadcast_day_name())
    from playout.continuity_script import (ident_vo_line, coming_up_next_line,
                                           now_next_line, tomorrow_lines,
                                           evening_promo_lines, closedown_line,
                                           daypart_phrase)
    from title_utils import clean_title

    slots = player._live_day_slots(day)
    prog_types = getattr(player, "_PROG_TYPES", ("program", "programme", "film"))
    steps = _junction_steps()
    out: List[Tuple[str, Any, Optional[datetime]]] = []
    seen: set = set()

    # Where the broadcast day crosses midnight. Everything before the day's
    # first slot is its after-midnight TAIL, which airs on the NEXT calendar
    # date — and the presenter rota can be restricted to weekdays, so a tail
    # slot dated to the wrong day would resolve the wrong announcer.
    head_start = _slot_minutes(slots[0]) if slots else 0

    def add(key: str, value: Any, airs_at: Optional[str]) -> None:
        if value and key not in seen:
            seen.add(key)
            on = day
            if airs_at and _slot_minutes({"time": airs_at}) < head_start:
                on = _next_day_name(day)
            out.append((key, value, _plan_datetime(on, airs_at)))

    programmes = [(i, s) for i, s in enumerate(slots)
                  if s.get("type") in prog_types and s.get("title")]

    # --- pass 1: the line spoken as each programme starts -------------------
    # This is THE critical-path line — it is built at the junction itself, with
    # a holder already on screen, which is where the 45s and 80s waits came
    # from. Everything else here is a bonus, so it is laid down first: a budget
    # that runs out then costs the extras, not the end of the day.
    for _i, s in programmes:
        # CLEANED, because that is the form the live primers are handed —
        # _next_programme_title cleans before calling _prime_ident_vo_async,
        # and a plan keyed on the raw slot title would miss every time (the
        # 2026-07-29 cleaned/raw mismatch; see _build_ident_vo_step).
        clean = clean_title(s.get("title")) or s.get("title")
        # The greeting ("Good evening") has to be the hour it AIRS, not 3am.
        add(plan_key("ident_vo", clean), ident_vo_line(clean, hour=_slot_minutes(s) // 60), s.get("time"))

    # --- pass 2: the "coming up later" slides, one set per junction ---------
    # Two to four narrated slides at EVERY programme junction — by volume, the
    # largest thing the synthesiser is asked for, and the source of most of the
    # dropped lines on 2026-11-19.
    #
    # Keyed on the FIRST programme the set names, not on the junction it plays
    # at. The junction reaches this from two different anchors — the primer
    # from the incoming programme's index, the live fallback from whatever slot
    # the wall clock is in — which is why _junction_slides_keys has to accept
    # more than one key. Both compute the same `upcoming` list, so its head is
    # the one thing they always agree on.
    cu = steps.get("coming_up")
    if cu is not None:
        count = max(2, min(4, int(cu.get("count") or 3)))
        for i, _s in programmes:
            upcoming = player._upcoming_programme_slots(slots, i, count)
            if not upcoming:
                continue
            pairs = [(u.get("title"), u.get("time") or "") for u in upcoming]
            # The round-up says "later this evening"/"this afternoon" — which
            # has to be the daypart of the moment it AIRS, not of 3am when this
            # runs. It airs in the junction just before the first programme it
            # names, so that slot's hour is the right one.
            part = daypart_phrase(_slot_minutes(upcoming[0]) // 60)
            lines = [_retime_daypart(ln, part) for ln in
                     evening_promo_lines(pairs, final=player._lineup_complete(slots, i, upcoming))]
            add(plan_key("coming_up", upcoming[0].get("time"),
                         upcoming[0].get("title")), lines, upcoming[0].get("time"))

    # --- pass 3: the steps that only appear if the sequence asks for them ---
    # A line nobody will play is the most expensive thing on this box: it costs
    # a minute of the one serial resource and buys nothing. So the kinds that
    # belong to an optional junction step are planned only when that step is
    # actually in the assigned sequence.
    if "now_next" in steps:
        for i, s in programmes:
            nxt = player._upcoming_programme_slots(slots, i, 1)
            if nxt:
                add(plan_key("now_next", s.get("title"), nxt[0].get("title")),
                    now_next_line(s.get("title"), nxt[0].get("title") or "",
                                  nxt[0].get("time") or ""), nxt[0].get("time"))
    if not steps:
        # No programme_junction sequence is assigned, so the plain closing
        # ident path runs instead and _prime_vo_async's line is what airs.
        for _i, s in programmes:
            clean = clean_title(s.get("title")) or s.get("title")
            add(plan_key("coming_up_next", clean), coming_up_next_line(clean),
                s.get("time"))

    # --- the evening round-up, one per scheduled break in the window --------
    try:
        from direct_playout import _load_advert_rules
        rules = _load_advert_rules() or {}
    except Exception:  # noqa: BLE001
        rules = {}
    if rules.get("evening_promo_enabled", True):
        start = _slot_minutes({"time": rules.get("evening_promo_start", "17:00")})
        end = _slot_minutes({"time": rules.get("evening_promo_end", "21:30")})
        count = _lineup_count(cfg, "evening_promo_count", 3)
        for i, s in enumerate(slots):
            if s.get("type") not in ("adverts", "advert"):
                continue
            mins = _slot_minutes(s)
            in_window = (start <= mins < end) if start <= end else (mins >= start or mins < end)
            if not in_window:
                continue
            upcoming = player._upcoming_programme_slots(slots, i, count)
            if len(upcoming) < 2:
                continue
            pairs = [(u.get("title"), u.get("time") or "") for u in upcoming]
            part = daypart_phrase(mins // 60)
            lines = [_retime_daypart(ln, part) for ln in
                     evening_promo_lines(pairs, final=player._lineup_complete(slots, i, upcoming))]
            add(plan_key("evening_promo", s.get("time")), lines, s.get("time"))

    # --- "on tomorrow" and the sign-off, once each --------------------------
    # "Tomorrow" from the point of view of the day being PLANNED, which is
    # itself tomorrow — so this is the day after next.
    after = _next_day_name(day)
    t_count = _tomorrow_count(player, cfg)
    t_slots = player._upcoming_programme_slots(player._live_day_slots(after), -1, t_count)
    if t_slots:
        if "on_tomorrow" in steps or not steps:
            # Built ONCE and reused by every junction that day (keyed on the
            # day, see _build_tomorrow_step), so the voice it is made in is
            # whichever shift the DAY'S FIRST junction falls in — not the one
            # on at any particular later junction. That first programme's time
            # is therefore the honest answer for the rota.
            add(plan_key("tomorrow", after, t_count),
                tomorrow_lines([(u.get("title"), u.get("time") or "") for u in t_slots]),
                (programmes[0][1].get("time") if programmes else None))
        # The sign-off is keyed by _prime_closedown_async on the CALENDAR day
        # it runs — `datetime.now().strftime("%A")` — and a sign-off at 00:55
        # belongs to this broadcast day but to the NEXT calendar one. Keying it
        # under `day` would file Friday's sign-off where nothing ever looks.
        cd = next((x for x in slots if x.get("type") == "closedown"), None)
        if cd:
            after_midnight = (bool(slots)
                              and _slot_minutes(cd) < _slot_minutes(slots[0]))
            cd_day = _next_day_name(day) if after_midnight else day
            out.append((plan_key("closedown", cd_day),
                        closedown_line(t_slots[0].get("title"), t_slots[0].get("time")),
                        _plan_datetime(cd_day, cd.get("time"))))
    return out


def _junction_steps() -> Dict[str, dict]:
    """The programme_junction sequence's steps, by type.

    Empty when no sequence is assigned — which is itself meaningful: the plain
    closing-ident path runs instead, and a different line is what airs. Read
    live rather than assumed, for the reason _junction_step_count exists: a
    primer that guesses a count the sequence does not ask for builds a set
    nothing will ever look up."""
    try:
        import saved_sequences
        seq = saved_sequences.sequence_for_moment("programme_junction") or {}
        return {st.get("type"): st for st in (seq.get("steps") or []) if st.get("type")}
    except Exception:  # noqa: BLE001
        return {}


def _retime_daypart(line: str, part: str) -> str:
    """Rewrite a round-up's "later <daypart>" to the daypart it will AIR in.

    The phrasings are built from daypart_phrase() at generation time; generated
    at 3am, every one of them would say "through the night" and then be spoken
    at seven in the evening. Substituting is safer than threading an hour
    through four pool functions used by live code as well."""
    import re
    for other in ("through the night", "this morning", "this lunchtime",
                  "this afternoon", "this early evening", "this evening"):
        if other == part:
            continue
        line = re.sub(re.escape(other), part, line)
    return line


_DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday",
              "saturday", "sunday"]


def _plan_datetime(day: str, hhmm: Optional[str]) -> Optional[datetime]:
    """The actual moment a line scheduled at `hhmm` on `day` will be spoken.

    A real datetime rather than an hour, because the shift rota can be
    restricted to particular weekdays as well as hours (see
    voiceover_config.active_shift) — asking "whose shift is 19:00" without
    saying which day would pick the wrong presenter on a rota that has one."""
    if not hhmm:
        return None
    try:
        h, m = (int(x) for x in str(hhmm).split(":")[:2])
    except (ValueError, TypeError):
        return None
    base = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    for ahead in range(8):
        d = base + timedelta(days=ahead)
        if d.strftime("%A").lower() == day:
            return d.replace(hour=h % 24, minute=m % 60)
    return None


def _next_day_name(day: str) -> str:
    try:
        return _DAY_NAMES[(_DAY_NAMES.index(day) + 1) % 7]
    except ValueError:
        return _DAY_NAMES[0]


def _tomorrow_count(player, cfg: dict) -> int:
    """The count the programme_junction's "on tomorrow" step actually asks for
    — read from the sequence, exactly as the live primer does."""
    try:
        return max(2, min(4, int(player._junction_step_count("on_tomorrow", 3))))
    except Exception:  # noqa: BLE001
        return _lineup_count(cfg, "tomorrow_count", 3)


# -------------------------------------------------------------- the pass itself
def _wait_while_busy(busy_when: Optional[Callable[[], bool]]) -> None:
    """Hold off while a junction is building — the same yield transcode_queue
    and subtitle_queue take, and bounded the same way so a junction that never
    finishes cannot park this for the life of the process."""
    if not busy_when:
        return
    waited = 0.0
    while waited < _BUSY_YIELD_MAX_SECS:
        try:
            if not busy_when():
                return
        except Exception:  # noqa: BLE001
            return
        time.sleep(2.0)
        waited += 2.0


def _nothing_on_air(player) -> bool:
    """True when no programme is on air — closedown, or the overnight hold.

    `_current_programme` is cleared by the closedown path and only ever set by
    a programme slot, so it is the station's own answer to this question rather
    than a second one invented here."""
    try:
        player = getattr(player, "_live_player", player)     # see _player_for
        return getattr(player, "_current_programme", None) is None
    except Exception:  # noqa: BLE001
        return False


def run_once(player, busy_when: Optional[Callable[[], bool]] = None,
             force: bool = False) -> Dict[str, Any]:
    """Build and synthesise the plan for the next broadcast day.

    `force` skips the overnight/load gate (the panel's "Prime now" button) but
    never the junction yield and never the per-line checks — nothing here is
    allowed in front of the picture."""
    cfg = load_config()
    if not _worker_lock.acquire(blocking=False):
        return {"ok": False, "reason": "already running"}
    started = time.monotonic()
    boosted = False
    try:
        if not force:
            allowed, why = may_run_now(cfg)
            if not allowed:
                return {"ok": False, "reason": "not now", "detail": why}
        if player is None:
            return {"ok": False, "reason": "no player"}
        # The day AFTER the one on air — which at 2am is today's calendar day,
        # not tomorrow's. Taking a plain now+1 here would plan Sunday while
        # Saturday was still hours from starting, and Saturday would never be
        # primed at all. See _broadcast_day_name.
        day = _next_day_name(_broadcast_day_name())
        try:
            items = build_plan(player, cfg, day)
        except Exception as e:  # noqa: BLE001
            logger.exception("TTS prime: could not work out tomorrow's lines")
            _save_status({"running": False, "last_error": f"plan failed: {e}"})
            return {"ok": False, "reason": "plan failed", "error": str(e)}
        if not items:
            _save_status({"running": False, "last_run": _now_iso(),
                          "last_run_for": day, "last_error": None})
            return {"ok": True, "reason": "nothing scheduled for tomorrow", "lines": 0}

        # Keep what a previous pass already decided for this same day.
        #
        # Not an optimisation — a correctness requirement. The phrasing pools
        # are random per call, so build_plan is a DIFFERENT 140 lines every
        # time it runs, and the worker wakes every `check_interval_minutes`
        # inside the window. Without this the second pass of the night would
        # throw away the first pass's work and spend the rest of the window
        # re-synthesising lines it had already made, and the plan the morning
        # inherited would be whichever pass happened to finish last.
        prior = _load_plan(day)
        keep = (prior.get("lines") or {}) if (prior.get("for_day") == day
                                              and _plan_is_current(prior)) else {}
        if keep:
            items = [(k, keep.get(k, v), w) for k, v, w in items]

        budget = max(1, int(cfg.get("lines_budget", 200)))
        deadline = None if force else _window_deadline(cfg)
        _save_status({"running": True, "last_error": None})
        logger.info("TTS prime: %d line(s) planned for %s", sum(
            len(v) if isinstance(v, list) else 1 for _k, v, _w in items), day)

        # Lift the playout core reservation — closedown only, and only while
        # nothing is actually on air. See the module docstring.
        if (cfg.get("lift_core_cap", True) and not force
                and _in_night_window(cfg) and _nothing_on_air(player)):
            boosted = _set_core_boost(True)

        # Start from what is already planned and already spoken, so a pass cut
        # short by the budget or the closing window ADDS to the plan rather
        # than replacing it with however far it happened to get.
        # ...but only the keys this plan still wants. A slot the operator moved
        # or removed since the last pass would otherwise leave its line in the
        # file for ever, never looked up and never cleaned out.
        wanted = {k for k, _v, _w in items}
        lines: Dict[str, Any] = {k: v for k, v in keep.items() if k in wanted}
        made = cached = 0
        for key, value, airs_at in items:
            if made + cached >= budget:
                logger.info("TTS prime: budget of %d lines reached — stopping", budget)
                break
            if deadline is not None and time.monotonic() > deadline:
                logger.info("TTS prime: overnight window is closing — stopping")
                break
            if not force and not load_config().get("enabled", False):
                break
            # Anything on air again? Give the cores straight back and stop:
            # a programme starting is precisely the state this must not be in.
            if boosted and not _nothing_on_air(player):
                logger.info("TTS prime: something is on air again — restoring the "
                            "playout core reservation and standing down")
                _set_core_boost(False)
                boosted = False
                break
            _wait_while_busy(busy_when)
            texts = value if isinstance(value, list) else [value]
            ok = True
            for text in texts:
                got, was_cold = _synthesise(text, key.split("|", 1)[0], airs_at)
                if not got:
                    ok = False
                    break
                if was_cold:
                    made += 1
                else:
                    cached += 1
            if ok:
                lines[key] = value
        if boosted:
            _set_core_boost(False)
            boosted = False

        plan = {"for_day": day, "built_at": _now_iso(), "lines": lines}
        try:
            p = _plan_path(day)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(plan, indent=2, ensure_ascii=False))
            os.replace(tmp, p)
        except Exception as e:  # noqa: BLE001
            logger.warning("TTS prime: could not save the plan: %s", e)
        secs = time.monotonic() - started
        _save_status({"running": False, "last_run": _now_iso(), "last_run_for": day,
                      "last_synthesised": made, "last_cached": cached,
                      "last_seconds": int(secs), "planned_lines": len(lines),
                      "last_error": None})
        logger.info("TTS prime: %s ready — %d line(s) synthesised, %d already cached, "
                    "%d slot(s) planned, in %.0f min",
                    day, made, cached, len(lines), secs / 60.0)
        return {"ok": True, "day": day, "synthesised": made, "cached": cached,
                "planned": len(lines), "minutes": round(secs / 60.0, 1)}
    finally:
        if boosted:
            _set_core_boost(False)
        _worker_lock.release()


def _synthesise(text: str, slot: str, when: Optional[datetime]) -> Tuple[bool, bool]:
    """(got_audio, was_cold) for one line, at BACKGROUND priority.

    `when` is the moment the line will actually be SPOKEN, and it is not
    optional dressing. The TTS cache key includes the voice and the speaking
    rate, and this station runs a presenter shift rota — Emma 09:31-23:30,
    George overnight. A pass running at 3am resolving "whose shift is it now"
    would synthesise the whole day in George's voice, and every one of those
    140 lines would miss at the junction that wanted Emma: a wasted night AND
    a plan that achieves nothing. So the shift is resolved for the airing time,
    which is why `resolve_voice_audio` (always "now") is deliberately NOT used
    here — the TTS object is built directly instead, through the same
    active_voice/active_speaking_rate helpers the live path uses.

    Background priority is not a detail either: this is the most speculative
    work on the station, and if a junction asks for the synthesiser while a
    night pass is queued, the junction must win — see PRIORITY_ON_AIR."""
    try:
        import voiceover_config
        from continuity_tts import (ContinuityTTS, synthesis_priority,
                                    voice_slot, PRIORITY_BACKGROUND)
        cfg = voiceover_config.load_voiceover_config()
        voice = voiceover_config.active_voice(cfg, when)
        tts = ContinuityTTS(tts_provider=cfg.get("provider", "kokoro"), voice=voice,
                            speaking_rate=voiceover_config.active_speaking_rate(cfg, when),
                            style=voiceover_config.style_of(cfg, voice))
        was_cached = tts._get_cached_file(text) is not None
        with synthesis_priority(PRIORITY_BACKGROUND), voice_slot(slot):
            got = tts.generate_from_text(text)
        return (got is not None), (not was_cached)
    except Exception:  # noqa: BLE001
        logger.exception("TTS prime: could not synthesise a line")
        return False, False


def _set_core_boost(on: bool) -> bool:
    try:
        import continuity_tts
        return continuity_tts.use_all_cores(on)
    except Exception:  # noqa: BLE001
        logger.debug("TTS prime: could not change the core cap", exc_info=True)
        return False


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def status() -> Dict[str, Any]:
    """Everything the settings panel needs in one call."""
    cfg = load_config()
    allowed, why = may_run_now(cfg)
    la = _load_average()
    return {"config": cfg, "status": load_status(), "plan": plan_info(),
            "may_run_now": allowed, "gate": why,
            "load": round(la, 2) if la is not None else None}


def _player_for(player, number: int):
    """`player` as build_plan needs it, reading channel `number`'s schedule. A
    shallow copy: the live player keeps its own scheduler and is not touched."""
    import channels
    if player is None or number == channels.current_number():
        return player
    from scheduler import ScheduleManager
    view = copy.copy(player)
    view._scheduler = ScheduleManager(str(channels.config_path("schedule.json", number)))
    view._channel_number = number
    view._live_player = player      # what is on air is asked of the real one
    return view


def run_all(player, busy_when: Optional[Callable[[], bool]] = None) -> List[Dict[str, Any]]:
    """One pass for EVERY channel, the one on air first. Only that one used to
    be done, so changing channel next day met a week-old plan and every line
    was made at the junction. One channel failing doesn't cost the others."""
    try:
        import channels
        on_air = channels.current_number()
        numbers = [on_air] + [c["number"] for c in channels.load()["channels"]
                              if c["number"] != on_air]
        import internet_tv
        numbers = [n for n in numbers if not internet_tv.on(n)]     # nobody speaks on those
    except Exception:  # noqa: BLE001 - an unconfigured station has one channel
        return [run_once(player, busy_when)]
    out = []
    for n in numbers:
        try:
            with channels.scoped(n):
                if load_config().get("enabled", False):
                    out.append(run_once(_player_for(player, n), busy_when))
        except Exception:  # noqa: BLE001
            logger.exception("TTS prime: channel %s failed", n)
    return out


def start_worker(player=None, busy_when: Optional[Callable[[], bool]] = None) -> threading.Thread:
    """Background daemon thread. Wakes on the configured interval, runs at most
    one pass, sleeps again. All the pacing lives in run_once."""

    def loop():
        while True:
            try:
                if load_config().get("enabled", False):
                    run_all(player() if callable(player) else player, busy_when)
            except Exception:  # noqa: BLE001
                logger.exception("TTS prime worker error")
                _save_status({"running": False,
                              "last_error": "Worker crashed — see server log"})
            cfg = load_config()
            _wake_event.clear()
            _wake_event.wait(max(60, int(cfg.get("check_interval_minutes", 30)) * 60))

    t = threading.Thread(target=loop, daemon=True, name="tts-prime-worker")
    t.start()
    logger.info("Overnight continuity priming %s",
                "enabled" if load_config().get("enabled") else "idle — disabled in settings")
    return t
