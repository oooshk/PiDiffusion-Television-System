"""Library enrichment — a background routine that fills in the gaps left
after a media scan: missing thumbnails, break points, tags and rating
classifications, so the Library doesn't sit there "unrated"/tag-less/blank-
thumbnailed until someone works through it by hand.

Two tiers, both switchable independently:
  * LOCAL (always available, no network): thumbnails (ffmpeg frame grab),
    ad-break detection (break_detection.py's black+silence scan), and a
    "series" tag for anything series_info.py could parse from the filename.
  * ONLINE (opt-in): television from TVmaze, which needs no key (see
    tv_lookup.py); films, and certificates, from OMDb, which needs one
    (https://www.omdbapi.com/apikey.aspx, free for personal use). Looks up a
    title's rating and genres when the
    local pass alone can't produce them. Off by default — this only ever
    queries by the cleaned title you already have, nothing is scraped or
    uploaded, same "ask first" posture as the old period-archive agent.

Break detection is the one genuinely expensive step (real minutes of ffmpeg
per file — see break_detection.py's own docstring), and it runs on the same
box that may be driving the live TV output (direct_playout) or the network
stream, both of which lost real CPU to exactly this kind of background
ffmpeg work before (see asset_pipeline.py's start_offset_seconds and
PlayoutController.stop() fixes). So this processes ONE item's break-scan at
a time, paced by `item_interval_seconds`, and skips a tick entirely if the
station reports it's mid-build. Thumbnails/tags/rating are cheap and aren't
paced the same way.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import tag_taxonomy
from metadata_store import normalize_type

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path("config/enrichment_config.json")
_STATUS_PATH = Path("config/enrichment_status.json")
_ACTION_LOG_PATH = Path("logs/enrichment_actions.jsonl")
_ACTION_LOG_MAX_BYTES = 1 * 1024 * 1024
_ACTION_LOG_KEEP_LINES = 1500

# count_gaps() walks every sidecar in the library (~1k+ files). The Enrichment
# tab polls /api/enrichment every 5s, so recomputing it per poll is needless
# disk churn on a Pi that's also driving live TV. Cache the result briefly.
_GAP_CACHE_TTL = 30.0
_gap_cache: Dict[str, Any] = {"ts": 0.0, "counts": None}
_gap_cache_lock = threading.Lock()
_gap_refreshing = False


def log_action(action: str, source: str, item: str, detail: str = "") -> None:
    """Append one enrichment action (thumbnail/breaks/tags/rating filled) so
    the Analytics section can show what the background routine has been doing."""
    entry = {"ts": time.time(), "action": action, "source": source, "item": item, "detail": detail}
    try:
        _ACTION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(_ACTION_LOG_PATH, "a") as f:
            f.write(json.dumps(entry) + "\n")
        if _ACTION_LOG_PATH.stat().st_size > _ACTION_LOG_MAX_BYTES:
            lines = _ACTION_LOG_PATH.read_text().strip().splitlines()
            _ACTION_LOG_PATH.write_text("\n".join(lines[-_ACTION_LOG_KEEP_LINES:]) + "\n")
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not write enrichment action log: %s", e)


def read_recent_actions(limit: int = 50) -> List[Dict[str, Any]]:
    """Most recent enrichment actions, newest first — for the Analytics UI."""
    if not _ACTION_LOG_PATH.exists():
        return []
    try:
        lines = _ACTION_LOG_PATH.read_text().strip().splitlines()[-limit:]
    except Exception:  # noqa: BLE001
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except Exception:  # noqa: BLE001
            continue
    out.reverse()
    return out


def _invalidate_gap_cache() -> None:
    # Mark the counts STALE (reset the timestamp) but keep the last values, so a
    # concurrent /api/enrichment poll can still return them instantly and
    # refresh in the background — never blocking the request on a full NAS walk
    # (which, hard-nulled on every enrichment write, made the panel time out
    # exactly while enrichment was running).
    with _gap_cache_lock:
        _gap_cache["ts"] = 0.0

# Only these source types get break-detection (idents/adverts/bumpers don't
# have "ad breaks" in the same sense — see metadata_store.normalize_type).
_BREAK_ELIGIBLE_TYPES = {"programme", "film"}

_OMDB_URL = "https://www.omdbapi.com/"

# When OMDb has told us to stop, and why. The free tier allows 1,000 lookups a
# day; once that's gone every further request is refused, so continuing to ask is
# pure noise. Held in memory only — a restart retrying once is harmless and
# self-correcting (it just gets told again).
_omdb_block = {"until": 0.0, "reason": None, "key": None}

# How long to wait before testing a used-up allowance again. Costs one request
# per attempt (a handful a day), against the ~10,000 a day the un-backed-off
# retry loop was making.
_OMDB_QUOTA_RETRY_SECONDS = 3 * 3600


# Bumped whenever this code starts asking OMDb for a field it didn't store
# before. `omdb_lookup_done` alone means "we asked once, don't pester a title
# OMDb hasn't got" — but it also froze every item asked under an older, thinner
# schema. When plots and genres were added, 23 items were marked done while
# carrying neither, and nothing would ever have looked at them again.
# 3: the rating map gained the British and pre-1968 American certificates it
# had been dropping ("U", "12A", "Approved", "Passed", "M", "GP"), so titles
# already asked under 2 are worth asking again — 29 items, of which 15 came back
# unrated purely because their certificate had nowhere to map to.
# 4: titles are now asked for with their year and their kind (film or series).
# Without those, "Batteries Not Included" (1987) came back as a programme about
# gadgets and Channel 4's "Countdown" as the 2019 horror film.
_OMDB_FIELDS_VERSION = 4


def _omdb_asked(meta: Dict[str, Any]) -> bool:
    """Whether this item has already been asked for everything we now want."""
    if not meta.get("omdb_lookup_done"):
        return False
    return int(meta.get("omdb_fields") or 1) >= _OMDB_FIELDS_VERSION


_EPISODE_CODE_RE = re.compile(
    r"\b(s\d{1,2}\s*e\d{1,3}|\d{1,2}x\d{1,3}|"
    r"(?:series|season|episode|ep|part|pt)\s*\d{1,3}|\d{2}-\d{2})\b", re.I)
_JUNK_TOKEN_RE = re.compile(
    r"\[[^\]]*\]|\([^)]*\)|\b(1080p|720p|480p|360p|hdtv|bluray|bdrip|hdrip|dvdrip|"
    r"webrip|web-dl|x264|x265|h264|h265|xvid|divx|aac|ac3|mp3|complete|remastered|"
    r"uncut|extended|proper|repack)\b", re.I)


# Film/programme facts only make sense for films and programmes. An advert, ident
# or bumper asked for by name can only come back with somebody else's answer.
def _omdb_applies(source_type: str) -> bool:
    return normalize_type(source_type) in _BREAK_ELIGIBLE_TYPES


# Work that produced nothing is left alone for a day. The queue is taken in a
# fixed order, ten at a time, so without this any ten items that can never be
# filled stop everything behind them: from 16 to 24 December 2026 three idents,
# a bumper and six adverts nothing could tag held up more than 1,200 others.
_SET_ASIDE_SECONDS = 24 * 3600
_set_aside: Dict[Tuple[str, str], float] = {}


# One answer serves every episode of a series, so ask once, not once per episode.
_series_memo: Dict[Tuple, Dict[str, Any]] = {}


def _is_set_aside(source_name: str, path: str) -> bool:
    until = _set_aside.get((source_name, path))
    if until is None:
        return False
    if time.time() >= until:
        _set_aside.pop((source_name, path), None)
        return False
    return True


_YEAR_RE = re.compile(r"(?<![0-9A-Za-z])(19[0-9]{2}|20[0-9]{2})(?![0-9A-Za-z])")
_RELEASE_WORDS_RE = re.compile(
    r"\b(yify|yts(?:\.\w+)?|unsubbed|unrated|director'?s'? cut|theatrical cut|"
    r"special edition|dual audio|e?subs?|brrip|webdl|web|hevc|dts|hdr|\d{1,2}bit|"
    r"\dch|2160p|4k|\d+th anniversary(?: edition)?|remastered)\b.*$"
    r"|\s+-\s+(?:horror|comedy|thriller|drama)\s*$", re.I)
_GENERIC_TITLES = {"programme", "program", "film", "movie", "episode", "video", "untitled"}
_LEADING_NUMBER_RE = re.compile(r"^(?:\d{1,3}\s*[-.]|0\d)\s+")
_BOND_RE = re.compile(r"^(?:007\s+)?james bond(?:\s+007)?\s*[-:]?\s+(?=\S)", re.I)


_NOT_A_SERIES = {"channel4", "programmes", "childrens", "cartoons", "films", "movies", "christmasday"}


def _named_in(filename: str, folders: List[str]) -> Optional[str]:
    """The folder a file repeats as a piece of its name after the first, which is
    then an episode's: "Silent Witness | The Littlest Hobo | Season 1"."""
    pieces = [_squash(p) for p in re.split(r"\s*[|\uff5c]\s*|\s+-\s+", Path(filename).stem)]
    return next((f for f in folders if _squash(f) in pieces[1:] and _squash(f) not in _NOT_A_SERIES
                 and _squash(f) not in pieces[0]), None)


