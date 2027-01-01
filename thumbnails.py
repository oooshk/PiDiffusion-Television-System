"""Thumbnail extraction — a representative frame grabbed from partway into a
file, used by the Library UI and (eventually) "Coming Up Next" cards. Stored
locally under `thumbnails/<source>/<relpath>.jpg`, mirroring the metadata
sidecar layout — never written back to the source (which may be a read-only
NAS share).
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

THUMBNAIL_ROOT = Path("thumbnails")
# Wide enough for the promo card's poster panel (~800px on a 720p card), not
# just the Library grid — a 320px grab looked soft blown up on screen.
THUMBNAIL_WIDTH = 800
THUMBNAIL_FRACTION = 0.10  # grab a frame 10% into the file — usually past any black lead-in

# Where else to look when the default frame is no good — a title card, a fade,
# somebody's back, the inside of a coat. Spread across the body of the file and
# deliberately stopping at 70%: past that you start handing out the ending.
# The first entry IS THUMBNAIL_FRACTION, so "the one you already have" is
# always the first option offered and picking it changes nothing.
CANDIDATE_FRACTIONS = (THUMBNAIL_FRACTION, 0.25, 0.40, 0.55, 0.70)
# Candidates are smaller: they are only ever seen in a chooser strip, and five
# full-size grabs off a NAS-hosted film is a slow, pointless way to fill a row.
CANDIDATE_WIDTH = 320


def thumbnail_path(source_name: str, source_root: str, file_path: str) -> Path:
    """Where a file's thumbnail lives (or would live), mirroring the
    metadata-sidecar naming convention (blueprint 4.2)."""
    try:
        rel = Path(file_path).resolve().relative_to(Path(source_root).resolve())
    except ValueError:
        rel = Path(Path(file_path).name)
    return THUMBNAIL_ROOT / source_name / rel.with_suffix(".jpg")


def generate_thumbnail(file_path: str, out_path: Path, duration: Optional[float] = None,
                       fraction: float = THUMBNAIL_FRACTION,
                       width: int = THUMBNAIL_WIDTH,
                       seconds: Optional[float] = None) -> bool:
    """Extract one frame `fraction` of the way into the file. Returns True on
    success. `fraction` defaults to the 10% grab, so every existing caller is
    unaffected — it exists for the frame chooser (see candidate_paths).

    `seconds` asks for an ABSOLUTE position instead, for the leader review's
    two boundary frames: "3.5 seconds in" is the question there, and expressing
    it as a fraction would need the duration — a probe over the share for a
    number the caller never wanted."""
    from playout.asset_pipeline import probe_duration  # lazy: avoid import-time coupling

    if seconds is not None:
        seek = max(0.0, float(seconds))
    else:
        if duration is None:
            duration = probe_duration(file_path)
        fraction = min(0.95, max(0.0, float(fraction)))
        seek = max(0.0, (duration or 0.0) * fraction)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.jpg")
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", str(seek), "-i", str(file_path),
        "-frames:v", "1", "-vf", f"scale={width}:-1",
        "-q:v", "4",
        str(tmp),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        logger.warning("Thumbnail generation timed out for %s", file_path)
        return False
    if result.returncode != 0 or not tmp.exists():
        logger.warning("Thumbnail generation failed for %s: %s", file_path, result.stderr.strip())
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(out_path)
    return True


def candidate_path(base: Path, fraction: float) -> Path:
    """Where one chooser candidate lives, beside the real thumbnail it may
    replace. Named by percentage rather than index so the set can change
    without stale files pretending to be something they aren't."""
    return base.with_suffix(f".cand{int(round(fraction * 100)):02d}.jpg")


def leader_frame_path(base: Path, label: str) -> Path:
    """Where one leader-review frame lives, beside the file's real thumbnail.
    Named by what it SHOWS rather than by a timestamp, so re-detecting a file
    and getting a slightly different boundary overwrites the pair instead of
    leaving the old frames lying around pretending to be current."""
    safe = "".join(c for c in label if c.isalnum()) or "x"
    return base.with_suffix(f".leader-{safe}.jpg")


def generate_leader_frames(file_path: str, base: Path, leader_seconds: float,
                           end_seconds: float, force: bool = False):
    """The two frames that decide whether a detected leader is real.

    Deliberately NOT "the frame either side of the boundary": the boundary is
    the END of the black, so the frame just before it is black and tells you
    nothing. What answers the question is the picture being TRIMMED (a VT clock
    reading FADE/IDENT/… or a film's distributor card — black+silence detection
    cannot tell those apart, which is the whole reason a human looks) and the
    first picture KEPT, which on a real tape is the station ident.

    Returns [{label, seconds, thumbnail}, …] for the grabs that worked."""
    wanted = [
        # Mid-leader: past any fade-up, well clear of the cut.
        ("trimmed", max(0.0, float(leader_seconds) * 0.5)),
        # Just past the cut — the first thing that still airs.
        ("kept", max(0.0, float(end_seconds)) + 0.5),
    ]
    out = []
    for label, seconds in wanted:
        path = leader_frame_path(base, label)
        if force or not path.exists():
            if not generate_thumbnail(file_path, path, seconds=seconds,
                                      width=CANDIDATE_WIDTH):
                continue
        out.append({"label": label, "seconds": round(seconds, 2), "thumbnail": str(path)})
    return out


def clear_leader_frames(base: Path) -> None:
    """Drop the review pair — a scratch strip, not a second copy of anything."""
    for label in ("trimmed", "kept"):
        leader_frame_path(base, label).unlink(missing_ok=True)


def generate_candidates(file_path: str, base: Path, duration: Optional[float] = None,
                        fractions=CANDIDATE_FRACTIONS, force: bool = False):
    """Grab one small frame at each of `fractions`, for the operator to choose
    between. Returns [(fraction, path), …] for the ones that worked.

    Cached: a chooser reopened on the same file re-uses the grabs rather than
    hitting the NAS five more times. A file too short for a fraction to be
    distinct still yields a frame — ffmpeg simply seeks to the same place — so
    the strip is never mysteriously short.

    Best-effort per frame: one unreadable position costs that candidate and
    nothing else, because a chooser with four options beats an error page."""
    from playout.asset_pipeline import probe_duration

    if duration is None:
        duration = probe_duration(file_path)
    out = []
    for fraction in fractions:
        path = candidate_path(base, fraction)
        if force or not path.exists():
            if not generate_thumbnail(file_path, path, duration=duration,
                                      fraction=fraction, width=CANDIDATE_WIDTH):
                continue
        out.append((fraction, path))
    return out


def clear_candidates(base: Path, fractions=CANDIDATE_FRACTIONS) -> None:
    """Drop the chooser's working files once a choice is made — they are a
    scratch strip, not a second copy of the library."""
    for fraction in fractions:
        candidate_path(base, fraction).unlink(missing_ok=True)
