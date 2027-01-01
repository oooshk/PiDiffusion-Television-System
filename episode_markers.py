"""Splitting one file into several episodes, without splitting the file.

A lot of archive material arrives as one long recording holding several
episodes back to back. The station can already seek anywhere in a file and
already stops at a slot boundary, so what is missing is not playback — it is
knowing WHERE the episodes are, and being able to trust it.

The division of labour is the operator's: they say which files are
multi-episode and roughly how long an episode runs; the detector proposes the
boundaries; they review and tweak. Nothing is scheduled from a proposal —
only from a confirmed one — so a bad guess can waste a review but can never
reach air.

**Markers are stored, not new files.** Each episode is a (start, end) window
into the original path, kept in that file's existing metadata sidecar. The
alternative — a synthetic path like "file.mkv#ep2" — would have to satisfy
every exists()/stat()/probe in the system, and there are a lot of them
(_safe_exists, duration_cache, codec_cache, thumbnails, the scanner). A real
path with a window beside it keeps all of that working untouched.

The states a file moves through:

    (none)     nothing has been said about this file
    needs_scan the operator has marked it multi-episode; detection is due
    proposed   boundaries have been found and are WAITING FOR REVIEW
    confirmed  the operator has approved them; now schedulable

Only `confirmed` yields episodes to the scheduler. See `pending_review` for
the queue that stops `proposed` sitting there unnoticed for ever.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

STATE_NEEDS_SCAN = "needs_scan"
STATE_PROPOSED = "proposed"
STATE_CONFIRMED = "confirmed"

# How far either side of an expected boundary a detected break may sit and
# still be taken as that boundary, as a fraction of the episode length. A
# 25-minute episode therefore accepts a real break up to 5 minutes out, which
# is wide enough for the ragged timings of off-air recordings (trailers,
# continuity, a long cold open) and narrow enough that two adjacent episodes
# cannot claim the same break.
SNAP_TOLERANCE = 0.20
# Below this, a detected break is not evidence of anything much — silence
# alone is a quiet scene as often as it is a join.
MIN_SNAP_CONFIDENCE = 0.6


def _fmt(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def propose_episodes(duration: float, expected_minutes: float,
                     candidates: Optional[Sequence[Dict[str, Any]]] = None,
                     title_stem: str = "") -> List[Dict[str, Any]]:
    """Propose episode windows for one file.

    `duration` is the whole file, `expected_minutes` the operator's rough
    episode length, `candidates` the detector's [{time, confidence, kind}].

    The expected length decides HOW MANY episodes there are; the detector only
    decides where each join sits. That way round matters: a detector that
    finds nothing still yields a usable evenly-split proposal to tweak, and a
    detector that finds forty black frames in a dark drama cannot invent forty
    episodes.

    Every boundary records where it came from — a real detected break, or an
    even split — so the review screen can show what to look at hardest."""
    try:
        duration = float(duration or 0)
        ep_secs = float(expected_minutes or 0) * 60.0
    except (TypeError, ValueError):
        return []
    if duration <= 0 or ep_secs <= 0:
        return []

    count = int(round(duration / ep_secs))
    if count < 1:
        count = 1
    # Never propose an episode so short it cannot be one. A file 1.4x an
    # episode long is one episode with a tail, not two.
    if count > 1 and duration / count < ep_secs * 0.5:
        count = max(1, count - 1)
    if count == 1:
        return [{"index": 1, "title": title_stem or "Episode 1",
                 "start": 0.0, "end": round(duration, 1),
                 "origin": "whole file", "confidence": 1.0}]

    usable = [c for c in (candidates or [])
              if isinstance(c, dict) and c.get("time") is not None
              and float(c.get("confidence") or 0) >= MIN_SNAP_CONFIDENCE]

    # Where each join should be if the episodes were evenly spaced, then the
    # best real break near it.
    step = duration / count
    tolerance = ep_secs * SNAP_TOLERANCE
    joins: List[Dict[str, Any]] = []
    taken: set = set()
    for k in range(1, count):
        want = step * k
        best, best_score = None, None
        for c in usable:
            t = float(c["time"])
            if abs(t - want) > tolerance or round(t, 1) in taken:
                continue
            # Prefer a confident break, then a close one. Distance is scaled
            # by the tolerance so the two are comparable.
            score = float(c.get("confidence") or 0) - abs(t - want) / tolerance
            if best_score is None or score > best_score:
                best, best_score = c, score
        if best is not None:
            taken.add(round(float(best["time"]), 1))
            joins.append({"at": round(float(best["time"]), 1),
                          "origin": best.get("kind") or "detected",
                          "confidence": float(best.get("confidence") or 0)})
        else:
            joins.append({"at": round(want, 1), "origin": "even split", "confidence": 0.0})

    bounds = [0.0] + [j["at"] for j in joins] + [round(duration, 1)]
    out: List[Dict[str, Any]] = []
    for i in range(count):
        start, end = bounds[i], bounds[i + 1]
        origin = joins[i - 1]["origin"] if i > 0 else "start of file"
        conf = joins[i - 1]["confidence"] if i > 0 else 1.0
        out.append({
            "index": i + 1,
            "title": f"{title_stem} — Episode {i + 1}".strip(" —") if title_stem
                     else f"Episode {i + 1}",
            "start": round(start, 1),
            "end": round(end, 1),
            "origin": origin,
            "confidence": round(conf, 2),
        })
    return out


def validate(episodes: Sequence[Dict[str, Any]], duration: Optional[float] = None) -> List[str]:
    """Everything wrong with a set of episodes, in words the review screen can
    show. Empty list means it is safe to confirm.

    Worth being strict here: these windows become schedulable items, and a
    zero-length or overlapping one would book a slot that airs nothing or airs
    the wrong thing, which is a fault a viewer sees and an operator has to
    diagnose from the other end."""
    problems: List[str] = []
    if not episodes:
        return ["No episodes are marked."]
    last_end = None
    for i, ep in enumerate(episodes, 1):
        try:
            start, end = float(ep.get("start")), float(ep.get("end"))
        except (TypeError, ValueError):
            problems.append(f"Episode {i} has no usable start/end.")
            continue
        if end <= start:
            problems.append(f"Episode {i} ends at or before it starts ({_fmt(start)}–{_fmt(end)}).")
        elif end - start < 60:
            problems.append(f"Episode {i} is only {int(end - start)}s long — too short to be one.")
        if start < 0:
            problems.append(f"Episode {i} starts before the file does.")
        if duration and end > float(duration) + 1:
            problems.append(f"Episode {i} ends at {_fmt(end)}, past the end of the file "
                            f"({_fmt(duration)}).")
        if last_end is not None and start < last_end - 1:
            problems.append(f"Episode {i} starts at {_fmt(start)}, before episode {i - 1} "
                            f"ended ({_fmt(last_end)}) — they overlap.")
        last_end = end
    return problems


def episodes_of(meta: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The CONFIRMED episodes of a file, or [] — the only ones anything
    schedulable should ever see. A proposal is not an answer."""
    meta = meta or {}
    block = meta.get("multi_episode") or {}
    if block.get("state") != STATE_CONFIRMED:
        return []
    return list(meta.get("episodes") or [])


