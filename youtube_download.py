"""General-purpose yt-dlp downloader: paste any single video or playlist URL,
download it to a staging folder, then sort the results from the web UI — move
each file into a real media folder or delete it.

This is deliberately separate from youtube_archive.py, which is the narrow
archive agent that searches for period programme titles. This module makes no
assumptions about content: whatever URL you give it, it fetches.

Requires yt-dlp (already in requirements.txt) and ffmpeg on PATH for the odd
format that needs muxing.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# Downloads land here first for review. Under media/ which is gitignored.
STAGING_DIR = Path("media/downloads/_staging").resolve()

# Files yt-dlp writes but that aren't the media itself — hidden from the
# "staged files" listing so the user only sorts real clips.
_HIDDEN_SUFFIXES = {".part", ".ytdl", ".tmp", ".json", ".jpg", ".png", ".webp", ".description"}

# THIS BOX IS PLAYING TELEVISION WHILE IT DOWNLOADS. Left uncapped, yt-dlp
# pulls at whatever the line gives (bursts over 20 MB/s measured), and every
# byte is written straight to the NAS over CIFS — so a long playlist grab
# saturates the network and the writeback path that playout reads its own media
# through. Live 2026-08-07: a 256-file advert playlist ran for the best part of
# an hour with load average above 4 and the picture visibly degraded.
#
# A cap costs nothing that matters — nobody is watching the download finish, and
# 3 MB/s still pulls a 10 MB advert in about four seconds — while leaving
# headroom for the thing viewers ARE watching. Serial downloading (see
# download_queue) was never enough on its own: ONE unthrottled download is
# plenty to disturb playout.
_RATE_LIMIT_BYTES_PER_SEC = 3 * 1024 * 1024

# yt-dlp's progress bar goes to stdout, which this service redirects into
# tvstation.log — several hundred bytes of redrawn "[download] 12.3% of..."
# per second, per file, interleaved into the same log playout writes to. The
# UI reads progress from the hook (see the `progress` callback), not from the
# log, so the bar is pure noise and pure write amplification.
_BASE_YDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "ratelimit": _RATE_LIMIT_BYTES_PER_SEC,
    # H.264 first (this Pi plays it without strain), as one file when offered,
    # else H.264 video + AAC audio joined without re-encoding. Newer uploads
    # often have NO single-file mp4, and "best[ext=mp4]/best" alone failed
    # whole batches with "Requested format is not available" (2026-12-08).
    "format": ("best[ext=mp4][vcodec^=avc1][height<=1080]"
               "/bv*[vcodec^=avc1][height<=1080]+ba[ext=m4a]"
               "/best[ext=mp4]/bv*[height<=1080]+ba/best"),
    "merge_output_format": "mp4",
    # No player_client override: yt-dlp's own default client set is what
    # works now (2026-12-09). Forcing "android" got storyboards only, and adding
    # "tv" made the whole extraction fail with "The page needs to be reloaded".
}


def _safe_staged_path(filename: str) -> Path:
    """Resolve `filename` strictly inside STAGING_DIR, rejecting anything that
    tries to escape (path traversal, absolute paths, subdirs)."""
    name = Path(filename).name
    if not name or name != filename:
        raise ValueError("invalid filename")
    target = (STAGING_DIR / name).resolve()
    if target.parent != STAGING_DIR:
        raise ValueError("path escapes staging directory")
    return target


def list_staged() -> List[Dict[str, Any]]:
    """Media files currently sitting in the staging folder, newest first."""
    if not STAGING_DIR.exists():
        return []
    items = []
    for child in STAGING_DIR.iterdir():
        if not child.is_file() or child.suffix.lower() in _HIDDEN_SUFFIXES \
                or _INTERMEDIATE_RE.search(child.name):
            continue
        try:
            stat = child.stat()
        except OSError:
            continue
        items.append({
            "filename": child.name,
            "size": stat.st_size,
            "size_human": _human_size(stat.st_size),
            "modified": stat.st_mtime,
        })
    items.sort(key=lambda i: i["modified"], reverse=True)
    return items


# A .part younger than this may belong to a download still running.
_INCOMPLETE_MIN_AGE_SECS = 300

# yt-dlp's working pieces: separate picture/sound streams ("….f137.mp4",
# "….f140-1.m4a") and a half-done join ("….temp.mp4"). Not playable videos —
# they used to be listed among the staged files as if they were.
_INTERMEDIATE_RE = re.compile(r"\.(f\d+(-\d+)?|temp)\.[A-Za-z0-9]+$")
_VIDEO_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")


def video_id(name: str) -> Optional[str]:
    """The YouTube id in a downloaded file's name ("%(title)s [%(id)s]")."""
    ids = _VIDEO_ID_RE.findall(name)
    return ids[-1] if ids else None