def _omdb_question(meta: Dict[str, Any], item: Dict[str, Any],
                   source_type: str) -> Tuple[str, Optional[int], str]:
    """(title, year, kind) to ask OMDb for; kind is "movie" or "series"."""
    filename = item.get("filename", "") or ""
    folders = [p for p in reversed(Path(item.get("path") or "").parts[:-1]) if len(_squash(p)) >= 4]
    if (meta.get("title") or "").strip().lower() in _GENERIC_TITLES:
        # The scan could make nothing of the name; "Programme" is not a title.
        meta = {**meta, "title": None}
        filename = re.sub(r"^\[[^\]]*\]\s*", "", filename)
        item = {**item, "filename": filename}
    is_episode = bool(meta.get("series") or _EPISODE_CODE_RE.search(filename))
    kind = "movie" if normalize_type(source_type) == "film" and not is_episode else "series"
    title = _omdb_query_title(meta, item)
    if kind == "series":
        title = _named_in(filename, folders) or title
        # Filed under the series' own folder ("Family Fortunes/Family Fortunes-the
        # Evans vs the Brooks"): the folder is the name, the rest is this episode.
        for folder in folders:
            if _squash(title) != _squash(folder) and _squash(title).startswith(_squash(folder)):
                title = folder
                break
        # A year in an episode's name is when it went out, not when the series began.
        dated = re.search(r"\s+[-–(]?\s*(?:19|20)\d{2}\b", title)
        if dated and dated.start() > 2:
            title = title[:dated.start()]
        title = re.sub(r"\s+(?:-\s*)?(?:s|se|series )\d{1,2}\s*$", "", title, flags=re.I)
        # When it went out, if the name or a folder says: it tells ITV's "Blind
        # Date" (1985) from the American one (1999).
        aired = next((y for y in map(_any_year, [filename, *folders]) if y), None)
        return title.strip(" -–—:：|｜•,("), aired, kind
    if not _title_year(filename):
        # "Lara Croft Tomb Raider (2003)/Lara.avi": the folder has the real name.
        named = next((f for f in folders[:1] if _title_year(f)), None)
        if named:
            filename = named
            title = _omdb_query_title({}, {"filename": named[:named.rfind(str(_title_year(named)))]})
    year = _title_year(filename)
    if year:
        cut = title.rfind(str(year))
        if cut > 0:
            title = title[:cut]
    title = _BOND_RE.sub("", _LEADING_NUMBER_RE.sub("", title.strip(" -–—:,([.")))
    title = _RELEASE_WORDS_RE.sub("", title)
    return title.strip(" -–—:,(["), year, kind


def _any_year(name: str) -> Optional[int]:
    m = _YEAR_RE.search(name)
    return int(m.group(1)) if m else None


def _title_year(name: str) -> Optional[int]:
    """The release year in a film's name: the last one that does not open it."""
    this_year = datetime.now().year
    years = [int(m.group(1)) for m in _YEAR_RE.finditer(name)
             if m.start() > 0 and int(m.group(1)) <= this_year + 1]
    return years[-1] if years else None


def _omdb_query_title(meta: Dict[str, Any], item: Dict[str, Any]) -> str:
    """The string to actually ask OMDb about.

    What was being sent was the cleaned FILENAME — "French Fields 2x06 Double
    or Quit", "Will & Grace S03E18 Mad Dogs and Ave", "Catchphrase Series 1".
    OMDb indexes series and films, not episode filenames, so essentially every
    episode in the library came back not-found and stayed unclassified: 1,465
    of 1,878 items had no genre at all.

    Cut at the episode code and drop release junk, leaving the series (or film)
    name. Genre, rating and premise belong to the series anyway — each episode
    inherits them, which is exactly what we want for continuity."""
    raw = (meta.get("series") or meta.get("title") or item.get("filename", "") or "")
    raw = Path(raw).stem if raw.endswith((".mp4", ".mkv", ".avi", ".ts")) else raw
    # Everything from the episode code onwards is per-episode detail.
    m = _EPISODE_CODE_RE.search(raw)
    if m:
        raw = raw[:m.start()]
    raw = _JUNK_TOKEN_RE.sub(" ", raw)
    raw = re.sub(r"[._]+", " ", raw)
    raw = re.sub(r"\s{2,}", " ", raw)
    return raw.strip(" -–—:,")


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _plausible_match(query: str, returned_title: str) -> bool:
    """Whether OMDb's answer is actually about the thing we asked for.

    OMDb's ?t= is a fuzzy search and will confidently return SOMETHING for a
    mangled query — asked about "Do It：" it offered a horror/mystery/thriller,
    which would then have been written to the sidecar as fact and fed to the
    watershed and the continuity announcer. A wrong genre is worse than none,
    so require the two names to actually correspond."""
    q, r = _squash(query), _squash(returned_title)
    if not q or not r:
        return False
    if q == r:
        return True
    # One containing the other covers "Catchphrase" vs "Catchphrase (1986)" and
    # "The Golden Girls" vs "Golden Girls", without letting a three-letter query
    # match half the catalogue.
    shorter = min(q, r, key=len)
    return len(shorter) >= 5 and (q in r or r in q)


def _omdb_blocked(api_key: str) -> Optional[str]:
    """The reason OMDb lookups are currently suspended, or None to go ahead.
    A block is tied to the key that earned it, so pasting a new key in the UI
    clears it immediately rather than waiting the block out."""
    if _omdb_block["reason"] and _omdb_block["key"] == api_key:
        if time.time() < _omdb_block["until"]:
            return _omdb_block["reason"]
        _omdb_block.update({"until": 0.0, "reason": None, "key": None})
        _save_status({"online_lookup_note": None})      # allowance reset; stop showing it
    return None


def _omdb_block_for(api_key: str, outcome: str) -> str:
    """Suspend OMDb lookups after a refusal, and return the message to log/show.

    A used-up daily allowance is retried on a fixed interval rather than at a
    guessed reset boundary. Pinning it to "next midnight UTC" was wrong: OMDb was
    still refusing at 00:44 UTC on 2026-07-30, i.e. after that boundary had
    passed, so the allowance clearly doesn't reset on the UTC calendar day this
    code can see. Retrying periodically costs one request per attempt and needs
    no assumption about when OMDb's day rolls over — if it's still exhausted the
    block simply re-arms.

    A rejected key is not retried at all — nothing will change until the operator
    pastes a different one, which lifts the block on its own."""
    now = time.time()
    if outcome == "quota":
        reason = ("OMDb daily request limit reached — the free tier allows 1,000 lookups a day. "
                  "Online lookups paused; retrying periodically until it resets.")
        until = now + _OMDB_QUOTA_RETRY_SECONDS
    else:
        reason = ("OMDb rejected the API key — check it in Enrichment settings. "
                  "Online lookups paused until the key is changed.")
        until = now + 365 * 24 * 3600
    _omdb_block.update({"until": until, "reason": reason, "key": api_key})
    logger.warning("%s", reason)
    _save_status({"online_lookup_note": reason})
    return reason

# Enough for a genre and a sentence or two of premise — the continuity prompt
# only needs the model to know what KIND of programme it is talking about.
_MAX_PLOT_CHARS = 400

# Rough OMDb (MPAA-ish) -> UK BBFC-style rating already used by this app's
# rating dropdown (metadata_store.py). Best-effort only — flagged as such
# wherever it's surfaced, never presented as an authoritative classification.
_OMDB_RATING_MAP = {
    "G": "U", "TV-G": "U", "TV-Y": "U",
    "PG": "PG", "TV-PG": "PG", "TV-Y7": "PG",
    "PG-13": "12", "TV-14": "12",
    "R": "15", "TV-MA": "18", "NC-17": "18",
    # British certificates, which OMDb returns verbatim for a lot of UK films —
    # they were falling through the map unmapped and leaving the rating unset.
    "U": "U", "UC": "U", "12A": "12", "12": "12", "15": "15", "18": "18",
    "PG-12": "12",
    # Pre-1968 American certificates, which is most of what a retro schedule
    # actually plays. "Approved"/"Passed" meant the film cleared the Production
    # Code for general exhibition; "M"/"GP" were the short-lived middle grades
    # that became PG.
    "APPROVED": "U", "PASSED": "U", "M": "PG", "GP": "PG", "X": "18",
    # Deliberately absent: UNRATED, NOT RATED, N/A. Those are genuinely "no
    # certificate", not a certificate to map — inventing one would put a film
    # on the wrong side of the watershed. They leave the rating unset, and the
    # asked-marker above stops them being retried for ever.
}

