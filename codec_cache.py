"""Persistent codec cache: path -> (video codec, audio codec), keyed against
file mtime/size so a replaced file re-probes.

The scheduler can be told to only place "copy-ready" content — files whose
video is already H.264, so playout stream-copies them in seconds instead of a
full re-encode (a 100-min XviD/DivX or HEVC film transcodes for ~30 min on a
Pi, and blocks the live stream from starting on a cold rebuild). Deciding that
needs each candidate's codec, and ffprobe over the NAS costs ~100-300 ms per
file, so probing the whole library every generation is not on — hence this
cache, mirroring duration_cache.py.

The AUDIO codec comes out of the very same ffprobe, and playout needs it for a
different question — "does this interstitial have a sound track at all?", see
direct_playout._with_silent_audio. It used to be probed separately and kept
only in memory, so every restart re-probed the whole short-form library. Both
answers are stored together here, so whichever caller probes a file first pays
for it and the other gets it free.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

_CACHE_PATH = Path("cache/codecs.json")
_lock = threading.Lock()
_cache: Optional[dict] = None
_dirty_since_save = 0
_SAVE_EVERY = 20

# Only H.264 stream-copies straight into our HLS pipeline; everything else
# (mpeg4/XviD/DivX, HEVC/x265, VP9, MPEG-2, ...) needs a full, slow re-encode.
_COPY_READY_CODECS = {"h264"}


def _load() -> dict:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(_CACHE_PATH.read_text())
        except Exception:  # noqa: BLE001
            _cache = {}
    return _cache


def _save() -> None:
    # Write-and-rename, not write_text: this file is written by the app AND by
    # any script or scheduler run alongside it, and a half-written one reads
    # back as unparseable JSON — which _load() quietly treats as an empty
    # cache. The cost of that is not a crash, it's the whole library being
    # re-probed over the NAS on the next start, which is the very thing this
    # cache exists to stop. os.replace is atomic within a filesystem, so a
    # reader sees either the old file or the new one.
    #
    # The temp name is unique PER CALL, not per process: two writers sharing
    # one temp path interleave into it and then rename that mess into place,
    # which is the same tear by a longer route (measured — 14 torn reads in
    # 300 with a per-pid name, 0 with this).
    tmp = None
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(_CACHE_PATH.parent),
                                   prefix=_CACHE_PATH.name + ".", suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            json.dump(_cache, fh)
        os.replace(tmp, _CACHE_PATH)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save codec cache: %s", e)
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def flush() -> None:
    global _dirty_since_save
    with _lock:
        if _cache is not None and _dirty_since_save:
            _save()
            _dirty_since_save = 0


def _cached_entry(path: str) -> Tuple[Optional[dict], Optional[str]]:
    """(entry, stamp) for `path`: the cached record when the file on disk is
    unchanged, else None — plus the stamp a fresh probe should be filed under.
    A stamp of None means the file couldn't be stat()ed at all."""
    # Remembered for a few minutes (duration_cache.memo_stat): the transcode
    # guard asks this for every candidate of every slot of a schedule build.
    import duration_cache
    st = duration_cache.memo_stat(path)
    if st is None:
        return None, None
    stamp = f"{st.st_mtime_ns}:{st.st_size}"
    with _lock:
        entry = _load().get(path)
    if entry and entry.get("stamp") == stamp:
        return entry, stamp
    return None, stamp


def _probe_into_cache(path: str, stamp: str) -> dict:
    """One ffprobe, filed under BOTH codecs.

    A probe that came back with neither codec is a failed read (unreachable
    share, unreadable file), not a verdict about the file — so it is returned
    but NOT stored, and a NAS blip re-probes next time instead of sticking
    until the file's mtime happens to change."""
    global _dirty_since_save
    from playout.asset_pipeline import _probe_av
    vcodec, acodec, _, _, pix = _probe_av(Path(path))
    entry = {"stamp": stamp, "codec": vcodec, "acodec": acodec, "pix_fmt": pix}
    if vcodec is None and acodec is None:
        return entry
    with _lock:
        cache = _load()
        cache[path] = entry
        _dirty_since_save += 1
        if _dirty_since_save >= _SAVE_EVERY:
            _save()
            _dirty_since_save = 0
    return entry


