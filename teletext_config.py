"""Configurable parts of the teletext subsystem: the status-bar "top line"
text, which pages rotate into the overnight closedown loop, the news RSS
feed(s) and weather location content is pulled from, and an optional music
source to play under the closedown loop's video.

Mirrors voiceover_config.py's pattern — one small JSON-backed config module
per subsystem, loaded fresh each call (cheap, and always picks up edits made
through the web UI without a restart).
"""

from __future__ import annotations

import contextlib
import json
import logging
import random
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path("config/teletext_config.json")

# What plays under the pages of a station that has chosen nothing: two tunes, made for it.
DEFAULT_MUSIC = Path(__file__).resolve().parent / "branding" / "teletext"
NO_MUSIC = "-"


def our_music() -> List[str]:
    return sorted(map(str, DEFAULT_MUSIC.glob("*.m4a")))


def music(cfg: Dict[str, Any], pick: Callable[[str], Optional[Dict[str, Any]]]) -> Optional[str]:
    """The track to play under the pages, or None for silence. `pick` finds one in a
    library folder, for a station that has chosen one; a folder with nothing in it is
    that station's own affair, and is not filled with ours."""
    source = str(cfg.get("music_source") or "").strip()
    if source == NO_MUSIC:
        return None
    if not source:
        ours = our_music()
        return random.choice(ours) if ours else None
    try:
        return (pick(source) or {}).get("path") or None
    except Exception as e:  # noqa: BLE001 - the pages go on without it
        logger.warning("No teletext music from %r: %s", source, e)
        return None


