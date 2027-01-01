"""What Limelight puts on a channel: its designs, its sequences, its settings."""
from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any, Dict, List

from .. import kit
from . import art
from .film import scene

NAME, KIND = art.NAME, art.KIND
LABEL, SHORT, TEXT = "Limelight", "Limelight", "LIMETEXT"
TEXT_LOOK, TEXT_SET = "variety", "entertainment"      # its teletext: the design (teletext_looks.py), and the pages to begin with
ABOUT = "Comedy, quizzes and variety: a wall of lamps, a name in lights, a bow tie that cannot keep still and a big brass band. A made-up station, free to use."
GENRE = "Comedy, quizzes and variety"
FILMS = kit.TITLES
STAR = "limelight"                              # its own version of PiDiffusion's star (badge.py)
MUSIC = ("startup",)
FORMAT = "limelight-format"                 # its hours, adverts and mix of programmes (config/presets)
RULES = {"promo_reels_look": "limelight"}


def pictures(folder: Path, name: str = NAME, kind: str = KIND) -> Dict[str, Path]:
    return kit.pictures(art, folder, name, kind, scene)


def designs(files: Dict[str, str]) -> List[Dict[str, Any]]:
    return kit.designs(files, *map(kit._hex, (art.PALE, art.GOLD, art.SECOND, art.DARK)), "fonts/Righteous-Regular.ttf", "fonts/TitilliumWeb-SemiBold.ttf", shade=0.62,
                       face="dots", stroke="lamps", middle=True)


sequences = partial(kit.sequences, weather=False)       # nor is there any in its teletext
