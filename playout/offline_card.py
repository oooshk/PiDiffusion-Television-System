"""The caption that goes out when the library isn't there.

A power cut takes the Pi and the NAS down together, and they do not come back
together — the Pi is up in seconds, the shares take minutes or may not return
at all without help. In that window the station has a schedule, a clock and no
media, which on 2026-08-04 meant it sat re-tuning the same slot every couple of
seconds with nothing on screen worth watching.

A real station would put up an apology caption, so that is what this is.

**Everything here must work with no NAS whatsoever.** That is the whole point,
and it is easy to break by accident: no source file, no library thumbnail, no
Producer template (those live in config but can reference NAS images), no
font from a share. Just ffmpeg's own `color` source, drawtext with a font from
the local `fonts/` directory, and a caption. If you add anything to this file,
ask first whether it still renders with both shares unplugged.

Cached on disk, and rebuilt when the wording changes — the filename carries a
hash of the text, so a station rename doesn't leave the old name on air.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
from pathlib import Path
from typing import Optional, Sequence

import station_identity
from .asset_pipeline import COLOR_ARGS, WIDTH, HEIGHT, FPS

logger = logging.getLogger(__name__)

_CARD_DIR = Path("graphics/offline")
# Long enough that looping it is not a visible cut, short enough to build in a
# couple of seconds on a Pi that may itself be mid-recovery.
_DURATION_SECONDS = 30
# A font that is definitely on local disk. The DejaVu path is the Debian
# default and `fonts/` is this project's own; either way, never a share.
_FONT_CANDIDATES = (
    "fonts/Courier-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def _font() -> Optional[str]:
    for candidate in _FONT_CANDIDATES:
        try:
            if Path(candidate).exists():
                return candidate
        except OSError:
            continue
    return None


def _escape(text: str) -> str:
    """drawtext's escaping. Colons and apostrophes are the ones that bite —
    a station named "Someone's TV" would otherwise fail to render at all, and the
    failure would be invisible until the day the card was needed."""
    return (text.replace("\\", "\\\\").replace(":", r"\:")
                .replace("'", r"\'").replace("%", r"\%"))


def card_path(channel_name: str, lines: Sequence[str]) -> Path:
    key = hashlib.md5(("|".join([channel_name, *lines])).encode()).hexdigest()[:12]
    return _CARD_DIR / f"offline_{key}.mp4"


def wording(channel_name: str, detail: Optional[str] = None) -> list:
    return [channel_name.upper(), "SERVICE INTERRUPTED", detail or "The programme library is unavailable",
            "Normal service will be resumed as soon as possible"]


def ensure_offline_card(channel_name: Optional[str] = None,
                        detail: Optional[str] = None) -> Optional[str]:
    """Path to a looping "library unavailable" caption, building it if needed.
    Returns None only if ffmpeg itself can't produce it, in which case the
    caller has bigger problems and should fall back to black."""
    channel_name = channel_name or station_identity.name()
    lines = wording(channel_name, detail)
    out = card_path(channel_name, lines)
    try:
        if out.exists():
            return str(out)
    except OSError:
        pass

    font = _font()
    if not font:
        logger.error("No local font for the offline card — cannot render it")
        return None

    # Sizes as fractions of frame height so this survives a resolution change.
    sizes = (int(HEIGHT * 0.075), int(HEIGHT * 0.055), int(HEIGHT * 0.038), int(HEIGHT * 0.028))
    ys = (0.30, 0.42, 0.56, 0.66)
    colours = ("white", "#ffb84d", "white", "#b9b9b9")
    draws = []
    for text, size, y, colour in zip(lines, sizes, ys, colours):
        draws.append(
            f"drawtext=fontfile='{font}':text='{_escape(text)}':fontcolor={colour}:"
            f"fontsize={size}:x=(w-text_w)/2:y=h*{y}"
        )

    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.error("Could not create %s for the offline card: %s", out.parent, e)
        return None

    tmp = out.with_suffix(".tmp.mp4")
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=#0b0b12:size={WIDTH}x{HEIGHT}:rate={FPS}:d={_DURATION_SECONDS}",
        # Silent, but a REAL audio track: a clip with no audio stream makes mpv
        # close the ALSA device, and the TV then loses a second or two
        # re-acquiring HDMI audio lock when programmes come back. The station
        # already learned this the hard way with its break bumpers.
        "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=48000:d={_DURATION_SECONDS}",
        "-vf", ",".join(draws),
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
        "-c:a", "aac", "-b:a", "128k", "-shortest",
        str(tmp),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.error("Offline card render failed to run: %s", e)
        return None
    if r.returncode != 0 or not tmp.exists():
        logger.error("Offline card render failed: %s", (r.stderr or "").strip()[:300])
        tmp.unlink(missing_ok=True)
        return None
    tmp.replace(out)
    logger.info("Built the caption \"%s\": %s", lines[2], out)
    return str(out)