def _resolved_config_path() -> Path:
    """Teletext settings for this channel, falling back to the shared file.

    Resolved per CALL, not cached at import: a channel change moves the file,
    and a constant captured at startup would pin the station to whichever
    channel happened to boot first. See channels.config_path."""
    try:
        import channels
        return Path(channels.config_path("teletext_config.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _CONFIG_PATH


def _write_config_path() -> Path:
    """Where a SAVE goes. Reads fall back to the shared file; a write must not,
    or editing one channel would overwrite another's. See
    channels.config_write_path."""
    try:
        import channels
        return Path(channels.config_write_path("teletext_config.json"))
    except Exception:  # noqa: BLE001
        return _CONFIG_PATH


# A handful of real UK cities/regions spanning the country, for the weather
# page location picker — matches how a real regional station's weather page showed
# a spread of towns, not just its own home city.
UK_LOCATION_PRESETS: List[Dict[str, Any]] = [
    {"name": "LONDON", "lat": 51.5072, "lon": -0.1276},
    {"name": "BIRMINGHAM", "lat": 52.4862, "lon": -1.8904},
    {"name": "MANCHESTER", "lat": 53.4808, "lon": -2.2426},
    {"name": "LEEDS", "lat": 53.8008, "lon": -1.5491},
    {"name": "BRISTOL", "lat": 51.4545, "lon": -2.5879},
    {"name": "NEWCASTLE", "lat": 54.9783, "lon": -1.6178},
    {"name": "CARDIFF", "lat": 51.4816, "lon": -3.1791},
    {"name": "GLASGOW", "lat": 55.8642, "lon": -4.2518},
    {"name": "EDINBURGH", "lat": 55.9533, "lon": -3.1883},
    {"name": "BELFAST", "lat": 54.5973, "lon": -5.9301},
    {"name": "SOUTHAMPTON", "lat": 50.9097, "lon": -1.4044},
    {"name": "PLYMOUTH", "lat": 50.3755, "lon": -4.1427},
    {"name": "NORWICH", "lat": 52.6309, "lon": 1.2974},
]

# The classic block-mosaic UK outline (see teletext_feeds.build_weather_map_rows)
# and its city pins, as the "factory" map the Weather Map editor's "Reset to
# default" action restores. 'X' = land, '.' = sea; 32 columns, matching the
# fixed width teletext_feeds centres on the 80-column page.
_DEFAULT_MAP_OUTLINE: List[str] = [
    "..............XXXX..............",
    "............XXXXXXXX............",
    "..........XXXXXXXXXXXX..........",
    ".........XXXXXXXXXXXXXX.........",
    ".........XXXXXXXXXXXXXXXX.......",
    "........XXXXXXXXXXXX............",
    ".........XXXXXXXXXX.............",
    "..........XXXXXXXXXXXXX.........",
    "........XXXXXXXXXXXXXXXXX.......",
    ".....XXXXXXXXXXXXXXXXXXXXXXX....",
    "....XXXXXXXXXXXXXXXXXXXXXXXXXX..",
    ".....XXXXXXXXXXXXXXXXXXXXXX.....",
    "......XXXXXXXXXXXXXXXXXXXX......",
    "...XXXXXXXXXXXXXXXXXX...........",
    "..XXXXXXXXXXXXX.................",
    ".XXXXXXXX........................",
    "XXXXX............................",
]
_DEFAULT_MAP_CITIES: List[Dict[str, Any]] = [
    {"name": "GLASGOW", "lat": 55.8642, "lon": -4.2518, "row": 5, "col": 10},
    {"name": "EDINBURGH", "lat": 55.9533, "lon": -3.1883, "row": 5, "col": 17},
    {"name": "NEWCASTLE", "lat": 54.9783, "lon": -1.6178, "row": 7, "col": 19},
    {"name": "MANCHESTER", "lat": 53.4808, "lon": -2.2426, "row": 8, "col": 14},
    {"name": "LEEDS", "lat": 53.8008, "lon": -1.5491, "row": 8, "col": 20},
    {"name": "BIRMINGHAM", "lat": 52.4862, "lon": -1.8904, "row": 10, "col": 15},
    {"name": "NORWICH", "lat": 52.6309, "lon": 1.2974, "row": 10, "col": 27},
    {"name": "CARDIFF", "lat": 51.4816, "lon": -3.1791, "row": 11, "col": 7},
    {"name": "BRISTOL", "lat": 51.4545, "lon": -2.5879, "row": 12, "col": 10},
    {"name": "LONDON", "lat": 51.5072, "lon": -0.1276, "row": 12, "col": 20},
    {"name": "SOUTHAMPTON", "lat": 50.9097, "lon": -1.4044, "row": 13, "col": 15},
    {"name": "PLYMOUTH", "lat": 50.3755, "lon": -4.1427, "row": 14, "col": 6},
]

_DEFAULTS: Dict[str, Any] = {
    # Row 0's "P100 <STATION> TELETEXT" text — editable to rebrand it.
    # Empty means "use the station name from the Branding tab", so a rename
    # in the main UI carries through here without a second edit.
    "header_text": "",
    # False: this channel has no teletext service, and the Text button says so.
    "enabled": True,
    # What the service is made of (teletext_sections.py), and which design it
    # wears (teletext_looks.py). Neither is here by default: a channel set up
    # before there was a choice keeps the pages and the plain look it had.
    "strapline": "",
    # The four coloured buttons, as page numbers. Empty: the contents page and
    # the sections that follow the one being read.
    "buttons": [],
    # Which pages the overnight closedown loop cycles through, in order. A
    # page of headlines is followed by all of its stories, and any page by all
    # of its parts (playout/teletext_video.py _expand_night_specs). Empty: see
    # night_pages() below.
    "night_pages": [],
    # One or more RSS feeds merged into the News (300+) pages, each item
    # tagged with its feed's name. Real regional stations carried more than
    # just national headlines.
    "news_feeds": [
        {"name": "BBC News", "url": "https://feeds.bbci.co.uk/news/rss.xml"},
    ],
    # How many story pages (301+) to build from the merged feeds — capped by
    # how much of the reserved 301-349 range (teletext_sections) is
    # available.
    "max_news_stories": 12,
    # The weather page's main location — any of UK_LOCATION_PRESETS, or a
    # custom {name, lat, lon} for anywhere in the world.
    "weather_location": {"name": "LONDON", "lat": 51.5072, "lon": -0.1276},
    # The block-mosaic map shown on page 400 subpage 2: a hand-drawn outline
    # ("outline": 17 rows x 32 cols of 'X'/'.') plus named city pins
    # ("cities": [{name, lat, lon, row, col}]) placed on it — fully editable
    # from the teletext editor's Weather Map tab, not just a fixed UK
    # silhouette with a fixed preset-town checklist.
    "weather_map": {"outline": list(_DEFAULT_MAP_OUTLINE),
                    "cities": [dict(c) for c in _DEFAULT_MAP_CITIES]},
    # Media source (see media_sources.json) to loop tracks from under the
    # closedown teletext video. Empty is the music that comes with the software
    # (DEFAULT_MUSIC); NO_MUSIC is silence.
    "music_source": "",
    "music_volume_db": -6.0,
    # Live viewer "page acquisition" behaviour, simulating 80s/90s teletext:
    # a rolling page-number counter next to the page number at the top, and
    # auto-rotation through a page's subpages. `subpage_dwell_seconds` is how
    # long each subpage is held before the viewer flips to the next (a real
    # magazine cycled far too fast with so few pages, so it's user-set).
    "page_scan": True,
    "subpage_dwell_seconds": 10,
    # A "rolling news" carousel page: a page number that isn't a page at all,
    # but a tour of every page in `carousel_first_page`..`carousel_last_page`
    # and each one's subpages, dwelling `subpage_dwell_seconds` on each — the
    # teletext equivalent of leaving the news channel on. 0/absent = off.
    #
    # "auto": the page before the next hundred after the first section of
    # headlines (399 for headlines at 300), going round that section's stories;
    # nothing if the service has no headlines. Pages past the last story don't
    # resolve and are skipped. Any range works: it need not be headlines.
    "carousel_page": "auto",
    "carousel_first_page": 301,
    "carousel_last_page": 349,
    # The page number that toggles SUBTITLES instead of showing a page.
    # 888 is the UK convention (Ceefax/ORACLE) and stays the default, but it
    # is only a convention: other countries' teletext services used different
    # numbers, and US-era captioning wasn't a teletext page at all — it rode
    # on line 21 of the vertical blanking interval, so a US-styled station
    # wants NO page to do this. Set it to "" for that. See subtitles_page().
    "subtitles_page": "888",
}

_DEFAULT_SUBTITLES_PAGE = "888"

# A carousel spanning hundreds of pages would resolve hundreds of pages to
# find its way round, several of which cost a network fetch (teletext_feeds).
# The whole reserved news range is 49 pages, so this is generous.
_MAX_CAROUSEL_PAGES = 60


def _as_page_number(value: Any) -> Optional[int]:
    """A teletext page number from config, or None if it isn't one. Accepts
    a JSON number or a string ("301"), since both are natural to hand-edit;
    rejects bools, which int() would otherwise happily turn into 0/1."""
    if value is None or isinstance(value, bool):
        return None
    try:
        page = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return page if 100 <= page <= 899 else None


def news_carousel(cfg: Optional[Dict[str, Any]] = None) -> Optional[Tuple[int, int, int]]:
    """(carousel_page, first_source_page, last_source_page), or None when no
    usable carousel is configured.

    Unlike subtitles_page(), a broken setting here turns the feature OFF
    rather than falling back to a default. Guessing a page range on the
    user's behalf would put unasked-for pages on air; a subtitle page that
    silently stops working merely loses a shortcut. Off is the safe failure
    for one and not the other.

    The carousel page may not sit inside its own source range — that would
    make tuning it a tour that includes itself."""
    if cfg is None:
        cfg = load_teletext_config()
    raw_page = cfg.get("carousel_page")
    if raw_page == "auto":
        import teletext_sections
        for s in teletext_sections.showing(cfg):
            page = s["page"] // 100 * 100 + 99
            if s["kind"] == "feed" and not teletext_sections.at(page, cfg):
                return page, s["page"] + 1, min(s["page"] + 49, page - 1)
        return None
    if raw_page in (None, "", 0, "0"):
        return None
    page = _as_page_number(raw_page)
    if page is None:
        logger.warning("teletext carousel_page %r is not a page number — carousel off", raw_page)
        return None
    first = _as_page_number(cfg.get("carousel_first_page", _DEFAULTS["carousel_first_page"]))
    last = _as_page_number(cfg.get("carousel_last_page", _DEFAULTS["carousel_last_page"]))
    if first is None or last is None:
        logger.warning("teletext carousel range %r-%r is not a page range — carousel off",
                       cfg.get("carousel_first_page"), cfg.get("carousel_last_page"))
        return None
    if first > last:
        first, last = last, first
    if last - first + 1 > _MAX_CAROUSEL_PAGES:
        logger.warning("teletext carousel range %d-%d is wider than %d pages — capped",
                       first, last, _MAX_CAROUSEL_PAGES)
        last = first + _MAX_CAROUSEL_PAGES - 1
    if first <= page <= last:
        logger.warning("teletext carousel_page %d is inside its own source range %d-%d "
                       "— carousel off", page, first, last)
        return None
    return page, first, last


def subtitles_page(cfg: Optional[Dict[str, Any]] = None) -> str:
    """The page number that toggles subtitles, as a 3-digit string — or ""
    when no page should (US line-21 style captioning, where there is no
    teletext subtitle page to type).

    Deliberately forgiving in one direction and strict in the other. An
    ABSENT key means an install that predates this setting, so it gets the
    UK "888" it has always had. A key set to a MALFORMED value ("eight",
    "88", 8888, a list) also falls back to "888" rather than silently
    disabling the subtitle shortcut, because a typo in the config should not
    quietly remove a feature the viewer expects to be there. Only an
    explicitly empty value turns it off, which is unambiguous.

    Must be exactly three digits because that is all the remote's page-number
    accumulator can ever produce (remote_actions._DIGIT_LENGTH) — a two- or
    four-digit setting could never be typed, so it is treated as a mistake."""
    if cfg is None:
        cfg = load_teletext_config()
    if "subtitles_page" not in cfg:
        return _DEFAULT_SUBTITLES_PAGE
    raw = cfg.get("subtitles_page")
    if raw is None:
        return ""
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        logger.warning("teletext subtitles_page %r is not a page number — using %s",
                       raw, _DEFAULT_SUBTITLES_PAGE)
        return _DEFAULT_SUBTITLES_PAGE
    text = str(raw).strip()
    if not text:
        return ""
    if len(text) == 3 and text.isdigit():
        return text
    logger.warning("teletext subtitles_page %r is not three digits — using %s",
                   raw, _DEFAULT_SUBTITLES_PAGE)
    return _DEFAULT_SUBTITLES_PAGE


_trying = threading.local()


@contextlib.contextmanager
def trying(changes: Dict[str, Any]):
    """Everything drawn on this thread, meanwhile, as if `changes` had been
    saved. For showing something before it is chosen."""
    before = getattr(_trying, "changes", None)
    _trying.changes = {**(before or {}), **changes}
    try:
        yield
    finally:
        _trying.changes = before


def enabled(cfg: Optional[Dict[str, Any]] = None) -> bool:
    """Whether this channel has a teletext service at all. Internet TV has none of its own."""
    import internet_tv
    if internet_tv.on():
        return False
    return (cfg or load_teletext_config()).get("enabled", True) is not False


def night_pages(cfg: Optional[Dict[str, Any]] = None) -> List[Tuple[int, int]]:
    """The pages that go round overnight: the ones chosen, or with none chosen
    the contents page and every section but the ones that need a viewer (the
    quiz) or a programme on (now and next)."""
    cfg = cfg or load_teletext_config()
    if not enabled(cfg):
        return []
    out: List[Tuple[int, int]] = []
    for entry in cfg.get("night_pages") or []:
        try:
            out.append((int(entry[0]), int(entry[1]) if len(entry) > 1 else 1))
        except (TypeError, ValueError, IndexError):
            logger.warning("Teletext: ignoring the overnight page %r", entry)
    if out:
        return out
    import teletext_sections
    return [(100, 1)] + [(s["page"], 1) for s in teletext_sections.showing(cfg) if s["kind"] not in ("quiz", "now_next")]


def load_teletext_config() -> Dict[str, Any]:
    cfg = _saved()
    cfg.update(getattr(_trying, "changes", None) or {})
    return cfg


def _saved() -> Dict[str, Any]:
    cfg = dict(_DEFAULTS)
    try:
        data = json.loads(_resolved_config_path().read_text())
        cfg.update({k: data[k] for k in data})
    except Exception:  # noqa: BLE001
        pass
    return cfg


def save_teletext_config(patch: Dict[str, Any]) -> Dict[str, Any]:
    cfg = _saved()
    cfg.update(patch)
    _write_config_path().parent.mkdir(parents=True, exist_ok=True)
    _write_config_path().write_text(json.dumps(cfg, indent=2))
    return cfg


MAP_ROWS, MAP_COLS = len(_DEFAULT_MAP_OUTLINE), len(_DEFAULT_MAP_OUTLINE[0])


def default_weather_map() -> Dict[str, Any]:
    """Fresh copy of the factory UK outline/cities — the Weather Map editor's
    "Reset to default" action."""
    return {"outline": list(_DEFAULT_MAP_OUTLINE), "cities": [dict(c) for c in _DEFAULT_MAP_CITIES]}
