"""What the station knows about each SERIES, as opposed to each file.

Until this existed the only per-series state was `config/series_progress.json`
— a bare resume bookmark, `{"Allo Allo": {"season": 2, "episode": 3}}`. Every
other fact about a series (how many episodes there are, which seasons are on
disk, which episode numbers are missing) was recomputed inside
`schedule_generator._pick_series_aware` from whatever candidates that ONE slot
happened to be offered, and then thrown away.

That is not just wasteful, it is the cause of a real fault measured on
2026-08-02. The picker asks "is there a later episode than the one we're up
to?" of a per-slot candidate list that has already been filtered by
already-used-today, watershed, daypart tag, copy-ready codec and genre. When
the answer is no it assumes the series is finished and loops back to episode
one — which is correct behaviour for a genuinely finished series ("a fully
aired series returns to episode 1 rather than vanishing") but wrong when the
later episodes merely weren't in that batch. Result, across one live week:

    chernobyl   10 airings  S1E5 S1E1..S1E5 S1E1 S1E2 S1E3
    rurangi      6 airings  S2E3 S2E4 S2E5 S2E1 S2E2 S2E3
    hi-de-hi!    6 airings  S1E6 S1E7 S2E1 S2E2 S2E3 S1E2

A series-wide record answers the question properly, and the same record is
what the operator's per-series cadence hangs off: "one episode a week at a set
day and time, or three episodes a week".

Two kinds of thing live in one file (`config/series_library.json`), and the
distinction matters when writing it:

  * SCANNED FACTS — episode_count, seasons, missing, sources, first/last.
    Rebuilt wholesale by scan(); never hand-edited.
  * OPERATOR INTENT + HISTORY — `schedule` (the cadence), `last_aired`,
    `total_airings`. scan() must PRESERVE these, because a rescan happens
    whenever the library changes and must not silently unschedule a series.

They share a file rather than living in two because the UI wants them
together and because a series with intent but no files (renamed folder, NAS
offline mid-scan) still has to survive the scan that can't see it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_LIBRARY_PATH = Path("config/series_library.json")

# Sources whose content is episodic enough to be worth indexing. Everything
# else in media_sources.json is furniture (idents, bumpers, adverts) where a
# filename that happens to parse as "S01E02" would only add noise.
_SKIP_SOURCE_TYPES = {"advert", "ident", "bumper", "vo"}

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday",
            "saturday", "sunday"]


def series_key(name: str) -> str:
    """The case-folded key a series is stored and matched under.

    Case folding is not cosmetic: the same show reaches the scheduler as
    "Queer as Folk" from one folder and "QUEER AS FOLK" from another, and
    before this was folded each spelling got its own rotation and its own
    airtime. Matches series_info.progress_get's rule so the two stores agree.
    """
    return str(name or "").strip().lower()


def episode_of(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """{series, season, episode} for a scanned item, or None.

    Filename parsing first, because that is what the generator itself uses and
    the two must not disagree about which files belong to which series. A
    HAND-CORRECTED sidecar (metadata_store writes series/season/episode into
    every sidecar, and the Library tab can edit them) is used only as a
    fallback for files the parser cannot read at all — messy scene names the
    operator has already fixed by hand once and shouldn't have to fix again.
    """
    from series_info import parse_episode_info

    info = parse_episode_info(item.get("filename", ""), item.get("path"))
    if info:
        return info
    meta = item.get("metadata") or {}
    name, season, episode = meta.get("series"), meta.get("season"), meta.get("episode")
    if name and season is not None and episode is not None:
        try:
            return {"series": str(name), "season": int(season),
                    "episode": int(episode), "episode_title": ""}
        except (TypeError, ValueError):
            return None
    return None


def _missing_in(episodes: Iterable[int]) -> List[int]:
    """Gaps in a season's episode numbering — the numbers between the lowest
    and highest present that are absent. Deliberately NOT "everything up to
    the real episode count", which we have no way of knowing: a season that
    starts at E05 because E01-E04 were never downloaded reads as complete
    here, and that is the honest answer from the files alone."""
    eps = sorted(set(episodes))
    if len(eps) < 2:
        return []
    return [n for n in range(eps[0], eps[-1] + 1) if n not in eps]


def aggregate(items_by_source: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    """Scanned facts per series, keyed by series_key. Pure — no I/O, no
    merging with what's on disk — so the generator can call it over the source
    lists it has already loaded and get exactly the same view the stored
    record was built from."""
    out: Dict[str, Dict[str, Any]] = {}
    for source_name, items in items_by_source.items():
        for item in items or []:
            info = episode_of(item)
            if not info:
                continue
            key = series_key(info["series"])
            if not key:
                continue
            rec = out.setdefault(key, {
                "name": info["series"].strip(),
                "seasons": {},
                "sources": [],
                "source_counts": {},
                "file_count": 0,
            })
            rec["file_count"] += 1
            if source_name not in rec["sources"]:
                rec["sources"].append(source_name)
            # Per-source episode sets, because a series split across sources
            # changes what the scheduler can actually do with it. The
            # free-choice mix only ever draws from the "films" and "programs"
            # sources; French Fields has 18 episodes but 17 of them sit in
            # another source, so the one that IS reachable repeats every few
            # days - correct behaviour that looks identical to a stuck picker
            # unless you can see the split (2026-08-02).
            rec["source_counts"].setdefault(source_name, set()).add(
                (info["season"], info["episode"]))
            rec["seasons"].setdefault(str(info["season"]), set()).add(info["episode"])

    for rec in out.values():
        seasons = {}
        pairs: List[Tuple[int, int]] = []
        missing: List[str] = []
        for season_str, eps in sorted(rec["seasons"].items(), key=lambda kv: int(kv[0])):
            season = int(season_str)
            gaps = _missing_in(eps)
            seasons[season_str] = {"episodes": sorted(eps), "missing": gaps}
            missing += [f"S{season}E{n:02d}" for n in gaps]
            pairs += [(season, e) for e in eps]
        pairs.sort()
        rec["seasons"] = seasons
        rec["season_numbers"] = [int(s) for s in seasons]
        rec["episode_count"] = len(pairs)
        rec["missing"] = missing
        rec["first"] = list(pairs[0]) if pairs else None
        rec["last"] = list(pairs[-1]) if pairs else None
        rec["sources"].sort()
        rec["source_counts"] = {k: len(v) for k, v in sorted(rec["source_counts"].items())}
    return out


# --- persistence -----------------------------------------------------------

# The per-series fields that belong to a CHANNEL rather than to the box. The
# split this file's header describes — scanned facts versus operator intent and
# history — turns out to be exactly the split between what every channel shares
# and what each one owns.
_INTENT_KEYS = ("schedule", "last_aired", "total_airings")


def _intent_path() -> Optional[Path]:
    """Where THIS channel's series scheduling lives, or None for the default
    channel — whose intent stays in the shared library file, exactly where it
    has always been, so the original station's setup is untouched.

    The scanned facts are NOT split. One box, one library, one scan: a rescan is
    library maintenance and works across everything whatever is on air (see
    channels.sources_for), and giving each channel its own copy of the episode
    counts would mean a scan that only updated the channel that happened to be
    on air when it ran.

    The intent is split, and with NO inheritance — a second channel does not
    start out already scheduling the first one's series, which is what "series
    scheduling is still linked with Channel A" meant when it was reported
    2026-08-13."""
    try:
        import channels
        if channels.is_default():
            return None
        return Path(channels.own_config_path("series_schedule.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return None


def _blank_record(name: str) -> Dict[str, Any]:
    """A series this channel has intent for but the scan has not described.
    No scanned_at, which the UI reads as "not scanned yet" rather than "no
    episodes"."""
    return {"name": str(name).strip(), "seasons": {}, "sources": [],
            "file_count": 0, "episode_count": 0, "missing": [],
            "schedule": {}, "last_aired": None, "total_airings": 0}


