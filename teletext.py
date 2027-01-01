"""Teletext-style information pages (blueprint 3.7/4.7) — a page store,
pages made from the schedule and from feeds (teletext_service.py), and a
80x24-character-grid renderer using the classic 8-colour teletext palette.

Rendered to a PNG per page for a standalone web viewer (`/teletext` in the
UI) rather than composited onto the live video stream — that would need a
realtime overlay/mixing stage the playout engine doesn't have (see
playout-engine-architecture memory); this is the "press the teletext button"
experience, browsed separately, same as a real second-generation Ceefax set.
"""

from __future__ import annotations

import io
import logging
import re
import textwrap
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import station_identity

from PIL import Image, ImageDraw, ImageFont, ImageOps

logger = logging.getLogger(__name__)

PAGES_DIR = Path("teletext/pages")        # where the first channel's used to be kept
TEMPLATES_DIR = Path("teletext/templates")
OWN_LOOK = "own-look"            # the template that is the service's own design, whichever that is


def pages_write_dir() -> Path:
    """Where this channel's own pages are saved: beside its settings, so they are
    in its backups. Asked for each time, because it moves with the channel."""
    import channels
    own = (channels.config_dir() or channels.CONFIG_DIR) / "teletext_pages"
    if not own.is_dir():
        # The first page to be changed brings along the ones it could see before.
        before = pages_dir()
        own.mkdir(parents=True, exist_ok=True)
        import shutil
        for p in before.glob("*.json") if before != own else []:
            if p.stem.isdigit():
                shutil.copyfile(p, own / p.name)
    return own


def pages_dir() -> Path:
    """Where this channel's own pages are read from. A channel without any of
    its own still sees the ones kept in the old place, if there are any."""
    try:
        import channels
        p = (channels.config_dir() or channels.CONFIG_DIR) / "teletext_pages"
        if p.is_dir():
            return p
    except Exception:  # noqa: BLE001 — a page number must never be what stops a request
        logger.debug("Teletext: could not tell which channel's pages to use", exc_info=True)
    return PAGES_DIR


def reserved_pages() -> List[Tuple[int, int, str]]:
    """Page numbers this channel's sections use, which no written page can have."""
    import teletext_sections
    return teletext_sections.reserved()


def is_reserved_page(page_num: int) -> bool:
    return any(lo <= page_num <= hi for lo, hi, _ in reserved_pages())


COLS, ROWS = 80, 24
CELL_W, CELL_H = 16, 30          # -> 1280x720, matching the channel frame size
# 80 columns (double classic teletext's 40) so the font renders at its own
# natural size — a ~15.7px monospaced glyph almost exactly fills a 16px cell —
# and fills the whole 1280px width WITHOUT being stretched fat or spaced airy.
# Rows are drawn at the font's natural width then scaled by a hair (~1.02x) to
# land on the exact 16px grid, keeping every column aligned. Content is wrapped
# to the full width so headlines/text travel across the page, not half-way.
# Courier Bold is not a free font, so it is only there if somebody has put it
# there. The designs use VT323, which comes with this software and has the dots
# of a real set's letters.
FONT_PATH = "fonts/Courier-Bold.ttf"
FONT_SIZE = 26                   # ~15.7px advance ≈ one 16px cell; 24px tall in a 30px row
DOTS_PATH, DOTS_SIZE = "fonts/VT323-Regular.ttf", 38


# Classic Mode 7 teletext palette (black background implicit).
PALETTE = {
    "black": (0, 0, 0),
    "red": (255, 68, 68),
    "green": (68, 255, 68),
    "yellow": (255, 255, 68),
    "blue": (68, 68, 255),
    "magenta": (255, 68, 255),
    "cyan": (68, 255, 255),
    "white": (255, 255, 255),
}
_COLOR_NAMES = set(PALETTE)

_font_cache: Dict[Tuple[str, int], ImageFont.FreeTypeFont] = {}


def _font() -> Tuple[ImageFont.FreeTypeFont, int]:
    """The letters this channel's pages are drawn in, and how far to lift them."""
    import teletext_looks
    for path, size, lift in ([(FONT_PATH, FONT_SIZE, 0)] if teletext_looks.of() == "classic" else []) + [(DOTS_PATH, DOTS_SIZE, 3)]:
        key = (path, size)
        if key not in _font_cache:
            try:
                _font_cache[key] = ImageFont.truetype(path, size)
            except OSError:
                continue
        return _font_cache[key], lift
    return ImageFont.load_default(), 0


