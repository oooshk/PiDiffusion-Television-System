"""Offline library classifier.

Assigns canonical tags (see tag_taxonomy) from purely LOCAL signals — the
source type, filename/path keywords, and a small map of this library's staple
series to their genres — with no network at all. It's the fallback for
classification when OMDb is unavailable (invalid key / offline), and it's what
makes a bulk "classify the whole library now" pass possible.

Deliberately conservative: it only emits a tag when a signal is a confident
match, so it won't mislabel. The biggest, most reliable win is spotting
cartoons/kids content (Disney shorts, Silly Symphonies, Looney Tunes, …) and
tagging them `kids`+`cartoon`+`animation` — which also feeds the Saturday-
morning `kids` daypart so its filler pool stops starving.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

import tag_taxonomy

# Filename / path keyword -> canonical tags. Patterns are matched
# case-insensitively over "<filename> <path>". Keep each pattern specific
# enough that a false hit is unlikely.
_KEYWORD_TAGS: List[tuple] = [
    (r"silly symphon|merrie melod|looney tun|mickey mouse|donald duck|"
     r"walt disney|\bdisney\b|goofy|\bpluto\b|betty boop|popeye|"
     r"tom and jerry|woody woodpecker|\bcartoon|\btoons?\b|pixar|dreamworks|"
     r"scooby|wacky races|hanna.?barbera|animated", ["cartoon", "kids", "animation"]),
    (r"coast to coast", ["local_news", "news"]),
    (r"\bnews\b|newsroom|news at|bulletin|newsround", ["news"]),
    (r"\bweather\b|forecast", ["news"]),
    (r"\bsport\b|football|cricket|\brugby\b|wimbledon|snooker|athletics|"
     r"olympic|grandstand|match of the day|world of sport", ["sport"]),
    (r"documentar|world about us|natural world|wildlife|attenborough|"
     r"\bhorizon\b|panorama|world in action", ["documentary"]),
    (r"top of the pops|\bconcert\b|\blive aid\b|music video|the tube", ["music"]),
    (r"\bquiz\b|countdown|blockbusters|bullseye|catchphrase|"
     r"family fortunes|the price is right", ["quiz"]),
    (r"coronation street|eastenders|emmerdale|brookside|crossroads|"
     r"\bdynasty\b|\bdallas\b", ["soap", "drama"]),
]

# This library's staple SERIES -> genre tags (matched against the parsed series
# name and, as a fallback, the raw filename). Small and curated on purpose;
# extend as the library grows. Series-name tag itself is added separately.
_SERIES_GENRE: Dict[str, List[str]] = {
    "the golden girls": ["comedy"],
    "golden girls": ["comedy"],
    "hi-de-hi": ["comedy"],
    "hi de hi": ["comedy"],
    "allo allo": ["comedy"],
    "'allo 'allo": ["comedy"],
    "will & grace": ["comedy"],
    "will and grace": ["comedy"],
    "the dick emery show": ["comedy", "variety"],
    "dad's army": ["comedy"],
    "fawlty towers": ["comedy"],
    "are you being served": ["comedy"],
    "only fools and horses": ["comedy"],
    "blackadder": ["comedy"],
    "the two ronnies": ["comedy", "variety"],
    "morecambe and wise": ["comedy", "variety"],
    "better call saul": ["drama", "crime"],
    "breaking bad": ["drama", "crime"],
    "game of thrones": ["fantasy", "drama"],
    "the sopranos": ["drama", "crime"],
    "friends": ["comedy"],
    "seinfeld": ["comedy"],
    "cheers": ["comedy"],
    "frasier": ["comedy"],
}


def classify(filename: str, path: str = "", source_type: Optional[str] = None,
             source_tags: Optional[List[str]] = None,
             series: Optional[str] = None) -> List[str]:
    """Canonical tags for one item from local signals only. Never raises —
    returns [] if nothing is confident."""
    tags: List[str] = []

    st = (source_type or "").lower()
    if st in ("film", "films"):
        tags.append("film")
    if source_tags:
        tags.extend(source_tags)

    # Release-style names use dots/underscores where words go
    # ("Better.Call.Saul", "game_of_thrones") — flatten them to spaces so the
    # keyword and series matches land.
    hay = re.sub(r"[._]+", " ", f"{filename or ''} {path or ''}".lower())
    for pattern, tg in _KEYWORD_TAGS:
        if re.search(pattern, hay):
            tags.extend(tg)

    s = (series or "").strip().lower()
    for name, tg in _SERIES_GENRE.items():
        if (s and name in s) or name in hay:
            tags.extend(tg)

    return tag_taxonomy.normalize_tags(tags)


def classify_item(item: Dict[str, Any], source: Dict[str, Any],
                  meta: Optional[Dict[str, Any]] = None) -> List[str]:
    """Convenience wrapper over `classify` for a scanned item + its source
    config + (optional) existing metadata."""
    series = None
    if meta and meta.get("series"):
        series = meta.get("series")
    else:
        try:
            import series_info
            info = series_info.parse_episode_info(item.get("filename", ""), item.get("path"))
            series = info.get("series") if info else None
        except Exception:  # noqa: BLE001
            series = None
    return classify(
        filename=item.get("filename", ""),
        path=item.get("path", ""),
        source_type=source.get("type"),
        source_tags=source.get("tags"),
        series=series,
    )
