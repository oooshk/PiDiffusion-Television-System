"""1980s-style test card for closedown — generated once, then normalized and
looped like any other asset.

The raw clip (colour bars + tone + baked-in caption) is synthesized directly
with ffmpeg's `smptebars` source, cached on disk, then run through the normal
`normalize_asset()` pipeline so it gets the same HLS segmenting/DOG treatment
as everything else. Because it's already H.264, normalize_asset copies it
(fast) unless `dog_burn_all` forces a re-encode.
"""

from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path
from typing import Optional

import station_identity
from .asset_pipeline import COLOR_ARGS, AssetManifest, WIDTH, HEIGHT, FPS, normalize_asset

logger = logging.getLogger(__name__)

_RAW_PATH = Path("graphics/testcard_source.mp4")
# The raw clip is LOOPED to fill whatever it has to cover, so its length buys
# nothing visually — but it is encoded at roughly real time on this Pi, and the
# render happens on the playout thread the first time a channel needs a card.
# At the old 300s that was measured at 4m57s of frozen station for a newly
# added channel. 30s is the same picture for a tenth of the wait, and matches
# what offline_card.py already settled on for the same reason.
_DURATION_SECONDS = 30


def _font() -> str:
    # By name rather than by asking the system for one, which not every ffmpeg can do.
    return "expansion=none:" + ("fontfile=fonts/FiraSans-Medium.ttf:" if Path("fonts/FiraSans-Medium.ttf").exists() else "")


def _plain(text: str) -> str:
    """A channel's name, safe inside drawtext's quotes: "Kid's TV" had no test card."""
    return re.sub(r"([\\:])", r"\\\1", text.replace("'", "’"))


def _raw_path_for(channel_name: str) -> Path:
    """Where this channel's bars live. Keyed by NAME, because the caption is
    burned into the video: one shared file meant the first channel to render it
    put its name on every other channel's test card — reported 2026-08-10 as
    Channel 2 showing the Channel A card."""
    slug = re.sub(r"[^a-z0-9]+", "-", (channel_name or "").lower()).strip("-")
    return _RAW_PATH if not slug else _RAW_PATH.with_name(f"testcard_source_{slug}.mp4")