# Inline markup for string rows, so hand-authored pages (and the editor UI)
# can write one line per row instead of span dicts:
#   "{yellow}Hello {white}world"  -> yellow "Hello ", white "world"
#   "{dh}{cyan}BIG TITLE"         -> double-height row (leave the NEXT row
#                                    blank — double height grows downward)
#   "{ds}{cyan}BIG TITLE"         -> the same, and double width: 40 across
#   "{bg:blue}{white}NOTICE"      -> white text on a solid blue block, like
#                                    ORACLE's coloured panels; "{bg:black}"
#                                    (or a bare "{bg}") clears it again
#   "{blink}LATEST{steady} news"  -> "LATEST" flashes, the rest is steady
# ({flash} is an alias for {blink}.)
#   "{conceal}42{reveal}"         -> "42" is blanked out (rendered as empty
#                                    cells) until the page is shown with
#                                    reveal=True — the real teletext "Reveal"
#                                    button, for quiz answers/spoilers. Ends
#                                    at the next {reveal}/{steady} tag or EOL.
#   "{station} NEWS"              -> the channel's short name from the
#                                    Branding tab ("{station_name}" for the
#                                    full one). Substituted at RENDER time, so
#                                    renaming the channel in the main UI
#                                    updates every page using it, instead of
#                                    baking one station's name into saved page
#                                    text — which is how an index page ended up
#                                    reading half one name and half another.
_MARKUP_RE = re.compile(
    r"\{(red|green|yellow|blue|magenta|cyan|white|black|dh|ds|blink|flash|steady"
    r"|conceal|reveal"
    r"|bg(?::[a-z]+)?)\}"
)


def expand_station(line: str) -> str:
    """Swap {station}/{station_name} for the configured identity. Done before
    markup parsing so the result is measured and wrapped at its real width — a
    name substituted after layout would overrun the page."""
    if "{station" not in line:
        return line
    try:
        return (line.replace("{station_name}", station_identity.name())
                    .replace("{station}", station_identity.short()))
    except Exception:  # noqa: BLE001 — a page must never fail to render over this
        # Logged, not silent: an earlier version swallowed a NameError here and
        # the token simply did nothing, which looks identical to "unsupported".
        logger.debug("Station token expansion failed", exc_info=True)
        return line


def parse_markup(line: str) -> Dict[str, Any]:
    """Parse an inline-markup string into the renderer's row format. Plain
    strings without any tags come out all-white on black, so pre-markup pages
    render unchanged. Each span carries its foreground colour and, optionally,
    a background-block colour ("bg") and a "blink" flag."""
    line = expand_station(line)
    spans: List[Dict[str, Any]] = []
    double_height = double_width = False
    color = "white"
    bg: Optional[str] = None
    blink = False
    conceal = False
    pos = 0

    def flush(end: int):
        if end > pos:
            spans.append({"text": line[pos:end], "color": color, "bg": bg, "blink": blink,
                          "conceal": conceal})

    for m in _MARKUP_RE.finditer(line):
        flush(m.start())
        tag = m.group(1)
        if tag in ("dh", "ds"):
            double_height, double_width = True, double_width or tag == "ds"
        elif tag in ("blink", "flash"):
            blink = True
        elif tag == "steady":
            blink = False
        elif tag == "conceal":
            conceal = True
        elif tag == "reveal":
            conceal = False
        elif tag.startswith("bg"):
            want = tag[3:] if ":" in tag else "black"
            bg = None if want in ("", "black") else want
        else:
            color = tag
        pos = m.end()
    flush(len(line))
    if not spans:
        spans = [{"text": "", "color": "white", "bg": None, "blink": False, "conceal": False}]
    return {"spans": spans, "double_height": double_height, "double_width": double_width}


def wrap_text(text: str, width: int = 38) -> List[str]:
    """Word-wrap prose (news story bodies, quiz questions) to the 80-column
    grid, with a little margin by default."""
    return textwrap.wrap(" ".join((text or "").split()), width=width) or [""]


