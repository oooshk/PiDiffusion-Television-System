"""When the announcer comes in over an ident, and how its music is ducked.

A continuity line is normally laid over an ident one beat in (the 1s lead in
direct_playout._clip_with_voiceover), with the ident's music ducked for as long
as the voice speaks. On a normal 8-10s ident that leaves the jingle's second
half in the clear. On a SHORT one it leaves nothing: the Channel A Christmas ident is
6.3s with its music running 0.7s-5.6s, so a 3s line from 1.0s ducked the jingle
(by overlay_duck_db, -38dB on Channel A) for almost all of its life. Operator,
2026-12-11: "on very short idents - like the xmas one, can we have it play
out its music and then do the voice overs, or duck the music at the last
second".

So for a short ident the line is moved:

  "after"        the jingle plays out untouched; the voice comes in just after
                 its music has died away, over the ident's final frame held.
  "last_second"  the voice comes in for the jingle's LAST second only, so the
                 music is at full level until then and ducks only for that
                 final second before it ends.
  "off"          the old placement (voice one beat in, music ducked under it).

What counts as short: an ident whose own run is under `short_ident_seconds`
(default 7s: the Christmas ident and most Channel B idents, never the 8-10s Channel A
regulars), or one whose run would leave under MIN_CLEAR_MUSIC seconds of the
jingle in the clear after the line at the normal placement (a long line over a
mid-length ident). Pure functions here; the ffmpeg mix itself stays in
_clip_with_voiceover.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

MODES = ("after", "last_second", "off")
DEFAULT_MODE = "after"
DEFAULT_SHORT_IDENT_SECONDS = 7.0

# An ident that would keep less than this much of its music in the clear after
# the line (at the normal placement) is short whatever its length.
MIN_CLEAR_MUSIC = 2.0
# "after": a breath between the jingle's last note and the first word, so the
# voice reads as answering the music rather than colliding with its tail.
AFTER_GAP = 0.25
# "last_second": how far before the music's end the voice comes in.
LAST_SECOND = 1.0

# Where the music "ends": the start of the silence that runs to the end of the
# track. -40dB catches the jingle's decay as it falls under the room rather
# than its last inaudible reverb (the Christmas ident: -40dB -> 5.61s, against
# -45dB -> 6.00s, when its RMS has been under -41dB since 5.3s).
SILENCE_DB = -40
SILENCE_MIN = 0.2

_music_end_cache: Dict[Tuple[str, int, int], Optional[float]] = {}


@dataclass(frozen=True)
class VoPlacement:
    vo_at: float        # seconds into the clip the voice starts
    short: bool         # the short-ident rule moved it
    mode: str           # the mode that was applied ("normal" if not short)


def is_short_ident(clip_secs: float, vo_secs: float, lead: float,
                   short_ident_seconds: float = DEFAULT_SHORT_IDENT_SECONDS) -> bool:
    """True if the line at its normal placement would bury this ident's music."""
    if clip_secs <= 0:
        return False
    if clip_secs < short_ident_seconds:
        return True
    return clip_secs - (lead + vo_secs) < MIN_CLEAR_MUSIC


def place_voiceover(*, clip_secs: float, music_end: Optional[float], vo_secs: float,
                    lead: float, mode: str = DEFAULT_MODE,
                    short_ident_seconds: float = DEFAULT_SHORT_IDENT_SECONDS,
                    force: bool = False) -> VoPlacement:
    """Where the line starts over an ident with a music bed.

    `clip_secs` is the ident's own run, `music_end` where its music dies away
    (None if it could not be measured: the clip's end stands in), `lead` the
    normal placement. Never earlier than `lead`, so a short ident never gets
    its voice sooner than a long one would."""
    if mode not in MODES:
        mode = DEFAULT_MODE
    # `force`: this ident was MARKED for it (Library > Edit > Announcer over
    # this ident), so its length does not come into it.
    if mode == "off" or not (force or is_short_ident(clip_secs, vo_secs, lead, short_ident_seconds)):
        return VoPlacement(lead, False, "normal")
    end = music_end if music_end and music_end > 0 else clip_secs
    end = min(end, clip_secs) if clip_secs > 0 else end
    if mode == "after":
        at = end + AFTER_GAP
    else:
        at = end - LAST_SECOND
    return VoPlacement(round(max(lead, at), 2), True, mode)


def duck_window(vo_at: float, vo_secs: float) -> Tuple[float, float]:
    """The span the bed is ducked for: a touch before the voice to a touch
    after it, so the dip breathes with the line (same shape as before)."""
    return max(0.0, vo_at - 0.2), vo_at + vo_secs + 0.3


def parse_music_end(silencedetect_log: str, audio_secs: Optional[float]) -> Optional[float]:
    """Where the music stops, from an ffmpeg silencedetect log: the start of a
    silence that is still running at the end of the track (no silence_end, or
    one within a frame or two of the end). None if the music runs to the end."""
    starts = [float(m) for m in re.findall(r"silence_start:\s*(-?[\d.]+)", silencedetect_log)]
    ends = [float(m) for m in re.findall(r"silence_end:\s*(-?[\d.]+)", silencedetect_log)]
    if not starts:
        return None
    last_start = starts[-1]
    if len(ends) >= len(starts):
        last_end = ends[len(starts) - 1]
        if audio_secs is None or last_end < audio_secs - 0.1:
            return None   # that silence ended; music runs on to the end
    if last_start <= 0.5:
        return None       # silent all the way through: nothing to play out
    return last_start


def music_end_seconds(path: str, audio_secs: Optional[float]) -> Optional[float]:
    """Measured end of `path`'s music, cached per file. None if it runs to the
    end, or on any failure (the caller then uses the clip's length)."""
    try:
        st = os.stat(path)
        key = (path, st.st_size, int(st.st_mtime))
    except OSError:
        return None
    if key in _music_end_cache:
        return _music_end_cache[key]
    val: Optional[float] = None
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-vn",
             "-af", f"silencedetect=n={SILENCE_DB}dB:d={SILENCE_MIN}", "-f", "null", "-"],
            capture_output=True, text=True, timeout=20)
        val = parse_music_end(r.stderr, audio_secs)
    except Exception as e:  # noqa: BLE001 — a measurement, never a failure
        logger.debug("Could not measure music end of %s: %s", path, e)
    _music_end_cache[key] = val
    return val
