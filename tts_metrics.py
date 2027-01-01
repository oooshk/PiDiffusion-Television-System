"""Where the synthesiser's time actually goes.

WHY THIS EXISTS. Continuity voice-overs go missing and junctions sit on a
blank holder, and both have one cause: a cold Kokoro synthesis costs 45-90s on
this Pi and synthesis is process-wide serial (see continuity_tts). The log
already said *that* much. What it could not say was WHICH lines were being
synthesised cold, who asked for them, and whether the result was ever actually
spoken — so "58% of cold syntheses are never aired" was a number with no names
attached to it, and nothing to aim a fix at.

Every resolution of a line to audio now writes one record here:

    hit   — the line was already in cache/tts; cost nothing
    cold  — it was not, and the synthesiser ran (seconds recorded)
    drop  — it was not, and the deadline refused it (this is a silent junction)
    fail  — the synthesiser ran and returned nothing

Each carries the cache KEY (so the same line resolved twice is recognisable
across hours and processes), the slot it was for, the thread that asked — the
priming threads are named, so `thread` names the primer — and whether the
caller was on the air-critical path or speculative.

That is enough to answer the two questions that matter, after the fact, from
one file: `waste_report()` finds cold syntheses whose key was never resolved
again (work done for nothing), and `summary()` counts what the junctions
actually paid. Both are pure reads of the log — nothing here is on the
critical path except `record`, which is an append of one short line.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_LOG_PATH = Path("logs/tts_events.jsonl")
# Rotate at a few MB. One record is ~200 bytes and the station resolves a few
# hundred lines a day, so this is weeks of history — long enough to answer
# "does the overnight pass actually help?" by comparing two weeks.
_MAX_BYTES = 4_000_000

_lock = threading.Lock()


def record(event: str, *, key: str = "", slot: str = "", text: str = "",
           seconds: Optional[float] = None, priority: Optional[int] = None,
           queued: Optional[int] = None, **extra: Any) -> None:
    """Append one synthesis event. Never raises — instrumentation that can
    break playout is worse than no instrumentation."""
    try:
        rec: Dict[str, Any] = {
            "t": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "ev": event,
            "key": key,
            "slot": slot or "",
            "thread": threading.current_thread().name,
        }
        if seconds is not None:
            rec["secs"] = round(float(seconds), 1)
        if priority is not None:
            rec["prio"] = int(priority)
        if queued is not None:
            rec["queued"] = int(queued)
        if text:
            rec["text"] = text[:120]
        rec.update(extra)
        line = json.dumps(rec, ensure_ascii=False)
        with _lock:
            _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            try:
                if _LOG_PATH.exists() and _LOG_PATH.stat().st_size > _MAX_BYTES:
                    os.replace(_LOG_PATH, _LOG_PATH.with_suffix(".jsonl.1"))
            except OSError:
                pass
            with open(_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:  # noqa: BLE001
        logger.debug("Could not record a TTS event", exc_info=True)


def prime_use(kind: str, *, hit: bool, key: str = "", want: str = "") -> None:
    """A junction asked a primed STORE for something it had pre-built.

    Separate from the cache events above because a store hit never touches TTS
    at all — the finished clip is reused — so a prime that lands correctly is
    invisible to `record`. Without this, a primer that stores under a key the
    junction never asks for looks identical to one that was never needed."""
    record("prime-hit" if hit else "prime-miss", key=key, slot=kind, want=(want or "")[:80])


def _read(path: Path) -> List[dict]:
    out: List[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def events(include_rotated: bool = True) -> List[dict]:
    """Every record we still hold, oldest first."""
    out: List[dict] = []
    if include_rotated:
        out.extend(_read(_LOG_PATH.with_suffix(".jsonl.1")))
    out.extend(_read(_LOG_PATH))
    return out


def _since(evs: List[dict], hours: float) -> List[dict]:
    if hours <= 0:
        return evs
    cut = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - hours * 3600))
    return [e for e in evs if (e.get("t") or "") >= cut]


def summary(hours: float = 24.0) -> Dict[str, Any]:
    """What the synthesiser did, and what it cost, over the last `hours`."""
    evs = _since(events(), hours)
    kinds: Dict[str, int] = {}
    cold_secs = 0.0
    by_slot: Dict[str, Dict[str, int]] = {}
    by_thread: Dict[str, int] = {}
    for e in evs:
        ev = e.get("ev") or "?"
        kinds[ev] = kinds.get(ev, 0) + 1
        slot = e.get("slot") or "?"
        by_slot.setdefault(slot, {}).setdefault(ev, 0)
        by_slot[slot][ev] += 1
        if ev == "cold":
            cold_secs += float(e.get("secs") or 0.0)
            by_thread[e.get("thread") or "?"] = by_thread.get(e.get("thread") or "?", 0) + 1
    return {
        "hours": hours,
        "counts": kinds,
        "cold_minutes": round(cold_secs / 60.0, 1),
        "by_slot": by_slot,
        "cold_by_thread": dict(sorted(by_thread.items(), key=lambda kv: -kv[1])),
    }


def waste_report(hours: float = 24.0) -> Dict[str, Any]:
    """Cold syntheses whose line was never resolved again.

    A line is "used" when any LATER event resolves the same cache key — a hit
    at a junction, or another primer finding it already there. A cold synthesis
    with no such successor was minutes of a scarce serial resource spent on
    something nobody ever heard."""
    evs = _since(events(), hours)
    seen_after: Dict[str, int] = {}
    for e in evs:
        k = e.get("key")
        if k and e.get("ev") in ("hit", "cold", "drop"):
            seen_after[k] = seen_after.get(k, 0) + 1
    wasted, used = [], 0
    for i, e in enumerate(evs):
        if e.get("ev") != "cold":
            continue
        k = e.get("key")
        later = any(x.get("key") == k and x.get("ev") in ("hit", "cold")
                    for x in evs[i + 1:])
        if later:
            used += 1
        else:
            wasted.append({"t": e.get("t"), "slot": e.get("slot"),
                           "thread": e.get("thread"), "secs": e.get("secs"),
                           "text": e.get("text")})
    total = used + len(wasted)
    return {
        "hours": hours,
        "cold_total": total,
        "cold_used": used,
        "cold_wasted": len(wasted),
        "wasted_pct": round(100.0 * len(wasted) / total, 1) if total else 0.0,
        "wasted_minutes": round(sum(float(w.get("secs") or 0) for w in wasted) / 60.0, 1),
        "wasted": wasted[-60:],
    }
