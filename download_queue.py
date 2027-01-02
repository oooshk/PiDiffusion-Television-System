"""A queue for YouTube download jobs.

Downloads used to be one-at-a-time and fire-and-forget: starting a second one
while the first ran was simply refused (409), so queueing up an evening's worth
of adverts meant sitting there waiting to submit the next. This holds a list of
jobs instead — add as many as you like, watch them work through one at a time,
and cancel any of them, whether it's still waiting or already running.

Deliberately SERIAL: one worker, one download at a time. On a Pi the limit is
bandwidth and the CPU that yt-dlp's muxing needs, and this box is also playing
television — running several downloads at once would make all of them slower and
compete with playout for exactly the resources it can't spare.

Job states: queued -> running -> done | error | cancelled.

The list is saved to config/download_queue.json whenever it changes, and
resume() picks it up again at start-up, so a restart or a power cut costs at
most the video in hand its last few seconds: yt-dlp carries on from its partial
file. Until resume() has been called (tests, scripts) nothing is saved.

When YouTube refuses this connection (too many requests), the job in hand goes
back to waiting and everything from YouTube is left alone for some hours, longer
each time it says no again. Nothing is marked as failed, and other sites carry on.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

# Finished jobs are kept so the UI can show what happened, but not forever.
_HISTORY_LIMIT = 40

_lock = threading.Lock()
_jobs: List[Dict[str, Any]] = []          # newest last; queued, running and finished
_ids = itertools.count(1)
_worker: Optional[threading.Thread] = None

STORE = Path("config/download_queue.json")
# After a start the picture comes first: what was waiting holds off this long.
RESUME_AFTER_SECS = 120
_RECHECK_SECS = 15

_store: Optional[Path] = None             # where to save; None until resume()
_save_lock = threading.Lock()             # taken before _lock, never inside it
_resume_at = 0.0                          # time.monotonic() when resumed jobs may go

# Told the folder a job has put something in, so that the library looks there.
# Set by app.py. The page used to do it, so with no page open nothing downloaded
# was found, or scheduled (31 December 2026).
on_arrival: Optional[Callable[[str], None]] = None

# YouTube has refused: {"since", "until" (time.time()), "times"}. It stays after
# "until" has passed, until a video comes, so that a second refusal waits longer.
_hold: Optional[Dict[str, Any]] = None
_HOLD_HOURS = (3, 6, 12, 24)

_ACTIVE = ("queued", "running")
_FINISHED = ("done", "error", "cancelled")


def _save() -> None:
    """Write the list to disk. Call WITHOUT _lock held: a slow disk must hold up
    only the next save, not a page asking what is in the queue. Never raises —
    a list that can't be saved must not cost anyone the download."""
    if _store is None:
        return
    with _save_lock:
        with _lock:
            text = json.dumps({"jobs": [{k: v for k, v in j.items() if k != "progress"}
                                        for j in _jobs], "hold": _hold}, indent=1)
        tmp = _store.with_name(_store.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())      # a power cut must not leave it empty
            os.replace(tmp, _store)
        except OSError:
            logger.exception("Could not save the download queue")


