"""Normalize arbitrary media into uniform HLS segments for stitched playout.

Every programme, film, ident, advert and bumper is run through here once and
cached. The output is a directory of constant-parameter MPEG-TS segments plus a
small JSON manifest listing each segment's exact duration. Because every asset
shares identical codec/resolution/framerate/GOP settings, the director can
concatenate segments from different assets back-to-back and players treat the
result as one continuous stream (with a DISCONTINUITY marker at each join).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass, asdict, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import station_identity
from playout.fades import fade_out_window

logger = logging.getLogger(__name__)

# The ffmpeg subprocess currently in flight inside each thread's
# normalize_asset() call, keyed by thread ident — lets a caller like
# PlayoutController.stop() actually cancel a normalize that's already
# running in its background build thread. Without this, stopping/
# restarting the controller only stops it from STARTING further assets;
# whatever ffmpeg call was already blocking that thread (subprocess.run has
# no external cancel handle) ran to completion regardless — confirmed live:
# stopping the network stream mid-normalize left an orphaned ffmpeg process
# burning ~150% CPU on the live box for several more minutes, invisible to
# the "stopped" status the API had already reported.
_active_procs_lock = threading.Lock()
_active_procs: Dict[int, subprocess.Popen] = {}

# How far to lower an ENCODE's OS priority. Probes (ffprobe) are excluded —
# they are milliseconds and something is usually waiting on the answer.
#
# This module is the heaviest user of ffmpeg on the box (normalize, concat,
# re-encode) and much of it runs WHILE THE STATION IS ON AIR, pre-rendering
# what a later junction will need: `Normalizing The Stepford Wives` appears in
# the log mid-programme. At equal priority a background render competes with
# mpv, which has to decode a picture in real time, and with the run loop, which
# has to get the next thing up on time.
#
# Niceness rather than a thread cap or a quota, for the reason the rest of this
# station already settled on twice (continuity_tts._SYNTHESIS_NICE,
# break_detection): a render nobody is waiting on should yield INSTANTLY to
# anything that is, and it costs nothing when the box is idle — which is when
# most of this work happens. A cap would slow it down even on an idle box, and
# a quota could starve the urgent case.
#
# 10 rather than break_detection's 19: a break scan is pure background and can
# take all night, whereas some of these renders ARE wanted soon. This still puts
# them behind the picture whenever the two want the same core.
_ENCODE_NICE = 10


def _gentle_encode():
    """preexec_fn for an ffmpeg encode: drop priority in the child before exec.

    Non-root can only ever RAISE niceness, which is exactly what is wanted here.
    Best-effort — a render that could not be niced is a slow junction at worst,
    never a failure. Same shape as break_detection._lower_priority."""
    try:
        os.nice(_ENCODE_NICE)
    except Exception:  # noqa: BLE001
        pass


# preexec_fn is POSIX-only; on anything else the encodes simply run as before.
_NICE_KW = {"preexec_fn": _gentle_encode} if os.name == "posix" else {}


def renice_active(nice: int = 19) -> int:
    """Push every ffmpeg this module currently has in flight further down the
    scheduler, and return how many were moved.

    The baseline above is set once at spawn; this is for the moment playout
    decides it needs the box NOW — the same idea as break_detection's
    `yield_when`, but reaching the processes through the registry that already
    exists for cancellation rather than needing a callback threaded through
    every caller."""
    moved = 0
    with _active_procs_lock:
        procs = list(_active_procs.values())
    for p in procs:
        if p.poll() is not None:
            continue
        try:
            os.setpriority(os.PRIO_PROCESS, p.pid, nice)
            moved += 1
        except Exception:  # noqa: BLE001
            pass
    if moved:
        logger.info("Asset renders yielding CPU to playout (reniced to %d): %d in flight",
                    nice, moved)
    return moved


def kill_active_process(thread_ident: int) -> bool:
    """Terminate the ffmpeg subprocess (if any) that `thread_ident` is
    currently blocked on inside normalize_asset(). Returns True if a process
    was found and signalled."""
    with _active_procs_lock:
        proc = _active_procs.get(thread_ident)
    if not proc:
        return False
    try:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    except Exception:  # noqa: BLE001
        pass
    return True

# --- Uniform broadcast target -------------------------------------------------
# 720p25: 25fps is the PAL framerate the kit of this era ran at, and 720p keeps
# transcodes tractable on a Raspberry Pi. Every asset is forced to these exact
# parameters so segments are interchangeable.
WIDTH = 1280
HEIGHT = 720
FPS = 25
SEGMENT_SECONDS = 2                 # GOP-aligned segment length
GOP = FPS * SEGMENT_SECONDS         # keyframe every segment boundary
VIDEO_BITRATE = "3500k"
AUDIO_BITRATE = "128k"
AUDIO_RATE = 48000

# Colour signalling for EVERY encode in the chain. Append these to any ffmpeg
# command that produces a playable asset.
#
# `-color_range tv` on its own is SILENTLY DROPPED by libx264: x264 only emits
# the VUI video_signal_type block (which is where the range flag lives) when a
# colour description is present too, so a command carrying only the range flag
# still produces a stream tagged "color_range=unknown" — verified on the
# ffmpeg 7.1.5 build this Pi runs. Untagged, a decoder has to GUESS whether
# black sits at level 16 or level 0, and a guess that lands wrong anywhere in
# the chain is why fades never quite reached true black on screen.
#
# bt709 because the output is HD. These flags TAG only — they do not resample:
# measured identical YUV out of both the lavfi (already-YUV) and PNG/RGB source
# paths with and without them, so adding them to an existing encode cannot
# shift a picture, only describe it.
COLOR_ARGS = [
    "-color_range", "tv",
    "-colorspace", "bt709",
    "-color_primaries", "bt709",
    "-color_trc", "bt709",
]

# Segment container. "fmp4" (CMAF, .m4s + a per-asset init.mp4) carries the
# AAC encoder-delay/edit-list metadata that plain MPEG-TS/ADTS cannot, which
# lets a browser player do sample-accurate gapless decode ACROSS the
# discontinuity seams between independently-encoded assets — the class of
# audio glitch ("slows down / malforms at the cut") that MPEG-TS made
# unavoidable.
#
# BUT fmp4 puts the codec config in a per-asset init segment, so the playlist
# emits a fresh #EXT-X-MAP at EVERY asset boundary. Browser hls.js re-inits
# across that cleanly; VLC's HLS engine on Firestick/TV does NOT — it tears
# down and drops back to the stream list on every programme/advert change.
# MPEG-TS repeats SPS/PPS inline in each .ts (see the h264_mp4toannexb copy
# path below), so a hardware player never needs to re-init at a seam. The TV
# path (VLC) is the one that must not break, so we default to mpegts and accept
# the subtler in-browser audio seam. Flip to "fmp4" only for a browser-only
# setup that needs the gapless audio. See memory: audio-junction + this fix.
SEGMENT_FORMAT = "mpegts"
_FMP4 = SEGMENT_FORMAT == "fmp4"
SEG_EXT = "m4s" if _FMP4 else "ts"
INIT_SEGMENT_NAME = "init.mp4"      # fmp4 only; the moov/codec-config segment

DEFAULT_FONT = "fonts/Courier-Bold.ttf"


def _hls_output_args() -> list:
    """ffmpeg HLS muxer flags for the configured segment container. fMP4 emits
    a per-asset init.mp4 + .m4s fragments; MPEG-TS emits self-contained .ts."""
    common = ["-f", "hls", "-hls_time", str(SEGMENT_SECONDS), "-hls_list_size", "0",
              "-hls_playlist_type", "vod", "-hls_flags", "independent_segments",
              "-hls_segment_filename", f"seg_%05d.{SEG_EXT}"]
    if _FMP4:
        return common + ["-hls_segment_type", "fmp4",
                         "-hls_fmp4_init_filename", INIT_SEGMENT_NAME,
                         "segments.m3u8"]
    return common + ["-hls_segment_type", "mpegts",
                     "-mpegts_flags", "+initial_discontinuity", "segments.m3u8"]


@dataclass
class AssetManifest:
    """Describes one normalized asset on disk."""

    kind: str                       # programme | film | ident | advert | bumper
    title: str
    directory: str                  # dir holding the segment files + manifest
    segments: List[Tuple[str, float]]   # (filename, duration_seconds)
    total_duration: float
    # fmp4 only: the init segment (moov/codec config) every .m4s in this asset
    # needs to decode. None for legacy MPEG-TS assets (each .ts is self-contained).
    init_segment: Optional[str] = None

    @property
    def segment_paths(self) -> List[Path]:
        base = Path(self.directory)
        return [base / name for name, _ in self.segments]

    @property
    def init_segment_path(self) -> Optional[Path]:
        return (Path(self.directory) / self.init_segment) if self.init_segment else None

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def load(cls, directory: Path) -> Optional["AssetManifest"]:
        f = directory / "manifest.json"
        if not f.exists():
            return None
        try:
            data = json.loads(f.read_text())
            data["segments"] = [tuple(s) for s in data["segments"]]
            return cls(**data)
        except Exception as e:  # noqa: BLE001
            logger.warning("Bad manifest in %s: %s", directory, e)
            return None


def _escape_drawtext(text: str) -> str:
    """Escape a string for ffmpeg drawtext."""
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )


_GRAPHICS_CONFIG_PATH = Path("config/graphics_config.json")


def _graphics_config_path() -> Path:
    """The ON-AIR channel's graphics_config.json, not the default channel's.

    graphics_config.json is a SPLITTABLE file — every channel may carry its own
    copy (DOG image, CRT look, fades, loudness) and falls back to the shared one
    when it doesn't. Reading the bare `config/graphics_config.json` here meant
    every asset built for every channel got the DEFAULT channel's graphics:
    Channel B's film slides came out with the Channel A dog burned into them, and
    Channel A's `dog_burn_all` forced that burn onto Channel B content its own config says to
    leave alone (reported on air 2026-11-11, on the Nuremberg slides).

    The DOG/CRT/fade config is part of the asset cache key, so correcting the
    path re-keys exactly the assets that were built wrong and leaves the default
    channel's cache untouched."""
    try:
        import channels
        return Path(channels.config_path("graphics_config.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _GRAPHICS_CONFIG_PATH

# DOG (Digital On-screen Graphic) defaults; overridden by config/graphics_config.json.
_DOG_DEFAULTS = {
    "dog_enabled": True,
    "dog_image": "",            # path to a PNG (with alpha); empty -> text bug
    "dog_position": "top-left",  # top-left | top-right | bottom-left | bottom-right
    "dog_scale": 0.12,           # logo width as a fraction of frame width
    "dog_opacity": 0.85,
    "dog_margin": 0.03,          # margin from the edge as a fraction of frame width
    "dog_burn_all": False,       # also burn onto copy-able H.264 (forces re-encode)
    # Animated fade-in/out on the logo itself, rather than a hard appear/
    # disappear. Off by default — opt-in, see _animated_dog_filter_complex's
    # docstring for why an earlier attempt at this was reverted (25s-to-24min
    # blowup) and what's different about this implementation.
    "dog_fade_enabled": False,
    "dog_fade_seconds": 0.4,
}

# Real CRT look: scanlines (a pre-rendered semi-transparent overlay, not a
# per-pixel geq expression — geq took 30+ minutes to encode an 8-second clip
# in testing), a vignette, and a small contrast/saturation lift. Same
# "opt-in forces a re-encode" tradeoff as
# dog_burn_all, since it has to be baked into the pixels.
_CRT_DEFAULTS = {
    "crt_effects_enabled": False,
    "crt_scanline_strength": 0.15,  # 0-1, how much darker the dimmed scanline rows are
}

# Ident/bumper fade to/from black — real 1980s-era junctions rarely cut hard into
# an ident, they fade. Off by default: real H.264 idents/bumpers currently take
# the fast COPY path (no re-encode at all); baking in a fade needs a re-encode,
# same opt-in-forces-a-re-encode tradeoff as crt_effects_enabled/dog_burn_all.
_FADE_DEFAULTS = {
    "ident_fade_enabled": False,
    "ident_fade_seconds": 0.4,
}

# Loudness normalization (ffmpeg's single-pass `loudnorm`, EBU R128) — so an
# advert ripped hot doesn't blast out of a quiet 1980s film print, and idents/
# bumpers/programmes all sit at the same perceived level at every junction.
# On by default: unlike CRT/DOG/fade, this changes AUDIO only, so it never
# forces a video re-encode — it just borrows the video's existing copy/re-encode
# decision and only ever adds cost to the (much cheaper) audio leg. Single-pass
# rather than the more accurate two-pass mode: two-pass needs the whole file
# decoded once just to MEASURE loudness before encoding it a second time, which
# doubles the one-time cost of normalizing a full-length film for a few LU of
# extra accuracy — not worth it for a station where "consistent" beats "exact".
# Default OFF: this render-time loudnorm was for the old HLS stream (removed
# 2026-07-10). The LIVE HDMI output now levels everything on air in real time
# via mpv's dynaudnorm (hdmi_config "loudnorm_enabled" → direct_playout --af),
# which re-levels these generated clips anyway, so baking a second normalize
# into them at render is redundant. Left here (gate-able) only so an operator
# who ever revives a file-delivery path can turn it back on.
_LOUDNORM_DEFAULTS = {
    "loudness_normalize_enabled": False,
    "loudness_target_lufs": -16.0,     # EBU R128 "streaming" target (broadcast proper is -23; -16 = streaming loudness)
    "loudness_true_peak_db": -1.5,
    "loudness_range_lu": 11.0,
}

# Voice-over-over-footage (idents/promos) always fades to black once the line
# finishes and the freeze-frame (if any) has held — see normalize_asset's
# voiceover_audio handling. Not user-configurable like _FADE_DEFAULTS above:
# fading out is an intrinsic part of "we spoke over this and now we're
# cutting away", not an optional look.
_VO_FADE_SECONDS = 0.4
# A brief silent hold after the voice-over ends, before the fade-out begins,
# so the cut doesn't feel like it's chasing the last word off screen.
_VO_TAIL_PAD_SECONDS = 0.3
# Kinds whose raw source is generated already sized to (and faded for) the
# voice-over's own length — e.g. title_card computes hold_seconds from the
# voice's probed duration before ever calling normalize_asset. Re-fading
# these here would just fade an already-black tail a second time.
_SELF_FADED_KINDS = ("title_card",)


_DOG_IMAGE_CACHE_DIR = Path("graphics/.cache")


def _ensure_ffmpeg_readable_image(src: str) -> str:
    """Some image formats this ffmpeg build's own decoders can't read AT ALL
    — confirmed live 2026-07-25: an animated WebP DOG logo made ffmpeg's
    webp demuxer fail outright ("skipping unsupported chunk: ANIM/ANMF" ->
    "image data not found"), even just asking for a single frame — which
    made EVERY fresh (uncached) normalize_asset() call that needed the DOG
    baked in fail completely, silently dropping the whole asset (e.g.
    closedown's ident+VO vanishing — "jumping the ident" — not just losing
    the logo). direct_playout.py's own LIVE DOG overlay (_dog_ass, mpv-side)
    already reads this exact file fine via PIL, so: use PIL here too,
    re-saving frame 0 as a flat PNG once (a static DOG only ever needs one
    frame anyway — see _build_vf's docstring) and cache it by (path, mtime,
    size), so ffmpeg is always handed something it's guaranteed to decode.
    Falls back to the original path untouched if PIL can't open it either —
    same behaviour as before this existed, not a new failure mode."""
    p = Path(src)
    if not src or not p.exists():
        return src
    try:
        st = p.stat()
        key = hashlib.md5(f"{p.resolve()}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()
    except OSError:
        return src
    out = _DOG_IMAGE_CACHE_DIR / f"{key}.png"
    if out.exists():
        return str(out)
    try:
        from PIL import Image
        _DOG_IMAGE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        im = Image.open(p)
        im.seek(0)   # first frame only — a hard-cut/static overlay, never animation
        im.convert("RGBA").save(out)
        logger.info("Flattened DOG image to a static PNG for ffmpeg (%s): %s", p.suffix, out)
        return str(out)
    except Exception:  # noqa: BLE001
        logger.exception("Could not flatten DOG image %s to PNG — using it as-is (may fail in ffmpeg)", p)
        return src


def load_dog_config() -> dict:
    """Read DOG settings from graphics_config.json (falling back to defaults).
    `dog_image` is resolved to an ffmpeg-safe static PNG here — the single
    place every caller gets it from — see _ensure_ffmpeg_readable_image."""
    cfg = dict(_DOG_DEFAULTS)
    try:
        data = json.loads(_graphics_config_path().read_text())
        for k in _DOG_DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    if cfg.get("dog_image"):
        cfg["dog_image"] = _ensure_ffmpeg_readable_image(cfg["dog_image"])
    return cfg


def load_crt_config() -> dict:
    """The scanlines that used to be burnt into short items. Always off now: the
    player puts the look on the whole channel as it plays (picture_look.py), and
    both together would draw the lines twice. The strength is still read because
    it is part of every cached clip's name, and changing that would throw the
    whole cache away."""
    cfg = dict(_CRT_DEFAULTS)
    try:
        cfg["crt_scanline_strength"] = json.loads(_graphics_config_path().read_text()).get(
            "crt_scanline_strength", cfg["crt_scanline_strength"])
    except Exception:  # noqa: BLE001
        pass
    return cfg


def load_fade_config() -> dict:
    """Read ident/bumper fade settings from graphics_config.json."""
    cfg = dict(_FADE_DEFAULTS)
    try:
        data = json.loads(_graphics_config_path().read_text())
        for k in _FADE_DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return cfg


def load_loudnorm_config() -> dict:
    """Read loudness-normalization settings from graphics_config.json."""
    cfg = dict(_LOUDNORM_DEFAULTS)
    try:
        data = json.loads(_graphics_config_path().read_text())
        for k in _LOUDNORM_DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return cfg


# Dynamic-duck shaping. Chosen against a real ident and a real spoken line
# rather than from taste: this pair leaves the music audible either side of the
# voice while keeping the speech within 1.3dB of what the old static -18dB
# duck gave it. threshold is deliberately low — a TTS line's quiet moments
# should still hold the bed down rather than letting it surge between words —
# and the release is long for the same reason.
_DUCK_THRESHOLD = 0.03
_DUCK_RATIO = 8
_DUCK_ATTACK_MS = 20
_DUCK_RELEASE_MS = 400


def _loudnorm_filter(loudnorm_cfg: dict) -> str:
    i = loudnorm_cfg.get("loudness_target_lufs", -16.0)
    tp = loudnorm_cfg.get("loudness_true_peak_db", -1.5)
    lra = loudnorm_cfg.get("loudness_range_lu", 11.0)
    return f"loudnorm=I={i}:TP={tp}:LRA={lra}"


def _dog_xy(position: str, margin_px: int) -> str:
    """overlay x:y expression for a given corner (W/H = main, w/h = overlay)."""
    m = margin_px
    return {
        "top-left": f"{m}:{m}",
        "top-right": f"W-w-{m}:{m}",
        "bottom-left": f"{m}:H-h-{m}",
        "bottom-right": f"W-w-{m}:H-h-{m}",
    }.get(position, f"{m}:{m}")


def _escape_path(p: str) -> str:
    """Escape a path for use inside an ffmpeg filtergraph (movie=...)."""
    return p.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


_CRT_TEXTURE_DIR = Path("graphics/crt_scanlines")


def _ensure_crt_scanline_texture(strength: float) -> Path:
    """A pre-rendered semi-transparent scanline texture, composited with a
    cheap `overlay` instead of a per-pixel `geq` expression filter — geq took
    over 30 minutes to encode an 8-SECOND clip in testing (its expression
    evaluator isn't vectorized), which would make a real programme-length
    file completely impractical on a Pi. Cached per strength value."""
    from PIL import Image, ImageDraw
    _CRT_TEXTURE_DIR.mkdir(parents=True, exist_ok=True)
    path = _CRT_TEXTURE_DIR / f"scanlines_{strength:.2f}.png"
    if not path.exists():
        img = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        alpha = int(255 * strength)
        for y in range(0, HEIGHT, 2):
            draw.line([(0, y), (WIDTH, y)], fill=(0, 0, 0, alpha))
        img.save(path)
    return path


def _apply_crt(base_vf: str, crt_cfg: Optional[dict]) -> str:
    """Wrap an existing (unlabeled-output) filter chain with the CRT look:
    a static scanline overlay + vignette + a small contrast/saturation lift.
    Works whether or not `base_vf` already contains a DOG overlay sub-graph,
    since ffmpeg lets a chain's implicit output be labelled and continued."""
    if not crt_cfg or not crt_cfg.get("crt_effects_enabled", False):
        return base_vf
    strength = max(0.0, min(0.9, float(crt_cfg.get("crt_scanline_strength", 0.15))))
    texture = _escape_path(str(_ensure_crt_scanline_texture(strength).resolve()))
    return (
        f"{base_vf}[precrt];"
        f"movie={texture},format=rgba[crtlines];"
        f"[precrt][crtlines]overlay=0:0,"
        f"vignette=PI/6,eq=contrast=1.05:saturation=1.08:gamma=0.97"
    )


def _fade_filters(kind: str, fade_cfg: dict, duration: Optional[float]) -> Optional[str]:
    """Fade to/from black for idents/bumpers — real 1980s-era junctions rarely
    cut hard into an ident. Needs the asset's real duration to time the
    fade-out; skipped if that isn't known."""
    if not fade_cfg or not fade_cfg.get("ident_fade_enabled", True):
        return None
    if kind not in ("ident", "bumper"):
        return None
    if not duration or duration <= 0:
        return None
    fd = min(float(fade_cfg.get("ident_fade_seconds", 0.4)), duration / 2)
    if fd <= 0:
        return None
    # Finish the fade a frame before the clip ends, not exactly on it — see
    # playout/fades.py.
    fade_out_start, fade_out_dur = fade_out_window(duration, fd)
    return (f"fade=t=in:st=0:d={fd:.2f}:color=black,"
            f"fade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.3f}:color=black")


def _build_vf(kind: str, title: str, channel_short: str, font: str, dog_cfg: dict,
              crt_cfg: Optional[dict] = None, fade_cfg: Optional[dict] = None,
              duration: Optional[float] = None) -> str:
    """Build the video filter chain: scale -> pillarbox -> DOG overlay ->
    CRT look -> ident/bumper fade.

    No title text is burned over the picture — idents/bumpers play their own
    real footage unmodified; testcard/continuity bake their own captions into
    the raw source before it ever reaches here.
    """
    chain = [
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease",
        f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black",
        f"fps={FPS}",
    ]
    fontfile = f"fontfile={font}" if Path(font).exists() else "font=mono"
    fade = _fade_filters(kind, fade_cfg, duration)

    def _finish(base_vf: str) -> str:
        out = _apply_crt(base_vf, crt_cfg)
        return f"{out},{fade}" if fade else out

    if not dog_cfg.get("dog_enabled", True):
        return _finish(",".join(chain))

    pos = dog_cfg.get("dog_position", "top-left")
    margin = int(WIDTH * float(dog_cfg.get("dog_margin", 0.03)))
    opacity = float(dog_cfg.get("dog_opacity", 0.85))
    dog_image = dog_cfg.get("dog_image", "")

    if dog_image and Path(dog_image).exists():
        # Image DOG: scale to a fraction of frame width, apply opacity, overlay
        # in the chosen corner. A single PNG frame is held across the clip —
        # a hard appear/disappear, not a fade. An earlier attempt at an
        # animated fade-in/out via `movie=...:loop=0,setpts=...` (feeding the
        # `fade` filter a continuously-ticking timeline off the SAME movie
        # source used here) made ffmpeg's overlay synchronization
        # pathologically slow: a real 2.76-SECOND bumper took over 24 minutes
        # to encode. This static path is unaffected by that — it's still the
        # right choice whenever dog_fade_enabled is off. See
        # _animated_dog_filter_complex for the (different, fast) approach
        # used when the fade IS wanted.
        dw = int(WIDTH * float(dog_cfg.get("dog_scale", 0.12)))
        img = _escape_path(str(Path(dog_image).resolve()))
        base = ",".join(chain)
        out = (
            f"{base}[bg];"
            f"movie={img},scale={dw}:-1,format=rgba,"
            f"colorchannelmixer=aa={opacity}[dog];"
            f"[bg][dog]overlay={_dog_xy(pos, margin)}"
        )
        return _finish(out)

    # Text DOG fallback (channel short code) in the chosen corner.
    fontsize = int(HEIGHT * 0.045)
    xy = {
        "top-left": f"x={margin}:y={margin}",
        "top-right": f"x=W-tw-{margin}:y={margin}",
        "bottom-left": f"x={margin}:y=H-th-{margin}",
        "bottom-right": f"x=W-tw-{margin}:y=H-th-{margin}",
    }.get(pos, f"x={margin}:y={margin}")
    chain.append(
        f"drawtext={fontfile}:text='{_escape_drawtext(channel_short)}':"
        f"fontcolor=white@{opacity}:fontsize={fontsize}:{xy}:"
        f"box=1:boxcolor=black@0.35:boxborderw=8"
    )
    return _finish(",".join(chain))


def _animated_dog_filter_complex(base_vf_no_dog: str, dog_cfg: dict, duration: float,
                                 src_input_idx: int, logo_input_idx: int) -> str:
    """The video half of the filter_complex used when the DOG fades in/out
    (dog_fade_enabled) instead of hard-cutting on/off — see normalize_asset.

    The earlier attempt at this (see _build_vf's comment) fed the logo PNG
    into the SAME filtergraph as an inline `movie=...:loop=0,setpts=...`
    source, giving `fade` a continuously-ticking timeline to animate
    against — measured at over 24 minutes to encode a 2.76-second clip.
    The difference here: the logo is a genuine second ffmpeg INPUT
    (`-loop 1 -t <duration> -i logo.png`, added by normalize_asset), the
    same well-optimized "hold a still image as N real video frames" path
    image2's demuxer already uses elsewhere in this file (e.g. blackout
    clips, title cards) — not a filtergraph construct pretending to be one.
    `fade` then operates on a normal per-frame timeline like it would on any
    real video input, which is fast; benchmarked at ~1.2s for that same
    2.76-second clip end to end, verified frame-by-frame to ramp smoothly.

    `base_vf_no_dog` is _build_vf's output with the DOG stage skipped
    (`dog_enabled: False` in the dict passed to it) — scale/pad/fps and,
    where applicable, the CRT look and/or ident fade — reused as-is rather
    than duplicated here."""
    pos = dog_cfg.get("dog_position", "top-left")
    margin = int(WIDTH * float(dog_cfg.get("dog_margin", 0.03)))
    opacity = float(dog_cfg.get("dog_opacity", 0.85))
    dw = int(WIDTH * float(dog_cfg.get("dog_scale", 0.12)))
    fd = min(float(dog_cfg.get("dog_fade_seconds", 0.4)), duration / 2) if duration > 0 else 0.0
    # The logo fades on alpha rather than to black, but it ends on the same
    # last frame and left the same residue — a faint DOG still sitting over an
    # already-faded picture. Same one-frame correction (playout/fades.py), so
    # logo and picture finish together.
    fade_out_start, fade_out_dur = fade_out_window(duration, fd)
    return (
        f"[{src_input_idx}:v]{base_vf_no_dog}[bg];"
        f"[{logo_input_idx}:v]scale={dw}:-1,format=rgba,colorchannelmixer=aa={opacity},"
        f"fade=t=in:st=0:d={fd:.2f}:alpha=1,"
        f"fade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.3f}:alpha=1[dog];"
        f"[bg][dog]overlay={_dog_xy(pos, margin)}[vout]"
    )


def _cache_key(src: Path, kind: str, title: str, channel_short: str, dog_cfg: dict,
               crt_cfg: dict, fade_cfg: dict, loudnorm_cfg: dict, voiceover_audio: Optional[Path] = None,
               voiceover_duck_db: float = -18.0, voiceover_start_offset: float = 0.0,
               voiceover_duck_dynamic: bool = True,
               start_offset_seconds: float = 0.0) -> str:
    try:
        st = src.stat()
        sig = f"{src.resolve()}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        sig = str(src)
    # Title never affects the burned output now (idents/bumpers play their own
    # real footage unmodified; testcard/continuity bake their own captions
    # into the raw source before it ever reaches here), so it's not part of
    # the cache key — differing EPG titles for the same file share one cache
    # entry instead of forcing needless re-transcodes.
    # DOG/CRT/fade settings change the burned output, so they're part of the key.
    img = dog_cfg.get("dog_image", "")
    try:
        img_sig = f"{img}:{int(Path(img).stat().st_mtime)}" if img and Path(img).exists() else "none"
    except OSError:
        img_sig = "none"
    dog_sig = (f"{dog_cfg.get('dog_enabled')}|{img_sig}|{dog_cfg.get('dog_position')}|"
               f"{dog_cfg.get('dog_scale')}|{dog_cfg.get('dog_opacity')}|"
               f"{dog_cfg.get('dog_margin')}|{dog_cfg.get('dog_burn_all')}")
    crt_sig = f"{crt_cfg.get('crt_effects_enabled')}|{crt_cfg.get('crt_scanline_strength')}"
    fade_sig = f"{fade_cfg.get('ident_fade_enabled')}|{fade_cfg.get('ident_fade_seconds')}"
    loudnorm_sig = (f"{loudnorm_cfg.get('loudness_normalize_enabled')}|"
                    f"{loudnorm_cfg.get('loudness_target_lufs')}|"
                    f"{loudnorm_cfg.get('loudness_true_peak_db')}|"
                    f"{loudnorm_cfg.get('loudness_range_lu')}")
    vo_sig = "none"
    if voiceover_audio:
        try:
            vp = Path(voiceover_audio)
            vst = vp.stat()
            vo_sig = (f"{vp.resolve()}|{vst.st_size}|{int(vst.st_mtime)}|{voiceover_duck_db}"
                      f"|{voiceover_start_offset}|dyn{int(bool(voiceover_duck_dynamic))}")
        except OSError:
            vo_sig = str(voiceover_audio)
    sig += (f"|{kind}|{channel_short}|{WIDTH}x{HEIGHT}@{FPS}|s{SEGMENT_SECONDS}|"
            f"dog:{dog_sig}|crt:{crt_sig}|fade:{fade_sig}|loudnorm:{loudnorm_sig}|vo:{vo_sig}|"
            f"start:{start_offset_seconds:.1f}|fmt:{SEGMENT_FORMAT}|v18")
    # Fades now finish a frame before the clip ends rather than exactly on it
    # (see playout/fades.py), so entries burned with the old one-frame-short
    # fade must not be served. Added ONLY for the assets a fade is actually
    # applied to — mirroring force_fade and the has_vo branch in
    # normalize_asset — because this cache holds ~8GB of transcoded programmes
    # and films that carry no fade at all. Re-normalising those to fix a fade
    # they never had would cost hours of Pi for nothing.
    has_vo_here = voiceover_audio is not None
    fade_applies = (
        (bool(fade_cfg.get("ident_fade_enabled", False))
         and kind in ("ident", "bumper") and not has_vo_here)
        or (has_vo_here and kind not in _SELF_FADED_KINDS)
    )
    if fade_applies:
        sig += "|fadeend"
    return hashlib.sha1(sig.encode()).hexdigest()[:16]


def _parse_segment_playlist(playlist: Path) -> List[Tuple[str, float]]:
    """Read the EXTINF durations ffmpeg wrote into the per-asset playlist."""
    segments: List[Tuple[str, float]] = []
    dur: Optional[float] = None
    for line in playlist.read_text().splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            dur = float(line[len("#EXTINF:"):].rstrip(","))
        elif line and not line.startswith("#"):
            name = Path(line).name  # store basename; segments live beside manifest
            segments.append((name, dur if dur is not None else float(SEGMENT_SECONDS)))
            dur = None
    return segments


def probe_duration(src) -> Optional[float]:
    """Return a media file's duration in seconds (or None)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "json", str(src)],
            capture_output=True, text=True, timeout=60,
        )
        return float(json.loads(out.stdout)["format"]["duration"])
    except Exception:  # noqa: BLE001
        return None


def probe_frame_rate(src) -> Optional[float]:
    """Pictures a second of a file's video, 0.0 if it has none, None if the file
    could not be read."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate", "-of", "json", str(src)],
            capture_output=True, text=True, timeout=60,
        )
        if out.returncode != 0:
            return None
        streams = json.loads(out.stdout).get("streams") or []
        n, _, d = str((streams[0] if streams else {}).get("avg_frame_rate") or "0").partition("/")
        return round(float(n) / float(d or 1), 4) if float(d or 1) else 0.0
    except Exception:  # noqa: BLE001
        return None


def _probe_codecs(src: Path) -> Tuple[Optional[str], Optional[str]]:
    """Return (video_codec, audio_codec) of the first streams, or (None, None)."""
    v, a, _, _, _ = _probe_av(src)
    return v, a


def _probe_av(src: Path) -> Tuple[Optional[str], Optional[str], Optional[int], Optional[int],
                                  Optional[str]]:
    """Return (video_codec, audio_codec, audio_sample_rate, audio_channels,
    video_pixel_format) of the first video/audio streams, Nones on failure.

    The pixel format rides along on the same probe because BIT DEPTH decides
    whether this machine can play a file at all: the Pi 4's hardware decoder is
    8-bit only, so a 10-bit file (`yuv420p10le`) falls back to software and a
    1080p HEVC one then drops ~83% of its frames on air. See
    transcode_queue.needs_transcode."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error",
             "-show_entries", "stream=codec_type,codec_name,sample_rate,channels,pix_fmt",
             "-of", "json", str(src)],
            capture_output=True, text=True, timeout=60,
        )
        data = json.loads(out.stdout)
        v = a = rate = ch = pix = None
        for s in data.get("streams", []):
            if s.get("codec_type") == "video" and v is None:
                v = s.get("codec_name")
                pix = s.get("pix_fmt")
            elif s.get("codec_type") == "audio" and a is None:
                a = s.get("codec_name")
                try:
                    rate = int(s.get("sample_rate") or 0) or None
                except (TypeError, ValueError):
                    rate = None
                ch = s.get("channels")
        return v, a, rate, ch, pix
    except Exception as e:  # noqa: BLE001
        logger.warning("ffprobe failed for %s: %s", src, e)
        return None, None, None, None, None


def normalize_asset(
    src: Path,
    kind: str,
    cache_root: Path,
    title: Optional[str] = None,
    channel_short: Optional[str] = None,
    font: str = DEFAULT_FONT,
    force: bool = False,
    voiceover_audio: Optional[Path] = None,
    voiceover_duck_db: float = -18.0,
    # Duck the bed only WHILE the voice speaks (sidechain) rather than flatly
    # for the whole clip — see the filter graph below for the measurements.
    voiceover_duck_dynamic: bool = True,
    voiceover_start_offset: float = 0.0,
    start_offset_seconds: float = 0.0,
) -> Optional[AssetManifest]:
    """Transcode + segment one asset into the cache, or return the cached copy.

    `voiceover_audio`, if given, is mixed onto this asset's own audio track
    (ducked under it by `voiceover_duck_db`) rather than played as a separate
    clip — used to speak a continuity line over an ident/promo's own footage.
    `voiceover_start_offset` delays the voice by that many seconds so it can
    be cued to land after the clip's own music intro rather than always at
    t=0 (per-ident, this comes from the file's `voiceover_cue_seconds`
    metadata — see advert_planner._voiceover_cue).

    If the voice-over runs longer than the source clip, the clip's LAST FRAME
    is held (frozen) for the extra time needed rather than truncating the
    voice — see the `freeze_extend` block below — and the (possibly
    extended) clip always fades to black once the voice finishes, before
    handing off to whatever plays next. Both of these force a full video
    re-encode (skipped otherwise for a plain audio-only overlay), which is
    fine here since every current caller of voiceover_audio is a short
    interstitial (ident/bumper/promo), same "cheap to re-encode" tradeoff as
    CRT/DOG/fade above.

    `start_offset_seconds`, if given, fast-seeks the ffmpeg INPUT to that
    point (keyframe-accurate, not frame-accurate — fine for an HLS join)
    instead of encoding from the start and discarding the lead-in. Used for
    joining a programme already in progress: without this, starting the
    network stream mid-way through a long film meant normalizing (and
    loudnorm-ing) the ENTIRE file — including the large portion before the
    join point that would never even be shown — confirmed live as the
    difference between an ~85-minute wait and one proportional to just the
    remaining runtime. Cached separately from the full-file normalize (its
    own cache key), since a from-the-start viewing (a different day/loop)
    still needs the untrimmed asset.

    Returns None if ffmpeg fails or the source is unreadable.
    """
    src = Path(src)
    if not src.exists():
        logger.error("Asset source missing: %s", src)
        return None
    if voiceover_audio is not None and not Path(voiceover_audio).exists():
        voiceover_audio = None
    start_offset_seconds = max(0.0, start_offset_seconds or 0.0)

    title = title or src.stem.replace(".", " ")
    # On-screen call sign (DOG/wordmark) defaults to the configured station
    # identity when the caller doesn't override it — see station_identity.
    if channel_short is None:
        channel_short = station_identity.short()
    dog_cfg = load_dog_config()
    crt_cfg = load_crt_config()
    fade_cfg = load_fade_config()
    loudnorm_cfg = load_loudnorm_config()
    key = _cache_key(src, kind, title, channel_short, dog_cfg, crt_cfg, fade_cfg, loudnorm_cfg,
                     voiceover_audio, voiceover_duck_db, voiceover_start_offset,
                     voiceover_duck_dynamic, start_offset_seconds)
    out_dir = Path(cache_root) / key

    if not force:
        cached = AssetManifest.load(out_dir)
        if cached and cached.segments:
            logger.debug("Cache hit for %s (%s)", title, key)
            return cached

    out_dir.mkdir(parents=True, exist_ok=True)
    # Clear any stale segments (either container) + a previous init before re-mux.
    for pat in ("seg_*.ts", "seg_*.m4s", INIT_SEGMENT_NAME):
        for old in out_dir.glob(pat):
            old.unlink()

    # Decide whether we can stream-COPY (near-instant) or must RE-ENCODE.
    # Re-encoding a full-length film to 720p on a Pi takes ~20+ min each, so we
    # only do it when unavoidable:
    #   * sources that aren't already H.264 must be transcoded for browser HLS.
    # Everything else (the vast majority — H.264 films/programmes, and real
    # branded idents/bumpers) is copied, which is the difference between the
    # station starting in seconds vs hours. Idents/bumpers play their own real
    # footage as-is — no title text is burned over them (that blocks the
    # actual video); testcard/continuity bake their own captions separately.
    vcodec, acodec, arate, achannels, _pix = _probe_av(src)
    # A burned-in DOG can only be applied while re-encoding. dog_burn_all lets
    # the user force the DOG onto copy-able H.264 too (at the cost of a one-time
    # re-encode, cached thereafter).
    dog_on = dog_cfg.get("dog_enabled", True) and bool(dog_cfg.get("dog_image", ""))
    # Animated fade needs its own real ffmpeg input (see
    # _animated_dog_filter_complex) — only worth it if that image genuinely
    # exists; otherwise fall through to _build_vf's normal text-DOG fallback.
    dog_animate = (dog_on and bool(dog_cfg.get("dog_fade_enabled", False))
                  and Path(dog_cfg.get("dog_image", "")).exists())
    # Wanting the fade is itself a reason to force the burn-in, same as
    # dog_burn_all — without one of these, DOG only ever appears on content
    # that's ALREADY re-encoding for some other reason (below).
    force_dog = dog_on and (bool(dog_cfg.get("dog_burn_all", False)) or dog_animate)
    # Real CRT look and ident/bumper fades both have to be baked into the
    # pixels — you can't copy compressed frames and alter them — so, like
    # dog_burn_all, they force a full re-encode.
    #
    # CRITICAL: this is SCOPED to short interstitial assets only (idents,
    # bumpers, adverts, promos, testcards, continuity, coming-up-next), NEVER
    # to full programmes/films. Baking CRT into a full-length film on a Pi
    # takes 20+ MINUTES per file — longer than the film runs — so if it fired
    # inline during the live build the station would go on air with just an
    # ident and loop it for ages while it ground through re-encoding the first
    # show (exactly the "stuck on the ident" failure this scoping prevents).
    # Putting CRT on the actual programmes needs a different architecture
    # (a one-off library pre-normalize pass, or a single continuous
    # output-stage re-encode of the stitched channel) — see roadmap.
    # NB: "gap_filler" is deliberately EXCLUDED even though it's a synthetic
    # interstitial like the others — unlike a fixed-length testcard/ident,
    # build_gap_filler() sizes it to the EXACT run-up gap before a recurring
    # anchor, which can legitimately be 10-15+ minutes (see
    # schedule_generator._GAP_FILL_MAX_MINUTES). Re-encoding a clip that long
    # with CRT/DOG baked in reproduced the exact "stuck on air while the Pi
    # grinds through a re-encode" failure this scoping exists to prevent —
    # just with a gap-filler instead of a full film.
    _CRT_ELIGIBLE = ("ident", "bumper", "advert", "promo", "testcard",
                     "continuity", "coming_up_next", "blackout")
    crt_active = bool(crt_cfg.get("crt_effects_enabled", False)) and kind in _CRT_ELIGIBLE
    # Belt-and-braces on top of the kind allowlist above: whatever the kind
    # label says, don't force a burn-in re-encode on a clip that isn't
    # actually short. This is exactly what went wrong once already — a
    # schedule-sized gap-filler clip (which tracks the length of the gap it's
    # filling, so can run many minutes) was normalized under a kind that WAS
    # in _CRT_ELIGIBLE, and re-encoding it with CRT/DOG baked in took long
    # enough to leave the station stuck before ever going on air.
    _MAX_EFFECT_BURN_IN_SECONDS = 120
    if crt_active or force_dog:
        dur = probe_duration(src)
        if dur and dur > _MAX_EFFECT_BURN_IN_SECONDS:
            logger.warning(
                "Skipping CRT/DOG burn-in for %r (%s, %.0fs > %ds cap) — "
                "not re-encoding something this long for an effect",
                title, kind, dur, _MAX_EFFECT_BURN_IN_SECONDS)
            crt_active = False
            force_dog = False
            dog_animate = False
    force_crt = crt_active
    has_vo = voiceover_audio is not None

    # If the voice-over (starting `voiceover_start_offset` seconds in) would
    # run past the clip's own end, hold the last frame for the difference
    # rather than cutting the line short — kinds that already size themselves
    # to the voice's length before ever calling normalize_asset (e.g.
    # title_card's promo cards) naturally compute 0 here.
    freeze_extend = 0.0
    src_duration = None
    if has_vo:
        src_duration = probe_duration(src)
        vo_duration = probe_duration(voiceover_audio) or 0.0
        if src_duration is not None and vo_duration > 0:
            needed = voiceover_start_offset + vo_duration + _VO_TAIL_PAD_SECONDS
            if needed > src_duration:
                freeze_extend = needed - src_duration
    # A voice-over needs a video re-encode too whenever it actually changes
    # the picture: freezing the last frame, or fading to black at the end
    # (skipped for kinds that already bake their own matching fade — see
    # _SELF_FADED_KINDS). A card that was already sized to fit the voice
    # with nothing left to alter stays on the cheap copy path.
    needs_vo_reencode = has_vo and (freeze_extend > 0 or kind not in _SELF_FADED_KINDS)
    # The mandatory voice-over fade-out (below) supersedes the generic toggle
    # for this render — no point fading twice.
    force_fade = bool(fade_cfg.get("ident_fade_enabled", False)) and kind in ("ident", "bumper") and not has_vo
    # Very short filler clips (blackout beats, etc.) don't benefit from
    # copy-mode's speed win (they're sub-second either way) and are exactly
    # where stream-copying bites: AAC's fixed frame size doesn't divide evenly
    # into a clip this short, so a copied audio track comes out truncated
    # relative to the video, and that mismatch compounds every time the clip
    # is reused in a stitched timeline. Always fully re-encode these instead.
    tiny_clip = kind == "blackout"
    reencode_video = (vcodec != "h264" or force_dog or force_crt or force_fade
                      or tiny_clip or needs_vo_reencode)
    # Loudness normalization needs an audio re-encode (you can't alter levels
    # on a copied compressed stream) but NEVER the video — it rides on
    # whatever the video side already decided, so a programme that would
    # otherwise fast-copy its video still does, and only the (much cheaper)
    # audio leg pays for this. Skipped for the silent blackout filler (nothing
    # to normalize) and folded straight into copy_audio below so it's a single
    # source of truth for "does audio need to actually pass through ffmpeg".
    needs_loudnorm = bool(loudnorm_cfg.get("loudness_normalize_enabled", False)) and not tiny_clip
    # Audio is only stream-copied when it ALREADY matches the house format:
    # AAC, 48 kHz, stereo — the same constant-parameter rule the video side
    # lives by. Anything else (AC3/DTS/MP3, 44.1 kHz YouTube rips, 5.1 film
    # mixes) is transcoded. Copying "TS-compatible" AC3 here proved a mistake:
    # browsers/hls.js can't decode AC3 at all (the in-browser Preview wouldn't
    # even load), and codec/sample-rate/channel-count flips at every asset
    # boundary made players glitch audibly at junctions. Re-encoding audio
    # means reading the whole file once, but it's cached forever after.
    # Some real assets carry no audio track at all (a silent "End of
    # Programme" caption bumper, say). A video-only asset is poison for
    # uniform stitching: it changes the stream layout at its discontinuity,
    # and it outright breaks the seamless-break concat (the concat demuxer
    # templates every output stream off the first input). So synthesize a
    # silent stereo 48k track for these, making EVERY asset uniformly
    # video+audio. loudnorm on pure silence is pointless (and can misbehave),
    # so it's disabled for them.
    has_no_audio = acodec is None
    if has_no_audio:
        needs_loudnorm = False
    copy_audio = (acodec == "aac" and arate == AUDIO_RATE and achannels == 2
                  and not tiny_clip and not needs_loudnorm and not has_no_audio)

    font_abs = str(Path(font).resolve()) if Path(font).exists() else font

    playlist = out_dir / "segments.m3u8"

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if start_offset_seconds > 0:
        # Input-side -ss (before -i): fast keyframe seek that skips decoding
        # the trimmed portion entirely, rather than decoding-and-discarding it
        # (which an output-side -ss would do, at no speed benefit).
        cmd += ["-ss", f"{start_offset_seconds:.3f}"]
    cmd += ["-i", str(src.resolve())]
    if has_vo:
        cmd += ["-i", str(Path(voiceover_audio).resolve())]
    # Silent-source handling: a video-only asset gets a bounded silent stereo
    # track so it comes out uniformly video+audio (see has_no_audio above).
    # Added HERE — after the src/VO inputs but before any output options or the
    # DOG logo input — so ffmpeg's "all inputs before outputs" rule holds and
    # the logo index (below) simply shifts past it. `audio_src` points every
    # audio branch at the source's own track, or at this silence.
    audio_src = "0:a"
    silent_idx = None
    if has_no_audio:
        silent_idx = 2 if has_vo else 1
        sil_dur = max(0.1, (src_duration if src_duration is not None
                            else (probe_duration(src) or 0.0)) + freeze_extend)
        cmd += ["-f", "lavfi", "-t", f"{sil_dur:.3f}",
                "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        audio_src = f"{silent_idx}:a"
    # dog_animate's logo is added as an ffmpeg INPUT (see
    # _animated_dog_filter_complex), always last so it never shifts the
    # voiceover audio's index (hardcoded as 1:a below) — its own index is
    # tracked via logo_input_idx, filled in once reencode_video is known.
    logo_input_idx = None
    animated_dog_vf = None  # set below if dog_animate; signals the -filter_complex video path
    if reencode_video:
        # Only needed to time the ident/bumper fade-out (or the DOG's own
        # fade); skip the extra ffprobe call otherwise (has_vo already
        # probed it above).
        duration = src_duration if has_vo else (probe_duration(src) if (force_fade or dog_animate) else None)
        # Pass crt_cfg only when CRT is eligible for THIS kind, so a
        # programme/film that happens to re-encode for a codec reason still
        # never gets the scanline overlay (keeps CRT consistent: interstitials
        # only, never the shows — see the _CRT_ELIGIBLE note above). When
        # dog_animate, DOG is skipped here and composited separately below —
        # _build_vf only ever renders it as a static hold.
        dog_cfg_for_vf = dog_cfg
        if dog_animate:
            dog_cfg_for_vf = dict(dog_cfg)
            dog_cfg_for_vf["dog_enabled"] = False
        vf = _build_vf(kind, title, channel_short, font_abs, dog_cfg_for_vf,
                       crt_cfg if crt_active else None, None if has_vo else fade_cfg, duration)
        if has_vo:
            extra = []
            if freeze_extend > 0:
                extra.append(f"tpad=stop_mode=clone:stop_duration={freeze_extend:.3f}")
            # title_card kinds already bake their own fade into the raw clip
            # (sized to the voice's length before it ever reaches here) — a
            # second one here would just fade an already-black tail again.
            if kind not in _SELF_FADED_KINDS and duration is not None:
                total_dur = duration + freeze_extend
                fd = min(_VO_FADE_SECONDS, total_dur / 2) if total_dur > 0 else 0.0
                if fd > 0:
                    # Finish before the last frame — see playout/fades.py.
                    fade_start, fade_dur = fade_out_window(total_dur, fd)
                    extra.append(f"fade=t=out:st={fade_start:.3f}:d={fade_dur:.3f}:color=black")
            if extra:
                vf = f"{vf}," + ",".join(extra)

        if dog_animate:
            # The logo's own hold length: the full on-screen duration of
            # this asset (source length, extended by freeze_extend if a
            # voice-over needed that) — same quantity the VO fade-out above
            # timed itself against, so the logo and picture fade out
            # together rather than the logo lingering past a faded-out frame.
            logo_dur = (duration + freeze_extend) if duration is not None else 1.0
            # Logo input is added after src, any VO, and any silent track, so
            # its index shifts past whichever of those exist.
            logo_input_idx = 1 + (1 if has_vo else 0) + (1 if has_no_audio else 0)
            cmd += ["-loop", "1", "-t", f"{logo_dur:.3f}", "-i",
                   str(Path(dog_cfg.get("dog_image", "")).resolve())]
            animated_dog_vf = _animated_dog_filter_complex(
                vf, dog_cfg, logo_dur, src_input_idx=0, logo_input_idx=logo_input_idx)
        else:
            cmd += [
                "-vf", vf, "-r", str(FPS),
                # 8-bit 4:2:0 so libx264 'main' accepts 10-bit HEVC / odd-format
                # sources (otherwise it errors out and the film gets dropped).
                "-pix_fmt", "yuv420p",
                # Describe the colour explicitly rather than leaving a decoder
                # to guess where black sits — see COLOR_ARGS.
                *COLOR_ARGS,
                "-c:v", "libx264", "-preset", "ultrafast", "-profile:v", "main",
                "-b:v", VIDEO_BITRATE, "-maxrate", VIDEO_BITRATE, "-bufsize", "7000k",
                "-g", str(GOP), "-keyint_min", str(GOP), "-sc_threshold", "0",
                "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
            ]
    elif animated_dog_vf is None:
        # Stream-copy the video. Under MPEG-TS each segment must be self-
        # contained, so SPS/PPS is repeated into every segment via
        # h264_mp4toannexb (AVCC->Annex B, no-op if already Annex B) +
        # dump_extra (inject extradata at every keyframe) — without it a
        # non-first segment couldn't decode on its own. fMP4 doesn't need this:
        # the codec config lives once in the asset's init.mp4 (which every .m4s
        # references), and the fmp4 muxer wants AVCC, not Annex B — so applying
        # the filter there would actually break it.
        if _FMP4:
            cmd += ["-c:v", "copy"]
        else:
            cmd += ["-c:v", "copy", "-bsf:v", "h264_mp4toannexb,dump_extra=freq=keyframe"]

    _video_encode_args = [
        "-r", str(FPS),
        # 8-bit 4:2:0 so libx264 'main' accepts 10-bit HEVC / odd-format
        # sources (otherwise it errors out and the film gets dropped).
        "-pix_fmt", "yuv420p",
        # As above — see COLOR_ARGS.
        *COLOR_ARGS,
        "-c:v", "libx264", "-preset", "ultrafast", "-profile:v", "main",
        "-b:v", VIDEO_BITRATE, "-maxrate", VIDEO_BITRATE, "-bufsize", "7000k",
        "-g", str(GOP), "-keyint_min", str(GOP), "-sc_threshold", "0",
        "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
    ]

    if has_vo:
        # Duck this asset's own audio under the voice-over and sum them —
        # normalize=0 because the ducking already does the gain-staging, so
        # amix's automatic 1/sqrt(n) loudness reduction would just make both
        # too quiet; alimiter is a safety net against the sum clipping.
        # adelay cues the voice to start `voiceover_start_offset` seconds in
        # (e.g. after an ident's music intro) instead of always at t=0.
        # duration=longest (not "first") lets the voice run past the
        # background track's own length — freeze_extend above already
        # stretched the VIDEO to match, so the two stay in sync; amix pads
        # whichever side is shorter with silence rather than truncating it.
        delay_ms = int(round(max(0.0, voiceover_start_offset) * 1000))
        vo_chain = "[1:a]volume=0dB" + (f",adelay={delay_ms}:all=1" if delay_ms > 0 else "") + "[vo]"
        # DYNAMIC ducking: hold the bed down only while the voice is actually
        # speaking, and let it back up either side. The static `volume` below
        # ducks for the WHOLE clip, so an ident's music was 18dB down through
        # its own opening and closing where nothing is being said — reported
        # 2026-08-15 as "i cant hear any of the ident music". Measured on a
        # real ident and a real line: before the voice comes in, static -18dB
        # leaves the music at -57.7dB and this leaves it at -39.7dB, while
        # UNDER the voice the two are within 1.3dB of each other. So the
        # speech is no less clear and the music is audible again.
        #
        # The voice is split rather than re-read: one copy is the sidechain key,
        # the other is the audio that actually airs.
        mix_tail = f"amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,alimiter=limit=0.95"
        if needs_loudnorm:
            # Normalize the FINAL mixed level (voice + ducked background), not
            # either input alone — the ducking/limiter above already does the
            # deliberate gain-staging between the two, loudnorm here just
            # brings that mix in line with every other asset's level.
            mix_tail += f",{_loudnorm_filter(loudnorm_cfg)}"
        if voiceover_duck_dynamic:
            audio_filter_complex = (
                # apad on the KEY, and it is load-bearing: sidechaincompress
                # ends when its sidechain input does, so without padding the
                # key with silence the ducked bed is truncated to the length of
                # the SPOKEN LINE — a 10s ident cut to the 3.5s announcement
                # over it. Caught by checking the rendered duration rather than
                # by ffmpeg complaining; it accepts the graph either way.
                f"{vo_chain.replace('[vo]', '')},asplit=2[vo][duckraw];"
                f"[duckraw]apad[duckkey];"
                f"[{audio_src}][duckkey]sidechaincompress="
                f"threshold={_DUCK_THRESHOLD}:ratio={_DUCK_RATIO}"
                f":attack={_DUCK_ATTACK_MS}:release={_DUCK_RELEASE_MS}[bg];"
                f"[bg][vo]{mix_tail}[aout]"
            )
        else:
            audio_filter_complex = (
                f"[{audio_src}]volume={voiceover_duck_db}dB[bg];"
                f"{vo_chain};"
                f"[bg][vo]{mix_tail}[aout]"
            )
        if animated_dog_vf is not None:
            # One ffmpeg command can only take a single -filter_complex —
            # merge the (separately built) video and audio graphs into one,
            # rather than the video-only OR audio-only case each building
            # and appending its own.
            cmd += ["-filter_complex", f"{animated_dog_vf};{audio_filter_complex}",
                   "-map", "[vout]", "-map", "[aout]"] + _video_encode_args
        else:
            cmd += ["-filter_complex", audio_filter_complex, "-map", "0:v", "-map", "[aout]"]
        cmd += ["-c:a", "aac", "-ar", str(AUDIO_RATE), "-ac", "2", "-b:a", AUDIO_BITRATE]
    elif animated_dog_vf is not None:
        cmd += ["-filter_complex", animated_dog_vf, "-map", "[vout]", "-map", audio_src] + _video_encode_args
        if copy_audio:
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-ar", str(AUDIO_RATE), "-ac", "2", "-b:a", AUDIO_BITRATE]
            af_parts = []
            if not tiny_clip and not has_no_audio:
                af_parts.append("aresample=async=1:first_pts=0")
            if needs_loudnorm:
                af_parts.append(_loudnorm_filter(loudnorm_cfg))
            if af_parts:
                cmd += ["-af", ",".join(af_parts)]
    elif copy_audio:
        cmd += ["-c:a", "copy"]
    else:
        # Only force explicit stream mapping for the synthesized-silence case
        # (a second input is present, so automatic selection can't be trusted
        # to pick the source's video + the silent track). For a normal source
        # keep automatic selection — `-map 0:a` would map ALL its audio tracks
        # (multi-language rips), not just the best one.
        if has_no_audio:
            cmd += ["-map", "0:v", "-map", audio_src]
        cmd += ["-c:a", "aac", "-ar", str(AUDIO_RATE), "-ac", "2", "-b:a", AUDIO_BITRATE]
        af_parts = []
        if not tiny_clip and not has_no_audio:
            # aresample=async corrects gradual AV drift on long real captures;
            # on a sub-second synthetic clip it has nothing to correct and can
            # itself trim samples, so skip it here (and on pure silence).
            af_parts.append("aresample=async=1:first_pts=0")
        if needs_loudnorm:
            af_parts.append(_loudnorm_filter(loudnorm_cfg))
        if af_parts:
            cmd += ["-af", ",".join(af_parts)]
    # Every asset is normalized independently and can carry its own arbitrary
    # source-embedded PTS/DTS starting epoch (a YouTube rip and a DVD rip
    # don't start their clocks at the same place). +initial_discontinuity
    # below tells players "expect a timeline reset here", but a large/
    # inconsistent epoch jump still gives every client's discontinuity
    # handling more work to do, which is where a live HLS client (hls.js)
    # has been observed nudging DTS and briefly glitching audio at asset
    # boundaries. Rebase each asset's own timeline to start at zero — this
    # only affects the STARTING epoch, not internal frame-to-frame deltas,
    # so it doesn't fight the deliberate no-reset_timestamps stitching
    # elsewhere in this function.
    cmd += ["-avoid_negative_ts", "make_zero"]
    # Lock audio to the video's length. Downloaded source files routinely carry
    # an audio track a little LONGER than their video (a mismatched rip, plus
    # AAC's 1024-sample frame always rounding the encoded audio UP to a whole
    # frame) — measured at ~150 ms of surplus audio on a typical advert here.
    # The director lays out its timeline from each asset's VIDEO duration, so
    # that surplus audio overhangs the asset's slot and collides with the next
    # asset at the HLS discontinuity splice — the browser (hls.js) has to
    # absorb the overlap by dropping/resampling audio, which is exactly the
    # "audio slows down / malforms at the cut between clips" symptom. -shortest
    # ends the mux when the shorter stream (the video) ends, trimming the audio
    # tail so audio == video to within one AAC frame (~0.5 ms measured, down
    # from ~150 ms). Applied ONLY on the simple -vf/-af paths: the has_vo and
    # animated-DOG paths build audio through -filter_complex (amix
    # duration=longest, deliberately padded to a frozen/extended video) where
    # -shortest would fight that intentional length management — those paths
    # already size audio and video together themselves.
    if not has_vo and animated_dog_vf is None:
        cmd += ["-shortest"]
    # HLS output: fMP4 (.m4s + init.mp4) or MPEG-TS (.ts) per SEGMENT_FORMAT.
    cmd += _hls_output_args()

    mode = "re-encode" if reencode_video else "copy"
    logger.info("Normalizing %s [%s, v=%s a=%s, %s] -> %s",
                title, kind, vcodec, acodec, mode, key)
    # Run inside out_dir so the muxer writes plain relative segment names.
    # Popen (not subprocess.run) so the Popen handle can be registered for
    # kill_active_process() BEFORE blocking on it — a plain subprocess.run()
    # gives an external caller no way to cancel a call already in flight.
    ident = threading.get_ident()
    proc = subprocess.Popen(cmd, cwd=out_dir, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, **_NICE_KW)
    with _active_procs_lock:
        _active_procs[ident] = proc
    try:
        _stdout, stderr = proc.communicate()
    finally:
        with _active_procs_lock:
            _active_procs.pop(ident, None)
    if proc.returncode != 0:
        logger.error("ffmpeg normalize failed for %s: %s", src, (stderr or "").strip())
        return None

    segments = _parse_segment_playlist(playlist)
    if not segments:
        logger.error("No segments produced for %s", src)
        return None

    manifest = AssetManifest(
        kind=kind,
        title=title,
        directory=str(out_dir),
        segments=segments,
        total_duration=round(sum(d for _, d in segments), 3),
        init_segment=(INIT_SEGMENT_NAME if _FMP4 and (out_dir / INIT_SEGMENT_NAME).exists() else None),
    )
    (out_dir / "manifest.json").write_text(json.dumps(manifest.to_json(), indent=2))
    logger.info("  -> %d segments, %.1fs", len(segments), manifest.total_duration)
    return manifest


def fade_edge(part: AssetManifest, edge: str, cache_root: Path,
              fade_seconds: float = 0.4) -> Optional[AssetManifest]:
    """Split `part`'s start ('edge="start"') or end ('edge="end"') off into
    its own small clip with a fade to/from black baked in, so a programme
    visibly fades at a break the same way idents/bumpers do.

    Only the segment(s) nearest that edge (>= fade_seconds, so 1-2 segments
    at the usual 2s GOP) are ever re-encoded — cheap, a couple of seconds of
    ffmpeg work — the rest of the part keeps its original segments (still
    stream-copied end to end) untouched. Returns (edge_clip, remaining_part);
    on any failure, returns (None, part) unchanged so a fade problem never
    blocks playout.
    """
    segs = part.segments
    if not segs:
        return None, part

    if edge == "end":
        acc, n = 0.0, 0
        for _, d in reversed(segs):
            acc += d
            n += 1
            if acc >= fade_seconds:
                break
        edge_segs, keep_segs = segs[-n:], segs[:-n]
    else:
        acc, n = 0.0, 0
        for _, d in segs:
            acc += d
            n += 1
            if acc >= fade_seconds:
                break
        edge_segs, keep_segs = segs[:n], segs[n:]

    if not edge_segs or not keep_segs:
        # The part is entirely within one fade's-worth of video — fading it
        # would fade the whole thing; leave it alone rather than do that.
        return None, part

    edge_dur = round(sum(d for _, d in edge_segs), 3)
    base = Path(part.directory)
    sig = f"{part.directory}|{edge}|{[n for n, _ in edge_segs]}|{fade_seconds}|v1"
    key = hashlib.sha1(sig.encode()).hexdigest()[:16]
    work_dir = Path(cache_root) / f"fade_{key}"

    faded_raw = work_dir / "faded.mp4"
    # A 0-byte faded.mp4 is the debris of an earlier failed render (ffmpeg -y
    # creates the file before erroring out) — treat it as absent, or the
    # failure gets cached forever ("moov atom not found" on every rebuild).
    if faded_raw.exists() and faded_raw.stat().st_size == 0:
        faded_raw.unlink()
    if not faded_raw.exists():
        work_dir.mkdir(parents=True, exist_ok=True)
        if _FMP4:
            # .m4s fragments need their asset's init prepended to be decodable;
            # byte-join init + the edge fragments into one playable mp4.
            raw_concat = work_dir / "raw.mp4"
            init_p = part.init_segment_path
            with open(raw_concat, "wb") as out:
                for p in ([init_p] if init_p else []) + [base / n for n, _ in edge_segs]:
                    if p and p.exists():
                        with open(p, "rb") as f:
                            shutil.copyfileobj(f, out)
            if raw_concat.stat().st_size == 0:
                logger.warning("fade_edge byte-join produced nothing for %s", part.title)
                return None, part
        else:
            concat_list = work_dir / "concat.txt"
            concat_list.write_text("".join(f"file '{(base / n).resolve()}'\n" for n, _ in edge_segs))
            raw_concat = work_dir / "raw.ts"
            r1 = subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                 "-f", "concat", "-safe", "0", "-i", str(concat_list),
                 "-c", "copy", str(raw_concat)],
                capture_output=True, text=True, **_NICE_KW,
            )
            if r1.returncode != 0:
                logger.warning("fade_edge concat failed for %s: %s", part.title, r1.stderr.strip())
                return None, part

        if edge == "end":
            # Finish before the last frame — see playout/fades.py.
            _st, _d = fade_out_window(edge_dur, fade_seconds)
            vf = f"fade=t=out:st={_st:.3f}:d={_d:.3f}:color=black"
        else:
            vf = f"fade=t=in:st=0:d={fade_seconds}:color=black"
        r2 = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw_concat),
             "-vf", vf, "-r", str(FPS), "-pix_fmt", "yuv420p",
             *COLOR_ARGS,
             "-c:v", "libx264", "-preset", "veryfast",
             "-c:a", "aac", "-ar", str(AUDIO_RATE), "-ac", "2", "-b:a", AUDIO_BITRATE,
             str(faded_raw)],
            capture_output=True, text=True, **_NICE_KW,
        )
        if r2.returncode != 0:
            logger.warning("fade_edge render failed for %s: %s", part.title, r2.stderr.strip())
            faded_raw.unlink(missing_ok=True)  # don't leave a 0-byte file to be mistaken for a cached render
            return None, part

    edge_manifest = normalize_asset(faded_raw, "programme_edge", cache_root,
                                    title=f"{part.title} ({edge} fade)")
    if not edge_manifest:
        return None, part

    remaining = replace(part, segments=keep_segs, total_duration=round(sum(d for _, d in keep_segs), 3))
    return edge_manifest, remaining


def concat_to_mp4(manifest: AssetManifest, out_path: Path) -> bool:
    """Concatenate an already-normalized asset's own .ts segments into one
    standalone, directly-playable mp4 — stream-copied (fast, no re-encode).
    For serving a quick in-browser <video> preview of an arbitrary asset
    (any kind — a card, a clock ident, a real ident with a voice-over mixed
    on) that isn't itself a single file, e.g. app.py's ad-hoc voice-over
    preview, which can now show any of several graphics behind the line."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    base = Path(manifest.directory)
    if _FMP4:
        # Byte-join init + fragments (an .m4s can't be opened standalone), then
        # remux to a faststart mp4 for the browser <video> preview.
        joined = out_path.with_suffix(f".{os.getpid()}-{uuid.uuid4().hex[:8]}.join.mp4")  # see below
        with open(joined, "wb") as out:
            parts = ([manifest.init_segment_path] if manifest.init_segment_path else []) \
                    + manifest.segment_paths
            for p in parts:
                if p and p.exists():
                    with open(p, "rb") as f:
                        shutil.copyfileobj(f, out)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(joined), "-c", "copy", "-movflags", "+faststart", str(out_path),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, **_NICE_KW)
        joined.unlink(missing_ok=True)
        if result.returncode != 0:
            logger.warning("Preview remux failed for %s: %s", manifest.title, result.stderr.strip())
            return False
        return True
    # Unique per call, NOT named after the output: playout flattens the same
    # manifest from several threads at once (a junction primes ahead while the
    # live path may want the same card), and a shared name meant the first to
    # finish deleted the list out from under the other's ffmpeg — "Error opening
    # input file cache/control_desk/<hash>.txt", 14 of them in one day's log.
    concat_list = out_path.with_suffix(f".{os.getpid()}-{uuid.uuid4().hex[:8]}.txt")
    concat_list.write_text("".join(f"file '{(base / n).resolve()}'\n" for n, _ in manifest.segments))
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(concat_list),
        "-c", "copy", "-movflags", "+faststart", str(out_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, **_NICE_KW)
    concat_list.unlink(missing_ok=True)
    if result.returncode != 0:
        logger.warning("Preview concat failed for %s: %s", manifest.title, result.stderr.strip())
        return False
    return True


