#!/usr/bin/env python3
"""Network stream: a live copy of the television, for other screens.

WHY A SEPARATE SERVICE. The first stream engine (removed 2026-07-28) ran inside
the station and software-encoded the whole schedule; it competed with the TV for
the CPU and both suffered. This one is a MIRROR, not a second playout: it
captures what the set is already showing, scales it down to PAL-sized 576p and
encodes that. It runs as its own process (tvstream.service), niced and pinned to
a subset of cores, so when the box is busy the STREAM drops frames and the
television does not. If it crashes, the television never notices.

CAPTURE (config/stream_config.json "capture"):
  test          bars and tone. Proves encoding, serving and the viewers'
                players without touching anything on the station.
  kms           the Pi's own screen, read back from the display (ffmpeg
                kmsgrab). No hardware, but needs CAP_SYS_ADMIN and gives
                picture only unless the audio tee is set up (docs/STREAMING.md).
  hdmi_capture  a USB HDMI capture stick fed from an HDMI splitter on the Pi's
                output. Picture AND sound exactly as the TV gets them, and
                nothing in the station's own audio chain changes.

CONTROL. The web UI's switch writes "enabled" into the config file
(stream_control.py) and this process polls it, so the setting survives a
restart and nothing here needs root or systemctl to be switched on and off.

STATUS. Written every two seconds to <out_dir>/status.json for the web UI.

SERVING. Port 8060 (the old engine's port):
  /stream.m3u8   the HLS stream (VLC, Kodi, Safari, Firestick, hls.js)
  /channel.m3u   a one-channel playlist for IPTV apps
  /              a watch page for a browser
Clients on the home network or Tailscale need nothing else. Anyone else must
come in through /k/<access_key>/..., and is refused if no key is set.

Run by hand to see the ffmpeg command for the current config:
    python3 stream_engine.py --print-command
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config" / "stream_config.json"
EXAMPLE_PATH = BASE / "config" / "stream_config.example.json"

logger = logging.getLogger("stream_engine")

CAPTURE_MODES = ("test", "kms", "hdmi_capture")

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "capture": "test",
    # kms: the DRM device carrying the HDMI output. Blank lets ffmpeg pick;
    # scripts/stream_selftest.sh says which one actually shows the picture.
    "kms_device": "",
    # hdmi_capture: the stick's video node and the mode to ask it for. MJPEG is
    # the only full-rate mode most cheap sticks offer over USB.
    "capture_device": "/dev/video0",
    "capture_size": "1280x720",
    "capture_fps": 30,
    "capture_format": "mjpeg",
    # ALSA capture device for the sound. Blank = a silent track, so players
    # still get a normal stream with audio in it.
    "audio_device": "",
    # Positive delays the sound, negative brings it forward. For lip sync.
    "audio_offset_ms": 0,
    "width": 1024,
    "height": 576,
    "fps": 25,
    "video_bitrate_k": 1500,
    "audio_bitrate_k": 128,
    # auto: the Pi 4's hardware H.264 encoder if it answers, else libx264.
    # The hardware one costs the CPU almost nothing, which matters on a box
    # where mpv already wants most of a core. "hardware" / "software" force it.
    "encoder": "auto",
    "preset": "veryfast",
    "segment_seconds": 2,
    "playlist_segments": 6,
    "port": 8060,
    "access_key": "",
    "cpu_cores": [2, 3],
    "nice": 10,
    # tmpfs: segments are rewritten every two seconds, all day. Not the SD card.
    "out_dir": "/dev/shm/tvstream",
    "channel_name": "",
    "stall_seconds": 20,
}

# Settings that change the ffmpeg command. A change to any of these while the
# stream is on restarts the encoder; everything else applies without one.
_ENCODE_KEYS = (
    "capture", "kms_device", "capture_device", "capture_size", "capture_fps",
    "capture_format", "audio_device", "audio_offset_ms", "width", "height",
    "fps", "video_bitrate_k", "audio_bitrate_k", "encoder", "preset", "segment_seconds",
    "playlist_segments", "out_dir",
)

_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium")

_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def _int(v: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def normalise(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Defaults filled in and every value coerced into range. A bad value is
    replaced, never raised: a typo in the JSON must not take the stream down."""
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in (raw or {}).items() if k in DEFAULTS})
    cfg["enabled"] = bool(cfg["enabled"])
    if cfg["capture"] not in CAPTURE_MODES:
        logger.warning("Unknown capture %r, using test", cfg["capture"])
        cfg["capture"] = "test"
    for k in ("kms_device", "capture_device", "capture_size", "capture_format",
              "audio_device", "access_key", "out_dir", "channel_name"):
        cfg[k] = str(cfg[k] or "").strip()
    if not re.fullmatch(r"\d{2,4}x\d{2,4}", cfg["capture_size"]):
        cfg["capture_size"] = DEFAULTS["capture_size"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{0,64}", cfg["access_key"]):
        logger.warning("access_key may only use letters, digits, - and _; ignoring it")
        cfg["access_key"] = ""
    cfg["capture_fps"] = _int(cfg["capture_fps"], 30, 1, 60)
    cfg["audio_offset_ms"] = _int(cfg["audio_offset_ms"], 0, -5000, 5000)
    # Even dimensions: yuv420p cannot hold an odd width or height.
    cfg["width"] = _int(cfg["width"], 1024, 160, 1920) // 2 * 2
    cfg["height"] = _int(cfg["height"], 576, 90, 1080) // 2 * 2
    cfg["fps"] = _int(cfg["fps"], 25, 5, 60)
    cfg["video_bitrate_k"] = _int(cfg["video_bitrate_k"], 1500, 200, 8000)
    cfg["audio_bitrate_k"] = _int(cfg["audio_bitrate_k"], 128, 32, 320)
    if cfg["preset"] not in _PRESETS:
        cfg["preset"] = "veryfast"
    if cfg["encoder"] not in ("auto", "hardware", "software"):
        cfg["encoder"] = "auto"
    cfg["segment_seconds"] = _int(cfg["segment_seconds"], 2, 1, 10)
    cfg["playlist_segments"] = _int(cfg["playlist_segments"], 6, 3, 30)
    cfg["port"] = _int(cfg["port"], 8060, 1024, 65535)
    cfg["nice"] = _int(cfg["nice"], 10, 0, 19)
    cfg["stall_seconds"] = _int(cfg["stall_seconds"], 20, 6, 300)
    cores = cfg["cpu_cores"] if isinstance(cfg["cpu_cores"], list) else []
    cfg["cpu_cores"] = sorted({c for c in cores if isinstance(c, int) and c >= 0})
    if not cfg["out_dir"]:
        cfg["out_dir"] = DEFAULTS["out_dir"]
    return cfg


def read_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    try:
        return normalise(json.loads(path.read_text()))
    except FileNotFoundError:
        return normalise({})
    except Exception as e:  # noqa: BLE001 — half-written or hand-mangled file
        logger.warning("Could not read %s (%s); using defaults", path.name, e)
        return normalise({})


def seed_config() -> None:
    """Same first-run rule as app.py's _bootstrap_configs, so the stream works
    whichever of the two services starts first after the files go in."""
    if CONFIG_PATH.exists():
        return
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if EXAMPLE_PATH.exists():
            CONFIG_PATH.write_text(EXAMPLE_PATH.read_text())
        else:
            CONFIG_PATH.write_text(json.dumps(DEFAULTS, indent=2) + "\n")
        logger.info("Seeded %s", CONFIG_PATH.name)
    except OSError:
        logger.exception("Could not seed %s", CONFIG_PATH)


def station_name(cfg: Dict[str, Any]) -> str:
    if cfg.get("channel_name"):
        return cfg["channel_name"]
    try:
        import station_identity
        return station_identity.name()
    except Exception:  # noqa: BLE001
        return "Retro TV"


# --------------------------------------------------------------------------
# The ffmpeg command
# --------------------------------------------------------------------------

def _hls_output(cfg: Dict[str, Any]) -> List[str]:
    out = Path(cfg["out_dir"])
    seg = cfg["segment_seconds"]
    return [
        "-f", "hls",
        "-hls_time", str(seg),
        "-hls_list_size", str(cfg["playlist_segments"]),
        "-hls_delete_threshold", "3",
        # append_list carries the segment numbering across an encoder restart,
        # so a player watching through a crash sees the stream continue
        # (with a discontinuity) rather than the sequence going backwards.
        "-hls_flags", "delete_segments+append_list+discont_start+omit_endlist"
                      "+temp_file+independent_segments",
        "-hls_segment_type", "mpegts",
        "-hls_segment_filename", str(out / "seg_%06d.ts"),
        str(out / "stream.m3u8"),
    ]


def build_commands(cfg: Dict[str, Any], hardware: bool = False,
                   kms_format: Optional[str] = None) -> List[List[str]]:
    """The ffmpeg command(s) for this config: one for libx264, two piped
    together for the hardware encoder (see the note at the end)."""
    w, h, fps = cfg["width"], cfg["height"], cfg["fps"]
    seg = cfg["segment_seconds"]
    scale = f"scale={w}:{h}:flags=bilinear"

    # Progress goes to stderr, because with the hardware encoder stdout is
    # carrying the stream itself.
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
           "-nostats", "-progress", "pipe:2", "-stats_period", "2"]

    mode = cfg["capture"]
    if mode == "test":
        # One lavfi input carrying both pads, paced by -re, so picture and tone
        # run off the same clock.
        cmd += ["-re", "-f", "lavfi", "-i",
                f"testsrc2=size={w}x{h}:rate={fps}[out0];"
                "sine=frequency=1000:sample_rate=48000[out1]"]
        vmap, amap = "0:v:0", "0:a:0"
        vf = f"fps={fps},format=yuv420p"
    else:
        if mode == "kms":
            cmd += ["-f", "kmsgrab", "-framerate", str(fps),
                    "-thread_queue_size", "64"]
            device = display_device(cfg["kms_device"])
            if device:
                cmd += ["-device", device]
            cmd += ["-i", "-"]
            # The screen comes back as a GPU buffer; hwdownload maps it into
            # memory, and must be told the buffer's own pixel format or it
            # refuses (EINVAL). That format is whatever is on screen: mpv's
            # XRGB8888 normally, the console's RGB565 when mpv isn't drawing.
            # Scaling the full 1080p frame down is most of the cost.
            vf = (f"hwdownload,format={kms_format or 'bgr0'},"
                  f"fps={fps},{scale},format=yuv420p")
        elif mode == "rawpipe":
            # Frames from the tear-repair pump (see _repair_pump): raw,
            # already scaled, stamped with the wall clock as they arrive so
            # they line up with the ALSA sound, which is stamped the same way.
            cmd += ["-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}",
                    "-framerate", str(fps), "-use_wallclock_as_timestamps", "1",
                    "-thread_queue_size", "64", "-i", "pipe:0"]
            vf = f"fps={fps}"
        else:  # hdmi_capture
            cmd += ["-f", "v4l2", "-input_format", cfg["capture_format"] or "mjpeg",
                    "-video_size", cfg["capture_size"],
                    "-framerate", str(cfg["capture_fps"]),
                    "-thread_queue_size", "512", "-i", cfg["capture_device"]]
            vf = f"fps={fps},{scale},format=yuv420p"
        vmap = "0:v:0"
        if cfg["audio_offset_ms"]:
            cmd += ["-itsoffset", f"{cfg['audio_offset_ms'] / 1000:.3f}"]
        if cfg["audio_device"]:
            cmd += ["-f", "alsa", "-thread_queue_size", "1024",
                    "-ac", "2", "-ar", "48000", "-i", cfg["audio_device"]]
        else:
            # Paced, or a generated input races ahead of the live picture and
            # the muxer queues minutes of silence in memory.
            cmd += ["-re", "-f", "lavfi", "-i",
                    "anullsrc=channel_layout=stereo:sample_rate=48000"]
        amap = "1:a:0"

    gop = fps * seg
    vb = cfg["video_bitrate_k"]
    cores = len(cfg["cpu_cores"]) or 0
    if hardware:
        # bcm2835-codec via V4L2. It takes the GOP as its I-frame period and
        # honours forced keyframes, so segments still cut cleanly every
        # segment_seconds. No B-frames: it has none to give.
        venc = ["-c:v", "h264_v4l2m2m", "-b:v", f"{vb}k", "-g", str(gop), "-bf", "0",
                "-force_key_frames", f"expr:gte(t,n_forced*{seg})"]
    else:
        venc = ["-c:v", "libx264", "-preset", cfg["preset"], "-profile:v", "main",
                "-b:v", f"{vb}k", "-maxrate", f"{int(vb * 1.2)}k", "-bufsize", f"{vb * 2}k",
                # A keyframe at every segment boundary, and nowhere else, so
                # every segment can be joined on its own.
                "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
                "-threads", str(cores)]
    cmd += [
        "-map", vmap, "-map", amap,
        "-vf", vf,
        # Live sources: stretch or squeeze the sound to its timestamps so it
        # stays with the picture over a whole evening.
        "-af", "aresample=async=1000,aformat=sample_rates=48000:channel_layouts=stereo",
        *venc,
        "-c:a", "aac", "-b:a", f"{cfg['audio_bitrate_k']}k", "-ar", "48000", "-ac", "2",
    ]
    if not hardware:
        return [cmd + _hls_output(cfg)]
    # THE HARDWARE ENCODER WRITES ITS SPS/PPS ONCE. bcm2835-codec puts the
    # decoder set-up (SPS/PPS) in front of the first frame only, gives ffmpeg
    # no extradata, and offers no option to repeat it. Segmented straight to
    # HLS, every segment after the first is undecodable ("non-existing PPS 0
    # referenced", measured on the station Pi 2026-11-09) and no player can
    # join a live stream. Fix: send it as MPEG-TS down a pipe to a second
    # ffmpeg that only copies. Reading it back, ffmpeg lifts the SPS/PPS into
    # the stream's extradata, and its MPEG-TS writer then puts them in front
    # of every keyframe, so every segment stands on its own. No re-encode.
    segmenter = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
                 "-probesize", "1M", "-analyzeduration", "2M",
                 "-f", "mpegts", "-i", "pipe:0", "-map", "0", "-c", "copy",
                 *_hls_output(cfg)]
    return [cmd + ["-f", "mpegts", "pipe:1"], segmenter]