def finished_ids_in(names) -> set:
    """Ids of the videos among `names` that are finished media files."""
    out = set()
    for n in names:
        if Path(n).suffix.lower() in _HIDDEN_SUFFIXES or _INTERMEDIATE_RE.search(n):
            continue
        vid = video_id(n)
        if vid:
            out.add(vid)
    return out


def tidy_pieces(finished_names, dirs) -> List[str]:
    """Once a video has finished, delete that same video's leftover pieces
    (.part/.ytdl files and yt-dlp working pieces, often from an earlier
    attempt in another format) from `dirs`. Only pieces whose id matches a
    file in `finished_names`; nothing finished is touched. Returns what went."""
    ids = finished_ids_in(finished_names)
    gone: List[str] = []
    if not ids:
        return gone
    for d in {Path(x) for x in dirs if x}:
        try:
            children = list(d.iterdir())
        except OSError:
            continue
        for child in children:
            name = child.name
            if not child.is_file():
                continue
            if child.suffix.lower() not in (".part", ".ytdl") and not _INTERMEDIATE_RE.search(name):
                continue
            if video_id(name) not in ids:
                continue
            try:
                child.unlink()
                gone.append(name)
            except OSError:
                logger.warning("Could not tidy %s", child, exc_info=True)
    if gone:
        logger.info("Tidied %d leftover piece(s) of finished downloads: %s", len(gone), ", ".join(gone[:5]))
    return gone


def list_incomplete(finished_ids: Optional[set] = None) -> List[Dict[str, Any]]:
    """Unfinished downloads left in staging: yt-dlp .part files and working
    pieces that nothing is still writing. list_staged() hides them (they are
    not playable), which left failed downloads invisible while they took up
    space on the NAS.

    `finished_ids` (videos that exist as finished files — in the library or
    staging) marks each piece `finished`: a leftover of a video that has since
    downloaded, very often under another format's name, rather than something
    still to fetch (2026-12-14: the list kept showing videos already filed)."""
    import time
    if not STAGING_DIR.exists():
        return []
    cutoff = time.time() - _INCOMPLETE_MIN_AGE_SECS
    finished_ids = set(finished_ids or ()) | finished_ids_in(p.name for p in STAGING_DIR.iterdir())
    out = []
    for child in STAGING_DIR.iterdir():
        if not child.is_file():
            continue
        if child.suffix.lower() not in (".part", ".ytdl") and not _INTERMEDIATE_RE.search(child.name):
            continue
        try:
            st = child.stat()
        except OSError:
            continue
        if st.st_mtime > cutoff:
            continue
        vid = video_id(child.name)
        out.append({"filename": child.name, "size": st.st_size,
                    "size_human": _human_size(st.st_size), "modified": st.st_mtime,
                    "video_id": vid, "finished": bool(vid and vid in finished_ids)})
    out.sort(key=lambda i: i["modified"], reverse=True)
    return out