def forget(path: str) -> None:
    """Drop what we believe about `path` — for when the file at that path has
    been REPLACED by a different one (see transcode_queue, which swaps a
    converted copy into the original's place).

    Strictly speaking this is belt-and-braces: entries are keyed on mtime+size,
    so the replacement re-probes on its own. It is here so the stale record is
    actually gone rather than merely ignored, and so the next read is correct
    immediately instead of correct-by-accident."""
    global _dirty_since_save
    if not path:
        return
    with _lock:
        if _load().pop(path, None) is not None:
            _dirty_since_save += 1
            _save()
            _dirty_since_save = 0


def get_video_codec(path: str, probe: bool = True) -> Optional[str]:
    """Video codec name of `path` ("h264", "mpeg4", "hevc", ...) — from cache
    when the file is unchanged, else probed and cached. `probe=False` returns
    only what's already cached, for callers that must stay fast."""
    if not path:
        return None
    entry, stamp = _cached_entry(path)
    if entry is not None:
        return entry.get("codec")
    if not probe or stamp is None:
        return None
    return _probe_into_cache(path, stamp).get("codec")


def has_audio_track(path: str, probe: bool = True) -> Optional[bool]:
    """Whether `path` carries an audio stream. True/False when that's known,
    None when it isn't — an unreadable file, or `probe=False` with nothing
    cached.

    Tri-state deliberately: "has no sound track" and "couldn't tell" lead
    somewhere different in playout (the first wants a silenced remux built for
    it, the second wants the file left alone), and a plain bool would merge
    them into the wrong answer.

    Entries written before audio was cached carry no `acodec` key; they
    re-probe once each and are rewritten with both codecs."""
    if not path:
        return None
    entry, stamp = _cached_entry(path)
    if entry is not None and "acodec" in entry:
        return bool(entry.get("acodec"))
    if not probe or stamp is None:
        return None
    entry = _probe_into_cache(path, stamp)
    if entry.get("codec") is None and entry.get("acodec") is None:
        return None      # the probe failed — say so rather than "silent"
    return bool(entry.get("acodec"))


def get_pixel_format(path: str, probe: bool = True) -> Optional[str]:
    """Video pixel format of `path` ("yuv420p", "yuv420p10le", ...), or None
    when it isn't known — an unreadable file, `probe=False` with nothing
    cached, or an entry written before pixel formats were recorded.

    Those older entries carry no `pix_fmt` key at all, which is why this asks
    for the key rather than its value: a file genuinely probed as having no
    video stream stores None, and that is a different answer from "this record
    predates the question"."""
    if not path:
        return None
    entry, stamp = _cached_entry(path)
    if entry is not None and "pix_fmt" in entry:
        return entry.get("pix_fmt")
    if not probe or stamp is None:
        return None
    return _probe_into_cache(path, stamp).get("pix_fmt")


def get_frame_rate(path: str, probe: bool = True) -> Optional[float]:
    """Pictures a second, 0.0 if it cannot be told, None if nobody has looked."""
    if not path:
        return None
    entry, stamp = _cached_entry(path)
    if entry is not None and "fps" in entry:
        return entry["fps"]
    if stamp is None:
        # The share is asleep, not the file changed: a film must not change its
        # length for the few seconds that takes.
        with _lock:
            return (_load().get(path) or {}).get("fps")
    if not probe:
        return None
    if entry is None:
        entry = _probe_into_cache(path, stamp)
        if entry.get("codec") is None and entry.get("acodec") is None:
            return None
    from playout.asset_pipeline import probe_frame_rate
    fps = probe_frame_rate(path)
    if fps is None:
        return None
    global _dirty_since_save
    with _lock:
        _load()[path] = {**entry, "fps": fps}
        _dirty_since_save += 1
        if _dirty_since_save >= _SAVE_EVERY:
            _save()
            _dirty_since_save = 0
    return fps


def bit_depth(path: str, probe: bool = True) -> Optional[int]:
    """Bits per colour sample (8, 10, 12...), or None when unknown.

    Read off the pixel format name rather than probed separately — ffmpeg spells
    the depth into it (`yuv420p10le`, `yuv444p12le`), and a plain name with no
    digits (`yuv420p`, `nv12`) means the ordinary 8."""
    pix = get_pixel_format(path, probe=probe)
    if not pix:
        return None
    import re
    m = re.search(r"p(\d+)", pix)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return 8
    return 8


def is_copy_ready(path: str, probe: bool = True) -> bool:
    """Whether `path`'s video is H.264 (stream-copies fast into playout). An
    unknown/unprobeable codec is treated as copy-ready so a probe failure never
    silently drops a file from the schedule."""
    codec = get_video_codec(path, probe=probe)
    if codec is None:
        return True
    return codec in _COPY_READY_CODECS