def _normalize_row(row: Any) -> Dict[str, Any]:
    """A row is authored as a plain string (white, or with inline markup —
    see parse_markup), or {"spans": [{"text", "color", "bg", "blink"}, ...],
    "double_height": bool} for pre-built multi-colour lines. "bg"/"blink" are
    optional per span."""
    if isinstance(row, str):
        return parse_markup(row)
    spans = row.get("spans") or [{"text": row.get("text", ""), "color": row.get("color", "white")}]
    return {"spans": spans, "double_height": bool(row.get("double_height")), "double_width": bool(row.get("double_width"))}


def _row_cells(spans: List[Dict[str, Any]]) -> List[Tuple[str, str, Optional[str], bool, bool]]:
    """Flatten a row's spans into at most COLS (char, fg, bg, blink, conceal)
    cells — the fixed grid the renderer paints one cell at a time."""
    cells: List[Tuple[str, str, Optional[str], bool, bool]] = []
    for span in spans:
        fg = span.get("color", "white")
        bg = span.get("bg")
        blink = bool(span.get("blink"))
        conceal = bool(span.get("conceal"))
        for ch in span.get("text", ""):
            if len(cells) >= COLS:
                return cells
            cells.append((ch, fg, bg, blink, conceal))
    return cells


def _draw_strip(cells: List[Tuple[str, str, Optional[str], bool, bool]], blink_on: bool,
                reveal: bool = True, cols: int = COLS) -> Image.Image:
    """Paint one row of up to `cols` cells onto a strip at the font's natural
    (tight) width — each cell one character-advance wide, glyph centred, its
    background block filled behind it. render_page then stretches this strip
    to the full 1280px so the glyphs end up chunky and close-set. A blinking
    cell shows only its background during the "off" phase; a concealed cell
    (the real teletext "Reveal" feature — quiz answers/spoilers) shows only
    its background until `reveal` is True."""
    f, lift = _font()
    adv = f.getlength("0") or CELL_W
    nat_w = max(1, int(round(adv * cols)))
    strip = Image.new("RGB", (nat_w, CELL_H), PALETTE["black"])
    d = ImageDraw.Draw(strip)
    for col, (ch, fg, bg, blink, conceal) in enumerate(cells[:cols]):
        x0 = adv * col
        if bg and bg in PALETTE and bg != "black":
            x1 = nat_w if col == cols - 1 else adv * (col + 1)
            d.rectangle([round(x0), 0, round(x1) - 1, CELL_H - 1], fill=PALETTE[bg])
        if blink and not blink_on:
            continue
        if conceal and not reveal:
            continue
        if ch and ch != " ":
            d.text((x0 + adv / 2, CELL_H / 2 - lift), ch, font=f,
                   fill=PALETTE.get(fg, PALETTE["white"]), anchor="mm")
    return strip


def _status_spans(page_num: int, subpage: int, total_subpages: int) -> List[Dict[str, Any]]:
    import teletext_config
    import teletext_service
    cfg = teletext_config.load_teletext_config()
    # As it was typed: spaces in front of a name set it across the line.
    header_text = str(cfg.get("header_text") or "").rstrip() or teletext_service.service_name(cfg)
    now_str = datetime.now().strftime("%a %d %b %H:%M:%S")
    sub_str = f" {subpage}/{total_subpages}" if total_subpages > 1 else ""
    # Classic teletext top line: the requested page number, then a "page
    # acquisition" number right beside it (the live web viewer animates this
    # into a rolling counter; here it's drawn statically as the page's own
    # number so the closedown VIDEO and any no-JS view still look right), then
    # the subpage indicator and header text.
    scan = f"{page_num:03d}"
    rest = f"{sub_str} {header_text}"
    # Reserve one blank column before the right-aligned clock so a full header
    # never butts straight up against the time.
    lw = COLS - len(now_str) - 1
    tail = rest.ljust(lw - len(f"P{page_num:03d} {scan}"))[:lw - len(f"P{page_num:03d} {scan}")] + " "
    return [
        {"text": f"P{page_num:03d} ", "color": "white"},
        {"text": scan, "color": "yellow"},          # cols 5-7 — viewer overlays the rolling counter here
        {"text": tail, "color": "white"},
        {"text": now_str, "color": "cyan"},
    ]


