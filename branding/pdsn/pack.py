"""What PDSN puts on a channel: its designs, its sequences, its settings."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from .. import kit
from . import art

NAME, KIND = art.NAME, art.KIND
LABEL, SHORT, TEXT = "PDSN", "PDSN", "PDSN TEXT"
TEXT_LOOK, TEXT_SET = "bulletin", "sport"                 # its teletext: the design (teletext_looks.py), and the pages to begin with
ABOUT = "Sports news round the clock: a green globe at speed, letters on slabs and a tune with a drum roll. It gathers the sport, writes it, reads it out and puts it on the air by itself, and shares PDNN's reports. A made-up station, free to use."
GENRE = "Rolling sports news"
FILMS = kit.TITLES
STAR = "pdsn"                                   # its own version of PiDiffusion's star (badge.py)
MUSIC = ("startup",)
FORMAT = "pdsn-format"                          # its hours, adverts and its half hour of news (config/presets)
RULES = {"promo_reels_look": "pdsn", "evening_promo_enabled": False}
SCREEN = {"coming_up_aston": False}            # the news is always followed by the news


def pictures(folder: Path, name: str = NAME, kind: str = KIND) -> Dict[str, Path]:
    return kit.pictures(art, folder, name, kind)


def designs(files: Dict[str, str]) -> List[Dict[str, Any]]:
    return kit.designs(files, *map(kit._hex, (art.PALE, art.GOLD, art.SECOND, art.DARK)), "fonts/FiraSans-Bold.ttf", "fonts/TitilliumWeb-SemiBold.ttf", shade=0.5)


def sequences(files: Dict[str, str], ids: Dict[str, str]) -> List[Dict[str, Any]]:
    """As the others, but straight in and out of its breaks: nobody waits for part two of the news."""
    plain = {"type": "advert_break", "voice": "off"}
    out = kit.sequences(files, ids)
    for s in out:
        if s["use_at"] == ["break"]:
            s["steps"] = [x for x in s["steps"] if x["type"] not in ("break_end_card", "break_resume_card", "fade")]
        if s["use_at"] == ["programme_junction"]:
            s["steps"] = [plain, {"type": "ident", "pick": "one", "path": files["short"], "title": kit.TITLES["short"][0], "voice": "default"}]
    return out
