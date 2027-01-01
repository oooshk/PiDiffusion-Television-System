"""Title/thumbnail display helpers shared by the scheduler and playout engine.

The rest of this module (slot resolution, programme-junction/evening-promo
plan markers, build_day_plan/build_day_running_order) was the old HLS
engine's plan-builder — dead since direct_playout.py became the only playout
engine (see the 2026-07-16 "one engine" simplification). Nothing outside this
file called it any more (grep-verified), so it was deleted; only these three
still-used utilities remain, kept under their original import path
(`playout.schedule_builder`) so callers didn't need to change.

NB: this file's clean_title() strips scene-release junk ("S01E02.720p.x264")
from local filenames — a different job from title_utils.clean_title(), which
un-mangles yt-dlp's filename-safe glyph substitutes in downloaded titles.
Same name, different modules, don't mix them up.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

_TITLE_NOISE = re.compile(
    r"\b(720p|1080p|2160p|480p|4k|brrip|bdrip|webrip|web-dl|hdtv|x264|x265|h264|h\.264|"
    r"hevc|xvid|divx|aac\d?|ac3|dd5|dts|bluray|dvdrip|repack|proper|remux|"
    r"eng|multi|subs?|juggs|etrg|rarbg|yify|c4tv)\b.*", re.I)


def clean_title(name: str) -> str:
    """Turn a release-tag filename into a tidy on-screen title."""
    name = re.sub(r"\.(mkv|mp4|avi|m4v|mov|webm|wmv|flv)$", "", name, flags=re.I)
    name = name.replace(".", " ").replace("_", " ")
    name = _TITLE_NOISE.sub("", name)              # cut at the first release tag
    name = re.sub(r"[\[(].*$", "", name)           # drop [..]/(..) groups
    name = re.sub(r"\b(19|20)\d{2}\b.*$", "", name)  # cut at a year
    name = " ".join(name.split()).strip(" -")
    return name or "Programme"


# Leading rip/track numbering ("02 - Rose Red...") — display noise, but kept
# out of clean_title itself so existing metadata sidecar defaults (created
# from clean_title) still compare equal to it in display_title() below.
_LEADING_NUM_RE = re.compile(r"^\d{1,3}\s*[-. ]\s*(?=\D)")


def display_title(sources: dict, src_path: str, filename: str = "") -> str:
    """The best on-screen/spoken title for a media file — what promo cards,
    break bumpers and continuity announcements should show. In order:
    a Library-edited metadata title (anything differing from the automatic
    filename-derived default, so user edits always win); a "Series: Episode
    Title" built from a parseable episode filename; otherwise the tidied
    filename with any leading rip number stripped."""
    fn = filename or Path(src_path or "").name
    auto = clean_title(fn)
    if src_path:
        try:
            from metadata_store import MetadataStore, find_source_for_path  # lazy: avoid import cycles
            found = find_source_for_path(sources or {}, src_path)
            if found:
                meta = MetadataStore().load(found[0], found[1], src_path) or {}
                meta_title = (meta.get("title") or "").strip()
                if meta_title and meta_title != auto:
                    return meta_title
        except Exception as e:  # noqa: BLE001
            logger.debug("display_title metadata lookup failed for %s: %s", src_path, e)
    try:
        from series_info import parse_episode_info  # lazy: avoid import cycles
        ep = parse_episode_info(fn)
        if not ep and src_path:
            # Series name may live in the folder, not the filename
            # ("Game Of Thrones (2011) Season 1.../S01E06 A Golden Crown.mkv")
            parent = clean_title(Path(src_path).parent.name)
            if parent and parent != "Programme":
                ep = parse_episode_info(f"{parent} {fn}")
    except Exception:  # noqa: BLE001
        ep = None
    if ep:
        return f"{ep['series']}: {ep['episode_title']}" if ep.get("episode_title") else ep["series"]
    return _LEADING_NUM_RE.sub("", auto).strip() or auto


def _thumbnail_for(scanner, src_path: str) -> str:
    """Best-effort poster image for the promo card — the programme's
    existing Library thumbnail, generated on the spot if it doesn't exist
    yet. Empty string (not None, to keep the packed marker field-count
    stable) if anything about the lookup fails."""
    if not src_path:
        return ""
    try:
        from metadata_store import MetadataStore, find_source_for_path
        found = find_source_for_path(getattr(scanner, "sources", {}), src_path)
        if not found:
            return ""
        source_name, source_root = found
        return MetadataStore().ensure_thumbnail(source_name, source_root, src_path) or ""
    except Exception as e:  # noqa: BLE001
        logger.debug("Could not resolve thumbnail for %s: %s", src_path, e)
        return ""