DRM_ROOT = Path("/sys/class/drm")


def display_device(asked: str = "") -> str:
    """The graphics device the television is on.

    The Pi has two, one for the display and one for 3D, and which is card0 and
    which is card1 can change at a reboot. A number written in the settings was
    right until the restart of 2026-12-22, and from then on the stream could
    not start: only the display has sockets, so go by that. The device asked for
    is kept as long as it is one with a screen."""
    screens: Dict[str, bool] = {}
    try:
        for status in sorted(DRM_ROOT.glob("card*-*/status")):
            card, _, socket_name = status.parent.name.partition("-")
            if socket_name.startswith("Writeback"):
                continue
            on = status.read_text().strip() == "connected"
            screens["/dev/dri/" + card] = screens.get("/dev/dri/" + card, False) or on
    except OSError as e:
        logger.warning("Could not look for the display: %s", e)
    if not screens or screens.get(asked):
        return asked
    found = next((d for d, on in screens.items() if on), None) or (
        asked if asked in screens else next(iter(screens)))
    if asked and found != asked:
        logger.info("The television is on %s, not %s as set: using it", found, asked)
    return found


def build_grab_command(cfg: Dict[str, Any], kms_format: Optional[str]) -> List[str]:
    """kms capture on its own, out as raw scaled frames for the repair pump."""
    w, h, fps = cfg["width"], cfg["height"], cfg["fps"]
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
           "-f", "kmsgrab", "-framerate", str(fps), "-thread_queue_size", "4"]
    device = display_device(cfg["kms_device"])
    if device:
        cmd += ["-device", device]
    cmd += ["-i", "-", "-an",
            "-vf", f"hwdownload,format={kms_format or 'bgr0'},fps={fps},"
                   f"scale={w}:{h}:flags=bilinear,format=yuv420p",
            "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]
    return cmd


def repair_wanted(cfg: Dict[str, Any]) -> bool:
    return cfg["capture"] == "kms" and cfg.get("repair_tears", True) is not False


def _read_exact(f, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def _repair_pump(src, dst, w: int, h: int, enc: "Encoder") -> None:
    """Pass frames from the grabber to the encoder, patching TORN ROWS.

    kmsgrab reads the buffer on screen while the GPU may be painting into it,
    so frames arrive with dark horizontal lines or bands across the picture
    (measured 2026-12-02: thin lines, often in the same place for 3-4 frames;
    the TV itself is clean). A row is torn when most of the picture across it
    has suddenly gone near-black against the last frame SENT. Torn rows are
    replaced by that frame's rows, the rest of the picture is untouched. A
    row that stays dark for more than _MAX_HOLD frames is real picture (a
    dark scene coming in) and is let through; a frame going dark almost
    everywhere is a fade or a cut to black and passes whole."""
    import numpy as np
    _MAX_HOLD = 5
    _MAX_BAND = h // 4
    ysz, csz = w * h, (w // 2) * (h // 2)
    fsz = ysz + 2 * csz
    segs = 32
    good = None            # last frame sent, as a writable array
    hold = np.zeros((h, segs), np.int16)
    repaired = 0
    last_log = time.monotonic()
    try:
        while True:
            cur = np.empty(fsz, np.uint8)
            mv, got = memoryview(cur), 0
            while got < fsz:
                n = src.readinto(mv[got:])
                if not n:
                    break
                got += n
            if got < fsz:
                break
            if good is not None:
                sw = w // segs
                Y = cur[:ysz].reshape(h, segs, sw)
                G = good[:ysz].reshape(h, segs, sw)
                # Stats on every 4th pixel across a segment: tears run the full
                # width of a segment, and this keeps the check to a few ms.
                Ys, Gs = Y[:, :, ::4], G[:, :, ::4]
                # A tear is UNPAINTED buffer: perfectly flat black, no texture
                # at all. Real picture, however dark, always varies a little,
                # and the black side bars are flat in every frame, so this
                # holds in dim scenes and leaves the pillarbox alone.
                flat = Ys.max(axis=2) <= 20
                lit = Gs.max(axis=2) > 20
                dark = flat & lit
                if lit.any() and dark.sum() < 0.8 * lit.sum():   # not a fade/cut to black
                    # 1) horizontal: runs of >= 3 dark 32-px segments (96 px)
                    r3 = dark[:, :-2] & dark[:, 1:-1] & dark[:, 2:]
                    mark = np.zeros_like(dark)
                    mark[:, :-2] |= r3
                    mark[:, 1:-1] |= r3
                    mark[:, 2:] |= r3
                    # 3) take in the ragged ends: a neighbouring segment the
                    #    band only partly covers has darkened, if not to black
                    dimmed = (Ys.min(axis=2) <= 18) & (Gs.min(axis=2) > 18)
                    side = np.zeros_like(mark)
                    side[:, 1:] |= mark[:, :-1]
                    side[:, :-1] |= mark[:, 1:]
                    mark = mark | (side & dimmed)
                    # 4) widen a row up and down (scaler smears the edges)
                    for k in (1, 2):
                        mark = mark | np.roll(mark, k, axis=0) | np.roll(mark, -k, axis=0)
                    hold = np.where(mark, hold + 1, 0).astype(np.int16)
                    fix = mark & (hold <= _MAX_HOLD)
                    if fix.any():
                        repaired += 1
                        Y[fix] = G[fix]
                        cfix = fix.reshape(h // 2, 2, segs).any(axis=1)
                        for off in (ysz, ysz + csz):
                            C = cur[off:off + csz].reshape(h // 2, segs, sw // 2)
                            GC = good[off:off + csz].reshape(h // 2, segs, sw // 2)
                            C[cfix] = GC[cfix]
                else:
                    hold[:] = 0
            good = cur
            dst.write(memoryview(cur))
            now = time.monotonic()
            if now - last_log >= 300:
                if repaired:
                    logger.info("Tear repair: patched %d frame(s) in the last %.0f min",
                                repaired, (now - last_log) / 60)
                enc.repaired_total += repaired
                repaired, last_log = 0, now
    except (BrokenPipeError, ValueError, OSError):
        pass
    finally:
        enc.repaired_total += repaired
        try:
            dst.close()
        except OSError:
            pass


def encode_signature(cfg: Dict[str, Any]) -> Tuple:
    return tuple(json.dumps(cfg[k]) for k in _ENCODE_KEYS)


_hw_ok: Dict[Tuple[int, int], bool] = {}


def hardware_encoder_works(width: int, height: int) -> bool:
    """One second of test pattern through h264_v4l2m2m. Asked once per output
    size per run: present on a Pi 4 (bcm2835-codec), absent on a Pi 5 and on
    most other boxes, and sometimes there but refusing a size."""
    key = (width, height)
    if key not in _hw_ok:
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
               "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=25",
               "-frames:v", "25", "-pix_fmt", "yuv420p",
               "-c:v", "h264_v4l2m2m", "-b:v", "1500k", "-f", "null", "-"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            ok = r.returncode == 0
            why = (r.stderr.strip().splitlines() or [""])[-1]
        except (OSError, subprocess.TimeoutExpired) as e:
            ok, why = False, str(e)
        _hw_ok[key] = ok
        if ok:
            logger.info("Hardware H.264 encoder works at %sx%s", width, height)
        else:
            logger.info("No hardware H.264 encoder at %sx%s (%s); using libx264",
                        width, height, why[:160])
    return _hw_ok[key]


_KMS_FORMAT_RE = re.compile(r"Format is (\w+), from DRM format")


def kms_screen_format(device: str) -> Optional[str]:
    """The pixel format of what is on screen right now, from kmsgrab's own
    debug line. Asked before every start, because it changes with what is
    showing, and a changed format ends the capture (so the engine restarts it
    and asks again)."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "debug", "-f", "kmsgrab"]
    device = display_device(device)
    if device:
        cmd += ["-device", device]
    cmd += ["-i", "-", "-frames:v", "0", "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("Could not ask kmsgrab for the screen format: %s", e)
        return None
    m = _KMS_FORMAT_RE.search(r.stderr)
    if m:
        logger.info("Screen is %s", m.group(1))
        return m.group(1)
    logger.warning("kmsgrab did not report a screen format: %s",
                   (r.stderr.strip().splitlines() or [""])[-1][:200])
    return None


def use_hardware(cfg: Dict[str, Any]) -> bool:
    if cfg["encoder"] == "software":
        return False
    if cfg["encoder"] == "hardware":
        return True
    return hardware_encoder_works(cfg["width"], cfg["height"])


# --------------------------------------------------------------------------
# The encoder
# --------------------------------------------------------------------------

class Encoder:
    """The ffmpeg (or, for the hardware encoder, the two piped ffmpegs),
    started, watched and stopped. Restarting is the caller's decision; this
    just reports what happened."""

    _PROGRESS_LINE = re.compile(r"^[a-z0-9_]+=")

    def __init__(self):
        self.procs: List[subprocess.Popen] = []
        self.started_at = 0.0
        self.signature: Optional[Tuple] = None
        self.hardware = False
        self.progress: Dict[str, str] = {}
        self.stderr_tail: deque = deque(maxlen=40)
        self._lock = threading.Lock()
        self.repaired_total = 0

    @property
    def started(self) -> bool:
        return bool(self.procs)

    @property
    def running(self) -> bool:
        return bool(self.procs) and all(p.poll() is None for p in self.procs)

    def exit_code(self) -> Optional[int]:
        codes = [p.returncode for p in self.procs if p.poll() is not None]
        return next((c for c in codes if c), codes[0] if codes else None)

    def start(self, cfg: Dict[str, Any], hardware: bool = False,
              kms_format: Optional[str] = None) -> None:
        repair = repair_wanted(cfg)
        if repair:
            grab = build_grab_command(cfg, kms_format)
            cmds = build_commands({**cfg, "capture": "rawpipe"}, hardware, kms_format)
        else:
            grab = None
            cmds = build_commands(cfg, hardware, kms_format)
        Path(cfg["out_dir"]).mkdir(parents=True, exist_ok=True)
        self.hardware = hardware
        logger.info("Starting encoder (%s, %s): %s", cfg["capture"],
                    "hardware" if hardware else "software",
                    "  |  ".join(" ".join(c) for c in cmds))
        self.progress = {}
        self.stderr_tail.clear()
        piped = len(cmds) > 1
        if grab:
            logger.info("Tear repair on: grabber -> repair pump -> encoder")
            grabber = subprocess.Popen(grab, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            first = subprocess.Popen(
                cmds[0], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE if piped else subprocess.DEVNULL,
                stderr=subprocess.PIPE)
            threading.Thread(target=_repair_pump,
                             args=(grabber.stdout, first.stdin, cfg["width"], cfg["height"], self),
                             daemon=True, name="tear-repair").start()
            threading.Thread(target=self._read_stderr, args=(grabber, False), daemon=True).start()
            # procs[0] is what stop() interrupts: stopping the GRABBER lets
            # the end of input run down the chain and close the last segment.
            self.procs = [grabber, first]
        else:
            first = subprocess.Popen(
                cmds[0], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if piped else subprocess.DEVNULL,
                stderr=subprocess.PIPE)
            self.procs = [first]
        if piped:
            try:
                second = subprocess.Popen(cmds[1], stdin=first.stdout,
                                          stdout=subprocess.DEVNULL,
                                          stderr=subprocess.PIPE)
            except OSError:
                first.kill()
                first.wait(5)
                self.procs = []
                raise
            first.stdout.close()  # the segmenter holds the read end now
            self.procs.append(second)
        self.started_at = time.time()
        self.signature = encode_signature(cfg)
        threading.Thread(target=self._read_stderr, args=(first, True), daemon=True).start()
        for p in self.procs[1:]:
            if p is first:
                continue
            threading.Thread(target=self._read_stderr, args=(p, False), daemon=True).start()

    def _read_stderr(self, proc: subprocess.Popen, has_progress: bool) -> None:
        """ffmpeg's warnings, and (from the encoder) its -progress blocks.

        ffmpeg's own fps= is the average since it started, which hides a
        stream that has only just fallen behind. fps_now is the rate over the
        last report (two seconds)."""
        block: Dict[str, str] = {}
        prev: Optional[Tuple[int, float]] = None
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            if has_progress and self._PROGRESS_LINE.match(line):
                key, _, val = line.partition("=")
                block[key] = val
                if key == "progress":
                    now = time.monotonic()
                    try:
                        frame = int(block.get("frame") or 0)
                    except ValueError:
                        frame = 0
                    if prev and now > prev[1]:
                        block["fps_now"] = f"{(frame - prev[0]) / (now - prev[1]):.1f}"
                    prev = (frame, now)
                    block["_at"] = str(now)
                    with self._lock:
                        self.progress = dict(block)
                    block = {}
                continue
            self.stderr_tail.append(line)
            logger.info("ffmpeg: %s", line)

    def snapshot(self) -> Dict[str, str]:
        with self._lock:
            return dict(self.progress)

    # ffmpeg's closing summary lines, which repeat the real error less usefully.
    _GENERIC = re.compile(r"^(\[in#\d+ @ [^]]*\] )?(Error opening input|Error opening "
                          r"input files?|Conversion failed|Exiting normally)")

    def last_error(self) -> str:
        lines = [l for l in self.stderr_tail if l.strip()]
        specific = [l for l in lines if not self._GENERIC.match(l)]
        pick = specific[-2:] if specific else lines[-2:]
        # "[video4linux2,v4l2 @ 0x55...] Cannot open..." -> "video4linux2,v4l2: Cannot open..."
        pick = [re.sub(r"^\[([^@\]]+?) @ 0x[0-9a-f]+\] ", r"\1: ", l) for l in pick]
        return " | ".join(pick)[:300]

    def stop(self, timeout: float = 6.0) -> None:
        if not self.procs:
            return
        # SIGINT to the encoder lets it finish cleanly; the segmenter, if any,
        # then sees the end of its input and closes the last segment and the
        # playlist itself.
        first = self.procs[0]
        if first.poll() is None:
            first.send_signal(signal.SIGINT)
        for p in self.procs:
            try:
                p.wait(timeout)
            except subprocess.TimeoutExpired:
                logger.warning("ffmpeg (pid %s) ignored the stop; killing it", p.pid)
                p.kill()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    pass
        self.procs = []
        self.signature = None


# --------------------------------------------------------------------------
# The supervisor
# --------------------------------------------------------------------------

class StreamEngine:
    _BACKOFF = (3, 6, 12, 24, 60)

    def __init__(self):
        self.cfg = read_config()
        self.cfg_mtime: Optional[float] = None
        self.encoder = Encoder()
        self.stop_event = threading.Event()
        self.state = "off"
        self.error = ""
        self.restarts = 0
        self._hw_failures = 0
        self.live_since = 0.0
        self._fail_count = 0
        self._next_attempt = 0.0
        self._last_status = 0.0
        self._last_state_written = ""
        self._last_janitor = 0.0
        self.viewers: Dict[str, float] = {}
        self._viewer_lock = threading.Lock()

    # -- config ---------------------------------------------------------------
    def _poll_config(self) -> None:
        try:
            mtime = CONFIG_PATH.stat().st_mtime
        except OSError:
            mtime = None
        if mtime == self.cfg_mtime:
            return
        old = self.cfg
        self.cfg = read_config()
        self.cfg_mtime = mtime
        if old["port"] != self.cfg["port"]:
            logger.warning("Port changed to %s; restart tvstream for it to apply",
                           self.cfg["port"])
        if old["enabled"] != self.cfg["enabled"]:
            logger.info("Stream switched %s", "ON" if self.cfg["enabled"] else "OFF")

    # -- files ----------------------------------------------------------------
    def _out(self) -> Path:
        return Path(self.cfg["out_dir"])

    def _clear_output(self) -> None:
        out = self._out()
        if not out.is_dir():
            return
        for p in out.iterdir():
            if p.suffix in (".ts", ".m3u8", ".tmp") or p.name.endswith(".m3u8.tmp"):
                try:
                    p.unlink()
                except OSError:
                    pass

    def _janitor(self) -> None:
        """ffmpeg's delete_segments only knows about segments in the list it
        is writing, so each encoder restart can strand a couple. On tmpfs they
        are memory, so sweep anything far older than the playlist can hold."""
        now = time.time()
        if now - self._last_janitor < 30:
            return
        self._last_janitor = now
        keep = (self.cfg["playlist_segments"] + 6) * self.cfg["segment_seconds"] + 30
        for p in self._out().glob("seg_*.ts"):
            try:
                if now - p.stat().st_mtime > keep:
                    p.unlink()
            except OSError:
                pass

    def _playlist_age(self) -> Optional[float]:
        try:
            return time.time() - (self._out() / "stream.m3u8").stat().st_mtime
        except OSError:
            return None

    # -- viewers --------------------------------------------------------------
    def saw_viewer(self, addr: str) -> None:
        with self._viewer_lock:
            self.viewers[addr] = time.time()

    def viewer_count(self) -> int:
        cutoff = time.time() - max(15, self.cfg["segment_seconds"] * 5)
        with self._viewer_lock:
            for k in [k for k, t in self.viewers.items() if t < cutoff]:
                del self.viewers[k]
            return len(self.viewers)

    # -- the loop -------------------------------------------------------------
    def _fail(self, why: str) -> None:
        self.error = why
        self.state = "retrying"
        delay = self._BACKOFF[min(self._fail_count, len(self._BACKOFF) - 1)]
        self._fail_count += 1
        self._next_attempt = time.time() + delay
        logger.warning("Encoder down (%s); retrying in %ss", why or "no reason given", delay)

    def tick(self) -> None:
        self._poll_config()
        cfg = self.cfg
        enc = self.encoder
        now = time.time()

        if not cfg["enabled"]:
            if enc.started:
                enc.stop()
                logger.info("Stream off")
            if self.state != "off":
                self._clear_output()
            self.state, self.error, self._fail_count = "off", "", 0
            self.live_since = 0.0
            return

        # On, but the encoder has died underneath us.
        if enc.started and not enc.running:
            code = enc.exit_code()
            why = enc.last_error() or f"ffmpeg exited with code {code}"
            enc.stop(timeout=3)  # the other half of a pipe, if it is still up
            if enc.hardware and cfg["encoder"] == "auto" and not self.live_since:
                self._hw_failures += 1
                if self._hw_failures >= 2:
                    logger.warning("Hardware encoder keeps failing (%s); using libx264", why)
                    _hw_ok[(cfg["width"], cfg["height"])] = False
            self.live_since = 0.0
            self._fail(why)
            return

        # On, settings changed: restart with the new command.
        if enc.running and enc.signature != encode_signature(cfg):
            logger.info("Stream settings changed; restarting the encoder")
            enc.stop()
            self._clear_output()
            self.live_since = 0.0

        if not enc.running:
            if now < self._next_attempt:
                return
            if self.state == "off":
                self._clear_output()  # a fresh start, not a continuation
            try:
                fmt = kms_screen_format(cfg["kms_device"]) if cfg["capture"] == "kms" else None
                enc.start(cfg, use_hardware(cfg), fmt)
            except FileNotFoundError:
                self._fail("ffmpeg is not installed (sudo apt install ffmpeg)")
                return
            except OSError as e:
                self._fail(f"could not start ffmpeg: {e}")
                return
            self.restarts += 1
            self.state = "starting"
            return

        age = self._playlist_age()
        # Fresh AND written by this encoder: after a restart the previous
        # one's playlist is still seconds old, and is not proof of anything.
        fresh = (age is not None and age < cfg["segment_seconds"] * 3 + 5
                 and now - age >= enc.started_at)
        grace = max(30, cfg["segment_seconds"] * 6)
        if fresh:
            if self.state != "live":
                logger.info("Stream live")
                self.live_since = now
            self.state, self.error = "live", ""
            self._hw_failures = 0
            if now - self.live_since > 60:
                self._fail_count = 0
        elif self.state == "live" or self.state == "stalled":
            # Was producing, has stopped. Say so at once; restart if it lasts.
            self.state = "stalled"
            self.error = f"no new video for {age:.0f}s" if age is not None else "no video"
            if age is None or age > cfg["stall_seconds"]:
                logger.warning("No new segment for %s; restarting the encoder",
                               "a while" if age is None else f"{age:.0f}s")
                enc.stop(timeout=3)
                self.live_since = 0.0
                self._fail(enc.last_error() or "the encoder stopped producing video")
        elif now - enc.started_at > grace and (age is None or age > cfg["stall_seconds"]):
            logger.warning("No new segment for %s; restarting the encoder",
                           "ever" if age is None else f"{age:.0f}s")
            enc.stop(timeout=3)
            self.live_since = 0.0
            self._fail(enc.last_error() or "the encoder stopped producing video")
        self._janitor()

    def status(self) -> Dict[str, Any]:
        cfg = self.cfg
        prog = self.encoder.snapshot() if self.encoder.running else {}
        try:
            if time.monotonic() - float(prog.get("_at") or 0) > 6:
                prog["fps_now"] = "0.0"  # ffmpeg has stopped reporting
        except ValueError:
            pass
        return {
            "updated": time.time(),
            "pid": os.getpid(),
            "enabled": cfg["enabled"],
            "state": self.state,
            "error": self.error,
            "capture": cfg["capture"],
            "resolution": f"{cfg['width']}x{cfg['height']}",
            "fps_target": cfg["fps"],
            "fps": prog.get("fps_now", ""),
            "speed": prog.get("speed", "").strip(),
            "drop_frames": prog.get("drop_frames", ""),
            "dup_frames": prog.get("dup_frames", ""),
            "live_since": self.live_since or None,
            "encoder_starts": self.restarts,
            "viewers": self.viewer_count(),
            "port": cfg["port"],
            "audio": "capture" if cfg["audio_device"] or cfg["capture"] == "test" else "silent",
            "encoder": "hardware" if self.encoder.hardware else "software",
        }

    def write_status(self) -> None:
        now = time.time()
        # Every 2s, and at once on a change of state so the switch feels live.
        if now - self._last_status < 2 and self.state == self._last_state_written:
            return
        self._last_status = now
        self._last_state_written = self.state
        out = self._out()
        try:
            out.mkdir(parents=True, exist_ok=True)
            tmp = out / "status.json.tmp"
            tmp.write_text(json.dumps(self.status()))
            os.replace(tmp, out / "status.json")
        except OSError:
            logger.exception("Could not write status")

    def run(self) -> None:
        logger.info("Stream engine up (stream is %s, capture %s)",
                    "ON" if self.cfg["enabled"] else "off", self.cfg["capture"])
        self.write_status()
        use_hardware(self.cfg)  # probe now, not in the middle of switching on
        while not self.stop_event.is_set():
            try:
                self.tick()
                self.write_status()
            except Exception:  # noqa: BLE001 — the loop must outlive any one fault
                logger.exception("Stream engine tick failed")
            self.stop_event.wait(0.5)
        self.encoder.stop()
        self.state = "off"
        self._last_status = 0
        self.write_status()
        logger.info("Stream engine stopped")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

_SERVABLE = re.compile(r"^(stream\.m3u8|seg_\d+\.ts|status\.json|selftest-[\w.-]+\.png)$")
_PRIVATE_ONLY = re.compile(r"^(status\.json|selftest-[\w.-]+\.png)$")

_WATCH_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name}</title>
<style>
 html,body{{margin:0;height:100%;background:#000;color:#bbb;font:14px system-ui,sans-serif}}
 video{{width:100%;height:100%;object-fit:contain;background:#000}}
 #msg{{position:fixed;left:0;right:0;top:45%;text-align:center}}
</style></head><body>
<video id="v" controls autoplay playsinline muted></video>
<div id="msg"></div>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1"></script>
<script>
 const v = document.getElementById('v'), msg = document.getElementById('msg');
 const src = 'stream.m3u8';
 function say(t) {{ msg.textContent = t; }}
 let hls = null;
 // A fatal error leaves an hls.js instance unusable, so each retry starts a
 // fresh one rather than asking the broken one to try again.
 function start() {{
   if (hls) hls.destroy();
   hls = new Hls({{ liveSyncDurationCount: 3 }});
   hls.on(Hls.Events.MANIFEST_PARSED, () => {{ say(''); v.play().catch(() => {{}}); }});
   hls.on(Hls.Events.ERROR, (e, d) => {{
     if (!d.fatal) return;
     console.warn('stream error', d.type, d.details);
     say('The stream is off or restarting. Trying again…');
     setTimeout(start, 5000);
   }});
   hls.loadSource(src); hls.attachMedia(v);
 }}
 if (window.Hls && Hls.isSupported()) {{
   start();
 }} else if (v.canPlayType('application/vnd.apple.mpegurl')) {{
   v.src = src;
 }} else {{
   say('This browser cannot play the stream. Open stream.m3u8 in VLC.');
 }}
 v.addEventListener('click', () => {{ v.muted = false; }});
</script></body></html>
"""

_CONTENT_TYPES = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/mp2t",
    ".json": "application/json",
    ".png": "image/png",
}


def is_trusted(addr: str) -> bool:
    """The home network, this box, and the Tailscale range. Everyone else is
    the internet and needs the access key."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip in _TAILSCALE_NET


def make_handler(engine: StreamEngine):
    class Handler(BaseHTTPRequestHandler):
        server_version = "tvstream"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quiet: a player asks every 2s
            pass

        def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8",
                  cache: str = "no-cache", head: bool = False) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            if not head:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _route(self, head: bool) -> None:
            cfg = engine.cfg
            client = self.client_address[0]
            path = urlsplit(self.path).path
            prefix = ""
            keyed = False
            m = re.match(r"^/k/([A-Za-z0-9_-]+)(/.*)?$", path)
            if m:
                keyed = bool(cfg["access_key"]) and m.group(1) == cfg["access_key"]
                if not keyed:
                    return self._send(403, b"Wrong key.\n", head=head)
                prefix = f"/k/{m.group(1)}"
                path = m.group(2) or "/"
            trusted = is_trusted(client)
            if not (trusted or keyed):
                return self._send(403, b"Not on the home network. Use the access key URL.\n",
                                  head=head)

            if m and m.group(2) is None:
                # /k/<key> -> /k/<key>/ so the page's relative URLs resolve
                self.send_response(301)
                self.send_header("Location", prefix + "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if path in ("/", "/index.html"):
                page = _WATCH_PAGE.format(name=_html(station_name(cfg)))
                return self._send(200, page.encode(), "text/html; charset=utf-8", head=head)

            if path == "/channel.m3u":
                host = self.headers.get("Host") or f"localhost:{cfg['port']}"
                name = station_name(cfg).replace(",", " ")
                body = (f'#EXTM3U\n#EXTINF:-1 tvg-id="retrotv" tvg-name="{name}",{name}\n'
                        f"http://{host}{prefix}/stream.m3u8\n").encode()
                return self._send(200, body, "audio/x-mpegurl; charset=utf-8", head=head)

            name = path.lstrip("/")
            if not _SERVABLE.match(name):
                return self._send(404, b"Not found.\n", head=head)
            if _PRIVATE_ONLY.match(name) and not trusted:
                return self._send(403, b"Home network only.\n", head=head)
            # While an encoder restart is under way the last playlist is still
            # served, so a player rides through it instead of giving up.
            if name == "stream.m3u8" and not cfg["enabled"]:
                return self._send(503, b"The stream is off.\n", head=head)
            f = Path(cfg["out_dir"]) / name
            try:
                body = f.read_bytes()
            except FileNotFoundError:
                if name == "stream.m3u8":
                    return self._send(503, b"The stream is starting.\n", head=head)
                return self._send(404, b"Not found.\n", head=head)
            except OSError:
                return self._send(500, b"Read error.\n", head=head)
            if name.endswith(".ts"):
                engine.saw_viewer(client)
            cache = "max-age=60" if name.endswith(".ts") else "no-cache"
            return self._send(200, body, _CONTENT_TYPES.get(f.suffix, "application/octet-stream"),
                              cache=cache, head=head)

        def do_GET(self):
            self._route(head=False)

        def do_HEAD(self):
            self._route(head=True)

    return Handler


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A player closing its connection mid-segment is routine, not a fault.
        import sys
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        logger.exception("HTTP request from %s failed", client_address[0])


def _html(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def _limit_cpu(cfg: Dict[str, Any]) -> None:
    """Applied once at start-up and inherited by every ffmpeg this starts.
    Changing cpu_cores or nice needs a service restart."""
    try:
        cur = os.nice(0)
        if cfg["nice"] > cur:
            os.nice(cfg["nice"] - cur)
    except OSError:
        pass
    cores = {c for c in cfg["cpu_cores"] if c < (os.cpu_count() or 1)}
    if cores and hasattr(os, "sched_setaffinity"):
        try:
            os.sched_setaffinity(0, cores)
            logger.info("Pinned to cores %s at nice %s", sorted(cores), os.nice(0))
        except OSError as e:
            logger.warning("Could not pin to cores %s: %s", sorted(cores), e)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--print-command", action="store_true",
                    help="print the ffmpeg command for the current config and exit")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.chdir(BASE)
    seed_config()

    if args.print_command:
        cfg = read_config()
        fmt = kms_screen_format(cfg["kms_device"]) if cfg["capture"] == "kms" else None
        print(" | \\\n".join(" ".join(f"'{a}'" if (" " in a or ";" in a) else a for a in c)
                              for c in build_commands(cfg, use_hardware(cfg), fmt)))
        return

    if not shutil.which("ffmpeg"):
        logger.error("ffmpeg not found on PATH")

    engine = StreamEngine()
    _limit_cpu(engine.cfg)

    def _stop(signum, frame):
        engine.stop_event.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    port = engine.cfg["port"]
    httpd = _QuietServer(("0.0.0.0", port), make_handler(engine))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    logger.info("Serving on port %s", port)
    try:
        engine.run()
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    main()
