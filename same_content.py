"""Two files, one programme.

The library holds a number of films and programmes twice: a loose copy and one
in its own folder, or the same download with and without its id in the name.
Repeat avoidance goes by file path, so to it those were two different things.
Annie and St Vincent each came up twice in a week (2026-12-24), and the same
Coast to Coast was booked for a Tuesday and the Wednesday after it.

Files are the same content when
- both are films with the same title and the same year in their names, or, where
  a name gives no year, the same title and nearly the same length (Hairspray 1988
  is not Hairspray 2007), or
- they sit in the same folder under the same name, once a download id and the
  punctuation are left out.
"""
from __future__ import annotations

import os
import re
from collections import defaultdict
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional

_ID = re.compile(r"\s*\[[\w-]{11}\]\s*$")
_YEAR = re.compile(r"(?<!\d)(19[2-9]\d|20[0-4]\d)(?!\d)")
# How far apart two copies of one film may run: end cards, PAL speed-up.
_SAME_LENGTH = 0.05
_NO_NAME = {"programme", "film", "sample", "untitled", "video"}


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", re.sub(r"^the\s+", "", str(text or "").lower()))


def _year(path: str) -> Optional[str]:
    """The year in the file's name, else in its folder's. A film called 2012 or
    1917 gives its own name, which is the same for every copy of it."""
    for part in (os.path.basename(path), os.path.basename(os.path.dirname(path))):
        found = _YEAR.findall(part)
        if found:
            return found[-1]
    return None


def _same_film(a: str, b: str, length: Callable[[str], Optional[float]]) -> bool:
    """Two files already known to share a title."""
    years = {_year(a), _year(b)}
    secs = (length(a), length(b))
    if len(years) == 1 and None not in years:
        # Title and year agree. Only a trailer or a featurette is another thing.
        return not all(secs) or abs(secs[0] - secs[1]) <= 0.25 * max(secs)
    if len(years - {None}) > 1:
        return False
    return all(secs) and abs(secs[0] - secs[1]) <= _SAME_LENGTH * max(secs)


def twins(films: Iterable[Dict[str, Any]], others: Iterable[Dict[str, Any]],
          length: Callable[[str], Optional[float]]) -> Dict[str, FrozenSet[str]]:
    """{path: the OTHER files holding the same thing}. Only paths with a twin
    are listed."""
    groups: List[List[str]] = []

    by_title: Dict[str, List[str]] = defaultdict(list)
    for m in films:
        title = _plain((m.get("metadata") or {}).get("title"))
        if title and title not in _NO_NAME and m["path"] not in by_title[title]:
            by_title[title].append(m["path"])
    for paths in by_title.values():
        while len(paths) > 1:
            first, rest = paths[0], paths[1:]
            same = [p for p in rest if _same_film(first, p, length)]
            if same:
                groups.append([first] + same)
            paths = [p for p in rest if p not in same]

    by_name: Dict[Any, List[str]] = defaultdict(list)
    for m in others:
        path = m["path"]
        name = _plain(_ID.sub("", os.path.splitext(os.path.basename(path))[0]))
        if len(name) >= 6 and path not in by_name[(os.path.dirname(path), name)]:
            by_name[(os.path.dirname(path), name)].append(path)
    groups += [paths for paths in by_name.values() if len(paths) > 1]

    out: Dict[str, set] = defaultdict(set)
    for group in groups:
        for path in group:
            out[path] |= set(group) - {path}
    return {path: frozenset(found) for path, found in out.items()}


class UsedSet(set):
    """Paths used today. Using one copy uses them all, and giving it back gives
    them all back."""

    def __init__(self, others_of: Callable[[str], Iterable[str]], items: Iterable[str] = ()):
        super().__init__()
        self._others_of = others_of
        for item in items:
            self.add(item)

    def add(self, path: str) -> None:
        super().add(path)
        self.update(self._others_of(path))

    def discard(self, path: str) -> None:
        super().discard(path)
        self.difference_update(self._others_of(path))
