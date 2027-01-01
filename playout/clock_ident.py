"""The real ETV clock ident — rainbow stripes flanking a plain analogue
clock face, "ETV" wordmark below. Real regional stations held on a graphic like
this at sign-off and news lead-ins rather than a generic ident. Shown at
closedown via a "clock" junction step (config/junctions.json).

The clock face is drawn for whatever the system time is when this asset is
built, and the second hand visibly TICKS forward once per second across the
whole `hold_seconds` it's on screen (see `_render_clock_frames`) — a frozen
photo of a clock doesn't read as "live" the way a moving hand does, and a
real quartz second hand jumps rather than sweeps, so one still per second is
period-accurate without the cost of a full-framerate render.

This is still built once, at whatever moment `build_clock_ident` is called,
not continuously updated for the instant it actually airs. For the Control
Desk "cut to clock" button that's the same instant (built on press), so it's
already effectively live. For the closedown junction, built once when the
day's running order is planned, a station that's been running since morning
can still show a closedown clock that started ticking from that morning's
build time rather than the actual moment it airs that night. A genuinely
live-to-the-second closedown clock would need the value burned in at the
director/stream level rather than pre-rendered; noted as a follow-up.
"""

from __future__ import annotations

import logging
import math
import station_identity
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from .asset_pipeline import COLOR_ARGS, AssetManifest, WIDTH, HEIGHT, FPS, GOP, SEGMENT_SECONDS, normalize_asset

logger = logging.getLogger(__name__)

_CLOCK_DIR = Path("graphics/clock_ident")
# The real ETV wordmark is Clearface — a commercial face, so
# it can't ship with the repo. Any Clearface TTF/OTF dropped into fonts/ is
# picked up automatically; until then URW Bookman Demi is the closest
# system face (same warm, round, heavy letterforms), then DejaVu, then
# Courier as the last-ditch fallback.
def _wordmark_font_paths() -> list:
    clearface = sorted(str(p) for p in Path("fonts").glob("*[Cc]learface*")
                       if p.suffix.lower() in (".ttf", ".otf"))
    return clearface + [
        "/usr/share/fonts/opentype/urw-base35/URWBookman-Demi.otf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
        "fonts/Courier-Bold.ttf",
    ]

# Sampled from an off-air capture of the real ident — the bands are muted
# broadcast colours, not full-saturation primaries.
_RAINBOW = [
    (160, 16, 16),    # deep red
    (210, 105, 22),   # burnt orange
    (212, 160, 16),   # gold
    (98, 168, 50),    # apple green
    (59, 120, 184),   # steel blue
    (124, 62, 200),   # violet
]

_INK = (225, 225, 225)  # ticks/hands/wordmark: slightly off-white, as broadcast

_FADE_SECONDS = 0.4


def _bar_polygon(cx: float, cy: float, angle_deg: float, r_inner: float, r_outer: float,
                 width_px: float) -> list:
    """Corner points of a straight bar from r_inner to r_outer at angle_deg
    (0 = 12 o'clock, clockwise), width_px wide — used for both the hour
    ticks and the clock hands."""
    rad = math.radians(angle_deg - 90)
    dx, dy = math.cos(rad), math.sin(rad)
    px, py = -dy, dx  # perpendicular unit vector, for the bar's width
    x1, y1 = cx + r_inner * dx, cy + r_inner * dy
    x2, y2 = cx + r_outer * dx, cy + r_outer * dy
    hw = width_px / 2
    return [
        (x1 + px * hw, y1 + py * hw), (x2 + px * hw, y2 + py * hw),
        (x2 - px * hw, y2 - py * hw), (x1 - px * hw, y1 - py * hw),
    ]


def _hand(draw, cx: float, cy: float, angle_deg: float, r_tail: float, r_tip: float,
          width_px: float, fill) -> None:
    """A clock hand: straight bar with rounded caps at both ends (the real
    ident's hands have visibly rounded tips)."""
    draw.polygon(_bar_polygon(cx, cy, angle_deg, r_tail, r_tip, width_px), fill=fill)
    rad = math.radians(angle_deg - 90)
    hw = width_px / 2
    for r in (r_tail, r_tip):
        x, y = cx + r * math.cos(rad), cy + r * math.sin(rad)
        draw.ellipse([x - hw, y - hw, x + hw, y + hw], fill=fill)


