"""Subtitle sourcing for the 888/Control Desk subtitle toggle: a same-folder
sidecar .srt if one already exists (free, no network), else — if the operator
has opted in and configured an OpenSubtitles API key (see enrichment.py's
"Online lookup" settings, shared with OMDb) — search and download one from
OpenSubtitles (the same service VLC's own "Download subtitles" menu uses),
saved right next to the film so it becomes an ordinary sidecar from then on.

Used two ways:
  * on-demand, direct_playout.py's subtitle toggle (888 / Control Desk) calls
    ensure_subtitles() the moment a viewer actually asks for subs — a real
    network round-trip only the first time for any given file.
  * in the background, enrichment.py's routine calls it a few items at a
    time so popular titles already have a saved .srt before anyone asks.

mpv is launched with --sub-auto=no (direct_playout.py's MpvIPC._mpv_args) so
it never discovers ANY subtitle file on its own, sidecar or embedded-default —
a broadcast channel doesn't want subs bursting on unasked. Everything here is
explicit, opt-in machinery layered on top of that, not a relaxation of it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import struct
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger("subtitle_fetch")

_OPENSUBTITLES_BASE = "https://api.opensubtitles.com/api/v1"
_USER_AGENT = "PiDiffusion v1.0"


# --------------------------------------------------------------------------- local sidecar
# What counts as "another video sharing this folder" when deciding whether a
# loosely-named .srt can be adopted — see local_sidecar.
_VIDEO_SUFFIXES = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".webm", ".mpg", ".mpeg", ".wmv"}


def local_sidecar(video_path: str) -> Optional[Path]:
    """A .srt sitting next to `video_path` in the SAME folder, if any — the
    two conventions actually seen in this library: an exact-stem match
    ("Movie.mkv" + "Movie.srt", safe even with several videos sharing a
    folder) and a single generically-named .srt alone in a movie's own
    folder ("Movie.avi" + "English.srt"). Doesn't chase subtitles kept in a
    separate subfolder (e.g. multi-language rips with their own "Subtitles/"
    directory) — too easy to pair with the wrong episode/language there."""
    try:
        p = Path(video_path)
        exact = p.with_suffix(".srt")
        if exact.exists():
            return exact
        candidates = sorted(p.parent.glob("*.srt"))
        if not candidates:
            return None
        # The loose match is ONLY safe in a folder that holds one video, which
        # is the convention the rule was written for — a film in its own
        # directory beside "English.srt". Where several videos share a folder,
        # an .srt named after one of them is NOT a generic subtitle for all of
        # them, and adopting it puts another programme's dialogue on screen.
        #
        # Measured on this library 2026-08-15: 24 folders, 198 videos adopting
        # a subtitle that was not theirs. Most were harmless sample.avi files,
        # but Paranormal Witness S03 had 19 episodes all taking S03E20's
        # subtitle, and S04 had 12 taking S04E01's — and that series airs.
        # Reported from the Library editor as "it lists a subtitle file for
        # geostorm on a lot of entries".
        # scandir's is_file() uses the directory entry's type, so this is one
        # listing rather than a stat per file over NFS, and it stops at the
        # second video — all the rule needs to know. (2026-12-02)
        import os as _os
        n_videos = 0
        with _os.scandir(p.parent) as it:
            for e in it:
                if _os.path.splitext(e.name)[1].lower() in _VIDEO_SUFFIXES and e.is_file():
                    n_videos += 1
                    if n_videos > 1:
                        return None
        if len(candidates) == 1:
            return candidates[0]
        for pat in ("english", ".eng", ".en."):
            for c in candidates:
                if pat in c.name.lower():
                    return c
        return candidates[0]
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- search helpers
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_RELEASE_JUNK_RE = re.compile(
    r"\b(1080p|720p|480p|2160p|4k|bluray|brrip|bdrip|webrip|web-?dl|hdtv|hdrip|"
    r"dvdrip|xvid|x264|x265|hevc|h264|h265|aac|ac3|dts|yify|rarbg|etrg|repack|"
    r"proper|remastered|extended|unrated|multi-?subs?)\b",
    re.I,
)
_BRACKET_YEAR_RE = re.compile(r"[\[(](19|20)\d{2}[\])]")
_BRACKET_RE = re.compile(r"[\[(][^\[\]()]*[\])]")


def _guess_title(video_path: str) -> str:
    """Best-effort clean title from a release-scene filename, for the text-
    search fallback when nothing more structured (series_info) applies —
    "Mulan.1998.720p.BRrip.x264.GAZ.YIFY.mp4" -> "Mulan". Not used for
    display/VO anywhere, only as a search query, so it doesn't need to be
    perfect — _title_matches() below double-checks whatever comes back."""
    stem = Path(video_path).stem
    dated = _BRACKET_YEAR_RE.search(stem)     # "Transformers[2007]DvDrip[Eng]-aXXo"
    s = _BRACKET_RE.sub(" ", stem[:dated.start()] if dated and dated.start() else stem)
    s = s.replace(".", " ").replace("_", " ")
    s = _RELEASE_JUNK_RE.sub(" ", s)
    year = _YEAR_RE.search(s)
    if year:
        s = s[:year.start()]
    s = re.sub(r"\s{2,}", " ", s).strip(" -")
    return s or stem


def _guess_year(video_path: str) -> Optional[str]:
    m = _YEAR_RE.search(Path(video_path).stem)
    return m.group(0) if m else None


_WORD_RE = re.compile(r"[a-z0-9]+")


_SMALL_WORDS = {"the", "a", "an", "of", "and", "in", "on", "to", "for", "s"}
_ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}
_EPISODE_CODE_RE = re.compile(r"^(s\d+e\d+|s\d+|e\d+|\d+x\d+)$")


def _title_words(title: str) -> set:
    """The words that tell one title from another: no small words, years or
    episode codes, "Part II" the same as "Part 2", "Don\u2019t" the same as "Dont"."""
    words = _WORD_RE.findall(re.sub(r"['\u2018\u2019`]", "", title.lower()))
    words = {_ROMAN.get(w, w) for w in words if not re.fullmatch(r"(19|20)\d\d", w)
             and not _EPISODE_CODE_RE.match(w)}
    return words - _SMALL_WORDS or words


def _title_matches(expected: str, candidate: str, certain: bool = False) -> bool:
    """Is `candidate` (a search result's own title) the SAME film or show as
    `expected`? `certain`: something else already says so (the year, or the
    season and episode), so extra words are no objection.

    A moviehash "match" is not proof: a real Mulan (1998) also came back as
    "Imagine Me & You" (2005). Nor is a shared word. Asking for "all but one of
    the words" let any two-word title in on ONE of them, and on 2026-12-30 three
    were found on the air that way: Coronation Street with "A Nightmare on Elm
    Street 2", Network 7 with "7 Mini Commandos", a "Late Night" mix with "Night
    Game". So one title has to contain the other, and numbers have to agree."""
    e, c = _title_words(expected), _title_words(candidate)
    if not e or not c:
        return False

    def sequel(words: set) -> set:
        return {w for w in words if w.isdigit() and w != "1"}

    if not certain and sequel(e) != sequel(c):
        return False                      # "Transformers" is not "Transformers 4"
    if e <= c:
        # One word is not much to go on: "Hercules" is not "Hercules: Resurrection".
        return certain or len(e) > 1 or c - {"1"} == e
    if c < e:                             # "Merrie Melodies - Robin Hood Makes Good"
        return len(c) > 1 and len(c) * 2 >= len(e)
    return len(e) > 3 and len(e & c) * 4 >= len(e) * 3        # a word spelt differently


def _is_the_one(entry: dict, expected: str, year: Optional[str] = None,
                ep_info: Optional[dict] = None) -> bool:
    """Whether a search result is for this very film or episode, going by
    everything it says about itself: title, year, season and episode."""
    fd = (entry.get("attributes") or {}).get("feature_details") or {}

    def number(value) -> Optional[int]:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    certain = False
    if ep_info:
        for ours, theirs in ((ep_info["season"], fd.get("season_number")),
                             (ep_info["episode"], fd.get("episode_number"))):
            if number(theirs) is not None and number(theirs) != number(ours):
                return False
        certain = number(fd.get("season_number")) is not None and number(fd.get("episode_number")) is not None
    elif str(fd.get("feature_type") or "").lower() == "episode":
        # One episode of something, and the file name gives no number to go by:
        # only if it has the episode's own title as well as the show's.
        own = _title_words(_result_title(entry)) - _title_words(str(fd.get("parent_title") or ""))
        return bool(own) and _title_words(_result_title(entry)) <= _title_words(expected)
    elif year and number(fd.get("year")):
        if abs(number(fd.get("year")) - int(year)) > 1:
            return False                  # Transformers (2007) had Age of Extinction's (2014)
        certain = True
    titles = [_result_title(entry)] + ([fd["parent_title"]] if ep_info and fd.get("parent_title") else [])
    # The year alone does not make "Night Game" (1989) of "Late Night" (1989): the
    # words must still fit, it only lets there be more of them.
    return any(_title_matches(expected, t, certain) for t in titles)


def _result_title(entry: dict) -> str:
    attrs = entry.get("attributes") or {}
    fd = attrs.get("feature_details") or {}
    return fd.get("movie_name") or fd.get("title") or attrs.get("release") or ""


# --------------------------------------------------------------------------- OpenSubtitles hash
# The standard "OpenSubtitles hash" — filesize + a checksum of the first and
# last 64KB, unchanged for 15+ years and used by VLC/Kodi/subliminal/etc. for
# quick lookups. NOT a true per-file fingerprint (see _title_matches) — always
# used alongside a title sanity check here, never trusted on its own.
def _opensubtitles_hash(path: Path) -> Optional[str]:
    try:
        fmt = "<q"
        chunk = struct.calcsize(fmt)
        filesize = path.stat().st_size
        if filesize < 65536 * 2:
            return None
        h = filesize
        with open(path, "rb") as f:
            for _ in range(65536 // chunk):
                (val,) = struct.unpack(fmt, f.read(chunk))
                h = (h + val) & 0xFFFFFFFFFFFFFFFF
            f.seek(max(0, filesize - 65536))
            for _ in range(65536 // chunk):
                (val,) = struct.unpack(fmt, f.read(chunk))
                h = (h + val) & 0xFFFFFFFFFFFFFFFF
        return "%016x" % h
    except Exception:  # noqa: BLE001
        return None


def _headers(api_key: str) -> dict:
    return {"Api-Key": api_key, "User-Agent": _USER_AGENT, "Content-Type": "application/json"}


def _text_search_params(video_path: str, expected_title: str,
                        ep_info: Optional[dict]) -> Optional[dict]:
    """Query params for the text search. None means "not worth asking" (no
    usable title). Shared by the automatic picker (_search) and the operator's
    manual search (search_candidates) so both look the library up the same
    way — a manual search that queried differently would show a list that
    didn't explain what the automatic pass had been doing."""
    params = {"languages": "en", "order_by": "download_count", "order_direction": "desc"}
    if ep_info:
        params["query"] = expected_title
        params["season_number"] = ep_info["season"]
        params["episode_number"] = ep_info["episode"]
        logger.info("OpenSubtitles: episode search %r S%02dE%02d",
                    expected_title, ep_info["season"], ep_info["episode"])
        return params
    if not expected_title.strip():
        return None
    params["query"] = expected_title
    year = _guess_year(video_path)
    if year:
        params["year"] = year
    return params


def _search(video_path: str, api_key: str, title: Optional[str] = None,
            timeout: float = 10.0) -> Optional[dict]:
    """Hash lookup first, falling back to a text search if it finds nothing
    title-plausible (a moviehash "match" isn't proof — see _title_matches).
    For a file that looks like part of a series (series_info.
    parse_episode_info), the text search is by series name +
    season_number/episode_number rather than a bare title — a plain title
    query for "Queer as Folk" happily returns ANY episode (confirmed live:
    it handed back a Season 1 subtitle for a Season 2 file), while
    season_number/episode_number pins it to the actual episode. Returns the
    picked result's {"file_id", "release", "language"}, or None if nothing
    both found AND title-plausible came back."""
    import requests
    import series_info
    path = Path(video_path)
    ep_info = series_info.parse_episode_info(path.name, video_path)
    expected_title = title or (ep_info["series"] if ep_info else _guess_title(video_path))

    try:
        movie_hash = _opensubtitles_hash(path)
        if movie_hash:
            r = requests.get(f"{_OPENSUBTITLES_BASE}/subtitles",
                             params={"moviehash": movie_hash, "languages": "en"},
                             headers=_headers(api_key), timeout=timeout)
            picked = _pick_result(r, expected_title, True, _guess_year(video_path), ep_info)
            if picked:
                return picked
    except Exception as e:  # noqa: BLE001
        logger.warning("OpenSubtitles hash search failed for %s: %s", path.name, e)

    params = _text_search_params(video_path, expected_title, ep_info)
    if params is None:
        return None
    try:
        r = requests.get(f"{_OPENSUBTITLES_BASE}/subtitles", params=params,
                         headers=_headers(api_key), timeout=timeout)
        return _pick_result(r, expected_title, False, _guess_year(video_path), ep_info)
    except Exception as e:  # noqa: BLE001
        logger.warning("OpenSubtitles text search failed for %r: %s", params.get("query"), e)
        return None


def _pick_result(r, expected_title: str, prefer_hash_match: bool, year: Optional[str] = None,
                 ep_info: Optional[dict] = None) -> Optional[dict]:
    if r.status_code != 200:
        logger.warning("OpenSubtitles search HTTP %s: %s", r.status_code, r.text[:300])
        return None
    try:
        data = r.json().get("data") or []
    except Exception as e:  # noqa: BLE001
        logger.warning("OpenSubtitles search: unparseable response: %s", e)
        return None
    if not data:
        return None
    if prefer_hash_match:
        hash_matched = [d for d in data if (d.get("attributes") or {}).get("moviehash_match")]
        data = hash_matched or data
    # Always sanity-check against the title we actually searched for, hash
    # match or not (see _title_matches' docstring for why) — a result that
    # doesn't look like the same film/show is worse than no subtitle at all.
    good = [d for d in data if _is_the_one(d, expected_title, year, ep_info)]
    if not good:
        return None
    entry = good[0]
    attrs = entry.get("attributes") or {}
    files = attrs.get("files") or []
    if not files:
        return None
    return {
        "file_id": files[0].get("file_id"),
        "release": attrs.get("release") or "",
        "language": attrs.get("language") or "en",
    }


def _download(file_id, api_key: str) -> Optional[bytes]:
    import requests
    try:
        r = requests.post(f"{_OPENSUBTITLES_BASE}/download", json={"file_id": file_id},
                          headers=_headers(api_key), timeout=10)
        if r.status_code != 200:
            logger.warning("OpenSubtitles download request HTTP %s: %s", r.status_code, r.text[:300])
            return None
        info = r.json()
        link = info.get("link")
        if not link:
            logger.warning("OpenSubtitles download response had no link: %s", info)
            return None
        remaining = info.get("remaining")
        if remaining is not None:
            logger.info("OpenSubtitles: %s download(s) remaining today", remaining)
        fr = requests.get(link, timeout=15)
        if fr.status_code != 200:
            logger.warning("OpenSubtitles file fetch HTTP %s", fr.status_code)
            return None
        return fr.content
    except Exception as e:  # noqa: BLE001
        logger.warning("OpenSubtitles download failed (file_id=%r): %s", file_id, e)
        return None


# A failed search is remembered, so a programme with nothing online isn't
# searched again every time it resumes after a break (each break reloads the
# file). "No match" is kept for hours; an error only briefly, in case the
# service is just slow -- 2026-11-16 it was taking 11-18s a search, on the
# playout thread.
_MISS: dict = {}
_MISS_TTL = 12 * 3600.0
_ERROR_TTL = 600.0


# Subtitles the operator threw away. Without a note of it the next press of the
# subtitle button fetched the same wrong one again.
_REMOVED_PATH = Path(__file__).resolve().parent / "subtitle_backups" / "removed.json"


def _removed() -> dict:
    try:
        return json.loads(_REMOVED_PATH.read_text())
    except (OSError, ValueError):
        return {}


def _note_removed(video_path: str, removed: bool) -> None:
    notes, key = _removed(), os.path.abspath(video_path)
    if removed:
        notes[key] = time.strftime("%Y-%m-%d %H:%M:%S")
    elif notes.pop(key, None) is None:
        return
    try:
        _REMOVED_PATH.parent.mkdir(exist_ok=True)
        tmp = _REMOVED_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(notes, indent=1, ensure_ascii=False))
        os.replace(tmp, _REMOVED_PATH)
    except OSError:
        logger.warning("Could not note the removed subtitle for %s", video_path, exc_info=True)


def fetch_online(video_path: str, api_key: str, title: Optional[str] = None,
                 timeout: float = 10.0) -> Optional[Path]:
    """Search + download + save a .srt right next to `video_path` (same
    stem, so it's an ordinary local_sidecar() match from then on — no
    separate cache to manage). Returns the saved Path, or None on any
    failure (no match, quota exceeded, network error) — always safe to
    call, never raises."""
    if not api_key:
        return None
    if _removed().get(os.path.abspath(video_path)):
        return None
    import time as _time
    miss = _MISS.get(video_path)
    if miss is not None and _time.monotonic() < miss:
        return None
    try:
        found = _search(video_path, api_key, title=title, timeout=timeout)
        if not found or not found.get("file_id"):
            logger.info("OpenSubtitles: no (trustworthy) match for %s", Path(video_path).name)
            _MISS[video_path] = _time.monotonic() + _MISS_TTL
            return None
        content = _download(found["file_id"], api_key)
        if not content:
            return None
        out_path = Path(video_path).with_suffix(".srt")
        out_path.write_bytes(content)
        logger.info("OpenSubtitles: saved %s (release=%r)", out_path.name, found.get("release"))
        return out_path
    except Exception:  # noqa: BLE001
        logger.exception("OpenSubtitles fetch failed for %s", video_path)
        _MISS[video_path] = _time.monotonic() + _ERROR_TTL
        return None


# --------------------------------------------------------------------------- manual choice
# Everything above this line is the AUTOMATIC path, and it is deliberately
# strict: _pick_result throws away anything _title_matches doesn't recognise,
# because a wrong subtitle going out unattended is worse than none. The cost of
# that strictness is the case the operator actually hits — a film where the
# automatic pass says "no (trustworthy) match" and stops, with no way to look
# at what it rejected. The China Syndrome did exactly that on 2026-08-08.
#
# So: the same search, with the filter turned into a LABEL rather than a
# gate, and the choice handed to a human. Nothing here is ever called by
# playout or enrichment — only by an operator sitting in the Library editor.


def search_candidates(video_path: str, api_key: str, query: Optional[str] = None,
                      season: Optional[int] = None, episode: Optional[int] = None,
                      year: Optional[str] = None, limit: int = 25) -> dict:
    """Every English subtitle OpenSubtitles offers for this file, ranked as it
    ranks them (most-downloaded first), for the operator to choose from.

    `query`/`season`/`episode`/`year` override what the filename implies — the
    point of a manual search is to fix the cases where the guess is the
    problem. With none of them given this runs the identical hash-then-text
    search the automatic pass runs.

    Each result carries `plausible`: whether _is_the_one would have
    accepted it. That is the automatic pass's own verdict, shown rather than
    enforced — it's what explains "no trustworthy match" to the operator, and
    it lets them override it knowingly. Returns {results: [...], query, error?};
    never raises."""
    import requests
    import series_info
    if not api_key:
        return {"results": [], "error": "No OpenSubtitles API key set (Enrichment → Online lookup)"}
    path = Path(video_path)
    ep_info = series_info.parse_episode_info(path.name, video_path)
    expected_title = (query or "").strip() or (
        ep_info["series"] if ep_info else _guess_title(video_path))

    entries: list = []
    hash_ids: set = set()
    # The hash lookup first, exactly as the automatic pass does — when it
    # works it is the most precise thing available, and flagging those results
    # tells the operator which ones are keyed to THIS actual file.
    if not query and season is None and episode is None:
        try:
            movie_hash = _opensubtitles_hash(path)
            if movie_hash:
                r = requests.get(f"{_OPENSUBTITLES_BASE}/subtitles",
                                 params={"moviehash": movie_hash, "languages": "en"},
                                 headers=_headers(api_key), timeout=10)
                if r.status_code == 200:
                    for d in (r.json().get("data") or []):
                        entries.append(d)
                        if d.get("id"):
                            hash_ids.add(d.get("id"))
        except Exception as e:  # noqa: BLE001
            logger.warning("OpenSubtitles hash search failed for %s: %s", path.name, e)

    params = _text_search_params(video_path, expected_title, ep_info if not query else None)
    if params is None:
        params = {"languages": "en", "order_by": "download_count", "order_direction": "desc",
                  "query": expected_title}
    if query:
        params["query"] = expected_title
        params.pop("season_number", None)
        params.pop("episode_number", None)
        params.pop("year", None)
    if season is not None:
        params["season_number"] = int(season)
    if episode is not None:
        params["episode_number"] = int(episode)
    if year:
        params["year"] = str(year)
    try:
        r = requests.get(f"{_OPENSUBTITLES_BASE}/subtitles", params=params,
                         headers=_headers(api_key), timeout=10)
        if r.status_code != 200:
            logger.warning("OpenSubtitles search HTTP %s: %s", r.status_code, r.text[:300])
            return {"results": [], "query": params.get("query"),
                    "error": f"OpenSubtitles returned HTTP {r.status_code}"}
        entries.extend(r.json().get("data") or [])
    except Exception as e:  # noqa: BLE001
        logger.warning("OpenSubtitles manual search failed for %r: %s", params.get("query"), e)
        return {"results": [], "query": params.get("query"), "error": str(e)}

    out: list = []
    seen: set = set()
    for d in entries:
        attrs = d.get("attributes") or {}
        files = attrs.get("files") or []
        if not files:
            continue
        file_id = files[0].get("file_id")
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)
        fd = attrs.get("feature_details") or {}
        out.append({
            "file_id": file_id,
            "release": attrs.get("release") or files[0].get("file_name") or "",
            "language": attrs.get("language") or "en",
            "movie_name": _result_title(d),
            "year": fd.get("year"),
            "season": fd.get("season_number"),
            "episode": fd.get("episode_number"),
            "downloads": attrs.get("download_count") or 0,
            "fps": attrs.get("fps"),
            "hearing_impaired": bool(attrs.get("hearing_impaired")),
            "hash_match": bool(attrs.get("moviehash_match")) or d.get("id") in hash_ids,
            "plausible": _is_the_one(d, expected_title, year or (None if query else _guess_year(video_path)),
                                     None if query else ep_info),
        })
        if len(out) >= limit:
            break
    logger.info("OpenSubtitles: manual search for %r returned %d candidate(s)",
                params.get("query"), len(out))
    return {"results": out, "query": params.get("query"), "expected_title": expected_title}


def save_choice(video_path: str, file_id, api_key: str) -> dict:
    """Download the operator's CHOSEN subtitle and install it as this file's
    sidecar. Written to the exact-stem path ("Movie.mkv" -> "Movie.srt"), which
    local_sidecar checks before anything else — so this overrides a wrong
    generically-named .srt already sitting in the folder without having to
    delete it. Returns {path, name} or {error}."""
    if not api_key:
        return {"error": "No OpenSubtitles API key set (Enrichment → Online lookup)"}
    content = _download(file_id, api_key)
    if not content:
        return {"error": "Download failed — OpenSubtitles refused it, or the daily quota is spent"}
    try:
        out_path = Path(video_path).with_suffix(".srt")
        out_path.write_bytes(content)
    except OSError as e:
        logger.warning("Could not write subtitle for %s: %s", video_path, e)
        return {"error": f"Could not write the .srt next to the film: {e}"}
    _note_removed(video_path, False)
    logger.info("OpenSubtitles: operator chose file_id=%s -> %s", file_id, out_path.name)
    return {"path": str(out_path), "name": out_path.name}


def remove_sidecar(video_path: str) -> dict:
    """Delete whichever .srt local_sidecar is currently resolving to — the
    "this one is wrong" button. Reports the name so the caller can say what
    went, since for a generically-named subtitle in a shared folder that is
    NOT necessarily a file named after this video."""
    current = local_sidecar(video_path)
    if not current:
        return {"error": "There's no subtitle file for this one"}
    try:
        current.unlink()
    except OSError as e:
        return {"error": f"Could not delete {current.name}: {e}"}
    _note_removed(video_path, True)
    logger.info("Subtitle sidecar removed by operator: %s", current)
    return {"removed": current.name, "path": str(current)}


def describe(video_path: str) -> dict:
    """What subtitle this file would actually use right now, for the editor to
    show before anyone searches. `exact` distinguishes a sidecar named after
    this video from a generic one local_sidecar fell back to — the latter is
    the usual reason a subtitle is "wrong" (it belongs to another film in the
    same folder)."""
    current = local_sidecar(video_path)
    if not current:
        return {"sidecar": None}
    try:
        size = current.stat().st_size
    except OSError:
        size = None
    return {"sidecar": str(current), "name": current.name, "bytes": size,
            "exact": current.name == Path(video_path).with_suffix(".srt").name}


def ensure_subtitles(video_path: str, title: Optional[str] = None, allow_online: bool = True,
                     timeout: float = 10.0) -> Optional[Path]:
    """The single entry point both direct_playout.py (on-demand, 888) and
    enrichment.py (background pass) call: a local sidecar if one already
    exists (free), else an online fetch if `allow_online` and the operator
    has turned it on + set an API key (enrichment.py's "Online lookup"
    settings — shared with OMDb, one place to configure). Returns the
    subtitle Path, or None if there's genuinely nothing available."""
    local = local_sidecar(video_path)
    if local:
        return local
    if not allow_online:
        return None
    try:
        import enrichment
        cfg = enrichment.load_config()
    except Exception:  # noqa: BLE001
        return None
    api_key = (cfg.get("opensubtitles_api_key") or "").strip()
    if not cfg.get("fetch_subtitles_online") or not api_key:
        return None
    return fetch_online(video_path, api_key, title=title, timeout=timeout)
