"""Spoken continuity announcements — the "Coming up next on Television
South..." / "We continue with..." / "That's all for tonight" voiceover.

Uses voiceover_config.resolve_voice_audio (the configured TTS voice, or a
user-uploaded custom recording for this slot if one's been set) to get the
speech audio, then shows it over a chosen graphic ("card" — a plain branded
caption card, the default; "clock" — the ticking ETV clock; "ident" — a
random branded ident/station id from the Library) held for the speech's
length, normalized/cached/stitched like any other asset.

This is the path used by the Control Desk's ad-hoc voice-over generator (see
app.py's /api/voiceover/generate & /insert) and, with graphic="card", by the
junction system's own "continuity" step as a fallback for when there's no
ident/promo to speak over — see advert_planner.py's build_break/
build_closedown, which prefer mixing the same audio directly onto an ident or
promo via asset_pipeline.normalize_asset's voiceover_audio param when one's
available.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Optional

import station_identity
from voiceover_config import resolve_voice_audio
from .asset_pipeline import COLOR_ARGS, AssetManifest, WIDTH, HEIGHT, FPS, normalize_asset, probe_duration
from .testcard import _plain

logger = logging.getLogger(__name__)

_CARD_DIR = Path("graphics/continuity")

# How much longer than the speech a chosen graphic is held — a beat of quiet
# picture at the end reads better than the voice cutting off right as the
# clip ends, and the ident/clock's own end-fade needs somewhere to happen.
_TAIL_PAD_SECONDS = 1.0
# Same beat as title_card.py's cards — the "card" graphic below bakes its own
# fade into the raw clip (it never reaches normalize_asset's voiceover_audio
# path, since the voice is already mixed in at render time), so it needs its
# own copy of this constant rather than reusing asset_pipeline's.
_CARD_FADE_SECONDS = 0.4


def _card_key(text: str, slot_key: str) -> str:
    import hashlib
    return hashlib.md5(f"{slot_key}|{text}".encode()).hexdigest()


def build_continuity_asset(text: str, cache_root: Path, channel_short: Optional[str] = None,
                           slot_key: str = "transition", graphic: str = "card",
                           scanner=None) -> Optional[AssetManifest]:
    """Synthesize `text` (or use a custom recording uploaded for `slot_key`)
    and return it as a normalized, playable asset, held for the duration of
    the speech, shown over `graphic`:
        "card"  - plain branded caption card (default)
        "clock" - the ticking ETV clock ident
        "ident" - a random branded ident/station id (needs `scanner`)
    Falls back to "card" if "ident" is requested without a scanner, or no
    ident is available in the Library. Cached by text (and, for "card",
    slot_key), so the same line is only ever generated once per graphic.
    """
    audio_path = resolve_voice_audio(text, slot_key)
    if not audio_path:
        logger.warning("Continuity voice unavailable, skipping: %r", text)
        return None

    duration = probe_duration(audio_path)
    if not duration or duration <= 0:
        logger.warning("Could not determine continuity audio duration for: %r", text)
        return None

    if graphic == "clock":
        from .clock_ident import build_clock_ident
        m = build_clock_ident(cache_root, hold_seconds=duration + _TAIL_PAD_SECONDS,
                              channel_short=channel_short, voiceover_audio=audio_path)
        if m:
            return m
        logger.warning("Clock graphic unavailable for voice-over %r; falling back to caption card", text)

    elif graphic == "ident":
        if scanner is None:
            logger.warning("Ident graphic requested without a scanner; falling back to caption card")
        else:
            item = scanner.get_random_from_source("idents")
            if item:
                from .advert_planner import _voiceover_cue
                m = normalize_asset(Path(item["path"]), "ident", cache_root, title=station_identity.name(),
                                    channel_short=channel_short, voiceover_audio=audio_path,
                                    voiceover_start_offset=_voiceover_cue(scanner, item["path"]))
                if m:
                    return m
            logger.warning("No ident available for voice-over %r; falling back to caption card", text)

    _CARD_DIR.mkdir(parents=True, exist_ok=True)
    safe_key = _card_key(text, slot_key)
    raw = _CARD_DIR / f"{safe_key}.mp4"

    if not raw.exists():
        card_text = text if len(text) <= 60 else text[:57] + "..."
        card_file = _CARD_DIR / f"{safe_key}.txt"
        card_file.write_text(card_text)
        # Held for the speech's length PLUS the same tail pad + fade-out beat
        # the clock/ident graphics already get — previously this card cut
        # hard to black the instant the voice stopped, no pad, no fade.
        total_dur = duration + _TAIL_PAD_SECONDS
        # Finish the fade a frame before the clip ends, not exactly on it —
        # see playout/fades.py.
        from playout.fades import fade_out_window
        fade_out_start, fade_out_dur = fade_out_window(total_dur, _CARD_FADE_SECONDS)
        vf = (
            f"drawtext=fontfile=fonts/Courier-Bold.ttf:textfile={card_file.resolve()}:"
            f"fontcolor=white:fontsize={int(HEIGHT*0.045)}:"
            f"x=(w-text_w)/2:y=(h*0.72):line_spacing=6:"
            f"box=1:boxcolor=black@0.4:boxborderw=12,"
            f"drawtext=fontfile=fonts/Courier-Bold.ttf:expansion=none:text='{_plain(station_identity.name().upper())}':"
            f"fontcolor=white@0.9:fontsize={int(HEIGHT*0.08)}:"
            f"x=(w-text_w)/2:y=(h-text_h)/2-40,"
            f"fade=t=in:st=0:d={_CARD_FADE_SECONDS}:color=black,"
            f"fade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.3f}:color=black"
        )
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=0x0a1420:size={WIDTH}x{HEIGHT}:rate={FPS}:duration={total_dur}",
            "-i", str(audio_path),
            "-vf", vf, "-t", str(total_dur),
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
            "-c:a", "aac", "-b:a", "128k",
            str(raw),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            logger.error("Continuity card render failed: %s", result.stderr.strip())
            return None

    return normalize_asset(raw, "continuity", cache_root, title=text[:40], channel_short=channel_short)
