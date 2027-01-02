"""Nightly automatic schedule refresh.

config/schedule.json is a weekly TEMPLATE keyed by weekday name, looped
forever — left alone, "Wednesday" would play the exact same lineup every
single week indefinitely. This module, when enabled, regenerates just the
weekday that most recently finished airing once a night, so by the time that
weekday comes back around next week it has a freshly generated running order
(different episode picks, different advert/promo rotation) instead of a
stale rerun of last week's build.

Runs as a background thread inside app.py's process — no cron/systemd timer
needed, so it can be toggled straight from the web UI.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path("config/auto_generate_config.json")

def _resolved_config_path() -> Path:
    """Auto-generate settings for this channel, falling back to the shared file.

    Resolved per CALL, not cached at import: a channel change moves the file,
    and a constant captured at startup would pin the station to whichever
    channel happened to boot first. See channels.config_path."""
    try:
        import channels
        return Path(channels.config_path("auto_generate_config.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _CONFIG_PATH


def _write_config_path() -> Path:
    """Where a SAVE goes. Reads fall back to the shared file; a write must not,
    or editing one channel would overwrite another's. See
    channels.config_write_path."""
    try:
        import channels
        return Path(channels.config_write_path("auto_generate_config.json"))
    except Exception:  # noqa: BLE001
        return _CONFIG_PATH


_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

_DEFAULTS = {
    "enabled": False,
    # 24h clock, local time. 04:00 sits deep in the overnight closedown
    # window for every schedule this generator builds (closedown runs from
    # whenever programming ends through to the next day's start hour), so a
    # regeneration triggered here never lands mid-programme.
    "run_hour": 4,
    # Matches the manual "Generate Weekly Schedule" form's own defaults
    # (static/script.js) — the nightly job has no browser session to read
    # settings from, so it uses the same defaults a user would see there.
    # start_hour/end_hour are the DEFAULT broadcast window; per_day_hours
    # overrides it for specific weekdays (e.g. an earlier weekend start) so
    # the channel can open at different times each day. Shape:
    # {"saturday": {"start": 6, "end": 24}, ...}. Days absent fall back to
    # start_hour/end_hour.
    "start_hour": 7,
    "end_hour": 24,
    "per_day_hours": {},
    # Don't reuse a title the station has put out within this many days. 0 is
    # off. The day/week rules inside the generator start afresh on every
    # rebuild and never applied to films at all, so without this a few
    # rebuilds over a few days can keep landing on the same film. See
    # recent_airings.py.
    "avoid_repeat_days": 14,
    "film_ratio": 0.5,
    "program_ratio": 0.5,
    # Films made in this year or later wait until nine o'clock, whatever their
    # certificate, so the daytime keeps to the station's period. 0 is off.
    "modern_films_from": 0,
    # Leave out what another channel on this Pi is showing the same day: the same
    # film, and any other episode of the same show. See
    # schedule_generator._other_channels_day.
    "avoid_other_channels": False,
    # Optional genre mix WITHIN the programmes share, e.g.
    # {"comedy": 0.5, "drama": 0.3, "documentary": 0.2}. Empty = pick freely.
    "genre_distribution": {},
    # Same idea, WITHIN the films share, e.g. {"action": 0.4, "horror": 0.2}.
    "film_genre_distribution": {},
    # Only schedule H.264 ("copy-ready") content — skip XviD/HEVC/etc. that
    # would need a slow full re-encode (and can block a cold rebuild from
    # going live). See codec_cache / schedule_generator.copy_ready_only.
    "copy_ready_only": False,
    # "YYYY-MM-DD" the nightly job last actually ran — guards against firing
    # more than once inside the same day's trigger window (the loop polls
    # every few minutes, not once an hour on the dot).
    "last_run_date": None,
    "last_run_day": None,     # which weekday name it regenerated
    "last_run_status": None,  # "ok" | "error" | None
}


def load_auto_generate_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        data = json.loads(_resolved_config_path().read_text())
        for k in _DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return cfg


def save_auto_generate_config(patch: dict) -> dict:
    cfg = load_auto_generate_config()
    for k, v in patch.items():
        if k in _DEFAULTS:
            cfg[k] = v
    _write(cfg)
    return cfg


def _write(cfg: dict) -> None:
    _write_config_path().parent.mkdir(parents=True, exist_ok=True)
    _write_config_path().write_text(json.dumps(cfg, indent=2))


def per_day_hours_tuples(cfg: dict) -> dict:
    """Turn the config's {"saturday": {"start": 6, "end": 24}} into the
    generator's {"saturday": (6, 24)} form, dropping malformed entries."""
    out = {}
    for day, v in (cfg.get("per_day_hours") or {}).items():
        try:
            out[day] = (int(v["start"]), int(v["end"]))
        except (KeyError, TypeError, ValueError):
            continue
    return out


