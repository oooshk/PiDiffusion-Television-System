"""Schedule rebuilds as background jobs the whole web UI can see.

Operator, 2026-11-16, while two weekly rebuilds were running: "do they run in
the background?", then "can we have some sort of rebuild indicator so the user
knows its running" and "can we not have it run in the background and then
popup no matter if i navigate away".

Before this, Generate Weekly Schedule was one long synchronous POST. The Pi
spent several minutes building the week INSIDE the request, and the result came
back only to the page that asked, as a preview that had to be accepted to be
saved. Navigate away, reload, or let the browser give up on the request and the
week was built and then thrown away -- and nothing anywhere said a rebuild was
even running.

Now a weekly rebuild is a job. The POST starts it and returns at once; it runs
on its own thread, scoped to the channel it was asked for; its progress (which
day) is visible to every page through GET /api/rebuild-jobs; and its result is
HELD here until someone accepts or discards it, from whichever page is open when
it finishes (static/rebuild_watch.js). A finished-but-unreviewed week is also
written to disk, so a service restart doesn't lose it.

The single-day regenerate and the nightly refresh save their own results; they
are registered too (track()), purely so the indicator shows them running."""
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

_DIR = Path("cache/rebuild_jobs")
_LOCK = threading.RLock()
_JOBS: Dict[str, Dict[str, Any]] = {}
_loaded = False

REVIEW_KEEP_SECS = 3 * 86400   # an unreviewed week stays on offer this long
NOTICE_KEEP_SECS = 120         # "saved" / "Thursday regenerated" notices
ERROR_KEEP_SECS = 30 * 60      # a failure stays visible until dismissed, or this long


class AlreadyRunning(Exception):
    """This channel already has a weekly rebuild running; `.job` is it."""

    def __init__(self, job: Dict[str, Any]):
        super().__init__("a rebuild of this channel is already running")
        self.job = job


def _channel_label(number: Optional[int]) -> str:
    try:
        import channels
        c = channels.get(number) or {}
        return c.get("name") or f"Channel {number}"
    except Exception:  # noqa: BLE001 — a label must never cost us the job
        return f"Channel {number}"


def _new(kind: str, channel: Optional[int], days: List[str], needs_review: bool) -> Dict[str, Any]:
    now = time.time()
    return {"id": uuid.uuid4().hex[:12], "kind": kind, "channel": channel,
            "channel_name": _channel_label(channel), "days": list(days),
            "status": "running", "current_day": days[0] if days else None,
            "done_days": 0, "total_days": len(days),
            "started": now, "updated": now, "finished": None, "reviewed": None,
            "needs_review": needs_review, "error": None, "message": None, "result": None}


def _public(job: Dict[str, Any], with_result: bool = False) -> Dict[str, Any]:
    out = {k: v for k, v in job.items() if k != "result"}
    out["has_result"] = job.get("result") is not None
    out["elapsed"] = round((job.get("finished") or time.time()) - job["started"], 1)
    out["now"] = time.time()
    if with_result:
        out["result"] = job.get("result")
    return out


def _persist(job: Dict[str, Any]) -> None:
    """On disk exactly while a built week is waiting for review."""
    try:
        p = _DIR / f"{job['id']}.json"
        if job["kind"] == "week" and job["status"] == "done" and job.get("needs_review"):
            _DIR.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(job))
            tmp.replace(p)
        elif p.exists():
            p.unlink()
    except Exception:  # noqa: BLE001
        logger.exception("Rebuild job %s: could not persist", job.get("id"))


def _load_once() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        for p in sorted(_DIR.glob("*.json")):
            try:
                job = json.loads(p.read_text())
            except Exception:  # noqa: BLE001
                continue
            fresh = time.time() - (job.get("finished") or 0) < REVIEW_KEEP_SECS
            if job.get("status") == "done" and job.get("needs_review") and fresh:
                _JOBS[job["id"]] = job
                logger.info("Rebuild job %s: %s week from before the restart is still "
                            "waiting for review", job["id"], job.get("channel_name"))
            else:
                try:
                    p.unlink()
                except OSError:
                    pass
    except Exception:  # noqa: BLE001
        logger.exception("Could not reload unreviewed rebuild jobs")


def _prune(now: float) -> None:
    for jid, job in list(_JOBS.items()):
        if job["status"] in ("running", "saving"):
            continue
        since = now - max(job.get("finished") or 0, job.get("reviewed") or 0)
        if job["status"] == "done" and job.get("needs_review"):
            keep = since < REVIEW_KEEP_SECS
        elif job["status"] == "error":
            keep = since < ERROR_KEEP_SECS
        else:
            keep = since < NOTICE_KEEP_SECS
        if not keep:
            _JOBS.pop(jid, None)
            _persist({**job, "status": "gone"})


