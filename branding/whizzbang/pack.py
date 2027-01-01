"""What Whizzbang puts on a channel: its designs, its sequences, its settings."""
from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any, Dict, List

from .. import kit
from . import art
from .film import scene

NAME, KIND = art.NAME, art.KIND
LABEL, SHORT, TEXT = "Whizzbang", "Whizzbang", "WHIZZTEXT"
TEXT_LOOK, TEXT_SET = "playtime", "children"      # its teletext: the design (teletext_looks.py), and the pages to begin with
ABOUT = "Children's programmes: a computer game from 1985 with a raspberry at the controls, and the bleeps to go with it. A made-up station, free to use."
GENRE = "Children's programmes"
FILMS = kit.TITLES
STAR = "whizzbang"                              # its own version of PiDiffusion's star (badge.py)
MUSIC = ("startup",)
FORMAT = "whizzbang-format"                 # its hours, adverts and mix of programmes (config/presets)
RULES = {"promo_reels_look": "whizzbang"}
ANNOUNCER = {"voice": "bm_fable", "speaking_rate": 1.1, "style": {"pitch": 4, "jumpy": 8}}     # the silly one


def pictures(folder: Path, name: str = NAME, kind: str = KIND) -> Dict[str, Path]:
    return kit.pictures(art, folder, name, kind, scene)


def designs(files: Dict[str, str]) -> List[Dict[str, Any]]:
    return kit.designs(files, *map(kit._hex, (art.PALE, art.GOLD, art.SECOND, art.DARK)), "fonts/PressStart2P-Regular.ttf", "fonts/VT323-Regular.ttf", shade=0.62,
                       face="digital", stroke="blocks", head=0.62, body=1.25)


sequences = partial(kit.sequences, weather=False)       # nor is there any in its teletext
