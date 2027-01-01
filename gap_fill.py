"""What a channel puts out when there is time to fill between programmes.

    library   anything suitable from the library, as it always was
    only      nothing but the files and folders chosen, going round
    none      no programmes: adverts, information films and idents
    cards     a news channel's own holding cards, which is what one has until it is told

Each channel's own, in gap_fill.json. Breaks are no part of this: they are as the advert
rules have them."""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)
FILE = "gap_fill.json"
VIDEO = (".mp4", ".mkv", ".avi", ".mov", ".m4v", ".mpg", ".mpeg", ".ts", ".webm", ".wmv")
WAYS = ("library", "only", "none", "cards")
MOST = 500                                  # files out of the folders chosen
_FRESH = 600.0
_lock = threading.Lock()
_found: Dict[Any, Tuple[float, List[Tuple[float, str]]]] = {}
_looking: set = set()


def _news(number: int) -> bool:
    from newsroom import desk
    return desk.on(number)


def load(number: Optional[int] = None) -> Dict[str, Any]:
    """{with, paths, usual}: `usual` is what the channel does when nobody has said."""
    import channels
    number = channels.current_number() if number is None else number
    usual, d = "library", {}
    try:
        usual = "cards" if _news(number) else "library"
        d = json.loads(Path(channels.config_path(FILE, number)).read_text())
    except (OSError, ValueError):
        pass
    d = d if isinstance(d, dict) else {}
    way = d.get("with") if d.get("with") in WAYS else usual
    if way == "cards" and usual != "cards":
        way = usual                             # it was a news channel, and is not now
    return {"with": way, "paths": [str(p) for p in d.get("paths") or [] if p], "usual": usual}


def station_name() -> str:
    import channels
    return str((channels.get(channels.current_number()) or {}).get("name") or "")


def save(asked: Dict[str, Any], number: int) -> Dict[str, Any]:
    import channels
    now = load(number)
    way = asked.get("with", now["with"])
    if way not in WAYS or way == "cards" and now["usual"] != "cards":
        raise ValueError("Choose one of the ways listed.")
    paths = now["paths"]
    if "paths" in asked:
        if not isinstance(asked["paths"], list):
            raise ValueError("That could not be understood.")
        paths = list(dict.fromkeys(str(p).strip() for p in asked["paths"] if str(p).strip()))[:50]
        for p in paths:
            if not (Path(p).is_dir() or Path(p).is_file() and p.lower().endswith(VIDEO)):
                raise ValueError(f"{Path(p).name or p} can't be found, or isn't a video or a folder.")
    if way == "only" and not paths:
        raise ValueError("Choose at least one file or folder to fill with.")
    with channels.scoped(number):
        f = Path(channels.config_write_path(FILE))
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"with": way, "paths": paths}, indent=2))
    with _lock:
        _found.clear()
    return load(number)


def _look(paths: Tuple[str, ...]) -> List[Tuple[float, str]]:
    import duration_cache
    files: List[Path] = []
    for p in map(Path, paths):
        try:
            files += [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.suffix.lower() in VIDEO and not f.name.startswith("."))
        except OSError:
            continue
    out = []
    for f in files[:MOST]:
        d = duration_cache.get_duration(str(f))
        if d and d >= 1:
            out.append((float(d), str(f)))
    return out


def pieces(number: Optional[int] = None, wait: float = 3.0) -> List[Tuple[float, str]]:
    """[(seconds, file)] the channel may fill with, in order; [] if that is not how it fills.
    A folder is walked in the background: whoever asks is waited for only as long as `wait`."""
    import channels
    number = channels.current_number() if number is None else number
    s = load(number)
    if s["with"] == "cards":
        from newsroom import studio
        paths = [str(p) for p in [studio.cards(number)] if p]
    elif s["with"] == "only":
        paths = s["paths"]
    else:
        return []
    key = tuple(paths)
    with _lock:
        at, have = _found.get(key, (0.0, []))
        start = time.monotonic() - at > _FRESH or not at
        start = start and key not in _looking
        if start:
            _looking.add(key)
    if start:
        def work():
            try:
                got = _look(key)
                with _lock:
                    _found[key] = (time.monotonic(), got)
            except Exception:  # noqa: BLE001
                logger.exception("Could not list what the channel fills with")
            finally:
                _looking.discard(key)
        t = threading.Thread(target=work, daemon=True, name="gap-fill")
        t.start()
        if not at:
            t.join(wait)
            with _lock:
                have = _found.get(key, (0.0, []))[1]
    return have


def choose(have: List[Tuple[float, str]], left: float, last: Dict[str, float]) -> Optional[Tuple[float, str]]:
    """The one that has waited longest, of those there is time for; if there is time for none,
    the shortest, which is cut when the time is up."""
    fits = [x for x in have if x[0] <= left]
    if fits:
        return min(fits, key=lambda x: last.get(x[1], 0.0))
    return min(have, default=None)