def load_library() -> Dict[str, Any]:
    """The scanned facts, with THIS channel's scheduling intent laid over them.

    Every reader below (get, cadence, anchor_rules, weekly_quotas, the Series
    tab) goes through here, so channel-scoping the intent needed exactly this
    one merge and its matching split in save_library — no caller changed."""
    try:
        data = json.loads(_LIBRARY_PATH.read_text())
        if not (isinstance(data, dict) and isinstance(data.get("series"), dict)):
            data = {"updated_at": None, "series": {}}
    except Exception:  # noqa: BLE001
        data = {"updated_at": None, "series": {}}
    p = _intent_path()
    if p is None:
        return data                     # default channel: the file as written
    # A non-default channel: the shared file's intent belongs to the DEFAULT
    # channel and is not this one's to read. Cleared before this channel's own
    # is laid on, so an unset series reads as unset rather than as the original
    # station's cadence.
    for rec in data["series"].values():
        rec["schedule"] = {}
        rec["last_aired"] = None
        rec["total_airings"] = 0
    try:
        own = json.loads(p.read_text())
    except Exception:  # noqa: BLE001 — never written one yet: nothing set here
        return data
    for key, intent in (own.get("series") or {}).items():
        rec = data["series"].get(key)
        if rec is None:
            rec = _blank_record(intent.get("name") or key)
            data["series"][key] = rec
        for k in _INTENT_KEYS:
            if k in intent:
                rec[k] = intent[k]
    return data


