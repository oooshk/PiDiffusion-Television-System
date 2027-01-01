"""Persistent media-duration cache: path -> probed duration, keyed against
file mtime/size so a replaced file re-probes. The schedule generator needs
durations for many files it never places (finding a short cartoon that fits
a junction gap; sizing an advert break) — ffprobe over the NAS costs
~100-300ms per file, so probing the same library every generation is not on.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_CACHE_PATH = Path("cache/durations.json")
_lock = threading.Lock()
_cache: Optional[dict] = None
_dirty_since_save = 0

# os.stat() has no built-in timeout, and every path here can be a NAS mount —
# when the share stalls (seen in the wild: CIFS "has not responded in 180
# seconds, reconnecting"), a bare os.stat() blocks for as long as the mount
# takes to recover. That's fatal here: get_duration() runs on the main
# playout loop, so a stalled NAS used to freeze live output station-wide
# until the mount came back. Run stat() in a worker with a hard timeout so a
# stall degrades to "use the last-known duration" instead.
_stat_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="duration-stat")
_STAT_TIMEOUT = 3.0
# Used only when nothing is cached for the path, where a timeout would hand the
# caller None rather than a slightly-stale number — see get_duration. Long
# enough for a spun-down SMB share to wake (measured: warm stats are 0.0-0.1 ms,
# so this is never paid on a healthy mount).
_STAT_TIMEOUT_COLD = 20.0


# A schedule build checks the same NAS files again and again — every filler
# search walks the whole programme pool, every break the whole advert pool — and
# each check was a fresh stat() over the network. With PiNAS Programmes (~1,600
# files) in use, a weekly rebuild spent minutes a day on it (2026-11-16). A
# file's stamp doesn't change mid-build, so a successful stat is remembered for
# a few minutes. Only get_duration and the bulk callers use this; path_state /
# path_readable still ask the mount every time, so a stall is still noticed.
_STAT_MEMO: dict = {}
_STAT_MEMO_TTL = 300.0


def memo_stat(path: str):
    """os.stat(path), remembered for a few minutes; None if it can't be read.
    Bounded like _stat_bounded, so a stalled mount can't hang the caller."""
    import time as _time
    now = _time.monotonic()
    hit = _STAT_MEMO.get(path)
    if hit is not None and now - hit[0] < _STAT_MEMO_TTL:
        return hit[1]
    st, timed_out = _stat_bounded(path)
    if timed_out:
        return None                     # don't remember a stall
    if len(_STAT_MEMO) > 50000:
        _STAT_MEMO.clear()
    _STAT_MEMO[path] = (now, st)
    return st


def _stat_bounded(path: str, timeout: float = _STAT_TIMEOUT):
    """(stat_result or None, timed_out). None+False means genuinely missing."""
    future = _stat_executor.submit(os.stat, path)
    try:
        return future.result(timeout=timeout), False
    except concurrent.futures.TimeoutError:
        return None, True
    except OSError:
        return None, False

# Flush to disk every N new probes, not on every single one — a first-time
# sweep over a big library would otherwise rewrite the file hundreds of times.
_SAVE_EVERY = 20

# A dead mount makes every file on it unreadable at the same moment, so an
# un-deduplicated "using last-known duration" warning is a flood: one line per
# file per schedule generation, thousands of them, burying the ERROR that
# actually names the fault. Warn once per path, cap the number of paths, and
# forget a path once it reads cleanly again so a LATER outage is still heard.
_warned: set = set()
_warn_suppressed = 0
_WARN_CAP = 40


def _warn_once(path: str) -> bool:
    """True if the caller should warn about `path` — once per path, and for no
    more than _WARN_CAP paths at a time."""
    global _warn_suppressed
    with _lock:
        if path in _warned:
            return False
        if len(_warned) >= _WARN_CAP:
            _warn_suppressed += 1
            if _warn_suppressed == 1:
                logger.warning(
                    "More than %d files are unreadable — suppressing further "
                    "last-known-duration warnings. A whole media source is almost "
                    "certainly unmounted; check the scanner's source errors.",
                    _WARN_CAP)
            return False
        _warned.add(path)
        return True


def _warn_clear(path: str) -> None:
    """Forget any warning already issued for `path`, so if it goes unreadable
    again later that outage gets its own line rather than being deduplicated
    against the last one. Called when a stat succeeds."""
    global _warn_suppressed
    if not _warned:
        return
    with _lock:
        _warned.discard(path)
        if not _warned:
            _warn_suppressed = 0


