"""What the station has put out lately, so a rebuild doesn't pick it again.

The generator already avoids repeating a title within a day, and avoids
repeating an EPISODE within the week it is building. Neither survives a
rebuild, and neither covers films at all — `_already_aired_this_week` returns
False for anything non-episodic on the reasoning that a standalone film may
legitimately repeat. Rebuild a few times over a few days and the same film can
therefore come round again and again, which is exactly what a viewer notices.

This is the missing piece: a small persistent record of when each file was
last scheduled, kept across rebuilds, so "don't use anything from the last N
days" becomes answerable.

Kept per channel (`config/recent_airings.json` for the default station, and
`config/channels/<id>/recent_airings.json` for the rest) — gitignored, and
disposable: delete it and the station simply forgets, which is a reasonable
way to say "start again".
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, Optional, Set

logger = logging.getLogger(__name__)

_DEFAULT_PATH = Path(__file__).resolve().parent / "config" / "recent_airings.json"
_lock = threading.Lock()
_cache: Optional[Dict[str, float]] = None
# Which channel's file `_cache` was parsed from. A channel change MOVES the
# file rather than touching it, so an mtime check would never notice — the same
# reason station_identity compares its path as well.
_cache_path: Optional[str] = None


def _path() -> Path:
    """This channel's record, resolved per CALL — never captured at import.

    What one station put out is no reason for another not to. Box-wide, Channel A's
    airings suppressed Channel B's picks and Channel B's suppressed Channel A's,
    which on two channels sharing a film library is most of the library.

    Deliberately the WRITE path for reading too, against the usual
    reads-fall-back rule: this is not a setting a channel inherits until it
    overrides one, it is a LOG of what that channel has aired. A new channel
    has aired nothing, and reading the default channel's log would tell it the
    opposite — the strongest possible claim, about programmes it has never
    shown."""
    try:
        import channels
        return Path(channels.config_write_path("recent_airings.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _DEFAULT_PATH

# Anything older than this is dropped on write. Well past any sensible
# avoid-window, so the file cannot grow without bound as a library churns.
_KEEP_DAYS = 400


def _load() -> Dict[str, float]:
    """This channel's record. Re-read whenever the resolved path changes, so a
    channel switch cannot leave one station answering out of another's cache."""
    global _cache, _cache_path
    p = _path()
    if _cache is None or _cache_path != str(p):
        try:
            raw = json.loads(p.read_text())
            _cache = {str(k): float(v) for k, v in (raw or {}).items()}
        except FileNotFoundError:
            _cache = {}
        except Exception:  # noqa: BLE001 — a corrupt file must not stop a build
            logger.warning("Could not read %s — starting a fresh record", p)
            _cache = {}
        _cache_path = str(p)
    return _cache


def _save() -> None:
    # Written back to the file the cache was PARSED FROM, not to a freshly
    # resolved one: every caller holds the lock across _load() then _save(),
    # so this is the channel whose record is in hand. Re-resolving here would
    # let a channel change between the two write one station's airings into
    # another's file.
    if _cache is None or _cache_path is None:
        return
    p = Path(_cache_path)
    cutoff = time.time() - _KEEP_DAYS * 86400
    pruned = {k: v for k, v in _cache.items() if v >= cutoff}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(pruned, indent=1, sort_keys=True))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save the recent-airings record: %s", e)


def reread() -> None:
    """Forget what is in memory: the file was put back to an earlier state."""
    global _cache
    with _lock:
        _cache = None


def mark(paths: Iterable[str], when: Optional[float] = None) -> None:
    """Record that these files are scheduled. Called once per build with
    everything that was placed, rather than per pick, so a build that is
    abandoned part-way doesn't leave the record claiming things aired."""
    ts = time.time() if when is None else float(when)
    with _lock:
        rec = _load()
        for p in paths:
            if p:
                rec[str(p)] = ts
        _save()


def recent(days: float) -> Set[str]:
    """Paths scheduled within the last `days`. Empty when `days` is 0 or less,
    which is how the feature is switched off."""
    if not days or days <= 0:
        return set()
    cutoff = time.time() - float(days) * 86400
    with _lock:
        return {p for p, ts in _load().items() if ts >= cutoff}


def last_seen(path: str) -> Optional[float]:
    with _lock:
        return _load().get(str(path))


def forget_all() -> int:
    """Drop the whole record — "treat everything as unseen". Returns how many
    entries went, so the caller can say."""
    global _cache
    with _lock:
        n = len(_load())
        _cache = {}
        _save()
    return n
