"""What the station already has, for spotting duplicates BEFORE a download.

Two kinds of match:
  * same   — the YouTube id is already in a file name in the library or
             staging (the downloader names files "%(title)s [%(id)s]"), so it
             is that very video;
  * similar — a different upload whose title, tidied, is near-identical (the
             same programme put up by several people: three You Bet!s).

Built from the media scanner's listing of every source plus the staging
folder, and kept for a minute so a page of search results costs one pass.
"""

from __future__ import annotations

import difflib
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

_TTL_SECS = 60
SIMILAR_RATIO = 0.88
_lock = threading.Lock()
_cache: Dict[str, Any] = {"at": 0.0, "index": None}

_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")
# Words that say nothing about WHICH programme it is.
_NOISE = {"full", "episode", "ep", "hd", "hq", "remastered", "uk", "tv", "the", "a", "an", "and",
          "of", "in", "on", "with", "classic", "british", "show", "official", "video", "itv",
          "bbc", "channel", "4", "c4", "vhs", "mp4", "mkv", "avi", "1080p", "720p", "4k"}
_VIDEO_EXT = {".mp4", ".mkv", ".avi", ".webm", ".mov", ".m4v", ".mpg", ".mpeg", ".ts", ".flv", ".wmv"}


def video_id_from_url(url: str) -> Optional[str]:
    m = re.search(r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/|/live/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def norm_title(title: str) -> str:
    """Lower-case words only: no [id], extension, punctuation or filler."""
    t = unicodedata.normalize("NFKC", title or "")
    t = _ID_RE.sub(" ", t)
    t = re.sub(r"\.(mp4|mkv|avi|webm|mov|m4v|part)$", "", t, flags=re.I)
    t = t.replace("'", "").replace("’", "")
    words = [w for w in re.split(r"[^0-9a-z]+", t.lower()) if w and w not in _NOISE]
    return " ".join(words)


class Index:
    def __init__(self, entries: List[Dict[str, str]]):
        self.by_id: Dict[str, Dict[str, str]] = {}
        self.entries = entries
        self.by_word: Dict[str, List[int]] = {}
        for i, e in enumerate(entries):
            if e.get("id"):
                self.by_id.setdefault(e["id"], e)
            for w in set(e["norm"].split()):
                self.by_word.setdefault(w, []).append(i)

    def match(self, vid: Optional[str], title: Optional[str]) -> Optional[Dict[str, Any]]:
        """{'kind': 'same'|'similar', 'path', 'name'} or None."""
        if vid and vid in self.by_id:
            e = self.by_id[vid]
            return {"kind": "same", "path": e["path"], "name": e["name"]}
        n = norm_title(title or "")
        words = n.split()
        if len(words) < 2:           # one word ("Bullseye") matches half the library
            return None
        # Candidates share at least half the title's words.
        counts: Dict[int, int] = {}
        for w in set(words):
            for i in self.by_word.get(w, ()):
                counts[i] = counts.get(i, 0) + 1
        need = max(2, (len(set(words)) + 1) // 2)
        # Numbers are what tell episodes and dates apart: "Coronation Street
        # 25 Dec 1987" and "… 26 Dec 1987" are different programmes.
        nums = sorted(re.findall(r"\d+", n))
        best, best_r = None, 0.0
        for i, c in counts.items():
            if c < need:
                continue
            if sorted(re.findall(r"\d+", self.entries[i]["norm"])) != nums:
                continue
            sm = difflib.SequenceMatcher(None, n, self.entries[i]["norm"])
            if sm.real_quick_ratio() < SIMILAR_RATIO or sm.quick_ratio() < SIMILAR_RATIO:
                continue
            r = sm.ratio()
            if r > best_r:
                best, best_r = self.entries[i], r
        if best is not None and best_r >= SIMILAR_RATIO:
            return {"kind": "similar", "path": best["path"], "name": best["name"],
                    "ratio": round(best_r, 2)}
        return None


def _entry(path: str, name: str, where: str) -> Dict[str, str]:
    ids = _ID_RE.findall(name)
    return {"id": ids[-1] if ids else "", "path": path, "name": name, "where": where,
            "norm": norm_title(Path(name).stem)}


def get(media_scanner, staging_dir: Optional[Path] = None, fresh: bool = False) -> Index:
    with _lock:
        if not fresh and _cache["index"] is not None and time.time() - _cache["at"] < _TTL_SECS:
            return _cache["index"]
    entries: List[Dict[str, str]] = []
    for src in list(media_scanner.sources):
        try:
            for it in media_scanner.scan_source(src):
                name = it.get("filename") or Path(it.get("path") or "").name
                entries.append(_entry(it.get("path") or "", name, src))
        except Exception:  # noqa: BLE001 — one unreadable source isn't the rest
            continue
    if staging_dir is not None:
        try:
            for p in Path(staging_dir).iterdir():
                if p.is_file() and p.suffix.lower() in _VIDEO_EXT and not re.search(
                        r"\.(f\d+(-\d+)?|temp)\.[A-Za-z0-9]+$", p.name):
                    entries.append(_entry(str(p), p.name, "staging"))
        except OSError:
            pass
    idx = Index(entries)
    with _lock:
        _cache.update(at=time.time(), index=idx)
    return idx


def forget() -> None:
    """Drop the cached index (after a download or a move)."""
    with _lock:
        _cache.update(at=0.0, index=None)