def save_library(lib: Dict[str, Any]) -> bool:
    """The inverse of load_library's merge: facts to the shared file, this
    channel's intent to its own.

    A non-default channel writing here must not touch the intent in the shared
    file — that is the default channel's, and a rescan run while looking at
    channel 4 would otherwise wipe channel 3's cadences."""
    p = _intent_path()
    try:
        _LIBRARY_PATH.parent.mkdir(parents=True, exist_ok=True)
        if p is None:
            lib["updated_at"] = datetime.now().isoformat(timespec="seconds")
            _LIBRARY_PATH.write_text(json.dumps(lib, indent=2, sort_keys=True))
            return True
        try:
            shared = json.loads(_LIBRARY_PATH.read_text())
            if not (isinstance(shared, dict) and isinstance(shared.get("series"), dict)):
                shared = {"updated_at": None, "series": {}}
        except Exception:  # noqa: BLE001
            shared = {"updated_at": None, "series": {}}
        for key, rec in (lib.get("series") or {}).items():
            srec = shared["series"].setdefault(key, {})
            srec.update({k: v for k, v in rec.items() if k not in _INTENT_KEYS})
        shared["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _LIBRARY_PATH.write_text(json.dumps(shared, indent=2, sort_keys=True))
        own = {"updated_at": datetime.now().isoformat(timespec="seconds"),
               "series": {}}
        for key, rec in (lib.get("series") or {}).items():
            intent = {k: rec[k] for k in _INTENT_KEYS
                      if rec.get(k) not in (None, {}, 0)}
            if intent:
                intent["name"] = rec.get("name") or key
                own["series"][key] = intent
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(own, indent=2, sort_keys=True))
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save series library: %s", e)
        return False


def get(series: str) -> Optional[Dict[str, Any]]:
    return load_library()["series"].get(series_key(series))