def _draw_ticks(draw, cx: float, cy: float, radius: float, fill) -> None:
    """The 12 hour markers — static from frame to frame (unlike the hands),
    so this is drawn once onto the cached background rather than redrawn
    for every second: a long bold marker at 12, wider markers at 3 and 9,
    plain ticks elsewhere."""
    for h in range(12):
        if h == 0:
            r_in, r_out, w = radius * 0.55, radius * 0.84, radius * 0.10
        elif h in (3, 9):
            r_in, r_out, w = radius * 0.63, radius * 0.84, radius * 0.105
        else:
            r_in, r_out, w = radius * 0.63, radius * 0.84, radius * 0.065
        draw.polygon(_bar_polygon(cx, cy, h * 30, r_in, r_out, w), fill=fill)


def _draw_hands(draw, cx: float, cy: float, radius: float,
                hour: int, minute: int, second: int, fill, show_seconds: bool = True) -> None:
    """Hour/minute/second hands and the centre hub — the only parts of the
    face that actually change second to second. `show_seconds=False` skips
    the second hand entirely — used by render_clock_still for the Control
    Desk's still-per-minute mode, where there's no ticking hand to draw in
    the first place (see that function's docstring for why)."""
    minute_angle = minute * 6
    hour_angle = (hour % 12) * 30 + minute * 0.5
    _hand(draw, cx, cy, hour_angle, 0, radius * 0.52, radius * 0.075, fill)
    _hand(draw, cx, cy, minute_angle, 0, radius * 0.80, radius * 0.06, fill)
    if show_seconds:
        second_angle = second * 6
        # Second hand runs thin, with a counterweight tail past the hub.
        _hand(draw, cx, cy, second_angle, -radius * 0.18, radius * 0.88, radius * 0.018, fill)
    hub_r = radius * 0.06
    draw.ellipse([cx - hub_r, cy - hub_r, cx + hub_r, cy + hub_r], fill=fill)


# Supersample factor for anti-aliasing (PIL's polygon/ellipse rendering has
# none of its own — the jagged edges this smooths out are what made earlier
# versions look home-made rather than broadcast). 2x rather than 3x: with a
# clock ident potentially rendering dozens of frames per chunk to keep a
# Control Desk hold ticking live (see controller.py's _keep_clock_live), the
# final LANCZOS downsample is the single biggest per-frame cost, and it
# scales with supersampled pixel count — 2x cuts that cost by ~2.25x versus
# 3x for a difference that doesn't read at broadcast viewing distance.
_SUPERSAMPLE = 2


def _build_static_background(w: int, h: int, branded: bool = True):
    """Everything in the ident that DOESN'T change second to second —
    background, (branded only) rainbow stripes + the station wordmark, the
    clock-face cutout, the 12 hour ticks — rendered once per chunk and reused
    as the base every frame draws its hands onto, rather than redrawing all of
    that from scratch for every single second (see _render_clock_frames).
    Returns (background_image, cx, cy, radius).

    `branded=False` — a plain, unbranded analogue face (no rainbow stripes, no
    wordmark), the generic out-of-the-box clock. The branded ETV treatment is
    preserved and still selectable; it's just no longer the default (#13)."""
    from PIL import Image, ImageDraw, ImageFont

    bg = (16, 16, 16)  # a touch of lift off pure black, matches the real ident
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)

    # Centre the face in-frame when there's no wordmark below it to balance.
    cx, cy = w / 2, (h * 0.42 if branded else h * 0.5)
    radius = h * 0.28

    if branded:
        # Rainbow stripes flanking the clock: thin bands with black gaps
        # roughly half a band tall, the whole block spanning only the middle
        # ~90% of the clock's radius (not its full diameter), punched through
        # by the face.
        band_h = radius * 0.105
        band_gap = radius * 0.052
        n = len(_RAINBOW)
        block_h = n * band_h + (n - 1) * band_gap
        y = cy - block_h / 2
        for color in _RAINBOW:
            draw.rectangle([0, y, w, y + band_h], fill=color)
            y += band_h + band_gap

    # Clock face: blends into the background/stripe gaps (no visible disc,
    # same as the reference — only the ticks and hands read as "the clock").
    draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=bg)

    _draw_ticks(draw, cx, cy, radius, fill=_INK)

    if branded:
        tag = station_identity.short()
        font = None
        for path in _wordmark_font_paths():
            if Path(path).exists():
                font = ImageFont.truetype(path, int(h * 0.155))
                break
        if font is None:
            font = ImageFont.load_default()
        draw.text((cx, cy + radius + h * 0.105), tag, font=font, fill=_INK, anchor="mm")

    return img, cx, cy, radius