_DEFAULTS = {
    "enabled": False,
    "online_lookup_enabled": False,
    "omdb_api_key": "",
    # Which gaps to fill — lets a user opt out of any one category without
    # disabling the whole routine.
    "fill_thumbnails": True,
    "fill_breaks": True,
    "fill_tags": True,
    "fill_rating": True,
    # A one-line synopsis, used to ground the continuity announcer's script so
    # it stops inventing what a programme is about (see metadata_store's
    # "plot"). Comes free with the OMDb lookup that already fetches the rating
    # and genres, so it costs nothing extra against the daily allowance.
    "fill_plot": True,
    "fill_subtitles": True,
    # OpenSubtitles (the service VLC's own "Download subtitles" menu uses) —
    # a same-folder .srt is always tried first for free; this only gates the
    # NETWORK fetch when nothing local exists. Shared with the 888/Control
    # Desk subtitle toggle's on-demand fetch (subtitle_fetch.py) — one key,
    # one place to configure, for both the background pass and a live ask.
    "fetch_subtitles_online": False,
    "opensubtitles_api_key": "",
    # Seconds between successive break-detection scans (the expensive step) —
    # default is deliberately conservative given real CPU contention with
    # live playback observed on this hardware.
    "item_interval_seconds": 900,
    # Keep the whole-file break-detection ffmpeg off the live playout's back:
    # cap its decoder threads and run it at the gentlest OS priority so it only
    # uses idle CPU. On a dedicated (non-playout) box you can raise threads to 0
    # (all cores) and drop nice to 0 for a much faster catch-up scan.
    "break_scan_threads": 1,
    "break_scan_nice": 19,
    # TURBO: while the playout engine is showing a low-power STANDBY step
    # (black/static "illusion of TV off" — direct_playout calls set_turbo), the
    # display needs almost no CPU, so break scans stop throttling — every core,
    # top OS priority, and the item_interval pacing below is bypassed so the
    # catch-up runs continuously. Reverts the instant real programming resumes.
    "turbo_break_scan_threads": 0,   # 0 = every core
    "turbo_break_scan_nice": 0,
    "turbo_tick_seconds": 5,         # loop pacing while turbo (vs check_interval)
    "last_break_scan_at": 0.0,
    # LEADER scans per tick (a technical VT clock / line-up card at the head of
    # a file — break_detection.detect_leader). Head-only decode, ~7 seconds a
    # file measured over the share, so this is nothing like the whole-file break
    # scan and does not need the 15-minute spacing. It is still ffmpeg on the
    # box driving the picture, though, so it is capped rather than unlimited:
    # at 2 a tick and a 60s tick that is ~15 seconds of niced single-threaded
    # decode a minute, and the library works itself through in a few days.
    # Gated by the facility switch (break_detection.load_leader_config) — with
    # that off, which is the default, no leader scan runs at all.
    "leader_scans_per_tick": 2,
    # Cap on the CHEAP work (thumbnail/tags/rating) per tick — a library with
    # hundreds of gaps would otherwise try to do them all in one tick (each
    # ffmpeg thumbnail grab + NAS read adds up), turning "every 60s" into
    # "one tick that takes 20+ minutes". Spread across many ticks instead.
    "max_cheap_items_per_tick": 10,
    # Set by the UI's per-source-type toggles if the user wants to exclude
    # e.g. adverts/idents from thumbnail/tag work too — empty = all types.
    "excluded_sources": [],
}

_STATUS_DEFAULTS = {
    "running": False,
    "current": None,          # {"source", "path", "step"} while actively processing
    "last_pass_started_at": None,
    "last_pass_finished_at": None,
    "processed_this_pass": 0,
    "remaining_estimate": None,
    "last_error": None,
    # Why online (OMDb) lookups are currently paused, if they are — a used-up
    # daily allowance or a rejected key. None when there's nothing to say.
    "online_lookup_note": None,
}

_lock = threading.Lock()

# TURBO: set by the playout engine (direct_playout._play_standby) while a
# low-power STANDBY step is on screen — the "illusion of TV off" that turns
# idle overnight time into housekeeping. When on, break scans use every core at
# top priority and ignore the item_interval pacing; cleared the moment real
# programming resumes so live playout reclaims the CPU.
_turbo = threading.Event()


def set_turbo(on: bool) -> None:
    """Toggle full-throttle enrichment. Idempotent; logs only on a real edge."""
    if on and not _turbo.is_set():
        _turbo.set()
        logger.info("Enrichment TURBO on — standby on screen; break scans now use all cores")
    elif not on and _turbo.is_set():
        _turbo.clear()
        logger.info("Enrichment TURBO off — throttled (idle-CPU) scanning resumed")


def turbo_active() -> bool:
    return _turbo.is_set()


# Lets save_config() wake the background loop immediately when the operator
# flips `enabled` back on, instead of leaving it asleep for up to a minute
# (start_enrichment_loop waits on this instead of a blind time.sleep).
_wake_event = threading.Event()


def load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        data = json.loads(_CONFIG_PATH.read_text())
        for k in _DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return cfg


def save_config(patch: dict) -> dict:
    was_enabled = load_config().get("enabled", True)
    was_key = (load_config().get("omdb_api_key") or "").strip()
    cfg = load_config()
    for k, v in patch.items():
        if k in _DEFAULTS:
            cfg[k] = v
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    # which categories count as "a gap" depends on the fill_* toggles, so a
    # config change can change the gap counts without any item changing.
    if any(k in patch for k in ("fill_thumbnails", "fill_breaks", "fill_tags", "fill_rating")):
        _invalidate_gap_cache()
    # Flipped OFF->ON: wake the loop right away rather than leaving it asleep
    # for up to check_interval_seconds (60s) — the OFF direction is already
    # immediate via detect_breaks' cancel_when, this matches it for ON.
    if cfg.get("enabled") and not was_enabled:
        _wake_event.set()
    # A new key is a new question: _omdb_blocked_reason only holds a block
    # against the key it was raised for, so pasting a different one already
    # lifts it — but the warning is in the status file and would otherwise
    # stay on screen accusing a key that is no longer there.
    if (cfg.get("omdb_api_key") or "").strip() != was_key:
        _omdb_block.update({"until": 0.0, "reason": None, "key": None})
        if load_status().get("online_lookup_note"):
            _save_status({"online_lookup_note": None})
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
        logger.warning("Could not save enrichment status: %s", e)
    return st


def leaders_enabled() -> bool:
    """Whether leader detection may run at all — the facility switch, which is
    OFF by default. Read through break_detection so there is exactly one
    answer for the scanner, the review UI and playout."""
    try:
        import break_detection
        return break_detection.leader_trimming_enabled()
    except Exception:  # noqa: BLE001
        return False


def _needs(meta: Dict[str, Any], source_type: str, cfg: dict,
           leaders: Optional[bool] = None) -> Dict[str, bool]:
    # Passed in by the callers that loop over the whole library — otherwise
    # counting the gaps would re-read the leader config once per item.
    leaders = leaders_enabled() if leaders is None else bool(leaders)
    return {
        "thumbnail": cfg.get("fill_thumbnails", True) and not meta.get("thumbnail"),
        # Gate on break_scan_done (set once a scan has been ATTEMPTED), not on
        # break_points being truthy: a scan that times out/fails, OR one that
        # succeeds but finds zero high-confidence breaks (break_points == []),
        # would otherwise look "not done" and get re-scanned every tick forever
        # — a single slow film (e.g. one that times out at 1800s) then loops
        # indefinitely, never letting other work through. break_points kept in
        # the check for backward-compat with items scanned before this flag.
        "breaks": (cfg.get("fill_breaks", True) and source_type in _BREAK_ELIGIBLE_TYPES
                  and not meta.get("break_points") and not meta.get("break_scan_done")),
        "tags": cfg.get("fill_tags", True) and not meta.get("tags"),
        # Rating/plot/genres below gate on having ASKED OMDb, not on having got
        # an answer — the same reasoning as break_scan_done above, and for the
        # same reason: without it, an item OMDb has nothing for stays a
        # candidate for ever. Since candidates are taken in a fixed order, the
        # first ten unanswerable items are re-picked every tick and everything
        # behind them is never reached. Live 2026-08-08: enrichment reported
        # "processed 10 item(s)" every minute for FOUR DAYS while logging no
        # action at all, 2010 items untouched, ratings at 0.6%. The four at the
        # head of the queue were a film OMDb has no entry for and three whose
        # certificate it returns as "N/A"/"Approved"/"Unrated".
        # OMDb is the only source for these three, so asked-and-empty is as
        # finished as this can get. `omdb_fields` versioning still re-opens them
        # when there is a new reason to ask (see _omdb_asked).
        "rating": (cfg.get("fill_rating", True) and _omdb_applies(source_type)
                  and not meta.get("rating") and not _omdb_asked(meta)),
        # A synopsis for continuity to work from. Its own gap rather than a
        # rider on "tags": most of the library was tagged before plots were
        # stored at all, so keying off tags would leave every existing item
        # ungrounded forever.
        "plot": (cfg.get("fill_plot", True) and _omdb_applies(source_type)
                 and not meta.get("plot") and not _omdb_asked(meta)),
        # Has this item actually been CLASSIFIED, as opposed to merely having
        # some tag on it? "tags" above is satisfied by anything at all — a
        # series name, "itv_archive" — so one junk local tag permanently
        # blocked the authoritative OMDb genre from ever being fetched. French
        # Fields sat on ["film", "french fields"] while OMDb had "Comedy" to
        # give, and the answer was thrown away on arrival.
        "genres": (cfg.get("fill_tags", True) and _omdb_applies(source_type)
                  and not tag_taxonomy.has_genre(meta.get("tags"))
                  # Local classification only runs when an item has NO tags at
                  # all, so an item with tags but no genre can only be helped by
                  # OMDb — once asked, this gap cannot close and must not block.
                  and not _omdb_asked(meta)),
        "subtitles": (cfg.get("fill_subtitles", True) and source_type in _BREAK_ELIGIBLE_TYPES
                     and not meta.get("subtitle_fetch_done")),
        # Is there a technical leader (VT clock / bars / line-up card) at the
        # head of this file? Gated on leader_scan_done, not on a leader having
        # been FOUND — same reasoning as break_scan_done above: most files have
        # no leader, and "found nothing" has to be recorded or every one of
        # them is re-scanned on every tick for ever. Only programmes/films:
        # an ident or an advert is far too short to have a clock on the front.
        #
        # NOTE the normalize_type(), which the two gaps above do NOT do. The
        # source types in media_sources.json are the scanner's own spellings —
        # "program", "films" — and _BREAK_ELIGIBLE_TYPES holds the blueprint's
        # ("programme", "film"), so a raw comparison silently excludes every
        # source typed "program". Measured 2026-11-14: break_scan_done appears
        # on 406 of the `films` sidecars and on 1 of 49 under `programs` and 0
        # of 92 under `PiNAS Programmes` — the background pass has never
        # break-scanned or subtitle-fetched a programme source. That is a
        # pre-existing fault in the two gaps above and is deliberately NOT
        # fixed here (it would open ~140 files to expensive new work on a live
        # station in the middle of an unrelated change); it is fixed here for
        # leaders only, because off-air recordings of PROGRAMMES are exactly
        # the files that carry VT clocks and the feature would otherwise never
        # look at one.
        "leader": (leaders and normalize_type(source_type) in _BREAK_ELIGIBLE_TYPES
                  and not meta.get("leader_scan_done")),
    }