# Slot types whose media comes from a library source — the ones whose absence
# means a rebuild would be drawing from thin air. Mirrors
# TVScheduleGenerator._RECONCILE_PROG_TYPES.
_PROG_TYPES = ("programs", "program", "programme", "films", "film")


def _unavailable_sources(media_scanner, slots) -> list:
    """Names of the media sources `slots` were built from that cannot be read
    right now.

    Asked of the OUTGOING version of the day, because that is the evidence of
    what this day is actually made of: if last week's Tuesday was half films,
    then the films source being down means a rebuilt Tuesday cannot be the same
    programme of television, whatever the generator manages to assemble
    instead.

    Stats the share directly rather than going through the scanner's memo —
    this decision is made once a night and wants the truth, not a cached
    answer up to a minute old."""
    import duration_cache
    names = {s.get("source") for s in (slots or [])
             if s.get("type") in _PROG_TYPES and s.get("source")}
    configured = getattr(media_scanner, "sources", None) or {}
    bad = []
    for name in sorted(names):
        src = configured.get(name)
        if not src or not src.get("enabled", True):
            # Not configured, or deliberately switched off: its absence is a
            # decision somebody made, not a fault to refuse a rebuild over.
            continue
        if not duration_cache.path_readable(src.get("path") or ""):
            bad.append(name)
    return bad


# The nightly rebuild makes the day this many times and keeps the best (see
# day_score). It starts no further try once this long would be passed.
NIGHTLY_TRIES = 5
_TRIES_SECS = 480


def _best_build(build, tries: int, day: str):
    """The slots of the best of `tries` builds. `build()` -> (generator, slots).

    A build moves the channel's bookmarks and its record of recent airings on
    as it goes, so each try starts from the files as they were, and they are
    left as the kept one made them."""
    if tries <= 1:
        return build()[1]
    import day_score
    import recent_airings
    import series_info
    import series_library
    files = [recent_airings._path(), series_info._progress_path()]

    def read():
        return {p: p.read_bytes() if p.exists() else None for p in files}

    def put_back(state):
        for p, data in state.items():
            if data is None:
                p.unlink(missing_ok=True)
            else:
                p.write_bytes(data)
        recent_airings.reread()

    start, best, began, made = read(), None, time.monotonic(), 0
    try:
        for n in range(1, tries + 1):
            put_back(start)
            try:
                with series_library.airings_held() as airings:
                    generator, slots = build()
                made = n
                if slots:
                    found = day_score.faults(generator, slots)
                    points = day_score.score(found)
                    if best is None or points < best[0]:
                        best = (points, found, slots, read(), airings, n)
                    if points == 0:
                        break
            except Exception:  # noqa: BLE001 — a day in hand is worth more than another try
                if best is None:
                    raise
                logger.exception("Auto-generate: try %d of %s failed; keeping the best so far", n, day)
                break
            spent = time.monotonic() - began
            if spent + spent / n > _TRIES_SECS:
                break
    finally:
        put_back(best[3] if best else start)
    if best is None:
        return []
    for airing in best[4]:
        series_library.record_airing(*airing)
    logger.info("Auto-generate: %s made %d time(s) in %d s, kept number %d: %s", day, made,
                time.monotonic() - began, best[5], best[1])
    return best[2]


