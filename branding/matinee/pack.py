"""What Matinee puts on a channel: its designs, its sequences, its settings."""
from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any, Dict, List

from .. import kit
from . import art
from .film import scene

NAME, KIND = art.NAME, art.KIND
LABEL, SHORT, TEXT = "Matinee", "Matinee", "MATINEETEXT"
TEXT_LOOK, TEXT_SET = "picturehouse", "films"      # its teletext: the design (teletext_looks.py), and the pages to begin with
ABOUT = "Films all day: the back row of a picture house, with an odd lot in front of you and a countdown to the picture. A made-up station, free to use."
GENRE = "Films day and night"
FILMS = kit.TITLES
STAR = "matinee"                              # its own version of PiDiffusion's star (badge.py)
MUSIC = ("startup",)
FORMAT = "matinee-format"                 # its hours, adverts and mix of programmes (config/presets)
RULES = {"promo_reels_look": "matinee"}


def pictures(folder: Path, name: str = NAME, kind: str = KIND) -> Dict[str, Path]:
    return kit.pictures(art, folder, name, kind, scene)


def designs(files: Dict[str, str]) -> List[Dict[str, Any]]:
    return kit.designs(files, *map(kit._hex, (art.PALE, art.GOLD, art.SECOND, art.DARK)), "fonts/BebasNeue-Regular.ttf", "fonts/BarlowSemiCondensed-Medium.ttf", shade=0.55,
                       face="roman", stroke="film", middle=True, head=1.25)


sequences = partial(kit.sequences, weather=False)       # nor is there any in its teletext
