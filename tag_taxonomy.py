"""Canonical tag taxonomy for the library classification system.

Tags reach the metadata store from several places — enrichment (OMDb genres,
filename heuristics), the folder-level source tags, and hand edits in the
Library — all of them freeform. This module maps those onto a stable canonical
set so browsing, filtering and scheduling rules key off consistent names
(no `sci-fi` vs `science fiction` vs `Sci-Fi` fragmenting one category).

It is a NORMALIZER, not a whitelist: a tag that matches no alias is still kept,
just trimmed and lower-cased, so bespoke tags (`itv_archive`, `local_news`, a
series name) survive untouched. `normalize()` is the one function everything
should route tag writes through (metadata_store.update does).
"""

from __future__ import annotations

import re
from typing import Dict, List

# Canonical category -> aliases that should fold into it. Matching is done on a
# squashed key (lower-case, alphanumerics only), so "Sci-Fi", "sci fi" and
# "science fiction" all collapse together — you don't need every casing here,
# just each genuinely distinct spelling.
CATEGORIES: Dict[str, List[str]] = {
    # Content kinds
    "film": ["film", "movie", "feature", "feature film"],
    "kids": ["kids", "children", "childrens", "for children"],
    "cartoon": ["cartoon", "cartoons", "toons"],
    # NB: local_news / national_news keep their underscore form — existing
    # rules.json (national_then_local_news) and recurring slots match these
    # exact strings, so normalization must NOT rewrite them to a hyphen.
    "news": ["news"],
    "local_news": ["local news", "local-news"],
    "national_news": ["national news", "national-news"],
    "sport": ["sport", "sports"],
    "documentary": ["documentary", "documentaries", "docu", "factual"],
    "music": ["music", "musical", "concert"],
    "variety": ["variety", "light entertainment"],
    "quiz": ["quiz", "quizzes", "game show", "gameshow"],
    "chat-show": ["chat show", "talk show", "talkshow"],
    "soap": ["soap", "soap opera", "soaps"],
    "series": ["series"],
    # Genres
    "comedy": ["comedy", "comedies", "sitcom", "sitcoms", "humour", "comic"],
    "drama": ["drama", "dramas"],
    "sci-fi": ["sci fi", "scifi", "science fiction", "sf"],
    "fantasy": ["fantasy"],
    "horror": ["horror"],
    "thriller": ["thriller", "thrillers", "suspense"],
    "action": ["action"],
    "adventure": ["adventure", "adventures"],
    "crime": ["crime", "detective", "police", "cop"],
    "mystery": ["mystery", "whodunnit", "whodunit"],
    "romance": ["romance", "romantic", "rom com", "romcom"],
    "western": ["western", "westerns"],
    "war": ["war", "military"],
    "history": ["history", "historical", "period", "biography", "biographical", "biopic"],
    "family": ["family"],
    "animation": ["animation", "animated", "anime"],
    "nature": ["nature", "wildlife"],
}


# The subset of CATEGORIES that says what a programme IS ABOUT, as opposed to
# what KIND of object it is. "film" and "series" describe the container; only a
# genre describes the content, and only a genre is worth telling the continuity
# announcer or judging "is this item actually classified yet?" by. Declared
# explicitly rather than inferred from the section comments above, so adding a
# category can't silently change what counts as classified.
GENRES = frozenset({
    "comedy", "drama", "sci-fi", "fantasy", "horror", "thriller", "action",
    "adventure", "crime", "mystery", "romance", "western", "war", "history",
    "family", "animation", "nature", "documentary", "music", "variety", "quiz",
    "chat-show", "soap", "sport", "news", "local_news", "national_news",
    "kids", "cartoon",
})


def has_genre(tags) -> bool:
    """Whether `tags` contains at least one real genre — i.e. whether this item
    has actually been classified, rather than merely carrying a series name or a
    provenance tag like "itv_archive"."""
    # Through normalize(), so a raw "sitcom" counts as the "comedy" it folds to.
    return any(normalize(t) in GENRES for t in (tags or []) if t)


def _key(s: str) -> str:
    """Squash a tag to its match key: lower-case, alphanumerics only."""
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


# alias key -> canonical, built once
_ALIAS_INDEX: Dict[str, str] = {}
for _canon, _aliases in CATEGORIES.items():
    _ALIAS_INDEX[_key(_canon)] = _canon
    for _a in _aliases:
        _ALIAS_INDEX[_key(_a)] = _canon


def canonical_categories() -> List[str]:
    """The canonical category names, in definition order (content kinds first,
    then genres) — for the tag browser to show known categories even when a
    library has nothing tagged that way yet."""
    return list(CATEGORIES.keys())


def is_canonical(tag: str) -> bool:
    return _key(tag) in {_key(c) for c in CATEGORIES}


def normalize(tag: str) -> str:
    """Fold one raw tag onto its canonical category, or return it trimmed and
    lower-cased if it matches nothing known (bespoke tags pass through)."""
    if not tag or not tag.strip():
        return ""
    hit = _ALIAS_INDEX.get(_key(tag))
    return hit if hit else tag.strip().lower()


def normalize_tags(tags: List[str]) -> List[str]:
    """Normalize a list of tags, dropping blanks and duplicates while keeping
    first-seen order."""
    out: List[str] = []
    for t in tags or []:
        n = normalize(t)
        if n and n not in out:
            out.append(n)
    return out
