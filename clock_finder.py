"""VT clocks left between the parts of a recording.

A programme copied from its transmission tape can carry an engineering clock in
front of every part, not only the first (Summertime Special '88: two of them,
over two minutes each, both of which went out on 30 December 2026). The front
one belongs to break_detection.detect_leader, which reads only the first two
minutes. This finds the rest.

HOW. A clock is a dark picture with bright lettering that hardly changes for
the best part of a minute. Key pictures alone show that, so a whole hour is
read in a few seconds. What else stays dark and still is why the rules below
are narrow: "TVS Production" end cards look the same and must never be cut, so
a clock has to have programme on both sides of it; game-show boards and studio
sets are still but nowhere near as dark.

THE CUT goes in the black either side. The sound of the next part often starts
while the screen is still black, so the black is listened to as well.

Like everything in inserted_breaks, what is found here is only PROPOSED until
someone accepts it in Library > Processing.
"""
from __future__ import annotations

import logging
import math
import os
import re
import struct
import subprocess
from typing import Callable, List, NamedTuple, Optional

logger = logging.getLogger(__name__)

W, H = 48, 36
SIZE = W * H
_NICE = 19

STILL = 2.0             # mean change between key pictures, out of 255
DARK = 22               # mean brightness; clocks measured 9 to 15, studio boards 28 to 48
LETTERS = 60            # the brightest fiftieth of the picture: under this it is just black
MIN_SECONDS = 15.0      # an end card or a caption is shorter
FRONT = 120.0           # break_detection.LEADER_MAX_SECONDS: before this is the leader finder's
TAIL = 30.0             # programme there must be after it, or it is the end card
MAX_FILE_SECONDS = 4 * 3600
LOOK_BEFORE, LOOK_AFTER, EDGE_FPS = 90.0, 30.0, 4
SAME = 6.0              # how far a picture may be from the clock and still be it (the hand moves)
UNSTEADY = 8            # seconds
RATE = 4000
QUIET_DB = -45.0