def render_entry_strip(typed: str) -> Image.Image:
    """The page number being keyed in, drawn as the first five cells of the
    header row ("P2-- ", "P20- ", "P201 "), exactly where the requested page
    number sits on a real set. Shown over the page still while the viewer
    types, so the digits appear top left as they go. 80x30 px at the page's
    own 1280x720 scale."""
    typed = (typed or "")[:3]
    cells = _row_cells([{"text": f"P{typed.ljust(3, '-')} ", "color": "white"}])
    strip = _draw_strip(cells, True, True).resize((COLS * CELL_W, CELL_H), Image.LANCZOS)
    return strip.crop((0, 0, 5 * CELL_W, CELL_H))


def render_page(page_num: int, title: str, rows: List[Any], subpage: int = 1,
                total_subpages: int = 1, fastext: Optional[Dict[str, int]] = None,
                fastext_labels: Optional[Dict[str, str]] = None,
                blink_on: bool = True, reveal: bool = True) -> Image.Image:
    """Render one teletext page/subpage to a 1280x720 image on a true 80x24
    fixed cell grid. `rows` are the page's own content (up to 22 lines) — the
    status bar (page/subpage/clock) and fastext colour-link bar are synthesized
    around them automatically, like every real Ceefax/ORACLE page. `blink_on`
    is the phase of any flashing text (see render_page_frames). `reveal`
    controls any {conceal}...{reveal} spans (quiz answers/spoilers) — default
    True (shown) so existing callers/pages with no concealed text are
    unaffected; the live remote-control "Reveal" button passes False by
    default and flips it on request (see DirectPlayout.teletext_reveal)."""
    img = Image.new("RGB", (COLS * CELL_W, ROWS * CELL_H), PALETTE["black"])

    def put(row_idx: int, spans: List[Dict[str, Any]], double_height: bool = False, double_width: bool = False):
        # The strip is drawn at the font's tight natural width, then stretched
        # to fill 1280px (and to 2x height for double-height rows) — chunky,
        # close-set glyphs rather than thin letters spread across wide cells.
        strip = _draw_strip(_row_cells(spans), blink_on, reveal, COLS // 2 if double_width else COLS)
        target_h = CELL_H * 2 if double_height else CELL_H
        strip = strip.resize((COLS * CELL_W, target_h), Image.LANCZOS)
        img.paste(strip, (0, row_idx * CELL_H))

    put(0, _status_spans(page_num, subpage, total_subpages))

    # Rows 1-22: the page's own content. A double-height row (or a mosaic
    # graphic — see _draw_mosaic) grows DOWN into the following (author-left
    # blank) row(s), so those must NOT be painted or their black strip would
    # erase whatever was drawn there.
    content = list(rows)[:ROWS - 2]
    draw: Optional[ImageDraw.ImageDraw] = None
    skip_next = 0
    for i, row in enumerate(content):
        if skip_next:
            skip_next -= 1
            continue
        if isinstance(row, dict) and (row.get("graphic") or row.get("mosaic")):
            graphic = row.get("mosaic") or load_graphic(row["graphic"])
            if graphic:
                if draw is None:
                    draw = ImageDraw.Draw(img)
                gh = _draw_mosaic(draw, i + 1, int(row.get("col") or 0), graphic)
                skip_next = gh - 1
                continue
        nrow = _normalize_row(row)
        put(i + 1, nrow["spans"], nrow["double_height"], nrow.get("double_width", False))
        skip_next = 1 if nrow["double_height"] else 0

    import teletext_looks
    # A label hides the page number it stands for: a quiz needs that, or the
    # odd number out gives the answer away.
    put(ROWS - 1, teletext_looks.buttons(teletext_looks.of(), fastext or {}, fastext_labels or {}))
    return img


def _rows_have_blink(rows: List[Any]) -> bool:
    return any(s.get("blink") for r in rows for s in _normalize_row(r)["spans"])


def render_page_frames(page_num: int, title: str, rows: List[Any], subpage: int = 1,
                       total_subpages: int = 1, fastext: Optional[Dict[str, int]] = None,
                       fastext_labels: Optional[Dict[str, str]] = None,
                       reveal: bool = True) -> List[Image.Image]:
    """The frames needed to display a page: a single still, or — if the page
    contains any {blink} text — an on-phase and an off-phase frame for an
    animated (GIF) render. `reveal` (default True, unaffected by pages with no
    concealed text) hides/shows any {conceal}...{reveal} spans — see
    render_page."""
    args = (page_num, title, rows, subpage, total_subpages, fastext, fastext_labels)
    if not _rows_have_blink(rows):
        return [render_page(*args, reveal=reveal)]
    return [render_page(*args, blink_on=True, reveal=reveal), render_page(*args, blink_on=False, reveal=reveal)]


def page_to_png_bytes(page_num: int, title: str, rows: List[Any], subpage: int = 1,
                       total_subpages: int = 1, fastext: Optional[Dict[str, int]] = None,
                       fastext_labels: Optional[Dict[str, str]] = None,
                       reveal: bool = True) -> bytes:
    img = render_page(page_num, title, rows, subpage, total_subpages, fastext, fastext_labels, reveal=reveal)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def page_to_image_bytes(page_num: int, title: str, rows: List[Any], subpage: int = 1,
                        total_subpages: int = 1, fastext: Optional[Dict[str, int]] = None,
                        fastext_labels: Optional[Dict[str, str]] = None,
                        reveal: bool = True) -> Tuple[bytes, str]:
    """Render a page to display-ready bytes and its MIME type: a PNG normally,
    or a looping 2-frame GIF when the page has {blink} text so browsers animate
    the flash natively (no viewer-side JS needed). `reveal` (default True)
    shows/hides any {conceal}...{reveal} spoiler text — see render_page."""
    frames = render_page_frames(page_num, title, rows, subpage, total_subpages,
                                fastext, fastext_labels, reveal=reveal)
    buf = io.BytesIO()
    if len(frames) == 1:
        frames[0].save(buf, format="PNG")
        return buf.getvalue(), "image/png"
    # GIF frames must be paletted; convert with a fixed 8-colour palette so the
    # flat teletext colours stay exact (no dithering/quantisation drift).
    pal_img = Image.new("P", (1, 1))
    flat: List[int] = []
    for name in ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"):
        flat.extend(PALETTE[name])
    pal_img.putpalette(flat + [0] * (768 - len(flat)))
    frames = [f.quantize(palette=pal_img, dither=Image.NONE) for f in frames]
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   duration=[650, 350], loop=0, disposal=2, optimize=False)
    return buf.getvalue(), "image/gif"


