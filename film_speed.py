"""Films at 25 frames a second, as British television showed them.

A film has 24 frames a second and a 50 Hz television shows 50 pictures, so a
frame stays up for two of them, and one frame in twelve for three: a small
hitch twice a second, seen whenever the camera moves. Run 4% fast, every frame
gets exactly two. The voices come out a little higher, as they always did, and
a two-hour film is five minutes shorter, so the schedule has to know: the
lengths and positions it works in are AIR time (duration_cache.get_duration,
inserted_breaks.ContentMap), and speed_of() is what they are divided by.

Off unless switched on (Settings > Video output). A file whose frame rate has
not been read yet plays, and is counted, at its own speed.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

logger = logging.getLogger(__name__)

# Adverts, idents and cards are left as they are: nobody pans across them for
# an hour, and a junction is timed to the half second.
_MIN_SECS = 600.0
# What mpv is allowed to change, in per cent. 24 to 25 is 4.3.
MPV_OPTION = "video-sync-max-video-change=5"

_enabled: Optional[tuple] = None        # (the settings file's stamp, answer)


def enabled() -> bool:
    global _enabled
    import hdmi_output
    try:
        st = Path(hdmi_output._CONFIG_PATH).stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return False
    if _enabled is None or _enabled[0] != stamp:
        _enabled = (stamp, bool(hdmi_output._load_cfg().get("film_speed")))
    return _enabled[1]


def speed_of(path: Optional[str], secs: Optional[float] = None) -> float:
    """How fast `path` runs on air: 1.0, or about 1.043 for a film. Never reads
    the file. `secs` is its own length, if the caller has it."""
    if not path or not enabled():
        return 1.0
    try:
        import codec_cache
        fps = codec_cache.get_frame_rate(path, probe=False)
        if not fps or not 23.9 <= fps <= 24.1:
            return 1.0
        if secs is None:
            import duration_cache
            secs = duration_cache.get_duration(path, probe=False, raw=True)
        return 25.0 / fps if secs and secs >= _MIN_SECS else 1.0
    except Exception:  # noqa: BLE001 - its own speed is always a safe answer
        logger.debug("No speed for %s", path, exc_info=True)
        return 1.0


def _unread(library: Callable[[], List[str]]) -> List[str]:
    import codec_cache
    import duration_cache
    return [p for p in library() if codec_cache.get_frame_rate(p, probe=False) is None
            and (duration_cache.get_duration(p, probe=False, raw=True) or 0) >= _MIN_SECS]


def start_worker(library: Callable[[], List[str]], busy_when: Optional[Callable[[], bool]] = None) -> None:
    """Read the frame rates nobody has read yet, one file every few seconds and
    never while a big film is on."""
    def loop() -> None:
        import codec_cache
        import picture_guard
        time.sleep(300)
        while True:
            try:
                todo, read = _unread(library), 0
                for p in todo:
                    while picture_guard.no_room() or (busy_when and busy_when()):
                        time.sleep(20)
                    codec_cache.get_frame_rate(p)
                    read += 1
                    time.sleep(4 if picture_guard.showing() else 0.5)
                if read:
                    codec_cache.flush()
                    logger.info("Frame rates read for %d file(s)", read)
            except Exception:  # noqa: BLE001
                logger.exception("Reading frame rates failed")
            time.sleep(3600)
    threading.Thread(target=loop, daemon=True, name="frame-rates").start()
