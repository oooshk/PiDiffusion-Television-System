"""Convert library files this machine cannot actually play into ones it can.

WHY THIS EXISTS. The Pi 4's hardware video decoder is 8-bit only. A 10-bit
file (`yuv420p10le` — "10bit"/"HDR" in release names) therefore falls back to
software decoding, and 1080p HEVC in software is far beyond this board:
measured on air 2026-11-11, *Who Framed Roger Rabbit* (1080p 10-bit HEVC) had
mpv at 273% CPU dropping **20 frames per second** out of 23.976 — about 83% of
every frame discarded, which is what the operator saw as bad stuttering. The
NAS was innocent (5806s of the file was already buffered); the board simply
cannot decode that format in real time.

So each such file is re-encoded ONCE, here, into 8-bit H.264 — which this Pi
plays comfortably — and the schedule refuses to place one until that has
happened (see needs_transcode, used by schedule_generator). The alternative,
letting them air and stutter, is what we are fixing.

Pacing is the whole design. A transcode is a heavy, hours-long job on a board
that is simultaneously broadcasting, so it runs:

  * one at a time, `nice`d, with a thread cap — the picture gets priority;
  * only when the machine is QUIET — either inside the overnight window (the
    station is in closedown and nobody is watching) or when the load average is
    below a threshold;
  * never started while a junction is building (the same `busy_when` hook
    subtitle_queue uses).

Off by default. A faster machine has no use for any of this, which is why it
is a switch in the settings panel rather than something that just happens.

IT IS DONE IN PIECES of two minutes, each kept beside the film as it is finished,
and joined at the end. Until 2026-12-28 a film was one long run, and a restart of
the station threw it away: Roger Rabbit was begun eleven times in some weeks and
never finished. Now a restart costs the piece in hand.

By day it goes on slowly, on one processor at the lowest priority, and stops only
if the picture loses frames or a big film is on. In closedown it has three.

BE BLUNT ABOUT THE COST: the bottleneck is DECODING the 10-bit source, which
this board does at roughly 4 fps. A 100-minute film is therefore the best part
of a working day of Pi time, and the queue is an overnight-for-a-fortnight job,
not an afternoon's. It is still the right trade — it is paid once per file, and
the alternative is that the file is unwatchable every time it airs.

Nothing is destroyed: the original is renamed aside (see `keep_originals`)
rather than deleted, and the transcode takes its exact path, so every
path-keyed thing in the station — the schedule's `media`, duration_cache,
recent_airings, series progress — stays valid with nothing to migrate.
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import headroom

logger = logging.getLogger(__name__)

_ROOM_LOOK = 15.0       # seconds between asking whether there is room in memory

_CONFIG_PATH = Path("config/transcode_config.json")
_STATUS_PATH = Path("config/transcode_status.json")


def _config_path() -> Path:
    """The station's conversion settings. ONE file for the whole station.

    These used to be per channel, like most settings. But conversion works on
    the one library both channels share, and the background worker has no
    channel of its own, so it read whichever channel was ON AIR. With Channel A set
    on and Channel B left off, every switch to Channel B cancelled the
    conversion in progress (2026-12-07 18:08, 12-09 01:28, 12-11 10:44: Who
    Framed Roger Rabbit each time, after up to 14 hours of work), and the
    queue sat on that one film for days."""
    return _CONFIG_PATH


def _write_config_path() -> Path:
    """Where a change is saved: the same single station-wide file."""
    return _CONFIG_PATH


def _hour(value, default: int) -> int:
    """A time-of-day HOUR from whatever the operator actually typed.

    The field asks for an hour (0-23), but "23:00" is the natural thing to
    enter for an overnight window and a number box strips the colon to 2300.
    That is exactly what happened here: 2300 and 700 were stored, then taken
    `% 24` further down, silently turning the operator's 23:00-07:00 into
    20:00-04:00 — settings that looked like they had not been remembered
    because what came back was not what went in.

    So anything above 23 is read as HHMM and its hour taken; the result is
    clamped rather than wrapped, because wrapping is what made the original
    wrong answer look plausible."""
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        return default
    if v > 23:
        v //= 100          # 2300 -> 23, 700 -> 7
    return max(0, min(23, v))

# Suffix the outgoing original is parked under. Deliberately not a video
# extension: media_scanner picks files by extension, so the kept original is
# invisible to the library rather than showing up as a duplicate of the film
# that just replaced it.
_ORIGINAL_SUFFIX = ".pre-transcode"

_DEFAULTS = {
    "enabled": False,
    # Bit depth this machine can play without falling back to software. The
    # Pi 4's decoder is 8-bit; a board with a 10-bit decoder can raise this to
    # 10 and the queue empties itself.
    "max_bit_depth": 8,
    # Also convert 8-bit HEVC? Off by default: 8-bit HEVC decodes in hardware
    # here, so converting it would be hours of work for no gain. On a board
    # with no HEVC decoding at all, turn this on.
    "convert_hevc": False,
    # --- when it is allowed to run -------------------------------------
    # Overnight window (24h clock). A conversion may START inside it whatever
    # the load. Once running it goes on until it is done, standing aside only
    # for a picture that needs the machine: see _in_the_way.
    "night_start_hour": 1,
    "night_end_hour": 6,
    # Outside that window, only run when the 1-minute load average is below
    # this. 4 cores, and the picture alone can want three of them, so the
    # default is conservative.
    "max_load": 1.5,
    # Confine the queue to the overnight window by default. A conversion that
    # starts in a daytime lull runs for HOURS afterwards, straight through
    # whatever the station takes on next — which is how a quiet moment on
    # 2026-11-13 turned into an unresponsive machine once a heavy programme
    # came on air. Overnight the station is in closedown and there is nothing
    # to starve. Turn it on to use idle time as well.
    "run_when_idle": False,
    # Carry on while programmes are on, slowly: one processor, and stopping only
    # if the picture suffers. Takes the place of run_when_idle and max_load.
    "slow_by_day": True,
    # --- how hard it may push ------------------------------------------
    "threads": 2,
    # ...and with the station closed down and nothing to protect.
    "threads_closed": 3,
    "nice": 15,
    "check_interval_minutes": 20,
    # Files to ffprobe per pass while working out what the library contains —
    # see warm_probe. ~200ms each over the share, so this is seconds of work,
    # and it only happens under the same low-load gate as a conversion.
    "probe_budget": 200,
    # ffmpeg quality knob for libx264 (lower = better, bigger).
    "crf": 20,
    "preset": "veryfast",
    # Cap the output height; downscaling a 1080p source to 720p both speeds the
    # encode and costs nothing visible on a CRT. 0 = keep the source size.
    "max_height": 0,
    # Keep the original alongside (renamed, invisible to the scanner) rather
    # than deleting it. Space on the ReadyNAS is cheap; an irreplaceable rip
    # is not.
    "keep_originals": True,
    # Time budget as a multiple of the file's own duration — see _timeout_for.
    "realtime_factor": 20,
    "timeout_floor_minutes": 60,
}

_STATUS_DEFAULTS = {
    "running": False,
    "current": None,
    "current_started": None,
    "last_done": None,
    "last_done_at": None,
    "last_error": None,
    "completed": 0,
    "last_rate": None,
    # {path: tries in a row that got nowhere}. A finished piece clears it. See
    # _MAX_ATTEMPTS.
    "attempts": {},
    # {path: [pieces done, pieces in all]} of films under way.
    "pieces": {},
    # {path: times it ran and FAILED}. Unlike attempts, a restart or being
    # switched off does not count. See _MAX_FAILURES.
    "failures": {},
}

# A file that has got nowhere this many times goes behind the rest, and further
# back each time, so one stubborn file cannot hold up every other one.
_MAX_ATTEMPTS = 2
# One that has genuinely failed this often is left alone and listed in the
# panel's status ("given_up") rather than costing hours again every few nights.
_MAX_FAILURES = 3

_wake_event = threading.Event()
# One at a time, for ever. Two transcodes on four cores would take the picture
# down with them, and the backlog is not served faster by starting both.
_worker_lock = threading.Lock()

# Same bound and the same reasoning as subtitle_queue's: a junction that never
# finishes must not park the queue for the life of the process.
_BUSY_YIELD_MAX_SECS = 180.0


# --------------------------------------------------------------- config/status
def load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        data = json.loads(_config_path().read_text())
        for k in _DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    # Normalise on the way OUT as well as in, so a file already carrying the
    # old out-of-range values reads back as the hours the operator meant
    # rather than needing to be re-entered.
    cfg["night_start_hour"] = _hour(cfg.get("night_start_hour"),
                                    _DEFAULTS["night_start_hour"])
    cfg["night_end_hour"] = _hour(cfg.get("night_end_hour"),
                                  _DEFAULTS["night_end_hour"])
    return cfg


def save_config(patch: dict) -> dict:
    cfg = load_config()
    for k, v in (patch or {}).items():
        if k in _DEFAULTS:
            cfg[k] = v
    cfg["night_start_hour"] = _hour(cfg.get("night_start_hour"),
                                    _DEFAULTS["night_start_hour"])
    cfg["night_end_hour"] = _hour(cfg.get("night_end_hour"),
                                  _DEFAULTS["night_end_hour"])
    try:
        p = _write_config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, indent=2))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save transcode config: %s", e)
    # Turning it on should start work now, not at the end of the current sleep.
    _wake_event.set()
    return cfg


def load_status() -> dict:
    st = dict(_STATUS_DEFAULTS)
    try:
        data = json.loads(_STATUS_PATH.read_text())
        for k in _STATUS_DEFAULTS:
            if k in data:
                st[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return st


def _save_status(patch: dict) -> dict:
    st = load_status()
    st.update(patch)
    try:
        _STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _STATUS_PATH.write_text(json.dumps(st, indent=2))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save transcode status: %s", e)
    return st


# ------------------------------------------------------------- what needs work
def needs_transcode(path: str, probe: bool = True, cfg: Optional[dict] = None) -> bool:
    """Whether `path` is a format this machine can't play properly yet.

    False for anything we can't read a verdict on. That direction is
    deliberate: an unprobeable file (a NAS blip) must not vanish from the
    schedule, exactly as codec_cache.is_copy_ready treats an unknown codec as
    usable. The cost of being wrong this way is one stuttery airing; the cost of
    the other way is a schedule that silently empties whenever the share
    hiccups — which is precisely the failure of 2026-11-04.
    """
    if not path:
        return False
    cfg = cfg or load_config()
    try:
        import codec_cache
        depth = codec_cache.bit_depth(path, probe=probe)
        if depth is not None and depth > int(cfg.get("max_bit_depth", 8)):
            return True
        if cfg.get("convert_hevc"):
            codec = codec_cache.get_video_codec(path, probe=probe)
            if codec in ("hevc", "h265"):
                return True
    except Exception:  # noqa: BLE001 — never let a probe failure drop a file
        logger.debug("Transcode check failed for %s", path, exc_info=True)
    return False


def _library_paths() -> List[str]:
    """Every programme/film file the scheduler could draw on.

    Interstitials (idents, adverts, bumpers) are deliberately out of scope:
    they are seconds long, already normalised through the asset pipeline, and
    not where a decode problem shows up."""
    out: List[str] = []
    try:
        from media_scanner import MediaScanner
        import channels
        scanner = MediaScanner(str(channels.config_path("media_sources.json")))
        for name, src in scanner.sources.items():
            if not src.get("enabled", True):
                continue
            if (src.get("type") or "").lower() not in ("film", "films", "program",
                                                       "programs", "programme"):
                continue
            for m in scanner.scan_source(name):
                p = m.get("path")
                if p:
                    out.append(p)
    except Exception:  # noqa: BLE001
        logger.exception("Transcode: could not list the library")
    return out


def unclassified(paths: Optional[List[str]] = None) -> List[str]:
    """Library files we have no bit-depth verdict for yet.

    Every cached codec record written before pixel formats were stored lacks
    the key entirely — 1616 of them on this station the day this was added — so
    without a warming pass `candidates()` would report an empty queue for a
    library full of unplayable files, and the whole facility would look like it
    was working while doing nothing at all."""
    import codec_cache
    out = []
    for p in (paths if paths is not None else _library_paths()):
        if codec_cache.get_pixel_format(p, probe=False) is None:
            out.append(p)
    return out


def warm_probe(limit: int = 200, cfg: Optional[dict] = None) -> int:
    """Probe up to `limit` unclassified files, returning how many were read.

    Bounded per pass for the same reason the schedule generator budgets its
    duration probes: ffprobe over the share is ~100-300ms a file, and a
    thousand of them in one go is a stall, not a scan. Called from the worker
    under the same low-load/overnight gate as a transcode, so the sweep itself
    never competes with the picture."""
    todo = unclassified()
    if not todo:
        return 0
    import codec_cache
    done = 0
    for p in todo[:max(1, int(limit))]:
        try:
            codec_cache.get_pixel_format(p, probe=True)
            done += 1
        except Exception:  # noqa: BLE001 — one bad file must not stop the sweep
            logger.debug("Transcode: could not probe %s", p, exc_info=True)
    try:
        codec_cache.flush()
    except Exception:  # noqa: BLE001
        pass
    if done:
        logger.info("Transcode: classified %d file(s), %d still to check",
                    done, max(0, len(todo) - done))
    return done


def candidates(cfg: Optional[dict] = None, limit: int = 0) -> List[Dict[str, Any]]:
    """Files needing conversion, SHORTEST FIRST.

    Shortest-first because the backlog is measured in days: finishing four
    half-hour episodes tonight puts four programmes back on air, where starting
    the three-hour epic puts none back and may not even finish before the
    station wakes up.

    Durations come from the cache without probing — this runs on the settings
    panel's status call, and must not touch the NAS a thousand times to render
    a number. A file with no cached duration sorts last rather than forcing a
    probe."""
    cfg = cfg or load_config()
    import duration_cache
    out = []
    for p in _library_paths():
        # probe=False: the status endpoint must stay fast. The worker probes
        # properly when it actually picks a file up (see run_once).
        if not needs_transcode(p, probe=False, cfg=cfg):
            continue
        secs = duration_cache.get_duration(p, probe=False)
        out.append({"path": p, "seconds": secs or 0.0,
                    "unknown_duration": secs is None})
    out.sort(key=lambda d: (d["unknown_duration"], d["seconds"]))
    return out[:limit] if limit else out


# ------------------------------------------------------------------ gating
def _in_night_window(cfg: dict, now: Optional[datetime] = None) -> bool:
    """Inside the overnight window? Handles a window that wraps midnight
    (23 -> 6), which is the normal shape of one."""
    now = now or datetime.now()
    try:
        start = int(cfg.get("night_start_hour", 1)) % 24
        end = int(cfg.get("night_end_hour", 6)) % 24
    except (TypeError, ValueError):
        return False
    h = now.hour
    if start == end:
        return False
    if start < end:
        return start <= h < end
    return h >= start or h < end      # wraps midnight


def _load_average() -> Optional[float]:
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return None


def may_run_now(cfg: Optional[dict] = None, now: Optional[datetime] = None) -> tuple:
    """(allowed, why) — whether a transcode may START right now.

    Two independent permissions, which is exactly the operator's brief ("when
    the load is low enough or overnight"): the overnight window ignores load
    because the station is in closedown, and outside it the load average is the
    gate."""
    cfg = cfg or load_config()
    if not cfg.get("enabled", False):
        return False, "disabled in settings"
    if _in_night_window(cfg, now):
        return True, "overnight window"
    if cfg.get("slow_by_day"):
        return True, "slowly, while programmes are on"
    if not cfg.get("run_when_idle", True):
        return False, "outside the overnight window"
    la = _load_average()
    if la is None:
        return False, "load average unavailable"
    cap = float(cfg.get("max_load", 1.5))
    if la < cap:
        return True, f"load {la:.2f} is below {cap:.2f}"
    return False, f"load {la:.2f} is above {cap:.2f}"


class _OtherWork:
    """How many processors everything EXCEPT the conversion is using.

    Not the load average: that counts the conversion itself, whose decoder alone
    has a dozen threads waiting. From 2026-12-23 it was paused for "load 3.2"
    within a minute of every start, on a machine doing nothing else, and no film
    was finished."""
    _OVER = 6                           # samples, five seconds apart

    def __init__(self, pid: int) -> None:
        self._pid, self._last, self._seen = pid, None, []

    def _read(self) -> tuple:
        with open("/proc/stat") as fh:
            t = [int(x) for x in fh.readline().split()[1:9]]
        with open(f"/proc/{self._pid}/stat") as fh:
            own = fh.read().rsplit(")", 1)[1].split()
        return sum(t), sum(t) - t[3] - t[4], int(own[11]) + int(own[12])

    def cores(self) -> Optional[float]:
        """Averaged over the last half minute; None until there is enough to go on."""
        now, last = self._read(), self._last
        self._last = now
        if last is None or now[0] <= last[0]:
            return None
        used = (now[1] - last[1]) - (now[2] - last[2])
        self._seen = (self._seen + [max(0.0, used / (now[0] - last[0]) * (os.cpu_count() or 1))])[-self._OVER:]
        return sum(self._seen) / len(self._seen) if len(self._seen) >= 3 else None


_BIG = "a big film is on"
_AFTER_BIG = 15.0           # by day, seconds to wait once one is over: most are adverts of half a minute
_CLOSED_AFTER = 600.0       # seconds with nothing on before it counts as closed down: a long break is four minutes


def _in_the_way(picture, others: Optional[float], room: float) -> Optional[str]:
    """Why a conversion must stand aside for what is on screen, or None. With
    nothing on air it never has to: the other overnight work shares the machine."""
    import picture_guard
    struggling = picture.struggling()   # asked every time, it compares with the last
    if not picture_guard.showing():
        return None
    if struggling:
        return "the picture is losing frames"
    if picture_guard.heavy():
        return _BIG
    if others is not None and others > room:
        return f"the station is using {others:.1f} processors"
    return None


def _wait_while_busy(busy_when: Optional[Callable[[], bool]],
                     stop_when: Optional[Callable[[], bool]] = None) -> None:
    """Hold off STARTING a transcode while a junction is building.

    As in subtitle_queue, this never interrupts a job already running."""
    if not busy_when:
        return
    waited = 0.0
    while waited < _BUSY_YIELD_MAX_SECS:
        try:
            if not busy_when():
                if waited:
                    logger.info("Transcode: stood aside for %.0fs while the station was busy",
                                waited)
                return
        except Exception:  # noqa: BLE001
            return
        if stop_when and stop_when():
            return
        time.sleep(2.0)
        waited += 2.0
    logger.info("Transcode: station has been busy for %.0fs — starting anyway", waited)


def _timeout_for(seconds: float, cfg: dict) -> int:
    """Seconds of work to allow a part of a film this long, never below the floor.
    Generous, for one processor by day: it is there for a run that is stuck."""
    floor = int(cfg.get("timeout_floor_minutes", 60)) * 60
    return max(floor, int(seconds * float(cfg.get("realtime_factor", 20)) * 4))


# --------------------------------------------------------------- the transcode
def _verify(out_path: Path, source_seconds: float, cfg: dict, sound: bool = False) -> Optional[str]:
    """None if `out_path` is a sound replacement, else why it isn't.

    This is the gate that stands between a bad encode and a destroyed original,
    so it checks the three things that actually go wrong: the file is there and
    not a stub, it really is 8-bit H.264 now, and it is the same LENGTH as what
    went in — a truncated encode (killed by a timeout, out of disk) is the
    failure most likely to look fine at a glance."""
    if not out_path.exists() or out_path.stat().st_size < 100_000:
        return "output missing or too small"
    try:
        from playout.asset_pipeline import _probe_av, probe_duration
        vcodec, acodec, _r, _c, pix = _probe_av(out_path)
    except Exception as e:  # noqa: BLE001
        return f"could not probe the output ({e})"
    if vcodec != "h264":
        return f"output is {vcodec!r}, not h264"
    if sound and not acodec:
        return "output has no sound"
    if pix and "10" in pix:
        return f"output is still {pix}"
    if source_seconds > 0:
        try:
            got = float(probe_duration(out_path) or 0)
        except Exception:  # noqa: BLE001
            got = 0.0
        # 2% or 10s, whichever is larger — container rounding and a dropped
        # final frame are normal; a truncated encode is not.
        tol = max(10.0, source_seconds * 0.02)
        if abs(got - source_seconds) > tol:
            return f"output is {got:.0f}s against the source's {source_seconds:.0f}s"
    return None


_PIECE_SECONDS = 120.0
_HDR = {"smpte2084", "arib-std-b67"}
# HDR shown as if it were ordinary video is grey and washed out.
_TO_SDR = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=mobius:desat=0,"
           "zscale=t=bt709:m=bt709:r=tv")


def _shape(src: Path) -> Optional[Dict[str, Any]]:
    """Frame rate, length, sound and where the picture starts; None if unreadable."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,r_frame_rate,avg_frame_rate,start_time,color_transfer:format=start_time,duration",
             "-of", "json", str(src)], capture_output=True, text=True, timeout=60)
        d = json.loads(out.stdout)
        video = next(x for x in d["streams"] if x["codec_type"] == "video")
        rates = []
        for k in ("r_frame_rate", "avg_frame_rate"):
            try:
                rates.append(Fraction(video[k]))
            except (KeyError, ValueError, ZeroDivisionError):
                rates.append(Fraction(0))
        fps, mean = rates
        if not 5 <= fps <= 61 or (mean and abs(fps - mean) > mean / 50):
            fps = mean.limit_denominator(1001)
        if not 5 <= fps <= 61:
            return None
        begin = float(d["format"].get("start_time") or 0)
        return {"fps": fps, "seconds": float(d["format"]["duration"]),
                "offset": max(0.0, float(video.get("start_time") or begin) - begin),
                "sound": any(x["codec_type"] == "audio" for x in d["streams"]),
                "hdr": video.get("color_transfer") in _HDR}
    except Exception:  # noqa: BLE001
        logger.debug("Transcode: could not read %s", src, exc_info=True)
        return None


