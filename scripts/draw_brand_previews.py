"""The stills the page shows of each ready-made brand before it is put on a channel:
static/branding/<brand>/<card>.jpg, <brand>.jpg to choose it by and <brand>-icon.png, its star. Run again whenever a brand's art or cards change.

venv/bin/python scripts/draw_brand_previews.py [BRAND ...]"""
import importlib
import io
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import producer  # noqa: E402
from branding import badge, packs  # noqa: E402
from playout import promo_looks  # noqa: E402

LIST = ("9.30 Breakfast Club", "11.00 The Garden Hour", "11.30 Cartoon Time", "12.00 News at Noon", "12.30 Quiz Club",
        "1.00 Afternoon Theatre", "2.30 Home Workshop", "3.00 The Old Harbour", "3.30 Picture Puzzle")
EVENING = (("7.00", "Quiz Club"), ("8.30", "The Old Harbour"), ("10.00", "Late Film"))
DAYS = (("Friday", "Bright spells"), ("Saturday", "Showers"), ("Sunday", "Cloudy"), ("Monday", "Sunny"), ("Tuesday", "Rain"))
WORDS = {"title": "The Old Harbour", "time_12h": "8.30pm", "day": "Friday", "when": "Tonight", "listings_1_9": "\n".join(LIST),
         "outlook_heading": "The days ahead"}
for i, (t, n) in enumerate(EVENING, 1):
    WORDS.update({f"promo{i}_time": t, f"promo{i}_title": n})
for i in (4, 5):
    WORDS.update({f"promo{i}_time": " ", f"promo{i}_title": " "})
for i, (d, c) in enumerate(DAYS, 1):
    WORDS.update({f"day{i}_label": d, f"day{i}_cond": c, f"day{i}_high": f"{7 + i}°", f"day{i}_low": f"{1 + i}°"})


def draw(pack_id: str) -> None:
    pack = packs._pack(pack_id)
    out = ROOT / "static/branding" / pack_id
    out.mkdir(parents=True, exist_ok=True)

    def keep(name, im):
        im.convert("RGB").resize((640, 360), Image.LANCZOS).save(out / f"{name}.jpg", quality=84)
    with tempfile.TemporaryDirectory() as d, mock.patch.object(producer, "_station_name", lambda: pack.LABEL):
        files = {k: str(v) for k, v in pack.pictures(Path(d)).items()}
        for c in pack.designs(files):
            if c["key"] in packs.CARDS:
                # A poster comes from the programme, and there is none here.
                parts = [e for e in c["elements"] if e.get("source") != "poster"]
                keep(c["key"], Image.open(io.BytesIO(producer.render_preview_png(c["background"], parts, WORDS))))
        look = pack.RULES["promo_reels_look"]
        # The tile it is chosen by: its ident, with everything in place.
        film = importlib.import_module(f"branding.{pack_id}.film")
        film.FILMS["ident"][0](getattr(film, "SHOWN", 6.0)).convert("RGB").resize((840, 472), Image.LANCZOS).save(out.with_suffix(".jpg"), quality=86)
        badge.star(160, 1.2, of=pack.STAR).save(out.with_name(f"{pack_id}-icon.png"), optimize=True)
        keep("trailer", promo_looks._MOVES[(look, "open")](2.3, files["logo"]))


if __name__ == "__main__":
    for p in sys.argv[1:] or packs.PACKS:
        draw(p)
        print(p)