def state_of(meta: Optional[Dict[str, Any]]) -> Optional[str]:
    return ((meta or {}).get("multi_episode") or {}).get("state")


# --- the filing system -----------------------------------------------------
# A proposal nobody reviews is worse than no proposal: the file looks handled
# and quietly never airs. So the outstanding ones are countable, and the count
# is what the UI puts a number on.

# The queue is read by a badge that polls, and answering it means parsing
# every sidecar — 2246 of them here, 1.4s of file I/O and JSON. Every 30
# seconds, for ever, on the box that is also decoding live video. This session
# has already fixed two faults caused by exactly that sort of background load,
# so the answer is cached and the cache is dropped the moment anything changes
# it. Nothing here is time-sensitive: a scan that finished is still finished a
# minute later, and every operator action invalidates immediately.
_CACHE_TTL = 90.0
_cache: Dict[str, Any] = {"at": 0.0, "rows": None, "root": None}


def invalidate() -> None:
    """Forget the cached queue — called whenever a file's episode state
    changes, so the badge reflects an action at once rather than in a minute."""
    _cache["rows"] = None


def pending_reviews(root_dir: str = "metadata", force: bool = False,
                    include_windows: bool = False) -> List[Dict[str, Any]]:
    """Every file waiting for something — a scan, or a review — newest marked
    first. Reads the sidecar mirror directly rather than the scanner, so it
    works with the shares unplugged; nothing here needs the media itself.

    Returns rows shaped for the review screen: which file, which state, how
    many episodes are proposed, and how many of those are guesses rather than
    detected joins — because those are the ones worth looking at hardest.

    `include_windows` adds each proposal's actual episode windows under
    "windows". Off by default and asked for only by the review panel: the badge
    polls this same queue every few seconds and has no use for them, and a
    seven-episode proposal per row would be shipped over and over for a number
    the browser draws in one character."""
    import json
    import time
    from pathlib import Path

    # The cache always holds the rows WITH their windows, and a caller that
    # didn't ask for them gets copies without. It used to be keyed on
    # include_windows instead, so the badge poll (no windows, every few
    # seconds) and the review panel (windows) kept evicting each other, and
    # opening the panel always paid for a cold walk of every sidecar — about
    # 28 seconds over the share, for a queue that was usually empty.
    def _shaped(rows):
        if include_windows:
            return rows
        return [{k: v for k, v in r.items() if k != "windows"} for r in rows]

    if (not force and _cache["rows"] is not None and _cache["root"] == root_dir
            and time.time() - _cache["at"] < _CACHE_TTL):
        return _shaped(_cache["rows"])

    out: List[Dict[str, Any]] = []
    try:
        base = Path(root_dir)
        if not base.exists():
            return []
        for sidecar in base.rglob("*.json"):
            try:
                meta = json.loads(sidecar.read_text())
            except Exception:  # noqa: BLE001 — a corrupt sidecar isn't the queue's problem
                continue
            block = (meta or {}).get("multi_episode") or {}
            state = block.get("state")
            if state not in (STATE_NEEDS_SCAN, STATE_PROPOSED):
                continue
            eps = list((meta or {}).get("episodes") or [])
            guesses = sum(1 for e in eps if (e.get("origin") or "") == "even split")
            row = {
                "sidecar": str(sidecar),
                "source": block.get("source"),
                "path": block.get("path") or meta.get("path"),
                "title": meta.get("title") or Path(str(block.get("path") or sidecar)).stem,
                "state": state,
                "expected_minutes": block.get("expected_minutes"),
                "episodes": len(eps),
                "guessed_joins": guesses,
                "marked_at": block.get("marked_at"),
                "detected_at": block.get("detected_at"),
            }
            row["windows"] = eps
            out.append(row)
    except Exception:  # noqa: BLE001
        logger.exception("Could not read the episode review queue")
    out.sort(key=lambda r: (r["state"] != STATE_PROPOSED, r.get("marked_at") or ""))
    _cache.update(at=time.time(), rows=out, root=root_dir)
    return _shaped(out)


def pending_count(root_dir: str = "metadata") -> Dict[str, int]:
    """{"needs_scan": n, "proposed": n} — for the badge, without shipping the
    whole queue to the browser on every poll."""
    rows = pending_reviews(root_dir)
    return {
        STATE_NEEDS_SCAN: sum(1 for r in rows if r["state"] == STATE_NEEDS_SCAN),
        STATE_PROPOSED: sum(1 for r in rows if r["state"] == STATE_PROPOSED),
    }