def _work_dir(src: Path) -> Path:
    # Hidden, so the scanner passes it by, and beside the film, so the swap at
    # the end stays on one disk. subtitle_sync knows a conversion by the name.
    return src.with_name(f".{src.stem}.transcoding.pieces")


def _open_work(work: Path, plan: Dict[str, Any]) -> Dict[str, Any]:
    """The notes kept with the pieces. Pieces of another version of the film, or
    made to other settings, do not fit and are thrown away."""
    notes = work / "job.json"
    try:
        held = json.loads(notes.read_text())
        if held.get("plan") == plan:
            return held
    except (OSError, ValueError, AttributeError):
        pass
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    held = {"plan": plan, "spent": 0.0}
    notes.write_text(json.dumps(held))
    return held


class _Governor:
    """Runs ffmpeg for one film, piece after piece, and keeps it out of the
    picture's way. Paused (SIGSTOP) rather than killed: it goes on where it was."""

    def __init__(self, cfg: dict, cancel_when: Optional[Callable[[], bool]]) -> None:
        import picture_guard
        self._guard, self._picture = picture_guard, picture_guard.Watch()
        self._cfg, self._cancel_when = cfg, cancel_when
        # Resume only after the box has STAYED quiet. Resuming the moment the
        # load dipped made the job seesaw: 89 times on 2026-12-15, each burst
        # landing on whatever was airing. So a quiet spell is needed, and a job
        # paused again within ten minutes of resuming waits twice as long.
        self._base = float(cfg.get("resume_settle_minutes", 5)) * 60.0
        self._settle, self._resumed_at = self._base, None
        self._off_since = None      # when the screen went empty; between two clips it does for a second
        self.worked = 0.0

    def _closed(self, now: float) -> bool:
        self._off_since = None if self._guard.showing() else (self._off_since or now)
        return self._off_since is not None and now - self._off_since >= _CLOSED_AFTER

    def _hands(self, closed: bool) -> int:
        """How many processors it may use."""
        n = self._cfg.get("threads_closed", 3) if closed else 1 if self._cfg.get("slow_by_day") \
            else self._cfg.get("threads", 2)
        return max(1, min(int(n), max(1, (os.cpu_count() or 1) - 1)))

    @staticmethod
    def _cores(hands: int) -> List[int]:
        """The TOP ones; the bottom ones are the picture's. This is the only cap
        that holds: ffmpeg's -threads is advisory and the HEVC decoder ignores
        it (216% for "2 threads", 2026-11-13)."""
        n = os.cpu_count() or 1
        return list(range(n - hands, n))

    def _pin(self, pid: int, hands: int) -> None:
        try:
            for tid in os.listdir(f"/proc/{pid}/task"):
                os.sched_setaffinity(int(tid), self._cores(hands))
        except (OSError, ValueError, AttributeError):
            logger.debug("Transcode: could not move to other processors", exc_info=True)

    def run(self, cmd: List[str], timeout: float) -> Optional[str]:
        """None when it is done, or what went wrong."""
        started = time.time()
        hands = self._hands(self._closed(started))
        nice = int(self._cfg.get("nice", 15))
        if nice:
            cmd = ["nice", "-n", str(nice)] + cmd
        if (os.cpu_count() or 1) > 1 and shutil.which("taskset"):
            cmd = ["taskset", "-c", ",".join(map(str, self._cores(hands)))] + cmd
        try:
            proc = subprocess.Popen(headroom.first_to_go(cmd), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        except Exception as e:  # noqa: BLE001
            return f"could not start ffmpeg: {e}"

        def stop(why: str) -> str:
            proc.kill()
            proc.communicate()
            return why

        other, slow = _OtherWork(proc.pid), bool(self._cfg.get("slow_by_day"))
        paused, quiet_since, wait = False, None, self._base
        # The time limit is for a run that is stuck, so time spent waiting for
        # the picture does not count.
        waited, checked = 0.0, started
        while True:
            # Poll rather than wait, so switching it off stops this run too.
            try:
                err = proc.communicate(timeout=5)[1] or ""
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.time()
            if paused:
                waited += now - checked
            checked = now
            if now - started - waited > timeout:
                return stop(f"timed out after {timeout / 3600:.1f}h")
            try:
                if self._cancel_when and self._cancel_when():
                    return stop("cancelled")
            except Exception:  # noqa: BLE001
                pass
            try:
                closed = self._closed(now)
                if self._hands(closed) != hands:
                    hands = self._hands(closed)
                    self._pin(proc.pid, hands)
                # What is left for the station beside the processors this job is kept to.
                room = float(max(1, (os.cpu_count() or 1) - hands))
                # By day it only takes what nobody else wants, so how busy they are is no matter.
                others = None if slow else other.cores()
                why = _in_the_way(self._picture, others, room)
                if why and not paused:
                    proc.send_signal(signal.SIGSTOP)
                    paused, quiet_since = True, None
                    if slow and why == _BIG:
                        # Nothing went wrong, so there is nothing to settle: on
                        # 2026-12-28 every 1080p advert cost five minutes or more.
                        wait = _AFTER_BIG
                        logger.debug("Transcode: %s — waiting", why)
                        continue
                    again = self._resumed_at is not None and now - self._resumed_at < 600
                    wait = self._settle = min(self._settle * 2, 8 * self._base) if again else self._base
                    logger.warning("Transcode: %s — pausing the conversion (resumes after %d quiet "
                                   "minute(s))", why, round(wait / 60))
                elif paused:
                    if why and why != _BIG:
                        wait = max(wait, self._settle)
                    if why or (others is not None and others > room * 0.75 and not closed):
                        quiet_since = None
                    else:
                        quiet_since = quiet_since or now
                        if now - quiet_since >= wait or closed:
                            proc.send_signal(signal.SIGCONT)
                            paused = False
                            if wait != _AFTER_BIG:
                                self._resumed_at = now
                                logger.info("Transcode: %s — resuming", "nothing is on air" if closed else
                                            f"the station has been settled for {round(wait / 60)} minute(s)")
            except Exception:  # noqa: BLE001 — never let the governor kill the job
                logger.debug("Transcode: load check failed", exc_info=True)
        self.worked += time.time() - started - waited
        return None if proc.returncode == 0 else (err or "ffmpeg failed").strip()[-300:]


def transcode(path: str, cfg: Optional[dict] = None,
              cancel_when: Optional[Callable[[], bool]] = None,
              on_progress: Optional[Callable[[int, int], None]] = None) -> Dict[str, Any]:
    """Re-encode one file to 8-bit H.264, in place, keeping its path.

    Made in pieces, which are kept: called again after a restart it goes on with
    the first one missing. The pieces are joined alongside under a temporary
    name, VERIFIED, and only then swapped in — so an interrupted or broken
    encode leaves the original exactly where it was. Returns {"ok": bool, ...}."""
    cfg = cfg or load_config()
    src = Path(path)
    if not src.exists():
        return {"ok": False, "error": "source is gone"}
    shape = _shape(src)
    if not shape:
        return {"ok": False, "error": "could not read its frame rate and length"}
    from playout.asset_pipeline import probe_duration
    source_seconds, fps = shape["seconds"], shape["fps"]

    vf = []
    max_h = int(cfg.get("max_height") or 0)
    if max_h > 0:
        # Even width/height for H.264, and never upscale a smaller source.
        vf.append(f"scale=-2:'min({max_h},ih)'")
    if shape["hdr"]:
        vf.append(_TO_SDR)
    # yuv420p is the point of the exercise: 8-bit is what the hardware decoder
    # will take.
    vf.append("format=yuv420p")
    threads = str(max(1, int(cfg.get("threads", 2)), int(cfg.get("threads_closed", 3))))
    scale = fps.numerator if fps.numerator >= 10000 else fps.numerator * 1000
    ffmpeg = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin"]
    encode = ["-map", "0:v:0", "-an", "-sn", "-vf", ",".join(vf),
              "-r", str(fps), "-fps_mode", "cfr",
              # The ENCODER's threads: the ones before -i are the decoder's.
              "-threads", threads, "-x264-params", f"threads={threads}:lookahead_threads=1",
              "-c:v", "libx264", "-preset", str(cfg.get("preset", "veryfast")),
              "-crf", str(int(cfg.get("crf", 20))), "-pix_fmt", "yuv420p"]
    if shape["hdr"]:
        encode += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]

    frames = max(1, round(_PIECE_SECONDS * fps))        # a whole number, so nothing is lost at a join
    length = float(frames / fps)
    total = max(1, math.ceil(source_seconds / length - 0.001))
    work, st = _work_dir(src), src.stat()
    try:
        held = _open_work(work, {"size": st.st_size, "mtime": int(st.st_mtime), "frames": frames,
                                 "encode": [a for a in encode if "threads" not in a and a != threads]})
    except OSError as e:
        return {"ok": False, "error": f"could not make a place for the pieces: {e}"}
    governor = _Governor(cfg, cancel_when)
    parts = [work / f"{k:04d}.part" for k in range(total)]
    already = sum(p.exists() for p in parts)
    if already:
        logger.info("Transcode: '%s' goes on from piece %d of %d", src.name, already + 1, total)

    def keep_time() -> None:
        held["spent"], governor.worked = held["spent"] + governor.worked, 0.0
        (work / "job.json").write_text(json.dumps(held))

    for k, part in enumerate(parts):
        if part.exists():
            continue
        said = False
        while not headroom.may_start("conversion"):
            if not said:
                logger.info("Transcode: waiting for room in memory")
                said = True
            if cancel_when and cancel_when():
                return {"ok": False, "error": "cancelled"}
            time.sleep(_ROOM_LOOK)
        new = part.with_suffix(".new")
        # A quarter of a frame early, so that rounding cannot skip the first one.
        at = max(0.0, shape["offset"] + float((k * frames - Fraction(1, 4)) / fps))
        bad = governor.run(ffmpeg + ["-threads", threads, "-ss", f"{at:.6f}", "-i", str(src)] + encode
                           + ["-frames:v", str(frames), "-video_track_timescale", str(scale), "-f", "mp4", str(new)],
                           _timeout_for(length, cfg))
        if bad:
            new.unlink(missing_ok=True)
            return {"ok": False, "error": bad}
        got = probe_duration(new) or 0.0
        if k < total - 1 and abs(got - length) > 0.5:
            new.unlink(missing_ok=True)
            return {"ok": False, "error": f"piece {k + 1} of {total} came out {got:.0f}s long, not {length:.0f}s"}
        if not got:                 # the sound went on past the last picture
            new.write_bytes(b"")
        new.replace(part)
        keep_time()
        if on_progress:
            on_progress(sum(p.exists() for p in parts), total)

    listing = ["ffconcat version 1.0"]
    for part in parts:
        if part.stat().st_size:
            listing += [f"file {part.name}", f"duration {length:.6f}"]
    (work / "list.txt").write_text("\n".join(listing[:-1]) + "\n")     # the last is as long as it is
    # Same directory as the source: a cross-filesystem move at the end would
    # copy gigabytes over SMB, and the swap must be as close to atomic as the
    # share allows.
    tmp = src.with_name(f".{src.stem}.transcoding.mp4")
    tmp.unlink(missing_ok=True)
    # First audio stream only: a 5.1 rip with six language tracks would
    # otherwise be carried in full, for no gain on this station.
    bad = governor.run(ffmpeg + ["-itsoffset", f"{shape['offset']:.6f}", "-f", "concat", "-safe", "0",
                                 "-i", str(work / "list.txt"), "-i", str(src),
                                 "-map", "0:v:0", "-map", "1:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                                 "-movflags", "+faststart", "-f", "mp4", str(tmp)],
                       _timeout_for(source_seconds / 10, cfg))
    if bad:
        tmp.unlink(missing_ok=True)
        return {"ok": False, "error": f"joining the pieces: {bad}"}
    keep_time()

    bad = _verify(tmp, source_seconds, cfg, shape["sound"])
    if bad:
        tmp.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)         # something in them is wrong: start afresh
        return {"ok": False, "error": f"rejected the output: {bad}"}

    # Swap. The original moves aside FIRST so the destination is free, and if
    # anything fails after that we put it straight back.
    kept = src.with_name(src.name + _ORIGINAL_SUFFIX)
    try:
        if cfg.get("keep_originals", True):
            kept.unlink(missing_ok=True)
            src.rename(kept)
        else:
            src.unlink()
            kept = None
    except Exception as e:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        return {"ok": False, "error": f"could not move the original aside: {e}"}

    try:
        tmp.rename(src)
    except Exception as e:  # noqa: BLE001
        if kept and kept.exists():
            try:
                kept.rename(src)       # put it back; nothing has been lost
            except Exception:  # noqa: BLE001
                logger.exception("Transcode: could not restore %s after a failed swap", src)
        tmp.unlink(missing_ok=True)
        return {"ok": False, "error": f"could not put the new file in place: {e}"}

    # The file at this path is a different file now — drop what the caches
    # believe about it so nothing plays to the old numbers. Both are keyed on
    # mtime+size, so they would re-probe anyway; this just makes it immediate.
    for mod, fn in (("codec_cache", "forget"), ("duration_cache", "forget")):
        try:
            m = __import__(mod)
            if hasattr(m, fn):
                getattr(m, fn)(str(src))
        except Exception:  # noqa: BLE001
            pass

    shutil.rmtree(work, ignore_errors=True)
    elapsed = held["spent"]
    rate = (elapsed / source_seconds) if source_seconds > 0 else None
    return {"ok": True, "path": str(src), "seconds": elapsed, "rate": rate,
            "kept_original": str(kept) if kept else None}


