"""Find programmes whose picture sits in a BOX, and where the box is.

Some uploads shrink the programme into a frame on top of a still background.
direct_playout asks crop_for() at every loadfile and has mpv zoom to that box
(video-crop), so the files are never altered or re-encoded.

How it decides: take frames spread over the WHOLE file. In a real picture, two
neighbouring pixels brighten and darken together from scene to scene. Across the
edge of a box they have nothing to do with each other, whether the surround is
still, animated, blurred or black. So a box is a rectangle whose sides are
unbroken lines of "unrelated" pixels, with next to none inside. (The first
version looked for a surround that never moved, and missed the episode it was
written for: its backdrop is a slow animated loop.)

The box has to be there in every shot. A quiz's question panel comes up in the
same place in some of them, and over the whole file its edges look the same as a
box's (30 December 2026: a quarter of the picture filled the
screen). So the shots where the edges stand out most are set aside, and the
sides must still be there in the rest.

Plain black bars at the SIDES are a second thing (side_bars): an old 4:3
programme saved as a widescreen file. Taking them off makes nothing bigger, but
the player then knows the picture's real shape, which the curved glass and the
channel's logo go by: a logo stood in the bar beside the picture (31 December
2026). Remembered as "bars", next to "crop".

Verdicts are cached against mtime+size in cache/picture_box.json. Settings in
config/picture_box.json (optional): {"enabled": true, "overrides": {"<path>":
"off" or "WxH+X+Y"}}.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_CACHE_PATH = Path("cache/picture_box.json")
_CFG_PATH = Path("config/picture_box.json")
VERSION = 2                 # bump to re-check everything after a detector change
STRICTER_THAN = (1,)        # older versions whose "no box" still stands: not looked at again
FRAMES = 24
MIN_FRAMES = 18
MIN_SECONDS = 300           # shorter clips don't vary enough to judge safely
SAMPLE_W = 640
REACH = 2                   # compare pixels this far either side of a line
UNRELATED = 0.5             # correlation below this = not the same picture
STILL_STD = 4.0             # a pixel varying less than this is not changing
MIN_SIDE = 0.90             # of every side must be unrelated
MAX_INSIDE = 0.10           # of the box's inside may be
MIN_HOLD = 0.70             # of every side, in the shots where it shows least
MIN_GAIN = 1.10             # zoom must make the picture at least this much bigger
MAX_GAIN = 4.0
ASPECTS = (1.15, 2.45)
BAR_FRAMES = 12             # shots looked at for side bars alone
BAR_MIN_SECONDS = 60
BAR_BLACK = 24              # nothing in a bar is brighter than this, in any shot
BAR_CLEAR = 80              # per cent of a bar's height that has to be black
BAR_LIT = 45                # what counts as a picture beside it
BAR_WIDTH = (0.04, 0.20)    # of the frame, each side
BAR_SHAPES = (1.20, 1.62)   # what is left: 4:3, or the 14:9 or so some copies are stretched to
BAR_RULE = 2                # goes up when more would be found: a "none" from before is asked again
MAX_LOAD = 5.0              # leave the Pi alone above this

_lock = threading.Lock()
_cache: Optional[dict] = None
_cfg_memo: Tuple[float, dict] = (0.0, {})


def _config() -> dict:
    global _cfg_memo
    if time.monotonic() - _cfg_memo[0] > 30 or not _cfg_memo[0]:
        try:
            cfg = json.loads(_CFG_PATH.read_text())
        except Exception:  # noqa: BLE001 — no file is the normal case
            cfg = {}
        _cfg_memo = (time.monotonic(), cfg)
    return _cfg_memo[1]


def _load() -> dict:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(_CACHE_PATH.read_text())
        except Exception:  # noqa: BLE001
            _cache = {}
    return _cache


def _store(path: str, entry: dict) -> None:
    with _lock:
        _load()[path] = entry
        try:
            tmp = _CACHE_PATH.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(_cache))
            os.replace(tmp, _CACHE_PATH)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not save picture box cache: %s", e)


def _stamp(path: str) -> Optional[str]:
    try:
        st = os.stat(path)
        return f"{VERSION}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return None


def _current(entry: Optional[dict], path: str) -> bool:
    """Whether what is remembered about `path` still counts."""
    now, then = _stamp(path), (entry or {}).get("stamp")
    if not now or not then:
        return False
    return then == now or (not entry.get("crop") and then in
                           [f"{v}:{now.split(':', 1)[1]}" for v in STRICTER_THAN])


def _probe(path: str):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,sample_aspect_ratio:format=duration",
                        "-of", "json", path], capture_output=True, text=True, timeout=60)
    d = json.loads(r.stdout)
    s = d["streams"][0]
    try:
        a, b = (s.get("sample_aspect_ratio") or "1:1").split(":")
        sar = int(a) / int(b) if int(a) and int(b) else 1.0
    except Exception:  # noqa: BLE001
        sar = 1.0
    return int(s["width"]), int(s["height"]), sar, float(d["format"]["duration"])


def _frame(path: str, t: float, w: int, h: int):
    import numpy as np
    r = subprocess.run(["nice", "-n", "19", "ffmpeg", "-v", "error", "-nostdin", "-threads", "1",
                        "-noaccurate_seek", "-ss", f"{t:.1f}", "-i", path, "-map", "0:v:0",
                        "-frames:v", "1", "-vf", f"scale={w}:{h}:flags=area,format=gray",
                        "-f", "rawvideo", "-"], capture_output=True, timeout=60)
    if len(r.stdout) < w * h:
        return None
    return np.frombuffer(r.stdout[:w * h], dtype=np.uint8).reshape(h, w)


def _unrelated(a, b):
    import numpy as np
    sa, sb = a.std(0), b.std(0)
    c = ((a - a.mean(0)) * (b - b.mean(0))).mean(0) / np.maximum(sa * sb, 1e-3)
    r = c < UNRELATED
    r[(sa < STILL_STD) ^ (sb < STILL_STD)] = True     # changing next to still
    r[(sa < STILL_STD) & (sb < STILL_STD)] = False    # both part of one still area
    return r


def _holds(s, x0: int, x1: int, y0: int, y1: int) -> bool:
    """Is the box there even in the half of the shots where its edges show least?"""
    import numpy as np
    _, h, w = s.shape
    d = REACH
    sides = []                      # (just outside, just inside), each frames x length
    if x0 > 0:
        sides.append((s[:, y0:y1, x0 - d], s[:, y0:y1, x0 + d - 1]))
    if x1 < w:
        sides.append((s[:, y0:y1, x1 + d - 1], s[:, y0:y1, x1 - d]))
    if y0 > 0:
        sides.append((s[:, y0 - d, x0:x1], s[:, y0 + d - 1, x0:x1]))
    if y1 < h:
        sides.append((s[:, y1 + d - 1, x0:x1], s[:, y1 - d, x0:x1]))
    shows = np.mean([np.abs(a - b).mean(1) for a, b in sides], 0)
    rest = np.argsort(shows)[:len(s) // 2]
    for a, b in sides:
        a, b = a[rest], b[rest]
        moving = (a.std(0) >= STILL_STD) | (b.std(0) >= STILL_STD)
        if moving.mean() < 0.2 or _unrelated(a, b)[moving].mean() < MIN_HOLD:
            return False
    return True


def find_box(frames, width: int, height: int, sar: float = 1.0) -> Tuple[Optional[str], dict]:
    """(mpv crop string or None, the numbers behind it) from grey frames."""
    import numpy as np
    s = np.stack(frames).astype(np.float32)
    _, h, w = s.shape
    d = REACH
    # v[y, x]: is the picture cut between columns x-1 and x?  hz likewise, rows.
    v, hz = np.zeros((h, w + 1), bool), np.zeros((h + 1, w), bool)
    v[:, d:w - d + 1] = _unrelated(s[:, :, :w - 2 * d + 1], s[:, :, 2 * d - 1:])
    hz[d:h - d + 1, :] = _unrelated(s[:, :h - 2 * d + 1, :], s[:, 2 * d - 1:, :])
    cv = np.vstack([np.zeros((1, w + 1)), np.cumsum(v, 0)])
    ch = np.hstack([np.zeros((h + 1, 1)), np.cumsum(hz, 1)])

    def candidates(c, n):
        """Lines cut along at least 30% of the frame in one stretch."""
        k = max(8, int(0.3 * (c.shape[0] - 1)))
        dens = ((c[k:] - c[:-k]) / k).max(0)
        good = [i for i in range(d, n - d + 1) if dens[i] >= MIN_SIDE]
        return sorted(sorted(good, key=lambda i: -dens[i])[:60])
    xs, ys = candidates(cv, w), candidates(ch.T, h)
    iv = np.pad(np.cumsum(np.cumsum(v, 0), 1), ((1, 0), (1, 0)))
    ih = np.pad(np.cumsum(np.cumsum(hz, 0), 1), ((1, 0), (1, 0)))
    area = lambda t, y0, y1, x0, x1: float(  # noqa: E731
        (t[y1, x1] - t[y0, x1] - t[y1, x0] + t[y0, x0]) / max(1, (y1 - y0) * (x1 - x0)))
    fit = lambda a, b: min(1920 / (a * sar), 1080 / b)  # noqa: E731
    sx, sy = width / w, height / h
    found = []
    for x0 in [0] + xs:
        for x1 in xs + [w]:
            if x1 - x0 < 0.25 * w:
                continue
            for y0 in [0] + ys:
                for y1 in ys + [h]:
                    if y1 - y0 < 0.25 * h:
                        continue
                    gain = fit((x1 - x0) * sx, (y1 - y0) * sy) / fit(width, height)
                    if not MIN_GAIN <= gain <= MAX_GAIN:
                        continue
                    if not ASPECTS[0] <= (x1 - x0) * sx * sar / ((y1 - y0) * sy) <= ASPECTS[1]:
                        continue
                    sides = []
                    if x0 > 0:
                        sides.append((cv[y1, x0] - cv[y0, x0]) / (y1 - y0))
                    if x1 < w:
                        sides.append((cv[y1, x1] - cv[y0, x1]) / (y1 - y0))
                    if y0 > 0:
                        sides.append((ch[y0, x1] - ch[y0, x0]) / (x1 - x0))
                    if y1 < h:
                        sides.append((ch[y1, x1] - ch[y1, x0]) / (x1 - x0))
                    if len(sides) < 2 or min(sides) < MIN_SIDE:
                        continue
                    m = 6
                    inside = max(area(iv, y0 + m, y1 - m, x0 + m, x1 - m),
                                 area(ih, y0 + m, y1 - m, x0 + m, x1 - m))
                    if inside > MAX_INSIDE:
                        continue
                    score = float(np.mean(sides)) - inside + 0.15 * len(sides)
                    found.append((score, x0, x1, y0, y1, float(min(sides)), inside, len(sides)))
    found.sort(key=lambda b: -b[0])
    best = next((b for b in found[:400] if _holds(s, *b[1:5])), None)
    if best is None:
        return None, {"why": "only in some shots" if found else "no box"}
    _, x0, x1, y0, y1, side, inside, n = best
    # The line found is somewhere in the few pixels the edge smears over (and
    # a coloured frame has two). Step inwards until clear of it, so none shows.
    along_v = lambda x: (cv[y1, x] - cv[y0, x]) / (y1 - y0)  # noqa: E731
    along_h = lambda y: (ch[y, x1] - ch[y, x0]) / (x1 - x0)  # noqa: E731
    step = lambda p, dirn, f: next(  # noqa: E731
        (p + dirn * i for i in range(12) if f(p + dirn * i) < 0.3), p)
    if x0 > 0:
        x0 = step(x0, 1, along_v)
    if x1 < w:
        x1 = step(x1, -1, along_v)
    if y0 > 0:
        y0 = step(y0, 1, along_h)
    if y1 < h:
        y1 = step(y1, -1, along_h)
    cx, cy = int(np.ceil(x0 * sx / 2)) * 2, int(np.ceil(y0 * sy / 2)) * 2
    cw, chh = int(x1 * sx - cx) // 2 * 2, int(y1 * sy - cy) // 2 * 2
    # Within a whisker of the screen's own shape: lose the sliver that would
    # otherwise leave thin black bars. A 4:3 or scope picture keeps its shape.
    shape = cw * sar / chh / (16 / 9)
    if 1 < shape <= 1.05:
        new = int(chh * 16 / 9 / sar) // 2 * 2
        cx, cw = cx + (cw - new) // 4 * 2, new
    elif 0.95 <= shape < 1:
        new = int(cw * sar * 9 / 16) // 2 * 2
        cy, chh = cy + (chh - new) // 4 * 2, new
    return f"{cw}x{chh}+{cx}+{cy}", {
        "sides": n, "side": round(side, 3), "inside": round(inside, 3),
        "gain": round(fit(cw, chh) / fit(width, height), 3)}


def side_bars(frames, width: int, height: int, sar: float = 1.0) -> Optional[str]:
    """The crop that takes black bars off both sides, or None if there are none.
    They have to be black in every shot, but for an uploader's badge: most of
    the Blockbusters have one in the corner of the bar."""
    import numpy as np
    s = np.stack(frames).astype(np.float32)
    _, h, w = s.shape
    top = np.percentile(s, BAR_CLEAR, axis=1)       # shots x columns
    lit = np.flatnonzero((top > BAR_BLACK).any(0))
    if not len(lit):
        return None
    x0, x1 = int(lit[0]), int(lit[-1]) + 1
    left, right = x0 / w, 1 - x1 / w
    if not all(BAR_WIDTH[0] <= b <= BAR_WIDTH[1] for b in (left, right)) or abs(left - right) > 0.04:
        return None
    # The picture has to begin there, in shot after shot: a dark film whose
    # edges are hardly ever lit is not a narrow one.
    n = max(3, w // 60)
    for edge in (top[:, x0:x0 + n], top[:, x1 - n:x1]):
        if (edge.max(1) > BAR_LIT).mean() < 0.4:
            return None
    sx = width / w
    cx = int(np.ceil(x0 * sx / 2)) * 2 + 2          # clear of the soft edge
    cw = int(x1 * sx - 2 - cx) // 2 * 2
    if not BAR_SHAPES[0] <= cw * sar / height <= BAR_SHAPES[1]:
        return None
    return f"{cw}x{height // 2 * 2}+{cx}+0"


def _shots(path: str, n: int, width: int, height: int, dur: float, pause) -> list:
    w = min(SAMPLE_W, width) // 2 * 2
    h = round(height * w / width) // 2 * 2
    frames = []
    for i in range(n):
        if pause:
            pause()
        f = _frame(path, dur * (0.05 + 0.90 * i / (n - 1)), w, h)
        if f is not None:
            frames.append(f)
    return frames


def _wide(width: int, height: int, sar: float) -> bool:
    return width * sar / height > 1.6


def detect_bars(path: str, pause: Optional[Callable[[], None]] = None) -> Optional[dict]:
    """{"bars": str|None}, or None if the file couldn't be read. Only a wide
    file is opened further than its header."""
    width, height, sar, dur = _probe(path)
    if dur < BAR_MIN_SECONDS or not _wide(width, height, sar):
        return {"bars": None}
    frames = _shots(path, BAR_FRAMES, width, height, dur, pause)
    if len(frames) < BAR_FRAMES * 3 // 4:
        return None
    return {"bars": side_bars(frames, width, height, sar)}


def detect(path: str, pause: Optional[Callable[[], None]] = None) -> Optional[dict]:
    """{"crop": str|None, ...}, or None if the file couldn't be read."""
    width, height, sar, dur = _probe(path)
    if dur < MIN_SECONDS:
        found = detect_bars(path, pause)
        return found and {"crop": None, "why": "too short to judge", **found}
    frames = _shots(path, FRAMES, width, height, dur, pause)
    if len(frames) < MIN_FRAMES:
        return None
    crop, info = find_box(frames, width, height, sar)
    bars = side_bars(frames, width, height, sar) if not crop and _wide(width, height, sar) else None
    return {"crop": crop, "bars": bars, **info}