def scan(media_scanner, force: bool = False) -> Dict[str, Any]:
    """Rebuild the scanned facts from the media library and save.

    Reads every enabled non-furniture source through
    get_items_with_metadata, so sidecars are consulted (and created for new
    files) exactly as schedule generation would. That means this touches the
    NAS and can take seconds — it is a deliberate, operator-triggered step and
    must never be called from playout or an asset build.
    """
    items_by_source: Dict[str, List[Dict[str, Any]]] = {}
    for name, cfg in (getattr(media_scanner, "sources", {}) or {}).items():
        if not cfg.get("enabled", True):
            continue
        from metadata_store import normalize_type
        if normalize_type(cfg.get("type")) in _SKIP_SOURCE_TYPES:
            continue
        try:
            items_by_source[name] = media_scanner.get_items_with_metadata(name, force=force)
        except Exception as e:  # noqa: BLE001
            # A stalled NAS mount must not wipe the record for the series that
            # live on it — skip the source and keep its stored facts below.
            logger.warning("Series scan: could not read source %s: %s", name, e)

    scanned = aggregate(items_by_source)
    lib = load_library()
    stored = lib["series"]
    now = datetime.now().isoformat(timespec="seconds")

    for key, rec in scanned.items():
        prev = stored.get(key, {})
        rec["schedule"] = prev.get("schedule") or {}
        rec["last_aired"] = prev.get("last_aired")
        rec["total_airings"] = int(prev.get("total_airings") or 0)
        rec["scanned_at"] = now
        stored[key] = rec

    # A series the scan couldn't see keeps its record but is marked, rather
    # than being deleted: the usual reason is a source that was disabled or a
    # mount that was down, and silently dropping the operator's cadence for it
    # would be the worst possible response to a temporary fault.
    for key, rec in stored.items():
        if key not in scanned:
            rec["file_count"] = 0
            rec["episode_count"] = 0
            rec["missing_from_library"] = True
        else:
            rec.pop("missing_from_library", None)

    lib["series"] = stored
    save_library(lib)
    return lib


# reachable_keys walks every allowed source's scan results, which measured 6-9s
# on this library — fine as an answer, far too slow to pay on a tab load. Cached
# per channel and per line-up: the key carries the channel's sources and folders,
# so changing what a channel programmes (which is the Library's one-click
# line-up panel, and the thing most likely to change the answer) invalidates it
# by itself rather than waiting out a timer.
_REACH_CACHE: Dict[str, Tuple[float, Optional[set]]] = {}
# ...and a ceiling anyway, so newly-scanned files show up without a restart.
_REACH_TTL = 900.0


def _reach_cache_key(number: Optional[int]) -> str:
    import channels
    n = channels.editing_number() if number is None else number
    srcs = channels.sources_for(n)
    folders = channels.folders_for(n)
    return json.dumps([n, sorted(srcs) if srcs else None,
                       {k: sorted(v) for k, v in sorted(folders.items())}],
                      sort_keys=True)


def reachable_keys_cached(media_scanner, number: Optional[int] = None) -> Optional[set]:
    """reachable_keys, memoised — see _REACH_CACHE. Use this from anything a
    browser waits on."""
    import time
    try:
        key = _reach_cache_key(number)
    except Exception:  # noqa: BLE001
        return reachable_keys(media_scanner, number)
    hit = _REACH_CACHE.get(key)
    if hit and (time.time() - hit[0]) < _REACH_TTL:
        return hit[1]
    val = reachable_keys(media_scanner, number)
    _REACH_CACHE[key] = (time.time(), val)
    return val


def forget_reachable() -> None:
    """Drop the memo — after a scan, which is the other thing that changes the
    answer."""
    _REACH_CACHE.clear()


