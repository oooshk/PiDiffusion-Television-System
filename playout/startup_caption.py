"""The pre-transmission start-up caption — the holding slide the channel opens
its broadcast day on (shown while the transmitter warms up), rather than
cutting cold into the first programme. See
advert_planner.build_startup_sequence for how this composes with the ETV clock
into the full startup sequence: caption -> clock -> first programme, landing on
the first programme's scheduled start.

Generated once (like testcard.py's colour bars), then normalized/cached like
any other asset.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Optional

import station_identity
from .asset_pipeline import COLOR_ARGS, AssetManifest, WIDTH, HEIGHT, FPS, normalize_asset

logger = logging.getLogger(__name__)

_RAW_PATH = Path("graphics/startup_caption_source.mp4")
_DURATION_SECONDS = 120  # held/repeated by build_startup_sequence to fill the actual gap
# A producer "startup" template is rendered this long and looped to fill (same
# reasoning as testcard.py's producer hold — long enough that the reload
# isn't distracting, short enough the first render doesn't block for minutes).
_PRODUCER_HOLD_SECONDS = 60.0


def _generate_raw(channel_name: Optional[str] = None) -> bool:
    """Render the start-up caption clip once. A plain, formal engineering-slide
    look — dark background, a centred grid motif, channel identification —
    distinct from the closedown test card (which is explicitly a fault/"normal
    service" card, not a pre-transmission one)."""
    channel_name = channel_name or station_identity.name()
    if _RAW_PATH.exists():
        return True
    _RAW_PATH.parent.mkdir(parents=True, exist_ok=True)
    from PIL import Image, ImageDraw, ImageFont

    frame_path = _RAW_PATH.with_suffix(".png")
    img = Image.new("RGB", (WIDTH, HEIGHT), (12, 12, 14))
    draw = ImageDraw.Draw(img)

    # A plain circular grid motif — the period engineering-caption look,
    # drawn from scratch rather than reproducing any real broadcaster's or
    # authority's artwork.
    cx, cy, r = WIDTH // 2, int(HEIGHT * 0.38), int(HEIGHT * 0.22)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(200, 200, 200), width=3)
    for frac in (0.5, 0.75):
        rr = int(r * frac)
        draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], outline=(120, 120, 120), width=1)
    draw.line([cx - r, cy, cx + r, cy], fill=(120, 120, 120), width=1)
    draw.line([cx, cy - r, cx, cy + r], fill=(120, 120, 120), width=1)

    font_path = "fonts/Courier-Bold.ttf"
    has_font = Path(font_path).exists()
    f_head = ImageFont.truetype(font_path, int(HEIGHT * 0.05)) if has_font else ImageFont.load_default()
    f_sub = ImageFont.truetype(font_path, int(HEIGHT * 0.03)) if has_font else ImageFont.load_default()

    def _centred(text: str, y: int, font) -> None:
        bbox = draw.textbbox((0, 0), text, font=font)
        w = bbox[2] - bbox[0]
        draw.text(((WIDTH - w) / 2, y), text, font=font, fill=(230, 230, 230))

    _centred(f"{channel_name.upper()}", int(HEIGHT * 0.70), f_head)
    _centred("TRANSMISSION COMMENCES SHORTLY", int(HEIGHT * 0.82), f_sub)
    img.save(frame_path)

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-i", str(frame_path),
        "-f", "lavfi", "-i", f"sine=frequency=1000:duration={_DURATION_SECONDS}",
        "-t", str(_DURATION_SECONDS), "-r", str(FPS),
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
        "-c:a", "aac", "-b:a", "128k",
        str(_RAW_PATH),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    frame_path.unlink(missing_ok=True)
    if result.returncode != 0:
        logger.error("Start-up caption generation failed: %s", result.stderr.strip())
        return False
    logger.info("Generated start-up caption source: %s (%ds)", _RAW_PATH, _DURATION_SECONDS)
    return True


def ensure_startup_caption(cache_root: Path, channel_short: Optional[str] = None,
                           channel_name: Optional[str] = None,
                           context: Optional[dict] = None) -> Optional[AssetManifest]:
    """Return the normalized start-up caption asset, generating the raw clip on
    first use — same "generate once, cache forever" shape as testcard.py.

    A user-designed Producer "startup" template takes priority (its text/image
    elements replace the generated engineering slide everywhere the start-up
    caption shows — the startup sequence and the sequencer "startup_caption"
    step); the generated caption is the fallback when none has been designated.
    `context` supplies token values for the template's text."""
    try:
        import producer
        custom = producer.render_for_context(
            "startup", context or {}, cache_root,
            hold_seconds=_PRODUCER_HOLD_SECONDS, channel_short=channel_short)
        if custom:
            return custom
    except Exception:  # noqa: BLE001 — a template render must never lose us the caption
        logger.exception("Producer start-up caption render failed; using generated caption")
    if not _generate_raw(channel_name):
        return None
    return normalize_asset(_RAW_PATH, "testcard", cache_root,
                           title="Start-up caption", channel_short=channel_short)