def _render_clock_frames(frame_dir: Path, start_dt: datetime, n_frames: int,
                         branded: bool = True, show_seconds: bool = True,
                         template_id: Optional[str] = None) -> None:
    """Render `n_frames` stills, one per second starting at `start_dt`, named
    for ffmpeg's image2 pattern. Fed into the encoder at 1fps input / FPS
    output (see build_clock_ident) so each still holds for exactly one real
    second before the next — the second hand visibly ticks forward rather
    than staying frozen for the ident's whole time on screen.

    The static background (stripes/ticks/wordmark) is built ONCE and reused
    — only the hands are drawn fresh per frame — since that background is
    identical for every second in the chunk; see _build_static_background."""
    frame_dir.mkdir(parents=True, exist_ok=True)
    paint = frame_painter(branded=branded, show_seconds=show_seconds, template_id=template_id)
    for i in range(n_frames):
        frame = paint(start_dt + timedelta(seconds=i)).convert("RGB")
        if frame.size != (WIDTH, HEIGHT):
            frame = frame.resize((WIDTH, HEIGHT))
        frame.save(frame_dir / f"frame_{i:03d}.png")


def frame_painter(branded: bool = True, show_seconds: bool = True,
                  template_id: Optional[str] = None):
    """A function dt -> full-resolution PIL image of the clock at `dt`.

    `template_id` names a Producer design to draw instead of the built-in face
    — a channel's own clock (a template tagged "clock"), which is what the
    operator means by marking a design to replace the standard one. Falls back
    to the built-in face if the design has gone. The built-in background is
    drawn once and only the hands per call (see _build_static_background)."""
    from PIL import Image, ImageDraw
    if template_id:
        import producer
        tpl = next((t for t in producer._load_registry() if t.get("id") == template_id), None)
        if tpl:
            bg_spec = tpl.get("background") or {}
            elements = tpl.get("elements") or []
            station = producer._station_name()
            # Only the clock changes second to second. Everything else (the
            # background, a logo, text) is drawn ONCE, and each frame is that
            # base plus the clock — the whole design per frame was 0.86s on the
            # 1992 Clock (its logo), so a 3-minute reel took 6 minutes with the
            # station busy and missed its junction (2026-12-13 16:39). An
            # element drawn AFTER a clock that overlaps it stays per-frame, so
            # what is on top stays on top.
            clocks = [e for e in elements if e.get("type") == "clock"]
            boxes = [producer._box(c) for c in clocks]

            def _overlaps(el):
                x0, y0, x1, y1 = producer._box(el)
                return any(x0 < bx1 and bx0 < x1 and y0 < by1 and by0 < y1
                           for bx0, by0, bx1, by1 in boxes)
            static, live, seen_clock = [], [], False
            for el in elements:
                if el.get("type") == "clock":
                    seen_clock = True
                    live.append(el)
                elif seen_clock and _overlaps(el):
                    live.append(el)
                else:
                    static.append(el)
            base_ctx = {"station_name": station, "clock_dt": datetime.now(),
                        "clock_show_seconds": bool(show_seconds)}
            base = producer._render_frame(bg_spec, static, context=base_ctx, layout=elements).convert("RGB")
            cheap = all(e.get("type") == "clock" for e in live)

            def paint_design(dt):
                ctx = {"station_name": station, "clock_dt": dt,
                       "clock_show_seconds": bool(show_seconds)}
                if not cheap:
                    return producer._render_frame(bg_spec, elements, context=ctx)
                frame = base.copy()
                draw = ImageDraw.Draw(frame)
                for el in live:
                    producer._draw_clock_element(draw, el, context=ctx)
                return frame
            return paint_design
        logger.warning("Clock design %s not found — using the built-in face", template_id)
    w, h = WIDTH * _SUPERSAMPLE, HEIGHT * _SUPERSAMPLE
    background, cx, cy, radius = _build_static_background(w, h, branded=branded)

    def paint(dt):
        frame = background.copy()
        draw = ImageDraw.Draw(frame)
        _draw_hands(draw, cx, cy, radius, dt.hour, dt.minute, dt.second, fill=_INK,
                    show_seconds=show_seconds)
        return frame.resize((WIDTH, HEIGHT), Image.LANCZOS)
    return paint