def check(path: str, pause: Optional[Callable[[], None]] = None) -> Optional[str]:
    """Detect now, remember the answer, return the crop (or None)."""
    stamp = _stamp(path)
    if stamp is None:
        return None
    with _lock:
        had = _load().get(path)
    # Looked at before anything was known of side bars: the rest still stands.
    only_bars = _current(had, path) and had.get("why") != "unreadable"
    try:
        res = detect_bars(path, pause) if only_bars else detect(path, pause)
        if res and only_bars:
            res = {**{k: v for k, v in had.items() if k != "stamp"}, **res}
    except Exception as e:  # noqa: BLE001
        logger.debug("Picture box: could not check %s: %s", path, e)
        res = None
    if res is None:
        # Unreadable: try again tomorrow, not on every lap.
        res = {**({k: v for k, v in had.items() if k != "stamp"} if only_bars else
                  {"crop": None, "why": "unreadable"}), "bars": None, "retry_at": time.time() + 86400}
    _store(path, {"stamp": stamp, **res, "rule": BAR_RULE})
    if res.get("crop"):
        logger.info("Picture box: %s is boxed — will zoom to %s (%.2fx bigger)",
                    Path(path).name, res["crop"], res.get("gain") or 0)
    elif res.get("bars"):
        logger.info("Picture box: %s has black bars at its sides — its picture is %s",
                    Path(path).name, res["bars"])
    return res.get("crop") or res.get("bars")


