"""Inserted breaks: somebody else's adverts left inside a recording.

Programmes taped off a modern channel carry that channel's own breaks. The
Blockbusters episodes recorded off Challenge are the case that started this
(2026-12-11): a 1983 episode, 4:3 with black bars at the sides, with a full
modern break of adverts and Sky trailers in the middle (10:42-13:57) and a
sponsor bumper and more adverts after the credits (27:32-30:07).

FINDING THEM. Black frames and silence (break_detection) see nothing here:
the channel cuts straight from programme to advert with no black at all. But
an old programme shown on a widescreen channel is PILLARBOXED, and modern
adverts are not: they fill the whole frame. So the picture's active width,
measured once a second, is a clean signal. On the Blockbusters episode it found
exactly the two blocks above and nothing else. Only pillarboxed files can be
judged this way; a file whose own picture already fills the frame is marked
"not checkable" after a quick sample, without decoding the whole thing.

NOTHING IS SKIPPED ON THE DETECTOR'S SAY-SO. A detected block is "proposed"
until someone accepts it in Library > Processing, or the file's folder is set
to accept automatically. Only accepted blocks change anything on air.

ON AIR. Nothing in the file is changed. Accepted blocks are left out:
  * the running time everything sees (duration_cache.get_duration) is the
    file minus its accepted blocks, so the schedule sizes the slot right;
  * playout works in that shorter "programme time" and converts to file
    positions only where it talks to the player (ContentMap below);
  * a block in the middle becomes the place for one of the station's own
    breaks; a block at the start or end is simply never played.

VT CLOCKS between the parts of a recording are the same problem with another
picture, so they are kept, shown and left out the same way ("kind": "clock" on
the block). clock_finder.py finds them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import statistics
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_STORE_PATH = Path("config/inserted_breaks.json")
_lock = threading.RLock()
_cache: Dict[str, object] = {"mtime": None, "data": None, "checked": 0.0}
_RECHECK_SECS = 5.0

DEFAULT_SETTINGS = {
    "enabled": False,               # scan in the background
    "auto_accept_folders": [],      # folders whose detections are accepted at once
    "run_when_idle": True,          # outside the night window, only below max_load
    "max_load": 1.5,
    "night_start_hour": 23,
    "night_end_hour": 7,
}

# Detection thresholds. Measured on Blockbusters off Challenge, 640x360:
# programme 540 wide (4:3 in 16:9), adverts 636, dark scenes a little narrower.
_PILLARBOX_MAX = 0.90     # programme picture at most this fraction of the frame width
_WIDE_MIN = 0.95          # an inserted block fills at least this much
_MERGE_GAP = 8            # seconds of non-wide inside a block (a dark advert) still joins it
_MIN_BLOCK = 15           # shorter full-width moments are the programme's own (a caption)
_EDGE_SNAP = 3.0          # a block this close to either end of the file touches it
_SAMPLE_POINTS = 11       # quick pre-check: frames sampled to see if the file is pillarboxed
_SCAN_NICE = 19
_MAX_SCAN_SECONDS = 4 * 3600


# ---------------------------------------------------------------- the store
def _load() -> dict:
    """The whole store, re-read only when the file changes (checked at most
    every few seconds: get_duration calls this on every lookup)."""
    with _lock:
        now = time.monotonic()
        if _cache["data"] is not None and now - float(_cache["checked"]) < _RECHECK_SECS:
            return _cache["data"]  # type: ignore[return-value]
        _cache["checked"] = now
        try:
            mtime = _STORE_PATH.stat().st_mtime_ns
        except OSError:
            mtime = None
        if _cache["data"] is not None and mtime == _cache["mtime"]:
            return _cache["data"]  # type: ignore[return-value]
        data = {"settings": dict(DEFAULT_SETTINGS), "files": {}}
        if mtime is not None:
            try:
                raw = json.loads(_STORE_PATH.read_text())
                data["settings"].update(raw.get("settings") or {})
                data["files"] = raw.get("files") or {}
            except Exception:  # noqa: BLE001
                logger.exception("Inserted breaks: could not read %s", _STORE_PATH)
        _cache.update(mtime=mtime, data=data)
        _rebuild_index(data)
        return data


def _save(data: dict) -> None:
    with _lock:
        _STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STORE_PATH.with_suffix(".json.new")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, _STORE_PATH)
        try:
            _cache.update(mtime=_STORE_PATH.stat().st_mtime_ns, data=data,
                          checked=time.monotonic())
        except OSError:
            _cache.update(data=None)
        _rebuild_index(data)


# path -> sorted accepted [(start, end)], the one thing the hot paths read.
_index: Dict[str, List[Tuple[float, float]]] = {}


def _rebuild_index(data: dict) -> None:
    idx = {}
    for path, rec in (data.get("files") or {}).items():
        spans = sorted((float(s["start"]), float(s["end"])) for s in rec.get("spans") or []
                       if s.get("status") == "accepted" and float(s["end"]) > float(s["start"]))
        if spans:
            idx[path] = spans
    _index.clear()
    _index.update(idx)


def settings() -> dict:
    return dict(_load()["settings"])


def save_settings(patch: dict) -> dict:
    with _lock:
        data = _load()
        data = {"settings": dict(data["settings"]), "files": dict(data["files"])}
        for k, v in (patch or {}).items():
            if k in DEFAULT_SETTINGS:
                data["settings"][k] = v
        data["settings"]["enabled"] = bool(data["settings"].get("enabled"))
        data["settings"]["auto_accept_folders"] = sorted(
            {str(f).rstrip("/") for f in data["settings"].get("auto_accept_folders") or [] if f})
        _save(data)
        return dict(data["settings"])


def record(path: str) -> Optional[dict]:
    rec = _load()["files"].get(path)
    return json.loads(json.dumps(rec)) if rec else None


def accepted_spans(path: Optional[str]) -> List[Tuple[float, float]]:
    """Accepted blocks of `path`, in file seconds, sorted. [] for almost every
    file — the hot paths call this constantly."""
    if not path:
        return []
    _load()
    return list(_index.get(path) or [])


def skipped_seconds(path: Optional[str]) -> float:
    return sum(e - s for s, e in accepted_spans(path))


# ------------------------------------------------------------ programme time
class ContentMap:
    """Programme time <-> file time for one file with blocks left out.

    Programme time is the file with every accepted block removed. With no
    blocks the two are the same and every method is the identity, so a file
    with nothing accepted behaves exactly as it always has."""

    def __init__(self, spans: List[Tuple[float, float]], speed: float = 1.0):
        # A film shown at 25 frames a second (film_speed) gets through more than
        # a second of its file in a second of air. Programme time is air time.
        self.speed = float(speed or 1.0)
        self.spans = sorted((float(s), float(e)) for s, e in spans if e > s)

    def __bool__(self) -> bool:
        return bool(self.spans) or self.speed != 1.0

    def to_file(self, c: float, side: str = "resume") -> float:
        """File position for programme position `c`. Exactly at a block,
        "until" means stop BEFORE it (the block's start) and "resume" means
        carry on AFTER it (the block's end)."""
        c = max(0.0, float(c)) * self.speed
        consumed, pos = 0.0, 0.0
        for s, e in self.spans:
            seg = max(0.0, s - pos)
            edge = consumed + seg
            if c < edge - 0.05 or (side == "until" and c <= edge + 0.05):
                return pos + (c - consumed)
            consumed, pos = edge, max(pos, e)
        return pos + (c - consumed)

    def from_file(self, f: float) -> float:
        """Programme position for file position `f`. Inside a block, the
        block's own programme position (where it was cut out)."""
        f = float(f)
        skipped = 0.0
        for s, e in self.spans:
            if f >= e:
                skipped += e - s
            elif f > s:
                return (s - skipped) / self.speed
            else:
                break
        return (f - skipped) / self.speed

    def interior_positions(self, raw_total: float) -> List[float]:
        """Programme positions of blocks that have programme on BOTH sides —
        the places a break belongs. Blocks touching either end are just trims."""
        out = []
        for s, e in self.spans:
            if s > _EDGE_SNAP and (not raw_total or e < raw_total - _EDGE_SNAP):
                out.append(round(self.from_file(s), 2))
        return out

    def hops_between(self, f_from: float, f_to: Optional[float]) -> List[Tuple[float, float]]:
        """Blocks lying wholly inside the file range (f_from, f_to): played
        through, they would put the other channel's adverts on air, so they are
        jumped over."""
        return [(s, e) for s, e in self.spans
                if s > f_from + 0.5 and (f_to is None or s < f_to - 0.5)]


def content_map(path: Optional[str]) -> ContentMap:
    import film_speed
    return ContentMap(accepted_spans(path), film_speed.speed_of(path))


def content_break_points(path: Optional[str], raw_points: List[float],
                         raw_total: float = 0.0) -> List[float]:
    """Detected break points converted to programme time, plus the place
    each interior block was cut from — the strongest break point there is:
    the original broadcaster broke there too. For a file with nothing
    accepted, `raw_points` unchanged."""
    cm = content_map(path)
    if not cm:
        return list(raw_points)
    pts = {round(cm.from_file(p), 1) for p in raw_points
           if not any(s < p < e for s, e in cm.spans)}
    pts.update(round(p, 1) for p in cm.interior_positions(raw_total))
    return sorted(pts)


def content_end_file(path: Optional[str], raw_total: float) -> float:
    """Where the programme finishes in the FILE: the start of a block that
    runs to the end, else the end. The coming-up band is timed from this."""
    for s, e in reversed(accepted_spans(path)):
        if raw_total and e >= raw_total - _EDGE_SNAP:
            return s
        break
    return raw_total


# ------------------------------------------------------------------ detection
_CROP_RE = re.compile(r"w:(-?\d+) h:(-?\d+) x:(-?\d+) y:(-?\d+)(?: pts:\S+)? t:(-?[\d.]+)")


def _ffmpeg_crop(path: str, args_before: List[str], fps: float, timeout: float,
                 cancel_when: Optional[Callable[[], bool]] = None) -> Optional[List[Tuple[float, int, int]]]:
    """[(t, active_width, active_height)] from ffmpeg's cropdetect."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-threads", "1", *args_before, "-i", path,
           "-an", "-sn", "-vf", f"fps={fps},cropdetect=limit=24:round=2:reset=1",
           "-f", "null", "-"]

    def _nice():
        try:
            os.nice(_SCAN_NICE)
        except Exception:  # noqa: BLE001
            pass
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True, errors="replace",
                                preexec_fn=_nice if os.name == "posix" else None)
    except Exception as e:  # noqa: BLE001
        logger.warning("Inserted breaks: ffmpeg would not start: %s", e)
        return None
    out: List[Tuple[float, int, int]] = []
    started = time.time()
    try:
        assert proc.stderr is not None
        for line in proc.stderr:
            m = _CROP_RE.search(line)
            if m:
                out.append((float(m.group(5)), int(m.group(1)), int(m.group(2))))
            if time.time() - started > timeout or (cancel_when and cancel_when()):
                proc.kill()
                proc.wait()
                return None
        proc.wait()
    except Exception:  # noqa: BLE001
        proc.kill()
        return None
    # The t: stamp is not always usable (seen: the same value on every line);
    # at a fixed fps the line number is the time.
    if len({round(t) for t, _w, _h in out}) < max(2, len(out) // 2):
        out = [(i / fps, w, h) for i, (_t, w, h) in enumerate(out)]
    return out


def _probe_frame(path: str) -> Tuple[int, int, float]:
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height:format=duration",
                        "-of", "json", path], capture_output=True, text=True, timeout=60)
    d = json.loads(p.stdout or "{}")
    st = (d.get("streams") or [{}])[0]
    return int(st.get("width") or 0), int(st.get("height") or 0), float((d.get("format") or {}).get("duration") or 0)


def _is_wide(w: int, fw: int, base: float) -> bool:
    return w >= max(_WIDE_MIN * fw, base + 0.05 * fw)


def detect(path: str, cancel_when: Optional[Callable[[], bool]] = None) -> Dict:
    """Scan one file. Returns {checkable, reason?, spans:[{start,end}],
    frame_width, programme_width, duration} — or {error} on failure."""
    try:
        fw, fh, dur = _probe_frame(path)
    except Exception as e:  # noqa: BLE001
        return {"error": f"could not probe: {e}"}
    if not fw or not dur:
        return {"error": "no video or no duration"}
    if dur > _MAX_SCAN_SECONDS:
        return {"checkable": False, "reason": "too long to scan", "duration": dur, "spans": []}
    # Quick look first: a file that is not pillarboxed cannot be judged this
    # way, and finding that out from a few frames saves decoding all of it.
    widths = []
    for i in range(_SAMPLE_POINTS):
        t = dur * (i + 0.5) / _SAMPLE_POINTS
        r = _ffmpeg_crop(path, ["-ss", f"{t:.1f}", "-t", "2"], 2, 60, cancel_when)
        if r is None and cancel_when and cancel_when():
            return {"error": "cancelled"}
        widths += [w for _t, w, h in (r or []) if w > 0 and h > fh * 0.5]
    if not widths:
        return {"error": "could not measure the picture"}
    base = statistics.median(widths)
    if base > _PILLARBOX_MAX * fw:
        return {"checkable": False, "reason": "picture fills the frame", "duration": dur,
                "frame_width": fw, "programme_width": int(base), "spans": []}

    rows = _ffmpeg_crop(path, [], 1, max(600.0, dur * 1.5), cancel_when)
    if rows is None:
        return {"error": "cancelled" if (cancel_when and cancel_when()) else "scan failed"}
    progw = [w for _t, w, h in rows if w > 0 and not _is_wide(w, fw, base)]
    if progw:
        base = statistics.median(progw)
    wide = [int(round(t)) for t, w, h in rows if _is_wide(w, fw, base)]
    runs: List[List[int]] = []
    for t in wide:
        if runs and t - runs[-1][1] <= _MERGE_GAP:
            runs[-1][1] = t
        else:
            runs.append([t, t])
    spans = []
    for a, b in runs:
        if b - a + 1 < _MIN_BLOCK:
            continue
        s = _refine(path, float(a), "start", fw, fh, base, cancel_when)
        e = _refine(path, float(b) + 1.0, "end", fw, fh, base, cancel_when)
        if s <= _EDGE_SNAP:
            s = 0.0
        if e >= dur - _EDGE_SNAP:
            e = dur
        if e - s >= _MIN_BLOCK:
            spans.append({"start": round(s, 2), "end": round(e, 2)})
    return {"checkable": True, "duration": dur, "frame_width": fw,
            "programme_width": int(base), "spans": spans}


def _refine(path: str, t: float, edge: str, fw: int, fh: int, base: float,
            cancel_when) -> float:
    """Pin a block's edge to a tenth of a second. Dark frames at the join go
    to the BLOCK, so the station's own break replaces the fade too."""
    lo = max(0.0, t - 3.0)
    rows = _ffmpeg_crop(path, ["-ss", f"{lo:.2f}", "-t", "6"], 10, 60, cancel_when)
    if not rows:
        return t

    def prog(w, h):  # a programme frame: picture, and at the programme's width
        return w > 0 and h > fh * 0.5 and not _is_wide(w, fw, base) and w >= base - 0.08 * fw
    samples = [(lo + rt, prog(w, h)) for rt, w, h in rows]
    if edge == "start":
        # The last programme frame before the block; the block starts after it.
        last = None
        for st, is_prog in samples:
            if st > t + 1.0:
                break
            if is_prog:
                last = st
        return (last + 0.1) if last is not None else t
    first = None
    for st, is_prog in reversed(samples):
        if st < t - 1.0:
            break
        if is_prog:
            first = st
    return first if first is not None else t


# -------------------------------------------------------------- the decisions
def _folder_auto(path: str, folders: List[str]) -> bool:
    d = os.path.dirname(path)
    return any(d == f or d.startswith(f + "/") for f in folders)


def save_scan(path: str, source: Optional[str], result: Dict) -> dict:
    """Record a scan. Earlier decisions on the same block survive a re-scan."""
    with _lock:
        data = _load()
        data = {"settings": dict(data["settings"]), "files": dict(data["files"])}
        old = data["files"].get(path) or {}
        oldspans = old.get("spans") or []
        auto = _folder_auto(path, data["settings"].get("auto_accept_folders") or [])
        spans = []
        for sp in result.get("spans") or []:
            prev = next((o for o in oldspans if abs(float(o["start"]) - sp["start"]) < 5
                         and abs(float(o["end"]) - sp["end"]) < 5), None)
            if prev and prev.get("status") in ("accepted", "rejected"):
                spans.append(prev)
            else:
                spans.append({**sp, "status": "accepted" if auto else "proposed",
                              "detected": [sp["start"], sp["end"]],
                              **({"decided_by": "folder"} if auto else {})})
        # A block someone added or kept by hand stays, found again or not, and
        # so does a clock: this scan does not look for those.
        for o in oldspans:
            if (o.get("manual") or o.get("kind") == "clock") and o not in spans:
                spans.append(o)
        rec = {**{k: old[k] for k in ("clocks_checked", "clocks_error") if k in old},
               "source": source, "scanned_at": datetime.now().isoformat(timespec="seconds"),
               "checkable": result.get("checkable"), "reason": result.get("reason"),
               "scan_error": result.get("error"), "duration": result.get("duration"),
               "frame_width": result.get("frame_width"),
               "programme_width": result.get("programme_width"),
               "spans": sorted(spans, key=lambda s: float(s["start"]))}
        data["files"][path] = rec
        _save(data)
        return rec


def save_clocks(path: str, source: Optional[str], result: Dict) -> dict:
    """Record a look for VT clocks (clock_finder.find). Always proposed, even in
    a folder accepted automatically: that was said about adverts. One that
    overlaps a block already here, whatever was decided about it, is not news."""
    with _lock:
        data = _load()
        data = {"settings": dict(data["settings"]), "files": dict(data["files"])}
        rec = json.loads(json.dumps(data["files"].get(path) or {"source": source, "spans": []}))
        spans = rec.setdefault("spans", [])
        for sp in result.get("spans") or []:
            if not any(float(o["start"]) < sp["end"] and sp["start"] < float(o["end"]) for o in spans):
                spans.append({**sp, "kind": "clock", "status": "proposed",
                              "detected": [sp["start"], sp["end"]]})
        spans.sort(key=lambda s: float(s["start"]))
        rec["clocks_checked"] = datetime.now().isoformat(timespec="seconds")
        rec["clocks_error"] = result.get("error")
        if not rec.get("duration") and result.get("duration"):
            rec["duration"] = result["duration"]
        data["files"][path] = rec
        _save(data)
        return rec


def decide(path: str, index: int, decision: str, start: Optional[float] = None,
           end: Optional[float] = None) -> dict:
    """accept / reject / reset one block, optionally with its edges moved."""
    with _lock:
        data = _load()
        data = {"settings": dict(data["settings"]), "files": dict(data["files"])}
        rec = json.loads(json.dumps(data["files"].get(path) or {}))
        spans = rec.get("spans") or []
        if not 0 <= index < len(spans):
            return {"error": "no such block"}
        sp = spans[index]
        if start is not None:
            sp["start"] = round(max(0.0, float(start)), 2)
        if end is not None:
            sp["end"] = round(float(end), 2)
        if float(sp["end"]) - float(sp["start"]) < 1:
            return {"error": "the block must end after it starts"}
        sp["status"] = {"accept": "accepted", "reject": "rejected"}.get(decision, "proposed")
        sp["decided_at"] = datetime.now().isoformat(timespec="seconds")
        sp["decided_by"] = "hand"
        rec["spans"] = sorted(spans, key=lambda s: float(s["start"]))
        data["files"][path] = rec
        _save(data)
        logger.info("Inserted breaks: %s block %.0f-%.0fs of %s", sp["status"],
                    float(sp["start"]), float(sp["end"]), Path(path).name)
        return rec


def add_block(path: str, source: Optional[str], start: float, end: float) -> dict:
    """A block marked by hand (the detector missed it, or the file is not
    pillarboxed). Accepted at once: a person chose it."""
    with _lock:
        data = _load()
        data = {"settings": dict(data["settings"]), "files": dict(data["files"])}
        rec = json.loads(json.dumps(data["files"].get(path) or {"source": source, "spans": []}))
        if float(end) - float(start) < 1:
            return {"error": "the block must end after it starts"}
        rec.setdefault("spans", []).append({
            "start": round(float(start), 2), "end": round(float(end), 2), "status": "accepted",
            "manual": True, "decided_by": "hand",
            "decided_at": datetime.now().isoformat(timespec="seconds")})
        rec["spans"].sort(key=lambda s: float(s["start"]))
        data["files"][path] = rec
        _save(data)
        return rec


def accept_folder(folder: str, remember: bool = True) -> int:
    """Accept every proposed block under `folder` and, with `remember`, accept
    future ones there as they are found."""
    folder = folder.rstrip("/")
    n = 0
    with _lock:
        data = _load()
        data = {"settings": dict(data["settings"]), "files": dict(data["files"])}
        for path, rec in list(data["files"].items()):
            if not _folder_auto(path, [folder]):
                continue
            rec = json.loads(json.dumps(rec))
            for sp in rec.get("spans") or []:
                if sp.get("status") == "proposed":
                    sp.update(status="accepted", decided_by="folder",
                              decided_at=datetime.now().isoformat(timespec="seconds"))
                    n += 1
            data["files"][path] = rec
        if remember:
            data["settings"]["auto_accept_folders"] = sorted(
                set(data["settings"].get("auto_accept_folders") or []) | {folder})
        _save(data)
    return n


def review_rows() -> Dict:
    """Files with blocks, for the review list: proposed first, then decided."""
    data = _load()
    rows = []
    for path, rec in data["files"].items():
        spans = rec.get("spans") or []
        if not spans:
            continue
        rows.append({"path": path, "source": rec.get("source"),
                     "folder": os.path.dirname(path), "name": Path(path).name,
                     "duration": rec.get("duration"), "scanned_at": rec.get("scanned_at"),
                     "spans": spans,
                     "pending": sum(1 for s in spans if s.get("status") == "proposed"),
                     "skipped": round(sum(float(s["end"]) - float(s["start"]) for s in spans
                                          if s.get("status") == "accepted"), 1)})
    rows.sort(key=lambda r: (r["pending"] == 0, r["folder"].lower(), r["name"].lower()))
    files = data["files"]
    return {"rows": rows, "settings": dict(data["settings"]),
            "scanned": sum(1 for r in files.values() if r.get("scanned_at")),
            "clocks_checked": sum(1 for r in files.values() if r.get("clocks_checked")),
            "checkable": sum(1 for r in files.values() if r.get("checkable")),
            "not_checkable": sum(1 for r in files.values() if r.get("checkable") is False),
            "errors": sum(1 for r in files.values() if r.get("scan_error") or r.get("error")),
            "status": dict(_status)}


# ------------------------------------------------------------------ the worker
_status: Dict[str, object] = {"running": False, "current": None, "last": None, "left": None}
_wake = threading.Event()
_run_lock = threading.Lock()


def _in_night(cfg: dict) -> bool:
    h = datetime.now().hour
    a, b = int(cfg.get("night_start_hour", 23)), int(cfg.get("night_end_hour", 7))
    return (a <= h or h < b) if a > b else (a <= h < b)


def _may_run(cfg: dict) -> bool:
    if not cfg.get("enabled"):
        return False
    if _in_night(cfg):
        return True
    if not cfg.get("run_when_idle", True):
        return False
    try:
        return os.getloadavg()[0] < float(cfg.get("max_load", 1.5))
    except OSError:
        return False


def run_once(library: Callable[[], List[str]], busy_when: Optional[Callable[[], bool]] = None,
             source_of: Optional[Callable[[str], Optional[str]]] = None,
             only: Optional[str] = None, force: bool = False) -> Optional[dict]:
    """Scan the next unscanned programme (or `only`). One file per call."""
    if not _run_lock.acquire(blocking=False):
        return None
    try:
        cfg = settings()
        if not force and not _may_run(cfg):
            return None
        done = _load()["files"]
        if only:
            todo = [only]
        else:
            import duration_cache
            # A file can be here without having been scanned: a block marked by
            # hand, or a look for clocks, makes its record too.
            todo = [p for p in library() if not (done.get(p) or {}).get("scanned_at")]
            # Shortest first: more programmes put right per hour of scanning.
            todo.sort(key=lambda p: duration_cache.get_duration(p, probe=False, raw=True) or 1e9)
        _status["left"] = len(todo)
        if not todo:
            return None
        path = todo[0]
        if busy_when and not force:
            for _ in range(60):
                if not busy_when():
                    break
                time.sleep(2)
        _status.update(running=True, current=Path(path).name)
        t0 = time.time()
        res = detect(path, cancel_when=(None if force else (lambda: not settings().get("enabled"))))
        if res.get("error") == "cancelled":
            return res
        rec = save_scan(path, source_of(path) if source_of else None, res)
        logger.info("Inserted breaks: scanned %s in %.0fs — %s", Path(path).name, time.time() - t0,
                    (f"{len(res.get('spans') or [])} block(s)" if res.get("checkable")
                     else res.get("reason") or res.get("error")))
        _status.update(last=Path(path).name, left=max(0, len(todo) - 1))
        return rec
    finally:
        _status.update(running=False, current=None)
        _run_lock.release()


def find_clocks_once(library: Callable[[], List[str]], quiet_when: Callable[[], bool],
                     source_of: Optional[Callable[[str], Optional[str]]] = None) -> Optional[dict]:
    """Look for VT clocks in the next programme not yet looked at.

    ONLY WHEN THE STATION IS SHUT, and it lets go before it opens. It
    reads whole files off the share as fast as they come, and done during the
    day (30 December 2026) that cost the picture hundreds of frames."""
    may = lambda: bool(settings().get("enabled")) and quiet_when()  # noqa: E731
    if not may() or not _run_lock.acquire(blocking=False):
        return None
    try:
        import clock_finder
        import duration_cache
        done = _load()["files"]
        todo = [p for p in library() if not (done.get(p) or {}).get("clocks_checked")]
        _status["clocks_left"] = len(todo)
        if not todo:
            return None
        length = lambda p: duration_cache.get_duration(p, probe=False, raw=True) or 0.0  # noqa: E731
        path = min(todo, key=lambda p: length(p) or 1e9)
        _status.update(running=True, current=Path(path).name)
        t0 = time.time()
        secs = duration_cache.get_duration(path, raw=True) or 0.0
        res = clock_finder.find(path, secs, cancel_when=lambda: not may())
        if res.get("error") == "cancelled":
            return None
        rec = save_clocks(path, source_of(path) if source_of else None, {**res, "duration": secs})
        _status.update(clocks_left=len(todo) - 1)
        if res.get("spans") or res.get("error"):
            logger.info("VT clocks: %s in %.0fs, %s", Path(path).name, time.time() - t0,
                        res.get("error") or f"{len(res['spans'])} between its parts")
        return rec
    finally:
        _status.update(running=False, current=None)
        _run_lock.release()


def wake() -> None:
    _wake.set()


def start_worker(library: Callable[[], List[str]], busy_when=None, source_of=None,
                 quiet_when: Optional[Callable[[], bool]] = None) -> threading.Thread:
    def loop():
        while True:
            did = clocks = None
            try:
                did = run_once(library, busy_when, source_of)
                if not did and quiet_when:
                    clocks = find_clocks_once(library, quiet_when, source_of)
            except Exception:  # noqa: BLE001
                logger.exception("Inserted breaks worker error")
            _wake.clear()
            # Straight on to the next file while there is work and leave to do
            # it; otherwise look again in ten minutes.
            _wake.wait(20 if did else 3 if clocks else 600)

    t = threading.Thread(target=loop, daemon=True, name="inserted-breaks")
    t.start()
    return t
