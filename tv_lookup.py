"""Which television programme a file is, from TVmaze (free, no key).

OMDb is a film catalogue. Asked for old British television by name it answers
with a remake or a namesake: the 1981 Bergerac got the notes of the 2025 one, and
the regional news, Coast to Coast, those of a sketch show (28 Dec 2026). TVmaze
knows a programme's country and the years it ran, so it can be told apart from
its namesakes, and it gives the IMDb number, by which OMDb can then be asked for
the certificate of that very programme.

A wrong answer is read out on air and a blank one is not, so nothing is guessed.
The title has to be the same, and then it is taken only if
  * it is British and was on in the file's year or, with no year, before 2000, or
  * the file itself proves it: it carries the name of one of the episodes, or
    comes from a fourth or later season that the programme did have.
If two still fit, neither is used. A file or folder marked US or UK ("Queer as
Folk US") is only ever a programme from there.
"""
from __future__ import annotations

import html
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_API = "https://api.tvmaze.com"
_UA = {"User-Agent": "PiDiffusion/1.0 (private hobby playout; programme guide)"}
_GAP = 0.6                      # they allow 20 requests in 10 seconds
_KEEP_SECONDS = 86400
PERIOD_ENDS = 1999              # the station is one of the eighties and nineties
_LATE_SEASON = 4                # few namesakes ran as long

_lock = threading.Lock()
_last = 0.0
_memo: Dict[str, Tuple[float, Any]] = {}

_TYPES = {"animation": "animation", "game show": "quiz", "variety": "variety", "talk show": "chat-show",
          "documentary": "documentary", "news": "news", "sports": "sport", "panel show": "quiz"}
_GENRES = {"children": "kids", "science-fiction": "sci-fi", "comedy": "comedy", "drama": "drama",
           "fantasy": "fantasy", "horror": "horror", "thriller": "thriller", "action": "action",
           "adventure": "adventure", "crime": "crime", "mystery": "mystery", "romance": "romance",
           "western": "western", "war": "war", "history": "history", "family": "family",
           "music": "music", "nature": "nature", "sports": "sport"}

# About the making or showing of it, which is no use to an announcer: "ran on
# BBC1 between 1980 and 1985" is the last thing to be read out on a rival channel.
_ABOUT_THE_SHOW = re.compile(
    r"\b(?:BBC\w*|ITV\w*|LWT|HBO|NBC|CBS|ABC|Netflix|Channel (?:4|5|Four|Five)|Thames|Granada|Yorkshire Television|"
    r"(?:19|20)\d\d(?:s|\u2013\d\d)?|broadcasts?|broadcasted|air(?:s|ed|ing)|premiered?|television (?:series|sitcom|programme|show)|"
    r"TV (?:series|show|programme)|produced|created by|written by|directed by|episodes?|seasons?|network|"
    r"the (?:show|series|programme|program)|sitcom|spin-?off|remake|reboot|revival|reimagined|based (?:up)?on|award|ratings|original(?:ly)?)\b", re.I)
_SENTENCES = re.compile(r"(?<!\bMr\.)(?<!\bMrs\.)(?<!\bDr\.)(?<!\bSt\.)(?<=[a-z0-9)\"'][.!?])\s*(?=[A-Z\"'\u201c\u2018])")
# Leans on the sentence before it, so it cannot open the notes.
_LEANS = re.compile(r"(?:It|He|She|They|This|These|Those|Its|Their|His|Her|Since|However|Also|Then|There|Initially|Later|"
                    r"Correct|Each|Both|Other)\b")
_MADE_IN = re.compile(r"(?<![A-Za-z])(USA?|UK)(?![A-Za-z])")


def _get(path: str, **params: Any) -> Any:
    """The answer, or None for "no such thing". Raises if there was none."""
    global _last
    key = path + repr(sorted(params.items()))
    with _lock:                 # one at a time, spaced out, and each thing asked once a day
        kept = _memo.get(key)
        if kept and time.time() - kept[0] < _KEEP_SECONDS:
            return kept[1]
        import requests
        wait = _GAP - (time.time() - _last)
        if wait > 0:
            time.sleep(wait)
        try:
            r = requests.get(_API + path, params=params, headers=_UA, timeout=8)
        finally:
            _last = time.time()
        if r.status_code == 404:
            answer = None
        else:
            r.raise_for_status()
            answer = r.json()
        if len(_memo) > 600:
            _memo.clear()
        _memo[key] = (time.time(), answer)
        return answer


