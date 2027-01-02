import json
import logging
import math
import os
import random
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Dict, List, Tuple, Optional, Any
from collections import Counter, defaultdict

import channel_theme
import same_content

logger = logging.getLogger(__name__)


_ROOTS_CACHE: Dict[str, Any] = {"at": 0.0, "roots": []}


def _source_root_for(path: str) -> Optional[str]:
    """The configured media source folder that contains `path` (longest
    match), from config/media_sources.json; re-read at most once a minute."""
    import time as _t
    if _t.time() - _ROOTS_CACHE["at"] > 60:
        roots = []
        try:
            with open("config/media_sources.json") as f:
                for src in json.load(f).get("sources", []):
                    p = str((src or {}).get("path") or "").rstrip("/")
                    if p:
                        roots.append(p)
        except (OSError, ValueError):
            pass
        _ROOTS_CACHE.update(at=_t.time(), roots=sorted(roots, key=len, reverse=True))
    norm = path.replace("\\", "/")
    for r in _ROOTS_CACHE["roots"]:
        if norm == r or norm.startswith(r + "/"):
            return r
    return None

_RECURRING_SLOTS_PATH = Path("config/recurring_slots.json")

def _resolved_recurring_slots_path() -> Path:
    """Recurring slots for this channel, falling back to the shared file.

    Resolved per CALL, not cached at import: a channel change moves the file,
    and a constant captured at startup would pin the station to whichever
    channel happened to boot first. See channels.config_path."""
    try:
        import channels
        return Path(channels.config_path("recurring_slots.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _RECURRING_SLOTS_PATH


# Below this, leftover time before the next programme isn't worth a Rundown row —
# a few seconds of rounding between a slot's content and its junction is normal
# and playout absorbs it silently. Above it, real adverts go to air and the tab
# has to say so (see build_day_rundown's slack block).
_RUNDOWN_MIN_GAP_SECONDS = 45.0
# Below this a gap is adverts added to the break; at or above it (plus an ident)
# it is a filler programme — direct_playout._SLACK_MIN_SECS plus its margin.
_RUNDOWN_FILLER_MIN_SECONDS = 125.0


def load_recurring_slots() -> List[Dict[str, Any]]:
    """Fixed weekly time-anchors — e.g. a soap "shown 3 times a week at
    9pm" — a specific series pinned to specific days + a specific time,
    rather than landing wherever the random daypart mix happens to place it.

    Just the hand-written file. The Recurring Programmes tab reads and REWRITES
    this list wholesale, so it must not be given rules it didn't author — see
    effective_recurring_slots for the list the generator actually places."""
    try:
        return json.loads(_resolved_recurring_slots_path().read_text()).get("slots", [])
    except Exception:  # noqa: BLE001
        return []


def effective_recurring_slots() -> List[Dict[str, Any]]:
    """Every time-anchor the build should honour: the hand-written ones above,
    plus one synthesised for each series whose per-series cadence names a fixed
    day and time (series_library.anchor_rules).

    Per-series scheduling deliberately does NOT get its own placement code.
    "One episode a week on Tuesday at 21:00" is exactly what a recurring slot
    already is, down to the exclusivity that keeps an anchored series out of
    the random daypart mix, so the cadence emits a rule and this machinery
    places it. Only "three episodes a week, wherever they land" needed
    anything new (the weekly quota in _pick_series_aware).

    A hand-written slot WINS over a cadence for the same series: the operator
    wrote it by hand and can see it in the tab, whereas a duplicate anchor
    would just air the series twice at two different times with no clue why."""
    slots = load_recurring_slots()
    named = {str(s.get("series", "")).strip().lower() for s in slots if s.get("series")}
    try:
        import series_library
        for rule in series_library.anchor_rules():
            if str(rule.get("series", "")).strip().lower() not in named:
                slots.append(rule)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not read per-series cadences: %s", e)
    return slots


class _HourAdvertBudget:
    """How much advertising each CLOCK HOUR of the day being built has left.

    The IBA code this station follows is written per clock hour ("no more than
    seven minutes in any one hour"), but every advert control in the rules is
    per-slot or per-programme — break lengths, break counts, gap caps. No
    combination of them can hold a per-hour limit, because the number of
    junctions an hour contains varies: two junctions alone spend ~2x
    break_target_seconds before a single mid-programme break exists. Measured on
    a real generated week, tuning the per-slot controls as hard as they go still
    left 47 hours in 7 over the ceiling.

    So the build keeps this ledger and books against it in airtime order. When
    an hour is out of room the advert simply isn't booked; the time becomes
    slack before the next programme, which playout fills with real content
    (direct_playout._fill_slack_to alternates capped ad runs with a short
    programme / promo / ident and never shows a test card outside closedown).
    Trimming advertising therefore costs airtime nothing — it converts it from
    adverts into programming, which is the whole point.

    A run that straddles an hour boundary is charged to both hours in the
    proportion it actually occupies them, the way a regulator would count it.
    """

    def __init__(self, cap_seconds: float):
        # 0/None = uncapped, which is what every schedule built before this
        # existed effectively was.
        self.cap = float(cap_seconds or 0.0)
        self.spent: Dict[int, float] = defaultdict(float)

    @property
    def enabled(self) -> bool:
        return self.cap > 0

    def offer(self, at_secs: float, want_secs: float) -> float:
        """How much of `want_secs`, starting at `at_secs`, the ceiling allows.

        Advert runs are contiguous, so this stops at the first hour that runs
        out rather than skipping ahead to a later hour with room."""
        if not self.enabled or want_secs <= 0:
            return max(0.0, want_secs)
        granted = 0.0
        t = float(at_secs)
        left = float(want_secs)
        while left > 0.01:
            hour = int(t // 3600)
            room = max(0.0, self.cap - self.spent[hour])
            chunk = min(3600.0 - (t % 3600.0), left)
            take = min(chunk, room)
            granted += take
            if take < chunk:          # this hour filled up mid-run
                break
            left -= chunk
            t += chunk
        return granted

    def take(self, at_secs: float, want_secs: float) -> float:
        """Book what the ceiling allows and return it."""
        granted = self.offer(at_secs, want_secs)
        if not self.enabled:
            return granted
        t = float(at_secs)
        left = granted
        while left > 0.01:
            hour = int(t // 3600)
            chunk = min(3600.0 - (t % 3600.0), left)
            self.spent[hour] += chunk
            left -= chunk
            t += chunk
        return granted

    def give_back(self, at_secs: float, secs: float) -> None:
        """Undo take(): the run was too short to be a break, so it never airs."""
        t, left = float(at_secs), float(secs)
        while self.enabled and left > 0.01:
            hour = int(t // 3600)
            chunk = min(3600.0 - (t % 3600.0), left)
            self.spent[hour] = max(0.0, self.spent[hour] - chunk)
            left -= chunk
            t += chunk

    def busiest(self) -> float:
        return max(self.spent.values()) if self.spent else 0.0


class TVScheduleGenerator:
    """Generates realistic 1980s TV schedules based on content availability."""

    # 1980s Example Television timeslot patterns.
    # NOTE: "idents" is deliberately NOT a schedulable content type here — a
    # real ident already plays automatically at every break/junction (see
    # playout/advert_planner.py), so scheduling MORE of them as their own
    # randomly-picked EPG slot just duplicated that and cluttered the
    # listings with standalone "ETV Ident" rows a viewer would never expect
    # to see as a distinct programme (removed 2026-07-01, user-reported).
    TIMESLOT_TEMPLATES = {
        # (start_hour, end_hour): {content_type: ratio, typical_duration_min}
        # NB no "adverts" content type: adverts are NOT scheduled as their own
        # listed slots — they play naturally as breaks WITHIN programmes and in
        # the gaps BETWEEN them (direct_playout splices real ad breaks and fills
        # inter-programme slack itself). User 2026-07-18: "no need for the
        # scheduler to list advertisements."
        (7, 9): {"programs": 1.0},  # Breakfast
        (9, 12): {"programs": 1.0},  # Morning magazine
        (12, 14): {"films": 0.65, "programs": 0.35},  # Midday films
        (14, 17): {"films": 0.55, "programs": 0.45},  # Afternoon
        (17, 18.5): {"programs": 1.0},  # Early news
        (18.5, 20.5): {"programs": 0.65, "films": 0.35},  # Early evening
        (20.5, 22.5): {"films": 0.55, "programs": 0.45},  # Primetime
        (22.5, 24): {"films": 1.0},  # Late night films
    }

    # Day-specific content preferences (1980s commercial TV patterns)
    DAY_PATTERNS = {
        "monday": {"programs": 0.55, "films": 0.45},  # Drama/variety
        "tuesday": {"programs": 0.55, "films": 0.45},  # Continuation
        "wednesday": {"films": 0.55, "programs": 0.45},  # Mid-week film
        "thursday": {"programs": 0.55, "films": 0.45},  # Drama heavy
        "friday": {"programs": 0.5, "films": 0.5},  # Mixed
        "saturday": {"films": 0.6, "programs": 0.4},  # Family/films
        "sunday": {"programs": 0.6, "films": 0.4},  # Family/variety
    }

    # Realistic program durations (minutes)
    DURATIONS = {
        "films": (90, 120),  # 1.5-2 hours
        "programs": (30, 60),  # 30-60 minutes
        # An EPG advert row is a short break block. (This was (30, 60) —
        # HOURS of "Advertisement" in the EPG while playout aired ~2 minutes
        # of spots, a huge truthfulness gap.)
        "adverts": (3, 5),
    }

    # --- on-the-hour alignment (2026-07-02, updated 2026-07-09 per user
    # request) ----------------------------------------------------------
    # Programmes should start at "nice" times: :00/:30 preferred, otherwise
    # the nearest :10/:20/:40/:50 (12:40 is fine; 12:07 or 12:25 are not —
    # only tens-of-minutes marks, never a plain 5-minute one). The gap
    # between one programme ending and the next nice start is filled with a
    # short filler programme (a cartoon) where one's available, adverts
    # capped at a real few minutes, and — for whatever's left over — a
    # "Please Stand By" card, NEVER more adverts past the cap (see
    # _pad_to_nice_start; this used to be able to re-enter itself across
    # several of the caller's loop iterations for the SAME gap, each call
    # individually under the ads cap but the total well past it — a
    # 106-minute film ending at :46 with the next anchor at :00 measured
    # producing 14 solid minutes of adverts this way).
    ALIGN_GRID_MINUTES = 10         # every programme start lands on this grid
    HALF_HOUR_PAD_MAX_MINUTES = 25  # reach a :00/:30 from up to this far away
    ADS_ONLY_PAD_MAX_MINUTES = 5    # max padding filled with adverts alone
    SHORT_FILLER_MIN_GAP = 8        # min gap worth a filler programme
    ANCHOR_FILLER_MIN_GAP = 4       # before a fixed slot, list anything that fits
    _SMALL_GAP_MINUTES = 8          # up to this, no short is better than one shown lately
    SHORT_FILLER_MAX_MINUTES = 25   # only shortish files count as filler
    _FILLER_PROBE_BUDGET = 30       # max uncached ffprobes per filler search
    _MAX_STACKED_FILLERS = 4        # cap on shorts stacked back-to-back per gap

    # Largest residual gap before a recurring anchor that gets filled with a
    # "Please Stand By" test card rather than real programming. A couple of
    # minutes of test card is authentic; anything bigger should be a programme.
    _GAP_FILL_MAX_MINUTES = 15

    def __init__(
        self,
        media_scanner,
        content_distribution: Dict[str, float] = None,
        hours: Tuple[int, int] = (7, 24),
        per_day_hours: Dict[str, Tuple[int, int]] = None,
        copy_ready_only: bool = False,
        genre_distribution: Dict[str, float] = None,
        film_genre_distribution: Dict[str, float] = None,
        avoid_repeat_days: float = 0,
    ):
        """
        Initialize schedule generator.

        Args:
            media_scanner: MediaScanner instance for content lookup
            content_distribution: {films: 0.5, programs: 0.5} — idents aren't
                part of the mix, see TIMESLOT_TEMPLATES/DAY_PATTERNS above
            hours: (start_hour, end_hour) tuple, e.g., (7, 24) — the default
                broadcast window applied to any day without its own override.
            per_day_hours: optional {"saturday": (6, 24), ...} overriding the
                default window on specific weekdays (e.g. an earlier weekend
                start). generate_day_schedule resolves the effective window per
                day, so a real channel can open at different times each day.
        """
        self.media_scanner = media_scanner
        # How many days back a title must be unused before it can be picked
        # again. 0 disables it. Read once per build: the record is a snapshot
        # of what PREVIOUS builds placed, and must not shift under a build as
        # this one marks its own picks.
        self.avoid_repeat_days = float(avoid_repeat_days or 0)
        try:
            import recent_airings
            self._recently_used = recent_airings.recent(self.avoid_repeat_days)
        except Exception:  # noqa: BLE001 — never let this stop a build
            logger.exception("Could not read the recent-airings record")
            self._recently_used = set()
        # Everything this build places, marked in one go at the end.
        self._placed_paths: set = set()
        # `hours` is the effective window for the day currently being built —
        # generate_day_schedule sets it from default_hours/per_day_hours so all
        # the existing self.hours references below just work per-day.
        self.default_hours = hours
        self.per_day_hours = {d: tuple(v) for d, v in (per_day_hours or {}).items()
                              if v and len(v) == 2}
        self.hours = hours
        # When True, only place H.264 ("copy-ready") content — skips
        # XviD/HEVC/etc. that would need a slow full re-encode at playout time
        # (which also blocks a cold rebuild from going live). See codec_cache.
        self.copy_ready_only = copy_ready_only
        self.content_distribution = content_distribution or {
            "films": 0.5,
            "programs": 0.5,
        }
        # The operator's own film/programme mix, when one was given (the
        # schedule page and the nightly refresh always give one). See
        # _choose_content_type for how it is honoured.
        self._mix_given = bool(content_distribution)
        # Optional genre mix WITHIN the "programs" share, e.g.
        # {"comedy": 0.5, "drama": 0.3, "documentary": 0.2} — each programme
        # slot picks a target genre weighted by this and prefers a matching
        # (tagged) programme. Empty/None = no genre steering (pick freely).
        self.genre_distribution = {g: float(w) for g, w in (genre_distribution or {}).items()
                                   if w and float(w) > 0}
        # Same idea, for the "films" share — e.g. {"action": 0.4, "horror": 0.2}.
        self.film_genre_distribution = {g: float(w) for g, w in (film_genre_distribution or {}).items()
                                        if w and float(w) > 0}

        # Source mapping
        self.source_map = {
            "films": "films",
            "programs": "programs",
            "adverts": "adverts",
        }

        # A series with a recurring time-anchor (e.g. "shown 3x/week at 9pm")
        # is EXCLUSIVE to that slot — it must never also be freely picked by
        # the random content-type mechanism, both because that would air it
        # more often than intended, and because it would burn through the
        # series' episodes/airtime before the anchor's own turn, delaying it.
        recurring = effective_recurring_slots()
        self._anchored_series_lower = {
            str(rule.get("series", "")).strip().lower()
            for rule in recurring if rule.get("series")
        }
        # Same exclusivity, but for a recurring slot that matches by content
        # TAG instead of series name (e.g. a dated local-news strand with no
        # episode numbering to parse — see _pick_next_by_tag).
        self._anchored_tags_lower = {
            str(rule.get("tag", "")).strip().lower()
            for rule in recurring if rule.get("tag") and not rule.get("random") and not rule.get("shared")
        }
        # And again for a slot that matches by DIRECTORY — the sturdiest of the
        # three, because it survives the thing the other two don't: moving the
        # files. Tags live in per-path sidecars, so relocating a strand to
        # another server orphans them and the slot silently stops finding
        # anything (live 2026-07-30: the 19:00 quiz slot, after Catchphrase
        # moved). A directory is just where the episodes are.
        # A slot can run several shows one after another ("then"), and each of
        # them is held for it. "repeats" lets a show go round again outside
        # peak: with nearly every show in a regular slot there would
        # otherwise be nothing left for the daytime (operator, 2026-12-09).
        self._anchored_dirs = {d for rule in recurring for d in self._rule_dirs(rule)}
        self._repeat_dirs = {d for rule in recurring if rule.get("repeats")
                             for d in self._rule_dirs(rule)}

        # Track what was used to avoid repeats in same day
        # (two files of one programme count as one: see same_content).
        self._twin_files: Optional[Dict[str, Any]] = None
        self.daily_used_content = defaultdict(lambda: same_content.UsedSet(self._other_copies))

        # ...and what was used across the WEEK being built, per series:
        # {series_key: {(season, episode), ...}}. daily_used_content resets
        # every day, which is why a series could air the same episode twice in
        # one week (chernobyl, 2026-08-02: S1E5 S1E1..S1E5 S1E1 S1E2 S1E3).
        # Cleared by generate_weekly_schedule; seeded from the rest of the
        # saved week by seed_week_from_schedule when only ONE day is being
        # rebuilt (the nightly refresh), so the other six days still count.
        self.week_series_episodes: Dict[str, set] = defaultdict(set)
        # Per-series episodes-per-week caps, for cadences with no fixed time.
        # Read once per generator: a week's build must be internally
        # consistent even if the operator edits a cadence while it runs.
        try:
            import series_library
            self._weekly_quotas = series_library.weekly_quotas()
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not read per-series weekly quotas: %s", e)
            self._weekly_quotas = {}

        # Per-source (item + sidecar metadata) cache, built lazily. A full
        # week's generation calls _get_media_for_slot ~150-250 times; without
        # this, each call would re-read every sidecar on disk via
        # get_items_with_metadata (needed for watershed/tag enforcement).
        self._metadata_cache: Dict[str, List[Dict[str, Any]]] = {}

    # --- week-wide series bookkeeping -------------------------------------

    def _note_week_airing(self, series: str, season: int, episode: int) -> None:
        from series_library import series_key
        self.week_series_episodes[series_key(series)].add((int(season), int(episode)))

    def _week_airings(self, series: str) -> int:
        from series_library import series_key
        return len(self.week_series_episodes.get(series_key(series), ()))

    def _quota_reached(self, series: str) -> bool:
        """True if this series has had all the airings its cadence allows this
        week. No cadence set = no cap, which is how every series behaved before
        per-series scheduling existed."""
        from series_library import series_key
        cap = self._weekly_quotas.get(series_key(series))
        return bool(cap) and self._week_airings(series) >= cap

    def reset_week(self) -> None:
        """Start the week's bookkeeping fresh. Both callers (a from-scratch
        weekly build, and seed_week_from_schedule before it re-seeds) mean the
        placed set too, so seeding twice cannot accumulate a stale week."""
        self.week_series_episodes = defaultdict(set)
        self._placed_paths = set()

    def seed_week_from_schedule(self, schedule: Dict[str, List[Dict[str, Any]]],
                                exclude_day: Optional[str] = None) -> None:
        """Count the episodes — and the titles — the SAVED week already has
        booked, so rebuilding a single day respects the other six.

        Without this the nightly refresh would see an empty week and hand the
        day being rebuilt a fresh full quota — three episodes of a 3x/week
        series on top of the three already listed elsewhere. Reads the media
        path with the same parser the picker uses, because that is where the
        episode numbering lives (titles carry none).

        The episode counters only ever covered EPISODIC content, so a film
        already listed on Friday was no reason not to book it again on the
        Wednesday being rebuilt. Everything booked elsewhere in the week now
        also goes into this build's own placed set (see _mark_placed), which
        the picker consults — keyed by airing_key, so this blocks the same
        EPISODE rather than the series, and a nightly strip is unaffected."""
        from series_info import parse_episode_info
        self.reset_week()
        for day, slots in (schedule or {}).items():
            if day == exclude_day:
                continue
            for slot in slots or []:
                media = str(slot.get("media") or "")
                if not media:
                    continue
                self._placed_paths.add(slot.get("airing_key") or media)
                info = parse_episode_info(os.path.basename(media), media)
                if info:
                    self._note_week_airing(info["series"], info["season"], info["episode"])

    def _series_episode_index(self) -> Dict[str, List[Tuple[int, int]]]:
        """Every (season, episode) the loaded sources hold, per series.

        This is the WHOLE series, not the handful of candidates one slot is
        offered — and that difference is the 2026-08-02 ordering fault. The
        picker's candidate list has already been filtered by used-today,
        watershed, daypart tag, codec and genre, so "no later episode here"
        was being read as "series finished" and looping back to episode one
        mid-week. Answering that question from the full index instead means a
        loop-back only happens when the series really has run out.

        Built from the per-source caches the build has already loaded, so it
        costs no extra I/O, and rebuilt when a new source appears."""
        loaded = frozenset(self._metadata_cache)
        if getattr(self, "_episode_index_for", None) != loaded:
            from series_library import aggregate
            index = {}
            for key, rec in aggregate(dict(self._metadata_cache)).items():
                pairs = []
                for season_str, data in rec["seasons"].items():
                    pairs += [(int(season_str), e) for e in data["episodes"]]
                index[key] = sorted(pairs)
            self._episode_index = index
            self._episode_index_for = loaded
        return self._episode_index

    def _series_has_later_episode(self, series: str, after: Tuple[int, int]) -> bool:
        """Does the library hold an episode of `series` after `after`? False
        when the series is unknown to the index — an unparsed/unscanned series
        must still be able to loop back rather than vanishing from rotation."""
        from series_library import series_key
        pairs = self._series_episode_index().get(series_key(series))
        return bool(pairs) and pairs[-1] > tuple(after)

    # Regular shows keep to their own slots between these times (minutes).
    _PEAK_MINUTES = (17 * 60, 22 * 60)

    @staticmethod
    def _rule_dirs(rule: Dict[str, Any]) -> List[str]:
        """Every folder a recurring slot draws on, in the order they run."""
        dirs = [rule.get("directory")] + list(rule.get("then") or [])
        return [str(d).rstrip("/") for d in dirs if d]

    def _held_for_slot(self, path: Optional[str], now_min: int) -> bool:
        """Is this file kept back for a regular slot at this time of day?"""
        p = str(path or "")
        mine = [d for d in self._anchored_dirs if p.startswith(d + "/")]
        if not mine:
            return False
        if not any(d in self._repeat_dirs for d in mine):
            return True
        lo, hi = self._PEAK_MINUTES
        return lo <= now_min % (24 * 60) < hi

    def _get_recurring_anchors(self, day_name: str) -> List[Tuple[int, Dict[str, Any]]]:
        """This day's recurring slots as (start_minute, rule), sorted."""
        anchors = []
        for rule in effective_recurring_slots():
            if day_name in (rule.get("days") or []):
                try:
                    h, m = map(int, str(rule["time"]).split(":"))
                    anchors.append((h * 60 + m, rule))
                except Exception:  # noqa: BLE001
                    logger.warning(f"Bad recurring slot time: {rule}")
        anchors.sort(key=lambda a: a[0])
        return anchors

    def _anchors_within_hours(self, day_name: str) -> List[Tuple[int, Dict[str, Any]]]:
        """Those that fall while the channel is on. One timed before it opens was
        already "due" at the opening, so a channel moved from nine to one o'clock put
        its ten o'clock film on at one, and everything after it late (2026-12-31).
        One after midnight belongs to the end of a day that runs that late."""
        opens, out = round(self.hours[0] * 60), []
        for at, rule in self._get_recurring_anchors(day_name):
            if at < opens:
                at += 24 * 60
                if at >= self._day_end_min():
                    logger.info("Fixed slot at %s on %s is outside this channel's hours: left out",
                                rule.get("time"), day_name)
                    continue
            out.append((at, rule))
        return sorted(out, key=lambda a: a[0])

    def _slot_allows(self, media: Dict[str, Any]) -> bool:
        """May this item go out in the fixed slot being placed? The ratings
        check every free-choice pick already passes; the fixed-slot pickers
        used to skip it."""
        now = getattr(self, "_anchor_now_min", None)
        if now is None:
            return True
        why = self._watershed_violation(media.get("metadata") or {}, now)
        if not why and self._is_elsewhere(media.get("path")):
            why = "on another channel today"
        if why:
            logger.debug("Fixed slot at %s: passing over %s - %s",
                         self._minutes_to_time(now % (24 * 60)), media.get("filename"), why)
        return why is None

    def _pick_next_episode_of_series(self, series_name: str, source: str) -> Optional[Dict[str, Any]]:
        """The next unaired episode of a named series (case-insensitive), or
        loop back to episode 1 if the whole run has already been shown (a
        recurring slot needs *something* to air every scheduled day, unlike
        the free-choice picker which can just skip an exhausted series)."""
        from series_info import parse_episode_info, load_progress, mark_aired, progress_get

        raw: List[Dict[str, Any]] = []
        for name in self._bucket_sources(source):
            raw.extend(self.media_scanner.scan_source(name) or [])
        media_list = self._season_filter(self._channel_items(raw))
        if channel_theme.all_day(self._theme()):
            # What the theme leaves of it, if anything (see _on_theme).
            on = {m["path"] for name in self._bucket_sources(source) for m in self._get_media_with_metadata(name)}
            media_list = [m for m in media_list if m["path"] in on]
        if not media_list:
            return None

        eps, canonical = [], None
        for m in media_list:
            info = parse_episode_info(m.get("filename", ""), m.get("path"))
            if info and info["series"].strip().lower() == series_name.strip().lower():
                if not self._slot_allows(m):
                    continue
                canonical = info["series"]
                eps.append((info["season"], info["episode"], m))
        if not eps:
            return None
        eps.sort(key=lambda e: (e[0], e[1]))

        progress = load_progress()
        prog = progress_get(progress, canonical)
        start = (prog["season"], prog["episode"]) if prog else (0, 0)
        # Skip anything this WEEK has already used, forwards as well as on the
        # loop-back: after a wrap the bookmark is back at episode 1 and plain
        # forward progression walks straight into episodes that already aired
        # (Better Call Saul has four, and went S1E4 S1E1 S1E2 S1E3 S1E4).
        from series_library import series_key
        used = self.week_series_episodes.get(series_key(canonical), set())
        upcoming = [e for e in eps if (e[0], e[1]) > start and (e[0], e[1]) not in used]
        if upcoming:
            season, episode, media = upcoming[0]
        else:
            # The whole run has aired, so loop back — but prefer an episode
            # this WEEK hasn't already used. A 5-episode series in a 3x/week
            # anchor otherwise re-showed the same episode two days later
            # (rurangi, 2026-08-02: ...S2E1 S2E2 S2E3 with S2E3 already gone
            # out that Monday). Falls through to the plain first episode if
            # every one has already aired this week, because an anchor must
            # air SOMETHING on the day it is booked for.
            fresh = [e for e in eps if (e[0], e[1]) not in used]
            season, episode, media = fresh[0] if fresh else eps[0]
        mark_aired(canonical, season, episode)
        self._note_week_airing(canonical, season, episode)
        return media

    def _pick_next_by_tag_any_source(self, tag: str) -> Optional[Dict[str, Any]]:
        """_pick_next_by_tag across every enabled source, for a tag slot that
        names none. Sources are tried in configured order so the result is
        stable between builds rather than depending on dict iteration luck.

        Safe to widen precisely because the tag does the choosing: a source
        with nothing carrying the tag contributes nothing."""
        try:
            sources = list(self._channel_sources().items())
        except Exception:  # noqa: BLE001
            return None
        for name, cfg in sources:
            if not cfg.get("enabled", True):
                continue
            try:
                media = self._pick_next_by_tag(tag, name)
            except Exception:  # noqa: BLE001 — one unreadable source isn't the rest
                logger.debug("Tag search failed in source %r", name, exc_info=True)
                continue
            if media:
                logger.info("Recurring slot tag '%s' found in source '%s' (the slot names no "
                            "source, so every one was searched)", tag, name)
                return media
        return None

    def _pick_next_by_tag(self, tag: str, source: str) -> Optional[Dict[str, Any]]:
        """The next unaired item carrying `tag` — either its own sidecar tag
        or one inherited from its source directory's configured tags (see
        media_scanner.get_items_with_metadata) — cycling through matches in
        filename order. This is the tag-based counterpart to
        _pick_next_episode_of_series, for content that has no season/episode
        numbering to parse (e.g. a dated local-news strand: "Coast to Coast
        (South) - ETV 13th Sep 1984.mp4") but still needs a recurring slot to
        work through its whole archive rather than replaying one file.
        Reuses series_info's progress store under a "tag:<tag>" key (season
        is always 0 — unused, just riding the existing {season, episode}
        schema so no new persistence file is needed)."""
        from series_info import load_progress, mark_aired

        media_list = self._get_media_with_metadata(source)
        tag_l = tag.strip().lower()
        matches = sorted(
            (m for m in media_list
             if tag_l in [t.lower() for t in (m.get("metadata", {}).get("tags") or [])]),
            key=lambda m: m.get("filename", ""),
        )
        if not matches:
            return None
        progress_key = f"tag:{tag_l}"
        progress = load_progress()
        prog = progress.get(progress_key)
        start_idx = prog["episode"] if prog else -1
        order = [i for i in range(len(matches)) if i > start_idx] + \
                [i for i in range(len(matches)) if i <= start_idx]
        order = [i for i in order if self._slot_allows(matches[i])]
        if not order:
            logger.error("Fixed slot '%s': nothing tagged that may air at this hour", tag)
            return None
        # Not one a special day or another day this week already has, nor its
        # other copy: the same Coast to Coast ran on a Tuesday and the Wednesday.
        shown = (getattr(self, "_special_keys", None) or set()) | getattr(self, "_placed_paths", set())
        order = [i for i in order if (matches[i].get("airing_key") or matches[i]["path"]) not in shown] or order
        # Per-day limit: a "tag:quiz" slot must not bring back a quiz that has
        # already had its turn today (2026-12-08: Blockbusters at 17:15 and
        # again as the 19:00 quiz).
        day = getattr(self, "_gen_day_name", None)
        if day:
            ok = {id(m) for m in self._within_day_cap(matches, day)}
            order = [i for i in order if id(matches[i]) in ok] or order
        # Fit before the next fixed slot (2026-12-08: an 88-min news
        # compilation in the 18:00 slot pushed 19:00, 19:30 and 20:00 late).
        # Chosen by position in the WHOLE list, so the bookmark means the same
        # item whatever room the slot has; a file of unknown length is
        # measured, never assumed to fit.
        idx = order[0]
        room = getattr(self, "_anchor_room_secs", None)
        if room:
            import duration_cache
            for i in order:
                secs = duration_cache.get_duration(matches[i].get("path"))
                if secs and secs <= room:
                    idx = i
                    break
        mark_aired(progress_key, 0, idx)
        return matches[idx]

    def _pick_next_in_directory(self, directory: str, source: str,
                                then: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
        """The next unaired item living under `directory`, cycling through them
        in filename order — the directory counterpart to _pick_next_by_tag, for
        a strand that's simply kept in its own folder.

        Matching on location rather than metadata is deliberate: a tag lives in
        a per-path sidecar, so moving the files to another server orphans it and
        the slot quietly stops finding anything. A folder full of episodes goes
        on being a folder full of episodes. Shares _pick_next_by_tag's progress
        store, under a "dir:<path>" key."""
        from series_info import load_progress, mark_aired

        bases = [str(d).rstrip("/") for d in [directory, *(then or [])] if d]
        matches = self._slot_run(bases, source)
        if not matches:
            return None
        import duration_cache
        progress_key = f"dir:{bases[0].lower()}"
        prog = load_progress().get(progress_key)
        start_idx = prog["episode"] if prog else -1
        order = ([i for i in range(len(matches)) if i > start_idx]
                 + [i for i in range(len(matches)) if i <= start_idx])
        order = [i for i in order if self._slot_allows(matches[i])]
        if not order:
            logger.error("Fixed slot '%s': nothing in the folder may air at this hour", bases[0])
            return None
        # An episode a special day has just shown, or is about to, is passed over.
        # So is one another day this week already has.
        shown = (getattr(self, "_special_keys", None) or set()) | getattr(self, "_placed_paths", set())
        order = [i for i in order if (matches[i].get("airing_key") or matches[i]["path"]) not in shown] or order
        # The next one that fits before the next fixed slot; if none does, the
        # next one regardless.
        room = getattr(self, "_anchor_room_secs", None)
        idx = order[0]
        if room:
            idx = next((i for i in order
                        if 0 < (duration_cache.get_duration(matches[i]["path"]) or 0) <= room),
                       order[0])
        mark_aired(progress_key, 0, idx)
        day = getattr(self, "_gen_day_name", None)
        if day:
            self.daily_used_content[day].add(matches[idx]["path"])
        return matches[idx]

    def _slot_run(self, bases: List[str], source: str) -> List[Dict[str, Any]]:
        """Everything a directory slot plays, in order: each show's episodes, show by show."""
        import duration_cache
        from series_info import parse_episode_info
        pool = [m for m in self._get_media_with_metadata(source)]
        matches: List[Dict[str, Any]] = []
        for base in bases:
            mine = [m for m in pool if str(m.get("path") or "").startswith(base + "/")]
            info = {m["path"]: parse_episode_info(m.get("filename", ""), m.get("path")) for m in mine}
            # Broadcast order where the files say what it is, else by name.
            mine.sort(key=lambda m: ((0, info[m["path"]]["season"], info[m["path"]]["episode"])
                                     if info[m["path"]] else (1, 0, 0), m.get("filename", "")))
            matches.extend(mine)
        # A title sequence or a clip is not an episode.
        full = [m for m in matches
                if (duration_cache.get_duration(m.get("path")) or 0) >= 8 * 60]
        matches = full or matches
        try:
            import transcode_queue
            tq = transcode_queue.load_config()
            if tq.get("enabled"):
                matches = [m for m in matches
                           if not transcode_queue.needs_transcode(m["path"], probe=False, cfg=tq)]
        except Exception:  # noqa: BLE001 - never let this empty a slot
            logger.debug("Transcode guard skipped", exc_info=True)
        return matches

    # Film length against the room; its own breaks and junction take ~8 minutes.
    _FILM_ENDS_WITHIN_SECS = 900.0

    def _pick_film_for_slot(self, rule: Dict[str, Any], current_time: int) -> Optional[Dict[str, Any]]:
        """A film for a regular film slot: drawn like any other film (watershed,
        no recent repeats), from those that fit before the next fixed slot."""
        day = getattr(self, "_gen_day_name", None)
        if not day:
            return None
        room = self._anchor_room_secs
        source = self.source_map.get("films", "films")
        late = current_time % (24 * 60) >= 21 * 60
        before = set(self.daily_used_content[day])
        drawn: List[str] = []
        choice = None
        try:
            choice = self._film_from_draws(source, day, current_time, room, late, drawn)
            return choice
        finally:
            kept = (choice or {}).get("path")
            if kept in drawn:
                drawn.remove(kept)
            self._put_back(day, drawn, before | {kept})

    @staticmethod
    def _suits_film_slot(meta: Dict[str, Any], late: bool) -> bool:
        tags = {str(t).lower() for t in (meta.get("tags") or [])} - {"film"}
        if late:
            return not tags & {"animation", "cartoon", "kids"}      # not the nine o'clock film
        return bool(meta.get("rating") or tags)     # nothing known about it: not for the afternoon

    def _film_from_draws(self, source: str, day: str, current_time: int, room: Optional[float],
                         late: bool, drawn: List[str]) -> Optional[Dict[str, Any]]:
        """The pick itself; every film looked at is added to `drawn`."""
        best = None
        longest = None
        for _try in range(12):
            got = self._pick_media_fitting(source, "films", day, current_time,
                                           int(room // 60) + 6 if room else 24 * 60)
            if got:
                drawn.append(got[0].get("path"))
            # Under an hour is a short, not the film of the night.
            if not got or got[1] < 60 * 60:
                continue
            best = best or got[0]
            if not self._suits_film_slot(got[0].get("metadata", {}), late):
                continue
            # One that ends near the next fixed slot, not just any that fits:
            # a 90-minute film in a two-hour slot left up to 24 minutes to fill.
            if not room or got[1] >= room - self._FILM_ENDS_WITHIN_SECS:
                return got[0]
            if longest is None or got[1] > longest[1]:
                longest = got
        return longest[0] if longest else best

    def _place_anchor(self, rule: Dict[str, Any], current_time: int) -> Optional[Dict[str, Any]]:
        """Build the schedule entry for a due recurring slot. Matches by
        `directory` (where the episodes live), else `series` name (parsed from
        the filename), else content `tag` — see _pick_next_in_directory /
        _pick_next_by_tag."""
        if rule.get("away"):
            away = rule["away"]
            return {"time": self._minutes_to_time(current_time % (24 * 60)),
                    "duration": max(1, away["to"] - current_time), "type": "closedown", "title": rule["title"],
                    "anchor": "away", "guide_time": self._minutes_to_time(away["from"] % (24 * 60)), "away": away}
        if rule.get("news"):                # another channel's news (newsroom/carry.py)
            import channels
            from newsroom import carry
            row = carry.slot(rule, current_time, channels.editing_number())
            if not row:
                logger.warning("The %s slot for %r is left out: the channel whose news it is can't be found, "
                               "or is not a news channel", rule.get("time"), carry.clean(rule["news"])["title"])
            return row
        source = rule.get("source") or self.source_map.get("programs", "programs")
        label = rule.get("directory") or rule.get("series") or rule.get("tag") or "?"
        self._anchor_now_min = current_time
        # Room until the next fixed slot today, minus some for junctions and
        # breaks — _pick_next_by_tag prefers items that fit it.
        self._anchor_room_secs = None
        try:
            here = self._time_to_minutes(str(rule.get("time") or "00:00"))
            later = [mins for mins, _r in self._get_recurring_anchors(self._gen_day_name) if mins > here]
            if later:
                # Half an hour takes a 25-minute programme and one break.
                room = min(later) - here
                self._anchor_room_secs = (room - (6 if room > 35 else 4.4)) * 60.0
        except Exception:  # noqa: BLE001
            self._anchor_room_secs = None
        # This slot's own booking (see _reserve_anchor_shows) is being used now.
        rk = self._anchor_reserve_key(rule)
        if rk and getattr(self, "_cap_reserved", None) is not None and self._cap_reserved.get(rk, 0) > 0:
            self._cap_reserved[rk] -= 1
        if rule.get("directory"):
            media = self._pick_next_in_directory(rule["directory"], source, rule.get("then"))
            anchor = "dir:" + str(rule["directory"])
        elif rule.get("random"):
            media = self._pick_film_for_slot(rule, current_time)
            anchor = "tag:" + str(rule.get("tag"))
        elif rule.get("tag"):
            media = self._pick_next_by_tag(rule["tag"], source)
            # A TAG slot that names no source used to search "programs" alone
            # and silently find nothing. That is the wrong default for a tag:
            # a tag is a property of the CONTENT, not of where it happens to
            # sit, and a station's tagged material is routinely in its own
            # source — this one's local news is in "local news", its quizzes in
            # "PiNAS Programmes", and "programs" holds none of either.
            #
            # It bit hard on 2026-08-05: applying a preset rewrote the
            # recurring slots WITHOUT their sources (the preset is
            # authoritative by design), so the 18:00 news slot went on asking
            # for 'local_news' in a source that has none, and the news simply
            # stopped appearing with only a warning to show for it.
            #
            # So when no source is named, look everywhere. The tag is the
            # filter, so widening where we look cannot pull in something
            # untagged — it can only find the thing that was always meant to
            # be found. An explicit `source` still wins, and still restricts.
            if not media and not rule.get("source"):
                media = self._pick_next_by_tag_any_source(rule["tag"])
            anchor = "tag:" + str(rule["tag"])
        else:
            media = self._pick_next_episode_of_series(rule["series"], source)
            anchor = "series:" + str(rule["series"])
        if media and getattr(self, "_gen_day_name", None):
            self._note_show_aired(self._gen_day_name, media.get("path"))
        if not media and channel_theme.all_day(self._theme()):
            logger.info("Recurring slot for '%s' is rested: nothing of it is on the theme", label)
            return None
        if not media:
            where = (f"source '{source}'" if rule.get("source")
                     else f"any source (default '{source}' and every other)"
                     if rule.get("tag") else f"source '{source}'")
            logger.warning("Recurring slot for '%s' has no matching media in %s — nothing carries "
                           "that %s. Check the item is tagged, and that its source is enabled.",
                           label, where, "tag" if rule.get("tag") else "series/directory")
            return None

        duration = rule.get("duration_minutes")
        if not duration:
            import duration_cache
            real = duration_cache.get_duration(media.get("path"))
            if real and real > 0:
                duration = self._programme_slot_minutes(real, start_min=current_time)
            else:
                duration = 30

        return {
            "time": self._minutes_to_time(current_time),
            "duration": duration,
            "type": "films" if rule.get("random") else "program",
            "source": source,
            "media": media.get("path"),
            **self._episode_fields(media),
            "title": self._get_program_title(media, "films" if rule.get("random") else "programs"),
            # Which recurring rule put this row here. Recorded because the
            # three anchor kinds make DIFFERENT promises: a "series:" anchor
            # walks episodes in broadcast order, but "tag:" and "dir:" cycle
            # in FILENAME order through strands whose numbering is unreliable
            # or absent (a dated local-news archive, a quiz whose files are
            # numbered by rip order). Without this, scripts/series_order.py
            # reports those as out-of-order every week and a checker that
            # cries wolf gets ignored.
            "anchor": anchor,
            # The time the rules area set for this slot. _reconcile_day_timings
            # holds the slot to it (operator, 2026-12-08: "its no good running
            # coast to coast at 615pm when it always ran from 6pm").
            "guide_time": self._minutes_to_time(self._time_to_minutes(str(rule.get("time") or "00:00"))),
        }

    # --- on-the-hour alignment helpers ------------------------------------

    @staticmethod
    def _gap_advert_cap(rules: Dict[str, Any]) -> float:
        """Most advertising a between-programmes gap may carry, in seconds.

        Its own setting rather than the break length, because the two want
        different answers: a break is a scheduled event and can be generous,
        while a gap is a hole in the schedule that adverts are only papering
        over — a third of this station's advert load was gap fill, which no real
        broadcaster had. Unset, it falls back to the break length, which is what
        it was hardwired to when the cap was introduced."""
        v = rules.get("gap_advert_max_seconds")
        try:
            if v not in (None, ""):
                return max(0.0, float(v))
        except (TypeError, ValueError):
            pass
        return float(rules.get("break_target_seconds", 360))

    def _advert_rules(self) -> Dict[str, Any]:
        # Per CHANNEL, and re-read when the file changes. The app keeps one
        # generator for both stations, so a plain "load once" held whichever
        # channel asked first: the Channel A rundown showed Channel B's break counts.
        from playout.advert_planner import _rules_path, load_advert_rules
        path = _rules_path()
        try:
            stamp = (str(path), path.stat().st_mtime_ns)
        except OSError:
            stamp = (str(path), 0)
        if getattr(self, "_advert_rules_stamp", None) != stamp:
            self._advert_rules_cache = load_advert_rules()
            self._advert_rules_stamp = stamp
        return self._advert_rules_cache

    _GENRE_BIAS_STRENGTH = 0.85   # how often the target-genre preference is honoured

    def _pick_target_genre(self, distribution: Dict[str, float]) -> Optional[str]:
        """A genre chosen at random, weighted by `distribution` (values are
        0..1 fractions) — the target this slot leans toward. Any weight the
        genres don't claim (1 - their sum) is a "free pick" bucket, so e.g.
        {comedy:0.4, drama:0.3} means 40% comedy / 30% drama / 30% any. None
        when no genre mix is set, or the free bucket wins. Shared by both the
        programmes genre mix and the films genre mix — same weighting rule,
        just a different distribution dict passed in."""
        if not distribution:
            return None
        genres = list(distribution.keys())
        weights = [distribution[g] for g in genres]
        free = max(0.0, 1.0 - sum(weights))
        genres.append(None)          # the "any genre" bucket
        weights.append(free)
        if sum(weights) <= 0:
            return None
        return random.choices(genres, weights=weights, k=1)[0]

    @staticmethod
    def _item_genres(media: Dict[str, Any]) -> set:
        return {str(t).lower() for t in (media.get("metadata", {}) or {}).get("tags") or []}

    def _estimate_break_minutes(self, file_minutes: int) -> int:
        """Estimated extra airtime the playout engine will ADD to a programme
        of this length as mid-programme ad breaks. Folding this into the EPG
        duration is what makes the aligned start times real wall-clock times
        rather than cosmetic — without it every break pushes the rest of the
        day a few minutes late."""
        rules = self._advert_rules()
        if not (rules.get("enabled") and rules.get("within_programme_breaks")):
            return 0
        from playout.advert_planner import breaks_for_duration
        n = breaks_for_duration(file_minutes, rules)
        # Per break: the ad-run target plus the fixed furniture around it
        # (bumper, END OF PART/PART N cards, blackout beats) ≈ 25s.
        per_break = (float(rules.get("break_target_seconds", 150)) + 25.0) / 60.0
        return round(n * per_break)

    def _get_day_advert_bag(self):
        """The current day-build's shared AdvertBag (see generate_day_schedule),
        created lazily if a caller somehow reaches here without it already
        set — keeps _pad_to_nice_start/_resolve_day_adverts safe to call on
        their own (tests, future callers) rather than assuming call order."""
        bag = getattr(self, "_day_advert_bag", None)
        if bag is None:
            from playout.advert_planner import AdvertBag, pif_paths
            eligible = self._channel_items(
                self.media_scanner.seasonal_mix("adverts", "adverts",
                                                getattr(self, "_season_dt", None)))
            bag = AdvertBag(eligible, pif_paths(self.media_scanner))
            self._day_advert_bag = bag
        return bag

    def _junction_ident_seconds(self) -> float:
        """Airtime the junction ident that introduces the next programme
        occupies. Playout prepends it (with the "coming up next" voiceover) to
        every fresh programme slot, so reserving room for it in the slot budget
        is what stops that ident being the thing the wall-clock cut truncates."""
        return float(self._advert_rules().get("junction_ident_seconds", 10.0))

    # Estimates for the sequence steps whose real length is only known at air
    # time (TTS-narrated cards). Deliberately generous — over-budgeting a
    # junction just makes the next programme start a hair early (playout plays
    # straight into it, no dead air), whereas under-budgeting truncates.
    _EST_SLIDE_SECS = 13.0   # one coming-up/now-next/tomorrow poster + its narration
    _EST_VO_SECS = 8.0       # a spoken ident/card line ("Now on Example Television…")

    def _slot_datetime(self, start_min: int):
        """A concrete datetime for `start_min` minutes-of-day on the day being
        generated — so a junction sequence's day/time active-window is evaluated
        against the slot it would actually play at, not 'now'."""
        from datetime import datetime, timedelta
        base = datetime.now()
        day = getattr(self, "_gen_day_name", None)
        if day:
            names = ["monday", "tuesday", "wednesday", "thursday", "friday",
                     "saturday", "sunday"]
            try:
                delta = (names.index(day.lower()) - base.weekday()) % 7
                base = base + timedelta(days=delta)
            except ValueError:
                pass
        return base.replace(hour=(start_min // 60) % 24, minute=start_min % 60,
                            second=0, microsecond=0)

    def _estimate_step_seconds(self, step: dict, rules: dict, _depth: int = 0,
                               announcing: bool = True) -> float:
        """Best-effort airtime of one junction-sequence step, for slot budgeting.
        Mirrors what direct_playout actually plays (see _build_sequence_step).

        `announcing` is False only for a closedown sequence (see
        build_day_rundown) — nothing is "starting" there, so a Producer-card
        step's default VO never fires (_card_with_default_vo's own guard); an
        ident/ident_vo step's default line fires regardless of context
        (_build_ident_vo_step has no such guard), so it's unaffected."""
        stype = step.get("type")
        if stype == "fade":
            return float(step.get("seconds") or rules.get("blackout_seconds", 0.5))
        if stype == "advert_break":
            # Playout fills the run to break_target_seconds and, stopping only
            # once it's crossed the line, overshoots by ~one spot; add margin so
            # the reservation covers the real run + its blackout beats.
            return float(rules.get("break_target_seconds", 150)) + 45.0
        if stype == "bumper":
            return self._probe_step_secs(step.get("path"), 6.0)
        if stype in ("coming_up", "on_tomorrow"):
            return int(step.get("count") or 3) * self._EST_SLIDE_SECS
        if stype == "now_next":
            return self._EST_SLIDE_SECS
        if stype in ("card", "ident_vo", "ident", "producer"):
            base = self._probe_step_secs(step.get("path") or step.get("ident_path"), 8.0)
            # An explicit `voiceover` text always speaks — _build_sequence_step's
            # wrapper applies it unconditionally, mute or not. Otherwise the
            # DEFAULT line speaks for ident/ident_vo (and a "card" that ISN'T a
            # Producer template — _build_sequence_step_raw routes that to the
            # same ident_vo path) unless muted; for a Producer-template card the
            # default only speaks when a programme is actually starting
            # (`announcing`) as well as not muted — see _card_with_default_vo.
            if step.get("voiceover"):
                base += self._EST_VO_SECS
            elif not step.get("mute"):
                is_producer_card = stype == "card" and step.get("card") == "producer"
                if not is_producer_card or announcing:
                    base += self._EST_VO_SECS
            return base
        if stype == "filler":
            # A short programme placed as a step. Budget what it is ALLOWED to
            # take, not what it will take — the pick happens at air time and the
            # slot has to have reserved room for the largest it could choose, or
            # the junction runs into the programme it is introducing.
            return float(step.get("max_seconds") or 420.0)
        if stype == "weather":
            # Card plus spoken forecast, PER SEGMENT — `when` may be a list
            # ("today" then "tomorrow"), which is two cards and two lines of
            # commentary, not one. The line is built from real figures
            # (weather_report.spoken_forecast) and runs longer than a one-line
            # ident VO, so budget for a sentence each.
            when = step.get("when") or "today"
            n = 1 if isinstance(when, str) else max(1, len(when))
            return n * (self._probe_step_secs(step.get("path"), 8.0) + 14.0)
        if stype in ("break_end_card", "break_resume_card"):
            return 4.0
        if stype == "clock":
            return float(step.get("seconds") or 6.0)
        if stype == "saved":
            if _depth >= 4:
                return 0.0
            try:
                import saved_sequences
                entry = saved_sequences.get_sequence(step.get("sequence_id") or "")
            except Exception:  # noqa: BLE001
                entry = None
            if not entry:
                return 0.0
            return sum(self._estimate_step_seconds(s, rules, _depth + 1, announcing=announcing)
                       for s in entry.get("steps", []) if not s.get("possibility"))
        # standby / teletext are closedown-only; anything else, a small default.
        if stype in ("standby", "teletext"):
            return 0.0
        return 6.0

    def _probe_step_secs(self, path, default: float) -> float:
        """A fixed-clip step's real length (probed, cached), or `default`."""
        if not path:
            return default
        try:
            import duration_cache
            return duration_cache.get_duration(path) or default
        except Exception:  # noqa: BLE001
            return default

    def _opening_introduces(self, start_min: Optional[int]) -> bool:
        """Whether the programme at `start_min` opens the day straight after a
        "Start of day" sequence. That plays inside the closedown and takes the
        junction's place, so the first programme needs no room for one and no
        adverts booked in it."""
        try:
            start = round(self.hours[0] * 60)
            if start_min in getattr(self, "_back_on", ()):
                return True             # after another station's turn it comes on with an ident
            if (start_min != start or self._day_end_min() >= start + 1440):
                return False
            import saved_sequences
            return saved_sequences.sequence_for_moment("startup", self._slot_datetime(start_min)) is not None
        except Exception:  # noqa: BLE001
            return False

    def _junction_sequence_seconds(self, start_min: Optional[int],
                                   moment: str = "programme_junction") -> float:
        """Airtime the junction that introduces a programme starting at
        `start_min` will really occupy — the assigned `programme_junction`
        SEQUENCE (bumper + advert_break + card + …), not just a 10s ident.
        Budgeting this per slot is what keeps the day's wall-clock honest: the
        sequence is what plays between programmes, so the schedule must reserve
        it or the programme starts late and its tail is cut.

        Only REQUIRED steps are counted; a `possibility` step is opportunistic
        (playout shows it only if the programme leaves slack, and it's gated so
        it can never overrun), so reserving room for it would wrongly bloat every
        slot. Falls back to the plain ident when no sequence is active."""
        if start_min is None:
            return self._junction_ident_seconds()
        if moment == "programme_junction" and self._opening_introduces(start_min):
            return 0.0
        try:
            import saved_sequences
            seq = saved_sequences.sequence_for_moment(moment, self._slot_datetime(start_min))
        except Exception:  # noqa: BLE001
            seq = None
        if not seq:
            return self._junction_ident_seconds()
        rules = self._advert_rules()
        total = sum(self._estimate_step_seconds(s, rules)
                    for s in seq.get("steps", []) if not s.get("possibility"))
        # A little headroom so a long TTS line / extra spot can't push real
        # airtime past the reservation.
        return total + 5.0 if total > 0 else self._junction_ident_seconds()

    # --- Rundown: a projected element-by-element timeline of a day -----------
    _RUNDOWN_AVG_SPOT_SECS = 30.0   # typical advert length, for predicting spot counts

    def _predict_spots(self, target_secs: float) -> int:
        """Predicted number of adverts in a break of `target_secs` (they're
        chosen dynamically at air time to fill the budget, so this is just an
        estimate for the rundown display)."""
        return max(1, round((target_secs or 0) / self._RUNDOWN_AVG_SPOT_SECS))

    def _advert_titles_detail(self, adverts: Optional[List[str]], target_secs: float) -> str:
        """Rundown 'detail' string for an ad break: real titles when the
        adverts have already been pre-resolved at schedule-build time (see
        _resolve_day_adverts), else the old '~N adverts' estimate — kept as
        a fallback for a schedule generated before that existed."""
        if adverts is not None:
            if not adverts:
                # Resolved, deliberately empty — the junction had no room for a
                # break (see _junction_tail_room_seconds). Say so, rather than
                # falling through to a "~N adverts" estimate that won't air.
                return "no adverts (no room in the junction)"
            from title_utils import clean_title
            titles = [clean_title(Path(p).stem) or Path(p).stem for p in adverts]
            return ", ".join(titles)
        n = self._predict_spots(target_secs)
        return f"~{n} adverts"

    @staticmethod
    def _vo_detail(step: dict, speaks: bool) -> str:
        """What the Rundown should say is SPOKEN over this step.

        An explicit `voiceover` on the step is known now, so quote it. The
        default continuity line is not: it is picked from a phrase pool (or
        written by the LLM) on a priming thread shortly before air, so claiming
        a specific sentence here would be a guess the Rundown presented as
        fact. Say which it is instead."""
        if not speaks:
            return ""
        vo = (step.get("voiceover") or "").strip()
        if vo:
            return f"says: \u201c{vo}\u201d"
        return "spoken: default continuity line, written just before air"

    def _rundown_step(self, step: dict, rules: dict, announcing: bool = True,
                      resolved_adverts: Optional[List[str]] = None) -> Dict[str, Any]:
        """One junction-sequence step as a rundown element {kind,label,dur,detail}.
        `announcing` is False for a closedown sequence — see _estimate_step_seconds.
        `resolved_adverts`: the pre-picked advert paths for THIS step, if it's
        an advert_break and the day's build has already resolved them."""
        stype = step.get("type")
        dur = self._estimate_step_seconds(step, rules, announcing=announcing)
        poss = " (if room)" if step.get("possibility") else ""
        if stype == "advert_break":
            if resolved_adverts is not None:
                # Real pre-resolved spots — show what will actually air, not the
                # break_target+45 reservation estimate (which stayed at ~405s
                # even after the break was clamped to nothing, so the rundown
                # kept drawing an ad break that no longer existed).
                import duration_cache
                dur = sum(duration_cache.get_duration(p, probe=False) or 0.0
                          for p in resolved_adverts)
            detail = self._advert_titles_detail(resolved_adverts, float(rules.get("break_target_seconds", 150)))
            return {"kind": "advert-break", "label": "Ad break", "dur": dur, "detail": detail,
                    # None (not []) when nothing was ever resolved — see
                    # _expand_advert_rows, which reads the difference.
                    "paths": (list(resolved_adverts) if resolved_adverts is not None else None)}
        if stype == "filler":
            return {"kind": "programme", "label": "Short filler programme" + poss,
                    "dur": dur, "detail": "picked from the filler library at air time"}
        if stype == "weather":
            w = step.get("when") or "today"
            segs = [w] if isinstance(w, str) else list(w)
            label = "Weather — " + " then ".join(str(x).lower() for x in segs)
            # The weather line IS known now — it is built from the cached
            # figures, not written at air time — so quote it.
            try:
                import weather_report
                spoken = "; ".join(filter(None, (weather_report.spoken_forecast(str(x).lower())
                                                 for x in segs)))
            except Exception:  # noqa: BLE001
                spoken = ""
            return {"kind": "card", "label": label + " + VO" + poss, "dur": dur,
                    "detail": (f"says: \u201c{spoken}\u201d" if spoken
                               else f"live forecast, spoken ({len(segs)} card(s))")}
        if stype == "bumper":
            name = Path(step["path"]).stem if step.get("path") else "Break bumper"
            # Carry the file through so the Rundown can link it to its Library
            # entry, same as a programme or an individual advert.
            return {"kind": "bumper", "label": name, "dur": dur, "path": step.get("path") or None}
        if stype in ("coming_up", "on_tomorrow"):
            n = int(step.get("count") or 3)
            lbl = "Coming up later" if stype == "coming_up" else "On tomorrow"
            return {"kind": "promo", "label": f"{lbl} ({n} slides)" + poss, "dur": dur}
        if stype == "now_next":
            return {"kind": "promo", "label": "Now & next" + poss, "dur": dur}
        if stype == "card":
            name = "Card"
            is_producer_card = step.get("card") == "producer"
            if is_producer_card:
                try:
                    import producer
                    entry = next((a for a in producer.list_producer_templates()
                                  if a.get("id") == step.get("asset_id")), None)
                    if entry:
                        name = entry.get("name") or "Card"
                except Exception:  # noqa: BLE001
                    pass
            # Match _card_with_default_vo: a Producer card's default line only
            # speaks when a programme is starting (announcing) — a closedown
            # card (e.g. a clock template) stays silent, not "+ VO".
            speaks = bool(step.get("voiceover")) or (not step.get("mute")
                        and (announcing if is_producer_card else True))
            vo = " + VO" if speaks else ""
            return {"kind": "card", "label": name + vo + poss, "dur": dur,
                    "detail": self._vo_detail(step, speaks)}
        if stype in ("ident_vo", "ident"):
            # A step can pin a SPECIFIC ident (ident_path) — link that one. A
            # step that leaves it to chance picks at air time, so there's no
            # file to point at and the row stays plain text.
            ipath = step.get("ident_path") or step.get("path") or None
            name = Path(ipath).stem if ipath else "Station ident"
            speaks = not step.get("mute")
            return {"kind": "ident", "label": name + ("" if step.get("mute") else " + VO") + poss,
                    "dur": dur, "path": ipath,
                    "detail": self._vo_detail(step, speaks)}
        if stype == "fade":
            return {"kind": "fade", "label": "Fade to black", "dur": dur}
        if stype == "clock":
            return {"kind": "clock", "label": "Clock", "dur": dur}
        if stype in ("break_end_card", "break_resume_card"):
            return {"kind": "card", "label": "Break card", "dur": dur}
        # Plain media steps (programme/film/advert/ident/bumper with an explicit
        # file) — label them by filename and link them.
        spath = step.get("path")
        if spath:
            return {"kind": stype or "step", "label": Path(spath).stem + poss,
                    "dur": dur, "path": spath}
        return {"kind": stype or "step", "label": (stype or "step") + poss, "dur": dur}

    def _real_break_points(self, media_path: Optional[str]) -> List[float]:
        """Detected/hand-entered cut points for a file, from its metadata
        sidecar — the same source direct_playout._real_break_points reads, so
        the Rundown can place breaks exactly where playout will."""
        if not media_path:
            return []
        raw: List[float] = []
        try:
            from metadata_store import MetadataStore, find_source_for_path
            found = find_source_for_path(getattr(self.media_scanner, "sources", {}), media_path)
            if found:
                source_name, source = found
                meta = MetadataStore().load(source_name, source["path"], media_path) or {}
                raw = [float(x) for x in (meta.get("break_points") or [])]
        except Exception:  # noqa: BLE001
            raw = []
        # In programme time, with any inserted break's position added — see
        # inserted_breaks.content_break_points; unchanged for other files.
        try:
            import duration_cache
            import inserted_breaks
            return inserted_breaks.content_break_points(
                media_path, raw, duration_cache.get_duration(media_path, probe=False, raw=True) or 0.0)
        except Exception:  # noqa: BLE001
            return raw

    def _banded_break_times(self, media_path: Optional[str], total: float,
                            rules: Dict[str, Any]) -> List[float]:
        """Where playout WILL cut a programme that has no stored break_plan.

        Mirrors direct_playout._play_programme_with_breaks' "no slot-fill plan"
        branch exactly — same banded count, same choose_break_times() placement
        against the same detected points — so the Rundown shows the real part
        boundaries instead of one unbroken block. Without this a film listed as
        a single 83-minute row actually aired as four parts with three breaks,
        which is precisely what makes the Rundown impossible to follow against
        the live output."""
        if not (rules.get("enabled") and rules.get("within_programme_breaks")) or total <= 0:
            return []
        try:
            from playout.advert_planner import choose_break_times, breaks_for_duration
            n_breaks = breaks_for_duration(total / 60, rules)
            if n_breaks <= 0:
                return []
            min_part_sec = float(rules.get("min_part_minutes", 5)) * 60
            return list(choose_break_times(self._real_break_points(media_path),
                                           n_breaks, total, min_part_sec))
        except Exception:  # noqa: BLE001
            logger.exception("Rundown: could not project banded breaks for %s", media_path)
            return []

    # What plays either side of a mid-programme break's adverts, as
    # plan_with_breaks assembles it: the END OF PART card, a cut to black, the
    # bumper, the spots, another cut to black, then the PART N+1 card. All of it
    # is real airtime the Rundown used to leave out, so a break read ~11s shorter
    # than it airs and the tab drifted against the clock across a programme.
    _BREAK_CARD_SECONDS = 3.5          # title_card.build_title_card's own default
    _BREAK_BLACKOUT_SECONDS = 0.5      # advert_rules "blackout_seconds" default

    def _bumper_seconds(self) -> float:
        """Typical bumper length, from the real bumpers source. Which bumper
        plays is picked at air time, so the Rundown can only show a
        representative length — the median of what's actually there."""
        cached = getattr(self, "_bumper_secs_cache", None)
        if cached is not None:
            return cached
        secs = 0.0
        try:
            import duration_cache
            ds = sorted(d for d in (duration_cache.get_duration(i.get("path"), probe=False)
                                    for i in (self.media_scanner.scan_source("bumpers") or []))
                        if d)
            if ds:
                secs = ds[len(ds) // 2]
        except Exception:  # noqa: BLE001 — no bumpers source, or none scanned yet
            secs = 0.0
        self._bumper_secs_cache = secs
        return secs

    def _break_furniture_rows(self, part_no: Optional[int], parts_total: Optional[int]):
        """(before, after) — the rows that bracket a mid-programme break's
        adverts. Named for what a viewer actually sees, so the tab reads as a
        running order rather than a list of unexplained gaps."""
        rules = self._advert_rules()
        black = float(rules.get("blackout_seconds", self._BREAK_BLACKOUT_SECONDS)) \
            if rules.get("blackout_enabled", True) else 0.0
        bumper = self._bumper_seconds()
        end_label = f"End of part {part_no} — caption" if part_no else "End of part — caption"
        back_label = (f"Part {part_no + 1} — caption" if part_no
                      else "Back after the break — caption")
        if parts_total and part_no:
            end_label = f"End of part {part_no} of {parts_total} — caption"
            back_label = f"Part {part_no + 1} of {parts_total} — caption"
        before = [{"kind": "card", "label": end_label, "dur": self._BREAK_CARD_SECONDS}]
        if black:
            before.append({"kind": "fade", "label": "Cut to black", "dur": black})
        if bumper:
            before.append({"kind": "bumper", "label": "Break bumper", "dur": bumper,
                           "detail": "one of the bumpers, picked at air time"})
        after = []
        if black:
            after.append({"kind": "fade", "label": "Cut to black", "dur": black})
        after.append({"kind": "card", "label": back_label, "dur": self._BREAK_CARD_SECONDS})
        return before, after

    def _with_break_furniture(self, rows: List[Dict[str, Any]],
                              part_no: Optional[int], parts_total: Optional[int]):
        """A mid-programme break's rows, bracketed by the caption cards, cuts to
        black and bumper that really air around the spots. The break's own header
        row (zero length — see _expand_advert_rows) stays first so the block still
        reads as one break."""
        before, after = self._break_furniture_rows(part_no, parts_total)
        if rows and not rows[0].get("dur"):
            return [rows[0]] + before + rows[1:] + after
        return before + rows + after

    def _expand_advert_rows(self, el: Dict[str, Any]) -> List[Dict[str, Any]]:
        """An ad-break row -> a header plus ONE ROW PER ADVERT, each with its
        real duration and its own file path, so every spot is individually
        visible and individually editable in the Rundown rather than being
        buried in a comma-separated detail string.

        `paths` absent/None means NEVER RESOLVED — a schedule built before
        adverts were pre-resolved, or a break playout will draw for live. Those
        pass through untouched: there's nothing to expand and the header's own
        estimate is the best guess available.

        `paths` present but EMPTY is the opposite: the build resolved this break
        and deliberately put nothing in it (no room at the junction, or the
        clock hour's advert ceiling was already spent — see
        _trim_to_hour_ceiling). That break airs as its furniture alone, so the
        header must stop claiming a full break's worth of airtime. It used to,
        and the phantom time showed up both in the Rundown and in the compliance
        scan as advertising that was never going to be broadcast."""
        paths = el.get("paths")
        if paths is None:
            return [el]
        if not paths:
            empty = dict(el)
            empty["dur"] = 0.0
            empty["detail"] = "no adverts — the hour's allowance is spent"
            empty.pop("paths", None)
            return [empty]
        import duration_cache
        from title_utils import clean_title
        header = dict(el)
        header["dur"] = 0.0            # the spots below carry the real time
        header["detail"] = f"{len(paths)} advert{'s' if len(paths) != 1 else ''}"
        header.pop("paths", None)
        rows = [header]
        for path in paths:
            secs = duration_cache.get_duration(path, probe=False) or 0.0
            stem = Path(path).stem
            rows.append({
                "kind": "advert",
                "label": clean_title(stem) or stem,
                "dur": round(float(secs), 1),
                "path": path,
            })
        return rows

    def _gap_advert_rows(self, paths: List[str], idx: int) -> List[Dict[str, Any]]:
        import duration_cache
        return self._expand_advert_rows(
            {"kind": "break", "label": "Ad break",
             "dur": sum(duration_cache.get_duration(p, probe=False) or 0 for p in paths),
             "detail": "", "paths": list(paths), "ads_ref": ("gap", idx, 0)})

    @staticmethod
    def _one_weather_card(seq: dict) -> List[dict]:
        """The sequence's steps with its weather cards cut to the one that airs
        (direct_playout._apply_weather_rotation shows them in turn)."""
        steps = list(seq.get("steps") or [])
        if str(seq.get("weather_rotation") or "rotate").lower() != "rotate":
            return steps
        try:
            import producer
            weather = {a.get("id") for a in producer.list_producer_templates()
                       if any(str(k).startswith("weather") for k in (a.get("kinds") or []))}
        except Exception:  # noqa: BLE001
            return steps
        out, seen = [], False
        for s in steps:
            if s.get("type") == "weather" or s.get("asset_id") in weather:
                if seen:
                    continue
                seen = True
            out.append(s)
        return out

    def build_day_rundown(self, slots: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Expand a day's schedule into a projected element-by-element timeline:
        each programme, the junction sequence before it (bumper / ad break /
        promo / card), and its mid-programme breaks — every element with a
        predicted airtime and duration, and predicted advert counts. Deterministic
        pieces (junctions, break positions/lengths) are exact; the adverts
        themselves are chosen at air time, so their COUNT is an estimate."""
        import saved_sequences
        import duration_cache
        from title_utils import clean_title
        rules = self._advert_rules()
        prog_types = ("programs", "program", "programme", "films", "film")
        def _slot_secs(s):
            return self._time_to_minutes(s.get("time", "00:00")) * 60
        # BROADCAST order, not time-of-day order — the fourth place this has had
        # to be got right, alongside _wrap_index/_overrun_into_next_day here,
        # direct_playout._split_broadcast_day/_running_order and script.js's
        # wrapIndex/broadcastOrder. All five must stay in step.
        #
        # A day's array is two runs: everything up to midnight, then the
        # after-midnight tail that finishes that day's night. Flat-sorting threw
        # the tail to the FRONT, so the Sunday rundown opened with the 01:07
        # programme that actually closes Sunday night — reported 2026-08-10 as
        # "golden girls is being shown at the start of sunday, and it's not,
        # it's the start of monday".
        #
        # The tail is anchored a DAY LATER (+86400) rather than merely moved to
        # the end. That is what makes the rest of the function come out right:
        # `day_offset` then reports 1 for those rows, as its own comment below
        # requires, and the next_start cap spans midnight instead of going
        # negative — the last evening programme's window is capped by the tail's
        # real start rather than by a time seventeen hours in its past.
        slots = list(slots or [])
        w = self._wrap_index(slots)
        if w < 0:
            slots = sorted(slots, key=_slot_secs)
            slot_secs = [float(_slot_secs(s)) for s in slots]
        else:
            head = sorted(slots[:w], key=_slot_secs)
            tail = sorted(slots[w:], key=_slot_secs)
            slots = head + tail
            slot_secs = ([float(_slot_secs(s)) for s in head]
                         + [float(_slot_secs(s)) + 24 * 3600 for s in tail])
        out: List[Dict[str, Any]] = []

        # The slot currently being expanded — lets emit() tag programme rows with
        # the file they come from without threading it through every call site.
        cur_slot: Dict[str, Any] = {}

        def emit(t: float, el: Dict[str, Any]) -> float:
            e = dict(el)
            if e.get("kind") == "programme" and "path" not in e:
                if cur_slot.get("path"):
                    e["path"] = cur_slot["path"]
                if cur_slot.get("source"):
                    e["source"] = cur_slot["source"]
            e["time"] = self._minutes_to_time(int(t // 60) % (24 * 60))
            # Exact start, in seconds since midnight. "time" is only HH:MM, so a
            # junction's fade/bumper/advert/promo/card all render as the same
            # minute and a minute-resolution "is this on air now?" test matches
            # every one of them at once. The UI marks the CURRENT item, so it
            # needs the real boundary, not the displayed one.
            e["start_secs"] = round(float(t) % (24 * 3600), 1)
            # Which CALENDAR day this element lands on, relative to the day being
            # built: 0 = this day, 1 = it has run past midnight into tomorrow.
            # A day's last slot routinely overruns (a late film plus its breaks),
            # and because start_secs is wrapped above, tomorrow 01:21 carries the
            # same start_secs as TODAY 01:21. The "is this on air now?" test then
            # matched both, and since the overrun rows sit at the END of the list
            # they won the match — the Rundown highlighted, and auto-scrolled to,
            # tomorrow's tail instead of what was actually on air. Consumers must
            # check this before treating start_secs as a time of day.
            e["day_offset"] = int(float(t) // (24 * 3600))
            e["dur"] = round(float(e.get("dur", 0)), 1)
            out.append(e)
            return t + float(el.get("dur", 0))

        # True once the PRECEDING slot in the loop was itself a programme — that
        # slot's own real content/breaks always land short of ITS OWN listed
        # duration by exactly the following junction's length (the file/break
        # machinery has no idea a junction exists, so it just plays for its own
        # content+breaks seconds — see schedule_generator._plan_programme_slot/
        # _programme_slot_minutes), leaving that much genuine slack at its tail.
        # direct_playout.run() spends that slack on THIS programme's own
        # introduction instead of playing it at this slot's own head (see the
        # 2026-07-2x "programmes must start bang on the hour" fix) — so this
        # rundown must show the SAME thing: the junction rendered BACKWARDS,
        # ending exactly at this slot's own listed time, with content starting
        # right there. Only the very first programme of a run (nothing before
        # it that could have reserved the slack — right after a closedown, or
        # literally the day's first entry) keeps the OLD forward rendering
        # (junction AT the listed time, delaying content) — direct_playout
        # keeps the same exemption, for the same reason.
        prev_was_prog = False
        # Where the previous programme slot's own content actually finished, so
        # the leftover before the next junction can be shown — see the slack
        # block below. None for anything that fills its slot by construction (a
        # closedown sustains, an adverts slot is its own length).
        prev_end: Optional[float] = None
        for idx, slot in enumerate(slots):
            cur_slot["path"] = slot.get("media") or slot.get("path")
            cur_slot["source"] = slot.get("source")
            t = slot_secs[idx]              # anchor each slot at its published time
                                            # (a day later for the after-midnight tail)
            stype = slot.get("type")
            is_prog = stype in prog_types
            title = clean_title(slot.get("title")) or (slot.get("title") or stype or "")
            # Where the NEXT slot is published to start — used below to cap a
            # programme's own trailing content length. A slot's real (probed)
            # file duration can mismatch what the scheduler budgeted it, in
            # either direction (confirmed live 2026-07-25: a film scheduled
            # for 163min was really ~130min and finished early, triggering
            # gap-fill; the same mismatch running the OTHER way — content
            # longer than budgeted — was showing this trailing segment's
            # displayed window run well past the next slot's own start,
            # so the Rundown tab's now-highlight matched multiple overlapping
            # rows at once). direct_playout truncates at the next slot's
            # wall-clock boundary regardless of remaining file content, so
            # cap the displayed duration the same way — this is display-only,
            # it doesn't touch content selection/breaks.
            next_start = slot_secs[idx + 1] if idx + 1 < len(slots) else None
            if is_prog:
                # A junction (the assigned programme_junction sequence, or a plain
                # ident if none) plays before EVERY programme. A no_breaks slot (a
                # short junction-gap filler) is the one exception: its slot was
                # budgeted assuming just the plain ident lead-in (see
                # _programme_slot_minutes(no_breaks=True)), and direct_playout.
                # run()'s use_prog_junction excludes it for exactly that reason —
                # match it here too.
                seq = None
                if not slot.get("no_breaks"):
                    try:
                        seq = saved_sequences.sequence_for_moment("programme_junction", self._slot_datetime(int(t // 60)))
                    except Exception:  # noqa: BLE001
                        seq = None
                if seq:
                    intro_rows = [{"kind": "junction", "label": f"Junction → {title}",
                                   "dur": 0, "detail": seq.get("name")}]
                    gap_adverts = slot.get("gap_fill_adverts") or []
                    any_adverts = bool(gap_adverts or slot.get("junction_adverts")
                                       or slot.get("junction_adverts") is None)
                    has_break = any(s.get("type") == "advert_break" for s in seq.get("steps", []))
                    for step in self._one_weather_card(seq):
                        # No adverts, no bumpers: direct_playout leaves them out.
                        if step.get("type") == "bumper" and has_break and not any_adverts:
                            continue
                        el = self._rundown_step(step, rules,
                                                resolved_adverts=(slot.get("junction_adverts")
                                                                  if step.get("type") == "advert_break" else None))
                        # Provenance, so _trim_to_hour_ceiling can find the list
                        # in the SCHEDULE that produced this row (see there).
                        if step.get("type") == "advert_break":
                            el["ads_ref"] = ("junction", idx, 0)
                        elif step.get("type") in ("coming_up", "on_tomorrow"):
                            # What they run to on air; the estimate is a reservation.
                            el["dur"] = 4.5 * int(step.get("count") or 3)
                        intro_rows.extend(self._expand_advert_rows(el))
                        if step.get("type") == "advert_break" and gap_adverts:
                            # One run: playout airs the gap's adverts in the same
                            # break, inside the bumpers (_booked_spots).
                            intro_rows.extend(self._gap_advert_rows(gap_adverts, idx))
                            gap_adverts = []
                    if slot.get("promo_reel"):
                        # After the break and the bumper that closes it, before
                        # the rest: where direct_playout puts it.
                        at = max([i for i, r in enumerate(intro_rows)
                                  if r.get("kind") in ("advert-break", "advert", "bumper", "break")] or [0]) + 1
                        intro_rows.insert(at, {"kind": "promo", "label": "Promo reel: later this evening",
                                               "dur": float(slot["promo_reel"]),
                                               "detail": "clips from the evening's programmes, made overnight"})
                else:
                    gap_adverts = slot.get("gap_fill_adverts") or []
                    intro_rows = [{"kind": "ident", "label": f"Station ident → {title}",
                                   "dur": self._junction_ident_seconds()}]
                # A resolved inter-programme gap-fill (see
                # schedule_generator._pad_to_nice_start) airs just BEFORE the
                # junction — not its own schedule row (that broke tail-
                # attribution, see the docstring there), so it's synthesized
                # as a display-only leading row here instead.
                # (Only where there is no break in the junction to join.)
                if gap_adverts:
                    intro_rows = self._gap_advert_rows(gap_adverts, idx) + intro_rows
                if prev_was_prog:
                    jt = t - sum(r.get("dur", 0) for r in intro_rows)
                    # SLACK. A programme's file is routinely shorter than the slot
                    # budgeted for it, and what's left over is real airtime:
                    # direct_playout._play_slack_infill fills it with ad runs and
                    # whatever else fits, then a last-resort ident. The Rundown
                    # modelled the slot as if the programme filled it, so that
                    # stretch was simply BLANK on the tab — live 2026-07-30, "A
                    # Dirty Shame" (88.8min of file in a 122min slot) left the
                    # tab showing nothing from 14:22 to 14:31 while playout
                    # logged "Filling 535s to the next slot" and put nine minutes
                    # of adverts to air. Which spots they'll be is a live draw,
                    # exactly like a break's, so it's shown the same way: one row
                    # carrying the estimate.
                    filler_shape = False
                    if prev_end is not None and jt - prev_end >= _RUNDOWN_MIN_GAP_SECONDS:
                        gap = jt - prev_end
                        ident_secs = float(self._junction_ident_seconds())
                        if seq and gap >= _RUNDOWN_FILLER_MIN_SECONDS + ident_secs:
                            # A filler is a programme of its own on air
                            # (direct_playout._junction_with_filler): the junction
                            # in full, the filler, then the ident (or another
                            # break, room allowing) into this programme.
                            filler_shape = True
                            gt = prev_end
                            for r in intro_rows:
                                gt = emit(gt, r)
                            gt = emit(gt, {
                                "kind": "programme",
                                "label": "Filler programme, picked at air time",
                                "dur": gap - ident_secs,
                                "detail": "a short programme from the filler library, announced "
                                          "by the junction; then another break if there is room",
                            })
                            emit(gt, {"kind": "ident", "label": f"Station ident → {title}",
                                      "dur": ident_secs})
                        elif seq:
                            # Too short for a programme: adverts added to the
                            # junction's own break.
                            if slot.get("gap_ads_capped"):
                                # The hour's adverts are spent: playout uses this
                                # for anything but advertising.
                                emit(prev_end, {"kind": "promo",
                                                "label": "Public information film or short filler",
                                                "dur": gap, "detail": "picked at air time"})
                            else:
                                emit(prev_end, {"kind": "advert",
                                                "label": "More adverts, added to the break",
                                                "dur": gap, "detail": "drawn at air time",
                                                "live_slot": idx})
                        else:
                            gt = prev_end
                            # NOT adverts. The advert side of a gap is booked and
                            # listed by name above, capped at one break's length;
                            # what's left over is filled at air time with REAL
                            # content — a short programme that fits, else a promo —
                            # by direct_playout._play_slack_infill. Calling this
                            # "adverts" overstated the ad load by up to 20 minutes a
                            # stretch once the cap was in, so it says what it is.
                            gt = emit(gt, {
                                "kind": "programme",
                                "label": "Gap — short programme or promo, picked at air time",
                                "dur": gap,
                                "detail": "whatever fits from the filler library",
                            })
                    if not filler_shape:
                        for r in intro_rows:
                            jt = emit(jt, r)
                    # t (content's own start) is untouched — it stays exactly the
                    # slot's own listed time, matching direct_playout's content
                    # starting immediately with no head-junction of its own.
                else:
                    for r in intro_rows:
                        t = emit(t, r)
                content = (duration_cache.get_duration(slot.get("media") or slot.get("path"), probe=False)
                           or float(slot.get("duration", 0)) * 60)
                bp = slot.get("break_plan")
                # A break booked with no adverts is one the programme does not
                # take (see _proper_break): it plays straight through, no cards.
                taken = [(j, b) for j, b in enumerate(bp or [])
                         if b.get("adverts") is None or b["adverts"]]
                if bp and not taken:
                    t = emit(t, {"kind": "programme", "label": title, "media_start": 0.0,
                                 "dur": (content if next_start is None
                                         else max(0.0, min(content, next_start - t)))})
                elif bp:
                    cursor = 0.0
                    for i, (ref_i, b) in enumerate(taken):
                        at = float(b.get("at", 0))
                        t = emit(t, {"kind": "programme",
                                     "label": f"{title} — part {i + 1} of {len(taken) + 1}",
                                     "dur": max(0.0, at - cursor), "media_start": cursor})
                        cursor = at
                        target = float(b.get("target") or rules.get("break_target_seconds", 150))
                        detail = "bumper → " + self._advert_titles_detail(b.get("adverts"), target) + " → resume card"
                        rows = self._expand_advert_rows(
                            {"kind": "break", "label": "Mid-programme ad break", "dur": target,
                             "detail": detail, "paths": b.get("adverts"),
                             "ads_ref": ("plan", idx, ref_i)})
                        for row in self._with_break_furniture(rows, i + 1, len(taken) + 1):
                            t = emit(t, row)
                    tail_dur = max(0.0, content - cursor)
                    if next_start is not None:
                        tail_dur = max(0.0, min(tail_dur, next_start - t))
                    t = emit(t, {"kind": "programme",
                                 "label": f"{title} — part {len(taken) + 1} of {len(taken) + 1}",
                                 "dur": tail_dur, "media_start": cursor})
                else:
                    dur = content
                    if next_start is not None:
                        dur = max(0.0, min(dur, next_start - t))
                    # No stored plan, but playout still splits this on the
                    # length band — project the same cuts so the Rundown lines
                    # up with what actually airs.
                    # A gap filler is marked no_breaks and plays straight through:
                    # listing breaks for it claimed 140 s of adverts apiece that
                    # never air, and made it look that much longer.
                    cuts = [] if slot.get("no_breaks") else [c for c in self._banded_break_times(
                        slot.get("media") or slot.get("path"), dur, rules) if 0 < c < dur]
                    booked_runs = slot.get("banded_adverts") or []
                    cuts = [(j, c) for j, c in enumerate(cuts)
                            if j >= len(booked_runs) or booked_runs[j]]
                    if not cuts:
                        t = emit(t, {"kind": "programme", "label": title, "dur": dur,
                                     "media_start": 0.0})
                    else:
                        target = float(rules.get("break_target_seconds", 150))
                        parts = len(cuts) + 1
                        cursor = 0.0
                        # Banded breaks are pre-resolved at build time too now
                        # (see _resolve_day_adverts) — one list per cut, in
                        # order — so each one lists its real spots exactly like
                        # a break_plan / junction / gap break. Falls back to the
                        # old "~N adverts" estimate for a schedule generated
                        # before that existed.
                        banded = slot.get("banded_adverts") or []
                        for i, (ref_i, at) in enumerate(cuts):
                            t = emit(t, {"kind": "programme",
                                         "label": f"{title} — part {i + 1} of {parts}",
                                         "dur": max(0.0, at - cursor), "media_start": cursor})
                            cursor = at
                            # A MISSING entry (the list is shorter than the cuts)
                            # was never resolved — playout draws live there, so
                            # show the estimate. (An entry that is present but
                            # empty is a break not taken: left out above.)
                            spots = banded[ref_i] if ref_i < len(banded) else None
                            rows = self._expand_advert_rows(
                                {"kind": "break", "label": "Mid-programme ad break",
                                 "dur": target,
                                 "detail": self._advert_titles_detail(spots, target),
                                 "paths": (list(spots) if spots is not None else None),
                                 "ads_ref": ("banded", idx, ref_i)})
                            for row in self._with_break_furniture(rows, i + 1, parts):
                                t = emit(t, row)
                        t = emit(t, {"kind": "programme",
                                     "label": f"{title} — part {parts} of {parts}",
                                     "dur": max(0.0, dur - cursor), "media_start": cursor})
            elif stype == "closedown":
                # Expand this into its own sign-off sequence steps too (matching the
                # detail given to a programme_junction) — a closedown is just as much
                # a scheduled "insert" as a break/junction, and a single opaque block
                # here was the least informative row on the whole tab. The sequence's
                # LAST step is SUSTAINED (looped) to fill whatever's left of the slot
                # (see direct_playout._sustain_step_to) — real airtime, not a fixed
                # render length — so its duration is whatever remains once the head
                # steps are accounted for, never the estimator's raw guess.
                total = float(slot.get("duration", 0)) * 60
                seq = None
                if slot.get("away"):
                    emit(t, {"kind": "closedown", "label": f"{title} has this channel", "dur": total})
                    prev_was_prog, prev_end = False, None
                    continue
                try:
                    seq = saved_sequences.sequence_for_moment("closedown", self._slot_datetime(int(t // 60)))
                except Exception:  # noqa: BLE001
                    seq = None
                steps = list(seq.get("steps", [])) if seq else []
                if not steps:
                    emit(t, {"kind": "closedown", "label": "Closedown", "dur": total})
                else:
                    ct = t
                    for i, step in enumerate(steps):
                        el = self._rundown_step(step, rules, announcing=False)
                        if i == len(steps) - 1:
                            el["dur"] = max(0.0, total - (ct - t))
                            el["label"] += " (sustained overnight)"
                        ct = emit(ct, el)
            elif stype in ("adverts", "advert"):
                dur = float(slot.get("duration", 0)) * 60
                detail = self._advert_titles_detail(slot.get("adverts"), dur)
                for row in self._expand_advert_rows(
                        {"kind": "break", "label": "Ad break", "dur": dur, "detail": detail,
                         "paths": (list(slot["adverts"]) if slot.get("adverts") is not None
                                   else None)}):
                    emit(t, row)
            else:
                emit(t, {"kind": stype or "slot", "label": title, "dur": float(slot.get("duration", 0)) * 60})
            prev_was_prog = is_prog
            prev_end = t if is_prog else None
        return out

    def _programme_slot_minutes(self, file_secs: float, no_breaks: bool = False,
                                start_min: Optional[int] = None) -> int:
        """EPG duration (whole minutes) whose budget COVERS a programme's true
        playout airtime so the wall-clock cut never truncates it: the file
        itself, the leading junction (the assigned programme_junction SEQUENCE —
        bumper/adverts/card — or a plain ident if none, see
        _junction_sequence_seconds), plus the mid-programme ad breaks playout
        will splice in — none when `no_breaks` (a junction gap-filler that plays
        straight through, marked so the direct engine skips breaks).

        `start_min` (minutes-of-day) lets the junction budget reflect the
        SEQUENCE active at that time; omit it and it falls back to the plain
        ident budget (old behaviour).

        Rounded UP: any partial minute of slack surfaces as a small early start
        at the next junction, which the engine simply plays into (it never
        waits, so there's no dead air) — the safe direction. Rounding
        to-nearest, as the older file_min + _estimate_break_minutes did, could
        land the budget BELOW real airtime and chop the end off the programme
        (or its closing ad break / junction ident)."""
        rules = self._advert_rules()
        # A no_breaks slot is an opportunistic gap-filler (see _pick_short_filler)
        # — keep it on the plain-ident budget as before; the full junction budget
        # is for real programme slots, whose timing is what must stay honest.
        lead = self._junction_ident_seconds() if no_breaks else self._junction_sequence_seconds(start_min)
        if no_breaks or not (rules.get("enabled") and rules.get("within_programme_breaks")):
            n = 0
        else:
            from playout.advert_planner import breaks_for_duration
            n = breaks_for_duration(file_secs / 60.0, rules)
        # Per break: the ad-run target plus the fixed furniture around it
        # (bumper, END/PART cards, blackout beats) ≈ 25s — deliberately a hair
        # over what _play_break really airs, so the budget covers it.
        per_break = float(rules.get("break_target_seconds", 150)) + 25.0
        total = file_secs + lead + n * per_break
        return max(1, math.ceil(total / 60.0))

    def _plan_programme_slot(self, file_secs: float, start_min: int, limit_min: int):
        """Size a programme's slot to fill to the next :00/:30 with slot-filling
        ad breaks (UK-TV style: a 20-min show becomes a 30-min slot with a break
        at 10 min + a closing break, not a trailing test card). Returns
        (slot_minutes, break_plan): `break_plan` is a list of {at, target} secs
        (possibly empty = fill the sliver with a brief continuity card, no
        breaks) when slot-filling applies, or None to fall back to the natural
        length + the old gap padding (a gap too big for ad breaks, or a boundary
        that would run past an anchor / end of day)."""
        rules = self._advert_rules()
        if not (rules.get("break_fill_enabled", True) and rules.get("enabled")
                and rules.get("within_programme_breaks")):
            return self._programme_slot_minutes(file_secs, start_min=start_min), None
        content_min = file_secs / 60.0
        # The junction SEQUENCE that introduces this programme plays inside its
        # slot too, so the slot must reach a grid mark that fits content +
        # junction (not just content) — otherwise the junction eats the
        # programme's tail.
        lead = self._junction_sequence_seconds(start_min)
        # Which grid the slot stretches to. This used to be :00/:30 only, and
        # that single choice was the station's biggest source of advertising: a
        # 45-min episode starting at :00 was stretched to a 60-min slot, and
        # plan_slot_breaks spends the WHOLE resulting gap on adverts — ~14 min
        # of them in that one hour, against a 6-minute code. On the ten-minute
        # grid the same episode takes a 50-minute slot and the gap is ~4 min.
        # The grid is a preference, not a promise: a programme is never
        # truncated to reach one, and the fallback path below still applies.
        grid = max(1, int(rules.get("slot_grid_minutes", self.ALIGN_GRID_MINUTES)))
        boundary = int(math.ceil((start_min + (file_secs + lead) / 60.0) / grid) * grid)
        if boundary > limit_min:
            return self._programme_slot_minutes(file_secs, start_min=start_min), None
        slot_min = boundary - start_min
        # Only stretch to the grid if the hour can AFFORD to fill the stretch.
        #
        # plan_slot_breaks spends the whole stretch on advertising, but
        # _resolve_day_adverts later charges every spot to a per-clock-hour
        # ledger (max_advert_seconds_per_hour) and cuts the run short when the
        # hour is spent. The airtime that cut frees has no owner: it becomes
        # unlisted slack, and on air it became the black and the holding cards.
        # Measured across the week on 2026-08-03 this was the single biggest
        # source — 310 min/week, 44 min/day, 53% of all slack — and at a 7
        # min/hour ceiling advertising can never cover it, so the honest move
        # is not to create it.
        #
        # The slot's fair share of its hours' allowance is the test. Stretch
        # beyond that and the build is writing a cheque the ceiling will
        # bounce; size to the content instead and let the next slot start when
        # this one really ends.
        stretch_secs = slot_min * 60.0 - (file_secs + lead)
        ceiling_per_hour = rules.get("max_advert_seconds_per_hour")
        if ceiling_per_hour and stretch_secs > 0:
            affordable = float(ceiling_per_hour) * (slot_min / 60.0)
            if stretch_secs > affordable:
                logger.debug("Not stretching %d-min slot at %s to :%02d — the stretch needs "
                             "%.0fs of advertising but the hour only affords %.0fs",
                             slot_min, self._minutes_to_time(start_min), boundary % 60,
                             stretch_secs, affordable)
                return self._programme_slot_minutes(file_secs, start_min=start_min), None
        from playout.advert_planner import plan_slot_breaks, breaks_for_duration
        plan = plan_slot_breaks(file_secs, slot_min * 60.0, rules, lead_secs=lead)
        if plan is None:
            return self._programme_slot_minutes(file_secs, start_min=start_min), None   # too big — filler/pad
        if not plan and breaks_for_duration(content_min, rules) >= 1:
            # A near-slot-filling programme (its content nearly fills the :00/:30
            # slot, so there's no fillable gap for a slot-stretching break) still
            # gets the mid-programme break(s) its duration calls for — the slot is
            # sized to the natural length + banded breaks so nothing is truncated,
            # and the small overrun past the boundary is accepted as drift rather
            # than airing the programme break-free (user choice 2026-07-15: honour
            # breaks_by_duration over tight :00/:30 grid alignment). Was >=2 (long
            # films only); >=1 extends it to ~30-min shows too.
            return self._programme_slot_minutes(file_secs, start_min=start_min), None
        return slot_min, plan


    def _channel_sources(self) -> Dict[str, Any]:
        """The media sources the channel being built may programme from — the
        scheduling half of the choke point direct_playout._channel_sources is
        for playout. `self.channel` is None for the channel currently on air,
        which is what an ordinary rebuild wants.

        Library maintenance never comes through here; see channels.sources_for."""
        try:
            import channels
            return channels.filter_sources(getattr(self.media_scanner, "sources", None),
                                           getattr(self, "channel", None))
        except Exception:  # noqa: BLE001
            return dict(getattr(self.media_scanner, "sources", None) or {})

    @staticmethod
    def _date_for_day_name(day_name: str) -> datetime:
        """The next date (today included) that falls on `day_name`."""
        days = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
        now = datetime.now()
        try:
            delta = (days.index(str(day_name).lower()) - now.weekday()) % 7
        except ValueError:
            delta = 0
        return (now + timedelta(days=delta)).replace(hour=12, minute=0, second=0, microsecond=0)

    def _season_filter(self, items):
        """Drop items belonging to an `only_in_season` season that isn't on
        for the day being built (Christmas films in July). Not cached with
        the items: one generator instance builds a whole week, and the
        week can straddle a season's first or last day."""
        try:
            import seasons
            when = getattr(self, "_season_dt", None) or datetime.now()
            hidden = seasons.hidden_tags(when.date())
            if not hidden or not items:
                return items
            out = []
            for it in items:
                tags = set((it.get("metadata") or {}).get("tags") or [])
                src = it.get("source")
                if src:
                    try:
                        tags |= self.media_scanner._item_tags(src, it)
                    except Exception:  # noqa: BLE001
                        pass
                if not (hidden & {t.lower() for t in tags}):
                    out.append(it)
            return out
        except Exception:  # noqa: BLE001
            return items

    def _channel_items(self, items):
        """Scanned items narrowed to what the channel being built may use —
        the item-level companion to _channel_sources, applied wherever media is
        drawn for SCHEDULING. Folders are what make per-channel idents,
        bumpers and adverts possible, since those are fetched by hard-coded
        source name; see channels.allows_path."""
        try:
            import channels
            return channels.filter_items(items, getattr(self.media_scanner, "sources", None),
                                         getattr(self, "channel", None))
        except Exception:  # noqa: BLE001
            return list(items or [])

    # What the generator's two content BUCKETS mean when the channel has no
    # source literally called "programs" / "films". See _bucket_sources.
    _BUCKET_TYPES = {"programs": ("program", "programs", "programme"),
                     "films": ("film", "films")}

    def _bucket_sources(self, source: str) -> List[str]:
        """The real source(s) behind `source`.

        Programme slots are drawn from a source named "programs" and film slots
        from "films" -- by NAME (source_map). Delete or rename that source and
        every free programme slot comes up empty: on 2026-11-16 the old
        "programs" source was removed after the move to the PiNAS, and Channel A's
        week came out at 12-16 slots a day with "No media for programs,
        inserting filler" logged 101 times, while "PiNAS Programmes" sat unused.

        So a bucket with no source of its own name stands for the channel's
        GENERAL sources of that type: enabled, in the channel's line-up, and
        carrying no source-level tags. A source with its own tags is a themed
        one -- "local news", "background music" -- reached through tag rules and
        recurring slots, never as general programming. Any other name is
        itself."""
        want = self._BUCKET_TYPES.get(source)
        if not want:
            return [source]
        srcs = self._channel_sources()
        own = srcs.get(source)
        if own and own.get("enabled", True):
            return [source]
        general = [n for n, s in srcs.items()
                   if s.get("enabled", True) and (s.get("type") or "").lower() in want
                   and not s.get("tags")]
        if not general:
            return [source]
        logged = self.__dict__.setdefault("_bucket_logged", set())
        if source not in logged:
            logged.add(source)
            logger.info("No '%s' source on this channel — %s slots come from %s",
                        source, source, ", ".join(general))
        return general

    def _filler_source(self) -> str:
        """Where junction-filler shorts come from: a dedicated 'cartoons'
        source if this channel has one configured and enabled, else short items
        found in 'programs'.

        Both names used to be hard-coded against the whole library, which was
        already fragile and became a real fault once a channel may not carry
        that source at all — a kids channel with no 'programs' source would
        have had every filler resolve to nothing. Falls back to any enabled
        source this channel CAN use before giving up on the old default."""
        srcs = self._channel_sources()
        for name in ("cartoons", "programs"):
            src = srcs.get(name)
            if src and src.get("enabled", True):
                return name
        # No source by either name: the programmes BUCKET still resolves to the
        # channel's general programme sources (_bucket_sources). Falling through
        # to "the first programme-type source" picked "local news" on Channel A, which
        # is how Coast to Coast came to fill the afternoons (2026-11-16).
        if self._bucket_sources("programs") != ["programs"]:
            return "programs"
        # Neither default is available to this channel. Prefer any programme
        # source it DOES have, then any content source at all — returning a
        # name the channel cannot use is guaranteed to find nothing, whereas a
        # films source might still hold something short enough. The caller
        # picks by duration, so offering a wider source costs nothing.
        for wanted in (("programs", "program"), ("films", "film")):
            for name, src in srcs.items():
                if src.get("enabled", True) and (src.get("type") or "").lower() in wanted:
                    return name
        return "programs"

    def _pick_short_filler(self, day_name: str, now_min: int, max_minutes: int,
                           closest: bool = False) -> Optional[Tuple[Dict[str, Any], int]]:
        """A short programme (cartoon-length) fitting in `max_minutes`, to pad
        a junction gap with real content instead of wall-to-wall adverts.
        Returns (media, duration_minutes) or None. `closest` looks at every
        known length and keeps to those within a minute of the best fit, for a
        gap whose remainder nothing else is going to fill.

        Durations come from the persistent cache; unknown files are probed
        smallest-file-first (short cartoons are small files) under a probe
        budget, so the first few generations warm the cache instead of
        stalling for minutes on a big library."""
        import duration_cache

        max_minutes = min(max_minutes, self.SHORT_FILLER_MAX_MINUTES)
        if max_minutes < 3:
            return None
        from rules_engine import childrens_too_late
        source = self._filler_source()
        eligible = [
            m for m in self._get_media_with_metadata(source)
            if self._passes_rules(m.get("metadata", {}), day_name, now_min % (24 * 60), "programs")
            and not childrens_too_late(m.get("metadata", {}), now_min)
        ]
        eligible = self._not_elsewhere(eligible)
        candidates = [m for m in eligible if m["path"] not in self.daily_used_content[day_name]]
        candidates = self._within_day_cap(candidates, day_name) if candidates else candidates
        if not candidates:
            # Every short filler has already aired today — repeat one rather
            # than leave the junction to a big "Please Stand By" test card
            # (a re-shown cartoon is far better TV than 20 minutes of colour
            # bars). Worst on days that open early / lean on fillers heavily
            # and on a library with no dedicated 'cartoons' source, where the
            # short-programme pool empties fast.
            candidates = eligible
        if not candidates:
            return None

        def _size(m):
            # Remembered stat (duration_cache.memo_stat): this sort runs over
            # the whole programme pool on every filler search.
            st = duration_cache.memo_stat(m["path"])
            return st.st_size if st is not None else float("inf")

        fits: List[Tuple[Dict[str, Any], int]] = []
        # Known lengths first, in random order. Smallest-file-first below stops
        # at the first six that fit, so the same ten cartoons went round all week.
        random.shuffle(candidates)
        for m in candidates:
            secs = duration_cache.get_duration(m["path"], probe=False)
            if secs:
                mins = self._programme_slot_minutes(secs, no_breaks=True)
                if 3 <= mins <= max_minutes:
                    fits.append((m, mins))
                    if len(fits) >= 6 and not closest:
                        break
        if closest and fits:
            best = max(mins for _m, mins in fits)
            # A minute more to fill beats the same cartoon three times a week.
            fresh = (self._unseen([f for f in fits if f[1] >= best - 1])
                     or self._unseen([f for f in fits if f[1] >= best - 2]))
            if not fresh and max_minutes <= self._SMALL_GAP_MINUTES:
                # Hardly anything is this short: the one cartoon that is went
                # out at the same time every evening. A break or an information
                # film does for a gap this size.
                return None
            fits = fresh or [f for f in fits if f[1] >= best - 1]
        candidates = [] if closest and fits else [] if len(fits) >= 3 else candidates
        candidates.sort(key=_size)
        probes_left = self._FILLER_PROBE_BUDGET
        for m in candidates:
            secs = duration_cache.get_duration(m["path"], probe=False)
            if secs is None:
                if probes_left <= 0:
                    continue
                probes_left -= 1
                secs = duration_cache.get_duration(m["path"])
            if secs is None:
                continue
            # Budget the filler by the airtime it will REALLY take when the
            # direct engine plays it: the file plus the leading junction ident,
            # but NO ad breaks (fillers are marked no_breaks and play straight
            # through — see _pad_to_nice_start). This is what stopped fillers
            # being cut short: they used to be budgeted at raw file minutes yet
            # still got a break spliced in at playout, overrunning the gap.
            mins = self._programme_slot_minutes(secs, no_breaks=True)
            if 3 <= mins <= max_minutes:
                fits.append((m, mins))
                if len(fits) >= 6:  # enough variety to pick from
                    break
        duration_cache.flush()
        if not fits:
            return None
        media, mins = random.choice(self._unseen(fits) or fits)
        self.daily_used_content[day_name].add(media["path"])
        self._note_show_aired(day_name, media.get("path"))
        return media, mins

    def _append_adverts(self, programs: List[Dict[str, Any]], t: int, minutes: int) -> int:
        """Append an adverts padding row (merging into a directly preceding
        adverts row rather than stacking several in the EPG) — capped so
        merging with an adjacent block placed by UNRELATED code (e.g. a
        normal random "adverts" content-type slot immediately followed by
        an alignment topup) can't silently produce a combined block past
        ADS_ONLY_PAD_MAX_MINUTES; _pad_to_nice_start's own calls individually
        respect that cap already, but fusing with something else's adverts
        row bypasses that. May add LESS than `minutes` if the preceding
        block is already at/near the cap — callers that need to reach an
        exact target must check the returned time against what they asked
        for and cover any shortfall themselves (see _pad_to_nice_start)."""
        if minutes <= 0:
            return t
        if programs and programs[-1].get("type") == "adverts" \
                and self._time_to_minutes(programs[-1]["time"]) + programs[-1]["duration"] == t:
            room = max(0, self.ADS_ONLY_PAD_MAX_MINUTES - programs[-1]["duration"])
            add = min(minutes, room)
            if add > 0:
                programs[-1]["duration"] += add
            return t + add
        add = min(minutes, self.ADS_ONLY_PAD_MAX_MINUTES)
        if add > 0:
            programs.append({
                "time": self._minutes_to_time(t),
                "duration": add,
                "type": "adverts",
                "source": "adverts",
                "title": "Advertisement",
            })
        return t + add

    def _pad_to_nice_start(self, programs: List[Dict[str, Any]], day_name: str,
                           t: int, limit: int) -> Tuple[int, Optional[List[str]]]:
        """Pad from `t` so the next programme starts at a 'nice' time,
        preferring the next :00/:30 and falling back to the nearest
        :10/:20/:40/:50 (12:40 is fine; 12:07 or 12:25 are not — a 5-minute
        mark is never used as a fallback, only the tens-of-minutes grid).
        Never pads past `limit` (an upcoming recurring anchor / end of day).

        Fills as much of the gap as it can with REAL short content (a cartoon
        block); the REMAINDER is resolved into a pre-picked advert run (see
        _day_advert_bag) — but returned as data, NOT inserted as its own
        schedule row. An earlier version of this DID insert a row (type
        "adverts", epg_hidden) here, which broke direct_playout's tail-
        attribution: the junction that introduces the NEXT programme only
        plays at the tail of the PRECEDING slot when that slot is itself a
        programme, and an inserted adverts row between them defeated that
        adjacency check — reintroducing the "programme starts ~7min late"
        bug the tail-attribution fix existed to prevent (regression found +
        fixed live 2026-07-26). Returns (aligned target time, resolved
        adverts-or-None) — the caller places the next programme at the
        aligned time and attaches the adverts to ITS OWN dict as
        "gap_fill_adverts" for direct_playout._fill_slack_to to consume,
        no separate row needed."""
        # The NEAREST grid mark, not the next :00/:30. Reaching for the half
        # hour from :34 means covering 26 minutes; the ten-minute grid means
        # covering 6. The gap has to be paid for either way — with fillers if
        # the library has them and adverts if it doesn't — so the smaller one
        # is both more honest and far cheaper in advertising.
        grid = max(1, int(self._advert_rules().get("slot_grid_minutes", self.ALIGN_GRID_MINUTES)))
        half = min(((t + grid - 1) // grid) * grid, limit)
        gap = half - t
        if gap <= 0:
            return t, None

        # Stack short fillers (a cartoon block) to soak up as much of the gap
        # with REAL content as possible — a single pick often can't cover a
        # 20+ minute gap. _MAX_STACKED_FILLERS bounds the probe cost. Whatever's
        # left after the last cartoon (or the whole gap if the library has no
        # filler right now) is resolved into a pre-picked advert run below and
        # handed back to the caller as data — no schedule row for it.
        placed = 0
        while (half - t) >= self.SHORT_FILLER_MIN_GAP and placed < self._MAX_STACKED_FILLERS:
            f = self._pick_short_filler(day_name, t, half - t)
            if not f:
                break
            media, mins = f
            programs.append({
                "time": self._minutes_to_time(t),
                "duration": mins,
                "type": "programs",
                "source": self._filler_source(),
                "media": media.get("path"),
                **self._episode_fields(media),
                "title": self._get_program_title(media, "programs"),
                # A junction gap-filler plays straight through — no mid-programme
                # ad break (its slot budget covers file + ident only). Honoured
                # by direct_playout and advert_planner.plan_with_breaks.
                "no_breaks": True,
            })
            t += mins
            placed += 1

        # Whatever's left after the fillers (or the whole gap, if the library
        # had none right now) — resolve it into a real, pre-picked advert run
        # and hand it back as data (see docstring: NOT a schedule row).
        remainder = half - t
        adverts = None
        if remainder > 0 and self._advert_rules().get("enabled", True):
            rules = self._advert_rules()
            max_spot_secs = rules.get("max_advert_seconds") or 0
            from playout.advert_planner import pick_adverts
            # No more than one break's worth, however big the gap. When the
            # filler library has nothing to hand the remainder here can be the
            # WHOLE gap, and booking all of it turned a half-hour hole into a
            # half-hour of adverts (29.8 min, live 2026-07-30). Past a break's
            # length a gap wants real programming, which playout's slack infill
            # picks at air time. Same ceiling as the tail-slack booking in
            # _resolve_day_adverts, and both follow the adverts UI's "Break
            # length" setting rather than a number of ours.
            budget = min(remainder * 60.0, self._gap_advert_cap(rules))
            adverts = pick_adverts(self._get_day_advert_bag(), budget, max_spot_secs,
                                   **self._spot_limits(rules)) or None
        # NB the per-hour ceiling is NOT applied here. This run is provisional —
        # _resolve_day_adverts sees the finished day, charges every booking to
        # the hour it airs in, and is where the ceiling is enforced. Capping the
        # same gap twice, from two different views of the day, is what produced
        # the doubled bookings this method's own docstring records.
        return half, adverts

    _WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

    def _special_day_keys(self, on) -> set:
        """What this channel's one-off days put out near `on`. They are laid out
        weeks ahead and are not part of the week, so neither the recent-airings
        record nor seed_week_from_schedule knows of them: the Sunday after
        Christmas 2026 was given two Christmas programmes over again."""
        keys: set = set()
        if self.avoid_repeat_days <= 0:
            return keys
        try:
            import channels
            import dated_schedules
            path = channels.config_write_path(dated_schedules.FILENAME, getattr(self, "channel", None))
            for d, entry in dated_schedules.load(path)["dates"].items():
                if 0 < abs((datetime.strptime(d, "%Y-%m-%d").date() - on).days) <= self.avoid_repeat_days:
                    keys |= {x.get("airing_key") or x.get("media") for x in entry.get("programs") or []}
        except Exception:  # noqa: BLE001 - never let this stop a build
            logger.exception("Could not read the special days to avoid repeating them")
        return {k for k in keys if k}

    def _other_channels_day(self, day_name: str, on) -> Tuple[set, set]:
        """(files, shows) the other channels have listed for this day, when this
        channel is set to keep off them. Two empty sets otherwise."""
        try:
            import auto_schedule
            import channels
            import dated_schedules
            if not auto_schedule.load_auto_generate_config().get("avoid_other_channels"):
                return set(), set()
            files, shows = set(), set()
            for c in channels.list_channels():
                if c["number"] == channels.editing_number():
                    continue
                week = channels.own_config_path("schedule.json", c["number"])
                one_off = dated_schedules.get(dated_schedules.path_beside(week), on)
                slots = ((one_off or {}).get("programs")
                         or (json.loads(week.read_text()) if week.exists() else {}).get(day_name) or [])
                for s in slots:
                    if s.get("media") and s.get("type") in self._RECONCILE_PROG_TYPES:
                        files.add(s["media"])
                        shows.add(self._show_key(s["media"]))
            return self._with_copies(files), shows
        except Exception:  # noqa: BLE001 — a clash is better than no schedule
            logger.exception("Could not read what the other channels have on %s", day_name)
            return set(), set()

    def _is_elsewhere(self, path: Optional[str]) -> bool:
        """Is this on another channel today? Shorts count one file at a time:
        they fill gaps, and a whole folder of cartoons is one "show"."""
        files, shows = getattr(self, "_elsewhere", None) or ((), ())
        if not files or not path:
            return False
        if path in files:
            return True
        if self._show_key(path) not in shows:
            return False
        import duration_cache
        secs = duration_cache.get_duration(path, probe=False)
        return secs is None or secs >= self._SHORT_SECS

    def _not_elsewhere(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """`items` without what another channel has today, or all of them if
        that would leave nothing."""
        if not (getattr(self, "_elsewhere", None) or ((), ()))[0]:
            return items
        return [m for m in items if not self._is_elsewhere(m.get("path"))] or items

    def _other_copies(self, path: str) -> Any:
        """The other files in the library holding the same film or programme.
        Lengths come from the cache only: a build never opens a file for this."""
        if self._twin_files is None:
            self._twin_files = {}            # also what a failure leaves behind
            try:
                import duration_cache
                found: Dict[str, List[Dict[str, Any]]] = {"films": [], "programs": []}
                for name, src in self._channel_sources().items():
                    kind = (src.get("type") or "").lower()
                    for bucket, types in self._BUCKET_TYPES.items():
                        if kind in types and src.get("enabled", True) and "background_music" not in (src.get("tags") or []):
                            found[bucket] += self._get_media_with_metadata(name)
                self._twin_files = same_content.twins(
                    found["films"] or self._get_media_with_metadata("films"),
                    found["programs"] or self._get_media_with_metadata("programs"),
                    lambda p: duration_cache.get_duration(p, probe=False))
            except Exception:  # noqa: BLE001 - never let this stop a build
                logger.exception("Could not work out which files are copies of each other")
        return self._twin_files.get(path, ())

    def _with_copies(self, paths) -> set:
        out = set(paths)
        for path in list(out):
            out.update(self._other_copies(path))
        return out

    def _unseen(self, fits: List[Any], media=lambda f: f[0]) -> List[Any]:
        """Those not shown lately, nor booked elsewhere in the week."""
        seen = getattr(self, "_recently_used", set()) | getattr(self, "_placed_paths", set())
        return [f for f in fits if (media(f).get("airing_key") or media(f)["path"]) not in seen]

    def _mark_placed(self, days) -> None:
        """Record what a finished build actually put on, so the NEXT build —
        and the REST OF THIS ONE — can avoid it. Marked from the produced
        schedule rather than as each pick is made, so a build that fails
        part-way leaves no claim that something aired. No-op when the feature
        is off."""
        if self.avoid_repeat_days <= 0:
            return
        # The airing_key distinguishes one episode of a recording from its
        # siblings; without it, airing episode 1 would mark the whole file and
        # hide the other six for the entire avoid-repeat window.
        paths = {s.get("airing_key") or s.get("media")
                 for day in days for s in (day or []) if s.get("media")}
        if not paths:
            return
        # THIS build's own memory, consulted alongside _recently_used by
        # _get_media_for_slot. Each day already marked itself on disk as it
        # finished, but _recently_used is a snapshot taken before the build
        # started and never moved — so a whole week generated in one sitting
        # had nothing at all stopping Wednesday repeating Monday's film.
        # daily_used_content clears at the top of every day, and
        # week_series_episodes only tracks EPISODES: a standalone film is
        # invisible to it, which recent_airings' own docstring says in as many
        # words. Kept in memory rather than re-reading the record per day —
        # the file is the same answer and this cannot be a disk round trip per
        # pick.
        self._placed_paths |= self._with_copies(p for p in paths if p)
        try:
            import recent_airings
            recent_airings.mark(paths)
        except Exception:  # noqa: BLE001 — a bookkeeping failure must not sink a build
            logger.exception("Could not record what this build scheduled")

    def generate_weekly_schedule(self, progress=None) -> Dict[str, List[Dict[str, Any]]]:
        """Generate unique schedule for each day of week. Chains each day's
        real overrun into the next day's own build (see generate_day_schedule's
        `min_start_min`) — Monday through Saturday->Sunday only; Sunday->Monday
        would need Monday's schedule before it exists yet in a from-scratch
        weekly build, so that one wrap-around edge is left as it was.

        That edge is NOT rare and it is not fixable by regenerating more days.
        The week is a ring of seven boundaries and a single forward pass can
        only satisfy six, so exactly one must always be stale. Regenerating the
        uncovered day just moves the fault to the next boundary, because each
        rebuild draws a fresh random tail for that day and so invalidates the
        cover the following day was built against. Measured: chasing it around
        the ring never converged in eight passes and grew one spill from 54 to
        119 minutes. Leave it — the nightly cycle heals it (see
        auto_schedule.regenerate_yesterday)."""
        schedule: Dict[str, List[Dict[str, Any]]] = {}
        prev_day_slots: Optional[List[Dict[str, Any]]] = None
        # A whole week is being replaced, so nothing is booked yet — the
        # per-series week counters start empty and accumulate day by day. (A
        # single-day rebuild does the opposite: see seed_week_from_schedule.)
        self.reset_week()

        for i, day in enumerate(self._WEEKDAYS):
            # `progress(day, index)`: lets a background rebuild (rebuild_jobs)
            # show which day it's on. Never allowed to break the build.
            if progress:
                try:
                    progress(day, i)
                except Exception:  # noqa: BLE001
                    logger.debug("Weekly build progress callback failed", exc_info=True)
            min_start = self._overrun_into_next_day(prev_day_slots) if prev_day_slots else None
            schedule[day] = self.generate_day_schedule(day, min_start_min=min_start)
            logger.info(f"Generated {day}: {len(schedule[day])} programs")
            prev_day_slots = schedule[day]

        # Each day marked itself as it finished — see generate_day_schedule.
        return schedule

    def _hours_for(self, day_name: str) -> Tuple[int, int]:
        """The (start, end) broadcast window for a day — its per-day override
        if one is set, otherwise the default window."""
        own = self.per_day_hours.get(day_name, self.default_hours)
        try:
            import channel_share
            import channels
            return channel_share.hours(channels.editing_number(), day_name, own)
        except Exception:  # noqa: BLE001 - its own hours are always an answer
            logger.exception("Could not read who shares this channel")
            return own

    def _day_end_min(self) -> int:
        """This day's closing time, in minutes past ITS OWN 00:00 — so a day
        that runs past midnight returns a number greater than 1440.

        A broadcast day of 09:00-03:00 is the ordinary shape for a station that
        does not run 24 hours, and the config has always been able to express
        it (end 4 with start 9). The generator could not: every loop and clamp
        compared against `hours[1] * 60`, so a 09:00 open tested `540 < 240`,
        placed nothing at all, and the leading and trailing closedowns met in
        the middle — a full day of closedown, which is what the operator saw.
        The only way to get a real schedule was to set the end to 24.

        Equal start and end means round the clock, since a day that opens and
        closes at the same moment is the one that never closes."""
        start, end = self.hours[0], self.hours[1]
        return round((end + 24) * 60 if end <= start else end * 60)

    # -- a number shared with other stations (channel_share.py) ------------------
    _HANDOVER_IDENT = 25        # seconds: the next station's ident, with its announcer
    _HANDOVER_FAREWELL = 13     # and this one's, saying goodbye and who is next

    def _away_anchors(self, day_name: str) -> List[Tuple[int, Dict[str, Any]]]:
        """While another station has the number: fixed rows this day is built round, so
        that what is on finishes in time and nothing is listed that can't be seen."""
        self._back_on: set = set()
        try:
            import channel_share
            import channels
            me, start, end = channels.editing_number(), round(self.hours[0] * 60), self._day_end_min()
            out = []
            for a, b, who in channel_share.away(me, day_name, start, end + 1):
                if a >= end and not channel_share.open_at(who, day_name, a):
                    continue            # nobody is waiting to come on: this one closes the night
                b = max(min(b, end), a)
                self._back_on.add(b)
                keep = self._handover_minutes(me, who, a) if a > start else 0
                at, a = a, max(start, a - keep)
                out.append((a, {"away": {"number": who, "from": a, "at": at, "to": b},
                                "title": (channels.get(who) or {}).get("name") or f"Channel {who}"}))
            return out
        except Exception:  # noqa: BLE001 - playout changes over by the clock whatever is listed
            logger.exception("Could not lay the day out round the other station")
            return []

    def _handover_minutes(self, me: int, who: int, at: int) -> int:
        """How long the change takes: this station's goodbye and the next one's ident."""
        import channel_share
        import saved_sequences
        secs = float(self._HANDOVER_IDENT)
        if channel_share.says_goodbye(me, who):
            rules = self._advert_rules()
            steps = channel_share.goodbye(saved_sequences.sequence_for_moment("closedown", self._slot_datetime(at)))
            secs += self._HANDOVER_FAREWELL + min(channel_share.GOODBYE_MOST,
                        sum(float(s.get("hold") or 0) or self._estimate_step_seconds(s, rules) for s in steps))
        return math.ceil(secs / 60)

    def _overrun_into_next_day(self, day_slots: List[Dict[str, Any]]) -> int:
        """How far a day's LAST scheduled item spills past its own midnight, in
        minutes-since-the-FOLLOWING-day's-own-00:00 (0 if it doesn't spill at
        all). A late film/closedown routinely runs past 24:00 — the following
        day's own build must not schedule anything in that already-spoken-for
        window, or its own listed items there just get silently skipped by
        direct_playout.run()'s day-rollover logic (real symptom: a whole
        morning of a day's programming never airing because the PREVIOUS day's
        trailing closedown — or overrunning last programme — was still
        airing when playout finally looked at the new day's schedule)."""
        if not day_slots:
            return 0
        # A day that runs past midnight stores that tail as ordinary
        # after-midnight times ("00:23" ... "04:31"), so its END is already on
        # the FOLLOWING day's clock and needs no subtraction. Taking
        # max(by time-of-day) instead found the last EVENING slot (Saturday's
        # 22:12 film, a 23-minute spill) and missed the four programmes and the
        # sign-off that actually run until 09:00 — which is how the next day
        # came to list its own 540-minute closedown over a window the previous
        # day already owned.
        wrap = self._wrap_index(day_slots)
        if wrap >= 0:
            return max(self._time_to_minutes(s.get("time", "00:00")) + int(s.get("duration", 0))
                       for s in day_slots[wrap:])
        last = max(day_slots, key=lambda s: self._time_to_minutes(s.get("time", "00:00")))
        start = self._time_to_minutes(last.get("time", "00:00"))
        end = start + int(last.get("duration", 0))
        return max(0, end - 24 * 60)

    _WRAP_MINS = 12 * 60

    def _wrap_index(self, day_slots: List[Dict[str, Any]]) -> int:
        """Index of the first after-midnight slot in a day's STORED order, or
        -1 for a day that ends before midnight. The wrap is the one place the
        clock goes backwards, from the late evening into the small hours — see
        direct_playout._split_broadcast_day, which must agree with this."""
        prev = None
        for i, s in enumerate(day_slots):
            cur = self._time_to_minutes(s.get("time", "00:00"))
            if (prev is not None and cur < prev
                    and prev >= self._WRAP_MINS and cur < self._WRAP_MINS):
                return i
            prev = cur
        return -1

    def generate_day_schedule(self, day_name: str,
                              min_start_min: Optional[int] = None) -> List[Dict[str, Any]]:
        """Generate realistic schedule for a specific day.

        `min_start_min` (minutes since THIS day's own 00:00) is how far the
        PRECEDING calendar day's real schedule spills into this one (its
        overrunning last programme, or its own trailing closedown — see
        _overrun_into_next_day) — the build never places anything before it,
        so this day's own listing never claims a slot that's actually still
        occupied by yesterday and would just get silently skipped by
        direct_playout.run()'s day-rollover logic. None/0 = the normal case,
        build from this day's own configured open hour as always."""
        # Set the effective window for THIS day so every self.hours reference
        # below (start, end, closedown span, validation) uses the per-day
        # times rather than a single global window.
        self.hours = self._hours_for(day_name)
        # Remembered so slot-sizing can look up which junction SEQUENCE is active
        # at a given time on THIS day (see _junction_sequence_seconds).
        self._gen_day_name = day_name
        # The calendar date this build is for, so seasons (Christmas adverts,
        # Christmas-only films) follow the DAY being built, not today.
        self._season_dt = self._date_for_day_name(day_name)
        self._special_keys = self._with_copies(self._special_day_keys(self._season_dt.date()))
        self._placed_paths = self._with_copies(self._placed_paths) | self._special_keys
        self._recently_used = self._with_copies(self._recently_used)
        self.daily_used_content.clear()
        self._elsewhere = self._other_channels_day(day_name, self._season_dt.date())
        self._reserve_anchor_shows(day_name)
        # One shuffled advert bag for this WHOLE day's build — every break_plan
        # entry, every junction's advert_break, and any leftover inter-programme
        # slack (see _pad_to_nice_start) all draw from it, so fairness holds
        # across the whole day rather than resetting per break. Adverts are
        # picked ONCE, here, and persisted into the schedule — playout plays
        # this fixed plan back rather than drawing fresh at air time (falls
        # back to a live draw only for schedules built before this existed).
        from playout.advert_planner import AdvertBag, pif_paths
        # Seasonal mix: the "Christmas Adverts" source joins the rotation and
        # its spots are weighted up, rather than either never airing (it is a
        # separate source) or taking over every break. (2026-12-02)
        eligible_adverts = self._channel_items(
            self.media_scanner.seasonal_mix("adverts", "adverts", self._season_dt))
        self._day_advert_bag = AdvertBag(eligible_adverts, pif_paths(self.media_scanner))
        self._pending_gap_fill_adverts = None
        programs = []
        current_time = max(round(self.hours[0] * 60), min_start_min or 0)

        # A day whose effective start (its own open hour, or later if the
        # PREVIOUS day's real overrun pushed it back) isn't 00:00 needs its
        # OWN leading closedown covering 00:00 -> that start. The trailing
        # closedown appended below already covers this exact span, but only
        # in the PRECEDING day's own list — invisible to anything that reads
        # THIS day's schedule directly (a fresh direct_playout tune-in before
        # the day's first slot, or a process restart overnight). Without
        # this, slot-selection falls through to slot 0 (the day's first real
        # programme) and airs it early (2026-07-25, user report: TV switched
        # on at 02:20 for a Saturday opening at 03:00, got the 03:00 film
        # already playing instead of closedown).
        #
        # It starts where the PRECEDING day actually finishes, not at 00:00.
        # Starting at 00:00 double-counted: the preceding day's own trailing
        # closedown already covers that span (as the paragraph above concedes),
        # so a day opening at 09:00 listed a 540-minute closedown over a window
        # in which the previous day was still running programmes and then its
        # own sign-off. Operator, 2026-08-09: "the saturday runtime was between
        # 9am and 4am (4am sunday), so there should not be 540m of closedown
        # between midnight and 9am." When the preceding day runs right up to
        # this one's open there is nothing left to cover and no row is emitted.
        spill = max(0, min_start_min or 0)
        if current_time > spill:
            programs.append({
                "time": self._minutes_to_time(spill),
                "duration": current_time - spill,
                "type": "closedown",
                "title": "Closedown",
            })

        news = self._news_day(day_name, current_time)
        if news is not None:
            programs += news
            current_time = max(current_time, self._day_end_min())

        # Get day-specific content preferences
        # The operator's mix when there is one. DAY_PATTERNS names every day of
        # the week, so `.get(day, content_distribution)` meant the mix set on
        # the schedule page was never used at all: 5% films still came out as
        # five to eight films a day (2026-11-16).
        day_mix = (self.content_distribution if self._mix_given
                   else self.DAY_PATTERNS.get(day_name, self.content_distribution))

        # Fixed weekly time-anchors (e.g. a soap at 19:00 Mon/Wed/Fri) — placed
        # as soon as we reach (or pass) their time, ahead of the normal
        # random daypart mix. Consumed in order as the day is walked forward.
        away = self._away_anchors(day_name)
        anchors = sorted([a for a in self._anchors_within_hours(day_name)
                          if not any(w <= a[0] < rule["away"]["to"] for w, rule in away)] + away, key=lambda a: a[0])
        anchor_idx = 0

        while current_time < self._day_end_min():
            # Align the next programme to a "nice" start (:00/:30 preferred,
            # else a 5-minute mark), padding the junction gap with adverts
            # and/or a short filler programme — unless a recurring anchor is
            # due right now, which always takes precedence.
            anchor_due = anchor_idx < len(anchors) and anchors[anchor_idx][0] <= current_time
            if not anchor_due:
                next_anchor = anchors[anchor_idx][0] if anchor_idx < len(anchors) else None
                limit = min(next_anchor if next_anchor is not None else 1 << 30,
                            self._day_end_min())
                padded, gap_adverts = self._pad_to_nice_start(programs, day_name, current_time, limit)
                if gap_adverts:
                    # Consumed by whichever programme gets placed next (see
                    # below) — attached as metadata, not its own schedule row
                    # (see _pad_to_nice_start's docstring for why).
                    self._pending_gap_fill_adverts = gap_adverts
                if padded != current_time:
                    current_time = padded
                    continue  # re-check anchors from the aligned time

            if anchor_idx < len(anchors) and anchors[anchor_idx][0] <= current_time:
                rule = anchors[anchor_idx][1]
                anchor_idx += 1
                program = self._place_anchor(rule, current_time)
                if program:
                    pending = getattr(self, "_pending_gap_fill_adverts", None)
                    if pending:
                        program["gap_fill_adverts"] = pending
                        self._pending_gap_fill_adverts = None
                    programs.append(program)
                    current_time += program["duration"]
                else:
                    current_time += 10  # couldn't place it (no matching media) — nudge on
                continue

            # Find current timeslot
            current_hour = current_time / 60
            timeslot_mix = self._get_timeslot_mix(current_hour)

            # Decide content type for this slot
            content_type = self._choose_content_type(timeslot_mix, day_mix)

            if not content_type:
                logger.warning(f"No content type selected for {current_hour}:00")
                current_time += 10
                continue

            # Manage the run-up to the next recurring anchor. The goal is to
            # fill the time before the anchor with REAL programming and only
            # use a synthetic "Please Stand By" test card for a small residual
            # gap right before it (a minute or two of test card is authentic;
            # hours of it is a bug).
            #
            # Earlier this compared the gap to the content type's MAX duration,
            # which was catastrophic: films have a 120-min max, so ANY gap
            # under ~2h that happened to pick "films" got filled ENTIRELY with
            # a test card instead of programming (a real 118-min "Please Stand
            # By" block was the symptom). Now:
            #   * gap <= _GAP_FILL_MAX (small): fill exactly with a test card.
            #   * chosen type too long to fit the gap: downgrade to a shorter
            #     type that fits (a programme where a film wouldn't), so we
            #     keep airing real content right up to the anchor.
            #   * nothing real fits (a 15-30 min gap): test-card the remainder.
            # A real file's probed length can still slightly overrun the anchor
            # (landing it a few minutes late) — acceptable, and far better than
            # replacing hours of programming with colour bars.
            if anchor_idx < len(anchors):
                gap = anchors[anchor_idx][0] - current_time
                if gap > 0:
                    fits = self.DURATIONS.get(content_type, (30, 60))[0] <= gap
                    if not fits and self.DURATIONS["programs"][0] <= gap:
                        content_type = "programs"  # a programme fits where a film wouldn't
                        fits = True
                    if not fits or gap <= self._GAP_FILL_MAX_MINUTES:
                        # No test card: leave the short run-up to the anchor
                        # UNLISTED — the playout fills it with capped ad runs
                        # broken up by real content (direct_playout._fill_slack_to),
                        # same as any other between-programmes gap.
                        current_time = anchors[anchor_idx][0]
                        continue

            # Get random duration for this content type
            min_dur, max_dur = self.DURATIONS.get(content_type, (30, 60))
            duration = random.randint(min_dur, max_dur)

            # Ensure doesn't overflow past midnight
            if current_time + duration > self._day_end_min():
                duration = self._day_end_min() - current_time

            # Get media for this content
            source = self.source_map.get(content_type, content_type)
            self._shorts_so_far = self._shorts_at_end(programs)
            media = self._get_media_for_slot(source, content_type, day_name, current_time)
            if not media and content_type == "films" and self.media_scanner.sources:
                # No film may go out at this hour (they have no ratings, say).
                content_type = "programs"
                source = self.source_map.get(content_type, content_type)
                media = self._get_media_for_slot(source, content_type, day_name, current_time)

            if media:
                # Use the file's REAL length so EPG times are truthful (this is
                # what makes the schedule authoritative for wall-clock playout),
                # PLUS the estimated mid-programme ad-break time playout will
                # add — so the slot's EPG duration ≈ actual airtime and the
                # aligned start times hold up on the wall clock.
                import duration_cache
                real = duration_cache.get_duration(media.get("path"))
                break_plan = None
                if real and real > 0:
                    # Slot-fill: stretch the programme to the next :00/:30 with
                    # its own ad breaks (not a trailing test card) when the gap
                    # is fillable; the boundary may not run past the next anchor
                    # or the end of the day.
                    day_end = self._day_end_min()
                    limit = day_end
                    if anchor_idx < len(anchors):
                        limit = min(limit, anchors[anchor_idx][0])
                    duration, break_plan = self._plan_programme_slot(real, current_time, limit)
                    # A late film is ALLOWED to run past the day's end to its
                    # true finish — it airs past midnight, then the overnight
                    # closedown holds and the next day begins (the playout
                    # handles this; the EPG shows the film's real end time).
                    # Only clamp against a recurring ANCHOR that must air on time.
                    if anchor_idx < len(anchors) and current_time + duration > anchors[anchor_idx][0]:
                        # It does not fit before the anchor. Truncating the SLOT
                        # does not truncate the FILM: the listing simply stops
                        # claiming the minutes the content will still be using,
                        # and playout then runs past the anchor. Live 2026-08-03
                        # that meant The Theory of Everything listed 123 min of
                        # film in a 95-min slot and Rose Red Part 1 listed 83
                        # min in 30 — 245 min/week of overrun, and every
                        # measurement after it in the day was wrong.
                        #
                        # Pick something that FITS instead. The EPG must never
                        # publish a duration the content cannot honour
                        # (operator, 2026-08-03: an anchor is a guide time, but
                        # a listing that is simply false is not a guide at all).
                        room = anchors[anchor_idx][0] - current_time
                        swap = self._pick_media_fitting(source, content_type, day_name,
                                                        current_time, room)
                        if swap is not None:
                            media, real = swap
                            duration, break_plan = self._plan_programme_slot(
                                real, current_time, limit)
                        if current_time + duration > anchors[anchor_idx][0]:
                            # Nothing in the source fits the run-up. Leave the
                            # time to the anchor unclaimed rather than lying
                            # about it; _pad_to_nice_start / the reconciliation
                            # fill it with shorts and adverts.
                            logger.info("%s %s: nothing in '%s' fits the %d min before the "
                                        "%s anchor — leaving it to filler rather than listing "
                                        "a duration the content can't honour",
                                        day_name.title(), self._minutes_to_time(current_time),
                                        source, room,
                                        self._minutes_to_time(anchors[anchor_idx][0]))
                            current_time = anchors[anchor_idx][0]
                            continue
                program = {
                    "time": self._minutes_to_time(current_time),
                    "duration": duration,
                    "type": content_type,
                    "source": source,
                    # Pin the exact file so what airs matches the EPG.
                    "media": media.get("path"),
                    **self._episode_fields(media),
                    "title": self._get_program_title(media, content_type),
                }
                # A slot-fill break plan (list of {at, target} secs, possibly
                # empty) tells the playout engine to stretch this show to its
                # slot with these breaks instead of the length-band default.
                if break_plan is not None:
                    program["break_plan"] = break_plan
                pending = getattr(self, "_pending_gap_fill_adverts", None)
                if pending:
                    program["gap_fill_adverts"] = pending
                    self._pending_gap_fill_adverts = None
                programs.append(program)
                current_time += duration
            else:
                # Skip if no media available, insert filler
                logger.warning(f"No media for {source}, inserting filler")
                current_time += 10

        # Closedown: fill from whenever programming actually finished (real
        # durations can overshoot the nominal end hour) through to TOMORROW's
        # own start hour with a synthesized continuity+ident+testcard slot. The
        # channel loops the whole day afterwards, so this is exactly "normal
        # service resumes" at breakfast.
        #
        # Uses the FOLLOWING calendar day's OWN configured open hour, not this
        # day's — using `self.hours[0]` here (this day's own open) was wrong
        # whenever per-day hours differ (e.g. a 06:00 Tuesday open, 00:00
        # Wednesday): the closedown filled all the way through to 06:00, then
        # Wednesday's own 00:00-06:00 listing was left completely unreachable
        # (direct_playout.run()'s day-rollover only tunes into Wednesday once
        # its own array is exhausted at 06:00, silently skipping everything
        # in Wednesday's own list before that point — a live-verified bug).
        next_day = self._WEEKDAYS[(self._WEEKDAYS.index(day_name) + 1) % 7] if day_name in self._WEEKDAYS else day_name
        next_open_min = round(self._hours_for(next_day)[0] * 60)
        # current_time can now be past midnight (a day closing at 03:00 ends
        # at minute 1620 of its own clock), so the gap to the next day's open
        # is measured from wherever it really finished.
        closedown_minutes = max(0, (24 * 60 - current_time) + next_open_min)
        if closedown_minutes > 0:
            programs.append({
                "time": self._minutes_to_time(current_time % (24 * 60)),
                "duration": closedown_minutes,
                "type": "closedown",
                "title": "Closedown",
            })

        if news is not None:
            return programs             # each half hour is timed to the second already
        if self.copy_ready_only:
            import codec_cache
            codec_cache.flush()   # persist any codecs probed while filtering
        self._resolve_day_adverts(programs)
        # ...then hold it to the code, measured against what will really air
        # rather than against the booking-time estimate.
        self._trim_to_hour_ceiling(programs)
        # Everything is booked; now make the LISTING agree with it.
        self._reconcile_day_timings(programs, day_name)
        self._settle_advert_hours(programs, day_name)
        self._close_leftover_gaps(programs, day_name)
        self._mark_placed([programs])
        return programs

    def _news_day(self, day_name: str, start: int) -> Optional[List[Dict[str, Any]]]:
        """The day of a rolling news channel (newsroom/wheel.py); None on any other."""
        import channels
        from newsroom import desk, wheel
        number = channels.editing_number()
        if not desk.on(number):
            return None
        out, at, end = [], start, self._day_end_min()
        for a, rule in sorted(self._away_anchors(day_name), key=lambda r: r[0]):    # another station's turn
            if a > at:
                out += wheel.day(self, day_name, at, a, self._season_dt, number)
            row = self._place_anchor(rule, max(at, a))
            if row:
                out.append(row)
                at = max(at, a) + row["duration"]
        if at < end:
            out += wheel.day(self, day_name, at, end, self._season_dt, number)
        return out

    # Slot types carrying real programming, whose airtime can be measured.
    _RECONCILE_PROG_TYPES = ("programs", "program", "programme", "films", "film")

    def _junction_split_estimate(self, start_min: Optional[int]) -> Tuple[float, float]:
        """(fixed seconds, advert-break estimate) for the junction at
        `start_min` — _junction_sequence_seconds' total, itemised.

        The fixed half is furniture whose length is what it is; the advert half
        is only ever a RESERVATION, and what gets booked against it is usually
        less. Keeping them apart is what lets _junction_air_seconds charge the
        real number."""
        if self._opening_introduces(start_min):
            return 0.0, 0.0
        try:
            import saved_sequences
            seq = saved_sequences.sequence_for_moment(
                "programme_junction", self._slot_datetime(start_min)) \
                if start_min is not None else None
        except Exception:  # noqa: BLE001
            seq = None
        if not seq:
            return self._junction_ident_seconds(), 0.0
        rules = self._advert_rules()
        fixed = ad = 0.0
        for s in seq.get("steps", []):
            if s.get("possibility"):
                continue
            secs = self._estimate_step_seconds(s, rules)
            if s.get("type") == "advert_break":
                ad += secs
            else:
                fixed += secs
        if fixed + ad <= 0:
            return self._junction_ident_seconds(), 0.0
        return fixed + 5.0, ad          # +5s headroom, as _junction_sequence_seconds

    def _junction_air_seconds(self, incoming: Optional[Dict[str, Any]],
                              start_min: Optional[int]) -> float:
        """Airtime the junction introducing `incoming` will REALLY occupy.

        _junction_sequence_seconds is a RESERVATION: it budgets the junction's
        ad break at break_target_seconds. What actually gets booked into it —
        _resolve_day_adverts' junction_adverts, after pick_adverts fills towards
        the target and stops short, and after the per-hour ceiling has taken its
        cut — is materially less. Measured across the week on 2026-08-03: 92.2s
        booked against a 140s reservation on 154 slots, with 19 more reserving
        junction advert time and booking nothing at all. That difference is
        ~28 min/day of slack, and it was invisible because the reconciliation
        measured airtime with the same estimate on both sides of the
        subtraction.

        Falls back to the reservation when junction_adverts is absent entirely
        (the day hasn't been resolved yet, or a schedule built before that
        field existed) — an estimate is right when there is nothing better.
        An EMPTY list is not absent: it means resolved-and-booked-nothing, and
        is charged as the zero it is."""
        import promo_reels
        fixed, ad_est = self._junction_split_estimate(start_min)
        fixed += promo_reels.seconds(incoming)
        booked = (incoming or {}).get("junction_adverts")
        if booked is None:
            return fixed + ad_est
        return fixed + self._booked_advert_seconds(booked)

    def _rules_for_library(self, rules: Dict[str, Any]) -> Dict[str, Any]:
        """The advert rules, eased if there are too few adverts to keep to them."""
        if not hasattr(self, "media_scanner"):
            return rules
        from playout.advert_planner import for_a_small_library
        return for_a_small_library(rules, getattr(self._get_day_advert_bag(), "all", []))

    def _spot_limits(self, rules: Dict[str, Any], pifs_in: int = 0) -> Dict[str, Any]:
        """`pifs_in`: information films the same break has already."""
        from playout.advert_planner import pif_limit
        rules = self._rules_for_library(rules)
        return {"min_spot_secs": float(rules.get("min_advert_seconds") or 0),
                "max_plays": int(rules.get("max_advert_plays_per_day") or 0),
                "max_pifs": max(0, pif_limit(rules) - pifs_in)}

    def _pifs_in(self, *runs: Optional[List[str]]) -> int:
        """How many of these spots are public information films."""
        pifs = getattr(self._get_day_advert_bag(), "pifs", ())
        return sum(p in pifs for run in runs for p in run or [])

    def _spots_airtime(self, paths: Optional[List[str]]) -> float:
        """What these spots occupy on air, changeovers included: the figure the
        hourly allowance is charged."""
        from playout.advert_planner import SPOT_CHANGEOVER_SECS
        return self._booked_advert_seconds(paths) + SPOT_CHANGEOVER_SECS * len(paths or [])

    def _booked_advert_seconds(self, paths: Optional[List[str]]) -> float:
        """Airtime of the advert spots already BOOKED into a break.

        A spot whose duration cannot be measured right now — a dead or stalled
        mount, where get_duration returns None — is charged at the typical spot
        length rather than at nothing. Zero is the one answer that is certainly
        wrong: it shrinks a break that is going to air anyway, and a break
        measured short compresses the slot around it. See _slot_air_seconds for
        the same judgement applied to a programme's own file, and the 2026-11-04
        collapse for what charging "unknown" as zero does to a whole day.

        Only ever reads the cache (probe=False): this runs over every spot in
        the day during reconciliation."""
        import duration_cache
        total = 0.0
        for p in (paths or []):
            secs = duration_cache.get_duration(p, probe=False)
            total += self._RUNDOWN_AVG_SPOT_SECS if secs is None else float(secs)
        return total

    def _note_unmeasurable(self, slot: Dict[str, Any]) -> None:
        """Record that `slot`'s file could not be measured during the
        reconciliation now running.

        Collected for the whole day so _reconcile_day_timings can raise ONE
        alarm naming the slots, instead of a line per slot — and so the "most
        of the day is unmeasurable" tripwire has something to count. Keyed by
        media path because each slot is measured more than once per pass (the
        reconcile walk, then _retime_in_place, then as its neighbour's
        junction). A no-op outside a reconciliation, where there is nobody to
        report to."""
        store = getattr(self, "_unmeasurable", None)
        if store is None:
            return
        key = slot.get("media") or slot.get("path") or slot.get("title") or "?"
        store[key] = (slot.get("title") or Path(str(key)).stem or "?")[:60]

    def _slot_air_seconds(self, slot: Dict[str, Any],
                          prev_slot: Optional[Dict[str, Any]],
                          next_slot: Optional[Dict[str, Any]]) -> float:
        """How long `slot` really holds the air, from its own published start
        to the moment the NEXT slot's content can begin.

        `prev_slot`/`next_slot` are its neighbours in the RECONCILED order (a
        filler inserted by _fill_reconciled_gap counts as the neighbour), since
        which slot carries the junction depends on that adjacency.

        This is the number the listing has to agree with, and it is NOT the
        slot's `duration`: it is the file itself, plus the adverts actually
        BOOKED into its mid-programme breaks (with the ~25s of furniture around
        each), plus the junction sequence, charged to whichever slot really
        airs it — direct_playout.run() tail-attributes a junction to the END of
        the preceding slot whenever that slot is itself a programme, and only
        plays it at the slot's own head otherwise. Plus any gap-fill advert run
        booked to air after it.

        Closedown and other non-programme rows keep whatever they were given;
        their duration IS their airtime by construction.

        UNKNOWN IS NOT ZERO. When the slot's own file cannot be measured — it
        lives on a mount that is down, so get_duration has nothing to offer —
        this returns the slot's ALREADY PUBLISHED airtime, which makes the
        reconciliation a no-op for that slot and leaves the existing listing
        alone. The alternative, taken until 2026-11-10, was `or 0.0`: every
        programme on the dead NAS measured as zero seconds of content, so this
        pass compressed each slot down to its junction, packed a whole day into
        09:00-12:13 and handed the remaining 1,247 minutes to the closedown.
        Six days of air went that way. A stale timing is a cosmetic fault; a
        timing built from "zero" destroys the day."""
        import duration_cache
        if slot.get("away"):            # it ends when it ends, however late it began
            began, away = self._time_to_minutes(slot.get("time", "00:00")), slot["away"]
            began += 24 * 60 if began < away["from"] - 12 * 60 else 0
            return max(1, away["to"] - began) * 60.0
        if slot.get("type") not in self._RECONCILE_PROG_TYPES:
            return float(slot.get("duration") or 0) * 60.0
        rules = self._advert_rules()
        content = duration_cache.get_duration(slot.get("media") or slot.get("path"),
                                              probe=False)
        if content is None:
            self._note_unmeasurable(slot)
            return float(slot.get("duration") or 0) * 60.0
        air = float(content)
        booked, n_breaks = [], 0
        for b in (slot.get("break_plan") or []):
            booked += b.get("adverts") or []
            n_breaks += b.get("adverts") is None or bool(b["adverts"])
        for spots in (slot.get("banded_adverts") or []):
            booked += spots or []
            n_breaks += bool(spots)
        air += self._booked_advert_seconds(booked)
        air += n_breaks * 25.0          # bumper, END/PART cards, blackout beats
        start_min = self._time_to_minutes(slot.get("time", "00:00"))
        # The junction INTRODUCING this slot, when nothing before it can carry
        # it at its tail (day's first slot, or one following a closedown).
        prev_is_prog = bool(prev_slot
                            and prev_slot.get("type") in self._RECONCILE_PROG_TYPES)
        if not prev_is_prog and not slot.get("no_breaks"):
            air += self._junction_air_seconds(slot, start_min)
        # The junction introducing the NEXT slot, tail-attributed to here.
        if next_slot is not None:
            if (next_slot.get("type") in self._RECONCILE_PROG_TYPES
                    and not next_slot.get("no_breaks")):
                air += self._junction_air_seconds(
                    next_slot,
                    self._time_to_minutes(next_slot.get("time", "00:00")))
            # A gap-fill advert run booked against the next slot airs HERE, in
            # the space between the two.
            air += self._booked_advert_seconds(next_slot.get("gap_fill_adverts"))
        return air

    def _pick_gap_programme(self, day_name: str, now_min: int,
                            max_minutes: int) -> Optional[Tuple[Dict[str, Any], int]]:
        """A whole programme that fits a big run-up to a fixed-time slot (the
        short-filler picker stops at cartoon length, which left an hour-plus of
        unlisted gap once fixed slots stopped sliding early). Prefers the
        longest things that fit, so a gap takes one or two programmes rather
        than a stack of shorts. Same rules, watershed and per-day limit as the
        main walk; only lengths already in the cache are considered."""
        import duration_cache
        from rules_engine import childrens_too_late
        source = self.source_map.get("programs", "programs")
        now = now_min % (24 * 60)
        pool = [m for m in (self._get_media_with_metadata(source) or [])
                if m["path"] not in self.daily_used_content[day_name]
                and not self._held_for_slot(m["path"], now)
                and self._watershed_violation(m.get("metadata", {}), now) is None
                and not childrens_too_late(m.get("metadata", {}), now)
                and self._passes_rules(m.get("metadata", {}), day_name, now, "programs")]
        pool = self._not_elsewhere(pool)
        pool = self._within_day_cap(pool, day_name) if pool else pool
        fits = []
        for m in pool:
            secs = duration_cache.get_duration(m["path"], probe=False)
            if not secs or secs < 15 * 60:
                continue
            air = secs + self._junction_sequence_seconds(now)
            if air <= max_minutes * 60:
                fits.append((air, m))
        if not fits:
            return None
        # Whatever is left over goes out unlisted, so stay within a couple of
        # minutes of the closest fit; the choice among those keeps it varied.
        fits.sort(key=lambda x: -x[0])
        close = [f for f in fits if fits[0][0] - f[0] <= 120]
        air, media = random.choice((self._unseen(close, media=lambda f: f[1]) or close)[:6])
        self.daily_used_content[day_name].add(media["path"])
        self._note_show_aired(day_name, media.get("path"))
        return media, int(math.ceil(air / 60.0))

    # A gap ahead of a fixed slot shorter than this is closed by choosing a
    # better-fitting programme; a longer one gets another programme first.
    _SWAP_FIRST_SECS = 15 * 60
    _SWAP_MIN_GAP_SECS = 150.0

    def _swap_to_meet_anchor(self, programs: List[Dict[str, Any]], i: int,
                             day_name: str, gap: float) -> bool:
        """Close `gap` seconds ahead of the fixed slot programs[i] by replacing
        ONE ordinary programme in the run-up with another of the same kind that
        is longer by about that much. No filler and no extra break: the
        programme before a fixed slot simply finishes on time.

        Same rules as any other pick. The replacement must split into as many
        parts as the original, so the breaks already booked carry over."""
        import duration_cache
        from rules_engine import childrens_too_late
        if gap < self._SWAP_MIN_GAP_SECS:
            return False
        rules = self._advert_rules()
        options = []
        for j in range(i - 1, -1, -1):
            slot = programs[j]
            if slot.get("type") == "closedown":
                break
            # Only the run-up to this slot can move, and a regular show keeps
            # its place. "A film at nine" is any film: one that ends on time.
            fixed = self._anchor_guide_secs(slot, day_name) is not None
            if fixed and not (slot.get("type") in ("films", "film")
                              and str(slot.get("anchor")).startswith("tag:")):
                break
            kind = {"program": "programs", "programme": "programs", "film": "films"}.get(
                slot.get("type"), slot.get("type"))
            if kind not in ("programs", "films") or slot.get("media_start") is not None:
                continue
            was = duration_cache.get_duration(slot.get("media"), probe=False)
            if not was:
                continue
            runs = ([b.get("adverts") or [] for b in slot.get("break_plan") or []]
                    or [list(a or []) for a in slot.get("banded_adverts") or []])
            at = self._time_to_minutes(slot.get("time", "00:00"))
            fits = []
            for m in self._get_media_with_metadata(self.source_map.get(kind, kind)) or []:
                secs = duration_cache.get_duration(m["path"], probe=False)
                left = gap - ((secs or 0) - was)
                # Up to a minute goes to rounding; two minutes over is the most
                # worth calling a fit.
                if not secs or not 30.0 <= left <= (180.0 if fixed else 120.0) or m.get("episode_window"):
                    continue
                meta = m.get("metadata", {})
                if (m["path"] in self.daily_used_content[day_name] or self._held_for_slot(m["path"], at)
                        or self._is_elsewhere(m["path"])
                        or self._watershed_violation(meta, at) is not None
                        or childrens_too_late(meta, at + int(gap // 60))
                        or not self._can_air(m, at)
                        or (fixed and not (secs >= 3600 and self._suits_film_slot(meta, at >= 21 * 60)))
                        or not self._passes_rules(meta, day_name, at, kind)):
                    continue
                fits.append((left, m, secs))
            allowed = {id(m) for m in self._within_day_cap([f[1] for f in fits], day_name)} if fits else set()
            options += [(left, j, m, secs, runs, kind) for left, m, secs in fits if id(m) in allowed]
            if fixed:
                break
        random.shuffle(options)
        fresh = self._unseen(options, media=lambda f: f[2])
        options = fresh or (options if gap > self._SMALL_GAP_MINUTES * 60 else [])
        for left, j, m, secs, runs, kind in options[:40]:
            slot = programs[j]
            cuts = [] if slot.get("no_breaks") else self._banded_break_times(m["path"], secs, rules)
            if slot.get("anchor") and len(cuts) > len(runs):
                runs = runs + [[] for _ in range(len(cuts) - len(runs))]    # a longer film: breaks not taken
            if len(cuts) != len(runs):
                continue
            logger.info("%s: '%s' replaced by '%s' at %s, to meet the %s slot (%.1f min spare, now %.1f)",
                        day_name.title(), str(slot.get("title"))[:40],
                        str(self._get_program_title(m, kind))[:40], slot.get("time"),
                        programs[i].get("guide_time") or programs[i].get("time"), gap / 60.0, left / 60.0)
            self.daily_used_content[day_name].discard(slot.get("media"))
            self.daily_used_content[day_name].add(m["path"])
            self._note_show_aired(day_name, m["path"])
            slot.pop("break_plan", None)
            slot.pop("banded_adverts", None)
            if runs:
                slot["banded_adverts"] = runs
            slot["media"] = m["path"]
            slot["title"] = self._get_program_title(m, kind)
            return True
        return False

    def _fill_reconciled_gap(self, out: List[Dict[str, Any]], day_name: str,
                             from_secs: float, until_secs: float) -> float:
        """Buy back the space between `from_secs` and `until_secs` with REAL
        short programmes, appended to `out` as ordinary listed rows. Returns the
        seconds actually used, which may be zero.

        Used by _reconcile_day_timings to hold an anchor to its guide time when
        closing the day up would otherwise land it early. Best-effort by
        design: it places what genuinely fits and no more. It will not stretch,
        pad, or reach for advertising to close the last few seconds — an anchor
        drifting a little early is explicitly acceptable, and manufacturing
        filler to prevent it is how the dead air got there in the first place."""
        import duration_cache
        # The fixed slot is introduced by its own junction (ident, maybe a
        # break), which airs INSIDE this space too — reserve it, plus a little
        # slack, or the fixed slot starts late by exactly that (Wednesday
        # 2026-12-08: the 18:00 news went out at 18:06).
        until_secs -= self._junction_sequence_seconds(int(until_secs // 60)) + 30.0
        used = 0.0
        placed = 0
        while placed < self._MAX_STACKED_FILLERS * 2:
            at_min = int((from_secs + used) // 60)
            # The pickers allow for a plain ident ahead of a filler, but the
            # check below charges the whole junction. Take the difference off
            # first, or the closest fit is always refused and nothing is placed.
            lead = max(0.0, self._junction_sequence_seconds(at_min) - self._junction_ident_seconds())
            room_min = int((until_secs - (from_secs + used) - lead) // 60)
            if room_min < self.ANCHOR_FILLER_MIN_GAP:
                break
            pick = None
            if room_min > self.SHORT_FILLER_MAX_MINUTES:
                # this one counts the whole junction itself
                pick = self._pick_gap_programme(day_name, at_min, int((until_secs - (from_secs + used)) // 60))
            if not pick:
                pick = self._pick_short_filler(day_name, int((from_secs + used) // 60),
                                               room_min, closest=True)
            if not pick:
                break
            media, _mins = pick
            real = duration_cache.get_duration(media.get("path"), probe=False) or 0.0
            # Plus the junction that will introduce it — it airs inside this
            # space too, so ignoring it would overshoot the anchor.
            real += self._junction_sequence_seconds(int((from_secs + used) // 60))
            if real <= 0 or used + real > (until_secs - from_secs):
                break
            out.append({
                "time": self._minutes_to_time(int((from_secs + used) // 60) % (24 * 60)),
                "duration": max(1, int(math.ceil(real / 60.0))),
                "type": "programs",
                "source": self._filler_source(),
                "media": media.get("path"),
                **self._episode_fields(media),
                "title": self._get_program_title(media, "programs"),
                # Plays straight through — its slot covers file + ident only.
                "no_breaks": True,
                # Marks it as placed to protect an anchor rather than by the
                # main daypart walk, so it is obvious in the Rundown why it is
                # there.
                "reconciled_filler": True,
            })
            used += real
            placed += 1
        return used

    # How late a fixed-time slot may start before the programme ahead of it is
    # dropped to make room. A couple of minutes is a real-TV overrun; a quarter
    # of an hour is the drift the operator complained about.
    _ANCHOR_LATE_TOLERANCE_SECS = 120.0

    def _anchor_guide_secs(self, slot: Dict[str, Any], day_name: str) -> Optional[float]:
        """The rules-area time (seconds of day) a recurring-anchor row must
        start at, or None for an ordinary row. Rows built before guide_time was
        recorded are matched back to their recurring rule by anchor label."""
        if slot.get("away"):
            return slot["away"]["from"] * 60.0
        if not slot.get("anchor"):
            return None
        g = slot.get("guide_time")
        if not g:
            want = slot["anchor"]
            here = self._time_to_minutes(slot.get("time", "00:00"))
            best = None
            for mins, rule in self._get_recurring_anchors(day_name):
                label = ("dir:" + str(rule["directory"]) if rule.get("directory")
                         else "tag:" + str(rule["tag"]) if rule.get("tag")
                         else "series:" + str(rule.get("series")))
                if label == want and (best is None or abs(mins - here) < abs(best - here)):
                    best = mins
            if best is None:
                return None
            g = self._minutes_to_time(best)
            slot["guide_time"] = g
        return float(self._time_to_minutes(g) * 60)

    def _slot_metadata(self, slot: Dict[str, Any]) -> Dict[str, Any]:
        """What the library says of the file in this slot, if it is still there."""
        by_path = self.__dict__.setdefault("_meta_by_path", {})
        source = slot.get("source")
        if source not in by_path:
            try:
                by_path[source] = {m.get("path"): m.get("metadata") or {}
                                   for m in self._get_media_with_metadata(source)}
            except Exception:  # noqa: BLE001 - a source that is away
                by_path[source] = {}
        return by_path[source].get(slot.get("media")) or {}

    def _not_before_secs(self, slot: Dict[str, Any], day_name: str, cursor: float) -> Optional[float]:
        """The earliest this row may start if it could start at `cursor`: its own
        time if it is a fixed one, or, for something chosen for after the watershed,
        the watershed. Closing a day up brought whatever followed a gap forward, and
        nothing looked again at what hour that made it."""
        guide = self._anchor_guide_secs(slot, day_name)
        if guide is not None:
            return guide
        if not slot.get("media") or slot.get("type") not in self._RECONCILE_PROG_TYPES:
            return None
        meta = self._slot_metadata(slot)
        at = int(cursor // 60)
        if (not self._watershed_violation(meta, at % (24 * 60))
                or self._watershed_violation(meta, self._time_to_minutes(slot.get("time", "00:00")) % (24 * 60))):
            return None         # may air then, or was let through on purpose
        end = (at // (24 * 60) + 1) * 24 * 60
        return next((m * 60.0 for m in range(at + 1, end) if not self._watershed_violation(meta, m % (24 * 60))), None)

    def _reconcile_day_timings(self, programs: List[Dict[str, Any]],
                               day_name: str) -> None:
        """Make every published time in the day agree with what will really air,
        so the Rundown and the EPG are correct at any point in the day.

        The build lays slots out on a tidy grid and sizes them from ESTIMATES;
        what actually airs is shorter, because the adverts really booked come in
        under the per-break target and the per-hour ceiling (_HourAdvertBudget)
        cuts them further. The difference was left as unlisted slack for
        direct_playout to improvise over at air time — measured across a
        generated week on 2026-08-03: 307 minutes of it, ~44 min/day, one gap
        as long as 18.75 minutes. That slack is what the viewer saw as holding
        cards and black between programmes, and it is why the Rundown drifted
        out of step with the picture as the day wore on.

        The rule applied here, revised with the operator on 2026-08-03: a
        recurring anchor is a GUIDE time, not a promise ("if they schedule a
        little later or a little earlier it doesnt matter"). So the whole day
        simply CLOSES UP — every slot, anchors included, is published at the
        moment the one before it genuinely finishes.

        That is what removes the dead air rather than papering over it. The
        earlier version of this pass held anchors to their exact times and had
        to do something with the minutes that freed up ahead of them — filler
        programmes, then padding the previous slot's listed duration. Both are
        the same mistake in different clothes: they keep the hole and dress it
        up. With the day closed up there is no hole to dress, so nothing has to
        be filled with adverts or held under a caption.

        The time saved accumulates forward and lands in the overnight
        closedown, which is extended to cover it — teletext until the next
        day's open, exactly where the operator wants it.

        Mutates `programs` in place. Idempotent: running it twice over the same
        day changes nothing the second time."""
        if not programs:
            return
        # Armed for the duration of this pass; _note_unmeasurable fills it.
        self._unmeasurable: Optional[Dict[str, str]] = {}
        out: List[Dict[str, Any]] = []
        cursor: Optional[float] = None      # real end of the last placed slot
        moved = 0
        honoured_secs = 0.0
        drifts: List[Tuple[str, float]] = []
        guides = [self._anchor_guide_secs(s, day_name) for s in programs]
        for i, slot in enumerate(programs):
            published = self._time_to_minutes(slot.get("time", "00:00")) * 60.0
            if guides[i] is not None:
                published = guides[i]
            elif cursor is not None and slot.get("type") in self._RECONCILE_PROG_TYPES:
                # FIXED TIMES (operator, 2026-12-08). If airing this programme
                # would push the next fixed-time slot more than a couple of
                # minutes late, leave it out; the room it frees is filled with
                # short real programmes (below) and the playout's slack fill.
                nxt = next(((j, guides[j]) for j in range(i + 1, len(programs))
                            if guides[j] is not None), None)
                if nxt is not None and cursor < nxt[1]:
                    est = self._slot_air_seconds(slot, out[-1] if out else None,
                                                 programs[i + 1] if i + 1 < len(programs) else None)
                    if cursor + est > nxt[1] + self._ANCHOR_LATE_TOLERANCE_SECS:
                        logger.info("%s: dropped '%s' (%.0f min) — it would have made the "
                                    "fixed %s slot '%s' start %.0f min late",
                                    day_name.title(), (slot.get("title") or "?")[:40], est / 60.0,
                                    programs[nxt[0]].get("guide_time"),
                                    (programs[nxt[0]].get("title") or "?")[:40],
                                    (cursor + est - nxt[1]) / 60.0)
                        moved += 1
                        continue
            held = None
            if cursor is not None and guides[i] is None:
                held = self._not_before_secs(slot, day_name, cursor)
                if held is not None:
                    published = held
            if cursor is None:
                # The day's first row sets the clock and is never moved: it is
                # either the leading closedown covering 00:00 -> the open, or
                # the open itself.
                cursor = published
            else:
                if (slot.get("anchor") or held is not None) and cursor < published:
                    # ALWAYS ATTEMPT TO HONOUR THE ANCHOR (operator, 2026-08-03).
                    # Closing the day up would land this anchor early; buy the
                    # difference back with REAL short programmes so it goes out
                    # at the time it was set for.
                    #
                    # Real content only. Adverts here would be drawn outside
                    # _resolve_day_adverts' per-hour ledger — the one thing that
                    # sees the whole day's advertising at once — and the
                    # operator's rule is that a gap is never to be papered over
                    # with "endless adverts or holding cards". If the library
                    # has nothing that fits, the anchor simply drifts early,
                    # which is what "a guide, not a promise" means. Either way
                    # no hole is published.
                    used = self._fill_reconciled_gap(out, day_name, cursor, published)
                    if used:
                        honoured_secs += used
                        cursor += used
                    if (guides[i] is not None or held is not None) and cursor < published:
                        # The fixed slot starts at its set time whatever was
                        # found to fill the run-up (_retime_in_place does the
                        # same) — without this the NEXT fixed slot's fill was
                        # sized from a clock running behind, and a 27-min
                        # cartoon landed between the 19:00 quiz and the 19:30
                        # soap.
                        cursor = published
                cursor = self._up_to_minute(cursor)     # see _retime_in_place
                new_time = self._minutes_to_time(int(cursor // 60) % (24 * 60))
                if new_time != slot.get("time"):
                    moved += 1
                    if slot.get("anchor"):
                        # Worth seeing: an anchor is a guide, but a guide that
                        # has slid half an hour is a content problem upstream,
                        # not a rounding artefact.
                        drifts.append(((slot.get("title") or "?")[:40],
                                       (cursor - published) / 60.0))
                slot["time"] = new_time
            prev_slot = out[-1] if out else None
            out.append(slot)
            # Provisional, to decide WHERE the next filler may go. The binding
            # times and durations are set by _retime_in_place below, once the
            # running order is final — a filler inserted here changes which
            # slot carries which junction, and that adjacency is what
            # _slot_air_seconds measures.
            cursor += self._slot_air_seconds(
                slot, prev_slot,
                programs[i + 1] if i + 1 < len(programs) else None)
        programs[:] = out
        try:
            self._retime_in_place(programs, day_name)
            # Every fixed slot gets one visit. This was three passes for the
            # whole day, each ending at the first gap it filled, so on a day
            # with more fixed slots than that the later gaps were never tried.
            visited: set = set()
            for _pass in range(len(programs)):
                inserted = False
                for i in range(1, len(programs)):
                    if id(programs[i]) in visited:
                        continue
                    prev = programs[i - 1]
                    prev_end = (self._time_to_minutes(prev.get("time", "00:00"))
                                + int(prev.get("duration") or 0)) * 60.0
                    guide = self._not_before_secs(programs[i], day_name, prev_end)
                    if guide is None:
                        continue
                    if guide - prev_end < self.ANCHOR_FILLER_MIN_GAP * 60:
                        continue
                    visited.add(id(programs[i]))
                    gap = guide - prev_end
                    if gap < self._SWAP_FIRST_SECS and self._swap_to_meet_anchor(programs, i, day_name, gap):
                        inserted = True
                        break
                    extra: List[Dict[str, Any]] = []
                    if self._fill_reconciled_gap(extra, day_name, prev_end, guide) and extra:
                        programs[i:i] = extra
                        inserted = True
                        break
                if not inserted:
                    break
                self._retime_in_place(programs, day_name)
            # What the fillers left over, closed the same way.
            for slot in [s for s in programs if self._anchor_guide_secs(s, day_name) is not None]:
                i = next(k for k, s in enumerate(programs) if s is slot)
                if not i:
                    continue
                prev = programs[i - 1]
                left = self._anchor_guide_secs(slot, day_name) - 60.0 * (
                    self._time_to_minutes(prev.get("time", "00:00")) + int(prev.get("duration") or 0))
                if left < self._SWAP_FIRST_SECS and self._swap_to_meet_anchor(programs, i, day_name, left):
                    self._retime_in_place(programs, day_name)
        finally:
            unmeasurable, self._unmeasurable = (self._unmeasurable or {}), None
        self._report_unmeasurable(unmeasurable, programs, day_name)
        end_min = (self._time_to_minutes(programs[-1].get("time", "00:00"))
                   + int(programs[-1].get("duration") or 0)) if programs else 0
        if moved:
            logger.info("%s: closed the listing up to real airtime — %d slot(s) re-timed, "
                        "%.1f min of real programming added to hold anchors to their guide "
                        "times; the day now ends at %s and the closedown carries the rest.",
                        day_name.title(), moved, honoured_secs / 60.0,
                        self._minutes_to_time(end_min % (24 * 60)))
        for title, mins in drifts:
            if abs(mins) >= 15.0:
                logger.info("%s: anchor '%s' drifts %+.0f min from its guide time — "
                            "within the 'guide, not promise' rule, but worth a look if "
                            "it keeps growing.", day_name.title(), title, mins)

    # Above this share of a day's programme slots being unmeasurable, the day
    # is not worth trusting: this is the tripwire the 2026-11-04 outage needed
    # and did not have. Six nightly rebuilds ran with both film and programme
    # sources invisible, each logging nothing louder than an INFO about having
    # "closed the listing up", and nobody saw it until the TV showed a
    # closedown banner mid-afternoon.
    _UNMEASURABLE_DAY_SHARE = 0.25

    def _report_unmeasurable(self, unmeasurable: Dict[str, str],
                             programs: List[Dict[str, Any]], day_name: str) -> None:
        """Raise the alarm for slots this reconciliation could not measure.

        One line for the day naming the slots, at WARNING — their published
        timings were preserved, so the listing is stale rather than wrong. Over
        _UNMEASURABLE_DAY_SHARE of the day, it goes to ERROR: that is no longer
        a missing file, it is a missing media source, and the day needs
        rebuilding once it is back."""
        if not unmeasurable:
            return
        n_prog = sum(1 for s in programs
                     if s.get("type") in self._RECONCILE_PROG_TYPES)
        share = (len(unmeasurable) / n_prog) if n_prog else 1.0
        names = sorted(unmeasurable.values())
        shown = ", ".join(names[:6])
        more = f" (+{len(names) - 6} more)" if len(names) > 6 else ""
        logger.log(
            logging.ERROR if share > self._UNMEASURABLE_DAY_SHARE else logging.WARNING,
            "%s: %d of %d programme slot(s) could not be measured — the files are not "
            "readable right now (a media source down?), so their PUBLISHED timings have "
            "been left exactly as they were rather than closed up: %s%s",
            day_name.title(), len(unmeasurable), n_prog, shown, more)
        if share > self._UNMEASURABLE_DAY_SHARE:
            logger.error(
                "%s: %.0f%% of the day is unmeasurable. This is the state in which the "
                "listing used to collapse into an early closedown — timings have been "
                "preserved instead, but do not trust this day until the media source is "
                "back and it has been regenerated.", day_name.title(), share * 100)

    @staticmethod
    def _up_to_minute(secs: float) -> float:
        """`secs` rounded UP to a whole minute (a hair of float noise ignored)."""
        return math.ceil(secs / 60.0 - 1e-6) * 60.0

    def _retime_in_place(self, programs: List[Dict[str, Any]], day_name: str) -> None:
        """Assign every slot's published time and listed duration from the real
        airtime of the FINAL running order. Inserts nothing and removes
        nothing, so it is exactly idempotent — which is what makes
        _reconcile_day_timings safe to re-run.

        Split out from the reconciliation walk because that walk may INSERT
        filler rows to hold an anchor to its guide time, and an insertion
        changes which slot carries which junction (direct_playout tail-
        attributes a junction to the preceding slot only when that slot is
        itself a programme). Timing computed mid-insertion is therefore
        measured against neighbours that are about to change."""
        if not programs:
            return
        cursor = float(self._time_to_minutes(programs[0].get("time", "00:00")) * 60)
        for i, slot in enumerate(programs):
            if i:
                guide = self._not_before_secs(slot, day_name, cursor)
                if guide is not None and cursor < guide:
                    cursor = guide
                # UP to the minute, and the slot really starts there: rounded
                # down, every slot was listed — and so put to air — up to 59s
                # before the one ahead of it finished, and playout cuts at the
                # listed time. Live 2026-12-13 on Channel B: The Magic
                # Roundabout (4m19s) in 20:42-20:46 lost its last 23 seconds,
                # and every slot of the evening was a minute short.
                cursor = self._up_to_minute(cursor)
                slot["time"] = self._minutes_to_time(int(cursor // 60) % (24 * 60))
            air = self._slot_air_seconds(
                slot,
                programs[i - 1] if i else None,
                programs[i + 1] if i + 1 < len(programs) else None)
            if slot.get("type") in self._RECONCILE_PROG_TYPES:
                # The listed duration is what the viewer reads as "until".
                # Round UP so a slot never claims to end before it really does.
                slot["duration"] = max(1, int(math.ceil(air / 60.0)))
                cursor += air
            elif slot.get("type") == "closedown" and i == len(programs) - 1:
                # The trailing closedown is where every minute the day closed up
                # ends up. Stretch it from wherever programming REALLY finished
                # through to tomorrow's own open, so the day still adds up to a
                # full 24 hours and the overnight teletext covers the difference
                # instead of the schedule simply stopping short.
                nxt_day = (self._WEEKDAYS[(self._WEEKDAYS.index(day_name) + 1) % 7]
                           if day_name in self._WEEKDAYS else day_name)
                next_open_min = round(self._hours_for(nxt_day)[0] * 60)
                slot["duration"] = max(1, int((24 * 60 - (cursor // 60)) + next_open_min))
                cursor += float(slot["duration"]) * 60.0
            elif slot.get("away"):
                slot["duration"] = int(air // 60)
                cursor += air
            else:
                cursor += air


    def _junction_wants_adverts(self, time_str: Optional[str]) -> bool:
        """Whether the programme_junction sequence introducing a slot starting
        at `time_str` includes a real (non-possibility) advert_break step —
        i.e. whether junction_adverts needs pre-picking for it at all. Mirrors
        _junction_sequence_seconds' own sequence lookup."""
        if not time_str:
            return False
        try:
            import saved_sequences
            start_min = self._time_to_minutes(time_str)
            if self._opening_introduces(start_min):
                return False
            seq = saved_sequences.sequence_for_moment("programme_junction", self._slot_datetime(start_min))
        except Exception:  # noqa: BLE001
            return False
        if not seq:
            return False
        return any(s.get("type") == "advert_break" and not s.get("possibility")
                   for s in seq.get("steps", []))

    # A junction ad break with room for less than one typical spot is worse TV
    # than none at all — an orphan advert wedged between the bumper and the card.
    _MIN_JUNCTION_BREAK_SECS = 25.0

    def _junction_furniture_seconds(self, time_str: Optional[str]) -> float:
        """Airtime of the junction's REQUIRED non-advert steps (fade, bumper,
        closing card...) — what has to fit AROUND the ad break in whatever room
        the junction actually gets. Mirrors _junction_sequence_seconds' own
        sequence lookup, minus the advert_break step itself."""
        if not time_str or self._opening_introduces(self._time_to_minutes(time_str)):
            return 0.0
        try:
            import saved_sequences
            seq = saved_sequences.sequence_for_moment(
                "programme_junction", self._slot_datetime(self._time_to_minutes(time_str)))
        except Exception:  # noqa: BLE001
            return 0.0
        if not seq:
            return 0.0
        rules = self._advert_rules()
        return sum(self._estimate_step_seconds(s, rules)
                   for s in seq.get("steps", [])
                   if not s.get("possibility") and s.get("type") != "advert_break")

    def _junction_tail_room_seconds(self, programs: List[Dict[str, Any]],
                                    idx: int) -> Optional[float]:
        """Seconds genuinely available for the junction that introduces
        programs[idx], or None when it plays at that slot's own HEAD instead.

        direct_playout.run() TAIL-ATTRIBUTES the junction: it airs at the END of
        the PRECEDING slot whenever that slot is itself a programme. So its real
        room is whatever that slot leaves between its own content + mid-programme
        breaks and this slot's published start — NOT this slot's own reservation.
        For an ordinary programme those are the same number (both
        _programme_slot_minutes and plan_slot_breaks budget the lead), but a
        no_breaks gap-filler only ever reserved a plain ident (~20s, see
        _programme_slot_minutes) while still having to carry the full ~7-minute
        sequence — measured live at 21.7s of room for a 429s junction, which the
        wall-clock boundary then hard-cut mid-advert (2026-07-26).

        None (day's first slot, or one following a closedown/adverts row) means
        the junction plays at this slot's own head, inside its own budget — no
        clamp needed."""
        if idx <= 0:
            return None
        prev = programs[idx - 1]
        if prev.get("type") not in ("programs", "program", "programme", "films", "film"):
            return None
        window = (self._time_to_minutes(programs[idx].get("time", "00:00"))
                  - self._time_to_minutes(prev.get("time", "00:00"))) * 60.0
        if window <= 0:
            return None            # midnight wrap / out of order — leave as-is
        import duration_cache
        rules = self._advert_rules()
        target = float(rules.get("break_target_seconds", 150))
        content = duration_cache.get_duration(prev.get("media") or prev.get("path"),
                                              probe=False)
        if content is None:
            # UNKNOWN IS NOT ZERO — the same judgement as _slot_air_seconds,
            # and the same fault if it is got wrong. "Tail room" is
            # window - content - breaks, so charging an unmeasurable programme
            # as zero seconds declares the ENTIRE slot to be empty space at the
            # end of it, and the caller books adverts into that space. That is
            # the other half of what the operator saw during the 2026-11-04
            # outage: not just compressed listings but junk filling the slots.
            # None means "cannot measure this" — every caller already handles
            # it, because it is what they get for a slot that is not a
            # programme at all.
            return None
        plan = prev.get("break_plan")
        if plan is not None:
            # Slot-fill: content + these targets + the lead == the slot exactly
            # (advert_planner.plan_slot_breaks) — no furniture allowance to add.
            breaks = sum(float(b.get("target") or target) for b in plan)
        elif prev.get("no_breaks") or not (rules.get("enabled")
                                           and rules.get("within_programme_breaks")):
            breaks = 0.0
        else:
            from playout.advert_planner import breaks_for_duration
            # Same per-break furniture allowance _programme_slot_minutes budgets.
            breaks = breaks_for_duration(content / 60.0, rules) * (target + 25.0)
        return max(0.0, window - content - breaks)

    def _actual_tail_room_seconds(self, programs: List[Dict[str, Any]],
                                  idx: int) -> Optional[float]:
        """Like _junction_tail_room_seconds, but measured against the adverts
        actually BOOKED into the preceding slot rather than the estimate used
        when sizing it.

        That estimate allows target + 25s per break; the spots really picked
        come in under it (they fill towards the target without overshooting), so
        sizing the leftover from the estimate under-books by the difference —
        113s of it after "A Dirty Shame", which is precisely the stretch that
        was left for playout to improvise over. Called only after break_plan /
        banded_adverts have been resolved, so the real numbers exist."""
        if idx <= 0:
            return None
        prev = programs[idx - 1]
        if prev.get("type") not in ("programs", "program", "programme", "films", "film"):
            return None
        window = (self._time_to_minutes(programs[idx].get("time", "00:00"))
                  - self._time_to_minutes(prev.get("time", "00:00"))) * 60.0
        if window <= 0:
            return None
        import duration_cache
        content = duration_cache.get_duration(prev.get("media") or prev.get("path"),
                                              probe=False)
        if content is None:
            return None            # see _junction_tail_room_seconds
        booked = []
        for b in (prev.get("break_plan") or []):
            booked += b.get("adverts") or []
        for spots in (prev.get("banded_adverts") or []):
            booked += spots or []
        breaks = self._booked_advert_seconds(booked)
        # The furniture around each break (bumper, END/PART cards, blackout
        # beats) still airs, so it still has to be paid for.
        n_breaks = (sum(b.get("adverts") is None or bool(b["adverts"]) for b in prev.get("break_plan") or [])
                    or sum(bool(a) for a in prev.get("banded_adverts") or []))
        breaks += n_breaks * 25.0
        return max(0.0, window - content - breaks)

    def _break_floor(self, rules: Dict[str, Any]) -> Tuple[int, float]:
        """The least a break may be: (adverts, seconds)."""
        rules = self._rules_for_library(rules)
        return (int(rules.get("min_adverts_per_break") or 1),
                float(rules.get("break_min_seconds") or 0.0))

    def _proper_break(self, run: Optional[List[str]], rules: Dict[str, Any]) -> bool:
        """Whether a run is a real break. A television break has a decent run of
        adverts in it or it does not happen; it is never one stray spot, or an
        END OF PART card with nothing behind it."""
        least, secs = self._break_floor(rules)
        return bool(run) and len(run) >= least and self._spots_airtime(run) >= secs

    def _drop_scraps(self, programs: List[Dict[str, Any]], rules: Dict[str, Any]) -> int:
        """Empty every booked run too short to be a break; returns the adverts
        dropped. The adverts before a programme are one run to a viewer, so the
        junction's and the gap's are judged together."""
        gone = 0
        for slot in programs:
            for run in ([b.get("adverts") for b in slot.get("break_plan") or []]
                        + list(slot.get("banded_adverts") or [])):
                if run and not self._proper_break(run, rules):
                    gone += len(run)
                    del run[:]
            junction, gap = slot.get("junction_adverts"), slot.get("gap_fill_adverts")
            both = list(junction or []) + list(gap or [])
            # No junction list on an ordinary programme means playout draws it
            # live; on a filler that takes no breaks it means there is none.
            if (both and (junction is not None or slot.get("no_breaks"))
                    and not self._proper_break(both, rules)):
                gone += len(both)
                slot["junction_adverts"], slot["gap_fill_adverts"] = [], []
                slot["gap_ads_capped"] = True
        return gone

    def _break_shares(self, programs: List[Dict[str, Any]], rules: Dict[str, Any],
                      want: float) -> Dict[Tuple[int, int], float]:
        """Seconds each break should run to: {(slot, n): secs}, n = -1 for the
        junction before the slot. Zero means the break is not taken.

        The programme's length says how many breaks it may have; the hour says
        how much advertising there is to go round. Booking in airtime order gave
        the first breaks of an hour their full length and the last one scraps, so
        the hour is shared out first. When a fair share would be too short to be
        a break, whole breaks go instead, from the programme with most of them."""
        cap = float(rules.get("max_advert_seconds_per_hour") or 0.0)
        _, floor = self._break_floor(rules)
        import duration_cache
        breaks: List[List[Any]] = []            # [when, slot, n, wanted]
        for idx, slot in enumerate(programs):
            if (slot.get("type") not in ("programs", "program", "programme", "films", "film")
                    or slot.get("no_breaks")):
                continue
            start = self._time_to_minutes(slot.get("time", "00:00")) * 60.0
            plan = slot.get("break_plan")
            if plan:
                cuts = [(float(b.get("at") or 0.0), float(b.get("target") or want)) for b in plan]
            else:
                secs = duration_cache.get_duration(slot.get("media") or slot.get("path")) or 0.0
                cuts = [(float(c), want) for c in self._banded_break_times(
                    slot.get("media") or slot.get("path"), secs, rules)]
            if self._junction_wants_adverts(slot.get("time")):
                breaks.append([max(0.0, start - want), idx, -1, want])
            spent = 0.0
            for n, (at, target) in enumerate(cuts):
                breaks.append([start + at + spent, idx, n, target])
                spent += target + 25.0
        shares = {(b[1], b[2]): b[3] for b in breaks}
        if cap <= 0:
            return shares
        by_hour: Dict[int, List[List[Any]]] = defaultdict(list)
        for b in breaks:
            by_hour[int(b[0] // 3600)].append(b)
        for here in by_hour.values():
            while floor > 0 and len(here) > 1 and cap / len(here) < floor:
                inside = [b for b in here if b[2] >= 0] or here
                per_slot = defaultdict(int)
                for b in inside:
                    per_slot[b[1]] += 1
                # The later of its breaks: the one nearest the junction after it.
                gone = max(inside, key=lambda b: (per_slot[b[1]], b[0]))
                here.remove(gone)
                shares[(gone[1], gone[2])] = 0.0
            for b in here:
                shares[(b[1], b[2])] = min(b[3], cap / len(here))
        return shares

    def _resolve_day_adverts(self, programs: List[Dict[str, Any]]) -> None:
        """Pre-pick the actual advert FILES for every mid-programme break (both
        break_plan entries and length-BANDED breaks) and every programme_
        junction's ad break in this day's build, drawing from the one shared
        self._day_advert_bag so fairness holds across the whole day (dead air
        always wins over fairness — see AdvertBag/pick_adverts). Mutates
        `programs` in place. direct_playout.py then just plays these back
        instead of drawing fresh at air time.

        Every booking here is charged to a per-CLOCK-HOUR ledger
        (_HourAdvertBudget) and cut short when the hour it airs in has spent its
        allowance. This is the only place that can enforce the code's actual
        limit, because it is the only place that sees the whole day's
        advertising at once and knows what time each run goes out."""
        import duration_cache
        from playout.advert_planner import pick_adverts
        prog_types = ("programs", "program", "programme", "films", "film")
        rules = self._advert_rules()
        # "Advert breaks" off means OFF. The in-programme break planning already
        # honoured this, but the junction and gap bookings below never did, so a
        # station with advertising switched off still aired 3.3 min/hr of it at
        # the junctions and in the gaps.
        if not rules.get("enabled", True):
            return
        max_spot_secs = rules.get("max_advert_seconds") or 0
        configured_max = float(rules.get("break_target_seconds", 150))
        budget = _HourAdvertBudget(rules.get("max_advert_seconds_per_hour"))
        self._last_hour_budget = budget          # for tooling/tests to inspect

        def book(at_secs: float, want_secs: float, beside: Optional[List[str]] = None) -> List[str]:
            """Pick a run for the break airing at `at_secs`, bounded by both its
            own target and whatever that clock hour has left. Charges the
            ledger with what was really picked, not what was asked for —
            pick_adverts fills TOWARDS a target and stops short of it. `beside`:
            what the same break has already."""
            allowed = budget.offer(at_secs, want_secs)
            if allowed < 1.0:
                return []
            picks = pick_adverts(self._get_day_advert_bag(), allowed, max_spot_secs, beside=beside or (),
                                 **self._spot_limits(rules, self._pifs_in(beside))) or []
            used = self._spots_airtime(picks)
            budget.take(at_secs, used)
            return picks

        def book_break(at_secs: float, want_secs: float, beside: Optional[List[str]] = None) -> List[str]:
            """book(), but a proper break or none. Picking stops short of what it
            is asked for, so a run just under the least is drawn again."""
            floor = self._break_floor(rules)[1]
            if want_secs < floor:
                return []
            for extra in (0.0, 15.0, 30.0):
                run = book(at_secs, want_secs + extra, beside)
                if self._proper_break(run, rules):
                    return run
                budget.give_back(at_secs, self._spots_airtime(run))
            return []

        # Before anything is sized: a promo reel's airtime comes out of the
        # junction's room, not out of the adverts' hour (promo_reels.py).
        import promo_reels
        promo_reels.book(programs, rules)

        shares = self._break_shares(programs, rules, configured_max)

        def slot_start_secs(s) -> float:
            return self._time_to_minutes(s.get("time", "00:00")) * 60.0

        for idx, slot in enumerate(programs):
            start = slot_start_secs(slot)
            # _pad_to_nice_start books a provisional gap run while the day is
            # still being laid out, before this ledger exists. Charge it first,
            # so the hour's remaining room accounts for advertising that is
            # already committed rather than handing it out twice.
            pre_secs = self._spots_airtime(slot.get("gap_fill_adverts"))
            if pre_secs > 0:
                budget.take(max(0.0, start - pre_secs), pre_secs)
            # Mid-programme breaks air at content position `at`, pushed later by
            # the junction lead and by every break already taken — so the third
            # break of a programme is charged to the hour it really lands in,
            # not the hour the programme started.
            when = start + self._junction_sequence_seconds(int(start // 60))
            for n, b in enumerate(slot.get("break_plan") or []):
                target = min(float(b.get("target") or configured_max), shares.get((idx, n), configured_max))
                b["adverts"] = book_break(when + float(b.get("at") or 0.0), target)
                if b["adverts"]:
                    when += self._booked_advert_seconds(b["adverts"]) + 25.0   # + break furniture
            if (slot.get("type") in prog_types and not slot.get("no_breaks")
                    and not slot.get("break_plan")):
                # BANDED breaks — a programme/film with no slot-fill plan still
                # gets mid-show breaks, placed by the length band (see
                # _banded_break_times, which mirrors direct_playout's own
                # no-plan branch exactly). Those spots used to be drawn live at
                # air time, so the Rundown had nothing to enumerate and showed a
                # "~N adverts" guess. Pre-pick them here off the SAME day bag, one
                # list per projected cut, and direct_playout plays that list back
                # exactly as it does a break_plan entry's.
                media = slot.get("media") or slot.get("path")
                total = duration_cache.get_duration(media) or 0.0
                cuts = self._banded_break_times(media, total, rules)
                if cuts:
                    lead = self._junction_sequence_seconds(int(start // 60))
                    runs = []
                    spent = 0.0
                    for n, cut in enumerate(cuts):
                        at = start + lead + float(cut) + spent
                        run = book_break(at, shares.get((idx, n), configured_max))
                        runs.append(run)
                        if run:
                            spent += self._booked_advert_seconds(run) + 25.0
                    slot["banded_adverts"] = runs
            if (slot.get("type") in prog_types and not slot.get("no_breaks")
                    and self._junction_wants_adverts(slot.get("time"))):
                # Size the ad break to the room the junction will REALLY have.
                # A flat break_target_seconds here is what put ~6 minutes of
                # adverts behind a cartoon that left 22 seconds of tail room
                # (live 2026-07-26) — see _junction_tail_room_seconds.
                ceiling = shares.get((idx, -1), configured_max)
                room = self._junction_tail_room_seconds(programs, idx)
                if room is not None:
                    available = (room - self._junction_furniture_seconds(slot.get("time"))
                                 - promo_reels.seconds(slot))
                    # ABSORB the slack into THIS break rather than leaving it for
                    # the leftover booking below, which attached it to the slot as
                    # a separate gap_fill run. Because the junction renders
                    # backwards to end at the published time, that run aired
                    # BEFORE the junction did — so a programme ended, one lone
                    # advert played, then a bumper, then the junction's own four.
                    # Two breaks thirty seconds apart is not something a real
                    # station did; one properly bumpered break is.
                    #
                    # Letting a break grow past its target was unsafe before there
                    # was anything bounding it (the "85 minutes of adverts" the
                    # one-break cap was added for). It is bounded twice now:
                    # break_max_seconds here, and the per-clock-hour ceiling
                    # inside book().
                    # Only when the hour is not already shared out between its
                    # breaks: growing this one would starve the others.
                    absorb_to = (float(rules.get("break_max_seconds", 360))
                                 if ceiling >= configured_max else ceiling)
                    ceiling = min(max(ceiling, min(available, absorb_to)), available)
                # The junction plays at the TAIL of the preceding slot, ending
                # at this slot's published time — so it's charged to the hour
                # just before this one when the slot starts on the hour.
                slot["junction_adverts"] = book_break(max(0.0, start - ceiling), ceiling,
                                                      slot.get("gap_fill_adverts"))

            # The start-up takes the first programme's junction: none booked, said
            # outright. Left unsaid, the rundown and the hourly limit guessed at a
            # break there, and real adverts were cut from the opening hour for it.
            if self._opening_introduces(int(start // 60)):
                slot.setdefault("junction_adverts", [])

            # WHATEVER IS STILL LEFT. Everything above books its own slice of the
            # slot; this books the remainder, so no part of the day is left for
            # playout to improvise. Without it that time went to a live draw and,
            # once the ad run hit its cap, to a last-resort station ident — a
            # stretch nothing had planned and the Rundown couldn't name.
            #
            # It bites hardest before a `no_breaks` filler: those get no junction
            # sequence and no junction_adverts at all (both branches above skip
            # them), so the entire gap was unplanned. Live 2026-07-30 that was
            # nine minutes after "A Dirty Shame".
            #
            # Attached to the NEXT slot as gap_fill_adverts, which both consumers
            # already understand — direct_playout plays it back instead of
            # drawing fresh, and build_day_rundown lists the real titles.
            room = self._actual_tail_room_seconds(programs, idx)
            if room is not None and slot.get("type") in prog_types:
                spent = 0.0
                if slot.get("no_breaks"):
                    spent = self._junction_ident_seconds()
                else:
                    spent = self._junction_furniture_seconds(slot.get("time"))
                    spent += promo_reels.seconds(slot)
                    spent += self._booked_advert_seconds(slot.get("junction_adverts"))
                leftover = room - spent
                # CAP IT AT ONE AD BREAK. A gap is only an advert's job up to
                # about the length of a break; beyond that it wants real
                # programming, which is what playout's slack infill picks (a
                # short film, a promo). Booking the whole thing turned a genuine
                # hour-long hole between a short filler and the next programme
                # into an hour of wall-to-wall adverts — 43 to 69 minutes of them
                # in a week, reported live 2026-07-30 as "85 minutes of adverts
                # after The Clock Store, when there should never be more than
                # around 6 minutes". Whatever's left past the cap stays for real
                # content, exactly as it did before any of this.
                # The ceiling is on what this slot ends up carrying IN TOTAL, not
                # on this one booking. _pad_to_nice_start may already have put a
                # run here for the same gap, and appending another capped run on
                # top produced exactly double — 12.0 min against a 6 min setting.
                already = self._booked_advert_seconds(slot.get("gap_fill_adverts"))
                leftover = min(leftover, max(0.0, self._gap_advert_cap(rules) - already))
                # Keep drawing until nothing more will fit. One pick_adverts call
                # fills TOWARDS a target and stops rather than overshooting it, so
                # a single call left a minutes-long sliver behind — still enough
                # for playout to improvise over. The schedule decides what airs,
                # so it has to book the time right down to what no advert can
                # fill; what's left is sub-spot drift the engine simply plays
                # into (it never waits, so there is no dead air).
                # This run airs in the window that ENDS at this slot's published
                # time (see _actual_tail_room_seconds — the room is at the tail
                # of the PRECEDING slot), so charge it there.
                tail_at = max(0.0, start - room)
                wanted = leftover
                booked: List[str] = []
                while leftover >= self._MIN_JUNCTION_BREAK_SECS:
                    picks = book(tail_at, leftover, booked + list(slot.get("gap_fill_adverts") or [])
                                 + list(slot.get("junction_adverts") or []))
                    if not picks:
                        break
                    used = self._booked_advert_seconds(picks)
                    if used <= 0:
                        break            # unmeasurable picks: stop rather than spin
                    booked += picks
                    leftover -= used
                if booked:
                    slot["gap_fill_adverts"] = list(slot.get("gap_fill_adverts") or []) + booked
                # Tell playout the shortfall is DELIBERATE. Its slack filler
                # falls back to a live advert draw whenever the schedule has
                # nothing booked for a gap (direct_playout._fill_slack_to) —
                # which would quietly hand back every second the ceiling just
                # took away. With this set it spends the gap on real content
                # instead, which is the whole point of taking it.
                if budget.enabled and leftover >= self._MIN_JUNCTION_BREAK_SECS and wanted > 0:
                    slot["gap_ads_capped"] = True

    # How many measure-and-trim rounds the hour ceiling gets. Each round drops
    # the last spot of the worst run in every breaching hour, so a badly
    # over-committed hour needs several; in practice a day converges in two or
    # three and the loop is a guard against pathological input, not the plan.
    _HOUR_TRIM_ROUNDS = 12

    def _settle_advert_hours(self, programs: List[Dict[str, Any]], day_name: str) -> None:
        """Hold the hour ceiling against the FINAL times. Re-timing the day moves
        breaks across the hour, so a day trimmed before it could still go out
        with eleven minutes in one hour. Trim and re-time in turn, and finish on
        a trim: that only shortens runs, so no slot moves after it."""
        for _ in range(3):
            if not self._trim_to_hour_ceiling(programs):
                return
            self._reconcile_day_timings(programs, day_name)
        self._trim_to_hour_ceiling(programs)

    # Time over before a programme, past its own junction, that wants closing.
    _SPARE_ALLOWED_SECS = 120.0
    _EVEN_OUT_MOVES = 24

    def _close_leftover_gaps(self, programs: List[Dict[str, Any]], day_name: str) -> None:
        """What the hour ceiling took out, put to use. The trim is the last word
        on the adverts, and a whole break taken out before a fixed slot left up
        to twelve minutes there for playout to fill with information films
        (Christmas week 2026). No programme moves here: a short goes in where
        one fits, then the hour's adverts go to where the time is."""
        added = self._shorts_into_gaps(programs, day_name)
        self._trim_to_hour_ceiling(programs)        # closes what was open for a live draw
        moves = self._adverts_to_gaps(programs)
        self._trim_to_hour_ceiling(programs)
        if added or moves:
            logger.info("%s: %d short programme(s) added and %d advert(s) placed where time was "
                        "left before a programme", day_name.title(), added, moves)

    def _spare_before(self, programs: List[Dict[str, Any]], i: int) -> float:
        """Seconds with nothing booked between the programme before slot `i`,
        with its breaks and the junction into `i`, and the start of `i`."""
        prev, slot = programs[i - 1], programs[i]
        if any(s.get("type") not in self._RECONCILE_PROG_TYPES for s in (prev, slot)):
            return 0.0
        import duration_cache
        if duration_cache.get_duration(prev.get("media") or prev.get("path"), probe=False) is None:
            return 0.0                              # length unknown: not known to be spare
        window = (self._time_to_minutes(slot.get("time", "00:00"))
                  - self._time_to_minutes(prev.get("time", "00:00"))) % (24 * 60) * 60.0
        return window - self._slot_air_seconds(prev, programs[i - 2] if i > 1 else None, slot)

    def _shorts_into_gaps(self, programs: List[Dict[str, Any]], day_name: str) -> int:
        """A short programme into every gap one fits. Where the gap follows a
        short already, a longer one takes its place if that closes it better."""
        import duration_cache
        length = lambda p: duration_cache.get_duration(p, probe=False)
        day, added, i = 24 * 60, 0, 1
        while i < len(programs):
            slot, prev = programs[i], programs[i - 1]
            spare = self._spare_before(programs, i)
            swap = bool(prev.get("reconciled_filler")) and spare >= self._SPARE_ALLOWED_SECS
            room = int((spare + ((length(prev.get("media")) or 0.0) if swap else -60.0)) // 60)
            if spare < self._SPARE_ALLOWED_SECS or room < self.ANCHOR_FILLER_MIN_GAP:
                i += 1
                continue
            starts = self._time_to_minutes(slot["time"])
            if swap:
                at = self._time_to_minutes(prev["time"])
            else:                                   # rounded up to a minute, hence the 60 above
                junction = 0.0 if slot.get("no_breaks") else self._junction_air_seconds(slot, starts)
                at = int(self._up_to_minute(
                    starts * 60.0 - spare - junction
                    - self._booked_advert_seconds(slot.get("gap_fill_adverts"))) // 60) % day
            pick = (self._pick_gap_programme(day_name, at, room)
                    if room > self.SHORT_FILLER_MAX_MINUTES else None) \
                or self._pick_short_filler(day_name, at, room, closest=True)
            media = pick[0] if pick else {}
            secs = length(media.get("path")) if media else None
            if not secs or (swap and secs < length(prev["media"]) + 60.0):
                i += 1
                continue
            row = {"time": self._minutes_to_time(at), "duration": (starts - at) % day, "type": "programs",
                   "source": self._filler_source(), "media": media.get("path"),
                   **self._episode_fields(media),
                   "title": self._get_program_title(media, "programs"),
                   "no_breaks": True, "reconciled_filler": True,
                   # What introduces it was booked for the one it replaces.
                   "junction_adverts": prev.get("junction_adverts") or [] if swap else [],
                   "gap_fill_adverts": prev.get("gap_fill_adverts") or [] if swap else [],
                   "gap_ads_capped": True}
            trial = programs[:i - 1] + [row] + programs[i:] if swap else programs[:i] + [row] + programs[i:]
            here = i if swap else i + 1             # where `slot` is now
            if self._spare_before(trial, here) < 0:
                i += 1                              # longer on air than it promised
                continue
            if not swap:
                prev["duration"] = (at - self._time_to_minutes(prev["time"])) % day
            slot["gap_ads_capped"] = True           # the little that is left is not for adverts
            programs[:] = trial
            added += 1
            i = here + 1
        return added

    def _adverts_to_gaps(self, programs: List[Dict[str, Any]]) -> int:
        """Even the spare time out: one advert at a time to the junction with
        most of it, new if its hour has room, otherwise from a break in the same
        hour that can spare one. Every break stays a proper one, none grows past
        the longest allowed, and no hour goes over."""
        import duration_cache
        from playout.advert_planner import SPOT_CHANGEOVER_SECS, pick_adverts, pif_limit
        rules = self._advert_rules()
        cap = float(rules.get("max_advert_seconds_per_hour") or 0.0)
        longest = float(rules.get("break_max_seconds") or 0.0)
        if not rules.get("enabled", True) or cap <= 0 or longest <= 0:
            return 0
        secs = lambda p: (duration_cache.get_duration(p, probe=False) or self._RUNDOWN_AVG_SPOT_SECS) + SPOT_CHANGEOVER_SECS
        before = lambda s: list(s.get("junction_adverts") or []) + list(s.get("gap_fill_adverts") or [])
        within = lambda: max(self._advert_hours(programs)[0].values(), default=0.0) <= cap
        if not within():
            return 0                                # the trim has said why
        max_spot = float(rules.get("max_advert_seconds") or 0)
        given_up: set = set()
        moves = 0
        for _ in range(self._EVEN_OUT_MOVES):
            spare = {i: self._spare_before(programs, i) for i in range(1, len(programs))}
            todo = [i for i, s in spare.items() if s > self._SPARE_ALLOWED_SECS and i not in given_up
                    and not programs[i].get("no_breaks") and programs[i].get("junction_adverts") is not None
                    and self._junction_wants_adverts(programs[i].get("time"))]
            if not todo:
                break
            i = max(todo, key=lambda k: spare[k])
            slot = programs[i]
            run = slot["junction_adverts"]
            room = min(longest - self._spots_airtime(before(slot)), spare[i] - 30.0)
            kept, done = list(run), False
            # New ones first: enough to make a proper break when there is none.
            want = (self._break_floor(rules)[1] + 20.0) if not before(slot) else (max_spot or 45.0)
            fresh = pick_adverts(self._get_day_advert_bag(), min(room, want), max_spot, beside=before(slot),
                                 **self._spot_limits(rules, self._pifs_in(before(slot)))) if room >= 15.0 else []
            if fresh:
                run += fresh
                done = self._proper_break(before(slot), rules) and within()
                if not done:
                    run[:] = kept
            if not done and before(slot):
                # From the run in the same hour whose own programme has least over.
                hour = (self._time_to_minutes(slot["time"]) * 60 - 1) // 3600
                refs = [r for h, by in self._advert_hours(programs)[1].items() if h % 24 == hour % 24 for r in by]
                donors = []
                for ref in dict.fromkeys(refs):
                    # A break inside a programme empties into the time after it.
                    to = ref[1] if ref[0] in ("junction", "gap") else ref[1] + 1
                    src = self._run_for(programs, ref)
                    if to != i and src and 0 < to < len(programs):
                        donors.append((spare.get(to, 0.0), to, src))
                for left, to, src in sorted(donors, key=lambda d: d[0]):
                    spot = src[-1]
                    if (secs(spot) > room or left + secs(spot) > spare[i] - secs(spot)
                            or not self._proper_break(src[:-1], rules)
                            or self._pifs_in([spot]) and self._pifs_in(before(slot)) >= pif_limit(rules)):
                        continue
                    src.pop()
                    run.append(spot)
                    done = within()
                    if done:
                        break
                    run.pop()
                    src.append(spot)
            if done:
                moves += 1
            else:
                given_up.add(i)
        return moves

    @staticmethod
    def _run_for(programs: List[Dict[str, Any]], ref) -> Optional[List[str]]:
        """The actual list of advert paths a rundown row came from."""
        kind, idx, i = ref
        if not (0 <= idx < len(programs)):
            return None
        slot = programs[idx]
        if kind == "junction":
            return slot.get("junction_adverts")
        if kind == "gap":
            return slot.get("gap_fill_adverts")
        if kind == "plan":
            bp = slot.get("break_plan") or []
            return bp[i].get("adverts") if i < len(bp) else None
        if kind == "banded":
            runs = slot.get("banded_adverts") or []
            return runs[i] if i < len(runs) else None
        return None

    def _advert_hours(self, programs: List[Dict[str, Any]]):
        """What will really air: ({hour: seconds}, {hour: {run: seconds}})."""
        from playout.advert_planner import SPOT_CHANGEOVER_SECS
        per_hour: Dict[int, float] = defaultdict(float)
        # hour -> ref -> seconds that ref contributes to that hour
        contrib: Dict[int, Dict[Any, float]] = defaultdict(lambda: defaultdict(float))
        current = None
        for el in self.build_day_rundown(programs):
            # Hours past midnight belong to this broadcast day (tomorrow's
            # build starts at breakfast), so they are held to the limit too,
            # under their own keys: 24 is midnight to one.
            offset = int(el.get("day_offset") or 0)
            kind = el.get("kind")
            if el.get("ads_ref") is not None:
                current = tuple(el["ads_ref"])
                continue
            ref = (("live", el["live_slot"], 0) if el.get("live_slot") is not None else current)
            if kind == "advert" and ref is not None:
                # A spot straddling the hour is charged to BOTH hours in the
                # proportion it occupies them, the way a regulator counts
                # occupancy — and the way _HourAdvertBudget and the
                # compliance scan already do. Charging it wholly to the hour
                # it starts in leaves a run that begins at :58 invisible to
                # the next hour, which is exactly how two 7.2-minute hours
                # survived a 7.0 ceiling on the first live rebuild.
                t = float(el.get("start_secs") or 0.0) % 86400.0 + offset * 86400.0
                left = float(el.get("dur") or 0.0) + SPOT_CHANGEOVER_SECS
                while left > 0.01:
                    hour = int(t // 3600)
                    chunk = min(3600.0 - (t % 3600.0), left)
                    per_hour[hour] += chunk
                    contrib[hour][ref] += chunk
                    left -= chunk
                    t += chunk
            elif kind in ("programme", "closedown", "promo", "ident", "clock", "junction"):
                # Break furniture (cards, fades, bumpers) sits between the
                # header and its spots, so only real content ends a run.
                current = None
        return per_hour, contrib

    def _trim_to_hour_ceiling(self, programs: List[Dict[str, Any]]) -> int:
        """Returns how many spots were dropped. Enforce max_advert_seconds_per_hour against what will ACTUALLY air.

        _resolve_day_adverts books against an estimated airtime for each break,
        and estimates drift: a mid-programme break's real slot depends on the
        parts either side of it, the furniture inside it, and whether the
        junction renders forwards or backwards — enough to move a break across
        an hour boundary. Measured on a generated week, the ledger itself never
        exceeded seven minutes in any hour while the projected schedule still
        breached it 25 times, purely from that drift.

        So this stops estimating and measures: build_day_rundown is the same
        projection the Rundown tab shows and the compliance scan reads, and the
        advert rows in it carry an `ads_ref` back to the list in `programs` that
        produced them. Any hour over the ceiling has its longest contributing
        run shortened by one spot, and the day is re-measured. Removing spots
        never leaves a hole: the time becomes slack before the next programme,
        which playout fills with real content.
        """
        rules = self._advert_rules()
        cap = float(rules.get("max_advert_seconds_per_hour") or 0.0)
        dropped = 0
        if cap <= 0:
            return dropped

        for _ in range(self._HOUR_TRIM_ROUNDS):
            dropped += self._drop_scraps(programs, rules)
            per_hour, contrib = self._advert_hours(programs)
            over = sorted((h for h, s in per_hour.items() if s > cap),
                          key=lambda h: -per_hour[h])
            if not over:
                return dropped
            trimmed = False
            for hour in over:
                # Time left open for a live draw goes first: marking it as spent
                # costs no booked spot, and trimming spots only made it longer.
                live = [ref for ref in contrib[hour] if ref[0] == "live"]
                if live:
                    for ref in live:
                        programs[ref[1]]["gap_ads_capped"] = True
                        dropped += 1
                    trimmed = True
                    continue
                # Take from whichever run is doing the most damage in this hour,
                # but only while what is left is still a proper break. When every
                # run is as short as a break can be, one whole break goes: inside
                # a programme that has several before the only one it has, and
                # either before the junction, where a programme has to end anyway.
                runs = [(ref, self._run_for(programs, ref)) for ref, _s in
                        sorted(contrib[hour].items(), key=lambda x: -x[1])]
                runs = [(ref, run) for ref, run in runs if run]
                spare = next(((ref, run) for ref, run in runs
                              if ref[0] == "gap" or self._proper_break(run[:-1], rules)), None)
                if spare:
                    ref, run = spare
                    run.pop()          # drop its last spot
                    dropped += 1
                elif runs:
                    per_slot = Counter(ref[1] for ref, _r in runs if ref[0] in ("plan", "banded"))
                    ref, run = max(runs, key=lambda x: (x[0][0] in ("plan", "banded"),
                                                        per_slot[x[0][1]], x[0][2]))
                    dropped += len(run)
                    del run[:]
                if runs:
                    if ref[0] == "gap":
                        programs[ref[1]]["gap_ads_capped"] = True
                    trimmed = True
            if not trimmed:
                # Every breaching hour is already empty of removable spots —
                # the overage is furniture or an unresolved estimate, not
                # something this pass can act on.
                logger.warning("Advert hour ceiling: %d hour(s) still over %.0fs with nothing "
                               "left to trim: %s", len(over), cap,
                               ", ".join(f"{h % 24:02d}:00 {per_hour[h]:.0f}s" for h in over))
                return dropped
        # The last round has not been measured yet: it may have been enough.
        per_hour, _contrib = self._advert_hours(programs)
        over = [h for h in sorted(per_hour) if per_hour[h] > cap]
        if over:
            logger.warning("Advert hour ceiling: still over %.0fs after %d trim rounds: %s", cap,
                           self._HOUR_TRIM_ROUNDS,
                           ", ".join(f"{h % 24:02d}:00 {per_hour[h]:.0f}s" for h in over))
        return dropped

    def _get_timeslot_mix(self, hour: float) -> Dict[str, float]:
        """Get content mix for current hour of day."""
        for (start, end), mix in self.TIMESLOT_TEMPLATES.items():
            if start <= hour < end:
                return mix
        # Default to primetime
        return self.TIMESLOT_TEMPLATES[(20.5, 22.5)]

    def _choose_content_type(
        self, timeslot_mix: Dict[str, float], day_mix: Dict[str, float]
    ) -> Optional[str]:
        """Choose content type weighted by timeslot and day patterns."""
        combined = {}

        if self._mix_given:
            # The operator's percentage is the base; the time-of-day template
            # only nudges it, by between half and one-and-a-half times. Averaging
            # the two (below) let the template's "films only after 22:30" and
            # "midday films" outvote a 5% film setting outright.
            for content_type, base in day_mix.items():
                w = float(base or 0) * (0.5 + float(timeslot_mix.get(content_type, 0)))
                if w > 0:
                    combined[content_type] = w
            if combined:
                types = list(combined.keys())
                return random.choices(types, weights=[combined[t] for t in types], k=1)[0]

        # Blend timeslot and day preferences
        for content_type in set(timeslot_mix.keys()) | set(day_mix.keys()):
            timeslot_weight = timeslot_mix.get(content_type, 0)
            day_weight = day_mix.get(content_type, 0)
            # Average the weights
            combined[content_type] = (timeslot_weight + day_weight) / 2

        if not combined:
            return None

        # Weighted random selection
        types = list(combined.keys())
        weights = [combined[t] for t in types]
        return random.choices(types, weights=weights, k=1)[0]

    # Content types whose files can be part of an episodic series (films can
    # be — some libraries hold TV box-sets under "films" — adverts/idents never are).
    _EPISODIC_CONTENT_TYPES = ("programs", "films")
    _SERIES_CONTINUE_PROBABILITY = 0.7  # how often we prefer the next episode of an in-progress series over a fresh pick

    def _get_media_with_metadata(self, source: str) -> List[Dict[str, Any]]:
        """Scanned items for `source` joined with sidecar metadata (rating,
        tags, watershed) — needed for rule enforcement below. Cached per
        generator instance (see __init__) since it's called many times over
        a full week's generation."""
        if source not in self._metadata_cache:
            raw: List[Dict[str, Any]] = []
            for name in self._bucket_sources(source):
                raw.extend(self.media_scanner.get_items_with_metadata(name) or [])
            items = self._channel_items(raw)
            # Drop items the user has disabled in the Library — they never get
            # scheduled (same exclusion the playout applies via is_broadcast_eligible).
            items = [m for m in items if not (m.get("metadata") or {}).get("disabled")]
            if source == self.source_map.get("films", "films"):
                items = self._modern_films_late(items)
            if channel_theme.all_day(self._theme()):
                items = self._on_theme(items, source)
            self._metadata_cache[source] = self._expand_episodes(items)
        return self._season_filter(self._metadata_cache[source])

    def _theme(self) -> Dict[str, Any]:
        """What this channel is about, if it is about something (channel_theme.py)."""
        if getattr(self, "_theme_now", None) is None:
            self._theme_now = channel_theme.load(getattr(self, "channel", None))
        return self._theme_now

    def _on_theme(self, items: List[Dict[str, Any]], source: str) -> List[Dict[str, Any]]:
        """Those that are on the channel's theme. A source with none of it keeps
        everything: a theme that empties a channel is a mistake, not a wish."""
        kept = channel_theme.filter_items(self._theme(), items)
        if items and not any(channel_theme.picked(self._theme(), m) for m in kept):
            if source not in self.__dict__.setdefault("_theme_said", set()):
                self._theme_said.add(source)
                logger.warning("Nothing in %s is on the theme %r: using all of it", source, self._theme()["text"])
            return items
        return kept

    def _modern_films_late(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Films from the channel's `modern_films_from` year onwards, marked to
        wait until nine. Only for building a schedule: the library's own record
        is not touched, and a film with no year in its name is left alone."""
        import auto_schedule
        try:
            first = int(auto_schedule.load_auto_generate_config().get("modern_films_from") or 0)
        except (TypeError, ValueError):
            first = 0
        if first <= 0:
            return items
        return [dict(m, metadata=dict(m.get("metadata") or {}, watershed="after_21"))
                if int(same_content._year(m["path"]) or 0) >= first else m for m in items]

    @staticmethod
    def _episode_fields(media: Dict[str, Any]) -> Dict[str, Any]:
        """The slot fields that make a row play ONE episode of a longer
        recording. Empty for an ordinary file, so spreading it into a slot is
        always safe."""
        win = media.get("episode_window")
        if not win:
            return {}
        return {"media_start": win[0], "media_end": win[1],
                # What repeat-avoidance should remember, since the file path
                # cannot distinguish one episode from its six siblings.
                "airing_key": media.get("airing_key")}

    def _expand_episodes(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Replace each CONFIRMED multi-episode file with one item per episode.

        This is the single point where the rest of the generator stops seeing a
        three-hour recording and starts seeing seven programmes. Everything
        downstream — daypart ratios, durations, rule checks, anchors — then
        works unchanged, because each episode looks like an ordinary item that
        happens to carry a window.

        Each episode inherits the file's metadata, so tags, rating and
        watershed still apply: they are properties of the content, and the
        content is the same content.

        The episodes of one file stay together and in order, immediately where
        the file was, so the series/tag anchors — which walk their matches in
        filename order and remember an INDEX — advance through episodes one at
        a time instead of jumping a whole recording per week."""
        import episode_markers
        import film_speed

        out: List[Dict[str, Any]] = []
        expanded = 0
        for m in items:
            eps = episode_markers.episodes_of(m.get("metadata") or {})
            if not eps:
                out.append(m)
                continue
            for ep in eps:
                try:
                    start, end = float(ep["start"]), float(ep["end"])
                except (KeyError, TypeError, ValueError):
                    continue
                if end - start < 60:
                    continue
                child = dict(m)
                child["duration"] = (end - start) / film_speed.speed_of(m.get("path"))
                child["title"] = ep.get("title") or m.get("title")
                child["episode_window"] = (round(start, 1), round(end, 1))
                child["airing_key"] = f"{m.get('path')}#ep{ep.get('index') or len(out)}"
                # The filename is what several orderings sort on; keep the
                # file's, so episodes of one recording stay adjacent.
                child["filename"] = m.get("filename")
                out.append(child)
            expanded += 1
        if expanded:
            logger.info("Expanded %d multi-episode file(s) into individual episodes for scheduling",
                        expanded)
        return out

    def _watershed_violation(self, meta: Dict[str, Any], now_min: int) -> Optional[str]:
        """None if `meta` may air at `now_min` under the watershed; otherwise
        why not.

        HARD. Separated from the daypart-tag restriction below because the two
        deserve opposite treatment when nothing else will fit. A slot that can
        only be filled by breaking a daypart's "kids" tag is better filled than
        empty — the cost is a programme that doesn't suit the hour. A slot that
        can only be filled by breaking the WATERSHED is not: the cost there is
        an 18 at ten past six in the morning, which is the one thing a station
        does not get to do because the alternative was inconvenient.

        Measured before this split: 83 logged breaches, including
        Chernobyl (18) placed at 06:10, 08:20 and 10:10 on 2026-08-12, and the
        15-rated film reported on air at 19:58 on 2026-08-13. Every one of them
        came from the "no rule-compliant alternative was available" fallback,
        not from the check failing to fire.

        Note what this does NOT depend on: the item's own `watershed` field.
        A rating rule is the station's policy and outranks per-file settings —
        `any_time` on a 15 means "this file carries no restriction of its own",
        never "exempt from the 21:00 rule". rules_engine.watershed_ok has always
        read it that way; the fallback was what made it look otherwise."""
        from rules_engine import watershed_reason
        return watershed_reason(meta, now_min)

    def _rule_violation(self, meta: Dict[str, Any], day_name: str, now_min: int,
                         content_type: str) -> Optional[str]:
        """None if `meta` is fine to air now; otherwise a human-readable reason
        it isn't, so a forced fallback pick can be logged with the actual
        cause rather than a generic message."""
        from rules_engine import restricted_tag
        hard = self._watershed_violation(meta, now_min)
        if hard:
            return hard
        # Daypart tag restriction (e.g. Saturday morning -> "kids") is about
        # which PROGRAMME airs, not which advert/ident fills a break — scope
        # it to programme-like content so it can't starve those out.
        if content_type in self._EPISODIC_CONTENT_TYPES:
            from rules_engine import exclusive_violation, tags_match
            tag = restricted_tag(day_name, now_min)
            if tag and not tags_match(meta.get("tags"), tag):
                return f"daypart restricted to '{tag}' tag, item isn't tagged '{tag}'"
            excl = exclusive_violation(meta.get("tags"), day_name, now_min)
            if excl:
                return excl
        return None

    def _passes_rules(self, meta: Dict[str, Any], day_name: str, now_min: int,
                       content_type: str) -> bool:
        return self._rule_violation(meta, day_name, now_min, content_type) is None

    _FIT_REPICK_TRIES = 8

    def _can_air(self, m: Dict[str, Any], at: int) -> bool:
        """Allowed at this hour, and in a format this machine can play."""
        if self._watershed_violation(m.get("metadata", {}), at) is not None:
            return False
        try:
            import transcode_queue
            cfg = transcode_queue.load_config()
            return not (cfg.get("enabled") and transcode_queue.needs_transcode(m["path"], probe=False, cfg=cfg))
        except Exception:  # noqa: BLE001
            return True

    def _longest_off_air(self, items: List[Dict[str, Any]], keep: int = 10) -> List[Dict[str, Any]]:
        """When a film has to be a repeat, one of those not shown for longest,
        and not one this build has already used."""
        import recent_airings
        key = lambda m: m.get("airing_key") or m["path"]  # noqa: E731
        fresh = [m for m in items if key(m) not in self._placed_paths] or items
        return sorted(fresh, key=lambda m: recent_airings.last_seen(key(m)) or 0.0)[:keep]

    def _pick_media_fitting(self, source: str, content_type: str, day_name: str,
                            current_time: int, room_min: int
                            ) -> Optional[Tuple[Dict[str, Any], float]]:
        """(media, real_seconds) for something from `source` whose whole slot —
        content plus its junction and mid-programme breaks — fits inside
        `room_min` minutes, or None if nothing does.

        Used when the first pick would overrun a recurring anchor. Re-draws
        rather than filtering the library, because _get_media_for_slot carries
        the series-order, watershed, daypart-rule and already-aired-this-week
        logic that a duration filter here must not bypass; bounded tries keep
        the probe cost flat. Whatever it returns has already been through all
        of that."""
        import duration_cache
        seen = set()
        before = set(self.daily_used_content[day_name])
        kept = None
        drawn: List[str] = []
        try:
            for _ in range(self._FIT_REPICK_TRIES):
                m = self._get_media_for_slot(source, content_type, day_name, current_time)
                if not m:
                    return None
                path = m.get("path")
                drawn.append(path)
                if not path or path in seen:
                    continue
                seen.add(path)
                real = duration_cache.get_duration(path) or 0.0
                if real <= 0:
                    continue
                if self._programme_slot_minutes(real, start_min=current_time) <= room_min:
                    kept = path
                    drawn.pop()
                    return m, real
            return None
        finally:
            self._put_back(day_name, drawn, before | {kept})

    def _put_back(self, day_name: str, paths: List[Optional[str]], keep: set) -> None:
        """Undo the "used today" marks of draws that were turned down. Every draw
        leaves one, so fitting a single slot used up dozens of films and their
        shows' daily allowance, and later slots found nothing left."""
        counts = self._day_cap_state(day_name)
        for p in paths:
            if not p:
                continue
            if p not in keep:
                self.daily_used_content[day_name].discard(p)
            key = self._show_key(p)
            if counts.get(key, 0) > 0:
                counts[key] -= 1

    # ---- once-a-day (or N-a-day) per show ---------------------------------
    # Folders that hold many different shows rather than being a show themselves.
    # Plus the folders a source is split into between channels (channels.split_folders).
    _SHOW_CONTAINERS = {"programmes", "tv programmes", "childrens", "cartoons", "movies",
                        "films", "christmas films"}

    @classmethod
    def _show_key(cls, path: Optional[str]) -> str:
        """Which SHOW a file belongs to, for the per-day limit: the first folder
        below the media root that isn't a multi-show container (the library is
        one folder per show), else the filename's title before any ':', '|' or
        ' - ' for loose files in a container."""
        import re as _re
        if not path:
            return ""
        segs = [x for x in str(path).replace("\\", "/").split("/") if x]
        # Start below whichever configured library folder holds the file, so
        # the folder layout above it (a NAS mount, a drive) never counts.
        root = _source_root_for(str(path))
        if root:
            i = len([x for x in root.replace("\\", "/").split("/") if x])
        else:
            i = max(0, len(segs) - 2)
        try:
            import channels as _ch
            split = _ch.split_folders()
        except Exception:  # noqa: BLE001
            split = frozenset()
        import tag_taxonomy
        for n, seg in enumerate(segs[i:-1], i):
            if seg.strip().lower() in cls._SHOW_CONTAINERS or seg.strip().lower() in split:
                continue
            # "Comedy/Hi-de-Hi!/..." or "Horror/Dracula.mp4": a folder for a kind,
            # not a show. (But "Soap/Season 1/..." or "Soap/Soap S01E01.mp4" is one
            # that happens to be called that.)
            if (tag_taxonomy.normalize(seg) in tag_taxonomy.GENRES
                    and not _re.match(rf"(season|series|s)\s*\d|{_re.escape(seg.strip())}\b", segs[n + 1].strip(), _re.I)):
                continue
            return seg.strip().lower()
        stem = os.path.splitext(segs[-1])[0] if segs else ""
        stem = _re.sub(r"\s*\[[^\]]*\]\s*", " ", stem)
        head = _re.split(r"\s*[：:|｜]\s*|\s+-\s+", stem, maxsplit=1)[0]
        return _re.sub(r"\s+", " ", head).strip().lower()

    def _day_cap_state(self, day_name: str):
        st = getattr(self, "_show_day_counts", None)
        if st is None or st[0] != day_name:
            from collections import Counter
            st = (day_name, Counter())
            self._show_day_counts = st
        return st[1]

    def _show_cap(self, key: str, path: Optional[str]) -> Optional[int]:
        """The day's limit for this show, or None when it isn't limited."""
        import rules_engine
        cfg = rules_engine.load_max_per_day()
        if key in cfg["shows"]:
            n = cfg["shows"][key]
            return n if n > 0 else None
        n = int(cfg.get("default") or 0)
        if n <= 0:
            return None
        import duration_cache
        secs = duration_cache.get_duration(path, probe=False) if path else None
        if secs is not None and secs < float(cfg.get("min_minutes") or 0) * 60:
            return None   # shorts and cartoons fill gaps; not limited
        return n

    def _anchor_reserve_key(self, rule: Dict[str, Any]) -> Optional[str]:
        """The show a fixed-time rule books, when that is knowable in advance."""
        if rule.get("directory"):
            return self._show_key(str(rule["directory"]).rstrip("/") + "/x.mp4")
        if rule.get("series"):
            return str(rule["series"]).strip().lower()
        if rule.get("tag") and rule.get("source"):
            src = (self.media_scanner.sources or {}).get(rule["source"]) or {}
            if src.get("path"):
                return self._show_key(str(src["path"]).rstrip("/") + "/x.mp4")
        return None

    def _reserve_anchor_shows(self, day_name: str) -> None:
        """Book today's fixed-time slots up front, so the free choice earlier in
        the day can't use up a show the rules area has booked for later."""
        from collections import Counter
        self._day_cap_state(day_name).clear()
        self._cap_reserved = Counter()
        self._anchor_reserved_series = set()
        for _mins, rule in self._get_recurring_anchors(day_name):
            k = self._anchor_reserve_key(rule)
            if k:
                self._cap_reserved[k] += 1
            for d in (rule.get("then") or []):
                self._cap_reserved[self._show_key(str(d).rstrip("/") + "/x.mp4")] += 1
            if rule.get("series"):
                self._anchor_reserved_series.add(str(rule["series"]).strip().lower())

    def _note_show_aired(self, day_name: str, path: Optional[str]) -> None:
        self._day_cap_state(day_name)[self._show_key(path)] += 1

    def _within_day_cap(self, items: List[Dict[str, Any]], day_name: str) -> List[Dict[str, Any]]:
        """Drop candidates whose show has already had its share of today. Falls
        back to the unfiltered list only if that would leave nothing."""
        counts = self._day_cap_state(day_name)
        reserved_series = getattr(self, "_anchor_reserved_series", set()) or set()
        keep = []
        for m in items:
            key = self._show_key(m.get("path"))
            cap = self._show_cap(key, m.get("path"))
            if cap is None:
                keep.append(m)
                continue
            reserved = getattr(self, "_cap_reserved", None) or {}
            used = counts.get(key, 0) + max(0, reserved.get(key, 0))
            if reserved_series:
                from series_info import parse_episode_info
                info = parse_episode_info(m.get("filename", ""), m.get("path"))
                if info and info["series"].strip().lower() in reserved_series:
                    used += max(0, reserved.get(info["series"].strip().lower(), 0))
            if used < cap:
                keep.append(m)
        if not keep and items:
            logger.info("Per-day limit: nothing left under the limit on %s — allowing a repeat "
                        "rather than an empty slot", day_name)
            return items
        return keep

    _SHORT_SECS = 12 * 60           # under this it is a cartoon or a filler
    _MAX_SHORTS_IN_A_ROW = 2
    _shorts_so_far = 0              # how many the day being built ends with, kept by the day loop

    def _shorts_at_end(self, programs: List[Dict[str, Any]]) -> int:
        """How many short items in a row the listing ends with."""
        import duration_cache
        n = 0
        for p in reversed(programs):
            secs = duration_cache.get_duration(p["media"], probe=False) if p.get("media") else None
            if secs is None or secs >= self._SHORT_SECS:
                break
            n += 1
        return n

    def _slot_sized(self, items: List[Dict[str, Any]], content_type: str,
                    day_name: str, now_min: int) -> List[Dict[str, Any]]:
        """Drop what is the wrong length to be a programme or film in its own
        right. Shorts fill gaps (_pick_short_filler), but with 200 cartoons in
        the library a free choice kept landing on them and whole mornings went
        out as nothing else; and a five-hour compilation is not a programme
        (both 2026-12-09). Children's hours keep their cartoons, but two in a
        row at most: 31 December 2026 had eight, 82 minutes of them. Unmeasured
        files are kept, and so is everything if nothing would be left."""
        import duration_cache
        from rules_engine import restricted_tag, tag_list
        if content_type == "films":
            lo, hi = 40 * 60, 5 * 3600
        elif content_type == "programs":
            kids = "kids" in [str(t).lower() for t in tag_list(restricted_tag(day_name, now_min % (24 * 60)))]
            short_ok = kids and self._shorts_so_far < self._MAX_SHORTS_IN_A_ROW
            lo, hi = (0 if short_ok else self._SHORT_SECS), 4 * 3600
        else:
            return items
        keep = []
        for m in items:
            secs = duration_cache.get_duration(m["path"], probe=False)
            if secs is None or lo <= secs <= hi:
                keep.append(m)
        return keep or items

    def _get_media_for_slot(
        self, source: str, content_type: str, day_name: str, current_time: int = 0
    ) -> Optional[Dict[str, Any]]:
        """Get media from source, avoiding repeats within the day. For
        episodic content, prefers the next unaired episode of a series
        already in rotation (real TV convention: episodes air in broadcast
        order) over a pure random pick. Candidates are filtered by watershed
        rating and daypart tag-restriction rules (blueprint 3.3/3.4) before
        picking.

        The two kinds of rule are enforced differently on purpose. The
        WATERSHED is hard: nothing showable at this hour means None, and the
        slot goes unfilled from this source. The daypart tag restriction is
        soft: if enforcing it would leave nothing, the filter is dropped and
        the pick is logged as a violation rather than leaving the slot empty.
        See _watershed_violation for why they part company."""
        try:
            media_list = self._get_media_with_metadata(source)
            if not media_list:
                return None
            theme = self._theme()
            if not channel_theme.all_day(theme) and channel_theme.applies(theme, day_name, current_time % (24 * 60)):
                media_list = self._on_theme(media_list, source)
            media_list = self._slot_sized(media_list, content_type, day_name, current_time)
            media_list = self._not_elsewhere(media_list)

            available = [
                m for m in media_list if m["path"] not in self.daily_used_content[day_name]
            ]
            if not available:
                available = media_list  # allow repeats once everything's been used
            available = self._within_day_cap(available, day_name)

            # Anything this station has put out in the last `avoid_repeat_days`
            # is set aside first — the only rule that survives a rebuild, since
            # the day and week rules above start afresh each time, which is why
            # rebuilding a few times over a few days could keep landing on the
            # same film. `_placed_paths` is the other half: what THIS build has
            # already put on an earlier day (see _mark_placed), because
            # _recently_used is a snapshot from before the build and never
            # moves, and nothing else covers a FILM across a week —
            # daily_used_content clears every day and week_series_episodes only
            # tracks episodes.
            #
            # Both are dropped the moment they would leave nothing: a repeat is
            # better than a hole, and a small library would otherwise exclude
            # itself entirely.
            if self._recently_used or self._placed_paths:
                unseen = [m for m in available
                          if (m.get("airing_key") or m["path"]) not in self._recently_used
                          and (m.get("airing_key") or m["path"]) not in self._placed_paths]
                # "Leave nothing" means nothing that may AIR at this hour. Judged
                # on the whole list, a few barred films were enough to keep the
                # repeats out, and the watershed below then emptied the slot.
                at = current_time % (24 * 60)
                if any(self._can_air(m, at) for m in unseen):
                    available = unseen
                elif content_type == "films":
                    available = self._longest_off_air([m for m in available if self._can_air(m, at)]) or available

            now_min = current_time % (24 * 60)
            self._pick_now = now_min        # read by _pick_series_aware
            # The WATERSHED first, and with no way past it. Everything below —
            # the tag restriction, copy-ready, the genre steer — falls back to
            # the unfiltered list rather than leave a slot empty, and the
            # watershed used to share that fallback: when nothing in the source
            # was showable at this hour the generator placed something that
            # wasn't, logged it, and moved on. That is how an 18 came to be
            # scheduled at 06:10. An empty slot is the correct outcome here;
            # the caller fills it from elsewhere or the day's gap-fill covers
            # it, and either is a better station than a breach.
            showable = [
                m for m in available
                if self._watershed_violation(m.get("metadata", {}), now_min) is None
            ]
            if not showable:
                from rules_engine import log_violation
                log_violation(
                    "watershed_slot_left_empty",
                    f"{source} at {self._minutes_to_time(now_min)} on {day_name} — "
                    f"nothing in this source may air at this hour under the "
                    f"watershed rules ({len(available)} candidate(s) all barred); "
                    f"leaving the slot for something else rather than breaching it",
                )
                return None
            available = showable
            # Children's programmes stop at nine for a main programme as they do
            # for filler (Motormouth at 01:42), unless there is nothing else.
            from rules_engine import childrens_too_late
            grown_up = [m for m in available if not childrens_too_late(m.get("metadata", {}), now_min)]
            available = grown_up or available
            filtered = [
                m for m in available
                if self._passes_rules(m.get("metadata", {}), day_name, now_min, content_type)
            ]
            enforced = bool(filtered)
            if enforced:
                available = filtered
            elif content_type in self._EPISODIC_CONTENT_TYPES:
                # Nothing here satisfies this daypart's tag, so that restriction
                # is relaxed -- but an "only at this time" tag still stays in its
                # own daypart: relaxing breakfast must not put the local news on
                # at 07:00. Dropped too only if it would leave nothing at all.
                from rules_engine import exclusive_violation
                kept = [m for m in available
                        if exclusive_violation((m.get("metadata") or {}).get("tags"),
                                               day_name, now_min) is None]
                if kept:
                    available = kept

            # Copy-ready filter: drop non-H.264 candidates that would need a
            # slow re-encode. Falls back to the unfiltered list only if that
            # would otherwise leave nothing (so a slot is never left empty),
            # which for a mostly-H.264 source effectively never happens.
            if self.copy_ready_only and available:
                import codec_cache
                copy_ready = [m for m in available if codec_cache.is_copy_ready(m["path"])]
                if copy_ready:
                    available = copy_ready
                else:
                    logger.info("copy_ready_only: no H.264 candidate in %s for %s @ %s "
                                "— allowing a non-H.264 pick rather than an empty slot",
                                source, day_name, self._minutes_to_time(now_min))

            # Unplayable formats: drop anything this machine can't decode in
            # real time until the local transcode has been made (see
            # transcode_queue). Unlike copy_ready_only above there is NO
            # fallback to the unfiltered list, and that difference is the whole
            # point: a non-H.264 file merely costs a slow re-encode somewhere,
            # whereas a 10-bit file on this board drops ~83% of its frames on
            # air (measured 2026-11-11). Picking something else is better
            # television than picking that, so an empty result is left to the
            # caller's own no-media handling.
            #
            # Only when the operator has the facility switched on: a machine
            # fast enough to play these has nothing to filter and nothing to
            # convert. needs_transcode never probes here — it reads the cache
            # the queue warms, so generation stays fast and an unclassified
            # file is allowed rather than silently dropped.
            if available:
                try:
                    import transcode_queue
                    tq_cfg = transcode_queue.load_config()
                    if tq_cfg.get("enabled"):
                        playable = [m for m in available
                                    if not transcode_queue.needs_transcode(
                                        m["path"], probe=False, cfg=tq_cfg)]
                        if len(playable) != len(available):
                            logger.info(
                                "Transcode guard: held back %d unplayable file(s) in %s "
                                "for %s @ %s — awaiting local conversion",
                                len(available) - len(playable), source, day_name,
                                self._minutes_to_time(now_min))
                        available = playable
                except Exception:  # noqa: BLE001 — never let this empty a schedule
                    logger.debug("Transcode guard skipped", exc_info=True)

            # Genre mix: steer this slot toward a target genre picked by
            # weight, preferring candidates tagged with it — programmes and
            # films each have their own distribution. Skipped when no genre
            # split is configured for this content type, or nothing matches
            # (so a genre with no library content never empties the slot).
            genre_dist = (self.genre_distribution if content_type == "programs"
                         else self.film_genre_distribution if content_type == "films"
                         else None)
            if genre_dist and available:
                target = self._pick_target_genre(genre_dist)
                if target:
                    matching = [m for m in available if target in self._item_genres(m)]
                    if matching and random.random() < self._GENRE_BIAS_STRENGTH:
                        available = matching

            if content_type in self._EPISODIC_CONTENT_TYPES:
                media = self._pick_series_aware(available)
            else:
                media = random.choice(available) if available else None

            if media and not enforced:
                meta = media.get("metadata", {})
                reason = self._rule_violation(meta, day_name, now_min, content_type)
                if reason:
                    from rules_engine import log_violation
                    log_violation(
                        "watershed_or_restriction",
                        f"{media.get('filename')} at {self._minutes_to_time(now_min)} "
                        f"— {reason} — no rule-compliant alternative was available",
                    )

            if media:
                self.daily_used_content[day_name].add(media["path"])
                self._note_show_aired(day_name, media.get("path"))
            return media

        except Exception as e:
            logger.error(f"Error getting media for {source}: {e}")
            return None

    def _pick_series_aware(self, available: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Group candidates into series vs standalone; usually continue an
        in-progress series at its next unaired episode, otherwise pick
        freely (which may start a fresh series or replay a standalone item)."""
        if not available:
            return None

        from series_info import parse_episode_info, load_progress, mark_aired, progress_get

        # Group episodic candidates by a CASE-FOLDED series key so differently-
        # cased spellings of the same show (e.g. "Queer as Folk" vs "QUEER AS
        # FOLK" from two folders) merge into one series instead of each getting
        # its own rotation. `series_display` keeps a human-readable name per key.
        episodic: Dict[str, list] = {}
        series_display: Dict[str, str] = {}
        standalone: List[Dict[str, Any]] = []
        for m in available:
            if self._anchored_tags_lower:
                tags_l = [t.lower() for t in (m.get("metadata", {}).get("tags") or [])]
                if any(t in self._anchored_tags_lower for t in tags_l):
                    continue  # exclusive to its recurring tag-based slot — never picked here
            if self._held_for_slot(m.get("path"), getattr(self, "_pick_now", 0)):
                continue  # kept for its recurring directory slot — as above
            info = parse_episode_info(m.get("filename", ""), m.get("path"))
            if info and info["series"].strip().lower() in self._anchored_series_lower:
                continue  # exclusive to its recurring slot — never picked here
            if info:
                key = info["series"].strip().lower()
                if self._quota_reached(key):
                    continue  # had its episodes-per-week already — see _quota_reached
                if len(self._series_episode_index().get(key, ())) <= 1:
                    # One episode in the whole schedulable pool isn't a series,
                    # it's a one-off that merely happens to carry an episode
                    # code, and the no-repeat-within-a-week rule below would
                    # take it off air entirely after its first showing. French
                    # Fields has exactly one episode in an enabled source and
                    # its repeats are correct (2026-08-02).
                    standalone.append(m)
                    continue
                series_display.setdefault(key, info["series"])
                episodic.setdefault(key, []).append((info["season"], info["episode"], m))
            else:
                standalone.append(m)

        progress = load_progress()

        def next_episode(eps: list, series: str):
            eps.sort(key=lambda e: (e[0], e[1]))
            prog = progress_get(progress, series)
            start = (prog["season"], prog["episode"]) if prog else (0, 0)
            # Episodes this WEEK has already booked are off the table even
            # going forwards. Normal progression can't reach one — except
            # after a legitimate wrap earlier in the week, which resets the
            # bookmark to episode 1 and then walks straight back up into
            # episodes that have already gone out (Better Call Saul, 4
            # episodes: S1E4 S1E1 S1E2 S1E3 then S1E4 again).
            used = self.week_series_episodes.get(series, set())
            nxt = [e for e in eps if (e[0], e[1]) > start and (e[0], e[1]) not in used]
            if nxt:
                return nxt[0]
            # Nothing later in THIS BATCH — which is not the same as the series
            # being finished, and conflating the two was the 2026-08-02 ordering
            # fault. `eps` is only what survived the used-today / watershed /
            # daypart / codec / genre filters for this one slot, so a series
            # with plenty of episodes left can look exhausted and get looped
            # back to an old episode mid-week (hi-de-hi!: S1E6 S1E7 S2E1 S2E2
            # S2E3 then back to S1E2, with six seasons still unaired). Ask the
            # full index instead.
            if self._series_has_later_episode(series, start):
                return None
            # Genuinely out of episodes. A fully-aired series LOOPS BACK rather
            # than vanishing from rotation forever — without this, any series
            # binged to its finale (Paranormal Witness at S05E13, its last)
            # was never scheduled again and the mix collapsed onto the handful
            # of never-completing standalone items. But loop back to an episode
            # this WEEK hasn't already shown: Chernobyl has 5 episodes and drew
            # 10 slots, so it must repeat — spread across weeks, not inside one
            # (it aired S1E5 S1E1..S1E5 S1E1 S1E2 S1E3 in a single week).
            fresh = [e for e in eps if (e[0], e[1]) not in used]
            return fresh[0] if fresh else None

        # Prefer continuing a series that's already been started (has progress)
        # and has a next episode available in this batch.
        continuable = []
        for key, eps in episodic.items():
            if progress_get(progress, key) is not None:
                nxt = next_episode(eps, key)
                if nxt:
                    continuable.append((key, nxt))
        if continuable and random.random() < self._SERIES_CONTINUE_PROBABILITY:
            key, (season, episode, media) = random.choice(continuable)
            mark_aired(series_display.get(key, key), season, episode)
            self._note_week_airing(key, season, episode)
            return media

        # Otherwise pick freely: standalone items, first episodes of series not
        # yet started, or the next episode of an in-progress series we just
        # chose not to force this time — all offered as equal options.
        pool = list(standalone)
        for key, eps in episodic.items():
            nxt = next_episode(eps, key)
            if nxt:
                pool.append(nxt[2])
        if not pool:
            # Every candidate was anchored elsewhere, over its weekly cadence,
            # or an episode this week has already shown. Better an imperfect
            # pick than an empty slot — but still avoid the week's duplicates
            # if anything at all is left that isn't one.
            unseen = [m for m in available
                      if not self._already_aired_this_week(m)]
            pool = unseen or available

        media = random.choice(pool)
        info = parse_episode_info(media.get("filename", ""), media.get("path"))
        if info:
            mark_aired(info["series"], info["season"], info["episode"])
            self._note_week_airing(info["series"], info["season"], info["episode"])
        return media

    def _already_aired_this_week(self, media: Dict[str, Any]) -> bool:
        """True if this exact episode is already booked somewhere in the week
        being built. Non-episodic items are never "already aired" — a
        standalone film or a one-off can legitimately repeat."""
        from series_info import parse_episode_info
        from series_library import series_key
        info = parse_episode_info(media.get("filename", ""), media.get("path"))
        if not info:
            return False
        return (info["season"], info["episode"]) in self.week_series_episodes.get(
            series_key(info["series"]), set())

    def _get_program_title(self, media: Dict[str, Any], content_type: str) -> str:
        """Extract or generate program title."""
        if content_type == "idents":
            return "ETV Ident"
        elif content_type == "adverts":
            return "Advertisement"
        else:
            # Best display title: Library-edited metadata, series/episode
            # names, or the tidied release-tag filename — then tidy scraped
            # filename glyphs (⧸⧹ etc.) / trailing [videoid] for the EPG/cards.
            from title_utils import clean_title
            try:
                from playout.schedule_builder import display_title
                raw = display_title(getattr(self.media_scanner, "sources", {}),
                                    media.get("path", ""),
                                    media.get("filename", ""))
            except Exception:  # noqa: BLE001
                raw = media.get("filename", "Programme").rsplit(".", 1)[0]
            return clean_title(raw)

    def _minutes_to_time(self, minutes: int) -> str:
        """Convert minutes since midnight to HH:MM format."""
        h = minutes // 60
        m = minutes % 60
        return f"{h:02d}:{m:02d}"

    def validate_schedule(self, schedule: Dict[str, List[Dict]]) -> Tuple[bool, str]:
        """Validate generated schedule for conflicts and gaps."""
        for day, programs in schedule.items():
            start_h, end_h = self._hours_for(day)
            current_time = round(start_h * 60)
            end_min_of_day = round((end_h + 24) * 60 if end_h <= start_h else end_h * 60)

            for program in programs:
                start_min = self._time_to_minutes(program["time"])
                duration = program["duration"]
                end_min = start_min + duration

                # Check for gaps
                if start_min > current_time:
                    gap = start_min - current_time
                    logger.warning(f"{day}: {gap} min gap before {program['time']}")

                # Check overflow
                # (the closedown is meant to go on past closing time)
                if end_min > end_min_of_day and program.get("type") != "closedown":
                    return False, f"{day}: Program {program['title']} overflows past {self._minutes_to_time(end_min_of_day)}"

                current_time = end_min

            # Check if schedule ends before midnight
            if current_time < end_min_of_day:
                remaining = end_min_of_day - current_time
                logger.warning(f"{day}: {remaining} min of unused airtime at end")

        return True, "Schedule valid"

    def _time_to_minutes(self, time_str: str) -> int:
        """Convert HH:MM to minutes since midnight."""
        try:
            h, m = map(int, time_str.split(":"))
            return h * 60 + m
        except:
            return 0

    def estimate_required_media(self, schedule: Dict[str, List[Dict]]) -> Dict[str, int]:
        """Estimate how many media files needed per source."""
        counts = defaultdict(int)

        for day, programs in schedule.items():
            for program in programs:
                source = program.get("source", "")
                if source:
                    counts[source] += 1

        return dict(counts)

    def check_media_availability(self) -> Dict[str, int]:
        """Check available media per source."""
        availability = {}

        for source_name in ["films", "programs", "adverts", "idents"]:
            try:
                media_list = self._channel_items(self.media_scanner.scan_source(source_name))
                availability[source_name] = len(media_list)
            except Exception as e:
                logger.error(f"Error scanning {source_name}: {e}")
                availability[source_name] = 0

        return availability