def render_clock_still(dt: Optional[datetime] = None, show_seconds: bool = True,
                       branded: bool = True):
    """One rendered clock frame (a plain PIL Image, full resolution) for
    `dt` (defaults to now) — the same face/hands drawing
    _render_clock_frames uses per-second, exposed standalone for the
    Control Desk's "no ticking seconds" mode: render ONE still per MINUTE
    rather than a per-second video chunk.

    Why this is worth having as its own path rather than just requesting a
    1-frame `build_clock_ident`: a still costs roughly the same ~1-2s to
    render regardless of what it's showing, but a MINUTE gives ~58s of
    margin to prepare the next one — nowhere near the render-speed ceiling
    that makes a ticking video chunk unable to stay live-extended forever
    on this hardware (see build_clock_ident's docstring: ~1.2s of compute
    per second of FOOTAGE, which is a per-second-of-video cost a still
    never pays). So unlike the ticking mode, this one genuinely never
    drifts, repeats, or needs to catch up — see direct_playout.py's
    DirectPlayout._keep_clock_still_live."""
    from PIL import Image, ImageDraw
    dt = dt or datetime.now()
    w, h = WIDTH * _SUPERSAMPLE, HEIGHT * _SUPERSAMPLE
    background, cx, cy, radius = _build_static_background(w, h, branded=branded)
    frame = background.copy()
    draw = ImageDraw.Draw(frame)
    _draw_hands(draw, cx, cy, radius, dt.hour, dt.minute, dt.second, fill=_INK, show_seconds=show_seconds)
    return frame.resize((WIDTH, HEIGHT), Image.LANCZOS)


