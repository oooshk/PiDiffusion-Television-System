"""On-demand stack dumps of every thread, without needing root.

The station is a long-lived multi-threaded process, and the faults that matter
most here are the ones where a thread stops making progress: playout waiting
on something that never comes, or a thread pegged at 100% with nothing in the
log to say what it is doing. Both were live on 2026-08-04, and neither could
be answered from the log alone.

`py-spy` is the usual answer and it does NOT work on this process. Not because
of ptrace_scope (there is no yama LSM here) and not because /proc is
root-owned (it isn't) — but because the systemd unit grants
`AmbientCapabilities=CAP_NET_BIND_SERVICE CAP_NET_ADMIN` so the station can
bind port 80 as `pi`. The kernel refuses a ptrace whose tracer lacks
capabilities the tracee holds, so py-spy needs root, which needs a sudoers
rule. Measured: py-spy dumps an ordinary `pi` process perfectly and this one
not at all.

faulthandler sidesteps all of that: it lives INSIDE the process, so there is
nothing to authorise.

Three ways in, and the difference between the first two is worth knowing
BEFORE you need them at 3am:

  * `kill -USR1 <pid>` — the tidy one. Timestamped, reason-labelled, appended
    to DUMP_PATH. It runs as a PYTHON signal handler, so it needs the GIL:
    fine for a thread spinning in Python bytecode (measured — a thread pegged
    at 99% was still dumped in full, because the eval loop releases the GIL
    every few milliseconds), and NO USE at all against a thread wedged inside
    a C call that never gives the GIL back.
  * `kill -USR2 <pid>` — the blunt one, for exactly that case.
    faulthandler's own registration, which writes from the C signal handler
    and never asks for the GIL. No timestamp, no reason, straight to the same
    file. If USR1 produces nothing, use this.
  * automatically, before the health watchdog restarts anything (see
    direct_playout._health_restart), so the evidence survives the recovery
    that would otherwise destroy it. This is the one that matters: the CPU
    spinner of 2026-08-04 was never explained because by the time anyone
    looked, it had stopped.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import signal
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

DUMP_PATH = Path("logs/stack_dumps.txt")
# Keep the file honest rather than unbounded: these are for reading after an
# incident, and a dump is a few KB. Older ones are worth keeping — the
# 2026-08-04 spinner was only interesting compared against a healthy dump.
_MAX_BYTES = 2_000_000

_lock = threading.Lock()
_installed = False
# Held open deliberately for the life of the process — see install().
_raw_sink = None


def _trim_if_huge() -> None:
    try:
        if DUMP_PATH.exists() and DUMP_PATH.stat().st_size > _MAX_BYTES:
            keep = DUMP_PATH.read_text(errors="replace")[-_MAX_BYTES // 2:]
            DUMP_PATH.write_text("[…earlier dumps trimmed…]\n" + keep)
    except Exception:  # noqa: BLE001 — never let housekeeping cost us a dump
        pass


def dump(reason: str = "requested") -> bool:
    """Append every thread's stack to DUMP_PATH. Returns True if it wrote.

    Deliberately does its own file handling rather than holding an open handle
    for faulthandler: an fd kept for the lifetime of the process is an fd that
    can be inherited, rotated out from under us, or left pointing at a deleted
    file. Opening per dump costs nothing at the frequency these happen."""
    try:
        with _lock:
            _trim_if_huge()
            DUMP_PATH.parent.mkdir(parents=True, exist_ok=True)
            with DUMP_PATH.open("a") as fh:
                fh.write(f"\n{'=' * 72}\n{time.strftime('%Y-%m-%d %H:%M:%S')} "
                         f"pid={os.getpid()} — {reason}\n{'=' * 72}\n")
                fh.flush()
                faulthandler.dump_traceback(file=fh, all_threads=True)
                fh.flush()
        logger.info("Stack dump written to %s (%s)", DUMP_PATH, reason)
        return True
    except Exception:  # noqa: BLE001 — a diagnostic must never sink the station
        logger.exception("Could not write a stack dump")
        return False


def install() -> None:
    """Wire up SIGUSR1. Idempotent, and safe to call from a non-main thread —
    it just won't install the handler there, because Python only allows signal
    handlers on the main thread."""
    global _installed, _raw_sink
    if _installed:
        return
    try:
        signal.signal(signal.SIGUSR1, lambda *_: dump("SIGUSR1"))
        _installed = True
    except (ValueError, OSError, AttributeError) as e:
        # ValueError = not the main thread; AttributeError = no SIGUSR1 (not
        # POSIX). Neither is worth failing a start-up over.
        logger.warning("Could not arm SIGUSR1 stack dumps: %s", e)
        return
    # The GIL-proof fallback. faulthandler.register writes from the C signal
    # handler, so it answers the one question SIGUSR1 above cannot: what is a
    # thread doing when it is wedged inside a C call and never returns to the
    # interpreter. It needs a file object that stays open for the life of the
    # process — faulthandler keeps only the fd, and writing to a closed one
    # would take the station down with it.
    try:
        DUMP_PATH.parent.mkdir(parents=True, exist_ok=True)
        _raw_sink = DUMP_PATH.open("a")
        faulthandler.register(signal.SIGUSR2, file=_raw_sink, all_threads=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not arm the SIGUSR2 (GIL-proof) fallback: %s", e)
    logger.info("Stack dumps armed for pid %d -> %s. `kill -USR1 %d` for a "
                "labelled dump; `kill -USR2 %d` if that produces nothing "
                "(works even with the GIL held).",
                os.getpid(), DUMP_PATH, os.getpid(), os.getpid())
