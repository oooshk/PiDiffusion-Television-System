"""The picture comes first: background work that can be asked to wait.

Films are decoded in software on this box, and a 1080p one leaves little over.
On 2026-12-24 a promo trailer and a subtitle sync, both started from the screen
and both at the lowest priority, took fourteen frames a second off Home Alone.
Priority alone is not enough: such a job has to stop.

run() is subprocess.run for those jobs. It watches the player's own count of
dropped frames and freezes the job (SIGSTOP, so nothing is lost) as soon as the
picture suffers, until it has been steady for a while. wait() is for work that
cannot be frozen half way, a voice line: it holds off before the start instead,
and, asked to, for as long as a heavy film is on.

no_room() is for the announcer's own lines, which are wanted at the end of what
is on and so cannot wait for ever: see continuity_tts._acquire_when_steady.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Callable, List, Optional

logger = logging.getLogger(__name__)

# Set by app.py: returns the live player, or None.
player: Optional[Callable[[], Any]] = None

SAMPLE_SECS = 3.0
# A healthy picture loses one now and then; this many a second can be seen.
DROPS_PER_SEC = 2.0
# Steady for this long before a frozen job goes on. Twice as long each time the
# job turns out to be the trouble again, so that a film is not nibbled at.
STEADY_SECS = 45.0
STEADY_MOST = 360.0
_AGAIN_SECS = 90.0
# A file just loaded, or just sought in, drops a few while it settles.
_SETTLE_SECS = 8.0
_HEAVY_PIXELS = 1400 * 1000


def _get(prop: str) -> Any:
    try:
        p = player() if player else None
        return p.mpv.get(prop) if p is not None else None
    except Exception:  # noqa: BLE001 - no answer is not a struggling picture
        return None


def heavy() -> bool:
    """A film big enough to need most of the machine is on, decoded in software."""
    try:
        if (_get("width") or 0) * (_get("height") or 0) < _HEAVY_PIXELS:
            return False
    except TypeError:
        return False
    return str(_get("hwdec-current") or "no").lower() == "no" and _get("pause") is not True


def showing() -> bool:
    """A programme or a tape is on. False in closedown, when there is no picture
    to protect; True if there is no telling."""
    try:
        p = player() if player else None
        return p is None or getattr(p, "_current_programme", None) is not None \
            or getattr(p, "_tape_playing", None) is not None
    except Exception:  # noqa: BLE001
        return True


class Watch:
    """Whether the picture is losing frames, asked every few seconds."""

    def __init__(self) -> None:
        self._last = None               # (when, path, position, frames dropped)
        self._changed = 0.0

    def struggling(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        path, at, drops = _get("path"), _get("time-pos"), _get("frame-drop-count")
        last, self._last = self._last, (now, path, at, drops)
        if not path or not isinstance(drops, (int, float)) or last is None or not isinstance(last[3], (int, float)):
            return False
        secs = now - last[0]
        moved = (at - last[2]) if isinstance(at, (int, float)) and isinstance(last[2], (int, float)) else secs
        if path != last[1] or drops < last[3] or not -1 < moved < secs * 2 + 2:
            self._changed = now
        if secs <= 0 or now - self._changed < _SETTLE_SECS:
            return False
        return (drops - last[3]) / secs >= DROPS_PER_SEC


class Hold:
    """When a job must stand still, given what the picture is doing."""

    def __init__(self) -> None:
        self.watch = Watch()
        self.held = False
        self._steady = STEADY_SECS
        self._since = 0.0               # last seen struggling
        self._resumed: Optional[float] = None

    def update(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        if self.watch.struggling(now):
            if not self.held:
                again = self._resumed is not None and now - self._resumed < _AGAIN_SECS
                self._steady = min(self._steady * 2, STEADY_MOST) if again else STEADY_SECS
            self.held, self._since = True, now
        elif self.held and now - self._since >= self._steady:
            self.held, self._resumed = False, now
        return self.held


# One pair of eyes on the picture for everybody who only needs to ask. A line
# that looked for itself would need two looks, seconds apart, every time.
_shared = Hold()
_watching = False
BIG = "a big film is on"


def start_watching() -> None:
    """Keep an eye on the picture from now on, for no_room()."""
    global _watching
    if _watching:
        return
    _watching = True

    def look() -> None:
        while True:
            try:
                _shared.update()
            except Exception:  # noqa: BLE001
                logger.debug("Picture guard: a look failed", exc_info=True)
            time.sleep(SAMPLE_SECS)
    threading.Thread(target=look, daemon=True, name="picture-watch").start()


def no_room() -> str:
    """Why a voice line should not start just now, or "" if it may. Never a
    reason unless start_watching() has been called."""
    if not _watching:
        return ""
    if heavy():
        return BIG
    return "the picture is losing frames" if _shared.held else ""


def left() -> Optional[float]:
    """Seconds left of the file that is on, or None."""
    at, whole = _get("time-pos"), _get("duration")
    if not isinstance(at, (int, float)) or not isinstance(whole, (int, float)) or whole <= 0:
        return None
    return max(0.0, whole - at)


def pinned(cmd: List[str], cores: int) -> List[str]:
    """`cmd` kept to the last `cores` processors, leaving the first for the player."""
    n = os.cpu_count() or 1
    if n <= cores or not shutil.which("taskset"):
        return cmd
    return ["taskset", "-c", ",".join(str(i) for i in range(n - cores, n))] + cmd


def run(cmd: List[str], timeout: float, what: str = "a background job",
        on_hold: Optional[Callable[[bool], None]] = None, env: Optional[dict] = None) -> subprocess.CompletedProcess:
    """subprocess.run(capture_output, text) that freezes while the picture is
    losing frames. `timeout` counts only the time it is allowed to run."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True, env=env)
    hold, used, frozen = Hold(), 0.0, False
    try:
        while True:
            began = time.monotonic()
            try:
                out, err = proc.communicate(timeout=SAMPLE_SECS)
                return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                pass
            if not frozen:
                used += time.monotonic() - began
                if used > timeout:
                    raise subprocess.TimeoutExpired(cmd, timeout)
            if hold.update() != frozen:
                frozen = hold.held
                os.killpg(proc.pid, signal.SIGSTOP if frozen else signal.SIGCONT)
                logger.info("Picture guard: %s %s", what,
                            "stopped, the picture is losing frames" if frozen else "goes on, the picture is steady")
                if on_hold:
                    on_hold(frozen)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()


def wait(what: str = "a background job", light_only: bool = False,
         stop: Optional[Callable[[], bool]] = None, on_hold: Optional[Callable[[bool], None]] = None) -> None:
    """Return once the picture is steady; with `light_only`, once no heavy film is
    on either. `stop` ends the wait early."""
    hold, told = Hold(), False
    hold.update()
    time.sleep(SAMPLE_SECS)
    try:
        while (hold.update() or (light_only and heavy())) and not (stop and stop()):
            if not told:
                told = True
                logger.info("Picture guard: %s waits, %s", what,
                            "the picture is losing frames" if hold.held else "a big film is on")
                if on_hold:
                    on_hold(True)
            time.sleep(SAMPLE_SECS)
    finally:
        if told and on_hold:
            on_hold(False)