def load_static_page(page_num: int) -> Optional[Dict[str, Any]]:
    """Load a hand-authored page from THIS channel's pages — see pages_dir()."""
    path = pages_dir() / f"{page_num}.json"
    if not path.exists():
        return None
    import json
    try:
        return json.loads(path.read_text())
    except Exception as e:  # noqa: BLE001
        logger.warning("Bad teletext page %s: %s", page_num, e)
        return None


def list_static_pages() -> List[int]:
    d = pages_dir()
    if not d.exists():
        return []
    return sorted(int(p.stem) for p in d.glob("*.json") if p.stem.isdigit())


# --- page templates -------------------------------------------------------
# A template is a reusable header/footer/fastext wrapper stored in
# teletext/templates/<name>.json:
#   {"description": "...", "header": [rows...], "footer": [rows...],
#    "fastext": {"red": 100, ...}}
# Header/footer rows are inline-markup strings that may also use the
# placeholders {title}, {page} and {date}. A page opts in with
# "template": "<name>"; its own rows become the body, and the footer is
# pinned to the bottom of the 22-row content area.

def load_template(name: str) -> Optional[Dict[str, Any]]:
    if not name or not re.fullmatch(r"[a-z0-9_-]+", name):
        return None
    path = TEMPLATES_DIR / f"{name}.json"
    if not path.exists():
        return None
    import json
    try:
        return json.loads(path.read_text())
    except Exception as e:  # noqa: BLE001
        logger.warning("Bad teletext template %s: %s", name, e)
        return None


def list_templates() -> List[str]:
    if not TEMPLATES_DIR.exists():
        return []
    return sorted(p.stem for p in TEMPLATES_DIR.glob("*.json") if p.stem != OWN_LOOK)