def _restored(job: Dict[str, Any]) -> Dict[str, Any]:
    """A saved job made ready to go again. Anything that was in hand when the
    station stopped goes back to waiting; what had settled stays settled."""
    if job["kind"] not in ("url", "urls") or not isinstance(job["id"], int):
        raise ValueError("not a download job")
    out = {"url": None, "urls": [], "dest": "", "label": "", "summary": None, "error": None,
           "added_at": None, "started_at": None, "finished_at": None, "cancel": False,
           **job, "progress": None}
    if not isinstance(out["dest"], str):
        raise ValueError("no folder")
    if out["kind"] == "url" and not out["url"]:
        raise ValueError("no address")
    if out["kind"] == "urls":
        out["items"] = [{"title": None, "error": None, "skip": False, **it} for it in job["items"]]
        out["urls"] = [it["url"] for it in out["items"]]
    if out["status"] in _FINISHED:
        return out
    if out["cancel"]:
        _settle_items_locked(out, "cancelled")
        out.update(status="cancelled", finished_at=time.time())
        return out
    for it in out.get("items") or []:
        if it["status"] == "skipping" or it["skip"]:
            it["status"] = "skipped"
        elif it["status"] == "downloading":
            it["status"] = "waiting"
    out.update(status="queued", resumed=True)
    if out["kind"] == "urls" and not any(it["status"] == "waiting" for it in out["items"]):
        # It stopped between the last video and the end of the job.
        got = [it for it in out["items"] if it["status"] == "done"]
        errs = [it["error"] for it in out["items"] if it["status"] == "failed" and it["error"]]
        out.update(status="done" if got or not errs else "error", finished_at=time.time(),
                   error=None if got or not errs else errs[-1],
                   summary={"requested": len(out["items"]), "downloaded": len(got), "errors": errs,
                            "dest": out["dest"], "staged": not out["dest"]})
    return out


def resume(store: Path = STORE) -> int:
    """Pick up the list as it was when the station last stopped, and save it from
    here on. Returns how many jobs will carry on. A file that can't be read is
    put to one side, never written over."""
    global _store, _resume_at, _ids, _hold
    back = []
    hold = None
    try:
        saved = json.loads(store.read_text(encoding="utf-8"))
        hold = _restored_hold(saved.get("hold")) if isinstance(saved, dict) else None
        for job in saved["jobs"]:
            try:
                back.append(_restored(job))
            except (KeyError, TypeError, ValueError, AttributeError):
                logger.exception("Left out a saved download that makes no sense: %r", job)
    except FileNotFoundError:
        pass
    except OSError:
        # It may be perfectly good and only out of reach: leave it alone.
        logger.exception("Could not read the saved download queue; not saving this time")
        return 0
    except (ValueError, KeyError, TypeError):
        aside = store.with_name(f"{store.name}.unreadable-{int(time.time())}")
        logger.exception("The saved download queue is damaged; kept as %s", aside.name)
        try:
            os.replace(store, aside)
        except OSError:
            logger.exception("Could not put it aside; not saving this time")
            return 0
        back = []
    back.sort(key=lambda j: j["id"])
    waiting = sum(j["status"] == "queued" for j in back)
    with _lock:
        _ids = itertools.count(max([j["id"] for j in back + _jobs], default=0) + 1)
        _jobs[:0] = back
        _store = store
        _hold = hold
        _resume_at = time.monotonic() + RESUME_AFTER_SECS
        _trim_history_locked()
        if waiting:
            _ensure_worker_locked()
    _save()
    if waiting:
        logger.info("Download queue: %d job(s) carry on in %d seconds", waiting, RESUME_AFTER_SECS)
    return waiting


def _restored_hold(saved: Any) -> Optional[Dict[str, Any]]:
    """A saved refusal, or None if it makes no sense. A clock that has been put
    right since must not leave it waiting for years."""
    try:
        return {"since": float(saved["since"]), "times": max(1, int(saved["times"])),
                "until": min(float(saved["until"]), time.time() + _HOLD_HOURS[-1] * 3600)}
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _of_youtube(job: Dict[str, Any]) -> bool:
    from youtube_download import is_youtube
    return any(is_youtube(u) for u in (job["urls"] if job["kind"] == "urls" else [job["url"]]))


def _holding_locked() -> bool:
    return bool(_hold and time.time() < _hold["until"])


def hold() -> Optional[Dict[str, Any]]:
    """{"since", "until", "times"} while YouTube is being left alone, or None."""
    with _lock:
        return dict(_hold) if _holding_locked() else None


def go_now() -> bool:
    """Somebody wants to try YouTube again without waiting. False if nothing was
    being held. Should it refuse again, the next wait is the longer one."""
    with _lock:
        was = _holding_locked()
        if was:
            _hold["until"] = time.time()
    if was:
        _save()
    return was


