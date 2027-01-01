"""Detect series/season/episode from filenames, and track which episode of
each series was last scheduled — so a strand of episodes airs in broadcast
order (S01E01, S01E02, ...) like a real channel, instead of a random pick
each time, and doesn't replay from the start on every regeneration.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_PROGRESS_PATH = Path("config/series_progress.json")


def _progress_path() -> Path:
    """Where THIS channel's "up to episode 5" bookmarks live.

    Per channel, and with NO fallback to the shared file — channels.
    own_config_path, not config_path. Two stations airing the same series are
    two runs of it, at their own pace: sharing the bookmark had them stealing
    each other's place, and a new channel inheriting the original station's
    bookmarks would start every series part-way through something it had never
    shown. Reported 2026-08-13.

    Resolved per CALL, not cached at import: the generator builds each channel
    scoped to that channel (see auto_schedule), and a constant captured at
    startup would pin every build to whichever channel booted first."""
    try:
        import channels
        return Path(channels.own_config_path("series_progress.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _PROGRESS_PATH

# Leading rip/track numbering some scene groups prepend, e.g. "18 - Allo Allo
# S3E03..." — "18" there is a sequential rip number, not part of the show name.
_LEADING_TRACK_NUM_RE = re.compile(r"^\d{1,3}\s*[-.]\s*")

# "Queer as Folk S03E14 Brat-Sitting" / "the.golden.girls.s05e20.mp4".
# The season and episode markers may be separated ("Blockbusters UK (10
# October 1983 | S1 E31)") — 68 Blockbusters episodes parsed as nothing at
# all until that space was allowed, so the whole run was unorderable.
_SXXEYY_RE = re.compile(
    r"^(?P<series>.*?)[\s._-]*[Ss](?P<season>\d{1,2})[\s._-]*[Ee](?P<episode>\d{1,3})\b")
# "Paranormal Witness 4x09" style
_NXNN_RE = re.compile(r"^(?P<series>.*?)[\s._-]*(?P<season>\d{1,2})x(?P<episode>\d{1,3})\b")
# "QUEER_AS_FOLK_Episode12" style — no season digit anywhere in the
# filename itself; parse_episode_info falls back to a "Season N"/"Series N"
# PARENT FOLDER for the season number when this pattern matched (a common
# one-folder-per-season rip layout), rather than always assuming season 1.
_EPISODE_NN_RE = re.compile(r"^(?P<series>.*?)[\s._-]*[Ee]pisode[\s._-]*(?P<episode>\d{1,3})\b")
_SEASON_FOLDER_RE = re.compile(r"^(?:season|series)\s*(\d{1,2})\b", re.IGNORECASE)


# A "Season N"/"Series N" written into the FILENAME itself. Read only for
# patterns that carry no season group of their own — until this was added the
# season came from the parent FOLDER or not at all, so all 25 of
# "Londons Burning - Season 4/9 Episode NN" parsed as season 1 and the two
# runs collided on episode number, hiding ten episodes and scrambling the
# order of the rest.
_SEASON_IN_NAME_RE = re.compile(r"\b(?:season|series)\s*(\d{1,2})\b", re.IGNORECASE)


def _season_from_parent_folder(path: Optional[str]) -> Optional[int]:
    """A season number from a "Season N"/"Series N" immediate parent folder —
    used when the episode filename itself carries no season digit at all
    (e.g. "Episode1.mp4"), so a naive parse always defaulted to season 1
    regardless of which season folder the file actually sits in."""
    if not path:
        return None
    m = _SEASON_FOLDER_RE.match(Path(path).parent.name.strip())
    return int(m.group(1)) if m else None
# "The Golden Girls 05-20 Twice In A Lifetime" style (season-episode, no S/E
# letters). Ambiguous with plain numbers, so kept as a lower-priority fallback
# and only matched when a real series-name prefix precedes it.
_NNDASH_MM_RE = re.compile(r"^(?P<series>[A-Za-z][A-Za-z0-9'&! ]*?)\s+(?P<season>\d{1,2})-(?P<episode>\d{2,3})\b")

# "better.call.saul.102.hdtv-lol" — the old scene SEE convention: one season
# digit followed by two episode digits. Three such files sat in the library
# unparsed, which made Better Call Saul look like a ONE-episode series, so the
# picker's loop-back replayed its pilot every single day (2026-08-02).
#
# Deliberately last and deliberately strict, because a bare three-digit number
# is the most ambiguous thing in a filename. It requires a real series name
# ending in a letter before the number — never the parent-folder fallback the
# other patterns allow — a season of 1-9, an episode of 01-99, and a separator
# straight after. That is what keeps film titles that merely CONTAIN three
# digits ("300", "127 Hours") from being read as episodes, and stops "1080p"
# parsing as season 1 episode 08.
_SEE_RE = re.compile(
    r"^(?P<series>.+?[A-Za-z])[\s._-]+(?P<season>[1-9])(?P<episode>0[1-9]|[1-9]\d)(?=[\s._-])")


# Release-scene noise that sometimes ends up IN the series name — usually
# because the filename had no series prefix of its own (just "S01E01 ...")
# so the containing FOLDER name was used instead, and that folder is a raw
# torrent/rip name: "Game Of Thrones (2011) Season 1 BluRay 720p x264
# Ganool", "Hi-De-Hi! (1981) - Complete Series All Seasons 1-9 DVDRip -
# Uncut ...". Real release info always comes AFTER the true title, so once
# any of these is seen everything from there on is discarded — this is what
# was fragmenting one show into several near-duplicate "series" buckets
# (Library bulk-tag dropdown) rather than grouping its episodes together.
_RELEASE_NOISE_RE = re.compile(
    r"(?:\(?(?:19|20)\d{2}\)?"                                  # a year, e.g. (2011)
    r"|complete\s+series|all\s+seasons?|seasons?\s+\d+|series\s+\d+"
    r"|\d{3,4}p|bluray|dvdrip|hdtv|web-?dl|webrip|x264|x265|xvid|uncut|remastered)",
    re.IGNORECASE,
)


# Trailing punctuation a series name should never keep. The fullwidth ：and ｜
# are what yt-dlp writes in place of the ":" and "|" a title can't hold on
# disk, so they are separators too — "Blind Date：" and "Blind Date" are one
# series, and were two until these were stripped.
_DANGLING_SEPARATORS = " -–—:："
_BRACKET_PAIRS = {"(": ")", "[": "]"}
_PIPES = "｜|"


def _clean_series_name(raw: str) -> str:
    name = raw.replace(".", " ").replace("_", " ")
    name = " ".join(name.split()).strip(" -")
    name = _LEADING_TRACK_NUM_RE.sub("", name)
    m = _RELEASE_NOISE_RE.search(name)
    if m and m.start() > 0:
        name = name[:m.start()]
    # Truncating at release noise can leave the front half of a bracket or a
    # pipe-separated field behind: "Blockbusters UK (1 October 1984 ｜ S2 E26)"
    # strips at the year and leaves "Blockbusters UK (1 October", which gave
    # all 68 episodes a DIFFERENT series name — sixty-eight one-episode
    # series instead of one run. Drop any bracket left unclosed, and anything
    # from a pipe on.
    cut = len(name)
    for i, ch in enumerate(name):
        if ch in _BRACKET_PAIRS and _BRACKET_PAIRS[ch] not in name[i + 1:]:
            cut = min(cut, i)
        elif ch in _PIPES:
            cut = min(cut, i)
    return name[:cut].strip(_DANGLING_SEPARATORS)


def parse_episode_info(filename: str, path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Extract {series, season, episode, episode_title} from a filename, or
    None if it doesn't look like part of an episodic series. episode_title is
    the tidied text after the episode code ("Great Expectations") and may be
    empty when the filename carries none.

    `path` (optional, the item's full path): when the filename carries a valid
    episode code but NO series name — e.g. "S07E05 - A Lack of Punch.mkv", a
    common folder-per-show layout — the containing FOLDER name is used as the
    series. Without this such files parse as standalone, so they never group,
    order, or loop like a real series (the "always Hi-De-Hi" symptom). Files
    that DO name their series in the filename are unaffected."""
    stem = _LEADING_TRACK_NUM_RE.sub("", Path(filename).stem)
    for rx in (_SXXEYY_RE, _NXNN_RE, _EPISODE_NN_RE, _NNDASH_MM_RE, _SEE_RE):
        m = rx.match(stem)
        if m:
            raw_prefix = m.group("series")
            series = _clean_series_name(raw_prefix)
            if not series and path:
                series = _clean_series_name(Path(path).parent.name)
            if not series:
                continue
            season_str = m.groupdict().get("season")
            if season_str is not None:
                season = int(season_str)
            else:
                # No season digit in the matched code: prefer a "Season N"
                # written into the filename itself, then the parent folder,
                # then assume season 1. Read from the RAW prefix because
                # _clean_series_name has by now stripped it as noise.
                in_name = _SEASON_IN_NAME_RE.search(raw_prefix)
                season = (int(in_name.group(1)) if in_name
                          else (_season_from_parent_folder(path) or 1))
            episode = int(m.group("episode"))
            if season < 1 or season > 60 or episode < 0 or episode > 999:
                continue  # implausible — probably a false match, not a real episode
            ep_title = ""
            remainder = stem[m.end():].strip(" -._")
            # The episode code can sit INSIDE a bracket the title never opens:
            # "Blockbusters UK (10 October 1983 ｜ S1 E31)" leaves a bare ")"
            # and "The Bill ... (S08E12) Chicken" leaves ") Chicken". That
            # stray closer became the episode title — and the continuity
            # announcer reads episode titles aloud on air.
            while remainder[:1] in (")", "]"):
                remainder = remainder[1:].strip(" -._")
            if remainder.startswith("(") and remainder.endswith(")"):
                remainder = remainder[1:-1].strip()  # "(The Girl With the Golden Nose)"
            if remainder:
                from playout.schedule_builder import clean_title  # lazy: avoid import cycles
                cleaned = clean_title(remainder)
                if cleaned and cleaned != "Programme":
                    ep_title = cleaned
            return {"series": series, "season": season, "episode": episode,
                    "episode_title": ep_title}
    return None