def regenerate_day(media_scanner, scheduler, cfg: dict, day: str, tries: int = 1) -> Optional[str]:
    """Regenerate ONE weekday's schedule from the auto-generate settings and save
    it in place — updates both the in-memory scheduler and schedule.json, so it
    takes effect live without a restart. Returns the day on success, or None on
    failure (the existing schedule for that day is left untouched). Shared by the
    nightly refresh and the Auto-Generate tab's "regenerate this day" button.

    Regenerating a day INVALIDATES THE DAY AFTER IT. The next day opens with a
    closedown block sized to cover this day's overrun (see min_start below), and
    a rebuild draws a fresh random tail — so the cover the next day was built
    against is now the wrong length. The nightly path is safe because it rebuilds
    YESTERDAY (regenerate_yesterday): each weekday is rebuilt the morning after
    it airs, which is always after its own predecessor was rebuilt, so the ring
    stays consistent. A manual mid-week regenerate has no such ordering — it
    leaves the following day listing programmes in a window where the rebuilt day
    is still airing, and direct_playout.run() silently skips them."""
    from schedule_generator import TVScheduleGenerator
    if day not in _DAYS:
        logger.error("Auto-generate: unknown day %r", day)
        return None
    try:
        # REFUSE TO REBUILD A DAY WHOSE LIBRARY IS NOT THERE. A stale schedule
        # is a rerun; a schedule generated against a dead mount is a dead
        # evening — and because this runs at 04:00 and keys by weekday, it
        # overwrites the only copy of a day that was working. Between
        # 2026-11-04 and 11-10 this ran six times with both library sources
        # invisible and said nothing louder than an INFO, replacing six good
        # days with compressed ghosts. The alarm this needed is below.
        outgoing_slots = scheduler.get_weekly_day(day) or []
        dead = _unavailable_sources(media_scanner, outgoing_slots)
        if dead:
            logger.error(
                "Auto-generate: REFUSING to rebuild %s — media source(s) %s cannot be "
                "read, and %s is built from them. Keeping the existing schedule, which "
                "at least lists real programmes. Check the NAS mounts; once they are "
                "back, regenerate this day from the Auto-Generate tab.",
                day, ", ".join(repr(d) for d in dead), day)
            return None
        def new_generator():
            return TVScheduleGenerator(
                media_scanner,
                content_distribution={
                    "films": cfg.get("film_ratio", 0.5),
                    "programs": cfg.get("program_ratio", 0.5),
                },
                hours=(cfg.get("start_hour", 7), cfg.get("end_hour", 24)),
                avoid_repeat_days=cfg.get("avoid_repeat_days", 14),
                per_day_hours=per_day_hours_tuples(cfg),
                copy_ready_only=bool(cfg.get("copy_ready_only", False)),
                genre_distribution=cfg.get("genre_distribution") or {},
                film_genre_distribution=cfg.get("film_genre_distribution") or {},
            )
        # Don't schedule anything before the PRECEDING day's own real overrun
        # (its last programme, or its own trailing closedown) finishes — see
        # generate_day_schedule's min_start_min / _overrun_into_next_day.
        # Otherwise this day's own early hours can list something that will
        # just be silently skipped by direct_playout.run()'s day-rollover
        # logic, because yesterday is still legitimately airing then.
        prev_day = _DAYS[(_DAYS.index(day) - 1) % 7]
        prev_slots = scheduler.get_day_schedule(prev_day) or []
        min_start = new_generator()._overrun_into_next_day(prev_slots)
        # The other six days of the saved week are still going out, so their
        # episodes count against each series' weekly cadence — otherwise this
        # one day gets a fresh full quota and a 3x/week series ends up with six
        # airings. Same reason it must not repeat an episode already listed
        # elsewhere in the week.
        def build():
            generator = new_generator()
            generator.seed_week_from_schedule(
                {d: scheduler.get_day_schedule(d) or [] for d in _DAYS}, exclude_day=day)
            return generator, generator.generate_day_schedule(day, min_start_min=min_start)

        slots = _best_build(build, tries, day)
        if not slots:
            logger.warning("Auto-generate: %s produced no slots — leaving existing schedule untouched", day)
            return None
        # Archive the outgoing version first. This is the ONLY moment it still
        # exists — schedule.json is keyed by weekday, so once this write lands,
        # what went out last Tuesday is gone and catch-up has nothing to look
        # back at. Dated by the most recent past occurrence of this weekday,
        # which is the day that version actually aired on.
        try:
            import schedule_history, guide_config, channels
            from datetime import date as _date, timedelta as _td
            outgoing = outgoing_slots      # read before generating, above
            today = _date.today()
            back = (today.weekday() - _DAYS.index(day)) % 7 or 7
            # If that past date had a one-off schedule, THAT is what aired.
            _hit = scheduler.dated_for(day, on=today - _td(days=back))
            if _hit:
                outgoing = _hit[1].get("programs") or outgoing
            if outgoing:
                # The channel whose schedule is being REPLACED — which is the
                # one this call is scoped to, not whatever happens to be on
                # air. `scheduler` here is already that channel's manager (see
                # app._editing_scheduler), so filing the archive under
                # current_number() put one station's outgoing day into
                # another's history and lost it from its own. Only reachable
                # once a second channel exists, and now reachable nightly.
                schedule_history.record(channels.editing_number(), today - _td(days=back),
                                        outgoing, guide_config.history_days())
        except Exception:  # noqa: BLE001 — never let archiving stop a regenerate
            logger.debug("Could not archive %s before regenerating it", day, exc_info=True)
        if not scheduler.update_day_schedule(day, slots, weekly=True):
            logger.error("Auto-generate: failed to save regenerated %s schedule", day)
            return None
        logger.info("Auto-generate: refreshed %s's schedule (%d slots)", day, len(slots))
        return day
    except Exception:  # noqa: BLE001
        logger.exception("Auto-generate: regeneration crashed")
        return None