def known(path: str) -> bool:
    with _lock:
        e = _load().get(path)
    return bool(_current(e, path) and (e.get("crop") or e.get("bars") or ("bars" in e and e.get("rule") == BAR_RULE))
                and time.time() < e.get("retry_at", float("inf")))


def crop_for(path: str) -> Optional[str]:
    """The zoom for `path`, from memory only — never reads the video, because
    the caller is putting a picture on screen this instant."""
    try:
        cfg = _config()
        if not cfg.get("enabled", True):
            return None
        o = (cfg.get("overrides") or {}).get(path)
        if o:
            return None if o == "off" else str(o)
        with _lock:
            e = _load().get(path)
        found = (e or {}).get("crop") or (e or {}).get("bars")
        return found if found and _current(e, path) else None
    except Exception:  # noqa: BLE001 — never let this stop a programme
        logger.debug("Picture box lookup failed", exc_info=True)
        return None


def _due_first(paths: List[str]) -> List[str]:
    """What is on soonest, on every channel, then the rest of the library."""
    from datetime import datetime
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    today = datetime.now().weekday()
    due: List[str] = []
    try:
        import channels
        plans = []
        for c in channels.list_channels():
            plans.append(json.loads(Path(channels.config_path("schedule.json", c["number"])).read_text()))
        for i in range(7):
            for plan in plans:
                due += [e.get("media") for e in plan.get(days[(today + i) % 7]) or []
                        if isinstance(e, dict)]
    except Exception:  # noqa: BLE001
        logger.debug("Picture box: no schedule to prioritise by", exc_info=True)
    lib = set(paths)
    return list(dict.fromkeys([p for p in due if p in lib] + paths))


def start_worker(library: Callable[[], List[str]], busy_when: Callable[[], bool],
                 on_found: Callable[[str, str], None]) -> threading.Thread:
    """One file at a time, one thread, lowest priority, and only while the Pi
    has room: playout drops frames if anything heavy runs beside it."""
    def hold():
        while True:
            try:
                if not busy_when() and os.getloadavg()[0] < MAX_LOAD:
                    return
            except Exception:  # noqa: BLE001
                return
            time.sleep(5)

    def one(path: str):
        if known(path):
            return
        crop = check(path, hold)
        if crop:
            on_found(path, crop)
        time.sleep(2)

    def loop():
        time.sleep(60)
        while True:
            try:
                if _config().get("enabled", True):
                    todo = _due_first(library())
                    for p in todo:
                        one(p)
            except Exception:  # noqa: BLE001
                logger.exception("Picture box worker error")
            time.sleep(1800)            # then look for anything new
    t = threading.Thread(target=loop, daemon=True, name="picture-box")
    t.start()
    return t
