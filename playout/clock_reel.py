"""Clock reels: a ticking junction clock rendered minutes AHEAD of airtime.

A clock clip used to be rendered when its junction step came up. That took
12-16s here (one frame drawn per second, then an encode and a normalise), so a
Channel B junction regularly sat on a blank holder waiting for it (live
2026-12-11 21:27: "waited 10s for a step to build"). It also meant the second
hand could not be trusted: the clip started ticking from whenever the build
began, not from when it aired, which is why junction clocks had it switched off.

Now the playout engine knows roughly when the next clock will air as soon as
the programme before it starts (the junction is anchored to the next slot's
start). So a REEL is rendered in the background then: a few minutes of the
clock ticking, covering a window either side of the predicted airtime, drawn
in a separate low-priority process so it never competes with playout.

When the clock goes to air it is not a clip of its own but a two-line mpv EDL
file pointing INTO the reel: "play from here, for this long". The offset is
written at the instant of the loadfile (prepare(), called from the mpv wrapper),
so the second hand shows the real time to the second however early or late the
junction ran. The fades are per-file video filters on the same load. Nothing is
built at airtime, so nothing is waited for.

The reel's frames come from the channel's own clock design when it has one (a
Producer template tagged "clock", the same one the live Clock button uses),
else the built-in face — see clock_ident.frame_painter.
"""

from __future__ import annotations

import json
import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, Optional

logger = logging.getLogger(__name__)

REEL_DIR = Path("cache/normalized/clock_reels")
FADE_SECONDS = 0.4
# What mpv needs between the loadfile and the first frame on screen. The reel
# ticks on whole seconds, so this only nudges which side of a tick the cut
# lands on.
_LOAD_LATENCY = 0.15
# Measured on the Pi 4 with a programme playing: ~0.22s to draw a frame plus
# ~0.3s of encode per second of footage. Used to aim a cold build's first tick
# at the moment the build will actually be ready.
_BUILD_SECS_PER_SECOND = 0.6
_BUILD_FIXED_SECS = 3.0
# Reels kept on disk (each is a few MB); older ones are removed on each build.
_KEEP_REELS = 4

_lock = threading.Lock()
_edls: Dict[str, Dict] = {}


def build_eta(seconds: float) -> float:
    """How long a reel of `seconds` takes to build, roughly."""
    return _BUILD_FIXED_SECS + _BUILD_SECS_PER_SECOND * max(1.0, seconds)


def face_key(channel: Optional[int], template_id: Optional[str], branded: bool,
             show_seconds: bool) -> str:
    """What a reel looks like, for matching a reel to a step."""
    face = template_id or ("branded" if branded else "generic")
    return f"{channel}|{face}|{int(bool(show_seconds))}"


def build_reel(t0: float, seconds: int, channel: Optional[int], template_id: Optional[str],
               branded: bool, show_seconds: bool,
               wanted: Optional[Callable[[], bool]] = None) -> Optional[Dict]:
    """Render a reel whose first frame shows wall-clock time `t0` (epoch,
    whole second) and which runs `seconds`. Blocks until done; call it from a
    background thread. Returns the reel record, or None if the render failed,
    or was stopped because `wanted` said so."""
    REEL_DIR.mkdir(parents=True, exist_ok=True)
    seconds = int(max(2, math.ceil(seconds)))
    t0 = float(int(t0))
    out = REEL_DIR / f"reel_{int(t0)}_{seconds}_{uuid.uuid4().hex[:6]}.mp4"
    args = {"out": str(out), "t0": t0, "seconds": seconds, "channel": channel,
            "template_id": template_id, "branded": bool(branded),
            "show_seconds": bool(show_seconds)}
    cmd = ["nice", "-n", "19", sys.executable, "-m", "playout.clock_reel", json.dumps(args)]
    started = time.time()
    try:
        r = _run_while(cmd, 60 + 4 * seconds, wanted)
        if r is None:
            logger.info("Clock reel given up: it is no longer wanted")
            for left in REEL_DIR.glob(out.name + "*"):
                left.unlink(missing_ok=True)
            return None
    except subprocess.TimeoutExpired:
        logger.warning("Clock reel render timed out (%ds of clock)", seconds)
        out.unlink(missing_ok=True)
        return None
    if r.returncode != 0 or not out.exists():
        logger.warning("Clock reel render failed: %s", (r.stderr or r.stdout).strip()[-400:])
        out.unlink(missing_ok=True)
        return None
    record = {"path": str(out.resolve()), "t0": t0, "secs": float(seconds),
              "face": face_key(channel, template_id, branded, show_seconds)}
    try:   # so a restart can find it again (saved_reels)
        Path(str(out) + ".json").write_text(json.dumps(record))
    except OSError:
        pass
    _tidy(keep=out)
    logger.info("Clock reel built: %ds from %s (%s) in %.0fs", seconds,
                time.strftime("%H:%M:%S", time.localtime(t0)),
                template_id or ("branded" if branded else "generic"), time.time() - started)
    return record