def regenerate_yesterday(media_scanner, scheduler, cfg: dict) -> Optional[str]:
    """Regenerate just the weekday that most recently finished airing: once
    Thursday has opened, Wednesday's list is over and due a refresh. Returns
    the day name regenerated, or None on failure (existing schedule for that
    day is left untouched)."""
    today_idx = datetime.now().weekday()  # Monday=0
    return regenerate_day(media_scanner, scheduler, cfg, _DAYS[(today_idx - 1) % 7],
                          tries=NIGHTLY_TRIES)


def _own_last_run_date(cfg: dict) -> Optional[str]:
    """`last_run_date` — but only when it is THIS channel's own.

    load_auto_generate_config FALLS BACK to the shared file, so a channel with
    no settings of its own reads the default channel's, including the date it
    last ran. Without this the first channel in the registry writes today's
    date to the shared file, and every channel still inheriting it then reads
    "already run today" and is skipped — for ever, because it never gets as far
    as the write that would fork it a config of its own.

    A date is only evidence about the channel it was written for. When the read
    path and the write path differ, this config belongs to somebody else and
    says nothing about whether THIS channel has run."""
    try:
        if _resolved_config_path() != _write_config_path():
            return None
    except Exception:  # noqa: BLE001 — an unreadable path means "don't trust it"
        return None
    return cfg.get("last_run_date")


_special_days_last: Dict[Any, float] = {}