def _load() -> dict:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(_CACHE_PATH.read_text())
        except Exception:  # noqa: BLE001
            _cache = {}
    return _cache


def _save() -> None:
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(json.dumps(_cache))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save duration cache: %s", e)


def flush() -> None:
    """Write any unsaved probe results to disk."""
    global _dirty_since_save
    with _lock:
        if _cache is not None and _dirty_since_save:
            _save()
            _dirty_since_save = 0


def forget(path: str) -> None:
    """Drop the cached duration for `path` — for when the file at that path has
    been REPLACED by a different one (see transcode_queue, which swaps a
    converted copy into the original's place).

    Entries are stamped with mtime+size, so a replacement re-probes anyway;
    this makes the stale record gone rather than merely ignored. Getting it
    wrong in the other direction is what sizes a slot from the old file's
    length — see the 2026-11-04 collapse."""
    global _dirty_since_save
    if not path:
        return
    with _lock:
        if _cache is not None and _cache.pop(path, None) is not None:
            _save()
            _dirty_since_save = 0


def file_fingerprint(path: str) -> Optional[tuple]:
    """(size, mtime) for `path`, or None if it can't be read right now.

    The same pair this module keys its cache on, exposed because playout needs
    to answer a different question with it: "is this still the file I started
    playing?" A programme can be trimmed and REPLACED from the Library while it
    is on air (media_editor.trim), and the file swap itself succeeds — so the
    break maths, which was worked out against the old length, is what breaks.

    Bounded like every other stat here, and short: this is called on the
    playout thread between parts, where a stalled mount must degrade to "I
    can't tell" rather than hold the picture. None means exactly that, and the
    caller carries on — see DirectPlayout._media_replaced for why that is the
    safe direction to be wrong in."""
    if not path:
        return None
    st, _timed_out = _stat_bounded(path, _STAT_TIMEOUT)
    if st is None:
        return None
    return (st.st_size, int(st.st_mtime))


def path_state(path: str, timeout: float = _STAT_TIMEOUT) -> str:
    """"ok" | "missing" | "stalled" for `path` — a bounded Path.exists() that
    says WHICH kind of unavailable it found.

    Lives here because this module owns the only stat in the station that
    cannot hang. A plain Path.exists() on a stalled CIFS mount blocks for as
    long as the mount takes to recover (seen in the wild: 180 seconds), and the
    media scanner has to ask "is this source actually there?" on threads that
    must not block — the nightly rebuild and the Library UI among them.

    The three-way answer matters, and conflating the last two caused a fault of
    its own. A share whose automount has died answers ENOENT *immediately* —
    that is the 2026-11-04 signature, and it is unambiguous. A share that is
    merely BUSY answers correctly but slowly: measured on this station, a stat
    of a directory on the NAS took 2.3s while an rsync was running, against a
    3s bound. Treating that timeout as "the source is gone" had the source
    watch flapping between healthy and dead every few minutes, and would have
    had scan_source refuse to serve a perfectly good library because the NAS
    was working hard.

    So: "missing" is a fact (the path is not there). "stalled" means only "I
    could not get an answer in time", which callers should treat as a warning
    about the mount rather than as evidence about the library."""
    if not path:
        return "missing"
    st, timed_out = _stat_bounded(path, timeout)
    if st is not None:
        return "ok"
    return "stalled" if timed_out else "missing"


def path_readable(path: str, timeout: float = _STAT_TIMEOUT) -> bool:
    """Whether `path` answered a bounded stat at all. A busy-but-alive share
    counts as readable — see path_state for why that distinction matters."""
    return path_state(path, timeout) != "missing"


def get_duration(path: str, probe: bool = True, raw: bool = False) -> Optional[float]:
    """How long `path` runs ON AIR, in seconds: the file's length less any
    accepted inserted breaks (another channel's adverts left in a recording,
    which playout never plays — see inserted_breaks), and shorter again for a
    film shown at 25 frames a second (film_speed). For almost every file
    that is simply the file's length. `raw=True` is the file's own length,
    for anything working in file positions (a scan, an encode, the player).
    `probe=False` returns only what's already cached."""
    secs = _file_duration(path, probe)
    if raw or not secs:
        return secs
    try:
        import inserted_breaks
        cut = inserted_breaks.skipped_seconds(path)
    except Exception:  # noqa: BLE001 — never let this cost a duration
        cut = 0.0
    if cut:
        secs = max(1.0, secs - cut)
    import film_speed
    speed = film_speed.speed_of(path, secs)
    return secs / speed if speed != 1.0 else secs