def _run_while(cmd: list, timeout: float, wanted) -> Optional[subprocess.CompletedProcess]:
    """subprocess.run, but ended (None) as soon as `wanted()` is False."""
    if wanted is None:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=os.getcwd())
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            cwd=os.getcwd(), start_new_session=True)
    ends = time.monotonic() + timeout
    try:
        while wanted():
            try:
                out, err = proc.communicate(timeout=0.5)
                return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                if time.monotonic() > ends:
                    raise
        return None
    finally:
        if proc.poll() is None:         # with the encoder it started
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()


def saved_reels() -> list:
    """Reels already on disk that are still in date — a restart used to forget
    them and build the same reel again, which took long enough to miss its
    junction (2026-12-13 16:39)."""
    out = []
    now = time.time()
    for meta in REEL_DIR.glob("reel_*.mp4.json"):
        try:
            rec = json.loads(meta.read_text())
            if rec["t0"] + rec["secs"] > now and os.path.exists(rec["path"]):
                out.append(rec)
        except Exception:  # noqa: BLE001
            continue
    return out


def covers(reel: Optional[Dict], face: str, start: float, end: float) -> bool:
    """Whether `reel` has this face and runs from `start` to `end` (epoch)."""
    return bool(reel and reel.get("face") == face and os.path.exists(reel.get("path") or "")
                and reel["t0"] <= start and reel["t0"] + reel["secs"] >= end)


def voice_track(vo_audio: str, lead: float, hold: float) -> Optional[str]:
    """The voice-over as its own track for a clock airing: `lead` seconds of
    silence, the line, then silence to `hold` — 48k stereo like the reel. The
    reel's own audio is silent, so this IS the clock's sound (the same as the
    card voice-over mix does over a silent card: the voice, delayed)."""
    REEL_DIR.mkdir(parents=True, exist_ok=True)
    out = REEL_DIR / f"vo_{uuid.uuid4().hex[:10]}.wav"
    r = subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(vo_audio),
                        "-af", f"adelay={int(lead * 1000)}:all=1,apad=whole_dur={hold:.3f}",
                        "-t", f"{hold:.3f}", "-ac", "2", "-ar", "48000", str(out)],
                       capture_output=True, text=True)
    if r.returncode != 0 or not out.exists():
        logger.warning("Clock voice track failed: %s", r.stderr.strip()[-300:])
        return None
    return str(out.resolve())


def make_edl(reel: Dict, hold: float, voice: Optional[str] = None) -> str:
    """A clip file for one airing of the clock, `hold` seconds long, played
    out of `reel`, with `voice` (see voice_track) as its sound if given. Its
    offset is filled in by prepare() when it is loaded."""
    REEL_DIR.mkdir(parents=True, exist_ok=True)
    path = str((REEL_DIR / f"clock_{uuid.uuid4().hex[:10]}.edl").resolve())
    entry = {"reel": reel["path"], "t0": reel["t0"], "secs": reel["secs"], "hold": float(hold),
             "voice": voice}
    with _lock:
        _edls[path] = entry
    _write_edl(path, entry, _offset_for(entry, time.time()))
    return path


def _offset_for(entry: Dict, at: float) -> float:
    return min(max(0.0, at - entry["t0"]), max(0.0, entry["secs"] - entry["hold"]))


def _write_edl(path: str, entry: Dict, offset: float) -> None:
    reel = entry["reel"]
    hold = entry["hold"]
    voice = entry.get("voice")
    if voice:
        # Two streams: the reel's picture (and its silent track), then the
        # voice as a second audio track, chosen with aid=2 in prepare().
        body = (f"# mpv EDL v0\n!new_stream\n%{len(reel.encode())}%{reel},{offset:.3f},{hold:.3f}\n"
                f"!new_stream\n%{len(voice.encode())}%{voice},0,{hold:.3f}\n")
    else:
        body = f"# mpv EDL v0\n%{len(reel.encode())}%{reel},{offset:.3f},{hold:.3f}\n"
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(body)
    os.replace(tmp, path)