def apply_template(page_num: int, title: str, rows: List[Any],
                   template: Dict[str, Any]) -> List[Any]:
    """Wrap a page's own rows in the template's header/footer. Placeholders
    are substituted before markup parsing, so a header row like
    '{dh}{yellow}{title}' renders the page title double-height yellow."""
    def sub(line: Any) -> Any:
        if not isinstance(line, str):
            return line
        return (line.replace("{title}", title or "")
                    .replace("{page}", str(page_num))
                    .replace("{date}", datetime.now().strftime("%a %d %b")))

    header = [sub(l) for l in template.get("header", [])]
    footer = [sub(l) for l in template.get("footer", [])]
    avail = (ROWS - 2) - len(header) - len(footer)
    body = list(rows)[:max(0, avail)]
    if footer:
        body = body + [""] * max(0, avail - len(body))  # pin footer to the bottom
    return header + body + footer


# --- mosaic graphics -------------------------------------------------------
# A graphic is a named, reusable little picture stored in
# teletext/graphics/<name>.json:
#   {"description": "...", "cols": <cells wide>, "rows": <cells tall>,
#    "pixels": [[colour-or-null, ...] * (cols*2)] * (rows*3)}
# Real teletext mosaic graphics split each character cell into a 2x3 grid of
# solid-colour blocks (no glyph involved) — "pixels" is that sub-block bitmap
# at full resolution, colour names from PALETTE or null for "see-through"
# (background shows through). A page opts a graphic into its rows with
# {"graphic": "<name>", "col": <optional cell column, default 0>} in place
# of an ordinary row; like a double-height row, it grows DOWN into however
# many of the FOLLOWING rows its own height needs, which the author must
# leave blank (the editor's "Insert graphic" button does this for you).
GRAPHICS_DIR = Path("teletext/graphics")
GRAPHIC_SUB_COLS, GRAPHIC_SUB_ROWS = 2, 3  # sub-blocks per cell (width, height)
MAX_GRAPHIC_COLS, MAX_GRAPHIC_ROWS = 80, 20


def load_graphic(name: str) -> Optional[Dict[str, Any]]:
    if not name or not re.fullmatch(r"[a-z0-9_-]+", name):
        return None
    path = GRAPHICS_DIR / f"{name}.json"
    if not path.exists():
        return None
    import json
    try:
        return json.loads(path.read_text())
    except Exception as e:  # noqa: BLE001
        logger.warning("Bad teletext graphic %s: %s", name, e)
        return None


def list_graphics() -> List[str]:
    if not GRAPHICS_DIR.exists():
        return []
    return sorted(p.stem for p in GRAPHICS_DIR.glob("*.json"))


def validate_graphic(data: Any) -> Optional[str]:
    """Returns an error string, or None if the graphic is valid."""
    if not isinstance(data, dict):
        return "Graphic must be an object"
    cols, rows = data.get("cols"), data.get("rows")
    if not isinstance(cols, int) or not (1 <= cols <= MAX_GRAPHIC_COLS):
        return f"cols must be an integer 1-{MAX_GRAPHIC_COLS}"
    if not isinstance(rows, int) or not (1 <= rows <= MAX_GRAPHIC_ROWS):
        return f"rows must be an integer 1-{MAX_GRAPHIC_ROWS}"
    pixels = data.get("pixels")
    want_h, want_w = rows * GRAPHIC_SUB_ROWS, cols * GRAPHIC_SUB_COLS
    if not isinstance(pixels, list) or len(pixels) != want_h:
        return f"pixels must have {want_h} rows"
    for r in pixels:
        if not isinstance(r, list) or len(r) != want_w:
            return f"each pixel row must have {want_w} entries"
        if not all(c is None or c in _COLOR_NAMES for c in r):
            return "pixel colours must be a palette colour name or null"
    return None


