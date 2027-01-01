"""Coming up later this evening..." promo — a branded ETV round-up card
listing the next few scheduled programmes (not just the very next one — that
single-next-show line is spoken over the return ident itself, see
advert_planner.build_programme_junction), with a spoken introduction mixed
onto its own audio track. Shown ahead of end-of-programme junctions (see
schedule_builder.insert_evening_promo), only during the evening window
configured in config/advert_rules.json.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import List, Optional, Tuple

from voiceover_config import resolve_voice_audio
from .asset_pipeline import AssetManifest, probe_duration
from .continuity_script import evening_promo_line
from .title_card import build_evening_promo_card

logger = logging.getLogger(__name__)


def build_evening_promo(
    programmes: List[Tuple[str, str]],
    cache_root: Path,
    channel_short: Optional[str] = None,
    hold_seconds: float = 6.0,
    speak: bool = True,
) -> Optional[AssetManifest]:
    """`programmes` is an ordered list of (title, "HH:MM") pairs for the next
    2-4 scheduled programmes. `hold_seconds` is a floor — if the spoken
    round-up runs longer, the card is held for however long that takes."""
    audio_path = None
    duration = hold_seconds
    if speak and programmes:
        # The round-up names several programmes and their times, which no single
        # prompt covers — and getting one of those times wrong is exactly what
        # the guard in llm_script exists to stop. The fixed builder composes it
        # from the real (title, time) pairs, so it stays the source here.
        text = evening_promo_line(programmes)
        try:
            audio_path = resolve_voice_audio(text, "evening_promo")
        except Exception as e:  # noqa: BLE001 — a TTS failure must not cost us the card itself
            logger.warning("Evening-promo voiceover failed (%s); card will be silent", e)
            audio_path = None
        if audio_path:
            dur = probe_duration(audio_path)
            if dur and dur > 0:
                duration = max(hold_seconds, dur + 0.75)

    return build_evening_promo_card(
        programmes, cache_root, hold_seconds=duration,
        channel_short=channel_short, voiceover_audio=audio_path,
    )