def clear_incomplete(finished_only: bool = False,
                     finished_ids: Optional[set] = None) -> Dict[str, Any]:
    """Delete the pieces list_incomplete() reports (and only those) — or with
    `finished_only`, just the leftovers of videos that have since finished."""
    deleted, errors = [], {}
    for item in list_incomplete(finished_ids):
        if finished_only and not item["finished"]:
            continue
        try:
            (STAGING_DIR / item["filename"]).unlink()
            deleted.append(item["filename"])
        except OSError as e:
            errors[item["filename"]] = str(e)
    return {"deleted": deleted, "errors": errors}


def move_staged(filename: str, dest_dir: str) -> Path:
    """Move a staged file into `dest_dir` (created if missing). Returns the new
    path. Won't clobber an existing file — appends a counter instead."""
    src = _safe_staged_path(filename)
    if not src.is_file():
        raise FileNotFoundError(f"no staged file named {filename!r}")
    dest_root = Path(dest_dir).expanduser()
    if not dest_dir.strip():
        raise ValueError("destination folder is required")
    dest_root.mkdir(parents=True, exist_ok=True)
    if not dest_root.is_dir():
        raise NotADirectoryError(f"destination is not a folder: {dest_dir}")

    target = dest_root / src.name
    if target.exists():
        stem, suffix, n = target.stem, target.suffix, 1
        while target.exists():
            target = dest_root / f"{stem} ({n}){suffix}"
            n += 1
    shutil.move(str(src), str(target))
    return target


def delete_staged(filename: str) -> None:
    src = _safe_staged_path(filename)
    if src.is_file():
        src.unlink()


def move_staged_many(filenames: List[str], dest_dir: str) -> Dict[str, Any]:
    """Move several staged files into `dest_dir` in one go (bulk-select in the
    UI). Keeps going past a per-file failure rather than aborting the whole
    batch — returns which ones succeeded and which errored, same shape as a
    partial-success summary elsewhere in this module."""
    moved: List[str] = []
    errors: Dict[str, str] = {}
    for filename in filenames:
        try:
            move_staged(filename, dest_dir)
            moved.append(filename)
        except (ValueError, FileNotFoundError, NotADirectoryError, OSError) as e:
            errors[filename] = str(e)
    return {"moved": moved, "errors": errors}


def delete_staged_many(filenames: List[str]) -> Dict[str, Any]:
    deleted: List[str] = []
    errors: Dict[str, str] = {}
    for filename in filenames:
        try:
            delete_staged(filename)
            deleted.append(filename)
        except (ValueError, OSError) as e:
            errors[filename] = str(e)
    return {"deleted": deleted, "errors": errors}


class _ErrorLog:
    """yt-dlp logger that KEEPS its errors. With quiet/no_warnings and
    ignoreerrors on, a failed video was otherwise silent: the job came back
    "done" with nothing downloaded and the reason only as a bare stderr line in
    tvstation.log (live 2026-12-14 18:08: "ERROR: unable to download video
    data: HTTP Error 403: Forbidden", and the staged list stayed empty)."""

    def __init__(self) -> None:
        self.errors: List[str] = []

    def debug(self, msg: str) -> None:
        pass

    info = debug

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        msg = str(msg).replace("ERROR: ", "", 1).strip()
        self.errors.append(msg)
        logger.warning("yt-dlp: %s", msg)


def _run_with_retry(make_ydl, run, wanted, count_new) -> tuple:
    """Run a download, and if it came up short with errors, run it ONCE more.

    YouTube often refuses the video data part-way through (HTTP 403 on a
    format URL that has gone stale); a fresh pass re-extracts the video and
    yt-dlp resumes its .part file rather than starting again. Files already
    finished are skipped by yt-dlp on the second pass. Returns (info, errors)
    with only the errors still standing after the last pass."""
    log = _ErrorLog()
    with make_ydl(log) as ydl:
        info = run(ydl)
    if log.errors and count_new() < wanted():
        logger.info("Download came up short (%s) — trying once more", log.errors[-1])
        log = _ErrorLog()
        with make_ydl(log) as ydl:
            info = run(ydl) or info
    return info, log.errors


