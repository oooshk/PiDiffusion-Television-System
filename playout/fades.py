"""Where a fade-out has to start so it is actually black when the clip ends.

Every builder here used to write `fade=t=out:st=(duration - fade):d=fade`,
which reads correctly and is wrong by exactly one frame. ffmpeg's fade reaches
full black at `st + d`, i.e. at `duration` — but no frame is ever shown AT
`duration`; the last one is at `duration - 1/fps`. At 25fps with a 0.4s fade
that frame is (0.4 - 0.04)/0.4 = 90% faded, so 10% of the picture is still on
screen when the clip ends.

Measured on aired cards 2026-08-04 (Y=16 is full black in tv range): final
frames at Y=36.7 and Y=33.2, against Y≈180 for the card body — 10% of the
image, exactly as predicted. It is conspicuous rather than a 40ms flash
because that final frame is the one mpv HOLDS on screen while the next clip
loads. Reported repeatedly as cards "almost fading to black but not quite,
leaving an image on screen".

So the fade must finish BEFORE the last frame, not at the end of the clip.
"""
from __future__ import annotations

from typing import Tuple

# Pull the finish this far in from the end. It has to exceed one frame at the
# slowest rate we ever render, so the last frame lands after the fade has
# completed: 0.05s > 1/20s. Covers 23.976/24/25/30 with room to spare, and is
# far too short to be read as content being cut off.
LAST_FRAME_MARGIN = 0.05


def fade_out_window(duration: float, fade_seconds: float,
                    margin: float = LAST_FRAME_MARGIN) -> Tuple[float, float]:
    """(start, dur) for a fade-out that is FULLY black on the last frame shown.

    The fade ends `margin` before `duration` rather than exactly on it. On a
    clip too short to hold the whole fade, the fade is shortened rather than
    started at a negative time — it still finishes before the end, which is
    the property that matters.
    """
    try:
        duration = float(duration)
        fade_seconds = float(fade_seconds)
    except (TypeError, ValueError):
        return (0.0, 0.0)
    if duration <= 0 or fade_seconds <= 0:
        return (0.0, 0.0)
    end = max(0.0, duration - margin)
    dur = min(fade_seconds, end)
    if dur <= 0:
        return (0.0, 0.0)
    return (end - dur, dur)