def _refused_locked() -> None:
    """YouTube said no: leave it alone, for longer than the last time."""
    global _hold
    now = time.time()
    times = (_hold["times"] if _hold else 0) + 1
    hours = _HOLD_HOURS[min(times, len(_HOLD_HOURS)) - 1]
    _hold = {"since": _hold["since"] if _hold else now, "until": now + hours * 3600, "times": times}
    logger.warning("YouTube is refusing this connection: leaving it alone for %d hours", hours)


def _folder_is_there(dest: str) -> bool:
    """Is the disk or share this goes to connected? After a power cut the station
    can be up before the NAS, and downloading then would fail the whole list, or
    fill the Pi's own disk under the empty mount point."""
    parts = Path(dest).parts if dest else ()
    if len(parts) < 3 or parts[1] != "mnt":
        return True
    try:
        with os.scandir(Path(*parts[:3])) as inside:
            return next(inside, None) is not None
    except OSError:
        return False


def _public(job: Dict[str, Any]) -> Dict[str, Any]:
    """A job as the API returns it — everything except the internal flags."""
    out = {k: v for k, v in job.items() if k not in ("cancel", "resumed")}
    out["held"] = job["status"] == "queued" and _holding_locked() and _of_youtube(job)
    if "items" in out:
        out["items"] = [dict(it) for it in out["items"]]
    return out


