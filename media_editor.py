"""Split or trim media files in place from the Library — mainly to cut a file
that combines several adverts into one-advert-per-file, or to lop an unwanted
head/tail off a clip.

Cuts are RE-ENCODED (x264 + aac, veryfast) rather than stream-copied: stream
copy can only cut on keyframes, which lands the boundary seconds away from where
you asked and would leave a frozen/black lead-in on the next piece. These files
are short (a few minutes of adverts), so re-encoding them offline is cheap and
gives frame-accurate boundaries. New files land next to the original with a
suffixed name ("<stem> - 1.mp4", "<stem> (trimmed).mp4"); the original is left
untouched for the operator to delete once happy, unless they ask for it to be
replaced or deleted, and then only once every new file is there and as long as it
should be.

A long file takes minutes, so the page does not wait: start() puts the work in a
queue, one file at a time, and jobs() says how each is getting on.
"""

from __future__ import annotations

import itertools
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from playout.asset_pipeline import COLOR_ARGS

logger = logging.getLogger(__name__)

# Re-encode settings — match the pipeline's general "veryfast x264 + aac" choice.
_VCODEC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", *COLOR_ARGS]
_ACODEC = ["-c:a", "aac", "-b:a", "160k"]


def probe_duration(path: str) -> Optional[float]:
    """Total duration in seconds (ffprobe), or None."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=60)
        return float(out.stdout.strip())
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not probe duration of %s: %s", path, e)
        return None


# Single-frame previews for the Library's split/trim timeline. Cached on disk
# keyed by (file identity, time, width) — a filmstrip re-requests the same
# frames constantly as the operator scrolls and zooms, and re-running ffmpeg
# each time would make the timeline crawl on a Pi.
_FRAME_CACHE = Path("cache/frames")
_FRAME_MAX_WIDTH = 480


def _frame_key(src: Path, t: float, width: int) -> str:
    import hashlib
    try:
        st = src.stat()
        ident = f"{src}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        ident = str(src)
    return hashlib.md5(f"{ident}|{t:.2f}|{width}".encode()).hexdigest()


def frame_at(path: str, t: float, width: int = 160) -> Optional[Path]:
    """A single JPEG frame `t` seconds into `path`, scaled to `width` px wide.
    Returns the cached file path, or None if it couldn't be extracted.

    Uses INPUT seeking (-ss before -i) so seeking a 90-minute film is a jump,
    not a decode-from-zero — the difference between a timeline that scrubs and
    one that's unusable. Frame accuracy doesn't matter here (it's a thumbnail;
    the actual cut is made frame-accurately by _cut), so the fast path is the
    right trade."""
    src = Path(path)
    if not src.exists():
        return None
    width = max(40, min(int(width or 160), _FRAME_MAX_WIDTH))
    t = max(0.0, float(t))
    out = _FRAME_CACHE / f"{_frame_key(src, t, width)}.jpg"
    if out.exists() and out.stat().st_size > 0:
        return out
    _FRAME_CACHE.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.jpg")
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{t:.3f}", "-i", str(src),
        "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "5",
        str(tmp),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    except subprocess.TimeoutExpired:
        logger.warning("Frame extract timed out: %s @ %.2fs", src.name, t)
        tmp.unlink(missing_ok=True)
        return None
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        # Seeking past the end (or into a damaged tail) is normal at the very
        # end of a file — the timeline just shows a gap there.
        tmp.unlink(missing_ok=True)
        return None
    tmp.replace(out)
    return out


def _unique(path: Path) -> Path:
    """First non-existing variant of `path` — appends ' (2)', ' (3)', ... before
    the suffix so a repeated split never clobbers earlier output."""
    if not path.exists():
        return path
    stem, suffix, parent = path.stem, path.suffix, path.parent
    n = 2
    while True:
        cand = parent / f"{stem} ({n}){suffix}"
        if not cand.exists():
            return cand
        n += 1


def _cut(src: Path, start: float, end: Optional[float], dest: Path,
         on_secs: Callable[[float], None] = lambda done: None) -> bool:
    """Re-encode the [start, end) span of `src` into `dest`. end=None → to EOF.
    `-ss`/`-to` are placed AFTER `-i` so they count in decoded output time
    (frame-accurate), not input-seek time. `on_secs` is told how much is made.
    `dest` appears only when it is whole."""
    # Niced, and held to two threads: a trim is a full re-encode of the whole
    # programme, and at full priority it took the CPU from transmission — 7
    # dropped frames a second on the programme on air while a 31-minute Dick
    # Emery was trimmed (2026-12-13 20:11).
    cmd = ["nice", "-n", "10", "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(src),
           "-ss", f"{max(0.0, start):.3f}"]
    if end is not None:
        cmd += ["-to", f"{end:.3f}"]
    part = dest.with_name(".part-" + dest.name)
    cmd += [*_VCODEC, *_ACODEC, "-threads", "2", "-movflags", "+faststart", "-nostats", "-progress", "pipe:1", str(part)]
    said: List[str] = []
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    listen = threading.Thread(target=lambda: said.append(p.stderr.read()), daemon=True)
    listen.start()
    for line in p.stdout:
        key, _, value = line.strip().partition("=")
        if key == "out_time_us" and value.isdigit():
            on_secs(int(value) / 1e6)
    code = p.wait()
    listen.join(5)
    if code != 0:
        logger.error("Cut failed (%s → %s): %s", src.name, dest.name, "".join(said).strip()[-600:])
        part.unlink(missing_ok=True)
        return False
    part.replace(dest)
    return True


def _as_long_as(path: Path, want: Optional[float]) -> bool:
    """Did the whole span come out? A damaged file can end a cut early without an
    error, and the original must not go then."""
    if not want:
        return False
    got = probe_duration(str(path))
    return got is not None and got >= want - max(2.0, want * 0.02)


def suggest_split_points(path: str, min_confidence: float = 0.6) -> Dict:
    """Candidate split times (seconds) for a combined file — the black+silence
    boundaries between adverts, from break_detection. Returns
    {duration, points: [float, ...]} (points sorted, de-duplicated)."""
    import break_detection
    duration = probe_duration(path)
    cands = break_detection.detect_breaks(path) or []
    pts = sorted({round(c["time"], 1) for c in cands if c.get("confidence", 0) >= min_confidence})
    # Drop any that sit right at the very start/end (nothing to split off there).
    if duration:
        pts = [p for p in pts if 1.0 < p < duration - 1.0]
    return {"duration": duration, "points": pts}


def split(path: str, times: List[float], delete_original: bool = False,
          on_secs: Callable[[float], None] = lambda done: None) -> Dict:
    """Split `path` into consecutive segments at the given cut `times` (seconds).
    N cut points → N+1 files named "<stem> - 1.mp4" … in the same folder.
    `delete_original`, if set, removes the source once every segment has cut
    successfully (anything already scheduled/referenced by the old filename
    will dangle — the caller's UI should say so). Returns
    {outputs: [paths], error?}."""
    src = Path(path)
    if not src.is_file():
        return {"error": "File not found"}
    duration = probe_duration(path)
    cuts = sorted({round(float(t), 3) for t in times if float(t) > 0})
    if duration:
        cuts = [c for c in cuts if 0 < c < duration]
    if not cuts:
        return {"error": "No valid split points inside the file"}

    bounds = [0.0, *cuts, duration if duration else None]
    outputs: List[str] = []
    whole = True
    for i in range(len(bounds) - 1):
        start, end = bounds[i], bounds[i + 1]
        dest = _unique(src.with_name(f"{src.stem} - {i + 1}{src.suffix}"))
        if not _cut(src, start, end, dest, lambda done, start=start: on_secs(start + done)):
            return {"error": f"Encoding segment {i + 1} failed", "outputs": outputs}
        outputs.append(str(dest))
        whole = whole and _as_long_as(dest, end - start if end is not None else None)
    logger.info("Split %s into %d segments", src.name, len(outputs))
    if delete_original and not whole:
        logger.error("Split of %s came out short: the original is kept", src.name)
        return {"outputs": outputs, "warning": "The parts came out shorter than they should, so the original was kept."}
    if delete_original:
        src.unlink(missing_ok=True)
        logger.info("Deleted original after split: %s", src.name)
    return {"outputs": outputs}


def trim(path: str, start: float, end: Optional[float],
         delete_original: bool = False, replace_original: bool = False,
         on_secs: Callable[[float], None] = lambda done: None) -> Dict:
    """Keep only the [start, end] span of `path`, writing "<stem> (trimmed).mp4"
    alongside it. end=None keeps to the end.

    `replace_original` deletes the source and renames the trimmed cut BACK to
    the original's exact filename/path once encoding succeeds — so anything
    already pointing at that path (a schedule entry, a media-source scan)
    keeps resolving, now to the trimmed content, with no further changes
    needed. `delete_original` alone just removes the source, leaving the
    trimmed cut under its own "(trimmed)" name (anything referencing the old
    filename will dangle). `replace_original` implies delete — ignored if
    both are set inconsistently, replace wins.

    Returns {output: path, error?} — `output` is the original's path when
    replace_original was used, else the new "(trimmed)" path."""
    src = Path(path)
    if not src.is_file():
        return {"error": "File not found"}
    duration = probe_duration(path)
    start = max(0.0, float(start))
    end_v = float(end) if end not in (None, "") else None
    if end_v is not None:
        if duration:
            end_v = min(end_v, duration)
        if end_v <= start:
            return {"error": "End must be after start"}
    if start <= 0 and (end_v is None or (duration and end_v >= duration - 0.05)):
        return {"error": "That keeps the whole file. Set where it should start or end first"}
    dest = _unique(src.with_name(f"{src.stem} (trimmed){src.suffix}"))
    if not _cut(src, start, end_v, dest, on_secs):
        return {"error": "Encoding failed"}
    logger.info("Trimmed %s -> %s", src.name, dest.name)
    until = end_v if end_v is not None else duration
    if (replace_original or delete_original) and not _as_long_as(dest, until - start if until else None):
        logger.error("Trim of %s came out short: the original is kept", src.name)
        return {"output": str(dest), "replaced": False,
                "warning": f"The trimmed file came out shorter than it should, so the original was kept. The cut is saved as {dest.name}."}
    if replace_original:
        # The swap works even while the file is being PLAYED: on this station's
        # shares (measured, CIFS and local alike) unlinking a file another
        # process holds open succeeds, that process goes on reading the old
        # content to the end, and the path then resolves to the new file. So a
        # programme on air finishes normally and the trim takes effect from its
        # next showing. What that leaves exposed is the reload at the next ad
        # break, which is guarded in playout — see
        # DirectPlayout._media_replaced.
        #
        # Not every server allows it, though (a stricter SMB share answers a
        # delete-on-open with a sharing violation), and by this point the
        # re-encode has already been paid for. Failing here used to raise
        # straight out of the request: no trimmed file the operator could find,
        # minutes of encoding wasted, and a stray "(trimmed)" left behind.
        try:
            src.unlink(missing_ok=True)
            dest.rename(src)
        except OSError as e:
            logger.error("Could not replace %s with the trimmed cut: %s", src.name, e)
            return {"output": str(dest), "replaced": False,
                    "warning": (f"The trimmed file was made, but {src.name} could not be "
                                f"replaced ({e.strerror or e}). It is in use, or the share "
                                f"refused it. The cut is saved as {dest.name}.")}
        logger.info("Replaced original with trimmed cut: %s", src.name)
        return {"output": str(src), "replaced": True}
    if delete_original:
        src.unlink(missing_ok=True)
        logger.info("Deleted original after trim: %s", src.name)
    return {"output": str(dest)}


# --- in the background -------------------------------------------------------
# One at a time: each is a full encode, and transmission has first call on the box.
_jobs: List[Dict[str, Any]] = []
_ids = itertools.count(1)
_guard = threading.Lock()
_wake = threading.Condition(_guard)
_worker: Optional[threading.Thread] = None
_KEEP_SECS = 15 * 60                    # how long a finished one is still told of


def start(kind: str, path: str, after: Callable[[Dict], None] = lambda result: None, **options) -> Dict[str, Any]:
    """Queue a "trim" or "split" with that function's own options, and return at
    once. `after` is given its result before the job counts as finished.
    ValueError if that file is in the queue already."""
    global _worker
    with _guard:
        if any(j["path"] == path and j["state"] in ("waiting", "running") for j in _jobs):
            raise ValueError("That file is being cut already")
        job = {"id": next(_ids), "kind": kind, "path": path, "name": Path(path).name, "state": "waiting", "percent": 0,
               "seconds_left": None, "result": None, "ended": None, "_options": options, "_after": after}
        _jobs[:] = [j for j in _jobs if j["path"] != path]      # an earlier cut of the same file
        _jobs.append(job)
        if not (_worker and _worker.is_alive()):
            _worker = threading.Thread(target=_work, daemon=True, name="media-editor")
            _worker.start()
        _wake.notify()
        return _shown(job)


def _shown(job: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in job.items() if not k.startswith("_")}


def jobs() -> List[Dict[str, Any]]:
    """What is waiting, running and lately finished, oldest first."""
    with _guard:
        _jobs[:] = [j for j in _jobs if not j["ended"] or time.time() - j["ended"] < _KEEP_SECS]
        return [_shown(j) for j in _jobs]


def _span(kind: str, path: str, options: Dict[str, Any]) -> float:
    """Seconds of picture the job has to make."""
    length = probe_duration(path) or 0.0
    if kind == "split":
        return length
    end = options.get("end")
    return max(0.0, min(length, float(end)) if end not in (None, "") else length) - max(0.0, float(options.get("start") or 0))


def _work() -> None:
    while True:
        with _wake:
            job = next((j for j in _jobs if j["state"] == "waiting"), None)
            if job is None:
                _wake.wait()
                continue
            job["state"] = "running"
        began = time.monotonic()
        try:
            span = _span(job["kind"], job["path"], job["_options"])

            def on_secs(done: float) -> None:
                if span > 0 and done > 0:
                    share = min(0.99, done / span)
                    job["percent"] = int(share * 100)
                    if time.monotonic() - began > 5:
                        job["seconds_left"] = int((time.monotonic() - began) * (1 - share) / share)
            result = {"trim": trim, "split": split}[job["kind"]](job["path"], on_secs=on_secs, **job["_options"])
            job["_after"](result)
        except Exception as e:  # noqa: BLE001 - told on the page
            logger.exception("%s of %s failed", job["kind"], job["name"])
            result = {"error": f"It failed: {e}"}
        with _guard:
            job.update(result=result, seconds_left=None, ended=time.time(), percent=100,
                       state="failed" if result.get("error") else "done")
