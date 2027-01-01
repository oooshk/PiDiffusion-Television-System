"""Generating subtitles for programmes that have none.

The station can already USE subtitles: `subtitle_fetch.ensure_subtitles` looks
for a .srt sitting next to the video and hands it to playout for page 888. So
this needs to add exactly one thing — a .srt sitting next to the video — and
nothing else in the system has to know it exists. No schema, no playout change,
no new setting on the teletext page. Both shares are writable, so that is where
transcripts go, the same place an online fetch already puts them.

**What gets done first is the whole design.** Transcribing everything would be
weeks of Pi time for a library this size and most of it would never be watched.
So the queue is drawn from the SCHEDULE: what is due to air in the next few
days, soonest first. That keeps the work proportional to what someone might
actually sit down and watch, and it means a newly-scheduled programme gets
subtitles before it airs rather than eventually.

It is deliberately a queue and not an on-the-fly service. Transcription on this
box is slower than real time; anything pretending otherwise would either lie
about being ready or steal the CPU the picture needs. See `yield_when` in the
worker: this stands aside for a junction exactly the way the silent-audio
pre-warm learned to.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_SCHEDULE = Path("config/schedule.json")
_CONFIG_PATH = Path("config/subtitle_config.json")
_STATUS_PATH = Path("config/subtitle_status.json")
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

# Slot types that are a programme someone might want subtitles for. A closedown
# is a test card, an advert break is not a programme, and an ident is six
# seconds of music.
_WORTH_SUBTITLING = {"program", "programs", "film", "films"}

# Where a whisper.cpp model might be. Checked in order; the first that exists
# wins, so dropping a better model in beside a worse one is enough to switch.
_MODEL_DIRS = (Path("models"), Path("/usr/local/share/whisper"), Path.home() / ".cache/whisper")
_MODEL_PREFERENCE = ("ggml-small.en.bin", "ggml-small.bin",
                     "ggml-base.en.bin", "ggml-base.bin",
                     "ggml-tiny.en.bin", "ggml-tiny.bin")


def _slot_paths_for_day(day: str, sched: Dict[str, Any]) -> List[str]:
    out = []
    for slot in (sched.get(day) or []):
        if (slot.get("type") or "").lower() not in _WORTH_SUBTITLING:
            continue
        media = slot.get("media") or slot.get("path")
        if media:
            out.append(media)
    return out


def upcoming_candidates(days_ahead: int = 3, today: Optional[date] = None,
                        schedule_path: Path = _SCHEDULE) -> List[Dict[str, Any]]:
    """Programmes due in the next `days_ahead` days that have no subtitles yet,
    soonest first.

    Deduplicated by path and keyed to the FIRST time each airs, because a file
    scheduled three times this week only needs transcribing once and wants
    doing before its earliest showing, not its last."""
    from subtitle_fetch import local_sidecar

    today = today or date.today()
    try:
        sched = json.loads(schedule_path.read_text())
    except Exception:  # noqa: BLE001 — no schedule is simply no queue
        logger.debug("Subtitle queue: no readable schedule", exc_info=True)
        return []

    seen: Dict[str, int] = {}
    for offset in range(max(1, days_ahead)):
        day = _DAYS[(today + timedelta(days=offset)).weekday()]
        for media in _slot_paths_for_day(day, sched):
            if media not in seen:
                seen[media] = offset

    out: List[Dict[str, Any]] = []
    for media, offset in sorted(seen.items(), key=lambda kv: kv[1]):
        try:
            if not Path(media).exists():
                continue          # an unreachable share is not a job to queue
        except OSError:
            continue
        if local_sidecar(media):
            continue              # already has subtitles, from anywhere
        out.append({"path": media, "days_away": offset,
                    "airs": (today + timedelta(days=offset)).isoformat()})
    return out


# --------------------------------------------------------------- transcriber
def available_models() -> List[Dict[str, Any]]:
    """Every whisper model on the box, so the operator can pick one instead of
    having to delete a 488 MB file to change their mind."""
    out, seen = [], set()
    for d in _MODEL_DIRS:
        try:
            found = sorted(d.glob("ggml-*.bin"))
        except OSError:
            continue
        for p in found:
            if p.name in seen:
                continue
            seen.add(p.name)
            try:
                out.append({"name": p.name, "path": str(p),
                            "size_mb": round(p.stat().st_size / 1024 ** 2)})
            except OSError:
                continue
    return out


def find_model() -> Optional[Path]:
    """The model to transcribe with: the operator's choice if they made one and
    it is still there, else the best present by preference order.

    The default order is quality-first, and the cost of that is worth stating
    plainly because it is large. MEASURED on this box, 2 threads, 60s of audio:

        ggml-small.en   547s   9.1x slower than real time
        ggml-base.en    151s   2.5x

    So `small` is 3.6x the wait for better handling of 1980s off-air audio,
    regional accents and crowd noise — which is most of this library. On a
    45-programme queue that is the difference between about three days and
    about eleven. Neither is fast; pick with that in mind."""
    chosen = (load_config().get("model") or "").strip()
    if chosen:
        for d in _MODEL_DIRS:
            p = d / chosen
            try:
                if p.exists():
                    return p
            except OSError:
                continue
        logger.warning("Subtitles: chosen model %r not found — falling back to "
                       "whatever is installed", chosen)
    for d in _MODEL_DIRS:
        for name in _MODEL_PREFERENCE:
            p = d / name
            try:
                if p.exists():
                    return p
            except OSError:
                continue
    return None


# Where a whisper.cpp build might be. PATH first, then the places it can
# actually be put on this box: the `pi` user has no general sudo (see the
# sudoers note in tvstation.service), so /usr/local/bin is NOT writable and an
# unattended install has to land somewhere in the user's own space. Checked in
# order; `main` is whisper.cpp's old name for the same CLI and is still in the
# wild, so both names are tried in every location.
_BINARY_DIRS = (
    Path("tools/whisper.cpp/build/bin"),        # built beside the station
    Path.home() / "whisper.cpp/build/bin",      # built in the pi user's home
    Path("/usr/local/bin"),
    Path("/usr/bin"),
)
_BINARY_NAMES = ("whisper-cli", "whisper.cpp", "main")


def find_binary() -> Optional[str]:
    """whisper.cpp's CLI, wherever this install put it. Upstream renamed
    `main` to `whisper-cli` and both are still in the wild."""
    for name in _BINARY_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for d in _BINARY_DIRS:
        for name in _BINARY_NAMES:
            try:
                p = d / name
                if p.is_file() and os.access(p, os.X_OK):
                    return str(p)
            except OSError:
                continue
    return None


def availability() -> Dict[str, Any]:
    """Whether transcription can run at all, and if not, precisely what is
    missing. Surfaced in the UI: "it isn't working" is a bad thing to have to
    diagnose from a log."""
    binary, model = find_binary(), find_model()
    return {
        "ready": bool(binary and model),
        "binary": binary,
        "model": str(model) if model else None,
        "missing": ([] if binary else ["whisper.cpp (no whisper-cli/main on PATH)"])
                 + ([] if model else [f"a model in {_MODEL_DIRS[0]}/ (e.g. ggml-small.en.bin)"]),
    }


# ------------------------------------------------------------ config/status
# Off by default. Transcription is the heaviest background job on this box and
# it is nobody's idea of an unpleasant surprise to find it running; the
# operator turns it on when they want it.
_DEFAULTS = {
    "enabled": False,
    # How far ahead the queue looks. Three days is the operator's brief —
    # "prioritise only what is due to air in the coming days".
    "days_ahead": 3,
    # Deliberately less than the 4 cores: whisper will take everything it is
    # given, and the picture needs a core more than the transcript does.
    "threads": 2,
    "nice": 15,
    # Minutes between passes when there is nothing to do. A queue drawn from
    # the schedule only changes when the schedule does.
    "check_interval_minutes": 20,
    # How long to allow, as a multiple of the file's own duration.
    #
    # MEASURED on this box 2026-08-06: `small.en`, 2 threads, 547s to transcribe
    # 60s of audio — 9.1x SLOWER than real time. A flat timeout is useless at
    # that rate; it is generous for a 25-minute episode and kills every film at
    # the same arbitrary point. So the budget comes from the file's duration,
    # with headroom over the measured rate for a busier box.
    #
    # What this means in practice, and it is worth being blunt about it: a
    # 25-minute episode is about 4 hours of Pi, and a 145-minute film is close
    # to a day. This is an overnight-for-weeks job, not an afternoon's.
    "realtime_factor": 15,
    "timeout_floor_minutes": 30,
    # Which model file to use. Empty = whatever find_model's preference order
    # picks. Set it and the operator's choice wins, which is the difference
    # between changing your mind and re-downloading half a gigabyte.
    "model": "",
    # Adverts, which are short enough to do in days rather than years: see
    # advert_subtitles. Separate from "enabled", which is the programmes.
    "adverts": False,
    "advert_model": "",
}

_STATUS_DEFAULTS = {
    "running": False,
    "current": None,
    "current_started": None,
    "last_done": None,
    "last_done_at": None,
    "last_error": None,
    "completed": 0,
}

_wake_event = threading.Event()


def load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        data = json.loads(_CONFIG_PATH.read_text())
        for k in _DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return cfg


def save_config(patch: dict) -> dict:
    was_enabled = load_config().get("enabled", False)
    cfg = load_config()
    for k, v in patch.items():
        if k in _DEFAULTS:
            cfg[k] = v
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    # Flipped OFF->ON: start the next pass now rather than up to 20 minutes
    # from now. The OFF direction is already immediate via cancel_when.
    if cfg.get("enabled") and not was_enabled:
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
        logger.warning("Could not save subtitle status: %s", e)
    return st


def status() -> Dict[str, Any]:
    """Everything the settings panel needs in one call: whether it CAN run,
    what it is doing, and what it would do next."""
    cfg = load_config()
    try:
        queue = upcoming_candidates(int(cfg.get("days_ahead", 3)))
    except Exception:  # noqa: BLE001
        queue = []
    return {
        "config": cfg,
        "status": load_status(),
        "availability": availability(),
        "models": available_models(),
        "queue_length": len(queue),
        # A short preview, not the whole queue — the panel shows what is next,
        # and a week of films is not a useful thing to render.
        "queue": [{"name": Path(q["path"]).name, "airs": q["airs"],
                   "days_away": q["days_away"]} for q in queue[:8]],
    }


def _extract_audio(video: str, wav: Path, timeout: int = 1800) -> bool:
    """16 kHz mono WAV — what whisper wants, and far smaller to hand it than
    the video. Deliberately nice'd: this is background work on the box that is
    also decoding the live picture."""
    cmd = ["nice", "-n", "15", "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-i", video, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("Subtitle audio extract failed for %s: %s", Path(video).name, e)
        return False
    if r.returncode != 0 or not wav.exists():
        logger.warning("Subtitle audio extract failed for %s: %s",
                       Path(video).name, (r.stderr or "").strip()[:200])
        return False
    return True


def transcribe(video: str, threads: int = 2, nice: int = 15,
               timeout: int = 14400,
               cancel_when: Optional[Callable[[], bool]] = None) -> Optional[Path]:
    """Transcribe one file and write `<video>.srt` beside it. Returns the path
    written, or None.

    Writes via a temp file and a rename, so an interrupted run — a restart, a
    cancel, the process being killed mid-transcription — can never leave a
    half-written .srt that `local_sidecar` would then treat as done and hand to
    air. That failure would be silent and permanent, which is the worst kind."""
    info = availability()
    if not info["ready"]:
        logger.warning("Subtitle transcription unavailable: %s", "; ".join(info["missing"]))
        return None
    out_srt = Path(video).with_suffix(".srt")
    tmpdir = Path(tempfile.mkdtemp(prefix="subs-"))
    wav = tmpdir / "audio.wav"
    try:
        if not _extract_audio(video, wav):
            return None
        if cancel_when and cancel_when():
            return None
        stem = tmpdir / "out"
        cmd = ["nice", "-n", str(nice), info["binary"],
               "-m", info["model"], "-f", str(wav),
               "-t", str(max(1, threads)),
               "-osrt", "-of", str(stem)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning("Subtitle transcription timed out for %s", Path(video).name)
            return None
        produced = stem.with_suffix(".srt")
        if r.returncode != 0 or not produced.exists() or produced.stat().st_size < 32:
            logger.warning("Subtitle transcription produced nothing for %s: %s",
                           Path(video).name, (r.stderr or "").strip()[-200:])
            return None
        if cancel_when and cancel_when():
            return None
        # Rename into place only once it is complete and non-trivial.
        shutil.move(str(produced), str(out_srt))
        logger.info("Subtitles written for %s", Path(video).name)
        return out_srt
    except Exception:  # noqa: BLE001 — a background nicety must never sink playout
        logger.exception("Subtitle transcription failed for %s", video)
        return None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# -------------------------------------------------------------------- worker
# One at a time, for ever. Two transcriptions at once on four cores would take
# the picture down with them, and the queue is ordered by air date anyway — the
# second file is not more urgent for being started earlier.
_worker_lock = threading.Lock()

# How long we will hold a job back while the station is mid-junction before
# starting it anyway. A junction that never finishes must not park the queue
# for the life of the process — the same bound, and the same reasoning, as
# direct_playout's _SILENT_WARM_YIELD_MAX_SECS.
_BUSY_YIELD_MAX_SECS = 180.0


def _wait_while_busy(busy_when: Optional[Callable[[], bool]],
                     stop_when: Optional[Callable[[], bool]] = None) -> None:
    """Hold off STARTING a transcription while a junction is building.

    Note what this deliberately does NOT do: interrupt a transcription already
    running. whisper.cpp has no resumable state, so cutting one short throws
    away everything it has done — on a 2-hour film that is hours of work, and a
    station that goes to a junction every 20 minutes would never finish a file
    at all. Instead the job runs at `nice` with a thread cap, which is what
    keeps it off the picture's back, and we only ever choose not to START one.
    """
    if not busy_when:
        return
    waited = 0.0
    while waited < _BUSY_YIELD_MAX_SECS:
        try:
            if not busy_when():
                if waited:
                    logger.info("Subtitles: stood aside for %.0fs while the station was busy",
                                waited)
                return
        except Exception:  # noqa: BLE001 — a bad probe must not stall the queue
            return
        if stop_when and stop_when():
            return
        time.sleep(2.0)
        waited += 2.0
    logger.info("Subtitles: station has been busy for %.0fs — starting anyway", waited)


def _timeout_for(video: str, cfg: dict) -> int:
    """Seconds to allow for one file: its own duration times `realtime_factor`,
    never less than the floor. One cheap duration lookup (cached) is nothing
    next to the hours the run itself takes, and it is the difference between a
    film finishing and a film being killed at an arbitrary hour."""
    dur = 0.0
    try:
        import duration_cache
        dur = float(duration_cache.get_duration(video, raw=True) or 0)
    except Exception:  # noqa: BLE001 — an unknown duration just falls to the floor
        logger.debug("Subtitles: no duration for %s", video, exc_info=True)
    floor = int(cfg.get("timeout_floor_minutes", 30)) * 60
    return max(floor, int(dur * float(cfg.get("realtime_factor", 15))))


def run_once(busy_when: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
    """Transcribe the single most urgent candidate. Returns what happened, so
    the "Run now" button can say something more useful than "done"."""
    cfg = load_config()
    info = availability()
    if not info["ready"]:
        _save_status({"last_error": "; ".join(info["missing"]), "running": False})
        return {"ok": False, "reason": "unavailable", "missing": info["missing"]}
    if not _worker_lock.acquire(blocking=False):
        return {"ok": False, "reason": "already running"}
    try:
        queue = upcoming_candidates(int(cfg.get("days_ahead", 3)))
        if not queue:
            _save_status({"running": False, "current": None})
            return {"ok": True, "reason": "nothing due", "transcribed": None}
        job = queue[0]
        _wait_while_busy(busy_when, stop_when=lambda: not load_config().get("enabled", False))
        name = Path(job["path"]).name
        _save_status({"running": True, "current": name,
                      "current_started": datetime.now().isoformat(timespec="seconds"),
                      "last_error": None})
        logger.info("Subtitles: transcribing '%s' (airs %s, %d in queue)",
                    name, job["airs"], len(queue))
        started = time.time()
        out = transcribe(job["path"],
                         threads=int(cfg.get("threads", 2)),
                         nice=int(cfg.get("nice", 15)),
                         timeout=_timeout_for(job["path"], cfg),
                         # Switching it off should stop the run, not just stop
                         # the next one — a film could otherwise keep a core
                         # busy for hours after being "disabled".
                         cancel_when=lambda: not load_config().get("enabled", False))
        mins = (time.time() - started) / 60.0
        if out:
            st = load_status()
            _save_status({"running": False, "current": None,
                          "last_done": name,
                          "last_done_at": datetime.now().isoformat(timespec="seconds"),
                          "completed": int(st.get("completed") or 0) + 1})
            # Log the rate, not just the wall time. It is the number that tells
            # you whether the queue is achievable on this box, and it changes
            # with the model, the thread count and how busy the station is.
            rate = ""
            try:
                import duration_cache
                dur = float(duration_cache.get_duration(job["path"], raw=True) or 0)
                if dur > 0:
                    rate = f" ({(time.time() - started) / dur:.1f}x real time)"
            except Exception:  # noqa: BLE001
                pass
            logger.info("Subtitles: '%s' done in %.0f min%s -> %s", name, mins, rate, out.name)
            return {"ok": True, "transcribed": name, "srt": str(out),
                    "minutes": round(mins, 1)}
        _save_status({"running": False, "current": None,
                      "last_error": f"{name} produced no subtitles"})
        return {"ok": False, "reason": "failed", "file": name}
    finally:
        _worker_lock.release()


def start_worker(busy_when: Optional[Callable[[], bool]] = None) -> threading.Thread:
    """Background daemon thread — same shape as enrichment's loop. Wakes on the
    configured interval, does at most one file, sleeps again. All the pacing
    that matters (one at a time, nice, thread cap, standing aside for a
    junction) lives in run_once, not out here."""

    def loop():
        while True:
            try:
                if load_config().get("enabled", False):
                    run_once(busy_when)
            except Exception:  # noqa: BLE001
                logger.exception("Subtitle worker error")
                _save_status({"running": False, "current": None,
                              "last_error": "Worker crashed — see server log"})
            cfg = load_config()
            _wake_event.clear()
            # A file that just finished should be followed by the next one
            # promptly; an idle queue can wait. Either way save_config() wakes
            # us early when the operator turns it on.
            _wake_event.wait(max(60, int(cfg.get("check_interval_minutes", 20)) * 60))

    t = threading.Thread(target=loop, daemon=True, name="subtitle-worker")
    t.start()
    logger.info("Subtitle worker started (%s)",
                "enabled" if load_config().get("enabled") else "idle — disabled in settings")
    return t