# Bumped whenever the seamless-render command below changes, so cached
# sequences regenerate.
_SEAMLESS_VERSION = "sl1"


def render_seamless(assets: List[AssetManifest], kind: str, title: str,
                    cache_root: Path) -> Optional[AssetManifest]:
    """Collapse a run of already-normalized assets into ONE continuous asset.

    Each asset the director stitches is a separate HLS timeline joined at an
    `#EXT-X-DISCONTINUITY`, and every such join is a place the player has to
    re-initialise its audio decoder — a fresh AAC stream with its own encoder
    priming. Across a commercial break (bumper + several spots, each also
    separated by a blackout beat) that's ~10 seams, and hls.js audibly
    resamples/glitches audio at them ("audio slows down / malforms switching
    between adverts"). The clips themselves are clean — it's purely the seams.

    This concatenates all the assets' segments and re-encodes the AUDIO as a
    single continuous AAC stream (no per-spot priming, no internal seams),
    while stream-COPYING the video (all inputs already share our exact
    codec/resolution/GOP, so this is fast). The result is one seamless clip
    the director stitches with a discontinuity only at its start and end,
    not between every advert. Cached by the ordered identity of its inputs.
    """
    assets = [a for a in assets if a and a.segments]
    if not assets:
        return None
    if len(assets) == 1:
        return assets[0]

    # Cache key: the ordered directory hashes of the inputs (already content-
    # addressed by normalize_asset's own key) — same run of spots -> same clip.
    sig = "|".join(Path(a.directory).name for a in assets) + f"|{_SEAMLESS_VERSION}"
    key = hashlib.sha1(sig.encode()).hexdigest()[:16]
    out_dir = (cache_root / "seamless" / key)
    cached = AssetManifest.load(out_dir)
    if cached:
        return cached

    out_dir.mkdir(parents=True, exist_ok=True)
    concat_list = out_dir / "concat.txt"
    tmp_inputs: List[Path] = []
    if _FMP4:
        # An .m4s fragment can't be opened on its own (its codec config lives in
        # the asset's init.mp4), so the concat demuxer can't read them directly.
        # Byte-join each asset's init + its fragments into one playable temp mp4
        # per asset, and concat THOSE.
        for i, a in enumerate(assets):
            joined = out_dir / f"_in_{i:03d}.mp4"
            with open(joined, "wb") as out:
                for part in ([a.init_segment_path] if a.init_segment_path else []) + a.segment_paths:
                    if part and part.exists():
                        with open(part, "rb") as f:
                            shutil.copyfileobj(f, out)
            tmp_inputs.append(joined)
        concat_list.write_text("".join(f"file '{p.resolve()}'\n" for p in tmp_inputs))
    else:
        # MPEG-TS fragments concatenate directly.
        concat_list.write_text("".join(
            f"file '{p.resolve()}'\n" for a in assets for p in a.segment_paths))

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        # Absolute path: the command runs with cwd=out_dir so the segment
        # outputs land there, which would otherwise mis-resolve this input.
        "-f", "concat", "-safe", "0", "-i", str(concat_list.resolve()),
        # Video: copy (inputs already share our exact codec/resolution/GOP).
        "-c:v", "copy",
        # Audio: ONE continuous re-encode over the whole concatenated run —
        # this is the whole point, it removes the per-asset AAC seams.
        "-c:a", "aac", "-ar", str(AUDIO_RATE), "-ac", "2", "-b:a", AUDIO_BITRATE,
        "-avoid_negative_ts", "make_zero",
        # Trim the re-encoded audio's tail to the (copied) video's length so the
        # one remaining boundary — this clip's end, where it hands back to the
        # programme — is A/V-matched too, same reasoning as normalize_asset.
        "-shortest",
    ] + _hls_output_args()
    ident = threading.get_ident()
    proc = subprocess.Popen(cmd, cwd=out_dir, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, **_NICE_KW)
    with _active_procs_lock:
        _active_procs[ident] = proc
    try:
        _stdout, stderr = proc.communicate()
    finally:
        with _active_procs_lock:
            _active_procs.pop(ident, None)
    concat_list.unlink(missing_ok=True)
    for t in tmp_inputs:
        t.unlink(missing_ok=True)
    if proc.returncode != 0:
        logger.warning("Seamless render failed for %r (%d assets): %s",
                       title, len(assets), (stderr or "").strip()[:300])
        return None

    segments = _parse_segment_playlist(out_dir / "segments.m3u8")
    if not segments:
        logger.warning("Seamless render produced no segments for %r", title)
        return None
    manifest = AssetManifest(
        kind=kind, title=title, directory=str(out_dir),
        segments=segments,
        total_duration=round(sum(d for _, d in segments), 3),
        init_segment=(INIT_SEGMENT_NAME if _FMP4 and (out_dir / INIT_SEGMENT_NAME).exists() else None),
    )
    (out_dir / "manifest.json").write_text(json.dumps(manifest.to_json(), indent=2))
    logger.info("Seamless render: %d assets -> 1 clip (%.1fs, %d segs) [%s]",
                len(assets), manifest.total_duration, len(segments), key)
    return manifest
