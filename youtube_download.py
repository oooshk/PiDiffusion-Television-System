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
import random
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

import youtube_login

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
    "sleep_interval_requests": 1,      # looking one video up takes several questions
    # No player_client override: yt-dlp's own default client set is what
    # works now (2026-12-09). Forcing "android" got storyboards only, and adding
    # "tv" made the whole extraction fail with "The page needs to be reloaded".
}


# YouTube stopped answering this connection on 2 January 2027 ("Sign in to
# confirm you're not a bot", 429 Too Many Requests), two days after 274 videos
# had been fetched one straight after the other. So there is a rest between two
# videos from there, and a refusal is not asked about twice: see Refused.
_REST_SECS = (30, 90)
_REFUSED_RE = re.compile(r"not a bot|HTTP Error 429|Too Many Requests|rate-limited by YouTube", re.I)
_last_youtube: Optional[float] = None      # time.monotonic() when it was last asked for one


class Refused(Exception):
    """YouTube will not answer this connection for now. It is not about the
    video, so nothing else there is worth asking for either. `arrived` is how
    many files had come before it."""
    arrived = 0


def is_youtube(url: str) -> bool:
    try:
        host = (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in ("youtube.com", "youtu.be", "youtube-nocookie.com"))


def _asked_youtube() -> None:
    global _last_youtube
    _last_youtube = time.monotonic()


def _rest(url: str, tick: Callable[[], bool], tell: Optional[Callable[[], None]] = None) -> None:
    """Before a video from YouTube: wait until the last one is a little while
    ago. `tick` is asked every second, and ends the wait by returning True or
    by raising."""
    if not is_youtube(url):
        return
    if _last_youtube is not None:
        until = _last_youtube + random.uniform(*_REST_SECS)
        if tell and until > time.monotonic():
            tell()
        while (left := until - time.monotonic()) > 0:
            if tick():
                return
            time.sleep(min(1.0, left))
    _asked_youtube()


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
    data: HTTP Error 403: Forbidden", and the staged list stayed empty).

    With `youtube`, being refused there stops yt-dlp at once: it would go on to
    ask for every other video of a playlist."""

    def __init__(self, youtube: bool = False) -> None:
        self.errors: List[str] = []
        self.youtube = youtube
        self.refused: Optional[str] = None
        self.login: Optional[youtube_login.Lent] = None

    def debug(self, msg: str) -> None:
        pass

    info = debug

    def warning(self, msg: str) -> None:
        if self.login and "cookies are no longer valid" in str(msg):
            self.login.ended = True

    def error(self, msg: str) -> None:
        msg = str(msg).replace("ERROR: ", "", 1).strip()
        self.errors.append(msg)
        logger.warning("yt-dlp: %s", msg)
        if self.youtube and _REFUSED_RE.search(msg):
            import yt_dlp
            self.refused = msg
            raise yt_dlp.utils.DownloadCancelled("refused by YouTube")


def _ydl(opts: Dict[str, Any], log: _ErrorLog):
    """yt-dlp, signed in to YouTube if there is a login for it. No other site gets that."""
    import yt_dlp
    opts = {**opts, "logger": log}
    log.login = youtube_login.lend() if log.youtube else None
    if log.login:
        opts["cookiefile"] = log.login.file
    return yt_dlp.YoutubeDL(opts)


def _pass(make_ydl, run, youtube: bool) -> tuple:
    log = _ErrorLog(youtube)
    try:
        with make_ydl(log) as ydl:
            info = run(ydl)
    except Exception:
        if not log.refused:
            raise
    finally:
        if log.login:
            log.login.give_back()
    if log.refused:
        raise Refused(log.refused)
    return info, log


def _run_with_retry(make_ydl, run, wanted, count_new, youtube: bool = False) -> tuple:
    """Run a download, and if it came up short with errors, run it ONCE more.

    YouTube often refuses the video data part-way through (HTTP 403 on a
    format URL that has gone stale); a fresh pass re-extracts the video and
    yt-dlp resumes its .part file rather than starting again. Files already
    finished are skipped by yt-dlp on the second pass. Returns (info, errors)
    with only the errors still standing after the last pass. Raises Refused, and
    does not try again, when YouTube will not have this connection."""
    info, log = _pass(make_ydl, run, youtube)
    if log.errors and count_new() < wanted():
        logger.info("Download came up short (%s) — trying once more", log.errors[-1])
        again, log = _pass(make_ydl, run, youtube)
        info = again or info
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

    youtube = is_youtube(url)

    def _tick() -> bool:
        if should_cancel and should_cancel():
            raise yt_dlp.utils.DownloadCancelled("cancelled by operator")
        return False

    def _resting() -> None:
        if progress:
            progress({"status": "resting", "current": None, "percent": "",
                      "done": state["done"], "total": state["total"]})

    def _hook(d: Dict[str, Any]) -> None:
        _tick()
        if youtube and d.get("status") == "finished":
            _asked_youtube()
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

    here = finished_ids_in(before)

    def _each(info: Dict[str, Any], *, incomplete: Any = False) -> Optional[str]:
        """Asked by yt-dlp about each video of a playlist before it looks it up."""
        if incomplete is True and info.get("_type") in ("url", "url_transparent"):
            if info.get("id") in here:
                return "already in the folder"
            _rest(url, _tick, _resting)
        return None

    if youtube:
        ydl_opts["match_filter"] = _each

    def _run(ydl):
        got = ydl.extract_info(url, download=True)
        if got and got.get("_type") == "playlist":
            wanted["n"] = len(got.get("entries") or [])
        return got

    _rest(url, _tick, _resting)
    try:
        info, errors = _run_with_retry(
            lambda log: _ydl(ydl_opts, log), _run,
            lambda: wanted["n"], lambda: len(_media_names(target_dir) - before), youtube)
    except Refused as e:
        got = sorted(_media_names(target_dir) - before)
        if got:
            tidy_pieces(got, (target_dir, STAGING_DIR))
        e.arrived = len(got)
        raise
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
    job, as in download_url. When YouTube refuses, the video in hand is reported
    as "waiting" again and Refused is raised."""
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

        def _tick(_i=i) -> bool:
            if should_cancel and should_cancel():
                raise yt_dlp.utils.DownloadCancelled("cancelled by operator")
            return bool(should_skip and should_skip(_i))

        def _resting() -> None:
            if progress:
                progress({"status": "resting", "current": None, "percent": "",
                          "done": state["done"], "total": state["total"]})
        if not _tick():
            _rest(url, _tick, _resting)
        if _tick():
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
                lambda log: _ydl(ydl_opts, log),
                lambda ydl, _u=url: ydl.download([_u]),
                lambda: 1, lambda: len(_media_names(target_dir) - before), is_youtube(url))
        except Refused:
            item(i, "waiting", title=state["current"])
            raise
        except yt_dlp.utils.DownloadCancelled as e:
            if "skipped by operator" not in str(e):
                raise
            item(i, "skipped", title=state["current"])
            skipped += 1
            continue
        finally:
            if is_youtube(url):
                _asked_youtube()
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
