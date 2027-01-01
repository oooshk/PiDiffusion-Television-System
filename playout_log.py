"""Structured playout event log — what actually aired and when (blueprint
section 4.8: "Playout log of events... advert minutes per hour, rule
violations"). Appends newline-delimited JSON, trimmed to stay bounded.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

_LOG_PATH = Path("logs/playout_events.jsonl")
_MAX_BYTES = 2 * 1024 * 1024  # trim once the log passes this size
_TRIM_KEEP_LINES = 2000


def log_event(kind: str, title: str, duration_seconds: float = 0.0, text: str = None,
              path: str = None, aired_seconds: float = None, context: str = None,
              ts: float = None, channel: int = None) -> None:
    """Append one playout event: an asset going on air. `text`, if given
    (voice-over events), is the full spoken line — so it can be reviewed
    later without having to listen to the audio.

    `path` is the LIBRARY file behind what aired (not a rendered copy), so the
    as-run log can open it for editing or switch it off. `aired_seconds` is how
    long it was really on screen, next to its own `duration`: a clip cut short
    shows up as the gap between the two. `context` says where in the running
    order it went out ("break", "junction", "gap fill", ...). `ts` is when it
    STARTED, for entries written once the clip has finished."""
    entry = {"ts": ts if ts is not None else time.time(), "kind": kind, "title": title,
              "duration": round(duration_seconds, 1)}
    if text:
        entry["text"] = text
    if path:
        entry["path"] = path
    if aired_seconds is not None:
        entry["aired"] = round(aired_seconds, 1)
    if context:
        entry["context"] = context
    if channel is not None:
        entry["channel"] = channel
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(_LOG_PATH, "a") as f:
            f.write(json.dumps(entry) + "\n")
        if _LOG_PATH.stat().st_size > _MAX_BYTES:
            _trim()
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not write playout event log: %s", e)


def _trim() -> None:
    try:
        lines = _LOG_PATH.read_text().strip().splitlines()
        _LOG_PATH.write_text("\n".join(lines[-_TRIM_KEEP_LINES:]) + "\n")
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not trim playout event log: %s", e)


def _read_all() -> List[Dict[str, Any]]:
    if not _LOG_PATH.exists():
        return []
    events = []
    try:
        for line in _LOG_PATH.read_text().strip().splitlines():
            try:
                events.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        return []
    return events


def read_recent_events(limit: int = 50) -> List[Dict[str, Any]]:
    """Most recent events, newest first."""
    events = _read_all()[-limit:]
    events.reverse()
    return events


def events_between(start: float, end: float, context: str = None) -> List[Dict[str, Any]]:
    """Events aired in [start, end), oldest first, optionally of one context
    ("gap fill"). Cheap: no per-file lookups, unlike the analytics report."""
    return [e for e in _read_all()
            if start <= (e.get("ts") or 0) < end
            and (context is None or e.get("context") == context)]


def advert_minutes_by_hour(hours_back: int = 24) -> Dict[str, float]:
    """{"2026-07-01 19:00": 4.2, ...} minutes of advert-kind content aired
    per hour, over the last `hours_back` hours."""
    cutoff = time.time() - hours_back * 3600
    totals: Dict[str, float] = {}
    for e in _read_all():
        if e.get("ts", 0) < cutoff or e.get("kind") != "advert":
            continue
        bucket = time.strftime("%Y-%m-%d %H:00", time.localtime(e["ts"]))
        totals[bucket] = totals.get(bucket, 0.0) + e.get("duration", 0.0) / 60.0
    return dict(sorted(totals.items()))