def _special_days_pass(media_scanner, shared_scheduler, scheduler_for, number) -> None:
    """Put saved special days set to recur by themselves on air when their
    date comes within special_days.AUTO_LEAD_DAYS (see special_days.py).
    Hourly per channel at most — it is cheap when there's nothing to do, but a
    day that can't be built would otherwise log its error every five minutes.
    Independent of the nightly refresh's own on/off switch."""
    import time as _time
    if _time.time() - _special_days_last.get(number, 0) < 3600:
        return
    _special_days_last[number] = _time.time()
    try:
        import special_days
        from schedule_generator import TVScheduleGenerator
        sched = scheduler_for() if scheduler_for else shared_scheduler
        if not special_days.load(special_days.path_beside(sched.schedule_path))["days"]:
            return
        done = special_days.auto_apply(TVScheduleGenerator(media_scanner), sched)
        if done:
            logger.info("Special days put on air for channel %s: %s", number, ", ".join(done))
    except Exception:  # noqa: BLE001
        logger.exception("Special days: auto pass failed for channel %s", number)


_advert_check_last: Dict[Any, float] = {}


def _advert_check_pass(media_scanner, shared_scheduler, scheduler_for, number) -> None:
    """Hourly per channel: hold the coming days to the advert limit however they
    were made — by hand, or before the limit existed (see advert_check.py).
    Independent of the nightly refresh's own on/off switch."""
    if time.time() - _advert_check_last.get(number, 0) < 3600:
        return
    _advert_check_last[number] = time.time()
    try:
        import advert_check
        from schedule_generator import TVScheduleGenerator
        sched = scheduler_for() if scheduler_for else shared_scheduler
        advert_check.check_channel(TVScheduleGenerator(media_scanner), sched, number)
    except Exception:  # noqa: BLE001
        logger.exception("Advert check failed for channel %s", number)


# A failed refresh is tried again every half hour for this long, then left for
# the next night.
_RETRY_EVERY_SECS = 1800
_RETRY_FOR_SECS = 5400
_last_failure: dict = {}      # channel number -> when its refresh (first, last) failed


# It takes several minutes of hard work, which the picture shows. Left until the list had
# run out altogether, it began as its channel opened, with somebody watching: Channel 4's at
# four minutes past eight (2 January 2027). So an hour into the closedown is late enough,
# and one missed then waits for the television to be free, up to this hour.
_CLOSED_FOR_MINS = 60
_LATEST_HOUR = 22


def _list_is_over(sched, now) -> bool:
    """Nothing is left of last night's list but the rest of a closedown."""
    night = sched.last_night()
    if not night:
        return True
    try:
        import dated_schedules
        closed = dated_schedules.closes_at(sched.get_day_schedule(sched.get_day_name(night), on=night))
        return closed is not None and now.hour * 60 + now.minute - closed >= _CLOSED_FOR_MINS
    except Exception:  # noqa: BLE001 - then it is left to run out
        return False


def _being_watched() -> bool:
    import picture_guard
    return picture_guard.player is not None and picture_guard.showing()


