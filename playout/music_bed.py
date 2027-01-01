"""A music bed running under a whole sequence, not under one card.

Sequences are played as a run of separate clips handed to mpv one after
another. Mixing a track into each clip independently would restart it every
few seconds, which sounds like a fault rather than a music bed — so the track
is sliced: clip one gets the first N seconds, clip two starts where clip one
left off, and so on. Played back to back the result is one continuous piece of
music across the whole run, which is how a real start-up or closedown sounded.

The clip's own audio is kept and the music sits under it, so an announcement
or a card's own sound still comes through.

Video is COPIED, never re-encoded — only the audio is rebuilt. Cards are
seconds long, so this costs very little, and the picture is untouched.

Everything is cached on the (clip, track, level, offset) it was built from, so
a sequence that runs nightly builds its bed once.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

CACHE_DIR = Path("cache/music_bed")

# Long enough that no realistic sequence runs past the end of a track before
# the loop takes over, short enough that ffmpeg does not sit there looping a
# file forever if a duration probe ever comes back wrong.
_MAX_LOOPS = 200


def _duration(path: str) -> float:
    try:
        import duration_cache
        return float(duration_cache.get_duration(path) or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def apply(files: List[str], track: str, volume_db: float = -12.0) -> List[str]:
    """`files` with a continuous music bed mixed under them.

    Returns the originals unchanged on any failure — a sequence that airs
    without its music is a disappointment, one that fails to air is a fault.
    """
    if not files or not track:
        return files
    if not Path(track).exists():
        logger.warning("Music bed track is missing: %s", track)
        return files

    out: List[str] = []
    offset = 0.0
    for src in files:
        dur = _duration(src)
        mixed = _mix_one(src, track, volume_db, offset)
        out.append(mixed or src)
        # Advance even when a clip failed to mix, so the music stays in step
        # with the pictures rather than repeating the same few seconds.
        offset += dur if dur > 0 else 0.0
    return out


def _mix_one(src: str, track: str, volume_db: float, offset: float) -> Optional[str]:
    """One clip with `track` mixed under it, starting `offset` into the track."""
    try:
        st = Path(src).stat()
    except OSError:
        return None
    key = f"{src}|{st.st_mtime_ns}|{st.st_size}|{track}|{volume_db}|{offset:.2f}"
    dest = CACHE_DIR / f"bed_{hashlib.md5(key.encode()).hexdigest()}.mp4"
    if dest.exists():
        return str(dest)

    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        # -stream_loop before the input loops the track; -ss after it seeks
        # into that looped stream, which is what makes clip N carry on from
        # where clip N-1 stopped.
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", src,
            "-stream_loop", str(_MAX_LOOPS), "-ss", f"{offset:.3f}", "-i", track,
            "-filter_complex",
            # The clip may have no audio at all (many idents don't), so its own
            # track is not assumed — anullsrc stands in and the music still
            # plays. amix's `duration=first` ends on the picture, not the music.
            f"[1:a]volume={volume_db}dB[bed];"
            f"[0:a][bed]amix=inputs=2:duration=first:dropout_transition=0[a]",
            "-map", "0:v", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
            "-shortest", "-movflags", "+faststart", str(dest),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if r.returncode != 0 or not dest.exists():
            # Most likely cause: the clip genuinely has no audio stream, so
            # [0:a] does not exist. Retry with silence standing in for it.
            dest.unlink(missing_ok=True)
            cmd_silent = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", src,
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-stream_loop", str(_MAX_LOOPS), "-ss", f"{offset:.3f}", "-i", track,
                "-filter_complex",
                f"[2:a]volume={volume_db}dB[bed];"
                f"[1:a][bed]amix=inputs=2:duration=first:dropout_transition=0[a]",
                "-map", "0:v", "-map", "[a]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                "-shortest", "-movflags", "+faststart", str(dest),
            ]
            r2 = subprocess.run(cmd_silent, capture_output=True, text=True, timeout=180)
            if r2.returncode != 0 or not dest.exists():
                logger.error("Music bed failed for %s: %s", Path(src).name,
                             (r2.stderr or r.stderr or "").strip()[:300])
                dest.unlink(missing_ok=True)
                return None
        return str(dest)
    except Exception:  # noqa: BLE001 — never let a music bed sink a sequence
        logger.exception("Music bed failed for %s", src)
        dest.unlink(missing_ok=True)
        return None


def resolve_track(music: dict, media_scanner=None) -> Optional[str]:
    """A playable path from a sequence's `music` setting: an explicit `path`,
    or a random pick from a named media `source`."""
    if not music:
        return None
    path = (music.get("path") or "").strip()
    if path:
        return path if Path(path).exists() else None
    source = (music.get("source") or "").strip()
    if source and media_scanner is not None:
        try:
            item = media_scanner.get_random_from_source(source)
        except Exception:  # noqa: BLE001
            logger.warning("Could not pick a music-bed track from %r", source)
            return None
        if item and item.get("path"):
            return item["path"]
    return None