# ------------------------------------------------------------------- the queue
def _in_turn(queue: List[Dict[str, Any]], attempts: Dict[str, int], pieces: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The one under way, then the shortest; those that got nowhere a couple of
    times after all the rest, the most often tried last."""
    def turn(job: Dict[str, Any]) -> tuple:
        wasted = attempts.get(job["path"], 0)
        return (wasted if wasted >= _MAX_ATTEMPTS else 0, job["path"] not in pieces)
    return sorted(queue, key=turn)


def _drop_leftovers(queue: List[Dict[str, Any]], pieces: Dict[str, Any]) -> Dict[str, Any]:
    """Pieces of a film that is no longer waiting: replaced by hand, or removed."""
    waiting = {j["path"] for j in queue}
    for path in [p for p in pieces if p not in waiting]:
        src = Path(path)
        if not src.parent.is_dir() or (src.exists() and needs_transcode(path, probe=True)):
            continue            # the disk is away, or it has only not been looked at yet
        shutil.rmtree(_work_dir(src), ignore_errors=True)
        pieces.pop(path)
        _save_status({"pieces": pieces})
    return pieces


def run_once(busy_when: Optional[Callable[[], bool]] = None,
             force: bool = False) -> Dict[str, Any]:
    """Convert the single most urgent candidate. `force` skips the load/
    overnight gate (the panel's "Convert next now" button), but never the
    junction yield — nothing jumps in front of the picture."""
    cfg = load_config()
    if not _worker_lock.acquire(blocking=False):
        return {"ok": False, "reason": "already running"}
    try:
        if not force:
            allowed, why = may_run_now(cfg)
            if not allowed:
                return {"ok": False, "reason": "not now", "detail": why}
        # Work out what the library holds before deciding there is nothing to
        # do — an unclassified library looks exactly like an empty queue.
        warmed = warm_probe(int(cfg.get("probe_budget", 200)), cfg)
        # The sweep just changed what is known, so the panel's cached summary
        # is stale by definition — recompute rather than show a count that
        # stands still while classification is visibly progressing.
        queue, _p = _summary(cfg, force=True)
        if not queue and warmed:
            return {"ok": True, "reason": f"classified {warmed} file(s); none need converting yet",
                    "converted": None}
        if not queue:
            _save_status({"running": False, "current": None})
            return {"ok": True, "reason": "nothing to convert", "converted": None}
        # Anything that keeps failing or being cut off waits behind the rest.
        attempts = dict(load_status().get("attempts") or {})
        failures = dict(load_status().get("failures") or {})
        queue = [j for j in queue if failures.get(j["path"], 0) < _MAX_FAILURES]
        if not queue:
            _save_status({"running": False, "current": None})
            return {"ok": True, "reason": "only files that keep failing are left",
                    "converted": None}
        pieces = _drop_leftovers(queue, dict(load_status().get("pieces") or {}))
        ordered = _in_turn(queue, attempts, pieces)
        if ordered[0] is not queue[0]:
            logger.info("Transcode: '%s' waits its turn (%d tries that got nowhere)",
                        Path(queue[0]["path"]).name, attempts.get(queue[0]["path"], 0))
        job = ordered[0]
        # The queue is built from cached probes for speed; confirm against the
        # real file before spending hours on it.
        if not needs_transcode(job["path"], probe=True, cfg=cfg):
            return {"ok": True, "reason": "candidate no longer needs it",
                    "converted": None}
        _wait_while_busy(busy_when,
                         stop_when=lambda: not load_config().get("enabled", False))
        name = Path(job["path"]).name
        attempts[job["path"]] = attempts.get(job["path"], 0) + 1
        _save_status({"running": True, "current": name, "attempts": attempts,
                      "current_started": datetime.now().isoformat(timespec="seconds"),
                      "last_error": None})
        logger.info("Transcode: converting '%s' (%d in queue)", name, len(queue))

        def progress(done: int, total: int) -> None:
            st = load_status()
            tried = {p: n for p, n in (st.get("attempts") or {}).items() if p != job["path"]}
            _save_status({"attempts": tried, "pieces": {**(st.get("pieces") or {}), job["path"]: [done, total]}})
            if done % 10 == 0:
                logger.info("Transcode: '%s' piece %d of %d", name, done, total)

        res = transcode(job["path"], cfg, on_progress=progress,
                        cancel_when=lambda: not load_config().get("enabled", False))
        if res.get("ok"):
            st = load_status()
            rate = res.get("rate")
            done_attempts = dict(st.get("attempts") or {})
            done_attempts.pop(job["path"], None)
            failures.pop(job["path"], None)
            under_way = {p: v for p, v in (st.get("pieces") or {}).items() if p != job["path"]}
            _save_status({"running": False, "current": None, "attempts": done_attempts, "pieces": under_way,
                          "failures": failures,
                          "last_done": name,
                          "last_done_at": datetime.now().isoformat(timespec="seconds"),
                          "completed": int(st.get("completed") or 0) + 1,
                          "last_rate": round(rate, 1) if rate else None})
            logger.info("Transcode: '%s' done in %.0f min%s", name,
                        res["seconds"] / 60.0,
                        f" ({rate:.1f}x real time)" if rate else "")
            return {"ok": True, "converted": name,
                    "minutes": round(res["seconds"] / 60.0, 1)}
        if res.get("error") != "cancelled":
            failures[job["path"]] = failures.get(job["path"], 0) + 1
        _save_status({"running": False, "current": None, "failures": failures,
                      "last_error": f"{name}: {res.get('error')}"})
        logger.warning("Transcode: '%s' failed — %s", name, res.get("error"))
        return {"ok": False, "reason": "failed", "file": name,
                "error": res.get("error")}
    finally:
        _worker_lock.release()


# The queue summary, cached. Working it out walks the whole library TWICE —
# once for the candidates and once for what is still unclassified — and the
# settings panel polls this endpoint, so on a busy box the status call itself
# became something worth avoiding (it hung outright while the machine was
# pinned on 2026-11-13). A minute-old count is perfectly good for a display
# that changes over hours.
_summary_cache: Dict[str, Any] = {"at": 0.0, "queue": None, "pending": 0}
_SUMMARY_TTL = 60.0


def _summary(cfg: dict, force: bool = False) -> tuple:
    """(queue, pending_scan), recomputed at most once a minute."""
    now = time.time()
    if (not force and _summary_cache["queue"] is not None
            and now - _summary_cache["at"] < _SUMMARY_TTL):
        return _summary_cache["queue"], _summary_cache["pending"]
    try:
        paths = _library_paths()          # one walk, used for both answers
        import duration_cache, codec_cache
        queue, pending = [], 0
        for p in paths:
            if codec_cache.get_pixel_format(p, probe=False) is None:
                pending += 1
                continue
            if not needs_transcode(p, probe=False, cfg=cfg):
                continue
            secs = duration_cache.get_duration(p, probe=False)
            queue.append({"path": p, "seconds": secs or 0.0,
                          "unknown_duration": secs is None})
        queue.sort(key=lambda d: (d["unknown_duration"], d["seconds"]))
    except Exception:  # noqa: BLE001
        logger.debug("Transcode: could not summarise the queue", exc_info=True)
        return _summary_cache["queue"] or [], _summary_cache["pending"]
    _summary_cache.update(at=now, queue=queue, pending=pending)
    return queue, pending


def status() -> Dict[str, Any]:
    """Everything the settings panel needs in one call."""
    cfg = load_config()
    try:
        queue, _pending = _summary(cfg)
    except Exception:  # noqa: BLE001
        queue = []
    st = load_status()
    pieces = st.get("pieces") or {}
    allowed, why = may_run_now(cfg)
    la = _load_average()
    # Same cached pass as the queue above — not a second walk of the library.
    pending_scan = _summary_cache["pending"]
    return {
        "config": cfg,
        "status": st,
        "queue_length": len(queue),
        "given_up": sorted(Path(p).name for p, n in
                           (st.get("failures") or {}).items() if n >= _MAX_FAILURES),
        # How much of the library we haven't looked at yet. Without this the
        # panel would show "0 to convert" during the first hours and read as
        # "nothing to do" when it means "nothing checked yet".
        "pending_scan": pending_scan,
        "may_run_now": allowed,
        "gate": why,
        "load": round(la, 2) if la is not None else None,
        "queue": [{"name": Path(q["path"]).name, "minutes": round((q["seconds"] or 0) / 60.0),
                   "pieces": pieces.get(q["path"])}
                  for q in _in_turn(queue, st.get("attempts") or {}, pieces)[:8]],
    }


def start_worker(busy_when: Optional[Callable[[], bool]] = None) -> threading.Thread:
    """Background daemon thread. Wakes on the configured interval, converts at
    most one file, sleeps again. All the pacing lives in run_once."""

    def loop():
        _wake_event.wait(180)       # the station itself has plenty to do as it starts
        while True:
            try:
                if load_config().get("enabled", False):
                    run_once(busy_when)
            except Exception:  # noqa: BLE001
                logger.exception("Transcode worker error")
                _save_status({"running": False, "current": None,
                              "last_error": "Worker crashed — see server log"})
            cfg = load_config()
            _wake_event.clear()
            _wake_event.wait(max(60, int(cfg.get("check_interval_minutes", 20)) * 60))

    t = threading.Thread(target=loop, daemon=True, name="transcode-worker")
    t.start()
    logger.info("Transcode worker started (%s)",
                "enabled" if load_config().get("enabled") else "idle — disabled in settings")
    return t