def _draw_mosaic(draw: ImageDraw.ImageDraw, row0: int, col0: int, graphic: Dict[str, Any]) -> int:
    """Paint a graphic's sub-block bitmap directly onto the page canvas as
    solid-colour rectangles (no font/glyph involved — real teletext mosaic
    graphics aren't text), top-left corner at content row `row0`, cell column
    `col0`. Clipped to the page's own bounds. Returns the graphic's height in
    character cells (how many content rows it consumes)."""
    cell_rows = int(graphic.get("rows") or 0)
    cell_cols = int(graphic.get("cols") or 0)
    pixels = graphic.get("pixels") or []
    sub_w = CELL_W / GRAPHIC_SUB_COLS
    sub_h = CELL_H / GRAPHIC_SUB_ROWS
    max_cols = COLS - col0
    for sr, prow in enumerate(pixels):
        y0 = row0 * CELL_H + sr * sub_h
        if y0 >= ROWS * CELL_H:
            break
        for sc, color in enumerate(prow):
            if sc >= max_cols * GRAPHIC_SUB_COLS or not color:
                continue
            x0 = col0 * CELL_W + sc * sub_w
            draw.rectangle([round(x0), round(y0), round(x0 + sub_w) - 1, round(y0 + sub_h) - 1],
                           fill=PALETTE.get(color, PALETTE["white"]))
    return max(1, cell_rows)


_DIGITISE_PALETTE_NAMES = ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white")


def digitise_image(img: Image.Image, cols: int, rows: int, dither: bool = True) -> List[List[Optional[str]]]:
    """Turn an arbitrary photo into a starting-point mosaic pixel grid: fit it
    (letterboxed, so nothing gets stretched or cropped) into the graphic's
    real on-screen size, downsample to one colour per sub-block, then quantise
    to teletext's fixed 8-colour palette. Real teletext "digitised pictures"
    looked exactly this blocky/posterised — that's the effect, not a defect.
    Returns a pixel grid (rows*GRAPHIC_SUB_ROWS x cols*GRAPHIC_SUB_COLS,
    colour name or None) meant as an editable draft, same shape as a saved
    graphic's "pixels"."""
    target_w, target_h = cols * CELL_W, rows * CELL_H
    fitted = ImageOps.pad(img.convert("RGB"), (target_w, target_h), color=(0, 0, 0), centering=(0.5, 0.5))
    sub_w, sub_h = cols * GRAPHIC_SUB_COLS, rows * GRAPHIC_SUB_ROWS
    small = fitted.resize((sub_w, sub_h), Image.LANCZOS)

    pal_img = Image.new("P", (1, 1))
    flat: List[int] = []
    for name in _DIGITISE_PALETTE_NAMES:
        flat.extend(PALETTE[name])
    pal_img.putpalette(flat + [0] * (768 - len(flat)))
    quantized = small.quantize(palette=pal_img, dither=Image.FLOYDSTEINBERG if dither else Image.NONE)

    pixels: List[List[Optional[str]]] = []
    for y in range(sub_h):
        row: List[Optional[str]] = []
        for x in range(sub_w):
            idx = quantized.getpixel((x, y))
            name = _DIGITISE_PALETTE_NAMES[idx] if idx < len(_DIGITISE_PALETTE_NAMES) else "black"
            row.append(None if name == "black" else name)
        pixels.append(row)
    return pixels


def resolve_page(page_num: int, subpage: int = 1, scheduler: Any = None, live: Optional[tuple] = None) -> Optional[Dict[str, Any]]:
    """A page number as {title, rows, total_subpages, fastext, fastext_labels},
    or None if this channel has no such page. See teletext_service.resolve."""
    import teletext_service
    return teletext_service.resolve(page_num, subpage, scheduler, live)


def title_bar(title: str, right: str = "", bg: str = "blue", fg: str = "white") -> Dict[str, Any]:
    """A coloured bar right across the page: `title` on the left, and `right`
    (usually the page number) at the other end."""
    right = str(right)
    left = f" {title}"
    line = (left.ljust(COLS - len(right) - 1)[:COLS - len(right) - 1] + right + " ")[:COLS]
    return {"spans": [{"text": line, "color": fg, "bg": bg}]}


_KEEP = {"TV", "UK", "BBC", "ITV", "USA", "FA", "EU", "DIY"}


def nice(title: str) -> str:
    """A heading in capitals as it goes in a list: TODAY'S TV is Today's TV. One
    already in capitals and small letters is left as it is."""
    if title != title.upper():
        return title
    out = [w if w in _KEEP else w.lower() for w in title.split()]
    out[:1] = [w[:1].upper() + w[1:] for w in out[:1]]
    return " ".join(out)