def reachable_keys(media_scanner, number: Optional[int] = None) -> Optional[set]:
    """The series this channel could actually schedule — or None when it can
    reach everything, which is what a single-channel station always is.

    A channel that programmes two folders of one source has two series, not the
    box's eighty-seven, and a Series tab listing shows that had the operator
    setting cadences on shows that channel cannot air. Reported 2026-08-13.

    Derived through `aggregate` over the channel-filtered item lists — the same
    function `scan` uses — so "which files belong to which series" cannot drift
    between the tab and the scan. Deliberately scan_source (paths, from cache)
    rather than get_items_with_metadata: episode_of reads the FILENAME first,
    and the metadata join measured 17s against well under one on this library.
    """
    import channels
    from metadata_store import normalize_type
    srcs = getattr(media_scanner, "sources", {}) or {}
    if channels.sources_for(number) is None and not channels.folders_for(number):
        return None                     # unrestricted: the whole box
    items_by_source: Dict[str, List[Dict[str, Any]]] = {}
    for name, cfg in channels.filter_sources(srcs, number).items():
        if not cfg.get("enabled", True):
            continue
        if normalize_type(cfg.get("type")) in _SKIP_SOURCE_TYPES:
            continue
        try:
            items = media_scanner.scan_source(name) or []
        except Exception:  # noqa: BLE001 — a source that won't enumerate offers none
            logger.debug("Series reachability: could not read %s", name, exc_info=True)
            continue
        items_by_source[name] = channels.filter_items(items, srcs, number)
    return set(aggregate(items_by_source))


_holding = threading.local()


@contextlib.contextmanager
def airings_held():
    """Collect this thread's record_airing calls instead of writing them, for a
    build that may be thrown away. Yields the list; pass the kept one's entries
    to record_airing afterwards."""
    _holding.calls = calls = []
    try:
        yield calls
    finally:
        _holding.calls = None


def record_airing(series: str, season: int, episode: int) -> None:
    """Note that an episode has been booked to air. Called from
    series_info.mark_aired, i.e. at SCHEDULE-BUILD time — the only moment the
    station decides an episode will air. Playout does not report back, so
    "aired" here means "put in the schedule"; a slot that gets pre-empted by
    an overrun still counts. That is the honest limit of this number and it is
    why nothing depends on it being exact."""
    key = series_key(series)
    if not key:
        return
    if getattr(_holding, "calls", None) is not None:
        _holding.calls.append((series, season, episode))
        return
    lib = load_library()
    rec = lib["series"].setdefault(key, {
        "name": str(series).strip(), "seasons": {}, "sources": [],
        "file_count": 0, "episode_count": 0, "missing": [],
        "schedule": {}, "total_airings": 0,
        # No scanned_at: a record created here has never been scanned, which
        # the UI shows as "not scanned yet" rather than "no episodes".
    })
    rec["last_aired"] = {"season": int(season), "episode": int(episode),
                         "at": datetime.now().isoformat(timespec="seconds")}
    rec["total_airings"] = int(rec.get("total_airings") or 0) + 1
    save_library(lib)


# --- cadence ---------------------------------------------------------------

def cadence(series: str) -> Dict[str, Any]:
    """This series' scheduling intent: {} when it has none (schedule it
    freely, as every series did before this feature)."""
    rec = get(series)
    return (rec or {}).get("schedule") or {}