def prepare(path: str) -> Optional[str]:
    """Called by the mpv wrapper just before it loads `path`. For a clock EDL,
    point it at the second that is airing NOW and return the per-file mpv
    options (fades, software decode so the fade filter can run). None for
    anything else."""
    key = os.path.abspath(path)
    with _lock:
        entry = _edls.get(key)
    if not entry:
        return None
    want = time.time() + _LOAD_LATENCY - entry["t0"]
    offset = _offset_for(entry, time.time() + _LOAD_LATENCY)
    if abs(offset - want) > 1.0:
        logger.warning("Clock reel did not cover this airing: showing a time %+.0fs out "
                       "(reel %s-%s)", offset - want,
                       time.strftime("%H:%M:%S", time.localtime(entry["t0"])),
                       time.strftime("%H:%M:%S", time.localtime(entry["t0"] + entry["secs"])))
    try:
        _write_edl(key, entry, offset)
    except OSError:
        logger.exception("Clock EDL write failed")
    hold = entry["hold"]
    from playout.fades import fade_out_window
    out_at, out_dur = fade_out_window(hold, FADE_SECONDS)
    graph = (f"lavfi=[fade=t=in:st=0:d={FADE_SECONDS}:color=black,"
             f"fade=t=out:st={out_at:.3f}:d={out_dur:.3f}:color=black]")
    opts = f"hwdec=no,vf=%{len(graph)}%{graph}"
    return opts + (",aid=2" if entry.get("voice") else "")


def seconds_out(path: str) -> float:
    """How far from the real time the clock in `path` would be if it went out
    now. 0 for anything that is not a clock."""
    with _lock:
        entry = _edls.get(os.path.abspath(str(path)))
    if not entry:
        return 0.0
    now = time.time()
    return abs(_offset_for(entry, now) - (now - entry["t0"]))


def edl_duration(path: str) -> Optional[float]:
    """Length of an mpv EDL file (the sum of its segments) — for duration_cache,
    which cannot probe one."""
    try:
        total = 0.0
        streams = 0
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if line.startswith("!new_stream"):
                streams += 1
                if streams > 1:
                    break       # the voice stream runs alongside, not after
                continue
            if not line or line.startswith("#") or line.startswith("!"):
                continue
            if line.startswith("%"):
                n_end = line.index("%", 1)
                n = int(line[1:n_end])
                rest = line[n_end + 1 + n:]
            else:
                rest = line[line.index(","):] if "," in line else ""
            parts = [p for p in rest.split(",") if p != ""]
            if len(parts) >= 2:
                total += float(parts[1].split("=")[-1])
        return total or None
    except Exception:  # noqa: BLE001
        return None


def _tidy(keep: Path) -> None:
    try:
        reels = sorted(REEL_DIR.glob("reel_*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in reels[_KEEP_REELS:]:
            if old != keep:
                old.unlink(missing_ok=True)
                Path(str(old) + ".json").unlink(missing_ok=True)
        for part in REEL_DIR.glob("*.part.mp4"):
            if part.stat().st_mtime < time.time() - 3600:
                part.unlink(missing_ok=True)
        cutoff = time.time() - 6 * 3600
        for wav in REEL_DIR.glob("vo_*.wav"):
            if wav.stat().st_mtime < cutoff:
                wav.unlink(missing_ok=True)
        for edl in REEL_DIR.glob("clock_*.edl"):
            if edl.stat().st_mtime < cutoff:
                with _lock:
                    _edls.pop(str(edl.resolve()), None)
                edl.unlink(missing_ok=True)
    except OSError:
        pass


def _render(args: Dict) -> int:
    """Subprocess entry: draw each second's frame and pipe it to ffmpeg."""
    from datetime import datetime, timedelta
    from playout.asset_pipeline import COLOR_ARGS, FPS, WIDTH, HEIGHT
    from playout.clock_ident import frame_painter
    import channels
    out = args["out"]
    seconds = int(args["seconds"])
    start = datetime.fromtimestamp(float(args["t0"]))
    tmp = out + ".part.mp4"
    with channels.scoped(args.get("channel")):
        paint = frame_painter(branded=args["branded"], show_seconds=args["show_seconds"],
                              template_id=args.get("template_id"))
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}",
               "-framerate", "1", "-i", "-",
               "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
               "-t", str(seconds), "-r", str(FPS), "-pix_fmt", "yuv420p", *COLOR_ARGS,
               "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
               # A keyframe on every tick, so a cut into the reel at any second
               # decodes at once.
               "-g", str(FPS), "-keyint_min", str(FPS), "-sc_threshold", "0",
               "-threads", "2", "-c:a", "aac", "-b:a", "64k", "-shortest",
               "-movflags", "+faststart", tmp]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for i in range(seconds):
                img = paint(start + timedelta(seconds=i)).convert("RGB")
                if img.size != (WIDTH, HEIGHT):
                    img = img.resize((WIDTH, HEIGHT))
                p.stdin.write(img.tobytes())
            p.stdin.close()
        except BrokenPipeError:
            pass
        err = p.stderr.read().decode(errors="replace")
        rc = p.wait()
    if rc != 0:
        sys.stderr.write(err)
        Path(tmp).unlink(missing_ok=True)
        return rc or 1
    os.replace(tmp, out)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    sys.exit(_render(json.loads(sys.argv[1])))
