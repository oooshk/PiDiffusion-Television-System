"""The GENERIC holding card — used at a programme break (as the part ends,
before the break bumper, and again as the adverts finish), and — filled with a
programme's poster and title — as the promo card ahead of a new show.

Deliberately plain: black, the image centred, and the words under it. Real commercial TV
regions held on an elaborately branded caption card at these junctions, and
this file used to imitate one — navy gradient, amber double frame, cream
screen panel, station wordmark. The operator's instruction on 2026-08-13 was
the opposite, and it is the right call for a FALLBACK: "all generic
promo/test/cards should be simple, with as minimal info and design as
possible", until a station designs its own. Anything branded belongs in a
Producer template, which has a logo element and a cache key of its own.

Rendered once per distinct (kind, heading, subheading, image, design)
combination via PIL, then held as a short clip with its own fade-to/from-black
baked in — cached like any other generated asset.
"""

from __future__ import annotations

import hashlib
import logging
import re
import subprocess
from pathlib import Path
from typing import Optional

from .asset_pipeline import COLOR_ARGS, AssetManifest, WIDTH, HEIGHT, FPS, normalize_asset

logger = logging.getLogger(__name__)

_CARD_DIR = Path("graphics/title_cards")
_FONT_BOLD = "fonts/Courier-Bold.ttf"


# Black, and two weights of white. That is the whole palette: these are the
# GENERIC cards, shown until a station designs its own in Producer, and the
# operator's instruction for them is "as minimal info and design as possible".
# The navy/amber/cream house style they used to carry is gone — it was a look
# invented here rather than one any station chose.
_BLACK = (0, 0, 0)
_TEXT = (235, 235, 235)
_TEXT_DIM = (150, 150, 150)

# Bumped whenever the DRAWING above changes. The cache keys below describe a
# card's content, and a card's design lives in this file rather than in a
# template — so without this a redesign leaves every already-rendered clip
# valid for ever and the old look keeps going to air. Exactly the fault
# producer's _template_version was added for (c4e3b2b, "Redesign a card and
# the old one stops going to air"), one layer down.
_CARD_DESIGN = "plain-2026-08-13"

# Fade baked into every card's own clip — same beat as the ident/bumper fade
# elsewhere in the station (see asset_pipeline._fade_filters).
_CARD_FADE_SECONDS = 0.4


def _safe_name(*parts: str) -> str:
    joined = "_".join(p for p in parts if p)
    return re.sub(r"[^A-Za-z0-9_]+", "_", joined)[:100] or "card"


def _font(fraction: float):
    from PIL import ImageFont
    if Path(_FONT_BOLD).exists():
        return ImageFont.truetype(_FONT_BOLD, int(HEIGHT * fraction))
    return ImageFont.load_default()


def _centre_text(draw, text: str, font, top: float, fill=_TEXT) -> float:
    """Draw `text` centred across the frame with its top at `top`. Returns the
    y the next line can start at."""
    if not text:
        return top
    box = draw.textbbox((0, 0), text, font=font)
    draw.text(((WIDTH - (box[2] - box[0])) / 2, top - box[1]), text, font=font, fill=fill)
    return top + (box[3] - box[1])


def _text_h(draw, text: str, font) -> int:
    if not text:
        return 0
    box = draw.textbbox((0, 0), text, font=font)
    return box[3] - box[1]


def _fitted(image_path: Optional[str], box_w: int, box_h: int):
    """`image_path` scaled to FIT inside (box_w, box_h) whole — contained,
    never cropped — or None. A poster with its sides cut off to fill a panel is
    a design decision; showing the picture as it is, is not.

    Returns the resized image rather than pasting it, so the caller can centre
    the WHOLE composition: the block's height depends on this picture's aspect,
    and laying it out from fixed fractions left every card sitting high with a
    dead band along the bottom."""
    if not image_path or not Path(image_path).exists():
        return None
    from PIL import Image
    try:
        photo = Image.open(image_path).convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    if photo.width <= 0 or photo.height <= 0:
        return None
    scale = min(box_w / photo.width, box_h / photo.height)
    return photo.resize((max(1, int(photo.width * scale)), max(1, int(photo.height * scale))))


