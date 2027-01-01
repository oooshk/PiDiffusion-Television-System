"""What Coast puts on a channel: its designs, its sequences, its settings."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from .. import kit
from ..badge import star
from .art import KIND, NAME, logo, sea

LABEL, SHORT, TEXT = "Coast", "Coast", "COASTTEXT"
TEXT_LOOK, TEXT_SET = "seaside", "seaside"      # its teletext: the design (teletext_looks.py), and the pages to begin with
WAS = ("Channel Coast",)                     # what it was called: its old designs give way to these
ABOUT = "Gold and blue waves over the sea at dusk, with its own music. A made-up station, free to use."
GENRE = "A bit of everything"
FILMS = kit.TITLES
STAR = "coast"                              # its own version of PiDiffusion's star (badge.py)
MUSIC = ("startup",)
FORMAT = "coast-format"                 # its hours, adverts and mix of programmes (config/presets)
RULES = {"promo_reels_look": "coast"}

_BOLD, _SEMI = "fonts/TitilliumWeb-Bold.ttf", "fonts/TitilliumWeb-SemiBold.ttf"
_PALE, _GOLD, _BLUE, _DARK = "#f6f2e4", "#faba2c", "#1e90e2", "#040a26"


def pictures(folder: Path, name: str = NAME, kind: str = KIND) -> Dict[str, Path]:
    """The logo, the mark alone, and the sea by evening and by night."""
    from PIL import Image
    folder.mkdir(parents=True, exist_ok=True)
    out = {k: folder / f"{k}.png" for k in ("logo", "mark", "sea", "night", "holder")}
    logo(1000, name=name, kind=kind).save(out["logo"])
    kit.starred(logo(700, words=False), lambda n: star(n, 1.3, of=STAR), 0.262, 0.60, 0.20).save(out["mark"])
    sea(2.0, 0.85).convert("RGB").save(out["sea"])
    sea(2.0, 0.25).convert("RGB").save(out["night"])
    held = sea(2.0, 1.0)
    big = logo(700, name=name, kind=kind)
    held.alpha_composite(big, ((held.width - big.width) // 2, 60))
    held.convert("RGB").save(out["holder"])
    return out


def designs(files: Dict[str, str]) -> List[Dict[str, Any]]:
    return kit.designs(files, _PALE, _GOLD, _BLUE, _DARK, _BOLD, _SEMI)


sequences = kit.sequences
