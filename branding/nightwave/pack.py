"""What Nightwave puts on a channel: its designs, its sequences, its settings."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from .. import kit
from . import art

NAME, KIND = art.NAME, art.KIND
LABEL, SHORT, TEXT = "Nightwave", "Nightwave", "NIGHTTEXT"
TEXT_LOOK, TEXT_SET = "smallhours", "late"      # its teletext: the design (teletext_looks.py), and the pages to begin with
ABOUT = "Science fiction, cult programmes and late nights: a striped sun over a neon plain, and synthesisers. A made-up station, free to use."
GENRE = "Sci-fi, cult and late nights"
FILMS = kit.TITLES
STAR = "nightwave"                              # its own version of PiDiffusion's star (badge.py)
MUSIC = ("startup",)
FORMAT = "nightwave-format"               # its hours, adverts and mix of programmes (config/presets)
RULES = {"promo_reels_look": "nightwave"}


def pictures(folder: Path, name: str = NAME, kind: str = KIND) -> Dict[str, Path]:
    return kit.pictures(art, folder, name, kind)


def designs(files: Dict[str, str]) -> List[Dict[str, Any]]:
    return kit.designs(files, *map(kit._hex, (art.PALE, art.GOLD, art.SECOND, art.DARK)), "fonts/RussoOne-Regular.ttf", "fonts/TitilliumWeb-SemiBold.ttf", shade=0.55,
                       face="minutes")


sequences = kit.sequences