def start_week(channel: int, build: Callable[[Callable[[str, int], None]], Dict[str, Any]],
               keep: Optional[Callable[[Dict[str, Any]], bool]] = None, after: Callable[[], None] = lambda: None) -> Dict[str, Any]:
    """Start a weekly rebuild of `channel` on its own thread and return the job.

    `build(progress)` does the work -- run with the channel scoped, as the
    request that asked for it was -- and returns {"schedule": {day: [...]}, ...}.
    `progress(day, index)` is called as each day starts. Raises AlreadyRunning if
    this channel already has a weekly rebuild going (two at once would both be
    offered, and accepting one would silently overwrite the other).

    `keep(result)` saves it there and then, for a channel with no week to lose; if it
    says no, the week waits for review like any other. `after()` follows either way."""
    with _LOCK:
        _load_once()
        _prune(time.time())
        for j in _JOBS.values():
            if j["kind"] == "week" and j["channel"] == channel and j["status"] in ("running", "saving"):
                raise AlreadyRunning(_public(j))
        job = _new("week", channel, WEEKDAYS, needs_review=True)
        _JOBS[job["id"]] = job

    def progress(day: str, index: int) -> None:
        with _LOCK:
            job["current_day"] = day
            job["done_days"] = index
            job["updated"] = time.time()

    def run() -> None:
        import channels
        t0 = time.time()
        try:
            with channels.scoped(channel):
                result = build(progress)
            if not (result or {}).get("schedule"):
                raise RuntimeError("the generator returned no schedule")
            kept = False
            if keep:
                with channels.scoped(channel):
                    kept = keep(result)
            with _LOCK:
                job.update(status="done", result=result, done_days=len(WEEKDAYS), current_day=None,
                           finished=time.time(), updated=time.time(),
                           message=(result or {}).get("message"))
                if kept:
                    job.update(status="saved", needs_review=False, result=None, reviewed=time.time())
                _persist(job)
            logger.info("Rebuild job %s: %s week built in %.0fs — %s", job["id"], job["channel_name"],
                        time.time() - t0, "on the air" if kept else "waiting for review")
        except Exception as e:  # noqa: BLE001
            logger.exception("Rebuild job %s: %s week failed", job["id"], job["channel_name"])
            with _LOCK:
                job.update(status="error", error=str(e) or e.__class__.__name__, needs_review=False,
                           finished=time.time(), updated=time.time())
        finally:
            after()

    threading.Thread(target=run, daemon=True, name=f"rebuild-week-ch{channel}").start()
    logger.info("Rebuild job %s: weekly rebuild of %s started in the background",
                job["id"], job["channel_name"])
    return _public(job)


class _Tracker:
    def __init__(self, job: Dict[str, Any]):
        self.job = job
        self.ok = True
        self.message: Optional[str] = None


@contextmanager
def track(kind: str, channel: Optional[int], days: List[str]):
    """Register a rebuild that runs, and saves its own result, on the caller's
    thread -- so the indicator can show it. Set `.ok = False` (and optionally
    `.message`) on the yielded tracker if it didn't work."""
    with _LOCK:
        _load_once()
        _prune(time.time())
        job = _new(kind, channel, days, needs_review=False)
        _JOBS[job["id"]] = job
    t = _Tracker(job)
    try:
        yield t
    except Exception as e:
        with _LOCK:
            job.update(status="error", error=str(e) or e.__class__.__name__,
                       finished=time.time(), updated=time.time())
        raise
    with _LOCK:
        job.update(status="done" if t.ok else "error", message=t.message,
                   error=None if t.ok else (t.message or "failed"),
                   done_days=len(days), current_day=None,
                   finished=time.time(), updated=time.time())


def list_jobs() -> List[Dict[str, Any]]:
    with _LOCK:
        _load_once()
        _prune(time.time())
        return [_public(j) for j in sorted(_JOBS.values(), key=lambda j: j["started"])]


def get(job_id: str, with_result: bool = True) -> Optional[Dict[str, Any]]:
    with _LOCK:
        _load_once()
        job = _JOBS.get(job_id)
        return _public(job, with_result) if job else None


def claim_for_save(job_id: str) -> Optional[Dict[str, Any]]:
    """Atomically take a built week for saving, so two open tabs can't both
    save it. Returns the job WITH its result, or None if it isn't (or is no
    longer) waiting for review."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job or job["status"] != "done" or not job.get("needs_review"):
            return None
        job["status"] = "saving"
        job["updated"] = time.time()
        return _public(job, with_result=True)


def release_claim(job_id: str) -> None:
    """A save that failed: put the week back up for review."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if job and job["status"] == "saving":
            job["status"] = "done"
            job["updated"] = time.time()


def finish_review(job_id: str, outcome: str) -> Optional[Dict[str, Any]]:
    """`outcome` is "saved" or "discarded". Drops the held result."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return None
        job.update(status=outcome, needs_review=False, result=None,
                   reviewed=time.time(), updated=time.time())
        _persist(job)
        return _public(job)


def dismiss(job_id: str) -> Optional[Dict[str, Any]]:
    """Discard a week waiting for review, or clear a finished/failed notice."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return None
        if job["status"] in ("running", "saving"):
            return _public(job)          # nothing to dismiss yet
        if job["status"] == "done" and job.get("needs_review"):
            return finish_review(job_id, "discarded")
        _JOBS.pop(job_id, None)
        _persist({**job, "status": "gone"})
        return _public(job)
