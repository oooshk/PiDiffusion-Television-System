"""Coming-up-next announcement — a branded ETV promo card (poster image +
programme title) with a spoken introduction mixed onto its own audio track,
shown after an ident that leads into a new programme. This is the visual half
of the continuity moment; `continuity_voice.py` handles the spoken-only "we
continue with..." links used mid-programme.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from voiceover_config import resolve_voice_audio
from .asset_pipeline import AssetManifest, probe_duration
from .continuity_script import coming_up_next_line
from .title_card import build_title_card

logger = logging.getLogger(__name__)


def build_coming_up_next(
    title: str,
    time_str: str,
    cache_root: Path,
    after_title: Optional[str] = None,
    image_path: Optional[str] = None,
    channel_short: Optional[str] = None,
    hold_seconds: float = 3.5,
    speak: bool = True,
) -> Optional[AssetManifest]:
    """A branded "coming up next" promo card: the programme's poster (if one
    could be resolved) and title, held long enough for the spoken
    introduction to finish. The spoken line is picked at random from several
    natural phrasings (continuity_script.coming_up_next_line) rather than one
    fixed sentence, so the same upcoming programme doesn't always get
    rendered identically — each individual phrase is still cached by its own
    text, so repeats of the SAME phrase are instant, but expect several
    distinct renders to accumulate for a popular programme over time."""
    # Round the PRINTED time to match the spoken one. natural_time_phrase
    # already rounds what the announcer says (see continuity_script), so
    # without this the card would read "4.52" under a voice saying "four
    # fifty" — the one mismatch that looks worse than an odd minute ever did.
    # Both are no-ops unless round_on_air_times is on.
    try:
        import listing_times
        time_str = listing_times.round_for_air(time_str)
    except Exception:  # noqa: BLE001 — never lose the card to a setting
        pass

    audio_path = None
    duration = hold_seconds
    if speak:
        # Written by the LLM when one's available and quick (see
        # advert_planner._written_line — time-boxed, since this card can be
        # built moments before it airs), else the fixed phrasing.
        from .advert_planner import _written_line
        text = _written_line("coming_up_next", {"title": title, "time_str": time_str},
                             lambda: coming_up_next_line(title, after_title, time_str))
        try:
            audio_path = resolve_voice_audio(text, "coming_up_next")
        except Exception as e:  # noqa: BLE001 — a TTS failure must not cost us the card itself
            logger.warning("Coming-up-next voiceover failed (%s); card will be silent", e)
            audio_path = None
        if audio_path:
            dur = probe_duration(audio_path)
            if dur and dur > 0:
                duration = max(hold_seconds, dur + 0.75)

    subheading = f"Then: {after_title[:40]}" if after_title else ""

    # A user-designated Producer "promo" template takes priority — its
    # {title}/{subheading}/{time}/{after_title} tokens and any "poster"-
    # sourced image zone are filled with this call's own values. Falls back
    # to the built-in title_card.py layout when nothing's been designated.
    import producer
    custom = producer.render_for_context(
        "promo", {"title": title, "subheading": subheading, "time": time_str, "after_title": after_title or "",
                 "image_path": image_path},
        cache_root, hold_seconds=duration, voiceover_audio=audio_path, channel_short=channel_short)
    if custom:
        return custom

    return build_title_card(
        "promo", cache_root,
        heading=title[:60],
        subheading=subheading,
        image_path=image_path,
        hold_seconds=duration,
        channel_short=channel_short,
        voiceover_audio=audio_path,
    )
