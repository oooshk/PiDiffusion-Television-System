"""YouTube search for the Downloader.

Wraps yt-dlp's search so the Downloader tab can list candidate videos and
playlists for a query before anything is fetched. Downloading itself lives in
youtube_download.py; this module only ever looks.

(It began as the search half of a period-archive agent that picked and
fetched matches automatically. That agent and the programming-profile feature
built on top of it were removed on 2026-08-08; the search is what survived,
because the Downloader had come to rely on it.)

Requires yt-dlp (already in requirements.txt); no YouTube API key needed,
since yt-dlp scrapes the results page directly.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


# YouTube's own "Playlist" search filter, as the sp= parameter its results page
# uses. `ytsearch:` only ever returns individual videos, so finding a whole
# playlist (a compilation of adverts, a full series) needs the results page
# instead. Double-encoded on purpose: the value itself is "EgIQAw%3D%3D".
_PLAYLIST_SEARCH_URL = "https://www.youtube.com/results?search_query={q}&sp=EgIQAw%253D%253D"


def list_playlist(url: str, limit: int = 500) -> Dict[str, Any]:
    """What is in a playlist, without fetching any of it: {"title", "total",
    "entries"}. `total` is YouTube's own count, which can be more than `limit`."""
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
                           "skip_download": True, "playlistend": limit}) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    entries = [e for e in (info.get("entries") or []) if e and e.get("id")
               and e.get("title") not in ("[Private video]", "[Deleted video]")]
    return {"title": info.get("title") or "", "total": info.get("playlist_count") or len(entries),
            "entries": entries}


def search_youtube(query: str, max_results: int = 5,
                   kind: str = "videos") -> List[Dict[str, Any]]:
    """Search YouTube. `kind` is "videos" (the default, and what the archive agent
    wants), "playlists", or "both".

    Every entry carries an `is_playlist` flag so callers don't have to know that
    a playlist comes back with ie_key "YoutubeTab" while a video is "Youtube".
    Playlist entries have no duration — YouTube doesn't give one in a flat
    listing, and fetching it would mean opening every playlist."""
    import yt_dlp
    import urllib.parse

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "playlistend": max_results,
    }

    def _fetch(target: str) -> List[Dict[str, Any]]:
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(target, download=False)
            return [e for e in (info.get("entries") or []) if e]
        except Exception:  # noqa: BLE001 — one half failing shouldn't lose the other
            logger.exception("YouTube search failed for %r", target)
            return []

    out: List[Dict[str, Any]] = []
    if kind in ("videos", "both"):
        for e in _fetch(f"ytsearch{max_results}:{query}"):
            e["is_playlist"] = False
            out.append(e)
    if kind in ("playlists", "both"):
        target = _PLAYLIST_SEARCH_URL.format(q=urllib.parse.quote_plus(query))
        for e in _fetch(target):
            e["is_playlist"] = True
            out.append(e)
    return out