def download_url(url: str, progress: Optional[Callable[[Dict[str, Any]], None]] = None,
                 dest_dir: Optional[str] = None,
                 should_cancel: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
    """Download whatever `url` points at (single video or whole playlist).

    With no `dest_dir` it lands in the staging folder to be sorted afterwards;
    pass a `dest_dir` to download straight into that folder instead. Calls
    `progress(info)` as it goes, where info carries {status, current, percent,
    done, total}. Returns a summary dict.

    `should_cancel` is polled from the progress hook; when it returns True the
    download is abandoned by raising yt_dlp's DownloadCancelled, which is the
    supported way to interrupt it (there's no way to kill it from outside — the
    work happens inside yt-dlp's own loop). The caller sees that exception, so a
    cancelled job is distinguishable from a failed one."""
    import yt_dlp

    target_dir = Path(dest_dir).expanduser().resolve() if (dest_dir or "").strip() else STAGING_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    state: Dict[str, Any] = {"done": 0, "total": None, "current": None}

    def _hook(d: Dict[str, Any]) -> None:
        if should_cancel and should_cancel():
            raise yt_dlp.utils.DownloadCancelled("cancelled by operator")
        if not progress:
            return
        if d.get("status") == "downloading":
            info = d.get("info_dict") or {}
            state["current"] = info.get("title") or Path(d.get("filename", "")).name
            state["total"] = info.get("n_entries") or state["total"]
            progress({
                "status": "downloading",
                "current": state["current"],
                "percent": (d.get("_percent_str") or "").strip(),
                "done": state["done"],
                "total": state["total"],
            })
        elif d.get("status") == "finished":
            state["done"] += 1
            progress({
                "status": "processing",
                "current": state["current"],
                "percent": "100%",
                "done": state["done"],
                "total": state["total"],
            })

    ydl_opts = {
        **_BASE_YDL_OPTS,
        "ignoreerrors": True,  # one bad video in a playlist shouldn't abort the rest
        "outtmpl": str(target_dir / "%(title).100s [%(id)s].%(ext)s"),
        "progress_hooks": [_hook],
    }

    def _media_names(d: Path) -> set:
        return {p.name for p in d.iterdir()
                if p.is_file() and p.suffix.lower() not in _HIDDEN_SUFFIXES}

    before = _media_names(target_dir)
    wanted = {"n": 1}

    def _run(ydl):
        got = ydl.extract_info(url, download=True)
        if got and got.get("_type") == "playlist":
            wanted["n"] = len(got.get("entries") or [])
        return got

    info, errors = _run_with_retry(
        lambda log: yt_dlp.YoutubeDL({**ydl_opts, "logger": log}), _run,
        lambda: wanted["n"], lambda: len(_media_names(target_dir) - before))
    new_files = sorted(_media_names(target_dir) - before)
    if new_files:
        tidy_pieces(new_files, (target_dir, STAGING_DIR))

    is_playlist = bool(info and info.get("_type") == "playlist")
    return {
        "title": (info or {}).get("title"),
        "is_playlist": is_playlist,
        "requested": len((info or {}).get("entries") or []) if is_playlist else 1,
        "new_files": new_files,
        "downloaded": len(new_files),
        "errors": errors,
        "dest": str(target_dir),
        "staged": target_dir == STAGING_DIR,
    }


def download_urls(urls: List[str], progress: Optional[Callable[[Dict[str, Any]], None]] = None,
                  dest_dir: Optional[str] = None,
                  should_cancel: Optional[Callable[[], bool]] = None,
                  on_item: Optional[Callable[..., None]] = None,
                  should_skip: Optional[Callable[[int], bool]] = None) -> Dict[str, Any]:
    """Download several individually-picked video URLs (e.g. ticked from
    search results) in one job — same progress shape as download_url, just
    seeded with an explicit list, so the caller knows the total up front.

    One URL at a time, so each has its own outcome: `on_item(index, status,
    title=None, error=None, files=None)` reports "downloading", "done",
    "failed" or "skipped", and `should_skip(index)` lets one video be dropped —
    before it starts, or mid-download (its partial file stays, so fetching it
    again resumes) — while the rest carry on. `should_cancel` stops the whole
    job, as in download_url."""
    import yt_dlp

    target_dir = Path(dest_dir).expanduser().resolve() if (dest_dir or "").strip() else STAGING_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    state: Dict[str, Any] = {"done": 0, "total": len(urls), "current": None, "index": 0}
    item = on_item or (lambda *a, **k: None)

    def _hook(d: Dict[str, Any]) -> None:
        if should_cancel and should_cancel():
            raise yt_dlp.utils.DownloadCancelled("cancelled by operator")
        if should_skip and should_skip(state["index"]):
            raise yt_dlp.utils.DownloadCancelled("skipped by operator")
        if d.get("status") == "downloading":
            info = d.get("info_dict") or {}
            title = info.get("title") or Path(d.get("filename", "")).name
            if title != state["current"]:
                state["current"] = title
                item(state["index"], "downloading", title=title)
            if progress:
                progress({
                    "status": "downloading",
                    "current": state["current"],
                    "percent": (d.get("_percent_str") or "").strip(),
                    "done": state["done"],
                    "total": state["total"],
                })
        elif d.get("status") == "finished" and progress:
            progress({
                "status": "processing",
                "current": state["current"],
                "percent": "100%",
                "done": state["done"],
                "total": state["total"],
            })

    ydl_opts = {
        **_BASE_YDL_OPTS,
        "ignoreerrors": True,  # a bad video is reported, not raised
        "outtmpl": str(target_dir / "%(title).100s [%(id)s].%(ext)s"),
        "progress_hooks": [_hook],
    }

    def _media_names(d: Path) -> set:
        return {p.name for p in d.iterdir()
                if p.is_file() and p.suffix.lower() not in _HIDDEN_SUFFIXES}

    start = _media_names(target_dir)
    errors: List[str] = []
    skipped = 0
    for i, url in enumerate(urls):
        state.update(index=i, current=None)
        if should_cancel and should_cancel():
            raise yt_dlp.utils.DownloadCancelled("cancelled by operator")
        if should_skip and should_skip(i):
            item(i, "skipped")
            skipped += 1
            continue
        item(i, "downloading")
        if progress:
            progress({"status": "starting", "current": None, "percent": "",
                      "done": state["done"], "total": state["total"]})
        before = _media_names(target_dir)
        try:
            _info, errs = _run_with_retry(
                lambda log: yt_dlp.YoutubeDL({**ydl_opts, "logger": log}),
                lambda ydl, _u=url: ydl.download([_u]),
                lambda: 1, lambda: len(_media_names(target_dir) - before))
        except yt_dlp.utils.DownloadCancelled as e:
            if "skipped by operator" not in str(e):
                raise
            item(i, "skipped", title=state["current"])
            skipped += 1
            continue
        got = sorted(_media_names(target_dir) - before)
        state["done"] += 1
        if got or not errs:
            # No new file and no error: it was already there.
            if got:
                tidy_pieces(got, (target_dir, STAGING_DIR))
            item(i, "done", title=state["current"], files=got)
        else:
            item(i, "failed", title=state["current"], error=errs[-1])
            errors.append(errs[-1])
    new_files = sorted(_media_names(target_dir) - start)

    return {
        "title": None,
        "is_playlist": False,
        "requested": len(urls),
        "new_files": new_files,
        "downloaded": len(new_files),
        "skipped": skipped,
        "errors": errors,
        "dest": str(target_dir),
        "staged": target_dir == STAGING_DIR,
    }


def _human_size(n: int) -> str:
    step = 1024.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < step:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= step
    return f"{n:.1f} PB"
