"""A station's own recording, cut into the lengths a channel needs: each part begins and
ends on a beat, so that the joins are not heard."""
from __future__ import annotations

import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Tuple

EARLY = 0.03                                 # a cut is made this much ahead of its beat
_LAP = 0.012                                 # and the two sides of it cross over for this long


@lru_cache(maxsize=4)
def _read(path: str):
    import numpy as np
    from .channel_coast.music import RATE
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "f32le", "-ac", "2", "-ar", str(RATE), "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, "<f4").reshape(-1, 2).astype(float)


def cut(path: Path, secs: float, *parts: Tuple[float, float], fade: float = 0.6):
    """`secs` of the recording at `path`: its parts, (from, to) in seconds, one after
    another, at the loudness of every other station's music and faded at the end."""
    import numpy as np
    from .channel_coast.music import RATE
    from .score import _level
    lap, x, out = int(_LAP * RATE), _read(str(path)), None
    up = np.sqrt(np.linspace(0, 1, lap))[:, None]
    for begin, end in parts:
        p = x[max(0, int((begin - EARLY) * RATE)):int((end - EARLY) * RATE) + lap].copy()
        if out is None:
            out = p
        else:
            out[-lap:] = out[-lap:] * up[::-1] + p[:lap] * up
            out = np.vstack([out, p[lap:]])
    n = int(secs * RATE)
    out = np.vstack([out, np.zeros((max(0, n - len(out)), 2))])[:n]
    k = int(fade * RATE)
    out[-k:] *= np.linspace(1, 0, k)[:, None] ** 1.5
    return _level(out)


def silent(secs: float = 2.4):
    """A bumper with nothing playing: most stations' go by without a word."""
    import numpy as np
    from .channel_coast.music import RATE
    return np.zeros((int(secs * RATE), 2))


def _slower(a, speed: float):
    """At `speed` of its pace and no lower in pitch."""
    import numpy as np
    from .channel_coast.music import RATE
    if speed == 1:
        return a
    form = ["-f", "f32le", "-ac", "2", "-ar", str(RATE)]
    for how in (f"rubberband=tempo={speed}:transients=smooth", f"atempo={speed}"):      # the first is not in every ffmpeg
        r = subprocess.run(["ffmpeg", "-v", "error", *form, "-i", "-", "-af", how, *form, "-"], input=a.astype("<f4").tobytes(), capture_output=True)
        if r.returncode == 0 and r.stdout:
            break
    else:
        raise RuntimeError(r.stderr.decode(errors="replace")[-200:])
    return np.frombuffer(r.stdout, "<f4").reshape(-1, 2).astype(float)


def _below(a, hertz: float):
    import numpy as np
    from .channel_coast.music import RATE
    f = np.fft.rfft(a, axis=0)
    return np.fft.irfft(f / np.sqrt(1 + (np.fft.rfftfreq(len(a), 1 / RATE) / hertz) ** 4)[:, None], len(a), axis=0)


def goodnight(path: Path, speed: float, *parts: Tuple[float, float], secs: float = 64.0, soft: Tuple[float, float] = (3200, 1100)):
    """The station's tune for the end of the night: slower (at a `speed` of 1, as it was
    played), and less and less bright, as if from the next room, as the lights go down.
    `soft`: where its top is cut, first and last."""
    import numpy as np
    from .channel_coast.music import RATE
    from .score import _level
    whole = sum(b - a for a, b in parts)
    a = _slower(cut(path, whole, *parts, fade=0.3), speed)
    k = np.linspace(0, 1, len(a))[:, None] ** 0.8
    a = _below(a, soft[0]) * (1 - k) + _below(a, soft[1]) * k * 1.15
    begin, n = int(1.0 * RATE), int(secs * RATE)
    out = np.zeros((n, 2))
    a = a[:n - begin]
    out[begin:begin + len(a)] = a
    up, down = int(1.5 * RATE), int(7.0 * RATE)
    out[begin:begin + up] *= np.linspace(0, 1, up)[:, None]
    out[-down:] *= np.linspace(1, 0, down)[:, None]
    return _level(out, 0.060)