def _nightly_pass(media_scanner, shared_scheduler, scheduler_for) -> None:
    """One sweep of EVERY channel, refreshing each that is due.

    Each channel is asked separately because every input is per channel: its
    own `enabled` and `run_hour`, its own settings, its own sources, its own
    schedule, and its own record of when it last ran. Before this the loop
    simply used whatever was on air, so a station with two channels refreshed
    one of them and left the other's week to go stale — the more so because the
    channel on air at 04:00 is usually the same one every night.

    A failure on one channel must not cost the others their refresh, so each is
    wrapped on its own."""
    import channels
    try:
        numbers = [c["number"] for c in channels.load()["channels"]]
    except Exception:  # noqa: BLE001 — an unconfigured station has exactly one
        numbers = [None]
    import internet_tv
    for number in numbers:
        if number is not None and internet_tv.on(number):
            continue                    # a live feed has no week
        try:
            # Scope EVERYTHING to this channel for the duration: the config
            # resolvers, the source subset the generator draws from
            # (TVScheduleGenerator._channel_sources passes channel=None, which
            # means "the channel this context is about"), and the archive.
            channels.set_editing(number)
            _special_days_pass(media_scanner, shared_scheduler, scheduler_for, number)
            _advert_check_pass(media_scanner, shared_scheduler, scheduler_for, number)
            cfg = load_auto_generate_config()
            if not cfg.get("enabled"):
                continue
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            if now.hour < int(cfg.get("run_hour", 4)):
                continue
            if _own_last_run_date(cfg) == today_str:
                continue
            first_failed, last_failed = _last_failure.get(number) or (now, None)
            if last_failed and (now - last_failed).total_seconds() < _RETRY_EVERY_SECS:
                continue
            # NOT the shared singleton. That one is pointed at whatever is ON
            # AIR and is the same object playout holds, so generating another
            # channel's day through it writes the result over the on-air
            # station's schedule — which is exactly what happened on
            # 2026-08-12 when the API path did it (07b6656). scheduler_for()
            # applies the reads-fall-back / writes-fork rule and hands back the
            # shared object only when the scoped channel IS the on-air one.
            sched = scheduler_for() if scheduler_for else shared_scheduler
            # Last night's list is left alone until it has run out and today's
            # is on air (25 December 2026): next week's was going in over
            # a list still being watched. `run_hour` is the earliest it can be.
            if not _list_is_over(sched, now):
                continue
            if now.hour < _LATEST_HOUR and _being_watched():
                continue
            logger.info("Auto-generate: nightly refresh triggered for channel %s", number)
            # Registered so the web UI's rebuild indicator shows it running.
            import rebuild_jobs
            with rebuild_jobs.track("nightly", channels.editing_number(), []) as t:
                day = regenerate_yesterday(media_scanner, sched, cfg)
                t.ok = bool(day)
                t.message = f"{day} refreshed" if day else "nightly refresh failed"
            # The date is what stops another go today, so a failure only sets
            # it once the retries are over. It used to be set regardless, and
            # one NAS hiccup at 04:00 repeated last week's day.
            if not day:
                _last_failure[number] = (first_failed, now)
                if (now - first_failed).total_seconds() < _RETRY_FOR_SECS:
                    cfg["last_run_status"] = "error"
                    _write(cfg)
                    logger.warning("Auto-generate: channel %s was not refreshed; trying again "
                                   "in %d minutes", number, _RETRY_EVERY_SECS // 60)
                    continue
                _last_failure.pop(number, None)
                logger.error("Auto-generate: channel %s was NOT refreshed tonight; last week's "
                             "day stands", number)
            else:
                _last_failure.pop(number, None)
                cfg["last_run_day"] = day
            cfg["last_run_date"] = today_str
            cfg["last_run_status"] = "ok" if day else "error"
            _write(cfg)
        except Exception:  # noqa: BLE001
            logger.exception("Auto-generate: nightly refresh failed for channel %s", number)
        finally:
            # Never leave this thread scoped to a channel — the next iteration
            # would inherit it, and so would anything else that runs here.
            channels.set_editing(None)


def start_auto_generate_loop(media_scanner, scheduler, check_interval_seconds: int = 300,
                             scheduler_for=None) -> threading.Thread:
    """Background daemon thread: every `check_interval_seconds`, refresh every
    channel whose nightly regeneration is due (enabled, past its run_hour, last
    night's list over, nothing being watched, not already run today). media_scanner is the app's shared singleton — reused
    rather than freshly constructed, same as the manual Generate Schedule
    endpoint does.

    `scheduler_for` is a callable returning the ScheduleManager for the channel
    currently scoped (app passes _editing_scheduler(for_write=True), the same
    call the manual editor and the regenerate-a-day route use). Left None, the
    shared scheduler is used for every channel — correct only on a
    single-channel station, and kept as the default so a caller that has not
    been updated behaves exactly as before rather than writing one channel's
    schedule over another's."""

    def loop():
        while True:
            try:
                _nightly_pass(media_scanner, scheduler, scheduler_for)
            except Exception:  # noqa: BLE001
                logger.exception("Auto-generate loop error")
            time.sleep(check_interval_seconds)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t