def build_clock_ident(cache_root: Path, hold_seconds: float = 6.0,
                      channel_short: Optional[str] = None,
                      voiceover_audio: Optional[Path] = None,
                      voiceover_duck_db: float = -18.0,
                      voiceover_start_offset: float = _FADE_SECONDS,
                      start_dt: Optional[datetime] = None,
                      fade_in: bool = True, fade_out: bool = True,
                      branded: bool = True, show_seconds: bool = True,
                      template_id: Optional[str] = None) -> Optional[AssetManifest]:
    """The ETV clock ident, hands ticking forward second-by-second for the
    whole `hold_seconds` it's held on screen, with the same fade-to/from-
    black beat as the other generated cards.

    `start_dt` is the real wall-clock moment the FIRST tick should show —
    defaults to `datetime.now()` (the ordinary "build it for right now"
    case: the closedown junction, and the Control Desk's very first chunk).

    Pass it explicitly when this chunk is being built AHEAD of when it'll
    actually be spliced in — see controller.py's `_keep_clock_live`, which
    keeps a held clock ticking continuously by building successive chunks
    in the background before the current one runs out. Each chunk takes
    real seconds to render, so a background chunk built with the DEFAULT
    (`datetime.now()` at build time) would show a time several seconds
    behind whatever's actually on screen the moment it gets appended and
    starts playing — the second hand would visibly jump BACKWARDS by
    roughly that render lead time at every chunk boundary. Passing the
    INTENDED on-screen start time (hold's start + however much has already
    been appended) keeps every chunk picking up exactly where the last one
    left off, however long it took to build.

    Always rebuilt fresh — unlike the old single-frame version there's no
    minute-bucket cache to reuse, since a few frames costs next to nothing
    to render and a stale cached render would show the second hand ticking
    from the WRONG start time. Previous renders are cleared on every call
    so this directory doesn't grow without bound.

    `voiceover_audio`, if given, is mixed onto the clock's own (silent)
    track by `normalize_asset` — used by the Control Desk / ad-hoc
    voice-over generator's "ETV Clock" graphic option (see
    continuity_voice.build_continuity_asset). Caller is responsible for
    sizing `hold_seconds` to comfortably cover the voice-over's length;
    this function doesn't know how long the audio runs.

    `fade_in`/`fade_out` control the cut-to-black beat at each end — off by
    default for neither, but a HELD clock's background-built continuation
    chunks (see controller.py's `_keep_clock_live`) should pass both False:
    the whole point of a continuous held clock is that it never visibly
    cuts internally, so fading to black and back up again at every ~20s
    chunk boundary would read as a repeating stutter even once the ticking
    itself is seamless. Only the very first chunk (the moment the operator
    actually cuts to the clock) fades in; nothing fades out until whatever
    replaces it cuts away on its own.
    """
    now = start_dt or datetime.now()
    key = now.strftime("%H%M%S")
    _CLOCK_DIR.mkdir(parents=True, exist_ok=True)
    frame_dir = _CLOCK_DIR / f"frames_{key}"
    raw = _CLOCK_DIR / f"clock_{key}.mp4"

    for stale in (list(_CLOCK_DIR.glob("clock_*.mp4")) + list(_CLOCK_DIR.glob("clock_*.png"))
                 + list(_CLOCK_DIR.glob("frames_*"))):
        if stale.name in (raw.name, frame_dir.name):
            continue
        shutil.rmtree(stale, ignore_errors=True) if stale.is_dir() else stale.unlink(missing_ok=True)

    # One frame per second still (keeps the minute hand accurate if the hold
    # crosses a minute), but with show_seconds=False the second hand is simply
    # omitted so the face reads as a static clock rather than ticking.
    n_frames = max(1, math.ceil(hold_seconds))
    try:
        _render_clock_frames(frame_dir, now, n_frames, branded=branded, show_seconds=show_seconds,
                             template_id=template_id)
    except Exception as e:  # noqa: BLE001
        logger.error("Clock ident render failed: %s", e)
        shutil.rmtree(frame_dir, ignore_errors=True)
        return None

    # Finish the fade a frame before the clip ends, not exactly on it — see
    # playout/fades.py.
    from playout.fades import fade_out_window
    fade_out_start, fade_out_dur = fade_out_window(hold_seconds, _FADE_SECONDS)
    fades = []
    if fade_in:
        fades.append(f"fade=t=in:st=0:d={_FADE_SECONDS}:color=black")
    if fade_out:
        fades.append(f"fade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.3f}:color=black")
    vf = ",".join(fades) if fades else "null"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-framerate", "1", "-i", str(frame_dir / "frame_%03d.png"),
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", str(hold_seconds),
        "-vf", vf, "-r", str(FPS), "-pix_fmt", "yuv420p", *COLOR_ARGS,
        # "ultrafast" over the pipeline's usual "veryfast": this is flat
        # synthetic graphics (huge solid-colour areas, only thin hands
        # moving) where slower presets buy compression efficiency that
        # barely matters here, and the encode is squarely on the critical
        # path for keeping a held clock ticking live — see controller.py's
        # _keep_clock_live, which has to build each ~20s chunk well before
        # the last one runs out. ~38% faster in practice (measured: 7.1s ->
        # 4.4s for a 20s/500-frame chunk on a Pi 5).
        "-c:v", "libx264", "-preset", "ultrafast",
        # Without an explicit GOP, libx264 defaults to a keyframe every 250
        # frames (10s at FPS=25) — since normalize_asset stream-COPIES this
        # (already H.264) straight into HLS segments, it can only cut at
        # keyframes, so a 20s clock chunk came out as just 2 real ~10s
        # segments instead of ~10 segments at SEGMENT_SECONDS each. That
        # coarse, GOP-constrained segmentation is what broke the Control
        # Desk hold's chunk-append math (Channel.extend_hold/hold_token) —
        # segment/discontinuity boundaries didn't land where the rest of the
        # playout engine assumes, causing an audible/visible glitch roughly
        # once a segment's worth of playback in. Force a keyframe every
        # SEGMENT_SECONDS, same as every other re-encoded asset in the
        # pipeline (see asset_pipeline.py's own GOP/force_key_frames use).
        "-g", str(GOP), "-keyint_min", str(GOP), "-sc_threshold", "0",
        "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
        "-c:a", "aac", "-b:a", "128k", "-shortest",
        str(raw),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    shutil.rmtree(frame_dir, ignore_errors=True)  # only needed for the encode above
    if result.returncode != 0:
        logger.error("Clock ident video render failed: %s", result.stderr.strip())
        return None

    return normalize_asset(raw, "clock_ident", cache_root, title=station_identity.name(), channel_short=channel_short,
                           voiceover_audio=voiceover_audio, voiceover_duck_db=voiceover_duck_db,
                           voiceover_start_offset=voiceover_start_offset if voiceover_audio else 0.0)
