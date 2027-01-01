"""Fuller programme synopses, for the guide's INFO card.

The library's own synopses come from OMDb's SHORT plot, capped at 400
characters, and most of the archive has none at all — British television from
the seventies and eighties is not what OMDb is for. So pressing INFO on the
guide mostly said "No synopsis for this one yet", which is the one thing a
viewer pressing INFO did not want to hear. Asked for 2026-11-16: "when i
highlight a programme and press info ... a fuller synopsis would be good".

Looked up on demand, then kept:

* An EPISODE (the sidecar knows its series, season and episode) goes to
  TVmaze: the episode's own summary, or the series' if the episode has none.
  The episode is only trusted when its name agrees with the one in our title
  (when we have one) — local numbering is often a different country's running
  order, and the wrong episode's plot is worse than the series' summary.
* Anything else — a one-off, a special, a cartoon short, a film — goes to
  Wikipedia: the article's lead, but only when the article's title really is
  this programme (close match, and not a novel or a band of the same name).

Results are cached in cache/synopses.json, keyed by series/season/episode or
by title, so a programme is looked up once however many files or airings it
has, and a definite "nothing found" is remembered for a fortnight so the
guide does not ask again every time the cursor passes. A network error is not
remembered as "nothing": that is the feed, not the programme.

One worker thread does the fetching, most-recent-first, so sweeping the
guide's cursor queues the programme you STOPPED on ahead of the twenty you
passed on the way.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_CACHE_PATH = Path("cache/synopses.json")
_MISS_SECONDS = 14 * 86400
_ERROR_SECONDS = 600
_TIMEOUT = 5
_QUEUE_MAX = 20
_UA = {"User-Agent": "PiDiffusion/1.0 (private hobby playout; programme guide)"}

# Not programmes: nothing to look up, and a search for "Closedown" would find
# something that is not this.
_NOT_PROGRAMMES = {"closedown", "close down", "startup", "start up", "adverts",
                   "advert break", "test card", "testcard", "filler", "junction"}

_lock = threading.RLock()
_cv = threading.Condition(_lock)
_cache: Optional[Dict[str, Dict[str, Any]]] = None
_queue: List[Tuple[str, Dict[str, Any]]] = []
_events: Dict[str, threading.Event] = {}
_errors: Dict[str, float] = {}
_worker: Optional[threading.Thread] = None


# --------------------------------------------------------------------- cache
def _load() -> Dict[str, Dict[str, Any]]:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(_CACHE_PATH.read_text()) or {}
        except Exception:  # noqa: BLE001 — no cache yet is an empty cache
            _cache = {}
    return _cache


def _store(key: str, entry: Dict[str, Any]) -> None:
    with _lock:
        cache = _load()
        cache[key] = entry
        try:
            _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = _CACHE_PATH.with_name(_CACHE_PATH.name + ".part")
            tmp.write_text(json.dumps(cache, indent=1, ensure_ascii=False))
            os.replace(tmp, _CACHE_PATH)
        except Exception:  # noqa: BLE001 — kept in memory even if the disk says no
            logger.warning("Synopsis cache could not be written", exc_info=True)


def _fresh(entry: Optional[Dict[str, Any]]) -> bool:
    """A hit is good for ever; a miss for a fortnight."""
    if not entry:
        return False
    if entry.get("text"):
        return True
    return time.time() - float(entry.get("checked") or 0) < _MISS_SECONDS


# ------------------------------------------------------------------ matching
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _norm(s: Optional[str]) -> str:
    s = (s or "").lower().replace("&", " and ").replace("'", "")
    s = _NON_ALNUM.sub(" ", s).strip()
    return re.sub(r"^the ", "", s)


def _similar(a: Optional[str], b: Optional[str]) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _strip_html(s: Optional[str]) -> str:
    text = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _clean_series(s: Optional[str]) -> str:
    # Some sidecars carry the series with a trailing (full-width) colon —
    # "Five Alive：" — straight off a filename.
    return (s or "").strip().strip(":：-–— ").strip()


# ------------------------------------------------------------- what it is
def describe(media: Optional[str], title: Optional[str] = None,
             sc: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Everything the INFO card and the lookup need to know about a programme,
    from its title and its sidecar. Never touches the network."""
    if sc is None:
        try:
            from playout.llm_script import sidecar
            sc = sidecar(media) or {}
        except Exception:  # noqa: BLE001
            sc = {}
    try:
        from title_utils import clean_title
        name = clean_title(title or sc.get("title") or "")
    except Exception:  # noqa: BLE001
        name = title or sc.get("title") or ""
    series = _clean_series(sc.get("series"))
    season, episode = sc.get("season"), sc.get("episode")
    try:
        season = int(season) if season not in (None, "") else None
        episode = int(episode) if episode not in (None, "") else None
    except (TypeError, ValueError):
        season = episode = None
    ep_title = ""
    if series:
        parts = re.split(r"\s*[:：]\s*|\s+[-–—]\s+", name, maxsplit=1)
        if len(parts) == 2 and _similar(parts[0], series) >= 0.8:
            ep_title = parts[1].strip(" :：-–—")
    if series and season and episode:
        key = f"ep:{_norm(series)}|{season}|{episode}"
    else:
        key = f"t:{_norm(name)}"
    return {"key": key, "title": name, "series": series, "season": season,
            "episode": episode, "episode_title": ep_title,
            "kind": (sc.get("type") or "").lower(),
            "plot": (sc.get("plot") or "").strip(),
            "tags": sc.get("tags") or [], "genres": sc.get("genres") or [],
            "year": sc.get("year"), "rating": sc.get("rating")}