class Picture(NamedTuple):
    t: float
    px: bytes

    @property
    def mean(self) -> float:
        return sum(self.px) / len(self.px)

    @property
    def bright(self) -> int:
        return sorted(self.px)[-max(1, len(self.px) // 50)]

    def apart(self, other: "Picture") -> float:
        return sum(abs(a - b) for a, b in zip(self.px, other.px)) / len(self.px)


# ------------------------------------------------------------- what is a clock
def clocks_in(pics: List[Picture], duration: float) -> List[List[float]]:
    """[first, last] key-picture times of each clock between two parts."""
    runs: List[List[float]] = []
    cur: Optional[List[float]] = None
    for a, b in zip(pics, pics[1:]):
        if b.mean < DARK and b.bright > LETTERS and a.apart(b) < STILL:
            cur = [cur[0], b.t] if cur else [a.t, b.t]
        elif cur:
            runs.append(cur)
            cur = None
    if cur:
        runs.append(cur)
    return [r for r in runs if r[1] - r[0] >= MIN_SECONDS and r[0] > FRONT and r[1] < duration - TAIL]


def black_beside(pics: List[Picture], clock: Picture) -> List[Picture]:
    """Walking away from the clock (pics nearest first): the black next to it.

    A tape still running up to speed shows the clock jumping about, and may
    flash (Summertime Special '88, three seconds of it), so a dark lettered
    picture counts as the clock for a few seconds and a flash is stepped over.
    Anything longer is the programme, and the walk ends without any black."""
    out: List[Picture] = []
    unsteady = flash = 0
    for p in pics:
        if p.bright < 40:
            out.append(p)
        elif out:
            break
        elif p.apart(clock) <= SAME:
            unsteady = flash = 0
        elif p.mean < DARK and p.bright > LETTERS:
            unsteady += 1
            if unsteady > UNSTEADY * EDGE_FPS:
                break
        else:
            flash += 1
            if flash >= EDGE_FPS:
                break
    return out


def quiet_until(levels: List[float], step: float) -> Optional[float]:
    """Seconds of quiet from the start of `levels` (dB); None if it stays quiet."""
    for i, db in enumerate(levels):
        if db > QUIET_DB:
            return i * step
    return None


def cut_in(black_from: float, black_to: float, sound_at: Optional[float]) -> float:
    """Where to rejoin: a second of black before the picture, but never after
    the next part's sound has begun."""
    at = black_to - 1.0
    if sound_at is not None:
        at = min(at, sound_at - 0.25)
    return round(min(black_to, max(black_from + 0.3, at)), 2)


# ------------------------------------------------------------------- the file
def _nice() -> None:
    try:
        os.nice(_NICE)
    except Exception:  # noqa: BLE001
        pass


def _run(args: List[str], timeout: float, cancel_when: Optional[Callable[[], bool]]):
    """(stdout, stderr) of ffmpeg, or None if it was stopped or failed."""
    p = subprocess.Popen(["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-threads", "1", *args],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         preexec_fn=_nice if os.name == "posix" else None)
    waited = 0.0
    while True:
        try:
            out, err = p.communicate(timeout=2)
            return (out, err) if p.returncode == 0 else None
        except subprocess.TimeoutExpired:
            waited += 2
            if waited > timeout or (cancel_when and cancel_when()):
                p.kill()
                p.communicate()
                return None


def _pictures(raw, start: float = 0.0, fps: float = 0.0) -> List[Picture]:
    out, err = raw
    px = [out[i:i + SIZE] for i in range(0, len(out) - SIZE + 1, SIZE)]
    if fps:
        return [Picture(start + i / fps, p) for i, p in enumerate(px)]
    ts = [float(t) for t in re.findall(rb"pts_time:\s*(-?[\d.]+)", err)]
    return [Picture(t, p) for t, p in zip(ts, px)]


def _levels(path: str, start: float, secs: float, cancel_when) -> List[float]:
    got = _run(["-ss", f"{start:.2f}", "-t", f"{secs:.2f}", "-i", path, "-vn", "-ac", "1",
                "-ar", str(RATE), "-f", "s16le", "-"], 60, cancel_when)
    if not got:
        return []
    n = len(got[0]) // 2
    d = struct.unpack(f"<{n}h", got[0][:n * 2])
    step = RATE // 4
    return [20 * math.log10(max(1.0, math.sqrt(sum(x * x for x in d[i:i + step]) / step)) / 32768)
            for i in range(0, n - step + 1, step)]


def find(path: str, duration: float, cancel_when: Optional[Callable[[], bool]] = None) -> dict:
    """{spans: [{start, end}]}, or {error}."""
    if not duration:
        return {"error": "no duration"}
    if duration > MAX_FILE_SECONDS:
        return {"spans": []}
    size = f"scale={W}:{H},format=gray"
    got = _run(["-skip_frame", "nokey", "-i", path, "-an", "-sn", "-vf", size + ",showinfo",
                "-fps_mode", "passthrough", "-f", "rawvideo", "-"], max(300.0, duration / 4), cancel_when)
    if not got:
        return {"error": "cancelled" if cancel_when and cancel_when() else "scan failed"}
    spans = []
    for first, last in clocks_in(_pictures(got), duration):
        def window(a: float, b: float) -> List[Picture]:
            r = _run(["-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", path, "-an", "-sn", "-vf",
                      f"fps={EDGE_FPS},{size}", "-f", "rawvideo", "-"], 120, cancel_when)
            return _pictures(r, a, EDGE_FPS) if r else []
        before = window(max(0.0, first - LOOK_BEFORE), first + 1)
        after = window(last - 1, min(duration, last + LOOK_AFTER))
        if not before or not after:
            return {"error": "cancelled" if cancel_when and cancel_when() else "could not find the edges"}
        dark = black_beside(before[::-1], before[-1])
        start = dark[-1].t + 0.3 if dark else first
        dark = black_beside(after, after[0])
        end = last
        if dark:
            a, b = dark[0].t, dark[-1].t + 1 / EDGE_FPS
            quiet = quiet_until(_levels(path, a, b - a, cancel_when), 0.25)
            end = cut_in(a, b, None if quiet is None else a + quiet)
        spans.append({"start": round(start, 2), "end": round(end, 2), "kind": "clock"})
    return {"spans": spans}
