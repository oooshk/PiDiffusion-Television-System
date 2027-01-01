"""Automatic subtitle re-timing against a programme's own soundtrack.

A downloaded .srt is often cut against a different release of the film, so it
drifts: right at the start, a minute out by the end, or jumping at a cut. One
offset (the Subtitle delay field) cannot fix that. ffsubsync listens for
speech in the film's audio and re-times every line to match, correcting the
offset and a frame-rate stretch together.

Three things start one: the automatic pass over what is due to air, a viewer
turning subtitles on for a programme that has never been through it (wanted()),
and the operator's button.

Runs in the background, one film at a time, at the lowest CPU and disk
priority, and waits while another background media job (a clock reel build, a
trim) is running or a junction is close. It stops while the picture is losing
frames (picture_guard). Playout never waits on it: the film
keeps its current subtitle until the corrected one is written.

Nothing is moved unless the match is clear (_no_match): a subtitle left as it
was is a smaller fault than a good one pushed out of step. And once Restore has
been pressed, only the button starts another.

The ORIGINAL .srt is copied to subtitle_backups/ first and every sync works
from that copy, so running it twice never compounds, and Restore puts the
original back exactly.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import headroom

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent
BACKUP_DIR = _ROOT / "subtitle_backups"
_FFSUBSYNC = Path(sys.executable).parent / "ffsubsync"
_MATCHER = [sys.executable, str(_ROOT / "subtitle_match.py")]      # ffsubsync, saying how sure it is

# A minute out is what prompted this; allow double that.
MAX_OFFSET_SECONDS = 120

# How far the best place must stand above all the others, in spreads of the rest
# (subtitle_match.measure), and above the next best. "Patrik, Age 1.5", in step
# and moved 98 seconds: 4.6, and 1.5 above the next. "Yes Minister", rightly
# moved one second: 9.1, and 7.
MIN_SURE = 6.5
MIN_LEAD = 2.0
RUN_TIMEOUT = 45 * 60
_WAIT_POLL = 20.0

# How clear of the next break a sync must start. One takes two or three minutes;
# somebody watching the wrong subtitles is not kept waiting for ten.
QUIET_SECONDS = 600.0
QUIET_SECONDS_WANTED = 240.0

# Set by app.py: (seconds clear) -> a reason to hold off (a junction is close),
# or None.
quiet_check: Optional[Callable[[float], Optional[str]]] = None
# Set by app.py: (video, srt) after a sync or restore, to apply it if on screen.
on_changed: Optional[Callable[[str, str], None]] = None
# Set by app.py: video path -> (source name, root), for the automatic pass.
source_of: Optional[Callable[[str], Any]] = None

_CONFIG_PATH = _ROOT / "config" / "subtitle_sync.json"
CONFIG_DEFAULTS: Dict[str, Any] = {
    # Sync every programme due to air soon that has a subtitle not yet synced.
    "auto_upcoming": False,
    "days_ahead": 2,
}
_AUTO_EVERY = 15 * 60
_PROGRAMME_TYPES = {"program", "programs", "programme", "film", "films"}
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

_lock = threading.Lock()
_jobs: Dict[str, Dict[str, Any]] = {}
_queue: list = []
_worker: Optional[threading.Thread] = None


def load_config() -> Dict[str, Any]:
    cfg = dict(CONFIG_DEFAULTS)
    try:
        raw = json.loads(_CONFIG_PATH.read_text())
        if isinstance(raw, dict):
            cfg.update({k: raw[k] for k in CONFIG_DEFAULTS if k in raw})
    except (OSError, ValueError):
        pass
    cfg["auto_upcoming"] = bool(cfg["auto_upcoming"])
    try:
        cfg["days_ahead"] = max(1, min(7, int(cfg["days_ahead"])))
    except (TypeError, ValueError):
        cfg["days_ahead"] = CONFIG_DEFAULTS["days_ahead"]
    return cfg


def save_config(patch: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    cfg.update({k: v for k, v in (patch or {}).items() if k in CONFIG_DEFAULTS})
    _CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    return load_config()


def upcoming_unsynced(days_ahead: int = 2, today=None) -> list:
    """Programmes due on ANY channel in the next `days_ahead` days that have a
    subtitle and have never been through a sync (done or tried), soonest
    first. A failed attempt is not retried automatically; the button still
    can."""
    from datetime import date, timedelta
    import subtitle_fetch
    import dated_schedules
    today = today or date.today()
    scheds = []                           # (the week, its one-off dates' file)
    try:
        import channels
        for c in channels.list_channels():
            try:
                week = channels.config_path("schedule.json", c["number"])
                scheds.append((json.loads(week.read_text()), dated_schedules.path_beside(week)))
            except (OSError, ValueError):
                continue
    except Exception:  # noqa: BLE001
        logger.debug("Subtitle sync: no channel schedules", exc_info=True)
    seen: Dict[str, int] = {}
    for off in range(max(1, days_ahead)):
        on = today + timedelta(days=off)
        for sched, dated in scheds:
            # A one-off day (Christmas Eve) replaces the weekday. Reading only the
            # week left every film booked for one unsynced: Die Hard went out on
            # 2026-12-24 with 25 fps subtitles, five minutes adrift by the end.
            special = dated_schedules.get(dated, on)
            for slot in ((special.get("programs") if special else sched.get(_DAYS[on.weekday()])) or []):
                if (slot.get("type") or "").lower() not in _PROGRAMME_TYPES:
                    continue
                media = slot.get("media") or slot.get("path")
                if media and media not in seen:
                    seen[media] = off
    out = []
    for media, off in sorted(seen.items(), key=lambda kv: kv[1]):
        if _settled(media):
            continue                      # synced, or tried, already
        try:
            if not Path(media).exists() or not subtitle_fetch.local_sidecar(media):
                continue
        except OSError:
            continue
        out.append(media)
    return out


def _auto_loop() -> None:
    time.sleep(120)                       # off the cold start
    while True:
        try:
            cfg = load_config()
            if cfg["auto_upcoming"] and available():
                todo = upcoming_unsynced(cfg["days_ahead"])
                queued = 0
                for media in todo:
                    src, root = (source_of(media) if source_of else None) or (None, None)
                    r = start(media, src, root)
                    queued += r.get("status") == "queued"
                if queued:
                    logger.info("Subtitle sync: %d upcoming programme(s) queued", queued)
        except Exception:  # noqa: BLE001
            logger.exception("Subtitle sync: automatic pass failed")
        time.sleep(_AUTO_EVERY)


def start_auto_worker() -> threading.Thread:
    t = threading.Thread(target=_auto_loop, daemon=True, name="subtitle-sync-auto")
    t.start()
    return t


def available() -> bool:
    return _FFSUBSYNC.exists()


def _key(video: str) -> str:
    return hashlib.sha1(os.path.abspath(video).encode()).hexdigest()[:20]


def _index_path(video: str) -> Path:
    return BACKUP_DIR / f"{_key(video)}.json"


def backup_info(video: str) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(_index_path(video).read_text())
    except (OSError, ValueError):
        return None


def _settled(video: str) -> bool:
    """Synced, tried and failed, or put back by the operator. NOT merely having a
    record: one is written when the original is copied, before the wait for a
    quiet moment, and a restart in between used to count as done for good."""
    info = backup_info(video) or {}
    return bool(info.get("last") or info.get("failed") or info.get("restored"))


def status(video: str) -> Dict[str, Any]:
    with _lock:
        job = dict(_jobs.get(os.path.abspath(video)) or {})
    info = backup_info(video) or {}
    return {"available": available(), "job": job or None,
            "has_original": bool(info.get("backup") and info.get("last")),
            "last": info.get("last"), "failed": info.get("failed")}


def start(video: str, source_name: str, source_root: str,
          manual: bool = False) -> Dict[str, Any]:
    """Queue a sync. `manual` (the operator pressed the button) goes ahead of
    every automatic one still waiting its turn, behind any earlier manual
    ones — the automatic pass queues the next two days' programmes at once,
    and a press should not sit behind all of them."""
    if not available():
        return {"error": "ffsubsync is not installed"}
    import subtitle_fetch
    if not subtitle_fetch.local_sidecar(video) and not (backup_info(video) or {}).get("backup"):
        return {"error": "This one has no subtitle file to sync — find one first"}
    v = os.path.abspath(video)
    global _worker
    with _lock:
        job = _jobs.get(v)
        if job and job.get("state") in ("queued", "waiting", "running"):
            if manual and job.get("state") == "queued" and v in _queue \
                    and not job.get("manual"):
                _queue.remove(v)          # pressed while queued automatically
                job["manual"] = True
                _queue.insert(_manual_slot(), v)
            return {"status": "already", "job": dict(job)}
        _jobs[v] = {"state": "queued", "message": "Queued", "queued_at": time.time(),
                    "source": source_name, "root": source_root, "manual": manual}
        if manual:
            _queue.insert(_manual_slot(), v)
        else:
            _queue.append(v)
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work_loop, daemon=True, name="subtitle-sync")
            _worker.start()
        return {"status": "queued", "job": dict(_jobs[v])}


def wanted(video: Optional[str]) -> None:
    """Subtitles have just been put up for `video`: if they have never been
    checked against its soundtrack, do that now, ahead of the automatic queue.
    Called from playout, so it only starts a thread. Once per title: a sync that
    was tried and failed is not tried again at every break."""
    if not video or not available() or _settled(video):
        return
    with _lock:
        job = _jobs.get(os.path.abspath(video)) or {}
        if job.get("manual") or job.get("state") in ("waiting", "running", "failed"):
            return

    def go() -> None:
        try:
            src, root = (source_of(video) if source_of else None) or (None, None)
            if src and start(video, src, root, manual=True).get("status") == "queued":
                logger.info("Subtitle sync: %s is on with subtitles nobody has checked; syncing now",
                            Path(video).name)
        except Exception:  # noqa: BLE001
            logger.exception("Subtitle sync could not be started for %s", video)

    threading.Thread(target=go, daemon=True, name="subtitle-sync-wanted").start()


def _manual_slot() -> int:
    """Where the next manual job goes: after the manual ones already queued.
    Caller holds _lock."""
    n = 0
    while n < len(_queue) and (_jobs.get(_queue[n]) or {}).get("manual"):
        n += 1
    return n


def _set(v: str, **kw) -> None:
    with _lock:
        _jobs.setdefault(v, {}).update(kw)


def _background_media_busy() -> Optional[str]:
    """Another low-priority media job (clock reel, trim) running right now."""
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/stat") as fh:
                    fields = fh.read().rsplit(")", 1)[1].split()
                comm = Path(f"/proc/{pid}/comm").read_text().strip()
            except OSError:
                continue
            # field 19 of stat is nice; after the ")" split it is index 16
            if comm == "ffmpeg" and int(fields[16]) > 0:
                # The library converter is not a reason to wait: it runs for
                # HOURS (one film kept a sync "Waiting" all afternoon on
                # 2026-12-15), is pinned to its own cores and already pauses
                # itself whenever the box is busy.
                try:
                    args = Path(f"/proc/{pid}/cmdline").read_bytes()
                except OSError:
                    args = b""
                if b".transcoding." in args:
                    continue
                # Nor is a break scan, which decodes a whole film on one thread:
                # 90 minutes and more on 2026-12-24, one film after another.
                if b"blackdetect" in args and b"silencedetect" in args:
                    continue
                return "another background job (a clock reel or trim) is running"
    except Exception:  # noqa: BLE001
        return None
    return None


def _work_loop() -> None:
    while True:
        with _lock:
            if not _queue:
                return
            v = _queue.pop(0)
        try:
            _run_one(v)
        except Exception as e:  # noqa: BLE001
            logger.exception("Subtitle sync failed for %s", v)
            _set(v, state="failed", message=f"Failed: {e}", finished_at=time.time())


def _wait_for_quiet(v: str) -> None:
    with _lock:
        clear = QUIET_SECONDS_WANTED if (_jobs.get(v) or {}).get("manual") else QUIET_SECONDS
    while True:
        why = _background_media_busy()
        if not why and quiet_check:
            try:
                why = quiet_check(clear)
            except Exception:  # noqa: BLE001
                why = None
        if not why:
            return
        _set(v, state="waiting", message=f"Waiting: {why}")
        time.sleep(_WAIT_POLL)


_OFFSET_RE = re.compile(r"offset seconds:\s*(-?[\d.]+)")
_SCALE_RE = re.compile(r"framerate scale factor:\s*([\d.]+)")
_SCORE_RE = re.compile(r"score:\s*(-?[\d.]+)")
_MATCH_RE = re.compile(r"^match: (\{.*\})$", re.M)


def _no_match(log: str) -> Optional[str]:
    """Why a finished sync is not to be believed, or None. ffsubsync always gives
    an answer: when the words never line up with the speech (the wrong film's
    subtitle, a cartoon with no talking) it is the edge of what it may try, or a
    score of nothing. "Pigs in a Polka" was moved two minutes that way."""
    off, score = _OFFSET_RE.search(log), _SCORE_RE.search(log)
    if off and abs(float(off.group(1))) >= MAX_OFFSET_SECONDS - 0.5:
        return "nothing in the soundtrack lines up with this subtitle; it may be for another version"
    if score and float(score.group(1)) <= 0:
        return "the subtitle does not match the speech in this programme"
    found = _MATCH_RE.search(log)
    match = json.loads(found.group(1)) if found else {}
    sure = match.get("sure")
    if sure is None or sure < MIN_SURE or sure - match["rival"] < MIN_LEAD:
        return "no one place in the soundtrack clearly fits, so the subtitle was left as it was"
    return None


def _run_one(v: str) -> None:
    import subtitle_fetch
    BACKUP_DIR.mkdir(exist_ok=True)
    info = backup_info(v) or {}
    if not info.get("backup"):
        current = subtitle_fetch.local_sidecar(v)
        if not current:
            _set(v, state="failed", message="No subtitle file to sync", finished_at=time.time())
            return
        bak = BACKUP_DIR / f"{_key(v)}.original.srt"
        shutil.copy2(current, bak)
        # `restored` stays until this one succeeds: a restart in the middle must
        # not hand the title back to the automatic pass.
        info = {**{k: info[k] for k in ("restored",) if k in info},
                "video": v, "original_path": str(current), "backup": str(bak),
                "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _index_path(v).write_text(json.dumps(info, indent=2))
        logger.info("Subtitle sync: original %s kept as %s", current.name, bak.name)

    _wait_for_quiet(v)
    _set(v, state="running", message="Listening to the soundtrack…", started_at=time.time())
    out_tmp = BACKUP_DIR / f"{_key(v)}.synced.srt"
    cmd = [*headroom.first_to_go(["nice", "-n", "19", "ionice", "-c", "3"]), *_MATCHER, v,
           "-i", info["backup"], "-o", str(out_tmp),
           "--max-offset-seconds", str(MAX_OFFSET_SECONDS)]
    t0 = time.time()
    logger.info("Subtitle sync started: %s", Path(v).name)
    import picture_guard
    # One core, and none while the picture is losing frames.
    proc = picture_guard.run(
        picture_guard.pinned(cmd, 1), RUN_TIMEOUT, what=f"the subtitle sync of {Path(v).name}",
        env={**os.environ, **{k: "1" for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS")}},
        on_hold=lambda held: _set(v, state="waiting" if held else "running",
                                  message="Paused: the picture needs the machine" if held
                                  else "Listening to the soundtrack\u2026"))
    took = time.time() - t0
    log = (proc.stderr or "") + (proc.stdout or "")
    bad = _no_match(log) if proc.returncode == 0 else None
    if bad or proc.returncode != 0 or not out_tmp.exists() or out_tmp.stat().st_size == 0:
        tail = bad or " ".join(log.strip().splitlines()[-2:])[:300]
        out_tmp.unlink(missing_ok=True)
        logger.warning("Subtitle sync failed for %s after %.0fs: %s", Path(v).name, took, tail)
        info["failed"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "why": tail}
        _index_path(v).write_text(json.dumps(info, indent=2))
        _set(v, state="failed", message=f"Could not sync: {tail or 'no output'}",
             finished_at=time.time())
        return
    off = _OFFSET_RE.search(log)
    scale = _SCALE_RE.search(log)
    offset = float(off.group(1)) if off else None
    factor = float(scale.group(1)) if scale else None

    # Written as the exact-stem sidecar, which local_sidecar always prefers;
    # a generically-named original (English.srt) is left where it was.
    target = Path(v).with_suffix(".srt")
    tmp = target.with_name(target.name + ".part")
    shutil.copyfile(out_tmp, tmp)
    os.replace(tmp, target)
    out_tmp.unlink(missing_ok=True)

    # The re-timed file is already in step, so a saved per-title delay would
    # now push it OUT of step. Kept in the index, so Restore can put it back.
    prev_delay = _clear_saved_delay(v)
    if prev_delay is not None and "previous_delay" not in info:
        info["previous_delay"] = prev_delay
    summary = []
    if offset is not None:
        summary.append(f"moved {offset:+.1f}s")
    if factor is not None and abs(factor - 1.0) > 1e-4:
        summary.append(f"speed corrected ×{factor:.4f}")
    info.pop("failed", None)
    info.pop("restored", None)
    info["synced_path"] = str(target)
    found = _MATCH_RE.search(log)
    info["last"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "seconds": round(took),
                    "offset": offset, "scale": factor,
                    "sure": json.loads(found.group(1)).get("sure") if found else None}
    _index_path(v).write_text(json.dumps(info, indent=2))
    msg = f"Synced in {took / 60:.1f} min" + (f" ({', '.join(summary)})" if summary else "")
    if prev_delay:
        msg += f"; the saved {prev_delay:+.1f}s delay was cleared"
    logger.info("Subtitle sync done: %s — %s", Path(v).name, msg)
    _set(v, state="done", message=msg, finished_at=time.time())
    if on_changed:
        try:
            on_changed(v, str(target))
        except Exception:  # noqa: BLE001
            logger.exception("Could not apply the synced subtitle live")


def _meta_target(v: str):
    with _lock:
        job = _jobs.get(v) or {}
    return job.get("source"), job.get("root")


def _clear_saved_delay(v: str) -> Optional[float]:
    try:
        from metadata_store import MetadataStore
        src, root = _meta_target(v)
        if not src:
            return None
        store = MetadataStore()
        meta = store.load(src, root, v) or {}
        d = meta.get("subtitle_delay")
        if d in (None, "", 0, 0.0):
            return None
        store.update(src, root, v, {"subtitle_delay": None})
        return float(d)
    except Exception:  # noqa: BLE001
        logger.debug("Could not clear the saved delay for %s", v, exc_info=True)
        return None


def restore(video: str, source_name: str, source_root: str) -> Dict[str, Any]:
    """Put the original .srt back, and the saved delay it had."""
    v = os.path.abspath(video)
    info = backup_info(v) or {}
    bak = info.get("backup")
    if not bak or not Path(bak).exists():
        return {"error": "There is no original kept for this one"}
    with _lock:
        if (_jobs.get(v) or {}).get("state") in ("queued", "waiting", "running"):
            return {"error": "A sync is in progress for this one"}
    original = Path(info["original_path"])
    synced = Path(info.get("synced_path") or Path(v).with_suffix(".srt"))
    tmp = original.with_name(original.name + ".part")
    shutil.copyfile(bak, tmp)
    os.replace(tmp, original)
    if synced != original and synced.exists():
        synced.unlink()
    if info.get("previous_delay") is not None:
        try:
            from metadata_store import MetadataStore
            MetadataStore().update(source_name, source_root, v,
                                   {"subtitle_delay": info["previous_delay"]})
        except Exception:  # noqa: BLE001
            pass
    Path(bak).unlink(missing_ok=True)
    # Remembered, or the automatic pass would sync it again within the hour.
    _index_path(v).write_text(json.dumps(
        {"video": v, "restored": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=2))
    with _lock:
        _jobs.pop(v, None)
    logger.info("Subtitle sync undone: %s restored", original.name)
    if on_changed:
        try:
            on_changed(v, str(original))
        except Exception:  # noqa: BLE001
            pass
    return {"status": "restored", "name": original.name}