def _lookupable(info: Dict[str, Any]) -> bool:
    t = _norm(info.get("series") or info.get("title"))
    return bool(t) and t not in _NOT_PROGRAMMES and len(t) >= 3


# ------------------------------------------------------------------ sources
# Wikipedia answers a quick burst of searches with 429 Too Many Requests, so
# calls to each host are spaced out. Only the worker thread fetches, so this is
# a simple last-call clock rather than anything cleverer.
_MIN_GAP = {"en.wikipedia.org": 1.5, "api.tvmaze.com": 0.6}
_last_call: Dict[str, float] = {}


def _get(url: str, params: Optional[Dict[str, Any]] = None):
    import requests
    host = urllib.parse.urlparse(url).netloc
    wait = _MIN_GAP.get(host, 0) - (time.time() - _last_call.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    _last_call[host] = time.time()
    return requests.get(url, params=params, headers=_UA, timeout=_TIMEOUT)


# What an article about a PROGRAMME says in its opening lines. "Five Alive is a
# line of fruit juice blends" is an exact title match and the wrong thing
# entirely — caught in testing, on a children's programme of the same name.
_BROADCAST_WORDS = re.compile(
    r"\b(television|tv|series|sitcom|programme|program|show|film|movie|cartoon|"
    r"animated|animation|broadcast|broadcasts|episode|episodes|serial|presenter|"
    r"presented|hosted|documentary|drama|comedy|soap opera|miniseries|special|"
    r"bbc|itv|channel 4|lwt|tvs|yorkshire television)\b", re.I)


def _query_variants(title: str) -> List[str]:
    """What to search Wikipedia for. A title off a filename can carry a
    transmission date ("Dial-A-Carol: TX: 18 12 88") or a pipe-separated
    collection name ("Looney Tunes | Bugs Bunny Meets Count Blood Count | WB
    Kids"); the programme is in there, but not as the whole string."""
    t = re.sub(r"[:\s]*\bTX\b.*$", "", title or "", flags=re.I).strip(" :-")
    out = [t] if t else []
    parts = [p.strip() for p in re.split(r"\s+\|\s+|\s+-\s+", t) if p.strip()]
    if len(parts) > 1:
        out += sorted(parts, key=len, reverse=True)[:1]
    return [q for i, q in enumerate(out) if q and q not in out[:i]]


def _tvmaze(info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    series = info["series"]
    import tv_lookup            # the same rules as the library's own notes
    show = tv_lookup.find_show(series, tv_lookup._year(str(info.get("year") or "")), f"{info.get('title') or ''} {info.get('episode_title') or ''}",
                               info.get("season"), info.get("episode"))
    if not show:
        return None
    show_text = _strip_html(show.get("summary"))
    ep: Dict[str, Any] = {}
    if info.get("season") and info.get("episode"):
        e = _get(f"https://api.tvmaze.com/shows/{show['id']}/episodebynumber",
                 {"season": info["season"], "number": info["episode"]})
        if e.ok:
            ep = e.json() or {}
    want = info.get("episode_title")
    if want and ep and _similar(ep.get("name"), want) < 0.6:
        # Numbered episode disagrees with the title we have — find it by name.
        ep = {}
        lst = _get(f"https://api.tvmaze.com/shows/{show['id']}/episodes")
        if lst.ok:
            scored = [(_similar(x.get("name"), want), x) for x in (lst.json() or [])]
            scored = [s for s in scored if s[0] >= 0.8]
            if scored:
                ep = max(scored, key=lambda s: s[0])[1]
    ep_text = _strip_html(ep.get("summary")) if ep else ""
    if not (ep_text or show_text):
        return None
    return {"text": ep_text or show_text, "source": "TVmaze",
            "scope": "episode" if ep_text else "series",
            "episode_title": (ep.get("name") or "") if ep else "",
            "series_text": show_text if ep_text else ""}


_GOOD_PARENS = ("tv", "television", "series", "show", "sitcom", "film", "cartoon",
                "programme", "program", "game show", "serial", "special", "miniseries",
                "animated", "short", "comedy", "drama")


def _wikipedia(query: str, kind: str = "") -> Optional[Dict[str, Any]]:
    r = _get("https://en.wikipedia.org/w/api.php",
             {"action": "query", "list": "search", "srsearch": query,
              "srlimit": 8, "format": "json"})
    r.raise_for_status()
    hits = [h.get("title") or "" for h in ((r.json() or {}).get("query") or {}).get("search") or []]
    best, best_score = None, 0.0
    for h in hits:
        m = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", h)
        base, paren = (m.group(1), m.group(2).lower()) if m else (h, "")
        score = _similar(base, query)
        nq, nb = _norm(query), _norm(base)
        if len(nq) >= 8 and nb.startswith(nq):
            score = max(score, 0.85)          # "The Dover Boys" -> "...at Pimento University"
        if paren:
            if any(w in paren for w in _GOOD_PARENS):
                score += 0.1
                if kind == "film" and "film" in paren:
                    score += 0.05
            else:
                score -= 0.15                 # (band), (novel), (village)...
        if score > best_score:
            best, best_score = h, score
    if not best or best_score < 0.8:
        return None
    s = _get("https://en.wikipedia.org/api/rest_v1/page/summary/"
             + urllib.parse.quote(best.replace(" ", "_"), safe=""))
    if not s.ok:
        return None
    j = s.json() or {}
    if j.get("type") == "disambiguation":
        return None
    text = (j.get("extract") or "").strip()
    if len(text) < 40:
        return None
    if not _BROADCAST_WORDS.search(text[:400]):
        logger.info("Synopsis: Wikipedia's %r doesn't read like a programme — not using it",
                    j.get("title") or best)
        return None
    return {"text": text, "source": "Wikipedia", "scope": "programme",
            "article": j.get("title") or best}


def _fetch(info: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
    """("hit", entry) / ("miss", None) / ("error", None)."""
    try:
        found = None
        if info.get("series"):
            found = _tvmaze(info)
        if not found:
            queries = _query_variants(info.get("series") or info.get("title") or "")
            if info.get("series") and info.get("title") \
                    and _norm(info["title"]) != _norm(info["series"]):
                queries += _query_variants(info["title"])
            for q in queries[:3]:
                found = _wikipedia(q, info.get("kind") or "")
                if found:
                    break
        return ("hit", found) if found else ("miss", None)
    except Exception as e:  # noqa: BLE001
        logger.info("Synopsis lookup for %r failed: %s", info.get("title"), e)
        return "error", None


# ------------------------------------------------------------------ worker
def _work() -> None:
    while True:
        with _cv:
            while not _queue:
                _cv.wait()
            key, info = _queue.pop()               # most recent first
        outcome, entry = _fetch(info)
        if outcome == "hit":
            _store(key, {**entry, "checked": time.time()})
            logger.info("Synopsis: %r from %s (%s, %d chars)", info.get("title"),
                        entry.get("source"), entry.get("scope"), len(entry.get("text") or ""))
        elif outcome == "miss":
            _store(key, {"text": "", "checked": time.time()})
            logger.info("Synopsis: nothing found for %r", info.get("title"))
        else:
            with _lock:
                _errors[key] = time.time()
        with _lock:
            ev = _events.pop(key, None)
        if ev:
            ev.set()


def _enqueue(key: str, info: Dict[str, Any]) -> threading.Event:
    global _worker
    with _cv:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work, daemon=True, name="synopsis")
            _worker.start()
        ev = _events.get(key)
        _queue[:] = [q for q in _queue if q[0] != key]
        _queue.append((key, info))
        if ev is None:
            ev = _events[key] = threading.Event()
        while len(_queue) > _QUEUE_MAX:
            old_key, _ = _queue.pop(0)
            old = _events.pop(old_key, None)
            if old:
                old.set()                          # nobody waits for ever
        _cv.notify()
        return ev


# --------------------------------------------------------------------- API
def cached(info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The cached entry for a described programme ({"text": ""} for a known
    miss), or None if it has never been looked up."""
    with _lock:
        entry = _load().get(info["key"])
    return entry if _fresh(entry) else None


def cached_text(media: Optional[str], sc: Optional[Dict[str, Any]] = None) -> str:
    """Just the cached synopsis for a file, instantly — "" if none known."""
    try:
        return (cached(describe(media, None, sc)) or {}).get("text") or ""
    except Exception:  # noqa: BLE001
        return ""


def lookup(info: Dict[str, Any], deadline: float = 0.0) -> Optional[Dict[str, Any]]:
    """The synopsis entry for a described programme, waiting up to `deadline`
    seconds for a lookup. None means "still looking" (or the feed is down)."""
    hit = cached(info)
    if hit is not None:
        return hit
    if not _lookupable(info):
        return {"text": ""}
    with _lock:
        if time.time() - _errors.get(info["key"], 0) < _ERROR_SECONDS:
            return None
    ev = _enqueue(info["key"], info)
    if deadline > 0:
        ev.wait(deadline)
    return cached(info)


def prefetch(media: Optional[str], title: Optional[str]) -> None:
    """Start looking a programme up in the background, if it needs it. Cheap
    enough to call on every cursor move: the sidecar read is the guide's
    own (already warm), and a known programme returns at once."""
    def _go():
        try:
            info = describe(media, title)
            if cached(info) is None and _lookupable(info):
                lookup(info, 0)
        except Exception:  # noqa: BLE001
            logger.debug("Synopsis prefetch failed", exc_info=True)
    threading.Thread(target=_go, daemon=True, name="synopsis-prefetch").start()