def _file_duration(path: str, probe: bool = True) -> Optional[float]:
    """Duration of `path` in seconds — from cache when the file is unchanged,
    else probed (and cached). `probe=False` returns only what's already
    cached, for callers that must stay fast."""
    global _dirty_since_save
    if not path:
        return None
    if "/carried/" in str(path):            # news that is not made yet, as long as it will be
        from newsroom import carry
        secs = carry.planned(path)
        if secs:
            return secs
    # A clock airing is an mpv EDL pointing into a pre-built reel (see
    # playout/clock_reel.py) — ffprobe cannot read one, and its length is
    # written in it.
    if str(path).endswith(".edl"):
        from playout.clock_reel import edl_duration
        return edl_duration(str(path))
    # How long to allow the stat depends on what a timeout would COST here.
    # With a cached duration to fall back on, 3s is right: the answer is only
    # slightly stale and playout must not block. With nothing cached, the
    # fallback is None — and a None duration sizes a slot wrongly, which
    # surfaces as an overrun or a gap on air. That is worth waiting for.
    #
    # The wait is only ever paid on a sleeping NAS. Measured on this station:
    # a warm stat is 0.0-0.1 ms; the timeouts cluster overnight, in sweeps
    # where consecutive DIFFERENT files each pay it, which is disk spin-up on
    # the share rather than a network fault. The real fix is on the NAS (stop
    # the disks parking); this stops a sleeping one corrupting slot sizing in
    # the meantime.
    with _lock:
        have_cached = bool((_load() or {}).get(path))
    import time as _time
    hit = _STAT_MEMO.get(path)
    if hit is not None and hit[1] is not None and _time.monotonic() - hit[0] < _STAT_MEMO_TTL:
        st, timed_out = hit[1], False
    else:
        st, timed_out = _stat_bounded(
            path, _STAT_TIMEOUT if (have_cached or not probe) else _STAT_TIMEOUT_COLD)
        if st is not None:
            if len(_STAT_MEMO) > 50000:
                _STAT_MEMO.clear()
            _STAT_MEMO[path] = (_time.monotonic(), st)
    if st is None:
        # Two ways to get here, and the same answer serves both: the mount
        # STALLED (timed_out) or the file is not there at all (an OSError from
        # stat — which is what a share whose automount has died looks like,
        # every file on it vanishing at once). A file on a dead mount has not
        # changed; last-known is the best answer available and far better than
        # None, which callers turn into `or 0.0` and then size slots from. A
        # whole day of air was lost to that on 2026-11-04. A genuinely DELETED
        # file keeping a stale duration here is harmless: nothing schedules a
        # file the scanner cannot list.
        with _lock:
            cache = _load()
            entry = cache.get(path)
        if entry:
            if _warn_once(path):
                logger.warning(
                    "%s is not readable (%s) — using last-known duration %.1fs",
                    path, "stat() timed out, stalled mount?" if timed_out
                    else "missing; is its media source mounted?",
                    float(entry.get("seconds") or 0.0))
            return entry.get("seconds")
        if timed_out:
            logger.warning("stat() timed out on %s after %.0fs and nothing is cached — "
                           "callers will see no duration, so any slot sized from it will be wrong",
                           path, _STAT_TIMEOUT if not probe else _STAT_TIMEOUT_COLD)
        return None
    _warn_clear(path)
    stamp = f"{st.st_mtime_ns}:{st.st_size}"

    with _lock:
        cache = _load()
        entry = cache.get(path)
        if entry and entry.get("stamp") == stamp:
            return entry.get("seconds")

    if not probe:
        return None

    from playout.asset_pipeline import probe_duration
    seconds = probe_duration(path)
    with _lock:
        cache = _load()
        cache[path] = {"stamp": stamp, "seconds": seconds}
        _dirty_since_save += 1
        if _dirty_since_save >= _SAVE_EVERY:
            _save()
            _dirty_since_save = 0
    return seconds