def _render_frame_png(out_path: Path, kind: str, heading: str, subheading: str,
                      image_path: Optional[str]) -> None:
    """Draw one static card frame: BLACK, the image centred, and the words
    under it. Nothing else.

    It used to be a navy gradient inside an amber double frame, with a cream
    'screen' panel, a caption strip and the station's name along the bottom.
    Operator's instruction, 2026-08-13, after the per-channel logo fix made the
    branding on it correct and therefore visible: "can we simply have a black
    card with the image in the centre and the title of the programme or
    whatever information is required, until we create our own... all generic
    promo/test/cards should be simple, with as minimal info and design as
    possible."

    So this draws NO station mark of any kind — no logo, no wordmark. That is
    not a loss of the branding fix earlier the same night, it is the same
    conclusion carried further: a card with no station identity on it cannot
    put the wrong station's identity on air, and it is the honest look for a
    generic fallback that exists until a real one is designed in Producer.
    Anything branded belongs in a Producer template, which has its own logo
    element and its own cache key."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (WIDTH, HEIGHT), _BLACK)
    draw = ImageDraw.Draw(img)

    font_main = _font(0.058)
    font_sub = _font(0.034)

    # Promo: the programme's title, then whatever follows it. Intermission:
    # "END OF PART 1", then the programme it belongs to. Either way it is the
    # heading and then the detail, and nothing is invented to fill space.
    primary, secondary = heading, subheading
    photo = _fitted(image_path, int(WIDTH * 0.42), int(HEIGHT * 0.44))

    gap_img = int(HEIGHT * 0.075) if photo is not None else 0
    gap_sub = int(HEIGHT * 0.035) if secondary else 0
    main_h = _text_h(draw, primary, font_main)
    sub_h = _text_h(draw, secondary, font_sub)
    total = (photo.height if photo is not None else 0) + gap_img + main_h + gap_sub + sub_h

    # Centred as ONE block, measured, so a tall poster and a bare line of text
    # both sit properly on the screen.
    y = max(int(HEIGHT * 0.06), (HEIGHT - total) // 2)
    if photo is not None:
        img.paste(photo, ((WIDTH - photo.width) // 2, y))
        y += photo.height + gap_img
    y = _centre_text(draw, primary, font_main, y)
    if secondary:
        _centre_text(draw, secondary, font_sub, y + gap_sub, fill=_TEXT_DIM)

    _CARD_DIR.mkdir(parents=True, exist_ok=True)
    img.save(out_path)


def _render_held_clip(png_path: Path, raw_path: Path, hold_seconds: float) -> bool:
    """Encode a static PNG frame into a held clip of `hold_seconds` with its
    own fade-to/from-black baked in — the shared tail end of every card
    render (build_title_card, build_evening_promo_card)."""
    # Finish the fade a frame before the clip ends, not exactly on it — see
    # playout/fades.py.
    from playout.fades import fade_out_window
    fade_out_start, fade_out_dur = fade_out_window(hold_seconds, _CARD_FADE_SECONDS)
    vf = (
        f"fade=t=in:st=0:d={_CARD_FADE_SECONDS}:color=black,"
        f"fade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.3f}:color=black"
    )
    # Read once and held, and behind the film: see producer._encode_held_clip.
    cmd = [
        "nice", "-n", "10", "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-framerate", str(FPS), "-i", str(png_path),
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", str(hold_seconds),
        "-vf", f"format=yuv420p,loop=loop=-1:size=1:start=0,{vf}", "-r", str(FPS), "-pix_fmt", "yuv420p", *COLOR_ARGS,
        "-c:v", "libx264", "-preset", "veryfast",
        "-c:a", "aac", "-b:a", "128k", "-shortest",
        str(raw_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        logger.error("Title card video render failed: %s", result.stderr.strip())
        return False
    return True


def build_title_card(
    kind: str,  # "intermission" | "promo" — picks the with-image layout (see _render_frame_png)
    cache_root: Path,
    heading: str,
    subheading: str = "",
    image_path: Optional[str] = None,
    hold_seconds: float = 3.5,
    channel_short: Optional[str] = None,
    voiceover_audio: Optional[Path] = None,
) -> Optional[AssetManifest]:
    """A branded holding card, held for `hold_seconds` with its own
    fade-to/from-black. Rendered once per distinct (heading, subheading,
    image) combination and cached — so e.g. the two "End of Part 1" cards
    either side of a break reuse the same clip.

    `voiceover_audio`, if given, is mixed onto the card's own (silent)
    audio track — e.g. the spoken "Coming up next..." introduction on a
    promo card — via the same overlay mechanism idents/promos use
    (asset_pipeline.normalize_asset's voiceover_audio param)."""
    key_src = (f"{kind}|{heading}|{subheading}|{image_path or ''}|{hold_seconds}"
               f"|{_CARD_DESIGN}")
    key = hashlib.md5(key_src.encode()).hexdigest()
    _CARD_DIR.mkdir(parents=True, exist_ok=True)
    png_path = _CARD_DIR / f"{key}.png"
    raw = _CARD_DIR / f"{key}.mp4"

    if not raw.exists():
        if not png_path.exists():
            try:
                _render_frame_png(png_path, kind, heading, subheading, image_path)
            except Exception as e:  # noqa: BLE001
                logger.error("Title card frame render failed: %s", e)
                return None
        if not _render_held_clip(png_path, raw, hold_seconds):
            return None

    return normalize_asset(raw, "title_card", cache_root, title=heading, channel_short=channel_short,
                           voiceover_audio=voiceover_audio)


def _render_evening_promo_png(out_path: Path, items: list) -> None:
    """The "coming up later" round-up: black, a line of heading, then the
    programmes and their times. Same plain treatment as every other generic
    card here — see _render_frame_png for why."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (WIDTH, HEIGHT), _BLACK)
    draw = ImageDraw.Draw(img)

    font_head = _font(0.038)
    font_row = _font(0.044)

    from .continuity_script import lineup_part
    heading = f"COMING UP LATER {lineup_part(items).upper()}"

    # The times listed on this card are read out over it by the same
    # announcement, so they round together or not at all — see
    # listing_times.on_air_step. A no-op unless round_on_air_times is on.
    try:
        import listing_times
        items = [(title, listing_times.round_for_air(time_str)) for title, time_str in items]
    except Exception:  # noqa: BLE001 — never lose the card to a setting
        pass

    # One column, time then title, so the rows line up on the time rather than
    # being flung to opposite edges of a panel that no longer exists. Centred
    # as one block for the same reason as the frame card.
    left = int(WIDTH * 0.22)
    gap = int(WIDTH * 0.11)
    step = int(HEIGHT * 0.10)
    head_gap = int(HEIGHT * 0.09)
    rows_h = max(0, (len(items) - 1)) * step + _text_h(draw, "0", font_row)
    total = _text_h(draw, heading, font_head) + head_gap + rows_h
    y = max(int(HEIGHT * 0.08), (HEIGHT - total) // 2)
    y = _centre_text(draw, heading, font_head, y, fill=_TEXT_DIM) + head_gap
    for i, (title, time_str) in enumerate(items):
        row_y = y + i * step
        box = draw.textbbox((0, 0), time_str, font=font_row)
        draw.text((left, row_y - box[1]), time_str, font=font_row, fill=_TEXT_DIM)
        box_t = draw.textbbox((0, 0), title[:40], font=font_row)
        draw.text((left + gap, row_y - box_t[1]), title[:40], font=font_row, fill=_TEXT)

    _CARD_DIR.mkdir(parents=True, exist_ok=True)
    img.save(out_path)


def build_evening_promo_card(
    items: list,  # [(title, "HH:MM"), ...] — 2-4 upcoming programmes
    cache_root: Path,
    hold_seconds: float = 6.0,
    channel_short: Optional[str] = None,
    voiceover_audio: Optional[Path] = None,
) -> Optional[AssetManifest]:
    """The "coming up later this evening" round-up card — same house style
    and caching/fade approach as build_title_card, but a dedicated layout
    (see _render_evening_promo_png) since it lists several programmes rather
    than showing one poster."""
    key_src = ("evening_promo|" + "|".join(f"{t}@{s}" for t, s in items)
               + f"|{hold_seconds}|{_CARD_DESIGN}")
    key = hashlib.md5(key_src.encode()).hexdigest()
    _CARD_DIR.mkdir(parents=True, exist_ok=True)
    png_path = _CARD_DIR / f"{key}.png"
    raw = _CARD_DIR / f"{key}.mp4"

    if not raw.exists():
        if not png_path.exists():
            try:
                _render_evening_promo_png(png_path, items)
            except Exception as e:  # noqa: BLE001
                logger.error("Evening promo card frame render failed: %s", e)
                return None
        if not _render_held_clip(png_path, raw, hold_seconds):
            return None

    from .continuity_script import lineup_part
    heading = f"Coming Up Later {lineup_part(items).title()}"
    return normalize_asset(raw, "title_card", cache_root, title=heading, channel_short=channel_short,
                           voiceover_audio=voiceover_audio)
