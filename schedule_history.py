"""What each channel actually had scheduled on a given DATE.

`config/schedule.json` is a WEEK keyed by weekday name, so the moment
auto-generate rebuilds Tuesday, last Tuesday is gone. That is fine for
broadcasting — the schedule only ever needs to describe what happens next — and
useless for looking backwards, which is what catch-up needs.

So this keeps a dated copy: `config/history/<channel-id>/YYYY-MM-DD.json`, one
small file per channel per day, pruned to a retention window. The guide reads
the past from here and the present and future from the live schedule.

Two places write to it, deliberately, because either alone leaves a hole:

* auto_schedule archives a day BEFORE regenerating over it, which is the only
  moment the outgoing version still exists;
* playout archives the running order once per day when it tunes in, so a day
  that is never regenerated (or a station left running for a week) still
  accumulates history.

Both are best-effort. Losing a day of history must never cost a picture.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent
_HISTORY_DIR = _ROOT / "config" / "history"

# Serialises the read-modify-write of a day file against the two writers.
_lock = threading.RLock()

DEFAULT_RETENTION_DAYS = 7


def _channel_dir(number: Optional[int]) -> Optional[Path]:
    try:
        import channels
        c = channels.get(number)
        if not c:
            return None
        return _HISTORY_DIR / c["id"]
    except Exception:  # noqa: BLE001
        return None


def record(number: Optional[int], on: date, slots: List[Dict[str, Any]],
           retention_days: int = DEFAULT_RETENTION_DAYS) -> bool:
    """Archive `slots` as what channel `number` had on `on`.

    Overwrites an existing entry for that date: the later version is the one
    that actually aired (a day edited at noon supersedes the morning's copy).
    Empty slot lists are ignored rather than recorded — a channel with nothing
    scheduled has nothing to catch up on, and writing an empty day would mask
    a real archive from earlier."""
    if not slots:
        return False
    d = _channel_dir(number)
    if d is None:
        return False
    try:
        with _lock:
            d.mkdir(parents=True, exist_ok=True)
            payload = {"date": on.isoformat(), "recorded": datetime.now().isoformat(),
                       "slots": slots}
            tmp = d / f".{on.isoformat()}.tmp"
            tmp.write_text(json.dumps(payload, indent=1))
            tmp.replace(d / f"{on.isoformat()}.json")
        prune(number, retention_days)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not archive %s for channel %s: %s", on, number, e)
        return False


def load(number: Optional[int], on: date) -> Optional[List[Dict[str, Any]]]:
    """What channel `number` had on `on`, or None if it was not archived."""
    d = _channel_dir(number)
    if d is None:
        return None
    try:
        raw = json.loads((d / f"{on.isoformat()}.json").read_text())
        slots = raw.get("slots")
        return slots if isinstance(slots, list) else None
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("Bad history for %s on channel %s: %s", on, number, e)
        return None


def prune(number: Optional[int], retention_days: int = DEFAULT_RETENTION_DAYS) -> int:
    """Drop archives older than the retention window. Returns how many went."""
    d = _channel_dir(number)
    if d is None or not d.is_dir():
        return 0
    cutoff = date.today() - timedelta(days=max(1, int(retention_days)))
    gone = 0
    for p in d.glob("*.json"):
        try:
            if date.fromisoformat(p.stem) < cutoff:
                p.unlink()
                gone += 1
        except Exception:  # noqa: BLE001 — a file that isn't a date is not ours
            continue
    return gone


def available_dates(number: Optional[int]) -> List[date]:
    """Which dates this channel has an archive for, oldest first."""
    d = _channel_dir(number)
    if d is None or not d.is_dir():
        return []
    out = []
    for p in d.glob("*.json"):
        try:
            out.append(date.fromisoformat(p.stem))
        except Exception:  # noqa: BLE001
            continue
    return sorted(out)


def earliest(number: Optional[int]) -> Optional[date]:
    dates = available_dates(number)
    return dates[0] if dates else None
