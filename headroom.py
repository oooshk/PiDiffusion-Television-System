"""Room in memory for the big background jobs, one at a time where there is not
enough for two.

Converting a film and listening to an advert take about a gigabyte each. On 31
December 2026, on a channel that closes at 19:26, both were running with a third
job beside them when the memory ran out, and it was the station that was stopped.
So each asks here before it starts, they take turns, and first_to_go() marks them as
what is to be stopped if it ever happens again.
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

WANTED_MB = 2300.0              # free, counting half the swap, for one more to start
_MOST_OF_IT = 0.6               # of all there is: a smaller box still does them, one at a time
_STILL_GROWING = 60.0           # seconds before a job just begun shows in the figures
_ASKED_LATELY = 120.0

_lock = threading.Lock()
_asked: Dict[str, float] = {}
_begun: Dict[str, float] = {}
_last: Optional[str] = None


def _memory() -> Dict[str, float]:
    with open("/proc/meminfo") as fh:
        return {k: int(v.split()[0]) / 1024 for k, v in (line.split(":", 1) for line in fh)}


def enough() -> bool:
    try:
        m = _memory()
        return m["MemAvailable"] + m.get("SwapFree", 0.0) / 2 >= min(WANTED_MB, m["MemTotal"] * _MOST_OF_IT)
    except (OSError, KeyError, ValueError, IndexError):
        return True                         # no telling: as it was before


def may_start(kind: str) -> bool:
    """Whether a job of this kind may begin now. Ask again later if not."""
    global _last
    with _lock:
        now = time.monotonic()
        others = [k for k in _asked if k != kind]
        _asked[kind] = now
        if any(now - at < _STILL_GROWING for k, at in _begun.items() if k != kind) or not enough():
            return False
        if _last == kind and any(now - _asked[k] < _ASKED_LATELY for k in others):
            return False                    # it has had its turn, and another is waiting
        _asked.pop(kind)
        _begun[kind], _last = now, kind
        return True


def first_to_go(cmd: List[str]) -> List[str]:
    """The command, marked as the one to stop if the memory runs out after all."""
    return ["choom", "-n", "800", "--", *cmd] if shutil.which("choom") else cmd