def _station_busy() -> bool:
    """True if the local station reports it's mid-build — building the HLS
    network stream or the direct player starting cold both already compete
    for CPU with this module's own ffmpeg calls (confirmed live: a stream
    build and a normalize fighting over the same cores). Best-effort: any
    failure to reach the local API is treated as "not busy" rather than
    blocking enrichment forever if the app is between requests."""
    try:
        if os.getloadavg()[0] > 5:      # four cores already spoken for
            return True
        with urllib.request.urlopen(f"http://localhost:{os.environ.get('STATION_PORT') or 80}/api/system-status", timeout=3) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        return bool(data.get("building")) or bool((data.get("network_stream") or {}).get("building"))
    except Exception:  # noqa: BLE001
        return False


def _local_series_tag(item: Dict[str, Any]) -> Optional[str]:
    """The one "free" tag local enrichment can add with real confidence —
    the item is already part of a named series (series_info.py already
    parses this for broadcast ordering; this just also puts it in tags so
    it's visible/filterable in the Library like any other tag)."""
    import series_info
    info = series_info.parse_episode_info(item.get("filename", ""), item.get("path"))
    return info.get("series") if info else None


def _omdb_get(api_key: str, **params: Any) -> Tuple[str, Dict[str, Any]]:
    """One request. ("ok", data) once OMDb has answered, found or not; otherwise
    "quota", "badkey" or "error", none of which count as having asked.

    OMDb signals both quota and auth failures as HTTP 401 with the real reason in
    the BODY, which urllib hides inside HTTPError — so a used-up allowance looked
    exactly like a bad key ("HTTP Error 401: Unauthorized" in the log, ~10 times
    a minute, for titles it had already asked about)."""
    query = urllib.parse.urlencode({"apikey": api_key, **{k: v for k, v in params.items() if v}})
    what = params.get("t") or params.get("s") or params.get("i")
    try:
        with urllib.request.urlopen(f"{_OMDB_URL}?{query}", timeout=8) as r:
            return "ok", json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            body = ""
        try:
            err = (json.loads(body) or {}).get("Error", "")
        except Exception:  # noqa: BLE001
            err = body[:120]
        if "limit" in err.lower():
            return "quota", {}
        if "key" in err.lower():
            return "badkey", {}
        logger.warning("OMDb lookup failed for %r: HTTP %s %s", what, e.code, err)
    except Exception as e:  # noqa: BLE001
        # The exception text can carry the address, and the address the key.
        logger.warning("OMDb lookup failed for %r: %s", what, type(e).__name__)
    return "error", {}


def _omdb_ask(api_key: str, **params: Any) -> Tuple[str, Dict[str, Any]]:
    """_omdb_get, remembering what was said about a series until the restart."""
    if params.get("type") != "series":
        return _omdb_get(api_key, **params)
    key = tuple(sorted((k, str(v).lower()) for k, v in params.items()))
    if key in _series_memo:
        return "ok", _series_memo[key]
    outcome, data = _omdb_get(api_key, **params)
    if outcome == "ok":
        _series_memo[key] = data
    return outcome, data


def _ran_in(data: Dict[str, Any], year: int) -> bool:
    """Whether a series was running in `year` ("1985–2003", "1985–", "1985"), a
    year either way at the start and two at the end, for repeats."""
    years = [int(y) for y in re.findall(r"\d{4}", str(data.get("Year") or ""))]
    if not years:
        return False
    open_ended = bool(re.search(r"\d{4}\s*[–-]\s*$", str(data["Year"])))
    return years[0] - 1 <= year and (open_ended or year <= years[-1] + 2)


def _omdb_year(data: Dict[str, Any]) -> Optional[int]:
    m = re.match(r"\d{4}", str(data.get("Year") or ""))
    return int(m.group(0)) if m else None


def _restore_punctuation(title: str) -> str:
    """"Porkys" -> "Porky's", "ConAir" -> "Con Air", "Fast And Furious" ->
    "Fast & Furious": a guess to ask with. What comes back is still checked."""
    title = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", title)
    # Not the words that simply end that way: "Furious", "Princess", "Christmas", "This".
    title = re.sub(r"\b(\w+[^\Wsuia])s\b", r"\1's", title, count=1)
    return re.sub(r"\s+and\s+", " & ", title, flags=re.I)


def _title_key(title: str) -> str:
    """A title without what filenames lose or change: case, punctuation, a
    leading article, "&" for "and"."""
    title = re.sub(r"&", " and ", title or "")
    return _squash(re.sub(r"^(?:the|a|an)\s+", "", title.strip(), flags=re.I))


def _title_fit(ours: str, theirs: str) -> int:
    """2 the same title, 1 near enough to need more proof ("Contac", "The Hobbit"
    for "The Hobbit: An Unexpected Journey"), 0 something else."""
    a, b = _title_key(ours), _title_key(theirs)
    if not a or not b:
        return 0
    if a == b:
        return 2
    if min(len(a), len(b)) >= 5 and (a.startswith(b) or b.startswith(a)):
        return 1
    return 1 if difflib.SequenceMatcher(None, a, b).ratio() >= 0.88 else 0


def _omdb_is_ours(data: Dict[str, Any], title: str, year: Optional[int], kind: Optional[str],
                  minutes: Optional[float]) -> bool:
    """Whether a full OMDb entry is the thing on the shelf, not a namesake.

    A series must have the same title, and have been running in the year the file
    gives, if it gives one. A film must also have the running time of
    the file: several films a year share a title ("Hercules", "Birdman", "Rise"
    and "Begin Again" each had an obscure double in the same year), and the extra
    ones are shorts, or have no running time at all. An inexact title needs the
    year as well, and a closer running time."""
    fit = _title_fit(title, data.get("Title") or "")
    if data.get("Response") != "True" or not fit:
        return False
    if kind and (data.get("Type") or kind) != kind:
        return False
    if kind != "movie":
        return fit == 2 and (not year or _ran_in(data, year))
    if year:
        # A year either way: release dates differ between countries.
        found = _omdb_year(data)
        if found is None or abs(found - year) > 1:
            return False
    elif fit < 2:
        return False
    listed = re.match(r"\d+", str(data.get("Runtime") or ""))
    if not listed or not minutes:
        return False
    ratio = minutes / max(1, int(listed.group(0)))
    if fit == 2 and year:
        return 0.90 <= ratio <= 1.35      # PAL speed-up at one end, extended cuts at the other
    return 0.93 <= ratio <= 1.12