def without_mix(url: str) -> str:
    """A YouTube video's link without the "mix" YouTube adds when it is opened
    from one: `&list=RD...` made a request for one video fetch 140 of them (28
    December 2026). A playlist somebody made (`list=PL...`) is left alone."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not (host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")):
            return url
        q = parse_qsl(parts.query, keep_blank_values=True)
        got = dict(q)
        if not got.get("list", "").startswith("RD") or not (got.get("v") or host == "youtu.be"):
            return url
        keep = [(k, v) for k, v in q if k not in ("list", "index", "start_radio", "pp")]
        return urlunsplit(parts._replace(query=urlencode(keep)))
    except ValueError:
        return url


def enqueue(kind: str, *, url: str = None, urls: List[str] = None,
            dest: str = None, label: str = None,
            titles: Optional[List[str]] = None) -> Dict[str, Any]:
    """Add a job. `kind` is "url" (one video or playlist) or "urls" (an explicit
    list of picked videos). Returns the job."""
    if kind not in ("url", "urls"):
        raise ValueError("kind must be 'url' or 'urls'")
    if kind == "url" and not (url or "").strip():
        raise ValueError("url is required")
    if kind == "urls" and not urls:
        raise ValueError("urls is required")
    url = without_mix(url) if url else url
    job = {
        "id": next(_ids),
        "kind": kind,
        "url": url,
        "urls": list(urls or []),
        "dest": dest or "",
        # What to call this in the list before yt-dlp has told us anything real.
        "label": label or (url if kind == "url" else f"{len(urls or [])} selected video(s)"),
        "status": "queued",
        "progress": None,
        "summary": None,
        "error": None,
        "added_at": time.time(),
        "started_at": None,
        "finished_at": None,
        "cancel": False,
    }
    if kind == "urls":
        # One entry per video, so the queue can show and skip each one.
        titles = list(titles or [])
        job["items"] = [{"url": u, "title": (titles[i] if i < len(titles) else None) or None,
                         "status": "waiting", "error": None, "skip": False}
                        for i, u in enumerate(job["urls"])]
    with _lock:
        _jobs.append(job)
        _trim_history_locked()
        _ensure_worker_locked()
    _save()
    return _public(job)


def list_jobs() -> List[Dict[str, Any]]:
    """Every job we still know about — queued and running first (in the order
    they'll run), then finished ones newest-first, which is how the UI shows
    them."""
    with _lock:
        active = [_public(j) for j in _jobs if j["status"] in _ACTIVE]
        done = [_public(j) for j in _jobs if j["status"] in _FINISHED]
    done.reverse()
    return active + done


def asked_for() -> Dict[str, Dict[str, Any]]:
    """{video id: {"kind": "queued", "path", "name"}} for picked videos that are
    waiting, arriving or lately arrived. The library does not know them until
    its next scan, so without this the next batch would fetch them again."""
    from library_index import video_id_from_url
    out = {}
    with _lock:
        for j in _jobs:
            for it in j.get("items") or []:
                vid = video_id_from_url(it["url"])
                on_its_way = j["status"] in _ACTIVE and it["status"] in ("waiting", "downloading")
                if vid and not it["skip"] and (on_its_way or it["status"] == "done"):
                    out[vid] = {"kind": "queued", "path": j["dest"], "name": it["title"] or it["url"]}
    return out


def current_job() -> Optional[Dict[str, Any]]:
    """The running job, or the most recent finished one — what the original
    single-job status endpoint reports, so the existing UI keeps working."""
    with _lock:
        for j in _jobs:
            if j["status"] == "running":
                return _public(j)
        # Most recent by when it actually FINISHED, not by list position — a job
        # cancelled while still queued finishes before one that was already
        # running, so list order isn't chronological.
        finished = [j for j in _jobs if j["status"] in _FINISHED]
        if finished:
            return _public(max(finished, key=lambda j: j.get("finished_at") or 0))
    return None


def cancel(job_id: int) -> Dict[str, Any]:
    """Cancel a queued or running job.

    A queued one is dropped before it starts. A running one has its flag set and
    is abandoned at the next progress callback — yt-dlp can only be interrupted
    from inside its own loop (see youtube_download.download_url's
    should_cancel), so the job stays "running" for a moment until it notices.
    Whatever it had already finished downloading stays on disk; only the clip in
    flight is abandoned."""
    with _lock:
        job = next((j for j in _jobs if j["id"] == job_id), None)
        if job is None:
            raise KeyError(f"no download job {job_id}")
        if job["status"] in _FINISHED:
            raise ValueError(f"job {job_id} has already finished ({job['status']})")
        job["cancel"] = True
        if job["status"] == "queued":
            job.update({"status": "cancelled", "finished_at": time.time()})
        out = _public(job)           # running: the worker will notice shortly
    _save()
    return out


def skip_item(job_id: int, index: int) -> Dict[str, Any]:
    """Drop one video from a multi-video job and let the rest carry on. One
    still waiting is skipped when its turn comes; the one downloading is
    abandoned at its next progress callback (its partial file stays, so
    fetching it again resumes it)."""
    with _lock:
        job = next((j for j in _jobs if j["id"] == job_id), None)
        if job is None:
            raise KeyError(f"no download job {job_id}")
        items = job.get("items") or []
        if not 0 <= index < len(items):
            raise KeyError(f"job {job_id} has no item {index}")
        it = items[index]
        if job["status"] in _FINISHED or it["status"] not in ("waiting", "downloading"):
            raise ValueError("That video has already finished")
        it["skip"] = True
        if it["status"] == "waiting":
            it["status"] = "skipped"
        else:
            it["status"] = "skipping"
        # Every video skipped before the job started: nothing left to do.
        if job["status"] == "queued" and all(
                i["skip"] or i["status"] not in ("waiting", "downloading") for i in items):
            job.update({"status": "cancelled", "finished_at": time.time()})
        out = _public(job)
    _save()
    return out


def retry(job_id: int, index: Optional[int] = None) -> Dict[str, Any]:
    """Ask again for one video that failed, or for every one in the job that did.
    They join the back of the queue as a job of their own, for the same folder;
    here they are marked as tried again, so that nobody asks twice."""
    with _lock:
        job = next((j for j in _jobs if j["id"] == job_id), None)
        if job is None:
            raise KeyError(f"no download job {job_id}")
        items = job.get("items") or []
        if index is not None and not 0 <= index < len(items):
            raise KeyError(f"job {job_id} has no item {index}")
        if job["kind"] == "url":
            again = []
            if job["status"] != "error" or job.get("retried"):
                raise ValueError("That download has not failed")
            job["retried"] = True
        else:
            again = [it for it in (items if index is None else [items[index]])
                     if it["status"] == "failed"]
            if not again:
                raise ValueError("Nothing there has failed")
            for it in again:
                it["status"] = "retried"
        dest, url = job["dest"], job["url"]
    if not again:
        return enqueue("url", url=url, dest=dest)
    return enqueue("urls", urls=[it["url"] for it in again], dest=dest,
                   titles=[it["title"] for it in again],
                   label=f"{len(again)} video{'' if len(again) == 1 else 's'} tried again")


def clear_finished() -> int:
    """Drop finished jobs from the list. Returns how many went."""
    global _jobs
    with _lock:
        keep = [j for j in _jobs if j["status"] in _ACTIVE]
        n = len(_jobs) - len(keep)
        _jobs = keep
    _save()
    return n


def _trim_history_locked() -> None:
    global _jobs
    finished = [j for j in _jobs if j["status"] in _FINISHED]
    if len(finished) <= _HISTORY_LIMIT:
        return
    drop = {id(j) for j in finished[:len(finished) - _HISTORY_LIMIT]}
    _jobs = [j for j in _jobs if id(j) not in drop]


def _ensure_worker_locked() -> None:
    global _worker
    if _worker is not None and _worker.is_alive():
        return
    _worker = threading.Thread(target=_run_worker, name="download-queue", daemon=True)
    _worker.start()


def _may_start(job: Dict[str, Any]) -> bool:
    """One picked up from before a restart waits for the station to settle and
    for its disk; one just asked for goes straight away, unless it is from
    YouTube and that is being left alone."""
    if hold() and _of_youtube(job):
        return False
    return not job.get("resumed") or (
        time.monotonic() >= _resume_at and _folder_is_there(job["dest"]))


def _arrived(job: Dict[str, Any], got: Any = 0) -> None:
    """Before a job is called finished: have the library look in its folder, if
    this run put anything there. Never the download's loss if it cannot."""
    if not got or on_arrival is None or not job.get("dest"):
        return
    try:
        on_arrival(str(job["dest"]))
    except Exception:  # noqa: BLE001
        logger.exception("Could not have the library look in %s", job["dest"])


def _run_worker() -> None:
    """Take jobs in order until the queue empties, then exit — a fresh worker is
    started by the next enqueue(), so an idle system isn't holding a thread."""
    global _hold
    import youtube_download

    # Downloading is never more urgent than the picture on air. os.nice() is
    # per-thread on Linux, so this lowers only this worker: whenever playout and
    # a download want the CPU at the same moment (yt-dlp's muxing is the
    # expensive part), the scheduler hands it to playout. Best-effort — a
    # platform that won't do it must not cost us the download.
    try:
        os.nice(10)
    except Exception:  # noqa: BLE001
        logger.debug("Could not lower download worker priority", exc_info=True)

    while True:
        with _lock:
            waiting = [j for j in _jobs if j["status"] == "queued"]
            if not waiting:
                return
        # Asked outside the lock: a share that is away can take a while to say so.
        job = next((j for j in waiting if _may_start(j)), None)
        if job is None:
            time.sleep(_RECHECK_SECS)
            continue
        with _lock:
            if job["status"] != "queued":     # cancelled meanwhile
                continue
            job.update({"status": "running", "started_at": time.time(),
                        "progress": {"status": "starting"}})
            job_id = job["id"]
            # What settled before a restart is not asked for again.
            todo = [i for i, it in enumerate(job.get("items") or [])
                    if it["status"] not in ("done", "failed", "retried")]
            before = sum(it["status"] == "done" for it in job.get("items") or [])
        _save()

        def on_progress(info, _j=job):
            with _lock:
                _j["progress"] = info

        def should_cancel(_j=job):
            with _lock:
                return bool(_j["cancel"])

        try:
            if job["kind"] == "url":
                summary = youtube_download.download_url(
                    job["url"], progress=on_progress, dest_dir=job["dest"],
                    should_cancel=should_cancel)
            else:
                def on_item(i, status, title=None, error=None, files=None, _j=job, _todo=todo):
                    global _hold
                    with _lock:
                        if status == "done" and files and youtube_download.is_youtube(_j["items"][_todo[i]]["url"]):
                            _hold = None
                        it = _j["items"][_todo[i]]
                        it["status"] = status
                        if title:
                            it["title"] = title
                        if error:
                            it["error"] = error
                        if files:
                            it["files"] = files
                    _save()

                def should_skip(i, _j=job, _todo=todo):
                    with _lock:
                        return bool(_j["items"][_todo[i]]["skip"])

                summary = youtube_download.download_urls(
                    [job["urls"][i] for i in todo], progress=on_progress, dest_dir=job["dest"],
                    should_cancel=should_cancel, on_item=on_item, should_skip=should_skip)
        except youtube_download.Refused as e:
            _arrived(job, e.arrived or sum(it["status"] == "done" for it in job.get("items") or []) - before)
            with _lock:
                if e.arrived or sum(it["status"] == "done" for it in job.get("items") or []) > before:
                    _hold = None                 # it had been answering: this is a new refusal
                _refused_locked()
                job.update(_restored(job))       # back to waiting, as after a restart
            _save()
            continue
        except Exception as e:  # noqa: BLE001
            cancelled = _is_cancellation(e)
            _arrived(job, sum(it["status"] == "done" for it in job.get("items") or []) - before)
            if not cancelled:
                logger.exception("Download job %s failed (%s)", job_id, job["label"])
            with _lock:
                _settle_items_locked(job, "cancelled" if cancelled else "failed")
                job.update({
                    "status": "cancelled" if cancelled else "error",
                    "error": None if cancelled else str(e),
                    "progress": None,
                    "finished_at": time.time(),
                })
            _save()
            continue
        _arrived(job, (summary or {}).get("downloaded"))
        if before and summary:
            summary["downloaded"] = (summary.get("downloaded") or 0) + before
            summary["requested"] = len(job["items"])
        with _lock:
            # A cancel that landed in the gap between the last progress callback
            # and the return still counts as cancelled, not done.
            if (summary or {}).get("downloaded") and job["kind"] == "url" and _of_youtube(job):
                _hold = None
            cancelled = bool(job["cancel"])
            errs = (summary or {}).get("errors") or []
            # Nothing arrived and yt-dlp said why: that is a failure, not a
            # "done, 0 file(s)" (2026-12-14 — a 403 mid-download read as done).
            failed = not cancelled and errs and not (summary or {}).get("downloaded")
            _settle_items_locked(job, "cancelled")
            job.update({"status": "cancelled" if cancelled else ("error" if failed else "done"),
                        "error": (f"{errs[-1]} (tried twice — any partial file stays in staging, "
                                  f"and downloading it again resumes it)") if failed else None,
                        "summary": summary, "progress": None,
                        "finished_at": time.time()})
        _save()


def _settle_items_locked(job: Dict[str, Any], unfinished: str) -> None:
    """A job has ended: no video in it may still read as waiting or in hand."""
    for it in job.get("items") or []:
        if it["status"] == "skipping":
            it["status"] = "skipped"
        elif it["status"] in ("waiting", "downloading"):
            it["status"] = unfinished


def _is_cancellation(exc: BaseException) -> bool:
    try:
        import yt_dlp
        if isinstance(exc, yt_dlp.utils.DownloadCancelled):
            return True
    except Exception:  # noqa: BLE001
        pass
    # yt-dlp sometimes re-wraps a hook exception, so fall back to the message.
    return "cancelled by operator" in str(exc)