def _generate_raw(channel_name: Optional[str] = None) -> Optional[Path]:
    """Render the colour-bars + tone + caption clip once per channel name.
    Idempotent. Returns the path, or None if it could not be built."""
    channel_name = channel_name or station_identity.name()
    raw = _raw_path_for(channel_name)
    if raw.exists():
        return raw
    raw.parent.mkdir(parents=True, exist_ok=True)
    caption = f"{channel_name.upper()}  -  NORMAL SERVICE WILL BE RESUMED SHORTLY"
    vf = (
        f"drawtext={_font()}text='{_plain(caption)}':fontcolor=white:fontsize={int(HEIGHT*0.035)}:"
        f"x=(w-text_w)/2:y=h-{int(HEIGHT*0.10)}:box=1:boxcolor=black@0.55:boxborderw=14"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"smptebars=size={WIDTH}x{HEIGHT}:rate={FPS}:duration={_DURATION_SECONDS}",
        "-f", "lavfi", "-i", f"sine=frequency=1000:duration={_DURATION_SECONDS}",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
        "-c:a", "aac", "-b:a", "128k", "-shortest",
        str(raw),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        logger.error("Test card generation failed: %s", result.stderr.strip())
        return None
    logger.info("Generated test card source: %s (%ds)", raw, _DURATION_SECONDS)
    return raw


# One producer test-card clip is rendered this long and looped when a test card
# needs to fill more than this — long enough that the once-per-loop reload isn't
# distracting, short enough that the first render doesn't block for minutes.
_PRODUCER_HOLD_SECONDS = 60.0


def ensure_testcard(cache_root: Path, channel_short: Optional[str] = None,
                    channel_name: Optional[str] = None,
                    context: Optional[dict] = None,
                    allow_custom: bool = True) -> Optional[AssetManifest]:
    """The normalized test card asset. A user-designed Producer "testcard"
    template takes priority (its text/image elements — see producer.py — so a
    custom ETV card with any extra text can replace the colour bars everywhere
    a test card shows); the generated SMPTE bars + tone are the fallback when
    none has been designated. `context` supplies token values for the template's
    text (e.g. a custom message).

    `allow_custom=False` skips the template and goes straight to the bars. That
    is for a channel which does not own the Producer templates and is only
    seeing them through the shared-config fallback: inheriting most settings is
    the point of that fallback, but a test card is STATION IDENTITY, and another
    station's card is simply the wrong picture. Reported 2026-08-10 — a new
    channel showing the Channel A card."""
    if allow_custom:
        try:
            import producer
            custom = producer.render_for_context(
                "testcard", context or {}, cache_root,
                hold_seconds=_PRODUCER_HOLD_SECONDS, channel_short=channel_short)
            if custom:
                return custom
        except Exception:  # noqa: BLE001 — a template render must never lose us the test card
            logger.exception("Producer test card render failed; using generated bars")
    raw = _generate_raw(channel_name)
    if raw is None:
        return None
    return normalize_asset(raw, "testcard", cache_root,
                           title="Test Card", channel_short=channel_short)


_GAP_FILLER_DIR = Path("graphics/gap_filler")


def build_gap_filler(cache_root: Path, seconds: float, channel_short: Optional[str] = None,
                      channel_name: Optional[str] = None) -> Optional[AssetManifest]:
    """A colour-bars+tone clip sized to EXACTLY `seconds` (rounded to the
    nearest whole second) — used by the scheduler to close the run-up to a
    recurring time-anchor precisely. Real ident/programme files have
    durations outside the scheduler's control; chaining several of them to
    approximate a gap either overshoots it, or — since each real file's
    duration is floored to a minimum 1 EPG-displayed minute even when its
    real length is only a few seconds (a real ident) — makes the EPG and
    actual wall-clock playback drift apart the more of them are chained. A
    synthetic clip built to the exact needed length has no such mismatch."""
    seconds = max(1, round(seconds))
    channel_name = channel_name or station_identity.name()
    # Keyed by NAME as well as length, for exactly the reason _raw_path_for
    # above gives: the caption below is BURNED INTO the video, so one file per
    # duration meant the first channel to need an N-second gap put its name on
    # every other channel's filler. The test card beside it was fixed for this
    # on 2026-08-10 and this one was missed — found 2026-08-13 while auditing
    # what a second channel actually inherits.
    slug = re.sub(r"[^a-z0-9]+", "-", (channel_name or "").lower()).strip("-")
    raw = _GAP_FILLER_DIR / (f"{seconds}s.mp4" if not slug else f"{slug}_{seconds}s.mp4")
    if not raw.exists():
        _GAP_FILLER_DIR.mkdir(parents=True, exist_ok=True)
        caption = channel_name.upper()
        vf = (
            f"drawtext={_font()}text='{_plain(caption)}':fontcolor=white:fontsize={int(HEIGHT*0.035)}:"
            f"x=(w-text_w)/2:y=h-{int(HEIGHT*0.10)}:box=1:boxcolor=black@0.55:boxborderw=14"
        )
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"smptebars=size={WIDTH}x{HEIGHT}:rate={FPS}:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=1000:duration={seconds}",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
            "-c:a", "aac", "-b:a", "128k", "-shortest",
            str(raw),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            logger.error("Gap filler generation failed: %s", result.stderr.strip())
            return None
    # kind="gap_filler", NOT "testcard" — this clip's length tracks the
    # schedule gap it's filling (can be many minutes), unlike the fixed-length
    # canonical test card, so it's excluded from CRT/DOG burn-in eligibility
    # (see asset_pipeline._CRT_ELIGIBLE) to avoid re-encoding something long.
    return normalize_asset(raw, "gap_filler", cache_root,
                           title="Please Stand By", channel_short=channel_short)