def _omdb_facts(data: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    rated = (data.get("Rated") or "").strip()
    if rated and rated != "N/A":
        mapped = _OMDB_RATING_MAP.get(rated.upper())
        if mapped:
            out["rating"] = mapped
    years = [int(y) for y in re.findall(r"\d{4}", str(data.get("Year") or ""))]
    if years:
        out["years"] = [years[0], years[-1]]        # for a channel's theme (channel_theme.py)
    genres = (data.get("Genre") or "").strip()
    if genres and genres != "N/A":
        out["tags"] = [g.strip().lower() for g in genres.split(",") if g.strip()]
    # The synopsis, for continuity. We are already paying for this request and
    # OMDb returns Plot in the same response, so grounding the announcer costs
    # nothing extra against the quota. Trimmed: only the first sentence or two
    # ever reaches a prompt, and a full plot dump would crowd out the
    # instructions in a 1.5b model's context.
    plot = (data.get("Plot") or "").strip()
    if plot and plot != "N/A":
        out["plot"] = plot[:_MAX_PLOT_CHARS]
    return out


def _omdb_lookup(title: str, api_key: str, year: Optional[int] = None,
                 kind: Optional[str] = None,
                 minutes: Optional[float] = None) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Query OMDb by title. Returns (outcome, result):

      ("ok", {...})   a match, with any of {"rating", "tags", "plot"} we could map
      ("ok", None)    OMDb has answered, and has nothing we can be sure of
      ("quota", None)   the daily request allowance is used up
      ("badkey", None)  the key was rejected
      ("error", None)   transport/parse failure — say nothing either way

    The distinction matters: "ok" means the question has been ANSWERED and
    shouldn't be asked again, while the other three mean we never got to ask, so
    the item must stay eligible for a retry later.

    The exact title goes first. If that is not it, a search follows, because a
    filename loses the punctuation OMDb wants ("A Bugs Life", "Shes All That").
    A title found nowhere costs up to twelve requests, one found first time, one."""
    if not api_key or not title:
        return "error", None
    # OMDb's `y` is the year a series BEGAN, which is not what a file can say.
    asked_year = year if kind != "series" else None
    outcome, data = _omdb_ask(api_key, t=title, y=asked_year, type=kind)
    if outcome != "ok":
        return outcome, None
    if _omdb_is_ours(data, title, year, kind, minutes):
        if kind != "series" or year:
            return "ok", (_omdb_facts(data) or None)
        # Nothing on the file dates it, so the title has to be the only one.
        outcome, others = _omdb_ask(api_key, s=title, type=kind)
        if outcome != "ok":
            return outcome, None
        same = {r.get("imdbID") for r in (others.get("Search") or [])
                if _title_fit(title, r.get("Title") or "") == 2}
        return "ok", ((_omdb_facts(data) or None) if len(same) <= 1 else None)
    # Asked with a year, OMDb can leave out the film itself and offer only the
    # featurettes about it (Goldfinger, Paddington), so ask again without one:
    # _omdb_is_ours checks the year either way. Then with the punctuation that
    # filenames lose put back.
    if kind != "series":
        restored = _restore_punctuation(title)
        again = ([title] if year else []) + ([restored] if restored != title else [])
        for wanted in again:
            outcome, data = _omdb_ask(api_key, t=wanted, type=kind)
            if outcome != "ok":
                return outcome, None
            if _omdb_is_ours(data, title, year, kind, minutes):
                return "ok", (_omdb_facts(data) or None)
    # Not it. Search, and let the running time choose between namesakes. OMDb's
    # search will not find "Bugs" in "Bug's", so also try without the words that
    # may have lost an apostrophe, and then by the opening words alone.
    words = [w for w in re.split(r"[^\w']+", title) if w]
    queries = [title, " ".join(w for w in words if not re.search(r"\w{2,}s$", w, re.I)),
               " ".join(words[:3])]
    tried, fetched = set(), {data.get("imdbID")}
    for query in queries:
        if len(query) < 4 or query.lower() in tried:
            continue
        tried.add(query.lower())
        outcome, data = _omdb_ask(api_key, s=query, y=asked_year, type=kind)
        if outcome != "ok":
            return outcome, None
        rows = [r for r in (data.get("Search") or []) if r.get("imdbID") not in fetched
                and _title_fit(title, r.get("Title") or "") >= (1 if year and kind != "series" else 2)
                and (kind != "series" or (year and _ran_in(r, year)))
                # "Goldfinger (1964)" is somebody's podcast about the film.
                and not re.search(r"\(\d{4}\)", r.get("Title") or "")]
        rows.sort(key=lambda r: -_title_fit(title, r.get("Title") or ""))
        for row in rows[:2]:
            fetched.add(row.get("imdbID"))
            outcome, data = _omdb_ask(api_key, i=row.get("imdbID"))
            if outcome != "ok":
                return outcome, None
            if _omdb_is_ours(data, title, year, kind, minutes):
                return "ok", (_omdb_facts(data) or None)
        if kind == "series":
            break
    logger.info("OMDb has no certain match for %r (%s, %s)", title, year or "no year", kind)
    return "ok", None


def _series_lookup(title: str, year: Optional[int], item: Dict[str, Any], meta: Dict[str, Any],
                   api_key: Optional[str]) -> Tuple[str, Optional[Dict[str, Any]]]:
    """A television programme, as _omdb_lookup: which one it is comes from TVmaze,
    and OMDb is asked for that one by its number, never by name."""
    import series_info
    import tv_lookup
    filename = item.get("filename", "") or ""
    parsed = series_info.parse_episode_info(filename, item.get("path")) or {}
    number = {k: meta.get(k) or parsed.get(k) for k in ("season", "episode")}
    try:
        number = {k: int(v) if v else None for k, v in number.items()}
    except (TypeError, ValueError):
        number = {"season": None, "episode": None}
    try:
        show = tv_lookup.find_show(title, year, filename, folder=" / ".join(Path(item.get("path") or "").parts[-3:-1]), **number)
    except Exception as e:  # noqa: BLE001
        logger.warning("TVmaze lookup failed for %r: %s", title, type(e).__name__)
        return "error", None
    if not show:
        return "ok", None
    found = tv_lookup.facts(show)
    imdb = found.pop("imdb", None)
    if imdb and api_key:
        outcome, data = _omdb_ask(api_key, i=imdb, type="series")
        if outcome != "ok":
            return outcome, None
        if data.get("Response") == "True":
            by_number = _omdb_facts(data)
            # Its one line on the premise reads better aloud than TVmaze's article,
            # unless it too is about the showing of it.
            premise = tv_lookup.notes(by_number.pop("plot", ""))
            found = {**by_number, **found, **({"plot": premise} if premise else {})}
    return "ok", found or None


_VIDEO = {".mp4", ".mkv", ".avi", ".m4v", ".webm", ".mov", ".ts", ".mpg", ".mpeg"}


def _notes_of_its_series(metadata_store, source_name: str, source_root: str, path: str, title: str,
                         source_type: str) -> Optional[str]:
    """What the other episodes in this folder already say it is about. Those have
    been read and put right by hand; a new episode should not bring back the old
    notes, or different ones."""
    own = Path(path)
    try:
        others = sorted(p for p in own.parent.iterdir() if p != own and p.suffix.lower() in _VIDEO)
    except OSError:
        return None
    for other in others[:200]:
        meta = metadata_store.load(source_name, source_root, str(other)) or {}
        if meta.get("plot") and _title_key(_omdb_question(
                meta, {"path": str(other), "filename": other.name}, source_type)[0]) == _title_key(title):
            return meta["plot"]
    return None


def _enrich_one(scanner, metadata_store, source_name: str, source: dict,
                item: Dict[str, Any], cfg: dict, can_scan_breaks: bool,
                can_scan_leader: bool = False) -> bool:
    """Fill whatever gaps `item` has that this pass is configured to handle.
    `can_scan_breaks` gates the expensive step specifically — everything
    else (thumbnail/tags/rating) always runs regardless. Returns True if a
    break scan was actually performed (used to consume this tick's one
    break-detection "turn").

    `can_scan_leader` gates the (much cheaper, but still ffmpeg) head scan for
    a VT clock the same way, and defaults OFF so the cheap pass never picks it
    up by accident — run_one_tick gives it its own capped pass."""
    path = item["path"]
    source_root = source["path"]
    source_type = source.get("type", "programme")
    meta = metadata_store.load(source_name, source_root, path) or metadata_store.get_or_create(
        source_name, source_root, item, source_type)
    gaps = _needs(meta, source_type, cfg)
    if not any(gaps.values()):
        return False

    did_break_scan = False
    did_any = False

    if gaps["thumbnail"]:
        _save_status({"current": {"source": source_name, "path": item["filename"], "step": "thumbnail"}})
        if metadata_store.ensure_thumbnail(source_name, source_root, path):
            log_action("thumbnail", source_name, item["filename"])
            did_any = True

    if gaps["subtitles"]:
        _save_status({"current": {"source": source_name, "path": item["filename"], "step": "subtitles"}})
        import subtitle_fetch
        title = meta.get("title") or item.get("filename", "")
        allow_online = bool(cfg.get("fetch_subtitles_online") and cfg.get("opensubtitles_api_key"))
        srt = subtitle_fetch.ensure_subtitles(path, title=title, allow_online=allow_online)
        metadata_store.update(source_name, source_root, path, {"subtitle_fetch_done": True})
        if srt:
            log_action("subtitles", source_name, item["filename"], srt.name)
            did_any = True

    if gaps["tags"] or gaps["genres"] or gaps["rating"] or gaps["plot"]:
        updates: Dict[str, Any] = {}
        source_online = "local"
        if gaps["tags"]:
            import local_classifier
            local_tags = local_classifier.classify_item(item, source, meta)
            series_tag = _local_series_tag(item)
            if series_tag:
                local_tags = local_tags + [series_tag]
            if local_tags:
                updates["tags"] = list(dict.fromkeys(local_tags))
        api_key = cfg.get("omdb_api_key")
        title, year, kind = _omdb_question(meta, item, source_type)
        if (cfg.get("online_lookup_enabled") and (api_key or kind == "series")
                and _omdb_applies(source_type)
                and (gaps["tags"] or gaps["genres"] or gaps["rating"] or gaps["plot"])
                and not _omdb_asked(meta) and not (api_key and _omdb_blocked(api_key))):
            _save_status({"current": {"source": source_name, "path": item["filename"], "step": "online lookup"}})
            # Ask by the SERIES, not the episode. OMDb indexes "French Fields";
            # it has never heard of "French Fields 2x06 Double or Quit", and
            # that is what was being sent — so every episode of every series in
            # the library came back "not found" and stayed unclassified. It is
            # also the right answer semantically: genre, rating and premise
            # belong to the series, and each episode inherits them. Films have
            # no parsed series and are unaffected.
            seconds = item.get("duration") or meta.get("duration")
            if not title:
                outcome, found = "ok", None
            elif kind == "series":
                outcome, found = _series_lookup(title, year, item, meta, api_key)
            else:
                if not seconds:
                    import duration_cache
                    seconds = duration_cache.get_duration(path, raw=True)
                outcome, found = _omdb_lookup(title, api_key, year=year, kind=kind,
                                              minutes=float(seconds) / 60 if seconds else None)
            if outcome in ("quota", "badkey"):
                _omdb_block_for(api_key, outcome)
            elif outcome == "ok":
                # Answered — record that, so a title OMDb simply doesn't have
                # isn't looked up again on every tick for the rest of time (the
                # same reasoning as break_scan_done in _needs). Only on "ok":
                # after a refusal or a transport error the question was never
                # actually put, so the item stays eligible.
                updates["omdb_lookup_done"] = True
                updates["omdb_fields"] = _OMDB_FIELDS_VERSION
                # A lookup that WORKED is the only honest proof that whatever
                # refusal we last warned about is over, so retire the warning
                # here. It is written to the status FILE but the block that
                # produced it is an in-memory global, so a restart cleared the
                # block (lookups resumed) and left the banner up for ever —
                # reported live 2026-08-06, "OMDb rejected the API key" on
                # screen while that very key was answering normally.
                if load_status().get("online_lookup_note"):
                    _save_status({"online_lookup_note": None})
                    logger.info("OMDb is answering again — clearing the online-lookup warning")
            if found:
                source_online = "TVmaze" if kind == "series" else "OMDb"
                if found.get("years"):
                    import channel_theme
                    channel_theme.note_years(channel_theme.key_of(meta, item.get("filename", "")), found["years"])
                if gaps["rating"] and found.get("rating"):
                    updates["rating"] = found["rating"]
                if (gaps["tags"] or gaps["genres"]) and found.get("tags"):
                    # MERGE onto whatever is already there. Replacing would drop
                    # the series name the tag browser groups by; skipping
                    # entirely (the old behaviour) left the item unclassified
                    # forever.
                    existing = updates.get("tags") or list(meta.get("tags") or [])
                    updates["tags"] = list(dict.fromkeys(existing + found["tags"]))
                if gaps["plot"] and found.get("plot"):
                    updates["plot"] = found["plot"]
            if outcome == "ok" and kind == "series" and title and gaps["plot"]:
                known = _notes_of_its_series(metadata_store, source_name, source_root, path, title, source_type)
                if known:
                    updates["plot"] = known
        if updates:
            metadata_store.update(source_name, source_root, path, updates)
            did_any = True
            if updates.get("tags"):
                log_action("tags", source_name, item["filename"],
                          f"{', '.join(updates['tags'])} ({source_online})")
            if updates.get("rating"):
                log_action("rating", source_name, item["filename"], f"{updates['rating']} ({source_online})")
            if updates.get("plot"):
                log_action("plot", source_name, item["filename"],
                          f"{updates['plot'][:60]}… ({source_online})")

    if gaps["leader"] and can_scan_leader:
        _save_status({"current": {"source": source_name, "path": item["filename"],
                                  "step": "leader detection"}})
        from break_detection import detect_leader
        turbo = turbo_active()
        # Same throttling knobs as the break scan, for the same reason: this is
        # ffmpeg on the machine driving the live picture. Only the head of the
        # file is decoded, so there is no yield/cancel hook to need — the whole
        # thing is over in seconds either way.
        found = detect_leader(
            path,
            threads=cfg.get("turbo_break_scan_threads", 0) if turbo else cfg.get("break_scan_threads"),
            nice=cfg.get("turbo_break_scan_nice", 0) if turbo else cfg.get("break_scan_nice"))
        # Recorded either way — including "nothing found", which is what stops
        # the other ~95% of the library being re-scanned every tick. NOTHING is
        # trimmed on this: the operator confirms it against the frames first
        # (see metadata_store.save_leader_scan / confirm_leader).
        metadata_store.save_leader_scan(source_name, source_root, path, found)
        did_any = True
        if found:
            log_action("leader", source_name, item["filename"],
                       f"{found['leader_seconds']:.0f}s leader, cut at {found['end']:.1f}s "
                       f"({found['confidence']} confidence) — awaiting review")
            logger.info("Leader candidate on %s: %.1fs of picture then black to %.2fs "
                        "(%s confidence) — NOT trimmed until confirmed",
                        item["filename"], found["leader_seconds"], found["end"],
                        found["confidence"])

    if gaps["breaks"] and can_scan_breaks:
        _save_status({"current": {"source": source_name, "path": item["filename"], "step": "break detection"}})
        from break_detection import detect_breaks
        turbo = turbo_active()
        # Give a long film enough time to actually finish (a 2h movie can't be
        # decoded end-to-end in the old flat 30-min cap, so it timed out and got
        # ZERO break points — then fell back to evenly-spaced breaks). Scale the
        # timeout with the file's own duration; the scan yields the CPU anyway
        # (below), so a long-running one no longer hurts playout.
        dur = item.get("duration") or (meta or {}).get("duration") or 0
        if not dur:
            # No cached duration (common for freshly-scanned HD films — their
            # sidecar duration is often None) means the scaling below silently
            # falls back to the flat 1800s cap, and a 2h HD/HEVC film times out
            # with ZERO break points (the "Shrek 2 / Con Air / City of Angels
            # timed out (1800s)" cases). One quick ffprobe to size the timeout is
            # cheap next to the multi-minute scan we're about to run.
            try:
                import duration_cache
                dur = duration_cache.get_duration(path, raw=True) or 0
            except Exception:  # noqa: BLE001
                dur = 0
        scan_timeout = max(1800, int(float(dur) * 2)) if dur else 1800
        # If this scan STARTED in turbo (all cores, top priority) but standby
        # then ends and content comes back on screen, drop it to the gentlest
        # priority so it can't starve the live junction build (the incident that
        # blacked the TV overnight). Non-turbo scans are already gentle.
        started_turbo = turbo
        result = detect_breaks(
            path,
            timeout=scan_timeout,
            threads=cfg.get("turbo_break_scan_threads", 0) if turbo else cfg.get("break_scan_threads"),
            nice=cfg.get("turbo_break_scan_nice", 0) if turbo else cfg.get("break_scan_nice"),
            yield_when=(lambda: started_turbo and not turbo_active()),
            # Switching enrichment off should stop an in-progress scan right
            # away, not just prevent the NEXT file from starting — a full
            # film could otherwise keep running single-threaded for another
            # 20-40 minutes after being "disabled". Re-checked (not just
            # "result is None") below so a user-cancelled scan is retried
            # later rather than marked a permanent failure.
            cancel_when=(lambda: not load_config().get("enabled", True)))
        did_break_scan = True
        if result is not None:
            high_confidence = [c["time"] for c in result if c["confidence"] >= 0.8]
            metadata_store.update(source_name, source_root, path, {
                "break_points": high_confidence, "break_points_detail": result,
                "break_scan_done": True,
            })
            log_action("breaks", source_name, item["filename"], f"{len(high_confidence)} break point(s)")
            did_any = True
        elif not load_config().get("enabled", True):
            # Cancelled by the user switching enrichment off mid-scan — leave
            # break_scan_done unset so this file is picked up again on a
            # later tick, instead of being marked a permanent failure.
            logger.info("Enrichment: break scan for %s cancelled (enrichment disabled) — "
                       "will retry on a future tick", path)
        else:
            # Record the attempt so a file that keeps timing out isn't re-scanned
            # every tick forever (the ~30-min scan would monopolise enrichment).
            metadata_store.update(source_name, source_root, path, {
                "break_scan_done": True, "break_scan_failed": True,
            })
            logger.warning("Enrichment: break scan failed for %s — marked done, won't retry "
                           "automatically (re-enrich the item to force another attempt)", path)
            did_any = True

    if did_any:
        _invalidate_gap_cache()
    return did_break_scan


def search_titles(query: str, api_key: Optional[str] = None) -> Dict[str, Any]:
    """Candidate titles for a typed `query`, for the Library editor's manual
    search. {results: [{imdb_id, title, year, type, poster}], error?}.

    OMDb's `s=` (search) rather than the `t=` (exact title) the automatic pass
    uses, because the two are answering different questions. The automatic pass
    derives a name from the FILENAME and must be sure before it writes — hence
    `t=` and _plausible_match. Here a person is typing, and what they want is
    to be shown the options and choose. That is the whole point: the 207 items
    sitting asked-and-empty are ones whose filename-derived name OMDb has no
    entry for ("porkys" finds nothing; "Porky's" returns the film), so
    re-asking the same question can only fail the same way."""
    api_key = api_key or load_config().get("omdb_api_key")
    query = (query or "").strip()
    if not api_key:
        return {"error": "No OMDb API key is configured (Enrichment settings)."}
    if not query:
        return {"error": "Type something to search for."}
    params = urllib.parse.urlencode({"apikey": api_key, "s": query})
    try:
        with urllib.request.urlopen(f"{_OMDB_URL}?{params}", timeout=8) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            pass
        err = ""
        try:
            err = (json.loads(body) or {}).get("Error", "")
        except Exception:  # noqa: BLE001
            err = body[:120]
        low = err.lower()
        if "limit" in low:
            return {"error": "OMDb's daily request allowance is used up."}
        if "key" in low:
            return {"error": "OMDb rejected the API key."}
        return {"error": f"OMDb search failed: {err or e.code}"}
    except Exception as e:  # noqa: BLE001
        logger.warning("OMDb search failed for %r: %s", query, e)
        return {"error": f"OMDb search failed: {e}"}
    if data.get("Response") != "True":
        return {"results": [], "message": data.get("Error") or "Nothing found."}
    out = []
    for row in (data.get("Search") or [])[:10]:
        out.append({"imdb_id": row.get("imdbID"), "title": row.get("Title"),
                    "year": row.get("Year"), "type": row.get("Type"),
                    "poster": row.get("Poster") if row.get("Poster") != "N/A" else None})
    return {"results": out}


def apply_omdb_choice(scanner, metadata_store, source_name: str, path: str,
                      imdb_id: str) -> Dict[str, Any]:
    """Write the fields from a CHOSEN OMDb entry onto one item.

    Fetched by imdbID (`i=`), so there is no title matching to get wrong — the
    operator has already said which entry this is, and _plausible_match must
    not be allowed to second-guess them. That gate exists to stop the
    unattended pass writing another programme's genre onto this one; a person
    pointing at a specific film is the case it was never meant to block.

    Only fills fields the item does not already have, so choosing an entry
    cannot wipe something entered by hand. Marks the item asked, so the
    background pass leaves it alone afterwards."""
    api_key = load_config().get("omdb_api_key")
    if not api_key:
        return {"error": "No OMDb API key is configured."}
    source = (scanner.sources or {}).get(source_name)
    if not source:
        return {"error": f"Unknown source {source_name!r}"}
    params = urllib.parse.urlencode({"apikey": api_key, "i": imdb_id, "plot": "short"})
    try:
        with urllib.request.urlopen(f"{_OMDB_URL}?{params}", timeout=8) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:  # noqa: BLE001
        logger.warning("OMDb fetch failed for %r: %s", imdb_id, e)
        return {"error": f"Could not fetch that entry: {e}"}
    if data.get("Response") != "True":
        return {"error": data.get("Error") or "OMDb had nothing for that entry."}

    source_root = source["path"]
    meta = dict(metadata_store.load(source_name, source_root, path) or {})
    updates: Dict[str, Any] = {}
    rated = (data.get("Rated") or "").strip()
    if rated and rated != "N/A" and not meta.get("rating"):
        mapped = _OMDB_RATING_MAP.get(rated.upper())
        if mapped:
            updates["rating"] = mapped
    genres = (data.get("Genre") or "").strip()
    if genres and genres != "N/A" and not tag_taxonomy.has_genre(meta.get("tags")):
        new = [g.strip().lower() for g in genres.split(",") if g.strip()]
        updates["tags"] = list(meta.get("tags") or []) + new
    plot = (data.get("Plot") or "").strip()
    if plot and plot != "N/A" and not meta.get("plot"):
        updates["plot"] = plot[:_MAX_PLOT_CHARS]
    title = (data.get("Title") or "").strip()
    if title and not meta.get("title"):
        updates["title"] = title
    # Asked and answered by a human — the background pass has nothing left to
    # add here and should stop treating it as a candidate.
    updates["omdb_lookup_done"] = True
    updates["omdb_fields"] = _OMDB_FIELDS_VERSION

    metadata_store.update(source_name, source_root, path, updates)
    filled = [k for k in ("title", "rating", "tags", "plot") if k in updates]
    log_action("manual-omdb", source_name, Path(path).name,
               f"{data.get('Title')} ({data.get('Year')}): {', '.join(filled) or 'nothing new'}")
    _invalidate_gap_cache()
    return {"filled": filled, "chosen": {"title": data.get("Title"), "year": data.get("Year")},
            "metadata": metadata_store.load(source_name, source_root, path) or {}}


def enrich_now(scanner, metadata_store, source_name: str, path: str,
               force: bool = True) -> Dict[str, Any]:
    """Enrich ONE item immediately, for the Library editor's own button.

    The background pass gets to this item eventually; an operator looking at a
    blank synopsis wants it now, for this one file. Same code (`_enrich_one`),
    so there is no second definition of what enrichment means.

    Two deliberate differences from a tick:

    BREAK SCANNING IS OFF. It is the expensive step — a 1080p x265 film decoded
    on a niced thread here is measured in hours, not seconds — and this call is
    made from a web request with somebody waiting on it. The background pass
    still does breaks in its own time.

    `force` REOPENS the OMDb fields. Once an item has been asked, `_omdb_asked`
    keeps rating/plot/genres permanently closed, which is right for an
    unattended loop (without it the first few unanswerable items are re-picked
    every tick for ever) and wrong for a button: the operator pressing it is
    saying "ask again, now". Without this the button would silently do nothing
    on exactly the items somebody bothers to open.

    Returns what actually changed, so the caller can say so rather than
    claiming success at a form that did not move."""
    source = (scanner.sources or {}).get(source_name)
    if not source:
        return {"error": f"Unknown source {source_name!r}"}
    item = next((i for i in scanner.get_items_with_metadata(source_name)
                 if i.get("path") == path), None)
    if not item:
        return {"error": "That file is not in this source"}

    cfg = load_config()
    source_root = source["path"]
    before = dict(metadata_store.load(source_name, source_root, path) or {})
    if force and (before.get("omdb_lookup_done") or before.get("omdb_fields")):
        metadata_store.update(source_name, source_root, path,
                              {"omdb_lookup_done": False, "omdb_fields": 0})
        item = dict(item)
        item["metadata"] = metadata_store.load(source_name, source_root, path) or {}

    try:
        _enrich_one(scanner, metadata_store, source_name, source, item, cfg,
                    can_scan_breaks=False)
    except Exception as e:  # noqa: BLE001 — a manual button reports, never 500s
        logger.exception("Manual enrich failed for %s", path)
        return {"error": f"Enrichment failed: {e}"}

    after = dict(metadata_store.load(source_name, source_root, path) or {})
    # Only the fields worth telling the operator about — `omdb_lookup_done` and
    # friends moving is bookkeeping, not an answer.
    watched = ("title", "plot", "rating", "tags", "genres", "year",
               "thumbnail", "runtime", "certificate")
    filled = [k for k in watched if after.get(k) and after.get(k) != before.get(k)]
    log_action("manual-enrich", source_name, item.get("filename") or path,
               ", ".join(filled) or "nothing new")
    return {"filled": filled, "metadata": after,
            "asked_omdb": bool(after.get("omdb_lookup_done"))}


_CHEAP_GAPS = ("thumbnail", "tags", "genres", "rating", "plot", "subtitles")


def run_one_tick(scanner, metadata_store, force: bool = False) -> None:
    """One pass: local/cheap work for every gap it finds, but at most ONE
    break-detection scan (the expensive step), respecting item_interval_seconds
    and backing off entirely if the station's mid-build. Safe to call
    repeatedly — a full library takes many ticks by design.

    `force` bypasses the `enabled` flag — for an explicit "Run now" from the
    UI, which should work even if the continuous background loop is off
    (the two are separate questions: "run once" vs "keep running")."""
    cfg = load_config()
    if not cfg.get("enabled") and not force:
        return

    now = time.time()
    # TURBO (standby on screen) ignores the item_interval pacing entirely — the
    # display is idle, so scan back-to-back rather than once every 15 min.
    turbo = turbo_active()
    can_scan_breaks = turbo or (now - cfg.get("last_break_scan_at", 0.0)) >= cfg.get("item_interval_seconds", 900)
    leaders = leaders_enabled()
    max_leaders = max(0, int(cfg.get("leader_scans_per_tick", 2) or 0)) if leaders else 0
    # ONE busy check for both — it is an HTTP call to our own API, and asking
    # twice a tick would be two chances to pay for a share that is thinking
    # about it. Both ffmpeg steps back off on the same answer.
    if (can_scan_breaks or max_leaders) and _station_busy():
        logger.debug("Enrichment: station is mid-build, skipping this tick's ffmpeg scans")
        can_scan_breaks = False
        max_leaders = 0

    # Build the work list first (cheap — sidecar reads only, no ffmpeg) so
    # the tick can be capped by items-with-actual-work-done rather than by
    # how far the source/item iteration happened to get.
    excluded = set(cfg.get("excluded_sources") or [])
    candidates: List[Tuple[str, dict, Dict[str, Any], Dict[str, bool]]] = []
    for source_name, source in scanner.sources.items():
        if not source.get("enabled", True) or source_name in excluded:
            continue
        for item in scanner.get_items_with_metadata(source_name):
            meta = item.get("metadata") or {}
            gaps = _needs(meta, source.get("type", "programme"), cfg, leaders=leaders)
            if any(gaps.values()):
                candidates.append((source_name, source, item, gaps))

    max_cheap = max(1, int(cfg.get("max_cheap_items_per_tick", 10)))
    _save_status({"running": True, "last_pass_started_at": datetime.now().isoformat(timespec="seconds"),
                 "remaining_estimate": len(candidates)})
    processed = 0
    cheap_processed = 0
    used_break_turn = False
    leader_processed = 0
    try:
        # CHEAP WORK FIRST, in its own pass, with break scanning explicitly off.
        # These used to share one sequential loop, so a tick that met a
        # break-eligible film early spent HOURS inside that one scan before
        # reaching any of the cheap items behind it — a 1080p x265 film decoded
        # on one niced thread on a Pi is not quick. Measured live 2026-08-08:
        # ONE tick in 3 hours 15 minutes, so the ten cheap items a tick is meant
        # to do were happening roughly twice a day. Ratings, thumbnails and tags
        # are seconds each and have no reason to queue behind ffmpeg.
        for source_name, source, item, gaps in candidates:
            if cheap_processed >= max_cheap:
                break
            has_cheap_gap = any(gaps[k] for k in _CHEAP_GAPS)
            if not has_cheap_gap or _is_set_aside(source_name, item["path"]):
                continue
            try:
                _enrich_one(scanner, metadata_store, source_name, source, item, cfg,
                            can_scan_breaks=False)
            except Exception:  # noqa: BLE001
                logger.exception("Enrichment: failed on %s", item.get("path"))
                continue
            cheap_processed += 1
            after = metadata_store.load(source_name, source["path"], item["path"]) or {}
            left = _needs(after, source.get("type", "programme"), cfg, leaders=False)
            if any(gaps[k] and not left[k] for k in _CHEAP_GAPS):
                processed += 1
            else:
                # OMDb never got to answer (allowance used up, no connection):
                # that passes, so try again sooner than for a real dead end.
                waiting = left["rating"] or left["plot"] or left["genres"]
                _set_aside[(source_name, item["path"])] = time.time() + (
                    _OMDB_QUOTA_RETRY_SECONDS if waiting else _SET_ASIDE_SECONDS)

        # ...then the LEADER scans, capped at leader_scans_per_tick. Ahead of
        # the break scan deliberately: a whole-file decode can run for hours
        # (measured: one tick in 3h15m), and anything queued behind it happens
        # twice a day. A head-only scan is seconds, so it goes first.
        for source_name, source, item, gaps in candidates:
            if leader_processed >= max_leaders:
                break
            if not gaps["leader"]:
                continue
            try:
                _enrich_one(scanner, metadata_store, source_name, source, item, cfg,
                            can_scan_breaks=False, can_scan_leader=True)
            except Exception:  # noqa: BLE001
                logger.exception("Enrichment: leader scan failed on %s", item.get("path"))
                continue
            processed += 1
            leader_processed += 1

        # ...then at most ONE break scan, last, where its cost lands on nothing
        # but itself. Unchanged in every other respect: still one per tick,
        # still paced by item_interval_seconds, still skipped if the station is
        # mid-build.
        if can_scan_breaks:
            for source_name, source, item, gaps in candidates:
                if not gaps["breaks"]:
                    continue
                try:
                    did_scan = _enrich_one(scanner, metadata_store, source_name, source, item,
                                           cfg, can_scan_breaks=True)
                except Exception:  # noqa: BLE001
                    logger.exception("Enrichment: failed on %s", item.get("path"))
                    continue
                processed += 1
                if did_scan:
                    used_break_turn = True
                    cfg["last_break_scan_at"] = now
                    save_config({"last_break_scan_at": now})
                break
    finally:
        _save_status({
            "running": False, "current": None,
            "last_pass_finished_at": datetime.now().isoformat(timespec="seconds"),
            "processed_this_pass": processed, "last_error": None,
        })
    if processed:
        logger.info("Enrichment: processed %d item(s) this tick%s%s",
                    processed, " (incl. 1 break scan)" if used_break_turn else "",
                    f" (incl. {leader_processed} leader scan(s))" if leader_processed else "")


def _recompute_gaps(scanner) -> Dict[str, int]:
    """The actual sidecar walk (slow — ~1k files over the NAS). Never call this
    on a request thread; go through count_gaps (cached, stale-while-revalidate)."""
    cfg = load_config()
    leaders = leaders_enabled()
    totals = {"thumbnail": 0, "breaks": 0, "tags": 0, "genres": 0, "rating": 0,
              "plot": 0, "subtitles": 0, "leader": 0, "total_items": 0}
    for source_name, source in scanner.sources.items():
        if not source.get("enabled", True):
            continue
        for item in scanner.get_items_with_metadata(source_name):
            totals["total_items"] += 1
            meta = item.get("metadata") or {}
            gaps = _needs(meta, source.get("type", "programme"), cfg, leaders=leaders)
            for k in ("thumbnail", "breaks", "tags", "genres", "rating", "plot",
                      "subtitles", "leader"):
                if gaps[k]:
                    totals[k] += 1
    with _gap_cache_lock:
        _gap_cache["ts"] = time.time()
        _gap_cache["counts"] = dict(totals)
    return totals


def _refresh_gaps_async(scanner) -> None:
    """Recompute the gap counts on a background thread (one at a time), so the
    UI poll returns immediately with the last-known figures."""
    global _gap_refreshing
    with _gap_cache_lock:
        if _gap_refreshing:
            return
        _gap_refreshing = True

    def work():
        global _gap_refreshing
        try:
            _recompute_gaps(scanner)
        except Exception:  # noqa: BLE001
            logger.exception("Gap-count refresh failed")
        finally:
            with _gap_cache_lock:
                _gap_refreshing = False

    threading.Thread(target=work, daemon=True, name="gap-count").start()


def count_gaps(scanner, use_cache: bool = True) -> Dict[str, int]:
    """How many items are still missing each category — for the UI's progress
    display. The sidecar walk is slow (~1k NAS files), so this is
    stale-while-revalidate: it returns the last-known counts instantly and
    refreshes in the background when they're stale — the endpoint never blocks
    on the walk (which used to time the Enrichment panel out while a run was in
    progress). `use_cache=False` forces a synchronous recompute."""
    if not use_cache:
        return _recompute_gaps(scanner)
    with _gap_cache_lock:
        cached = _gap_cache["counts"]
        fresh = cached is not None and (time.time() - _gap_cache["ts"]) < _GAP_CACHE_TTL
    if cached is None:
        _refresh_gaps_async(scanner)   # first ever call — compute in the background
        return {"thumbnail": 0, "breaks": 0, "tags": 0, "genres": 0, "rating": 0,
                "plot": 0, "subtitles": 0, "leader": 0, "total_items": 0, "pending": True}
    if not fresh:
        _refresh_gaps_async(scanner)   # stale — kick a refresh, return current figures now
    return dict(cached)


def start_enrichment_loop(scanner, metadata_store, check_interval_seconds: int = 60) -> threading.Thread:
    """Background daemon thread — mirrors auto_schedule.start_auto_generate_loop's
    shape. Wakes every `check_interval_seconds` and runs one tick if enabled;
    the pacing that actually matters (break-scan spacing, busy-station
    backoff) lives inside run_one_tick itself, not this outer loop."""

    def loop():
        while True:
            try:
                run_one_tick(scanner, metadata_store)
            except Exception:  # noqa: BLE001
                logger.exception("Enrichment loop error")
                _save_status({"running": False, "last_error": "Loop crashed — see server log"})
            # While a standby step is on screen, tick again almost immediately so
            # scans run back-to-back (the whole point of turbo); otherwise pace
            # at the normal, gentle interval — but wake early if save_config()
            # just flipped enabled back on, rather than sleeping it out.
            _wake_event.clear()
            if turbo_active():
                _wake_event.wait(max(1, int(load_config().get("turbo_tick_seconds", 5))))
            else:
                _wake_event.wait(check_interval_seconds)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


# --- Bulk offline classification -------------------------------------------
# A one-shot pass that runs the local_classifier over the WHOLE library at once
# (no network), unlike the OMDb trickle above — for when you want the library
# classified now. Progress is polled via classify_status().
_classify_lock = threading.Lock()
_classify_status: Dict[str, Any] = {
    "running": False, "done": 0, "total": 0, "tagged": 0, "finished_at": None,
}


def classify_status() -> Dict[str, Any]:
    with _classify_lock:
        return dict(_classify_status)


def run_bulk_classify(scanner, metadata_store) -> None:
    """Run local_classifier over every item in every source and MERGE its
    canonical tags into each sidecar (never removing existing tags — so manual
    tags and the OMDb ones, if any, are preserved). Idempotent; safe to re-run."""
    import local_classifier
    with _classify_lock:
        if _classify_status["running"]:
            return
        _classify_status.update({"running": True, "done": 0, "total": 0,
                                 "tagged": 0, "finished_at": None})
    tagged = done = 0
    try:
        batches = []
        for name, source in scanner.sources.items():
            try:
                items = scanner.get_items_with_metadata(name)
            except Exception:  # noqa: BLE001
                logger.exception("Bulk classify: could not read source %s", name)
                continue
            batches.append((name, source, items))
        with _classify_lock:
            _classify_status["total"] = sum(len(b[2]) for b in batches)
        for name, source, items in batches:
            root = source.get("path")
            for it in items:
                done += 1
                meta = it.get("metadata") or {}
                new = local_classifier.classify_item(it, source, meta)
                if new:
                    existing = list(meta.get("tags") or [])
                    merged = existing + [t for t in new if t not in existing]
                    if merged != existing:
                        metadata_store.update(name, root, it.get("path"), {"tags": merged})
                        log_action("tags", name, it.get("filename", ""), "offline classify")
                        tagged += 1
                if done % 25 == 0:
                    with _classify_lock:
                        _classify_status.update({"done": done, "tagged": tagged})
        logger.info("Bulk classify complete: %d item(s) tagged of %d", tagged, done)
    except Exception:  # noqa: BLE001
        logger.exception("Bulk classify crashed")
    finally:
        with _classify_lock:
            _classify_status.update({"running": False, "done": done, "tagged": tagged,
                                     "finished_at": datetime.now().isoformat()})