def set_cadence(series: str, schedule: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Set (or clear, with a falsy `schedule`) one series' cadence.

    Kept normalising here rather than in the API layer so the generator can
    trust the shape of what it reads: `episodes_per_week` a positive int or
    absent, `days` a subset of the weekday names, `time` "HH:MM".
    """
    lib = load_library()
    key = series_key(series)
    rec = lib["series"].get(key)
    if rec is None:
        rec = {"name": str(series).strip(), "seasons": {}, "sources": [],
               "file_count": 0, "episode_count": 0, "missing": [],
               "total_airings": 0}
        lib["series"][key] = rec

    clean: Dict[str, Any] = {}
    schedule = schedule or {}
    try:
        n = int(schedule.get("episodes_per_week") or 0)
        if n > 0:
            clean["episodes_per_week"] = n
    except (TypeError, ValueError):
        pass
    days = [d for d in (schedule.get("days") or []) if d in WEEKDAYS]
    t = str(schedule.get("time") or "").strip()
    if days and t:
        # A fixed day+time only means anything as a pair — a time with no day
        # never fires, and days with no time have nowhere to go. Half of one is
        # dropped rather than stored, so the generator never has to guess.
        try:
            h, m = (int(x) for x in t.split(":")[:2])
            if 0 <= h < 24 and 0 <= m < 60:
                clean["days"] = days
                clean["time"] = f"{h:02d}:{m:02d}"
        except (TypeError, ValueError):
            pass
    if schedule.get("source"):
        clean["source"] = str(schedule["source"])
    if schedule.get("duration_minutes"):
        try:
            clean["duration_minutes"] = int(schedule["duration_minutes"])
        except (TypeError, ValueError):
            pass

    rec["schedule"] = clean
    save_library(lib)
    return clean


def anchor_rules() -> List[Dict[str, Any]]:
    """Cadences that pin a series to a fixed day+time, expressed as
    recurring-slot rules.

    This is deliberately NOT a second scheduling mechanism. The station
    already places "a series at fixed days and a fixed time" through
    config/recurring_slots.json and schedule_generator._get_recurring_anchors,
    including the exclusivity that keeps an anchored series out of the random
    daypart mix. "One episode a week on Tuesday at 21:00" is precisely that
    rule, so the per-series record emits one and the existing machinery places
    it. Only the case with no fixed time — "three episodes a week, wherever
    they land" — needs anything new, and that is the weekly quota in
    _pick_series_aware.
    """
    rules = []
    for rec in load_library()["series"].values():
        sched = rec.get("schedule") or {}
        if not sched.get("days") or not sched.get("time"):
            continue
        rule = {"series": rec.get("name"), "days": list(sched["days"]),
                "time": sched["time"], "from_series_library": True}
        if sched.get("source"):
            rule["source"] = sched["source"]
        if sched.get("duration_minutes"):
            rule["duration_minutes"] = sched["duration_minutes"]
        rules.append(rule)
    return rules


def _main() -> int:
    """`venv/bin/python3 series_library.py` — rescan and print what's known.
    The web UI has a Scan button for the same thing; this is for the console,
    and for checking a scheduling fault without a browser."""
    import argparse
    from media_scanner import MediaScanner

    ap = argparse.ArgumentParser(description="Rescan the per-series library.")
    ap.add_argument("--force", action="store_true",
                    help="ignore the media scan cache (slower, hits the NAS)")
    args = ap.parse_args()

    lib = scan(MediaScanner("config/media_sources.json"), force=args.force)
    for key, rec in sorted(lib["series"].items()):
        seasons = ",".join(str(s) for s in rec.get("season_numbers") or [])
        gaps = rec.get("missing") or []
        sched = rec.get("schedule") or {}
        cad = ""
        if sched.get("days") and sched.get("time"):
            cad = "  [%s %s]" % ("/".join(d[:3] for d in sched["days"]), sched["time"])
        elif sched.get("episodes_per_week"):
            cad = "  [%dx/week]" % sched["episodes_per_week"]
        print(f"  {rec.get('name', key)[:34]:36} {rec.get('episode_count', 0):3} eps  "
              f"S{seasons or '-':10} {('gaps: ' + ', '.join(gaps[:6])) if gaps else ''}{cad}")
    print(f"\n  {len(lib['series'])} series")
    return 0


def weekly_quotas() -> Dict[str, int]:
    """{series_key: episodes_per_week} for series with a cadence but NO fixed
    time. A series pinned to days+time is excluded: its day list already IS
    its cadence, and it is placed by the anchor machinery, so counting it here
    too would cap it twice."""
    out = {}
    for key, rec in load_library()["series"].items():
        sched = rec.get("schedule") or {}
        if sched.get("days") and sched.get("time"):
            continue
        n = sched.get("episodes_per_week")
        if n:
            out[key] = int(n)
    return out


if __name__ == "__main__":
    raise SystemExit(_main())