def load_progress() -> Dict[str, Dict[str, int]]:
    """{series_name: {"season": N, "episode": M}} — the last episode aired ON
    THIS CHANNEL. See _progress_path."""
    try:
        return json.loads(_progress_path().read_text())
    except Exception:  # noqa: BLE001
        return {}


def save_progress(progress: Dict[str, Dict[str, int]]) -> None:
    try:
        p = _progress_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(progress, indent=2))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save series progress: %s", e)


def progress_get(progress: Dict[str, Dict[str, int]], series: str) -> Optional[Dict[str, int]]:
    """Case-insensitive progress lookup, so 'Queer as Folk' and 'QUEER AS FOLK'
    (differently-cased folders/filenames) count as the SAME series for
    rotation/ordering rather than two that each get their own airtime."""
    if series in progress:
        return progress[series]
    sl = series.strip().lower()
    for k, v in progress.items():
        if k.strip().lower() == sl:
            return v
    return None


def mark_aired(series: str, season: int, episode: int) -> None:
    progress = load_progress()
    # Merge into an existing case-insensitive match rather than creating a
    # second key for a different casing of the same series.
    sl = series.strip().lower()
    key = next((k for k in progress if k.strip().lower() == sl), series)
    progress[key] = {"season": season, "episode": episode}
    save_progress(progress)
    # Also keep the per-series record's history. Done HERE rather than at the
    # generator's three call sites so nothing can book an episode without it
    # being counted. The "tag:"/"dir:" keys are not series at all — they're
    # recurring slots riding this store's {season, episode} schema (see
    # schedule_generator._pick_next_by_tag) — so they're skipped.
    if not sl.startswith(("tag:", "dir:")):
        try:
            import series_library
            series_library.record_airing(series, season, episode)
        except Exception as e:  # noqa: BLE001
            # Bookkeeping must never be able to break a schedule build.
            logger.warning("Could not record airing for %s: %s", series, e)


def episode_key(season: int, episode: int) -> tuple:
    """Sortable (season, episode) key for broadcast ordering."""
    return (season, episode)


def is_after(a: Dict[str, int], season: int, episode: int) -> bool:
    """True if (season, episode) comes strictly after progress dict `a`."""
    return episode_key(season, episode) > episode_key(a.get("season", 0), a.get("episode", 0))