def _year(date: Optional[str]) -> Optional[int]:
    return int(date[:4]) if re.match(r"\d{4}", date or "") else None


def _country(show: Dict[str, Any]) -> str:
    where = show.get("network") or show.get("webChannel") or {}
    return (where.get("country") or {}).get("code") or ""


def _on_in(show: Dict[str, Any], year: int) -> bool:
    """Whether it was running in `year`: a year's grace at either end."""
    began, ended = _year(show.get("premiered")), _year(show.get("ended"))
    return bool(began) and began - 1 <= year and (not ended or year <= ended + 1)


def _squash(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _proved(show: Dict[str, Any], title: str, filename: str,
            season: Optional[int], episode: Optional[int]) -> bool:
    """Whether the file can only be an episode of this programme."""
    rest = _squash(re.sub(r"\[[^\]]*\]", " ", filename)).replace(_squash(title), "", 1)
    for ep in _get(f"/shows/{show['id']}/episodes") or []:
        name = _squash(re.sub(r"\(\d+\)\s*$", "", ep.get("name") or ""))
        if len(name) >= 6 and not re.fullmatch(r"(?:episode|part|series|week|show)\w{0,6}", name) and name in rest:
            return True
        if (season or 0) >= _LATE_SEASON and (ep.get("season"), ep.get("number")) == (season, episode):
            return True
    return False


def find_show(title: str, year: Optional[int] = None, filename: str = "",
              season: Optional[int] = None, episode: Optional[int] = None,
              folder: str = "") -> Optional[Dict[str, Any]]:
    """TVmaze's entry for the programme, or None if there is any doubt. Raises if
    TVmaze did not answer."""
    from enrichment import _title_fit
    if not title:
        return None
    same = [r["show"] for r in _get("/search/shows", q=title) or []
            if _title_fit(title, (r.get("show") or {}).get("name") or "") == 2]
    marked = _MADE_IN.search(folder) or _MADE_IN.search(re.sub(r"\[[^\]]*\]", " ", filename))
    made_in = {"UK": "GB"}.get(marked.group(1), "US") if marked and not _MADE_IN.search(title) else ""
    if made_in:
        same = [s for s in same if _country(s) == made_in]
    if year:
        same = [s for s in same if not s.get("premiered") or _on_in(s, year)]
    ours = [s for s in same if _country(s) == (made_in or "GB") and (year or made_in or (_year(s.get("premiered")) or 0) <= PERIOD_ENDS)]
    if len(ours) != 1:
        ours = [s for s in ours or same if _proved(s, title, filename, season, episode)]
    if len(ours) != 1:
        logger.info("TVmaze has no certain match for %r (%s): %d of that name", title, year or "no year", len(same))
        return None
    return ours[0]


def notes(summary: Optional[str], most: int = 400) -> str:
    """What the programme is about, without who made it and when it was shown."""
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", summary or ""))).strip()
    kept: List[str] = []
    for sentence in _SENTENCES.split(text):
        if not kept and (_LEANS.match(sentence) or not sentence[:1].isupper()):
            continue
        if sentence.count("(") != sentence.count(")"):      # cut in the middle of something
            continue
        if sentence and not _ABOUT_THE_SHOW.search(sentence) and len(" ".join(kept + [sentence])) <= most:
            kept.append(sentence.strip())
    out = " ".join(kept)
    return out if len(out) >= 25 else ""


def facts(show: Dict[str, Any]) -> Dict[str, Any]:
    """{"plot", "tags", "imdb"}, each only if there is something to say."""
    tags = [_TYPES.get((show.get("type") or "").lower())]
    tags += [_GENRES.get((g or "").lower()) for g in show.get("genres") or []]
    began, ended = _year(show.get("premiered")), _year(show.get("ended"))
    out = {"years": [began, ended or began] if began and (ended or show.get("status") == "Ended") else None,
           "plot": notes(show.get("summary")), "tags": list(dict.fromkeys(t for t in tags if t)),
           "imdb": (show.get("externals") or {}).get("imdb")}
    return {k: v for k, v in out.items() if v}
