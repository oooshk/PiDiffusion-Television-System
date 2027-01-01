"""Programme reminders: "tell me when this starts", set from the guide.

A set-top box's reminder, not a recording: OK on a programme that has not
started yet asks to confirm, and then the box says so on screen a minute
before it starts, and again AT the start with a choice of switching to it or
not (see DirectPlayout._reminder_tick). Box-wide, like the guide that sets
them, and kept in its own file so a reminder survives a restart.

Keyed by channel and scheduled start: that is what identifies a slot on the
guide, and it is what the guide hands back when OK is pressed.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_PATH = Path(__file__).resolve().parent / "config" / "reminders.json"
_lock = threading.Lock()

# How long after its start a reminder is still worth keeping: one that fires
# while the box is off or busy is dropped once the programme is well under way.
STALE_AFTER = timedelta(minutes=10)


def _read() -> List[Dict[str, Any]]:
    try:
        raw = json.loads(_PATH.read_text())
        return [r for r in raw if isinstance(r, dict) and r.get("start")] \
            if isinstance(raw, list) else []
    except FileNotFoundError:
        return []
    except Exception as e:  # noqa: BLE001
        logger.warning("reminders.json unreadable (%s) — treating as empty", e)
        return []


def _write(items: List[Dict[str, Any]]) -> None:
    tmp = _PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, indent=2))
    os.replace(tmp, _PATH)


def _when(r: Dict[str, Any]) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(r["start"])
    except (KeyError, TypeError, ValueError):
        return None


def _same(r: Dict[str, Any], channel: Any, start: str) -> bool:
    return str(r.get("channel")) == str(channel) and r.get("start") == start


def all_reminders(now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Every reminder still worth having, soonest first. Prunes the rest."""
    now = now or datetime.now()
    with _lock:
        items = _read()
        keep = [r for r in items if (_when(r) or now) + STALE_AFTER > now]
        if len(keep) != len(items):
            _write(keep)
    return sorted(keep, key=lambda r: r["start"])


def find(channel: Any, start: Optional[str]) -> Optional[Dict[str, Any]]:
    if channel is None or not start:
        return None
    return next((r for r in all_reminders() if _same(r, channel, start)), None)


def add(channel: Any, start: str, end: Optional[str], title: str) -> Dict[str, Any]:
    if channel is None or not start:
        return {"error": "Nothing to remind about"}
    when = _when({"start": start})
    if when is None:
        return {"error": "That programme has no start time"}
    if when <= datetime.now():
        return {"error": f"{title or 'That'} has already started"}
    item = {"channel": int(channel), "start": start, "end": end,
            "title": title or "", "warned": False, "set_at": datetime.now().isoformat()}
    with _lock:
        items = [r for r in _read() if not _same(r, channel, start)]
        items.append(item)
        _write(items)
    logger.info("Reminder set: %r on channel %s at %s", title, channel, start)
    return {"status": "set", "reminder": item}


def remove(channel: Any, start: str) -> Dict[str, Any]:
    with _lock:
        items = _read()
        keep = [r for r in items if not _same(r, channel, start)]
        if len(keep) == len(items):
            return {"status": "none"}
        _write(keep)
    logger.info("Reminder cancelled: channel %s at %s", channel, start)
    return {"status": "cancelled"}


def mark_warned(channel: Any, start: str) -> None:
    with _lock:
        items = _read()
        for r in items:
            if _same(r, channel, start):
                r["warned"] = True
        _write(items)
