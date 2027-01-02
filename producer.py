"""Producer studio — compose a card from freely placed, freely sized
elements (text box, image/logo zone, rectangle panel, clock) on a chosen
background (the house navy/amber style, a flat/gradient colour, or an
imported image), instead of the branding studio's fixed heading/subheading/
poster layout. Save a template (background + element list) and render it
into a playable clip on demand — the studio's "generate once, cache/store,
air via Control Desk" card creator (superseded the old branding-card tool).

Every element is a bounding box — {x_frac, y_frac, w_frac, h_frac}, all
fractions (0-1) of the 1280x720 canvas — so it can be freely dragged AND
resized from the web UI, rather than picked from a fixed 3x3 anchor grid and
small/medium/large preset. Z-order is simply list order (later elements
draw on top).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from playout.asset_pipeline import COLOR_ARGS

logger = logging.getLogger(__name__)

_REGISTRY_PATH = Path("config/producer_templates.json")

def _channel_config(filename: str) -> Path:
    """A config file for the channel on air, falling back to the shared one.

    Producer cards are rendered FOR a channel — its listings, its DOG, its
    branding — so reading config/x.json directly put the wrong station on the
    card the moment a second channel existed."""
    try:
        import channels
        return Path(channels.config_path(filename))
    except Exception:  # noqa: BLE001
        return Path("config") / filename


def _registry_path() -> Path:
    """The Producer card templates for this channel.

    Resolved per CHANNEL, falling back to the shared file — see
    channels.config_path. A station with one channel, or a channel that has not
    overridden this, lands on exactly the file it always used.

    Resolved per CALL rather than cached at import: a channel change moves the
    file, and a module-level constant captured at startup would keep the
    station on the config of whichever channel happened to boot first."""
    try:
        import channels
        return Path(channels.config_path("producer_templates.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _REGISTRY_PATH


def _registry_write_path() -> Path:
    """Where a SAVE goes. Reads fall back to the shared file
    (_registry_path); a write must not, or editing one channel would overwrite
    another's. See channels.config_write_path."""
    try:
        import channels
        return Path(channels.config_write_path("producer_templates.json"))
    except Exception:  # noqa: BLE001
        return _REGISTRY_PATH

_STORE_DIR = Path("graphics/producer")
_DYNAMIC_DIR = Path("graphics/producer_dynamic")
_FONTS_DIR = Path("fonts")

WIDTH, HEIGHT, FPS = 1280, 720, 25
# Frame rate for a card that is a still with no fade — see _encode_held_clip.
_STILL_FPS = 5

# House colours — same palette as title_card.py. Used as the default
# background ("house" type) and as fallbacks when a colour field is missing.
_NAVY = (10, 20, 32)
_NAVY_LIGHT = (20, 40, 62)
_AMBER = (240, 168, 48)
_CREAM = (245, 240, 225)

_DEFAULT_FONT = "fonts/Courier-Bold.ttf"

ELEMENT_TYPES = ("text", "image", "logo", "rect", "clock", "countdown")
FIT_MODES = ("cover", "contain", "stretch")
BACKGROUND_TYPES = ("house", "color", "image", "transparent")
IMAGE_SOURCES = ("static", "poster", "weather_map", "weather_chart", "station_logo", "film")

# A template tagged with one of these "kinds" is offered to the matching
# automatic playout junction (see render_for_context) instead of that
# junction's built-in title_card.py layout. A template can carry any
# combination of kinds — the same design can serve several roles at once.
# "evening_promo" (the static multi-programme round-up) isn't offered here: its
# layout is inherently a list of items, which doesn't fit this single-
# poster/single-title box model, so it stays on the built-in renderer only.
CARD_KINDS = ("break_cap", "promo", "weather", "weather_map", "weather_5day",
              "testcard", "startup", "clock", "holder", "catchup",
              "promo_strap", "promo_lineup", "film_window", "startup_more", "standby")
# Kinds renamed after templates were already designated for them. _load_registry
# rewrites the old name to the new one on read, so a template tagged before the
# rename keeps working (and is written back under the new name the next time it
# is saved) rather than silently falling back to the built-in card.
_LEGACY_CARD_KINDS = {"iba": "startup"}
CARD_KIND_LABELS = {
    "break_cap": "End of part / break card",
    "promo": "Coming up next (now & next)",
    "weather": "Weather (cut manually from Control Desk)",
    "weather_map": "Weather map (the drawn regional chart)",
    "weather_5day": "Weather — the outlook (five day)",
    "testcard": "Test card (replaces the colour bars everywhere a test card shows)",
    "startup": "Start-up caption (replaces the pre-transmission engineering slide)",
    "clock": "Clock (replaces the on-air / Control Desk clock face)",
    "holder": "Holder (shown while a junction sequence builds — replaces the fallback ident)",
    "catchup": "Catch-up ident (shown before a programme played back from the guide)",
    "promo_strap": "Promo reel: title strap over the clips (use a transparent background)",
    "promo_lineup": "Promo reel: the evening's line-up at the end",
    "startup_more": "Start-up: a further card, such as the transmitters or the day's programmes",
    "standby": "Standby or breakdown (shown while the channel has nothing to show)",
    "film_window": "Film in a window, such as the anthem at closedown (add a picture set to Film)",
}

# --- Which templates a sequence step may draw from --------------------------
# A `promo` or `card` sequence step can pick one template by name, or draw one
# at RANDOM from its pool. These are the pools, defined ONCE here because both
# the engine (direct_playout._pick_producer_template) and the Sequence Builder
# need the same answer — a second copy in the browser is how the two would
# drift apart.
#
# FURNITURE is the part that matters. A test card, a clock, a holder or a
# start-up caption is station plumbing that some OTHER path puts on screen at
# the moment it belongs; drawing one at random into a programme junction would
# put the colour bars in the middle of the evening. They are excluded from
# every random draw and from both pickers — a template tagged for one of these
# is reached through the step type that owns it (`testcard`, `clock`, …).
FURNITURE_KINDS = ("testcard", "startup", "clock", "holder", "catchup",
                   "promo_strap", "promo_lineup", "film_window", "startup_more",
                   "weather", "weather_map", "weather_5day", "standby")


def template_pool(template: Dict[str, Any]) -> str:
    """Which sequence-step pool this template belongs to: "promo" (it carries
    the `promo` kind), "furniture" (see FURNITURE_KINDS) or "card" (everything
    else). Furniture is tested FIRST: a card tagged both `clock` and `promo` is
    a clock, and must not be drawn as a promo mid-junction."""
    kinds = set(template.get("kinds") or [])
    if kinds & set(FURNITURE_KINDS):
        return "furniture"
    # A card that DRAWS A CLOCK is a clock whether or not anybody tagged it —
    # the same content-based test _card_with_default_vo uses to keep the
    # continuity line off a sign-off clock, for the same reason. This station's
    # "Channel A Clock" carries no kinds at all, and without this a random card step
    # could deal the closedown clock into the middle of the evening.
    try:
        if _template_is_time_sensitive(template):
            return "furniture"
    except Exception:  # noqa: BLE001 — an odd template is just a card
        pass
    return "promo" if "promo" in kinds else "card"


# {registry path: (stat stamp, {template id: pool})}. Keyed on the file's own
# mtime/size, so an edit in Producer is picked up on the next call and nothing
# has to remember to invalidate this — the same rule duration_cache uses.
_POOL_CACHE: Dict[str, Any] = {}


def template_pools() -> Dict[str, str]:
    """{template id: pool} for this channel, computed once per registry state.

    Exists because working a pool out is not free and the answer was being
    recomputed on the playout thread. saved_sequences.normalise_step asks
    "is this a promo?" for every legacy `card` step it migrates, and this
    station has four of them, so every read of the sequence registry re-read
    and re-parsed the 15 KB producer registry FOUR times: measured at 4.9 ms
    per list_sequences() and 5.4 ms per sequence_for_moment(), the latter on
    the junction path. Cached, both drop to the cost of one stat.

    Not cached at import — a channel change moves the file, and template_pool
    also reads each template's content, so the answer is per channel AND per
    edit."""
    p = _registry_path()
    try:
        st = p.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None          # unreadable: fall through and recompute each time
    key = str(p)
    hit = _POOL_CACHE.get(key)
    if stamp is not None and hit is not None and hit[0] == stamp:
        return hit[1]
    pools = {t.get("id"): template_pool(t) for t in _load_registry() if t.get("id")}
    _POOL_CACHE[key] = (stamp, pools)
    return pools


def templates_in_pool(pool: str) -> List[Dict[str, Any]]:
    """The templates a `promo` or `card` step may draw at RANDOM.

    Random only, and that is the whole point of it. The pools are DISJOINT
    here, or "random promo" and "random card" would mean the same thing on a
    station with a handful of templates — the blurring the three-way split
    exists to undo — and furniture is excluded, or the evening gets the test
    card dealt into it.

    NAMING one template is a different question with a different answer:
    everything is nameable, furniture included. A weather card is furniture and
    must never be drawn at random, but placing one by hand is exactly how a
    forecast run is built. The Sequence Builder's picker therefore lists the
    whole registry and groups it by template_pool, rather than calling this."""
    return [t for t in _load_registry() if template_pool(t) == pool]


# Every {token} a text element can use, in the order the help list shows them.
# `sample` doubles as the editor's live-preview value (render_preview_png), so a
# card being designed never shows a raw placeholder. `derived` marks the ones
# this module works out for itself at render time (see _derive_tokens) rather
# than the playout caller having to pass them.
TOKENS: List[Dict[str, Any]] = [
    {"name": "title", "sample": "SAMPLE PROGRAMME TITLE",
     "desc": "The programme this card belongs to."},
    {"name": "heading", "sample": "END OF PART 1",
     "desc": "The wording playout chose for this card — \"END OF PART 1\" before a break, "
             "\"PART 2\" coming back. Use the part tokens below to word it yourself."},
    {"name": "subheading", "sample": "Then: The Next Show",
     "desc": "The card's secondary line — usually what follows this programme."},
    {"name": "after_title", "sample": "The Next Show",
     "desc": "The programme that comes AFTER the one being promoted."},
    {"name": "next_title", "sample": "The Next Show", "derived": True,
     "desc": "Same as {after_title}; a friendlier name for it."},
    {"name": "time", "sample": "20:00",
     "desc": "Start time of the programme being promoted, 24-hour."},
    {"name": "time_12h", "sample": "8.00pm", "derived": True,
     "desc": "The same time written the way an announcer says it."},
    {"name": "station_name", "sample": "Example Television", "derived": True,
     "desc": "This station's name."},
    {"name": "station_short", "sample": "ETV", "derived": True,
     "desc": "This station's short name — the one that goes in a corner or under a clock. "
             "Use this rather than typing the letters, so the card still reads right if the "
             "station is ever renamed."},

    # --- the evening's line-up, on a promo reel (promo_reels.py) -----------
    *[tok for i, (at, what) in enumerate((
        ("19:35", "French Fields"), ("20:20", "Morecambe and Wise"), ("21:30", "The Late Film"),
        ("23:15", "The Professionals"), ("", "")), 1) for tok in (
        {"name": f"promo{i}_time", "sample": at,
         "desc": f"Promo reel line-up: when programme {i} starts. Blank when there are fewer."},
        {"name": f"promo{i}_title", "sample": what,
         "desc": f"Promo reel line-up: the name of programme {i}. Blank when there are fewer."})],

    # --- the day's listings ----------------------------------------------
    {"name": "listings", "sample": "19:00  The Nine O'Clock News\n19:30  Coronation Street",
     "derived": True,
     "desc": "Today's programmes from now onwards, one per line, as \"19:00  Programme\" — "
             "the same rounded times as teletext page 200. Capped at 8 so it fits a card; "
             "use the numbered form below to show more."},
    {"name": "listings_today", "sample": "09:00  Breakfast\n09:50  The Real O'Neals",
     "derived": True,
     "desc": "The same, but the whole day from the top rather than from now — for a "
             "\"today on this channel\" card shown in the morning."},
    {"name": "listings_1_10", "sample": "09:00  Breakfast\n09:50  The Real O'Neals",
     "derived": True,
     "desc": "Any numbered slice: {listings_1_10}, {listings_11_20} and so on, counting "
             "from 1 and including both ends. Use these to spread a long day across "
             "several text boxes, or several cards, instead of squeezing it into one. "
             "{listings_today_1_10} slices the whole day the same way. A range past the "
             "end of the day is simply blank."},

    # --- part / break position -------------------------------------------
    {"name": "part", "sample": "1",
     "desc": "Which part of the programme has just finished, on an end-of-part card."},
    {"name": "next_part", "sample": "2",
     "desc": "The part about to resume, on a coming-back card."},
    {"name": "parts_total", "sample": "5",
     "desc": "How many parts this programme is being split into altogether."},
    {"name": "part_phrase", "sample": "End of Part 1", "derived": True,
     "desc": "\"End of Part 1\" or \"Part 2\", whichever side of the break this card is — "
             "let the system decide the wording."},

    # --- when ------------------------------------------------------------
    {"name": "daypart", "sample": "this evening", "derived": True,
     "desc": "\"this morning\" / \"this afternoon\" / \"this evening\" / \"tonight\" / "
             "\"overnight\", from the time the card is for."},
    {"name": "when", "sample": "This Evening", "derived": True,
     "desc": "Like {daypart} but capitalised for a heading, and \"Tomorrow\" when the "
             "programme is on the other side of midnight."},
    {"name": "day", "sample": "Thursday", "derived": True,
     "desc": "Day of the week the card is for."},
    {"name": "date", "sample": "30 July", "derived": True,
     "desc": "Date the card is for."},

    # --- live weather -----------------------------------------------------
    # Filled from the real Open-Meteo feed (weather_report.py) whenever a card
    # is rendered, so a weather card shows the actual forecast rather than
    # whatever was true when it was designed. Same 15-minute cache the teletext
    # weather page uses. Any figure the feed didn't give renders blank.
    {"name": "weather_location", "sample": "Your Town", "derived": True,
     "desc": "The town the forecast is for (the teletext weather location)."},
    {"name": "weather_now", "sample": "16\u00b0C", "derived": True,
     "desc": "Temperature right now."},
    {"name": "weather_condition", "sample": "clear", "derived": True,
     "desc": "What it's doing right now — clear, cloudy, showers..."},
    {"name": "weather_wind", "sample": "5 mph", "derived": True,
     "desc": "Current wind speed."},
    {"name": "weather_high", "sample": "24\u00b0C", "derived": True,
     "desc": "Today's high."},
    {"name": "weather_low", "sample": "14\u00b0C", "derived": True,
     "desc": "Today's low."},
    {"name": "weather_rain", "sample": "0%", "derived": True,
     "desc": "Today's chance of rain."},
    {"name": "weather_tomorrow_condition", "sample": "cloudy", "derived": True,
     "desc": "Tomorrow's outlook."},
    {"name": "weather_tomorrow_high", "sample": "26\u00b0C", "derived": True,
     "desc": "Tomorrow's high."},
    {"name": "weather_tomorrow_low", "sample": "15\u00b0C", "derived": True,
     "desc": "Tomorrow's low."},
    {"name": "weather_tomorrow_rain", "sample": "0%", "derived": True,
     "desc": "Tomorrow's chance of rain."},
    {"name": "outlook_heading", "sample": "THE OUTLOOK", "derived": True,
     "desc": "Outlook card heading — follows the range being shown (THE OUTLOOK, TODAY & TONIGHT, ...)."},
]

_PREVIEW_SAMPLE_CONTEXT = {t["name"]: t["sample"] for t in TOKENS}

# --- Which {tokens} actually fill on which card -----------------------------
# A token with nothing behind it is NOT blanked: _substitute_tokens leaves the
# literal "{time}" on screen (deliberately — a silently vanishing line is worse
# to debug than a visible one). And the editor's preview fills EVERY token from
# _PREVIEW_SAMPLE_CONTEXT so a design never shows raw placeholders while you
# work on it. Put those together and a card can look perfect in the editor and
# go out with "{time}" across it, which is exactly what happened.
#
# So the knowledge of what each card is given has to live somewhere the UI can
# read. This is that: the context keys each CALL SITE really passes. Keep it in
# step with them — advert_planner (break_cap), next_slide (promo),
# direct_playout's weather branch, playout/testcard, playout/startup_caption.
KIND_CONTEXT_KEYS = {
    "break_cap":    ("heading", "title", "subheading", "image_path",
                     "part", "next_part", "parts_total"),
    "promo":        ("title", "subheading", "time", "after_title", "image_path"),
    "weather":      ("heading", "segment"),
    "weather_map":  ("heading", "segment"),
    "weather_5day": ("heading", "segment"),
    "testcard":     (),
    "startup":      (),
    "clock":        (),
    "holder":       (),
    "standby":      (),
    # The programme being caught up, when it originally went out, and its
    # poster — everything a "Channel A Catch-up" card would want to say about the
    # thing that is about to start.
    "catchup":      ("title", "subheading", "time", "image_path"),
    # Drawn by promo_reels.py when it makes the evening's reels: the strap once
    # for each clip, the line-up once with a still from the last of them.
    "promo_strap":  ("title", "time"),
    "film_window":  (),
    "promo_lineup": ("time", "image_path",
                     *[f"promo{i}_{what}" for i in range(1, 6) for what in ("time", "title")]),
}


def tokens_for_kind(kind: str) -> Dict[str, List[str]]:
    """{"fills": [...], "never": [...]} for one card kind.

    Computed rather than written down, by running a sample context through the
    real _derive_tokens/_substitute_tokens. Hand-maintaining a second list
    would drift from the code the moment a call site gained a value — and a
    guard that is subtly wrong about what fills is worse than none."""
    ctx = {k: _PREVIEW_SAMPLE_CONTEXT.get(k, "x") for k in KIND_CONTEXT_KEYS.get(kind, ())}
    ctx.setdefault("station_name", _station_name())
    # render_for_context merges the live forecast into EVERY card, whatever its
    # kind, so the weather tokens are available on all of them — a break card
    # can legitimately carry the current temperature.
    try:
        import weather_report
        for k, v in weather_report.tokens().items():
            ctx.setdefault(k, v)
    except Exception:  # noqa: BLE001
        for t in TOKENS:
            if t["name"].startswith("weather_"):
                ctx.setdefault(t["name"], t["sample"])
    resolved = _derive_tokens(dict(ctx))
    fills, never = [], []
    for t in TOKENS:
        name = t["name"]
        (fills if _substitute_tokens("{%s}" % name, resolved) != "{%s}" % name
         else never).append(name)
    return {"fills": fills, "never": never}


def token_reference() -> Dict[str, Any]:
    """Everything the editor needs to document tokens and warn about them:
    the tokens themselves, and which fill for each kind."""
    return {
        "tokens": [{"name": t["name"], "desc": t.get("desc", ""),
                    "sample": t.get("sample", "")} for t in TOKENS],
        "kinds": {k: tokens_for_kind(k) for k in CARD_KINDS},
        "universal": sorted(set.intersection(
            *[set(tokens_for_kind(k)["fills"]) for k in CARD_KINDS])) if CARD_KINDS else [],
    }


def _ordinal_time_phrase(hhmm: str) -> str:
    """"20:00" -> "8.00pm" — how a continuity announcer writes a time."""
    try:
        h, m = (int(x) for x in str(hhmm).split(":")[:2])
    except Exception:  # noqa: BLE001
        return str(hhmm or "")
    suffix = "am" if h < 12 else "pm"
    h12 = h % 12 or 12
    return f"{h12}.{m:02d}{suffix}"


def _daypart_for(hour: int) -> str:
    if hour < 6:
        return "overnight"
    if hour < 12:
        return "this morning"
    if hour < 17:
        return "this afternoon"
    if hour < 21:
        return "this evening"
    return "tonight"


class _LazyToken:
    """A token value worked out only if something actually asks for it.

    Most cards never mention {listings}, and reading + sorting the schedule for
    every render of every card would be work done for nothing.

    The catch, and it is the whole reason this is a class and not a lambda: a
    token that IS used has to reach the render cache key as its real text. A
    plain object would land in the key as "<object at 0x7f…>", a fresh address
    every render, and the card would re-encode every single time — which is
    exactly the fault fixed earlier today (see _render_context_fingerprint).
    So __repr__ resolves too, and the value is computed once and kept."""

    __slots__ = ("_fn", "_value")

    def __init__(self, fn: Callable[[], str]):
        self._fn = fn
        self._value: Optional[str] = None

    def __str__(self) -> str:
        if self._value is None:
            try:
                self._value = self._fn() or ""
            except Exception:  # noqa: BLE001 — a token must never sink a render
                logger.exception("Producer: lazy token failed")
                self._value = ""
        return self._value

    # Deliberately NOT defining __eq__: _substitute_tokens leaves a token as
    # the literal "{name}" when its value is None or "", and an empty listing
    # should render as nothing rather than putting "{listings}" on air.
    __repr__ = __str__


# How many programmes a {listings} token will put on a card. A full day runs to
# 20-40 slots — far more than fits, and a card crammed with forty lines in 6pt
# is not a listing, it is a wall. Teletext page 200 paginates instead; a card
# gets the next few, which is what a continuity slide actually shows.
_LISTINGS_MAX_LINES = 8


def _day_listing_lines(from_now: bool = True,
                       when: Optional[datetime] = None) -> List[str]:
    """Today's programmes as "7.00  Programme Title" lines. Uncapped — the
    callers decide how many they want, and {listings_11_20} needs to reach
    past whatever {listings} would have shown.

    Same shape and the same rounded times as teletext page 200 (see
    teletext_service._listings) — a listing should not read differently
    depending on which surface it turns up on. Reads config/schedule.json
    directly rather than going through the scheduler, so a card can be
    rendered by the web UI with no playout engine running.

    `from_now` gives what is still to come, which is what a card shown at
    eight in the evening should say; False gives the day from the top."""
    now = when or datetime.now()
    try:
        # THIS channel's listings — a {listings} token on a card must show
        # the station the card is for, not whichever schedule happens to be
        # the shared one.
        sched = json.loads(_channel_config("schedule.json").read_text())
    except Exception:  # noqa: BLE001 — no schedule is simply no listing
        logger.debug("Listings token: no readable schedule", exc_info=True)
        return []
    day = now.strftime("%A").lower()
    slots = [s for s in (sched.get(day) or []) if not s.get("disabled")]

    def mins(s):
        try:
            h, m = str(s.get("time", "0:00")).split(":")[:2]
            return int(h) * 60 + int(m)
        except (ValueError, TypeError):
            return 0

    slots.sort(key=mins)
    if from_now:
        cutoff = now.hour * 60 + now.minute
        slots = [s for s in slots if mins(s) >= cutoff]
    try:
        import listing_times
        step = listing_times.rounding_step()
        fmt = lambda t: listing_times.round_hhmm(t, step)  # noqa: E731
    except Exception:  # noqa: BLE001
        fmt = lambda t: t  # noqa: E731

    out = []
    for s in slots:
        title = (s.get("title") or "").strip() or \
            str(s.get("type") or "").replace("_", " ").title()
        out.append(f"{fmt(str(s.get('time') or ''))}  {title}")
    return out


def _day_listings(from_now: bool = True, max_lines: int = _LISTINGS_MAX_LINES,
                  when: Optional[datetime] = None) -> str:
    """The first `max_lines` of _day_listing_lines, newline-separated."""
    return "\n".join(_day_listing_lines(from_now=from_now, when=when)[:max_lines])


# {listings_1_10}, {listings_11_20}, {listings_today_1_20} — an inclusive,
# 1-based slice, so a long day can be split across several text elements (or
# several cards) instead of being squeezed into one. \w in the token regex
# already covers digits and underscores, so these need no new syntax.
_LISTINGS_RANGE_RE = re.compile(r"^listings(_today)?_(\d+)_(\d+)$")


def _listings_token(name: str, context: Dict[str, Any]) -> Optional[str]:
    """Resolve a ranged listings token, or None if `name` is not one.

    Computed on demand rather than pre-populated: there is no sensible set of
    ranges to put in every context up front, and the fingerprint that builds
    the render cache key resolves each token the template actually names
    through this same path — so a card asking for 11-20 keys on those ten
    lines, and re-renders when they change."""
    m = _LISTINGS_RANGE_RE.match(name or "")
    if not m:
        return None
    whole_day, first, last = m.group(1), int(m.group(2)), int(m.group(3))
    lines = _day_listing_lines(from_now=not whole_day,
                               when=context.get("clock_dt"))
    # 1-based and inclusive, because that is how someone says "items 1 to 10".
    # A range past the end of the day is simply empty, not an error — the last
    # card in a set stops having anything to say, which is correct.
    return "\n".join(lines[max(0, first - 1):max(0, last)])


def _derive_tokens(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Fill in the tokens this module can work out itself, so a caller only has
    to supply what's genuinely specific to its card (the programme, the part
    number). Never overwrites something the caller did supply."""
    out = dict(ctx)
    now = out.get("clock_dt") or datetime.now()

    out.setdefault("station_name", _station_name())
    out.setdefault("station_short", _station_short())
    out.setdefault("next_title", out.get("after_title") or "")

    t = str(out.get("time") or "").strip()
    if t:
        out.setdefault("time_12h", _ordinal_time_phrase(t))

    # The hour this card is ABOUT: the promoted programme's, else now.
    hour = now.hour
    try:
        if t:
            hour = int(t.split(":")[0])
    except (ValueError, IndexError):
        pass
    out.setdefault("daypart", _daypart_for(hour))
    # Crossing midnight: a card made late at night for an early-hours programme
    # is talking about tomorrow, which is the distinction an announcer makes.
    tomorrow = bool(t) and hour < 6 <= now.hour
    out.setdefault("when", "Tomorrow" if tomorrow else out["daypart"].title())
    when_dt = now + timedelta(days=1) if tomorrow else now
    out.setdefault("day", when_dt.strftime("%A"))
    out.setdefault("date", when_dt.strftime("%-d %B"))

    # The day's programming, for a listings/continuity card. Worked out lazily
    # only if the template actually asks for it — reading and sorting the
    # schedule on every card render, for the many that never mention it, would
    # be work done for nothing.
    if "listings" not in out:
        out["listings"] = _LazyToken(lambda: _day_listings(from_now=True, when=when_dt))
    if "listings_today" not in out:
        out["listings_today"] = _LazyToken(lambda: _day_listings(from_now=False, when=when_dt))

    # "End of Part 1" / "Part 2" — whichever side of the break this card sits.
    part, nxt = out.get("part"), out.get("next_part")
    if nxt not in (None, ""):
        out.setdefault("part_phrase", f"Part {nxt}")
    elif part not in (None, ""):
        out.setdefault("part_phrase", f"End of Part {part}")
    return out


def _substitute_tokens(text: str, context: Dict[str, Any]) -> str:
    def repl(m):
        name = m.group(1)
        val = context.get(name)
        if val is None:
            # {listings_1_10} and friends can't be pre-populated — there is no
            # sensible set of ranges to put in every context — so they resolve
            # here, on demand, by name.
            ranged = _listings_token(name, context)
            if ranged is not None:
                return ranged
        if val == "":
            # Known, with nothing to show: the rows a three-day outlook doesn't
            # use went out as "{day4_label}" (2026-12-09). Only a token nobody
            # filled in at all stays visible.
            return ""
        return str(val) if val is not None else m.group(0)
    return re.sub(r"\{(\w+)\}", repl, text or "")


def _station_name() -> str:
    try:
        import station_identity
        return station_identity.name()
    except Exception:  # noqa: BLE001
        return ""


def _station_short() -> str:
    """The on-screen abbreviation ("ETV"), as against the full name ("ETV
    Television"). Cards want the short form far more often — it is what sits
    in a corner or under a clock — and until now a template had no way to ask
    for it, so designs hard-coded it and stopped travelling."""
    try:
        import station_identity
        return station_identity.short() or _station_name()
    except Exception:  # noqa: BLE001
        return ""


def _station_logo_path() -> str:
    """The configured station logo file, or "" when none is set or it isn't
    reachable. Never raises: the logo may live on a NAS, and Path.exists()
    raises rather than returning False on an unreachable mount."""
    try:
        import station_identity
        path = station_identity.logo_path()
    except Exception:  # noqa: BLE001
        return ""
    if not path:
        return ""
    try:
        return path if Path(path).exists() else ""
    except OSError:
        return ""


def list_available_fonts() -> List[Dict[str, str]]:
    """Font files sitting in fonts/ (.ttf/.otf), for the font-family picker.
    Anywhere-on-disk fonts can still be used by pasting a path in the UI —
    this list is just the convenient "already here" set."""
    if not _FONTS_DIR.is_dir():
        return []
    out = []
    for p in sorted(_FONTS_DIR.iterdir()):
        if p.suffix.lower() in (".ttf", ".otf"):
            out.append({"name": p.stem, "path": str(p)})
    return out


def import_font(source_path: str) -> Optional[Dict[str, str]]:
    """Copy a .ttf/.otf file (anywhere on disk — e.g. the NAS) into fonts/ so
    it's permanently available in the font picker without needing that
    source location mounted at render time. Keeps the original filename;
    if a same-named-but-different file is already there, suffixes the copy
    rather than overwriting it."""
    src = Path(source_path)
    if src.suffix.lower() not in (".ttf", ".otf") or not src.is_file():
        logger.warning("Producer: refusing to import non-font path %r", source_path)
        return None
    _FONTS_DIR.mkdir(parents=True, exist_ok=True)
    dest = _FONTS_DIR / src.name
    if dest.exists():
        try:
            if dest.read_bytes() == src.read_bytes():
                return {"name": dest.stem, "path": str(dest)}  # already imported, identical
        except OSError:
            pass
        dest = _FONTS_DIR / f"{src.stem}_{uuid.uuid4().hex[:6]}{src.suffix}"
    try:
        shutil.copyfile(src, dest)
    except OSError as e:
        logger.error("Producer: font import failed for %r: %s", source_path, e)
        return None
    return {"name": dest.stem, "path": str(dest)}


# Images uploaded from the browser, for use as a card's image_path. Kept apart
# from graphics/ generally so an upload is never confused with a generated
# asset, and outside cache/ so nothing prunes a picture a card depends on.
UPLOAD_DIR = Path("graphics/uploaded")
UPLOAD_MAX_BYTES = 25 * 1024 * 1024
_UPLOAD_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def _safe_upload_name(filename: str) -> str:
    """A filename that cannot escape UPLOAD_DIR or surprise a shell.

    Deliberately not just Path(...).name: a browser can send anything, and the
    name reaches the filesystem AND a card's stored image_path. Keeps letters,
    digits, dot, dash and underscore, collapses everything else, and refuses a
    leading dot so an upload can't become a hidden file."""
    base = Path(str(filename or "")).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).lstrip(".")
    stem, _, ext = cleaned.rpartition(".")
    stem = (stem or cleaned)[:80] or "image"
    return f"{stem}.{ext.lower()}" if ext else stem


def list_uploaded_images() -> List[Dict[str, Any]]:
    """What has been uploaded, newest first, for the designer's picker."""
    try:
        entries = sorted((p for p in UPLOAD_DIR.iterdir() if p.is_file()),
                         key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []
    out = []
    for p in entries:
        if p.suffix.lower() not in _UPLOAD_EXTS:
            continue
        try:
            out.append({"name": p.name, "path": str(p),
                        "size_kb": max(1, round(p.stat().st_size / 1024))})
        except OSError:
            continue
    return out


def save_uploaded_image(data: bytes, filename: str) -> Dict[str, Any]:
    """Store an uploaded image and return what a card's image_path should be.

    Raises ValueError with a message meant for the operator to read.

    The bytes are opened as an image before anything is written, so a file that
    merely ends in .png but isn't one is refused here rather than turning into
    a card that silently fails to draw at a junction.

    An existing name is never overwritten — identical content reuses the file,
    different content gets a suffixed name, exactly as import_font does. That
    is not only politeness about someone else's picture: a card's render cache
    key includes its image_path but not the image's CONTENT, so swapping a
    different picture in under the same name would leave every card that uses
    it showing the old one until something else moved the key. A new name is a
    new key."""
    name = _safe_upload_name(filename)
    ext = Path(name).suffix.lower()
    if ext not in _UPLOAD_EXTS:
        raise ValueError(f"{ext or 'That file type'} isn't an image — "
                         f"use {', '.join(sorted(_UPLOAD_EXTS))}")
    if not data:
        raise ValueError("That file was empty")
    if len(data) > UPLOAD_MAX_BYTES:
        raise ValueError(f"That image is {len(data) / 1024 ** 2:.1f} MB — "
                         f"the limit is {UPLOAD_MAX_BYTES // 1024 ** 2} MB")
    import io
    from PIL import Image
    try:
        Image.open(io.BytesIO(data)).verify()          # verify() spends the object,
        img = Image.open(io.BytesIO(data))             # so reopen to read its size
        width, height = img.size
    except Exception as e:  # noqa: BLE001
        raise ValueError("That file isn't a readable image") from e

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    dest = UPLOAD_DIR / name
    if dest.exists():
        try:
            if dest.read_bytes() == data:
                return {"name": dest.name, "path": str(dest),
                        "width": width, "height": height, "reused": True}
        except OSError:
            pass
        dest = UPLOAD_DIR / f"{Path(name).stem}_{uuid.uuid4().hex[:6]}{ext}"
    try:
        dest.write_bytes(data)
    except OSError as e:
        logger.error("Producer: could not save uploaded image %r: %s", name, e)
        raise ValueError("Could not save that image — check the server log") from e
    logger.info("Producer: uploaded image %s (%dx%d, %.0f kB)",
                dest, width, height, len(data) / 1024)
    return {"name": dest.name, "path": str(dest),
            "width": width, "height": height, "reused": False}


# ---------------------------------------------------------------- weather symbols
# Drawn rather than shipped as image files, for the same reason the test card
# and the weather map's landmass are drawn: nothing to install, nothing to lose
# off a NAS at render time, and it scales to whatever box the designer draws
# without going soft. Bold shapes and flat fills — this is a 625-line picture
# seen from a sofa, not an app icon.
_SYM_SUN = (247, 202, 70, 255)
_SYM_CLOUD = (238, 240, 245, 255)
_SYM_CLOUD_DARK = (176, 184, 198, 255)
_SYM_RAIN = (96, 172, 232, 255)
_SYM_SNOW = (232, 244, 255, 255)
_SYM_BOLT = (250, 214, 92, 255)

# Every condition weather_report can produce (its _SPOKEN table), mapped onto a
# symbol. Unknown wording falls back to cloud: a wrong-but-plausible sky reads
# as weather, whereas a blank box reads as a fault.
_CONDITION_SYMBOLS = (
    ("thunder", ("thunder", "thundery", "storm")),
    ("snow", ("snow", "sleet", "snow grains", "snow showers")),
    ("heavy_rain", ("heavy rain", "heavy showers", "freezing rain", "icy drizzle")),
    ("showers", ("shower",)),
    ("rain", ("rain",)),
    ("drizzle", ("drizzl",)),
    ("fog", ("fog", "mist", "murky", "haze")),
    ("sun", ("clear", "sunny", "fine")),
    ("sun_cloud", ("partly", "mostly cloudy")),
    ("cloud", ("cloud", "overcast", "dull")),
)


def symbol_for_condition(condition: Optional[str]) -> str:
    """Which symbol a forecast's wording calls for. Matched on substrings and
    most-specific first, so "heavy rain" doesn't merely match "rain" and
    "mostly clear" doesn't land on "cloudy"."""
    text = str(condition or "").strip().lower()
    if not text:
        return "cloud"
    for symbol, needles in _CONDITION_SYMBOLS:
        if any(n in text for n in needles):
            return symbol
    return "cloud"


def _draw_sun(draw, cx: float, cy: float, r: float, rays: bool = True) -> None:
    if rays:
        import math
        for i in range(8):
            a = math.radians(i * 45)
            x0, y0 = cx + math.cos(a) * r * 1.35, cy + math.sin(a) * r * 1.35
            x1, y1 = cx + math.cos(a) * r * 1.95, cy + math.sin(a) * r * 1.95
            draw.line((x0, y0, x1, y1), fill=_SYM_SUN, width=max(3, int(r * 0.22)))
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=_SYM_SUN)


def _draw_cloud(draw, x: float, y: float, w: float, h: float,
                colour=_SYM_CLOUD) -> None:
    """A cloud as three overlapping discs on a flat base — the shape everyone
    draws, and it stays legible when it is only 40 pixels across."""
    r_big = h * 0.52
    r_mid = h * 0.40
    r_sml = h * 0.34
    base_y = y + h
    draw.ellipse((x, base_y - r_sml * 2, x + r_sml * 2, base_y), fill=colour)
    draw.ellipse((x + w * 0.20, base_y - r_big * 2, x + w * 0.20 + r_big * 2, base_y), fill=colour)
    draw.ellipse((x + w - r_mid * 2, base_y - r_mid * 2, x + w, base_y), fill=colour)
    draw.rectangle((x + r_sml, base_y - r_sml * 1.1, x + w - r_mid, base_y), fill=colour)


def _draw_drops(draw, x: float, y: float, w: float, h: float, count: int,
                colour=_SYM_RAIN) -> None:
    step = w / max(1, count)
    for i in range(count):
        dx = x + step * (i + 0.5)
        draw.line((dx, y, dx - h * 0.35, y + h), fill=colour,
                  width=max(3, int(h * 0.22)))


def _draw_flakes(draw, x: float, y: float, w: float, h: float, count: int) -> None:
    step = w / max(1, count)
    arm = h * 0.28
    for i in range(count):
        cx, cy = x + step * (i + 0.5), y + h * 0.45
        for dx, dy in ((arm, 0), (arm * 0.5, arm * 0.87), (-arm * 0.5, arm * 0.87)):
            draw.line((cx - dx, cy - dy, cx + dx, cy + dy), fill=_SYM_SNOW,
                      width=max(2, int(h * 0.12)))


def render_weather_symbol(condition: Optional[str], size: int = 256):
    """A weather symbol for `condition`, as a transparent RGBA square.

    Returns an image whatever happens — a card that has asked for a sky should
    get one even if the forecast is unavailable, which is why an unknown
    condition draws cloud rather than nothing."""
    from PIL import Image, ImageDraw

    size = max(24, int(size))
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    s = size
    kind = symbol_for_condition(condition)

    if kind == "sun":
        _draw_sun(draw, s * 0.5, s * 0.5, s * 0.24)
        return img
    if kind == "fog":
        _draw_cloud(draw, s * 0.10, s * 0.14, s * 0.80, s * 0.34, _SYM_CLOUD_DARK)
        for i, yy in enumerate((0.66, 0.78, 0.90)):
            inset = s * (0.10 + 0.05 * (i % 2))
            draw.line((inset, s * yy, s - inset, s * yy), fill=_SYM_CLOUD,
                      width=max(3, int(s * 0.05)))
        return img

    # Everything else is a cloud, with a sun behind it when the sky is only
    # partly covered, and whatever is falling out of it underneath.
    if kind in ("sun_cloud", "showers"):
        _draw_sun(draw, s * 0.68, s * 0.30, s * 0.15)
    top = s * 0.20 if kind in ("sun_cloud", "showers") else s * 0.14
    cloud_h = s * 0.34
    _draw_cloud(draw, s * 0.08, top, s * 0.72,
                cloud_h, _SYM_CLOUD_DARK if kind in ("rain", "heavy_rain", "thunder") else _SYM_CLOUD)

    below = top + cloud_h + s * 0.06
    if kind == "drizzle":
        _draw_drops(draw, s * 0.20, below, s * 0.50, s * 0.18, 3)
    elif kind in ("rain", "showers"):
        _draw_drops(draw, s * 0.16, below, s * 0.58, s * 0.24, 4)
    elif kind == "heavy_rain":
        _draw_drops(draw, s * 0.12, below, s * 0.66, s * 0.28, 5)
    elif kind == "snow":
        _draw_flakes(draw, s * 0.16, below, s * 0.58, s * 0.26, 3)
    elif kind == "thunder":
        _draw_drops(draw, s * 0.14, below, s * 0.28, s * 0.24, 2)
        bx, by = s * 0.52, below
        draw.polygon([(bx + s * 0.10, by), (bx, by + s * 0.16),
                      (bx + s * 0.06, by + s * 0.16), (bx - s * 0.02, by + s * 0.32),
                      (bx + s * 0.16, by + s * 0.12), (bx + s * 0.08, by + s * 0.12),
                      (bx + s * 0.17, by)], fill=_SYM_BOLT)
    return img


def _hex_to_rgb(value: Optional[str], default: Tuple[int, int, int]) -> Tuple[int, int, int]:
    if not value:
        return default
    v = value.lstrip("#")
    if len(v) != 6:
        return default
    try:
        return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return default


def _hex_to_rgba(value: Optional[str], default: Tuple[int, int, int], opacity: float = 1.0) -> Tuple[int, int, int, int]:
    r, g, b = _hex_to_rgb(value, default)
    return (r, g, b, max(0, min(255, int(255 * opacity))))


def _box(el: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """An element's pixel bounding box (x0, y0, x1, y1) from its x/y/w/h
    fractions, clamped so it never inverts."""
    x0 = float(el.get("x_frac", 0)) * WIDTH
    y0 = float(el.get("y_frac", 0)) * HEIGHT
    w = max(1.0, float(el.get("w_frac", 0.2)) * WIDTH)
    h = max(1.0, float(el.get("h_frac", 0.1)) * HEIGHT)
    return int(x0), int(y0), int(x0 + w), int(y0 + h)


def _load_font(font_file: Optional[str], px: int):
    from PIL import ImageFont
    path = font_file or _DEFAULT_FONT
    try:
        if Path(path).exists():
            return ImageFont.truetype(path, max(6, px))
    except Exception:  # noqa: BLE001
        pass
    try:
        if Path(_DEFAULT_FONT).exists():
            return ImageFont.truetype(_DEFAULT_FONT, max(6, px))
    except Exception:  # noqa: BLE001
        pass
    return ImageFont.load_default()


def _wrap_lines(draw, text: str, font, max_width: int) -> List[str]:
    """Word-wrap to `max_width`, honouring any newlines already in the text.

    The newline handling matters for {listings}: this used to be a bare
    text.split(), which treats "\\n" as ordinary whitespace and reflows a
    schedule into one grey paragraph. A line break the author (or a token)
    put there is a decision, so each line is wrapped on its own and a blank
    line is kept as a blank line."""
    if not (text or "").strip():
        return []
    # Author-supplied line breaks mean each line is a discrete ITEM, not prose,
    # so a title too long for the box should read as a continuation rather than
    # as the next entry. Without this a listing wrapped to
    #     01:25 The Real ONeals: The
    #     Real Other Woman
    # looks like two programmes. Prose (no newlines) is left alone.
    hanging = "   " if "\n" in text else ""
    lines: List[str] = []
    for para in text.split("\n"):
        words = para.split()
        if not words:
            lines.append("")       # a deliberate blank line, e.g. between blocks
            continue
        cur = words[0]
        for word in words[1:]:
            trial = f"{cur} {word}"
            bbox = draw.textbbox((0, 0), trial, font=font)
            if bbox[2] - bbox[0] <= max_width:
                cur = trial
            else:
                lines.append(cur)
                cur = hanging + word
        lines.append(cur)
    return lines


GRADIENT_DIRECTIONS = ("vertical", "horizontal", "diagonal")


def _gradient_mask(w: int, h: int, direction: str):
    """A w x h single-band ('L') gradient, 0 (black) at the start of
    `direction` fading to 255 (white) at its end — "horizontal" is black on
    the left, white on the right; "diagonal" runs top-left to bottom-right.
    Computed directly (one putdata() call) rather than via PIL's rotate() —
    rotating a small gradient and expand-cropping it to cover the canvas
    left hard-edged solid corners where the rotation exposed new area
    outside the original gradient (PIL fills those with a flat colour, not
    a continuation of the ramp), which showed up as a visible diamond
    artifact on "diagonal"."""
    from PIL import Image
    w, h = max(1, w), max(1, h)
    img = Image.new("L", (w, h))
    if direction == "horizontal":
        row = [round(255 * x / max(1, w - 1)) for x in range(w)]
        img.putdata(row * h)
    elif direction == "diagonal":
        span = (w - 1) + (h - 1) or 1
        img.putdata([round(255 * (x + y) / span) for y in range(h) for x in range(w)])
    else:  # vertical
        img.putdata([v for y in range(h) for v in (round(255 * y / max(1, h - 1)),) * w])
    return img


def _draw_background(img, draw, background: Dict[str, Any]) -> None:
    from PIL import ImageOps
    bg = background or {}
    bg_type = bg.get("type", "house")

    if bg_type == "transparent":
        return   # leave the canvas exactly as _render_frame built it (alpha=0)

    if bg_type == "image" and bg.get("image_path") and Path(bg["image_path"]).exists():
        from PIL import Image
        try:
            photo = Image.open(bg["image_path"]).convert("RGB")
        except Exception as e:  # noqa: BLE001
            logger.warning("Producer: background image failed to load (%s), falling back to house style", e)
            bg_type = "house"
        else:
            fitted = _fit_image(photo, WIDTH, HEIGHT, bg.get("fit", "cover"))
            img.paste(fitted, ((WIDTH - fitted.width) // 2, (HEIGHT - fitted.height) // 2))
            return

    c1 = _hex_to_rgb(bg.get("color1"), _NAVY)
    c2 = _hex_to_rgb(bg.get("color2"), _NAVY_LIGHT if bg_type != "color" else c1)
    direction = bg.get("direction", "vertical")
    if bg_type == "house":
        c1, c2, direction = _NAVY, _NAVY_LIGHT, "vertical"
    mask = _gradient_mask(WIDTH, HEIGHT, direction)
    gradient = ImageOps.colorize(mask, black=c1, white=c2).convert("RGB")
    img.paste(gradient, (0, 0))


def _draw_frame(draw, background: Dict[str, Any]) -> None:
    if not (background or {}).get("frame", True):
        return
    color = _hex_to_rgb((background or {}).get("frame_color"), _AMBER)
    margin = int(WIDTH * 0.035)
    draw.rounded_rectangle([margin, margin, WIDTH - margin, HEIGHT - margin], radius=18, outline=color, width=6)
    draw.rounded_rectangle([margin + 10, margin + 10, WIDTH - margin - 10, HEIGHT - margin - 10],
                           radius=12, outline=color, width=1)


def _fit_image(photo, box_w: int, box_h: int, fit: str):
    from PIL import Image
    box_w, box_h = max(1, box_w), max(1, box_h)
    if fit == "stretch":
        return photo.resize((box_w, box_h))
    ratio, box_ratio = photo.width / photo.height, box_w / box_h
    if fit == "contain":
        if ratio > box_ratio:
            new_w, new_h = box_w, int(box_w / ratio)
        else:
            new_h, new_w = box_h, int(box_h * ratio)
        canvas = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
        resized = photo.resize((max(1, new_w), max(1, new_h))).convert("RGBA")
        canvas.paste(resized, ((box_w - new_w) // 2, (box_h - new_h) // 2), resized)
        return canvas
    # cover (default): fill the box, cropping the overflow
    if ratio > box_ratio:
        new_h, new_w = box_h, int(box_h * ratio)
    else:
        new_w, new_h = box_w, int(box_w / ratio)
    resized = photo.resize((max(1, new_w), max(1, new_h)))
    left, top = (new_w - box_w) // 2, (new_h - box_h) // 2
    return resized.crop((left, top, left + box_w, top + box_h))


EDGE_FADE_SIDES = ("none", "left", "right", "top", "bottom")


def _edge_fade_mask(w: int, h: int, edge: str, amount_frac: float):
    """Alpha mask the size of an image box: fully opaque except a strip
    `amount_frac` of the box's width/height nearest `edge`, which ramps down
    to fully transparent right at that edge — the classic "poster dissolves
    into the backdrop" look (real ETV coming-up-next graphics faded one side
    of the still into the card's background rather than a hard-edged box)."""
    from PIL import Image
    if edge not in ("left", "right", "top", "bottom"):
        return None
    amount_frac = max(0.02, min(1.0, amount_frac))
    mask = Image.new("L", (w, h), 255)
    if edge in ("left", "right"):
        fade_w = max(1, int(w * amount_frac))
        grad = _gradient_mask(fade_w, h, "horizontal")  # 0 at its own left edge -> 255 at its own right edge
        mask.paste(grad if edge == "left" else grad.transpose(Image.FLIP_LEFT_RIGHT),
                  (0 if edge == "left" else w - fade_w, 0))
    else:
        fade_h = max(1, int(h * amount_frac))
        grad = _gradient_mask(w, fade_h, "vertical")  # 0 at its own top edge -> 255 at its own bottom edge
        mask.paste(grad if edge == "top" else grad.transpose(Image.FLIP_TOP_BOTTOM),
                  (0, 0 if edge == "top" else h - fade_h))
    return mask


def _draw_text_element(img, draw, el: Dict[str, Any], context: Optional[Dict[str, Any]] = None) -> None:
    x0, y0, x1, y1 = _box(el)
    box_w, box_h = x1 - x0, y1 - y0
    font = _load_font(el.get("font_file"), int(el.get("font_size", 42)))
    color = _hex_to_rgba(el.get("color"), _CREAM, float(el.get("opacity", 1.0)))
    align = el.get("align", "center")
    valign = el.get("valign", "middle")

    text = _substitute_tokens((el.get("text") or "")[:400], context or {})
    lines = _wrap_lines(draw, text, font, box_w)
    if not lines:
        return
    line_heights = []
    total_h = 0
    for line in lines:
        # Lines of a list are the same distance apart whatever letters are in
        # them (one with a "g" in it used to push the next one down), so that
        # two columns side by side keep level as well.
        bbox = draw.textbbox((0, 0), line if len(lines) == 1 else "Hlg", font=font)
        lh = (bbox[3] - bbox[1]) * 1.25
        line_heights.append(lh)
        total_h += lh

    if valign == "top":
        y = y0
    elif valign == "bottom":
        y = y1 - total_h
    else:
        y = y0 + (box_h - total_h) / 2

    for line, lh in zip(lines, line_heights):
        bbox = draw.textbbox((0, 0), line, font=font)
        lw = bbox[2] - bbox[0]
        if align == "left":
            x = x0
        elif align == "right":
            x = x1 - lw
        else:
            x = x0 + (box_w - lw) / 2
        draw.text((x, y), line, font=font, fill=color)
        y += lh


def _placeholder_box(box_w: int, box_h: int, label: str):
    """A dashed placeholder for an auto-populated image source that has
    nothing to show right now (e.g. "poster" in the editor preview, where
    there's no real programme context yet) — so the zone still reads as
    intentional rather than looking like a broken/empty image."""
    from PIL import Image, ImageDraw
    ph = Image.new("RGBA", (max(1, box_w), max(1, box_h)), (30, 40, 54, 200))
    d = ImageDraw.Draw(ph)
    d.rectangle([2, 2, ph.width - 3, ph.height - 3], outline=(200, 200, 200, 160), width=2)
    font = _load_font(None, max(12, int(min(ph.width, ph.height) * 0.14)))
    bbox = d.textbbox((0, 0), label, font=font)
    d.text(((ph.width - (bbox[2] - bbox[0])) / 2, (ph.height - (bbox[3] - bbox[1])) / 2 - bbox[1]),
          label, font=font, fill=(200, 200, 200, 220))
    return ph


def _draw_image_like_element(img, el: Dict[str, Any], default_path: str = "",
                             context: Optional[Dict[str, Any]] = None,
                             override_image=None) -> None:
    """`override_image` is an already-decoded frame to draw INSTEAD of opening
    this element's file — how an animated source draws a different frame each
    time without the rest of the card knowing anything has changed. Everything
    after the decode (fit, fade edge, paste) is the same code either way, so an
    animation is laid out exactly as the still it replaces."""
    from PIL import Image
    x0, y0, x1, y1 = _box(el)
    box_w, box_h = x1 - x0, y1 - y0
    source = el.get("source", "static")
    context = context or {}

    if override_image is not None:
        photo = override_image.convert("RGBA")
        fitted = _fit_image(photo, box_w, box_h, el.get("fit", "contain")).convert("RGBA")
        img.paste(fitted, (x0 + (box_w - fitted.width) // 2,
                           y0 + (box_h - fitted.height) // 2), fitted)
        return

    if source == "weather_symbol":
        # A sun/cloud/rain symbol matching the forecast, so a weather card can
        # SHOW the sky as well as name it. Which day it reads is the element's
        # own setting ("now", "tomorrow", "day1".."day5"), because a five-day
        # strip wants five symbols on one card, each a different day.
        which = str(el.get("weather_day") or "now").strip().lower()
        key = {"now": "weather_condition",
               "today": "day1_cond",
               "tomorrow": "weather_tomorrow_condition"}.get(which, f"{which}_cond")
        if context.get(key) == "" and which.startswith("day"):
            return              # a day this outlook doesn't cover
        condition = context.get(key) or context.get("weather_condition")
        photo = render_weather_symbol(condition, int(max(box_w, box_h)))
    elif source == "weather_chart":
        # The regional MAP with figures on it. Separate source from
        # "weather_map" (a text summary despite the name) so existing card
        # designs are untouched — see _render_weather_chart_image.
        # The time of day the map depicts rides in on the render context, set
        # by the sequence step ("morning map", "afternoon map"). One template
        # therefore serves every one of them — a station does not want five
        # near-identical map designs to maintain.
        try:
            photo = _render_weather_chart_image(str(context.get("map_when") or "now"))
        except Exception as e:  # noqa: BLE001
            logger.warning("Producer: weather chart render failed: %s", e)
            photo = _placeholder_box(box_w, box_h, "WEATHER MAP")
    elif source == "weather_map":
        try:
            photo = _render_weather_map_image()
        except Exception as e:  # noqa: BLE001
            logger.warning("Producer: weather map render failed: %s", e)
            photo = _placeholder_box(box_w, box_h, "WEATHER")
    elif source == "poster":
        path = context.get("image_path")
        if not path and "image_path" in context:
            return      # on air with no picture: leave the space empty, never "POSTER"
        if path and Path(path).exists():
            try:
                photo = Image.open(path).convert("RGBA")
            except Exception as e:  # noqa: BLE001
                logger.warning("Producer: could not open poster %r: %s", path, e)
                photo = _placeholder_box(box_w, box_h, "POSTER")
        else:
            photo = _placeholder_box(box_w, box_h, "POSTER")
    elif source == "film":
        # The film itself is laid over this when the clip is made: see
        # playout/film_window.py. In the editor it says what goes here.
        photo = (_placeholder_box(box_w, box_h, "FILM") if context.get("_preview")
                 else Image.new("RGBA", (box_w, box_h), (0, 0, 0, 255)))
    elif source == "station_logo":
        # The logo from Station Identity, so a card carries THIS station's
        # branding without a filesystem path baked into the template. A
        # template that hard-codes its logo path is a template that can only
        # ever work on the machine it was made on — which is the whole reason
        # this source exists.
        path = _station_logo_path()
        if path:
            try:
                photo = Image.open(path).convert("RGBA")
            except Exception as e:  # noqa: BLE001
                logger.warning("Producer: could not open the station logo %r: %s", path, e)
                photo = _placeholder_box(box_w, box_h, "LOGO")
        else:
            photo = _placeholder_box(box_w, box_h, "LOGO")
    else:
        path = el.get("image_path") or default_path
        # Path.exists() RAISES on an unreachable network mount rather than
        # returning False — the station logo lives on the NAS, so a momentary
        # blip took the whole render down with OSError(112, "Host is down")
        # instead of just skipping the image. Seen live 2026-07-30 03:10: the
        # Now & Next band lost its Producer template and fell back to the
        # built-in look mid-programme. An image we can't reach is simply an
        # image we don't draw.
        try:
            missing = not path or not Path(path).exists()
        except OSError as e:
            logger.warning("Producer: image %r unreachable (%s) — skipping it", path, e)
            missing = True
        if missing:
            return
        try:
            photo = Image.open(path).convert("RGBA")
        except Exception as e:  # noqa: BLE001
            logger.warning("Producer: could not open image %r: %s", path, e)
            return

    fitted = _fit_image(photo, box_w, box_h, el.get("fit", "contain")).convert("RGBA")

    fade_edge_val = el.get("fade_edge", "none")
    if fade_edge_val and fade_edge_val != "none":
        from PIL import ImageChops
        mask = _edge_fade_mask(box_w, box_h, fade_edge_val, float(el.get("fade_amount", 0.35)))
        if mask:
            _, _, _, a = fitted.split()
            fitted.putalpha(ImageChops.multiply(a, mask))

    img.paste(fitted, (x0, y0), fitted)


def _round_gap(el: Dict[str, Any], elements: Optional[List[Dict[str, Any]]]) -> Optional[Tuple[float, float, float]]:
    """The circle a panel is cut away to, following the card's clock: centre
    and radius, or None. The coloured bands on some clocks stop at one."""
    if not el.get("clock_gap"):
        return None
    clock = next((e for e in elements or [] if e.get("type") == "clock"), None)
    if clock is None:
        return None
    x0, y0, x1, y1 = _box(clock)
    try:
        size = max(0.1, min(4.0, float(el.get("clock_gap_size") or 1.0)))
    except (TypeError, ValueError):
        size = 1.0
    return (x0 + x1) / 2, (y0 + y1) / 2, min(x1 - x0, y1 - y0) / 2 * size


def _draw_rect_element(img, draw, el: Dict[str, Any], elements: Optional[List[Dict[str, Any]]] = None) -> None:
    from PIL import Image, ImageDraw
    gap = _round_gap(el, elements)
    if gap or el.get("shape") == "round":
        _draw_cut_shape(img, el, gap)
        return
    x0, y0, x1, y1 = _box(el)
    opacity = float(el.get("opacity", 1.0))
    radius = int(el.get("radius", 0))
    fill = _hex_to_rgba(el.get("fill_color"), _NAVY, opacity) if el.get("fill_color") else None
    border = _hex_to_rgb(el.get("border_color"), _AMBER) if el.get("border_color") else None
    border_w = int(el.get("border_width", 0)) if border else 0

    if fill:
        if opacity < 1.0:
            # Semi-transparent fill needs an RGBA overlay alpha-composited in
            # — PIL's plain draw calls have no alpha blend. Most templates'
            # frame is opaque RGB (round-trip through RGBA, then flatten back
            # to RGB — unchanged from before); a "transparent" background
            # template's frame is ALREADY RGBA (see _render_frame) and must
            # stay that way, or every semi-transparent rect (e.g. the aston
            # band) would silently flatten to opaque and lose the canvas's
            # own transparency everywhere else.
            overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
            ImageDraw.Draw(overlay).rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=fill)
            if img.mode == "RGBA":
                img.paste(Image.alpha_composite(img, overlay), (0, 0))
            else:
                composited = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
                img.paste(composited, (0, 0))
        else:
            # Fully opaque either way — explicit alpha=255 on an RGBA canvas
            # rather than relying on PIL's implicit default for a short fill
            # tuple, so this stays correct regardless of PIL version.
            opaque_fill = (fill[:3] + (255,)) if img.mode == "RGBA" else fill[:3]
            draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=opaque_fill)
    if border and border_w:
        opaque_border = (border + (255,)) if img.mode == "RGBA" else border
        draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, outline=opaque_border, width=border_w)


def _draw_cut_shape(img, el: Dict[str, Any], gap: Optional[Tuple[float, float, float]]) -> None:
    """A round panel, or one with a round piece out of it, with smooth edges
    and whatever is behind it showing through the gap."""
    from PIL import Image, ImageChops, ImageDraw
    x0, y0, x1, y1 = _box(el)
    w, h, k = x1 - x0, y1 - y0, 3

    def shape(inset: float):
        m = Image.new("L", (w * k, h * k), 0)
        box = [inset * k, inset * k, (w - inset) * k - 1, (h - inset) * k - 1]
        if box[2] <= box[0] or box[3] <= box[1]:
            return m
        d = ImageDraw.Draw(m)
        if el.get("shape") == "round":
            d.ellipse(box, fill=255)
        else:
            d.rounded_rectangle(box, radius=max(0, int(el.get("radius", 0)) - inset) * k, fill=255)
        if gap:
            cx, cy, r = (gap[0] - x0) * k, (gap[1] - y0) * k, (gap[2] + inset) * k
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=0)
        return m
    whole = shape(0)
    bw = int(el.get("border_width", 0)) if el.get("border_color") else 0
    parts = []
    if el.get("fill_color"):
        opacity = max(0.0, min(1.0, float(el.get("opacity", 1.0))))
        parts.append((_hex_to_rgb(el["fill_color"], _NAVY), whole.reduce(k).point(lambda v: int(v * opacity))))
    if bw:
        parts.append((_hex_to_rgb(el["border_color"], _AMBER), ImageChops.subtract(whole, shape(bw)).reduce(k)))
    for colour, mask in parts:
        if img.mode == "RGBA":
            layer = Image.new("RGBA", img.size, colour + (0,))
            layer.paste(colour + (255,), (x0, y0, x1, y1))
            alpha = Image.new("L", img.size, 0)
            alpha.paste(mask, (x0, y0))
            layer.putalpha(alpha)
            img.alpha_composite(layer)
        else:
            img.paste(Image.new("RGB", (w, h), colour), (x0, y0), mask)


def _draw_clock_element(draw, el: Dict[str, Any], context: Optional[Dict[str, Any]] = None) -> None:
    from playout import clock_faces
    # A caller rendering this template as the LIVE clock passes the wall-clock
    # moment to draw (clock_dt) so a still prepared ahead of the minute shows
    # the right time; the editor preview / any other use just gets "now".
    now = (context or {}).get("clock_dt") or datetime.now()
    # Default the SECOND hand OFF: a Producer clock card is a still (the live
    # clock only re-renders once a minute), so a drawn second hand just sits
    # frozen — misleading. The element can opt in (show_seconds=true). The live
    # path asks for it through the context, and gets it whatever the element
    # says: the editor writes show_seconds=false on every clock it touches, and
    # an edited design used to stop ticking on air.
    show_seconds = bool(el.get("show_seconds") or (context or {}).get("clock_show_seconds"))
    clock_faces.draw(draw._image, _box(el), el.get("face"), _hex_to_rgb(el.get("color"), _CREAM), now, show_seconds)


def countdown_words(el: Dict[str, Any], left: Optional[int], at: Optional[datetime]) -> str:
    """What a countdown says with `left` seconds to go to `at`; its other words when nobody knows."""
    if not left or at is None:
        return str(el.get("waiting") if el.get("waiting") is not None else "SHORTLY")
    h, m, s = left // 3600, left // 60 % 60, left % 60
    count = f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
    text = str(el.get("text") or "{count}")
    return text.replace("{count}", count).replace("{at}", f"{at.hour % 12 or 12}.{at.minute:02d}")


def _draw_countdown_element(img, draw, el: Dict[str, Any], context: Optional[Dict[str, Any]] = None) -> None:
    """A count to when the channel has something on. Only a standby card's moves and is right
    (standby.Live): everywhere else there is nothing to count to, and it says so. The designer
    sees an example."""
    ctx = context or {}
    left, at = ctx.get("count_left"), ctx.get("count_at")
    if ctx.get("_preview"):
        left, at = 272, datetime.now().replace(hour=19, minute=30)
    _draw_text_element(img, draw, {**el, "text": countdown_words(el, left, at)}, ctx)


_WEATHER_IMG_CACHE: Dict[str, Any] = {"ts": 0.0, "image": None}
_WEATHER_IMG_CACHE_SECONDS = 900  # matches teletext_feeds' own weather cache window
_WEATHER_NONE_SECONDS = 60          # a picture saying there is no weather

_WMO_HEX = {
    "yellow": (240, 200, 60), "white": (230, 230, 230), "cyan": (100, 200, 220),
    "blue": (90, 140, 220), "magenta": (200, 110, 200), "red": (220, 80, 80),
}


# {when: {"ts": float, "image": Image}} — one entry per time of day drawn.
_WEATHER_CHART_CACHE: Dict[str, Any] = {}


def _nearest_pin(cities, lat, lon):
    """The map pin closest to a lat/lon, so the station's own location can be
    marked even though it is an arbitrary town (Dover, Southampton…) that is
    not necessarily one of the map's pins. Flat degrees are quite good enough
    over a country this size — this decides which of a dozen widely-spaced
    pins to ring, not a navigation fix."""
    best, best_d = None, None
    for c in cities:
        try:
            d = (float(c["lat"]) - float(lat)) ** 2 + (float(c["lon"]) - float(lon)) ** 2
        except (KeyError, TypeError, ValueError):
            continue
        if best_d is None or d < best_d:
            best, best_d = c, d
    return best


def _render_weather_chart_image(when: str = "now"):
    """The regional weather CHART — the same landmass the teletext weather map
    draws, rendered as broadcast graphics with each town's temperature, wind
    and condition on it, and the station's own region ringed.

    This is not `_render_weather_map_image`, which despite its name draws no
    map at all: it is a text summary (main location, temperature, condition,
    a list of towns) and stays exactly as it was, because operators' existing
    Weather Card designs are built around it.

    The outline and pins come from `teletext_config`'s weather map — the one
    edited in the teletext editor — so the country drawn here and the country
    on page 400 are the same country, and moving a pin moves it on both.

    Transparent background: it sits inside whatever panel the card's design
    provides. Cached for 15 minutes like the others, because an editor preview
    can re-render this on every refresh and must not become a request storm."""
    now = time.time()
    # Keyed by the time of day being drawn: a morning map and an afternoon map
    # are different pictures and must not share one cache slot.
    slot = _WEATHER_CHART_CACHE.get(when) or {}
    if slot.get("image") is not None and now - slot.get("ts", 0) < _WEATHER_IMG_CACHE_SECONDS:
        return slot["image"]

    from PIL import Image, ImageDraw
    import teletext_config
    import teletext_feeds

    cfg = teletext_config.load_teletext_config()
    wmap = cfg.get("weather_map") or teletext_config.default_weather_map()
    outline = list(wmap.get("outline") or [])
    cities = [c for c in (wmap.get("cities") or [])
              if c.get("name") and c.get("row") is not None and c.get("col") is not None]

    W, H = 900, 680
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font_city = _load_font(_DEFAULT_FONT, 18)
    font_temp = _load_font(_DEFAULT_FONT, 30)
    font_wind = _load_font(_DEFAULT_FONT, 19)
    font_iso = _load_font(_DEFAULT_FONT, 15)

    if not outline or not cities:
        draw.text((0, 0), "WEATHER MAP NOT CONFIGURED", font=font_temp, fill=(220, 120, 120, 255))
        _WEATHER_CHART_CACHE[when] = {"ts": now, "image": img}
        return img

    try:
        if when and when != "now":
            conditions = teletext_feeds._fetch_map_at_hour(cities, when)
            # An hourly feed that gave us nothing is worse than a map of now —
            # a blank country reads as a fault, current conditions merely as
            # the wrong hour.
            if not conditions:
                logger.warning("Producer: no hourly data for a %r map — drawing current "
                               "conditions instead", when)
                conditions = teletext_feeds._fetch_map_temperatures(cities)
        else:
            conditions = teletext_feeds._fetch_map_temperatures(cities)
    except Exception as e:  # noqa: BLE001
        logger.warning("Producer: weather chart feed unavailable: %s", e)
        conditions = {}
    if not conditions:
        draw.text((0, 0), "WEATHER UNAVAILABLE", font=font_temp, fill=(220, 120, 120, 255))
        _WEATHER_CHART_CACHE[when] = {
            "ts": now - _WEATHER_IMG_CACHE_SECONDS + _WEATHER_NONE_SECONDS, "image": img}
        return img

    rows, cols = len(outline), max(len(r) for r in outline)
    # Leave a margin so a coastal town's label can't be clipped off the edge.
    pad = 56
    cw = (W - pad * 2) / cols
    ch = (H - pad * 2) / rows

    # ---- the landmass -------------------------------------------------
    # The outline is a teletext mosaic: 32 columns of blocky 'X'. Drawn cell
    # by cell it looks like what it is, a bar chart of a country. So it is
    # treated as a low-resolution MASK instead — scaled up, blurred, then
    # re-thresholded. The blur turns the grid's staircase into a curve and the
    # threshold turns that curve back into a hard edge, which reads as a
    # coastline rather than as pixels. Same source shape as page 400, so
    # moving a pin or editing the outline in the teletext editor still moves
    # it here; only the drawing is different.
    from PIL import ImageChops, ImageFilter

    land_w, land_h = int(cols * cw), int(rows * ch)
    mask = Image.new("L", (cols, rows), 0)
    px = mask.load()
    for r, line in enumerate(outline):
        for c, chx in enumerate(line):
            if chx == "X":
                px[c, r] = 255
    mask = mask.resize((land_w, land_h), Image.BICUBIC)
    # Radius scales with the cell size: it has to be a fair fraction of a cell
    # to round the corners off, and much more than that dissolves small
    # features — Cornwall and East Anglia are only a couple of cells wide.
    mask = mask.filter(ImageFilter.GaussianBlur(radius=max(2.0, min(cw, ch) * 0.42)))
    mask = mask.point(lambda v: 255 if v >= 128 else 0)

    land = Image.new("RGBA", (land_w, land_h), (28, 74, 44, 255))
    img.paste(land, (pad, pad), mask)
    # Coastline: the mask minus an eroded copy of itself, i.e. a band lying
    # just INSIDE the shore. Drawn inside rather than outside so the country
    # keeps the exact silhouette above and the stroke can't creep into the sea.
    shore = ImageChops.subtract(mask, mask.filter(ImageFilter.MinFilter(5)))
    img.paste(Image.new("RGBA", (land_w, land_h), (86, 168, 108, 255)), (pad, pad), shore)

    # ---- isobars, under everything else --------------------------------
    # Drawn first so symbols and figures sit ON the pressure pattern, which is
    # the layering a real chart uses. Interpolated from the towns' own
    # pressures — see playout.weather_chart.draw_isobars for exactly how
    # approximate that is and why it's the right trade here.
    from playout import weather_chart as wc

    iso_stations = []
    for city in cities:
        cond = conditions.get(city["name"]) or {}
        p = cond.get("pressure_msl")
        if p is None:
            continue
        iso_stations.append((pad + (float(city["col"]) + 0.5) * cw,
                             pad + (float(city["row"]) + 0.5) * ch, float(p)))
    if len(iso_stations) >= 3:
        iso = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        # No numeric labels: the mask that keeps isobars over land also
        # clips them mid-number, so "1016" reaches the screen as "16".
        # The lines alone carry the pressure pattern, which is all a card
        # on screen for eight seconds can convey anyway.
        wc.draw_isobars(ImageDraw.Draw(iso), iso_stations, W, H)
        # Clip the isobars to a little beyond the coast: contours running off
        # across empty sea to the frame edge look like a fault, not a chart.
        reach = Image.new("L", (W, H), 0)
        reach.paste(mask, (pad, pad))
        reach = reach.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(18))
        reach = reach.point(lambda v: 255 if v >= 40 else 0)
        img.alpha_composite(Image.composite(iso, Image.new("RGBA", (W, H), (0, 0, 0, 0)), reach))

    # The station's own region, ringed — "this is us" is the whole reason a
    # regional station showed a map rather than a list.
    loc = cfg.get("weather_location") or {}
    home = None
    if loc.get("lat") is not None and loc.get("lon") is not None:
        home = _nearest_pin(cities, loc["lat"], loc["lon"])
    if home:
        hx = pad + (float(home["col"]) + 0.5) * cw
        hy = pad + (float(home["row"]) + 0.5) * ch
        # Tight to the pin, not to the label block: this marks WHERE we are.
        # Sized generously enough to read at a glance from a sofa and no more —
        # a ring big enough to enclose the whole station plot stops looking
        # like a highlight and starts looking like a weather front.
        rr = max(cw, ch) * 1.25
        draw.ellipse([hx - rr, hy - rr, hx + rr, hy + rr], outline=(240, 200, 60, 225), width=3)

    # Labels are placed with collision avoidance, because the pins come from a
    # 32-column teletext grid where neighbouring towns can sit one cell apart —
    # Newcastle and Leeds overlapped into "Newc...20°Leeds" on the first
    # render. Each label tries its natural spot first, then a ring of offsets,
    # and takes the first that is clear. Drawn biggest-first so the towns that
    # matter most keep their natural position and the tightly-packed ones move.
    placed: List[Tuple[float, float, float, float]] = []

    def _clear(box) -> bool:
        x0, y0, x1, y1 = box
        for px0, py0, px1, py1 in placed:
            if x0 < px1 and px0 < x1 and y0 < py1 and py0 < y1:
                return False
        return True

    # Nudges to try, in order: stay put, then push away from the crowd. The
    # vertical ones come first — a town's label reads better above or below its
    # pin than beside it, and the map is taller than it is busy.
    # Scaled to the block below (about 132 x 102): two neighbouring pins on a
    # 32-column grid are ~25px apart, so a nudge has to clear a whole block to
    # be worth trying at all.
    _NUDGES = ((0, 0), (0, -56), (0, 56), (-110, 0), (110, 0),
               (-110, -52), (110, -52), (-110, 52), (110, 52),
               (0, -108), (0, 108), (-170, 0), (170, 0),
               (-170, -52), (170, -52), (-170, 52), (170, 52))

    # Place the roomiest towns first and the crowded ones last, so the ones
    # with somewhere to go are the ones that move. Ordering by how close a
    # town's nearest neighbour is does that without any hand-tuning: Newcastle
    # and Leeds, a single grid cell apart, sort to the end and take the nudges.
    def _crowding(c):
        best = None
        for other in cities:
            if other is c:
                continue
            try:
                d = ((float(other["col"]) - float(c["col"])) ** 2
                     + (float(other["row"]) - float(c["row"])) ** 2)
            except (KeyError, TypeError, ValueError):
                continue
            if best is None or d < best:
                best = d
        return best if best is not None else 9999.0

    # Each town is drawn as ONE block — symbol, temperature, name, wind — and
    # placed as one. Laying the three out independently was the first attempt
    # and it interleaved: a neighbour's wind speed landed between another
    # town's number and its name. A forecaster's chart moves the whole station
    # plot or drops it; it never prints half of one through half of another.
    #
    #        [symbol]  (wind)
    #           24°
    #        Newcastle
    # Only the symbol-and-temperature core competes for space. Reserving a box
    # big enough for the name and wind too made the blocks so large that on a
    # crowded south-east there was nowhere left to put them, and towns fell
    # back to their natural spot and overlapped anyway — the exact failure the
    # collision test exists to prevent.
    SYM_R = 20.0
    BLOCK_HALF_W, BLOCK_TOP, BLOCK_BOT = 62.0, 26.0, 24.0

    for city in sorted(cities, key=_crowding, reverse=True):
        cond = conditions.get(city["name"]) or {}
        temp = cond.get("temperature_2m")
        if temp is None:
            continue
        cx = pad + (float(city["col"]) + 0.5) * cw
        cy = pad + (float(city["row"]) + 0.5) * ch
        colour = _WMO_HEX.get(teletext_feeds._wmo_color(cond.get("weather_code")),
                              (230, 230, 230)) + (255,)

        # Inside the frame too, not just clear of other towns: a town at the
        # very edge of the region (Dover, at the eastern tip) had its block
        # placed off the right-hand side of the picture, and the card showed
        # "Dov" (2026-12-03). The temperature reaches ~90px right of the
        # block's centre and the name ~50px below it.
        def _fits(px, py):
            return (px - BLOCK_HALF_W >= 4 and px + 92 <= W - 4
                    and py - BLOCK_TOP >= 4 and py + 52 <= H - 4)

        x, y = cx, cy
        for dx, dy in _NUDGES:
            box = (cx + dx - BLOCK_HALF_W, cy + dy - BLOCK_TOP,
                   cx + dx + BLOCK_HALF_W, cy + dy + BLOCK_BOT)
            if _clear(box) and _fits(cx + dx, cy + dy):
                x, y = cx + dx, cy + dy
                placed.append(box)
                break
        else:
            # Nowhere clear: keep it at its pin, but pulled inside the frame.
            x = min(max(cx, BLOCK_HALF_W + 4), W - 96)
            y = min(max(cy, BLOCK_TOP + 4), H - 56)
            placed.append((x - BLOCK_HALF_W, y - BLOCK_TOP,
                           x + BLOCK_HALF_W, y + BLOCK_BOT))

        # A leader line when the block had to move, so it still reads as
        # belonging to that spot on the map rather than floating.
        if (x, y) != (cx, cy):
            draw.line([cx, cy, x, y], fill=(235, 235, 235, 130), width=2)
            draw.ellipse([cx - 4, cy - 4, cx + 4, cy + 4], fill=(235, 235, 235, 215))

        # Symbol and temperature, side by side. This much always goes on: it
        # is the forecast, and a town silently missing its number is a wrong
        # chart rather than an untidy one.
        wc.draw_symbol(draw, wc.symbol_for(cond.get("weather_code"), temp),
                       x - 26, y, SYM_R)
        temp_s = f"{round(temp)}°"
        draw.text((x + 4, y - 18), temp_s, font=font_temp, fill=colour,
                  stroke_width=3, stroke_fill=(0, 0, 0, 220))

        # Name and wind are the detail a real chart drops first when the map
        # gets busy, rather than printing one label through another. Each asks
        # for its own space and simply doesn't appear if there isn't any.
        name_s = str(city["name"]).title()
        nw = draw.textlength(name_s, font=font_city)
        name_box = (x - nw / 2 - 4, y + 26, x + nw / 2 + 4, y + 50)
        if _clear(name_box) and name_box[0] >= 2 and name_box[2] <= W - 2:
            placed.append(name_box)
            draw.text((x - nw / 2, y + 27), name_s, font=font_city,
                      fill=(226, 232, 238, 255), stroke_width=3, stroke_fill=(0, 0, 0, 220))

        if cond.get("wind_speed_10m") is not None:
            # Starts clear of this town's OWN core box, or the check fails
            # against the block just reserved and no wind is ever drawn.
            wind_box = (x + 68, y - 20, x + 124, y + 20)
            if _clear(wind_box) and wind_box[2] <= W - 2:
                placed.append(wind_box)
                wc.draw_wind(draw, x + 82, y - 2, 12.0, cond.get("wind_speed_10m"),
                             cond.get("wind_direction_10m"), font=font_wind)

    _WEATHER_CHART_CACHE[when] = {"ts": now, "image": img}
    return img


def _render_weather_map_image():
    """A compact weather-summary graphic — the configured main location plus
    a few other UK towns, temperature and condition — built from the same
    Open-Meteo feed and location settings the teletext weather page already
    uses (teletext_feeds/teletext_config), so this doesn't need its own API
    key or config screen. Transparent background: it's meant to sit inside
    whatever panel/rect the card's own design provides, not bring its own.
    Cached for 15 minutes like the teletext version — this can be re-rendered
    on every editor preview refresh, which must not turn into a request storm
    against the weather feed."""
    now = time.time()
    if _WEATHER_IMG_CACHE["image"] is not None and now - _WEATHER_IMG_CACHE["ts"] < _WEATHER_IMG_CACHE_SECONDS:
        return _WEATHER_IMG_CACHE["image"]

    from PIL import Image, ImageDraw
    import teletext_config
    import teletext_feeds

    cfg = teletext_config.load_teletext_config()
    loc = cfg.get("weather_location") or {}
    main = loc.get("name", "LONDON")
    others = [c for c in ((cfg.get("weather_map") or {}).get("cities") or [])
             if c.get("name") and c.get("name") != main][:5]

    # The main location is an arbitrary lat/lon (not necessarily one of the
    # weather map's own city pins — e.g. a custom town like Dover), so it's
    # queried directly by coordinate, the same way the plain-text teletext
    # weather page does. The "other towns" list comes straight from the
    # user's own weather map pins, each carrying its own lat/lon.
    main_cond: Dict[str, Any] = teletext_feeds._fetch_map_temperatures(
        [{"name": main, "lat": loc.get("lat", 50.9097), "lon": loc.get("lon", -1.4044)}]).get(main) or {}
    try:
        other_conditions = teletext_feeds._fetch_map_temperatures(others)
    except Exception as e:  # noqa: BLE001
        logger.warning("Producer: weather map feed unavailable: %s", e)
        other_conditions = {}

    W, H = 800, 600
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font_big = _load_font(_DEFAULT_FONT, 60)
    font_med = _load_font(_DEFAULT_FONT, 38)
    font_small = _load_font(_DEFAULT_FONT, 28)

    if not main_cond and not other_conditions:
        draw.text((0, 0), "WEATHER UNAVAILABLE", font=font_med, fill=(220, 120, 120, 255))
        _WEATHER_IMG_CACHE.update(ts=now - _WEATHER_IMG_CACHE_SECONDS + _WEATHER_NONE_SECONDS,
                                  image=img)
        return img

    y = 0
    draw.text((0, y), main, font=font_big, fill=_CREAM + (255,))
    y += 76
    temp, code = main_cond.get("temperature_2m"), main_cond.get("weather_code")
    if temp is not None:
        color = _WMO_HEX.get(teletext_feeds._wmo_color(code), (230, 230, 230)) + (255,)
        draw.text((0, y), f"{round(temp)}°C", font=font_big, fill=color)
    y += 82
    if code is not None:
        draw.text((0, y), teletext_feeds._wmo_text(code), font=font_med, fill=_CREAM + (255,))
    y += 64
    for city in others:
        cc = other_conditions.get(city["name"]) or {}
        t = cc.get("temperature_2m")
        if t is None:
            continue
        draw.text((0, y), f"{city['name']}  {round(t)}°C", font=font_small, fill=(210, 210, 210, 255))
        y += 38

    _WEATHER_IMG_CACHE.update(ts=now, image=img)
    return img


def _files_drawn(template: Dict[str, Any]) -> List[str]:
    """The picture files this design names, its background's with the rest. They can be
    drawn again under the same name: a station called Whizzbang +1 for an hour kept the
    +1 on its holding card for good (1 January 2027)."""
    found = []
    for part in (template.get("background"), *(template.get("elements") or [])):
        for v in (part or {}).values() if isinstance(part, dict) else ():
            if isinstance(v, str) and "/" in v and v.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                found.append(v)
    return sorted(set(found))


def _out_of_date(template: Dict[str, Any]) -> bool:
    """A picture in it has been drawn again since its clip was made."""
    try:
        made = Path(template["file_path"]).stat().st_mtime
        return any(Path(f).stat().st_mtime > made + 1 for f in _files_drawn(template) if Path(f).exists())
    except (KeyError, OSError):
        return False


def draw_again(may=lambda: True) -> int:
    """This channel's designs whose pictures have changed, saved again: the clip and the
    small picture each was given when it was made still show the old ones. How many."""
    done = 0
    for t in _load_registry():
        if _out_of_date(t):
            if not may():
                break
            done += bool(update_producer_template(t["id"], t["name"], t["elements"], t.get("background"),
                                                  t.get("hold_seconds", 5.0), t.get("kinds")))
    return done


def _logo_cache_key(template: Dict[str, Any]) -> str:
    """Which logo THIS template will draw, for the render cache key — or "" if
    it draws none.

    _render_context_fingerprint deliberately follows the PICTURE, and lists the
    two things that read the context at render time. A logo reads neither: it
    comes from the CHANNEL's config, resolved at render time by
    _default_logo_path / _station_logo_path. So 8 of this station's 10
    templates drew a per-channel mark under a key that had nothing per-channel
    in it, and the first channel to render a given card owned that picture for
    every channel — the same shape as the hard-coded logo in
    playout/title_card.py that put Channel A's old badge on a Channel B card
    (2026-08-13).

    Keyed on mtime and size as well as path, so replacing the artwork
    invalidates the cards carrying it rather than leaving the old mark on air
    for as long as the cache keeps it — exactly what _template_version does for
    a redesign. Stable otherwise: one stat per render, and no re-render of a
    card that has not changed."""
    sources = {el.get("source") for el in (template.get("elements") or [])
               if el.get("type") in ("image", "logo")}
    types = {el.get("type") for el in (template.get("elements") or [])}
    paths = []
    if "logo" in types:
        paths.append(_default_logo_path())
    if "station_logo" in sources:
        paths.append(_station_logo_path())
    paths += _files_drawn(template)
    if not paths:
        return ""
    parts = []
    for p in paths:
        try:
            st = Path(p).stat()
            parts.append(f"{p}:{int(st.st_mtime)}:{st.st_size}")
        except OSError:
            parts.append(str(p))
    return "|".join(parts)


def _default_logo_path() -> str:
    """This channel's logo for a `logo` element, or "" when it has none.

    No shipped-placeholder fallback, for the reason station_identity's
    DEFAULT_LOGO comment gives and 2026-08-13 demonstrated: "Pointing it at a
    shipped placeholder would put someone else's mark on air." graphics/dog.png
    is Channel A's OLD rainbow arc, so falling back to it drew that on the cards of
    any channel without a logo of its own — and the example config seeded
    exactly that path into every new channel, so "without a logo of its own"
    was the state every channel started in.

    An empty path is simply not drawn (see _draw_image_like_element's
    `missing` check), which is the honest answer for a station that has not
    been given a mark yet."""
    try:
        import graphics
        cfg = graphics.GraphicsGenerator(_channel_config("graphics_config.json")).get_config()
        return str(cfg.get("dog_image") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _render_frame(background: Dict[str, Any], elements: List[Dict[str, Any]],
                  context: Optional[Dict[str, Any]] = None,
                  anim: Optional[Dict[int, Any]] = None,
                  layout: Optional[List[Dict[str, Any]]] = None):
    """Build the composed frame and return the PIL Image (RGB, or RGBA for a
    "transparent" background — see render_bgra, which is what actually needs
    the alpha channel; every other caller still gets an opaque image exactly
    as before). `context` resolves {token} placeholders in text elements and
    "poster"-sourced image elements — see _substitute_tokens /
    _draw_image_like_element.

    `layout` is the whole design when `elements` is only part of it: a panel
    that is cut away around the clock needs to know where the clock will be.

    Derived tokens ({when}, {daypart}, {part_phrase}, ...) are filled in here,
    once, so every caller gets them without having to compute or pass them."""
    from PIL import Image, ImageDraw

    context = _derive_tokens(context or {})

    is_transparent = (background or {}).get("type") == "transparent"
    if is_transparent:
        # Nothing is opaque until an element draws over it — for a lower-
        # third-style overlay composited on top of live video, not a
        # full-screen card. _draw_background no-ops for this type (leaves
        # alpha=0) and the amber corner frame is skipped too — neither makes
        # sense without an opaque background under them.
        img = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    else:
        img = Image.new("RGB", (WIDTH, HEIGHT), _NAVY)
    draw = ImageDraw.Draw(img)
    _draw_background(img, draw, background)
    if not is_transparent:
        _draw_frame(draw, background)

    for _idx, el in enumerate(elements):
        etype = el.get("type")
        _frame = (anim or {}).get(_idx)
        if etype == "rect":
            _draw_rect_element(img, draw, el, layout or elements)
        elif etype == "image":
            _draw_image_like_element(img, el, context=context, override_image=_frame)
        elif etype == "logo":
            _draw_image_like_element(img, el, default_path=_default_logo_path(), context=context,
                                     override_image=_frame)
        elif etype == "clock":
            _draw_clock_element(draw, el, context=context)
        elif etype == "countdown":
            _draw_countdown_element(img, draw, el, context=context)
        elif etype == "text":
            _draw_text_element(img, draw, el, context=context)
    return img


def render_still(kind: str, context: Dict[str, Any], default: Dict[str, Any], out: Path) -> Path:
    """One card of `kind` as a PNG, see-through where a transparent design is:
    the channel's own template if it has one, else `default` (a template in the
    same shape). For a clip somebody else is putting together."""
    import random
    templates = [t for t in _load_registry() if kind in (t.get("kinds") or [])]
    return _still(random.choice(templates) if templates else default, context, out)


def render_still_by_id(template_id: str, context: Dict[str, Any], out: Path) -> Optional[Path]:
    """One template as a PNG, or None: there is no such template, or it lists
    the day's programmes and there are none left for it to list."""
    t = next((t for t in _load_registry() if t.get("id") == template_id), None)
    if t is None:
        return None
    lists = [m.group(0)[1:-1] for e in t.get("elements") or [] if e.get("type") == "text"
             for m in re.finditer(r"\{listings_\w+\}", e.get("text") or "")]
    if lists and not any(_listings_token(name, context) for name in lists):
        return None
    return _still(t, context, out)


def _still(t: Dict[str, Any], context: Dict[str, Any], out: Path) -> Path:
    img = _render_frame(t.get("background") or {},
                        [e for e in (t.get("elements") or []) if e.get("type") in ELEMENT_TYPES
                         # a line's marker goes when the line is empty
                         and (not e.get("only_with") or context.get(e["only_with"]))],
                        context=context)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG")
    return out


def render_preview_png(background: Dict[str, Any], elements: List[Dict[str, Any]],
                       context: Optional[Dict[str, Any]] = None) -> bytes:
    """Render straight to PNG bytes — no video encode — for the live
    WYSIWYG preview in the editor. Typically well under a second on a Pi 4.
    Any {token} the caller doesn't supply falls back to a sample value
    (_PREVIEW_SAMPLE_CONTEXT) so unresolved placeholders never show up
    literally while designing an auto-populated card."""
    import io
    ctx = dict(_PREVIEW_SAMPLE_CONTEXT)
    ctx["_preview"] = True
    ctx["station_name"] = _station_name()
    # The LIVE forecast, exactly as render_for_context merges it, so a weather
    # card previews as the sky actually is. Without this a {weather_symbol}
    # element always drew its unknown-condition fallback while designing, and
    # the designer would be laying out a card against a picture that was never
    # going to be the one on air.
    try:
        import weather_report
        for k, v in weather_report.tokens().items():
            ctx.setdefault(k, v)
    except Exception:  # noqa: BLE001 — the editor must survive a dead feed
        logger.debug("Preview: weather tokens unavailable", exc_info=True)
    ctx.update({k: v for k, v in (context or {}).items() if v not in (None, "")})
    img = _render_frame(background or {}, [e for e in (elements or []) if e.get("type") in ELEMENT_TYPES], context=ctx)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_bgra(background: Dict[str, Any], elements: List[Dict[str, Any]],
                context: Optional[Dict[str, Any]], out_w: int, out_h: int) -> bytes:
    """Render at the template's native WIDTH×HEIGHT canvas, then scale to
    `out_w`×`out_h` and return raw BGRA bytes — for mpv's `overlay-add`,
    which composites live on top of whatever's already playing (unlike
    every other Producer output, which bakes an opaque full-screen clip
    spliced INTO the sequence in place of other content). Intended for a
    "transparent" background template (a lower-third/aston-style overlay);
    an opaque background renders fine too, it'll just cover the whole frame
    like normal — this function only controls the OUTPUT FORMAT (raw BGRA
    vs an encoded clip), not which background types are sensible to use it
    with. No caching here — the caller (e.g. a live "coming up next" title)
    decides how often this needs to be re-rendered."""
    img = _render_frame(background or {}, [e for e in (elements or []) if e.get("type") in ELEMENT_TYPES],
                        context=context)
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    if (out_w, out_h) != img.size:
        img = img.resize((max(1, out_w), max(1, out_h)))
    r, g, b, a = img.split()
    from PIL import Image
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


def render_aston_bgra(template_id: str, title: str, sw: int, sh: int,
                      eyebrow: Optional[str] = None) -> Optional[bytes]:
    """The named Producer template rendered as a live "coming up next"
    overlay bitmap — direct_playout.py's aston mechanism calls this when a
    template has been designated for the role (see graphics_config.json's
    aston_template_id), falling back to its own built-in hard-coded design
    when this returns None (no template chosen, the template was deleted,
    or the render failed) — never a reason to lose the banner outright.

    The same design carries Now & Next and the switch-off messages, so
    `eyebrow` replaces its written-in "COMING UP NEXT" when it says something
    else."""
    try:
        entry = next((t for t in _load_registry() if t.get("id") == template_id), None)
        if not entry:
            return None
        elements = entry.get("elements") or []
        if eyebrow:
            elements = [dict(e, text=eyebrow) if str(e.get("text") or "").strip().upper() == "COMING UP NEXT"
                        else e for e in elements]
        return render_bgra(entry.get("background") or {}, elements,
                           {"title": title or ""}, sw, sh)
    except Exception:  # noqa: BLE001
        logger.exception("Aston template render failed (id=%r)", template_id)
        return None


def _load_registry() -> List[Dict[str, Any]]:
    try:
        items = json.loads(_registry_path().read_text())
    except Exception:  # noqa: BLE001
        return []
    # Rewrite renamed kinds on the way in, so a template designated under the
    # old name still matches — see _LEGACY_CARD_KINDS. Done here rather than as
    # a one-off migration of the file so a config restored from an older backup
    # is handled too.
    for t in items:
        kinds = t.get("kinds")
        if kinds:
            t["kinds"] = [_LEGACY_CARD_KINDS.get(k, k) for k in kinds]
    return items


def _save_registry(items: List[Dict[str, Any]]) -> None:
    _registry_write_path().parent.mkdir(parents=True, exist_ok=True)
    _registry_write_path().write_text(json.dumps(items, indent=2))


def list_producer_templates() -> List[Dict[str, Any]]:
    return _load_registry()


def delete_producer_template(template_id: str) -> bool:
    items = _load_registry()
    keep = [t for t in items if t.get("id") != template_id]
    if len(keep) == len(items):
        return False
    victim = next((t for t in items if t.get("id") == template_id), None)
    if victim:
        if victim.get("file_path"):
            Path(victim["file_path"]).unlink(missing_ok=True)
        if victim.get("thumbnail"):
            Path(victim["thumbnail"]).unlink(missing_ok=True)
    _save_registry(keep)
    return True


# A card with hold_seconds <= 0 means "hold indefinitely" (until the operator
# cuts away): rendered as a longer silent clip with NO baked fades, so the
# Control Desk hold can loop it seamlessly (a fade-in/out would pulse to black
# on every loop). ~1 min keeps the once-per-loop reload glitch rare, matching
# the still-clock clip length.
_INDEFINITE_CLIP_SECONDS = 60.0


# One picture in, that picture for ever: see _encode_held_clip.
HOLD_STILL = "format=yuv420p,loop=loop=-1:size=1:start=0"


def _encode_held_clip(png_path: Path, raw_path: Path, hold_seconds: float,
                      fades: bool = True) -> bool:
    """Encode a static PNG frame into a silent clip. `hold_seconds > 0` holds
    for that long with a fade-to/from-black baked in; `hold_seconds <= 0` means
    "indefinite" — a longer, fade-free clip meant to be looped by a Control Desk
    hold until the operator cuts away. Shared by the named/saved template render
    and the dynamic per-occurrence render."""
    fade = 0.4
    indefinite = not hold_seconds or hold_seconds <= 0
    dur = _INDEFINITE_CLIP_SECONDS if indefinite else float(hold_seconds)
    if indefinite or not fades:
        # `fades=False` is for cards that CUT to one another rather than being
        # played in isolation — a weather forecast moving from today's card to
        # tomorrow's. With the baked fades in, each card dipped to black and
        # came back up between segments; a straight switch is what a real
        # forecast did, and the surrounding sequence still fades at its own
        # edges. Used ONLY by the weather step; every other card is unchanged.
        vf = "null"
    else:
        # Finish the fade a frame before the clip ends, not exactly on it —
        # see playout/fades.py.
        from playout.fades import fade_out_window
        fade_out_start, fade_out_dur = fade_out_window(dur, fade)
        vf = (f"fade=t=in:st=0:d={fade}:color=black,"
             f"fade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.3f}:color=black")
    # A card with no fade is a still picture, and a still picture does not need
    # twenty-five identical frames a second — that was most of what a card cost
    # to build. Measured here on a 65-second still: 31.9s at 25fps against 5.9s
    # at 5fps, same duration to the millisecond and the same picture. Only ever
    # applied when vf is "null": a fade genuinely needs the frames, and a
    # five-frames-a-second fade would look stepped.
    out_fps = FPS if vf != "null" else _STILL_FPS
    # The still is read ONCE and held by the loop filter. `-loop 1` unpacked the
    # same picture again for every frame, on every core, and at the film's own
    # priority: on 2026-12-25 that was 30 of 1080 recorded seconds of large
    # pictures and more than half of all the frames they lost. This way is half
    # the work (a 3.5 s card: 21 s of processor before, 12 now) and behind the film.
    cmd = [
        "nice", "-n", "10", "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-framerate", str(out_fps), "-i", str(png_path),
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", str(dur),
        "-vf", f"{HOLD_STILL},{vf}", "-r", str(out_fps), "-pix_fmt", "yuv420p", *COLOR_ARGS,
        "-c:v", "libx264", "-preset", "veryfast",
        "-c:a", "aac", "-b:a", "128k", "-shortest",
        str(raw_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        logger.error("Producer: video render failed: %s", result.stderr.strip())
        return False
    return True


def _render_template_files(template_id: str, name: str, background: Optional[Dict[str, Any]],
                           valid_elements: List[Dict[str, Any]], hold_seconds: float):
    """Render `valid_elements` on `background` to the id-keyed still PNG and
    held-clip MP4 (overwriting any existing pair for this id). Returns
    (png_path, out_path) on success, or None on any render/encode failure —
    shared by create and update so both bake the clip identically."""
    _STORE_DIR.mkdir(parents=True, exist_ok=True)
    png_path = _STORE_DIR / f"{template_id}.png"
    raw_path = _STORE_DIR / f"{template_id}_raw.mp4"
    out_path = _STORE_DIR / f"{template_id}.mp4"
    try:
        # The saved preview/table-thumbnail clip is baked with sample token
        # values (no live context exists at save time) — the *automatic*
        # junctions never replay this file; they call render_for_context,
        # which re-renders fresh with the real programme/weather data.
        ctx = dict(_PREVIEW_SAMPLE_CONTEXT)
        ctx["station_name"] = _station_name()
        img = _render_frame(background or {}, valid_elements, context=ctx)
        img.save(png_path)
    except Exception as e:  # noqa: BLE001
        logger.error("Producer template %r: frame render failed: %s", name, e)
        return None
    if not _encode_held_clip(png_path, raw_path, hold_seconds):
        return None
    raw_path.replace(out_path)
    return png_path, out_path


def create_producer_template(name: str, elements: List[Dict[str, Any]],
                             background: Optional[Dict[str, Any]] = None,
                             hold_seconds: float = 5.0,
                             kinds: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    """Render `elements` on `background` onto one frame, hold it for
    `hold_seconds` with a fade in/out, save as a standalone playable clip,
    and register it. `kinds` (subset of CARD_KINDS) opts this template into
    the matching automatic playout junction(s) — see render_for_context.
    Returns the registry entry, or None on render failure."""
    valid_elements = [e for e in (elements or []) if e.get("type") in ELEMENT_TYPES]
    if not valid_elements:
        logger.error("Producer template %r: no valid elements", name)
        return None

    template_id = uuid.uuid4().hex[:12]
    rendered = _render_template_files(template_id, name, background, valid_elements, hold_seconds)
    if not rendered:
        return None
    png_path, out_path = rendered

    entry = {
        "id": template_id,
        "name": name,
        "background": background or {"type": "house"},
        "elements": valid_elements,
        "kinds": [k for k in (kinds or []) if k in CARD_KINDS],
        "hold_seconds": hold_seconds,
        "file_path": str(out_path),
        "thumbnail": str(png_path),
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    items = _load_registry()
    items.append(entry)
    _save_registry(items)
    logger.info("Producer template created: %r (%d elements, kinds=%s)", name, len(valid_elements), entry["kinds"])
    return entry


def update_producer_template(template_id: str, name: str, elements: List[Dict[str, Any]],
                             background: Optional[Dict[str, Any]] = None,
                             hold_seconds: float = 5.0,
                             kinds: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    """Re-render an existing template IN PLACE (same id/file paths, so any
    junction designation via `kinds` and the Control Desk keep pointing at
    it), overwriting name/background/elements/kinds/hold. Returns the updated
    entry, None if the id is unknown or the render fails."""
    items = _load_registry()
    idx = next((i for i, t in enumerate(items) if t.get("id") == template_id), None)
    if idx is None:
        return None
    valid_elements = [e for e in (elements or []) if e.get("type") in ELEMENT_TYPES]
    if not valid_elements:
        logger.error("Producer template %r: no valid elements", name)
        return None
    rendered = _render_template_files(template_id, name, background, valid_elements, hold_seconds)
    if not rendered:
        return None
    png_path, out_path = rendered

    entry = dict(items[idx])
    entry.update({
        "name": name,
        "background": background or {"type": "house"},
        "elements": valid_elements,
        "kinds": [k for k in (kinds or []) if k in CARD_KINDS],
        "hold_seconds": hold_seconds,
        "file_path": str(out_path),
        "thumbnail": str(png_path),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    })
    items[idx] = entry
    _save_registry(items)
    logger.info("Producer template updated: %r (%d elements, kinds=%s)", name, len(valid_elements), entry["kinds"])
    return entry


# Per-design OPTIONS (2026-12-03) — settings that change what a card SHOWS
# rather than how it looks, kept with the design they belong to:
#   {"outlook": {"ranges": ["now", "today_tonight", "three", "five"],
#                "mode": "vary" | "fixed"}}
def set_template_options(template_id: str, options: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if options is None:
        return None
    items = _load_registry()
    for t in items:
        if t.get("id") == template_id:
            clean: Dict[str, Any] = {}
            ol = (options or {}).get("outlook")
            if isinstance(ol, dict):
                ranges = [r for r in (ol.get("ranges") or [])
                          if r in ("now", "today_tonight", "three", "five")]
                clean["outlook"] = {"ranges": ranges or ["five"],
                                    "mode": "fixed" if ol.get("mode") == "fixed" else "vary"}
            tr = (options or {}).get("transition")
            if isinstance(tr, dict):
                clean["transition"] = tr
            t["options"] = clean
            _save_registry(items)
            return t
    return None


def options_for_kind(kind: str) -> Dict[str, Any]:
    """The options of the design that plays as `kind` (the first one that has
    any), or {} — e.g. the outlook range settings for "weather_5day"."""
    for t in _load_registry():
        if kind in (t.get("kinds") or []) and t.get("options"):
            return dict(t["options"])
    return {}


def has_clock_template() -> bool:
    """Whether the operator has designated a Producer template as the on-air
    clock (a template tagged with the "clock" kind)."""
    return any("clock" in (t.get("kinds") or []) for t in _load_registry())


def clock_template_id() -> Optional[str]:
    """The id of this channel's clock design (the first template tagged
    "clock"), or None. Junction clocks draw this instead of the built-in face;
    deterministic so a clock reel built ahead matches the step that airs it."""
    for t in _load_registry():
        if "clock" in (t.get("kinds") or []):
            return t.get("id")
    return None


def render_clock_template(dt: Optional[datetime] = None, show_seconds: bool = False):
    """Render the designated "clock" Producer template to a full-res PIL image
    for the wall-clock moment `dt` (default now), or None if no template is
    tagged "clock". This is what lets an operator DESIGN their own clock face
    in the studio (background + the clock element + any wordmark/logo) and have
    it drive the live on-air / Control Desk clock (#12). The playout side
    re-renders it once per minute, passing that minute's `dt`, exactly like the
    built-in still clock."""
    templates = [t for t in _load_registry() if "clock" in (t.get("kinds") or [])]
    if not templates:
        return None
    import random
    template = random.choice(templates)
    ctx = {"station_name": _station_name(), "clock_dt": dt or datetime.now(),
           "clock_show_seconds": show_seconds}
    return _render_frame(template.get("background") or {}, template.get("elements") or [], context=ctx)


# --- animated cards ---------------------------------------------------------
# An ordinary card is ONE still held for its whole time on screen. When an
# image element points at an animated file (GIF / animated WebP / APNG), the
# card is rendered as a SEQUENCE instead and the animation plays.
#
# Deliberately not a new "spinner" element type. The operator asked for a
# loading indicator and then said it better themselves: drop an animated file
# in and let it drive the card. That reuses the image element exactly as it is,
# needs no new UI, and covers everything from a loading bar to an animated
# ident — none of which this file has to know anything about.
#
# The caps are the whole safety story. Card rendering happens on the junction
# path, so a pathological file (a five-minute GIF, a thousand frames) must not
# be able to hold a programme off air. A capped animation is a shorter loop; an
# uncapped one is dead air.
_ANIM_FPS = 12.5                 # output frame rate for the animated cycle
_ANIM_MAX_SECONDS = 10.0         # longest CYCLE we will render before looping it
_ANIM_MAX_FRAMES = 125           # hard ceiling whatever the timings claim


def _is_animated_file(path: str) -> bool:
    """True if `path` is an image with more than one frame. Cheap: opens the
    header, never decodes."""
    if not path:
        return False
    try:
        from PIL import Image
        with Image.open(path) as im:
            return bool(getattr(im, "is_animated", False)) and int(getattr(im, "n_frames", 1)) > 1
    except Exception:  # noqa: BLE001 — anything unreadable is simply not animated
        return False


def _animated_element(template: Dict[str, Any]) -> Optional[Tuple[int, str]]:
    """(index, path) of the first element that will draw an animation, or None.

    Only a `static` image/logo source: a poster or a weather chart is whatever
    the context supplies, and an animated one of those would be a surprise
    rather than a choice.

    The element must name its OWN file. A bare `logo` element draws whatever
    this channel has set as its station badge, which is the same "supplied, not
    chosen" case the rule above excludes — and on this station that badge is a
    31-frame animated WebP. Falling back to it here made every template
    carrying a plain logo render as a 116-frame animation instead of one still:
    measured on air 2026-08-15 at 27.3s for the weather map and 29.8s for the
    five-day, against a fraction of a second for a still, on the junction's
    critical path. Weather cards cannot stay cached either — their figures
    change — so that cost was paid again and again, and it starved an advert
    break of 64 seconds while the holder looped on screen.

    Point a logo element at an animated file explicitly and it still animates,
    which is what "useful for animating ident cards" asked for. What no longer
    happens is every other card animating as a side effect of the badge."""
    for idx, el in enumerate(template.get("elements") or []):
        if el.get("type") not in ("image", "logo"):
            continue
        if el.get("type") == "image" and el.get("source", "static") != "static":
            continue
        path = str(el.get("image_path") or "").strip()
        if path and _is_animated_file(path):
            return idx, path
    return None


def _anim_cache_key(template: Dict[str, Any]) -> str:
    """The animated file's identity for the render cache key — mtime and size
    as well as path, so REPLACING the animation re-renders the cards that use
    it instead of leaving the old one on air. Same reasoning as
    _logo_cache_key and _template_version."""
    found = _animated_element(template)
    if not found:
        return ""
    path = found[1]
    try:
        st = Path(path).stat()
        return f"anim:{path}:{int(st.st_mtime)}:{st.st_size}"
    except OSError:
        return f"anim:{path}"


def _sample_animation(path: str):
    """The animation at `path` resampled to a constant _ANIM_FPS, as
    (frames, cycle_seconds). None if it cannot be read.

    Resampled by TIME rather than taken frame-for-frame, because a GIF's frames
    each carry their own duration and are routinely uneven — playing them at a
    constant rate would change the timing of the animation the operator made.
    Reading the duration per frame (after seek) rather than from the top-level
    info is what makes animated WebP work: it reports None there."""
    from PIL import Image
    try:
        im = Image.open(path)
        n = int(getattr(im, "n_frames", 1))
        if n <= 1:
            return None
        frames, durations = [], []
        for i in range(n):
            im.seek(i)
            frames.append(im.convert("RGBA"))
            try:
                d = float(im.info.get("duration") or 0)
            except (TypeError, ValueError):
                d = 0.0
            durations.append(d if d > 0 else 100.0)   # 100ms is the GIF default
    except Exception as e:  # noqa: BLE001 — a bad animation must not lose the card
        logger.warning("Producer: could not read the animation %r: %s", path, e)
        return None

    total = sum(durations) / 1000.0
    if total <= 0:
        return None
    cycle = min(total, _ANIM_MAX_SECONDS)
    count = min(_ANIM_MAX_FRAMES, max(2, int(round(cycle * _ANIM_FPS))))
    if cycle < total:
        logger.info("Producer: animation %s is %.1fs — rendering the first %.1fs and looping it",
                    Path(path).name, total, cycle)

    out = []
    for k in range(count):
        t_ms = (k / _ANIM_FPS) * 1000.0
        acc, pick = 0.0, frames[-1]
        for f, d in zip(frames, durations):
            acc += d
            if t_ms < acc:
                pick = f
                break
        out.append(pick)
    return out, count / _ANIM_FPS


def _encode_animated_clip(frame_dir: Path, raw_path: Path, cycle_seconds: float,
                          hold_seconds: float, fades: bool) -> bool:
    """Encode a rendered cycle and LOOP it to fill `hold_seconds`, with the same
    fade beat a still card gets.

    Two passes on purpose: the cycle is encoded once at its own frame rate, then
    looped by the container. Trying to do both in one image2 pass means relying
    on -stream_loop against a globbed sequence, which is exactly the kind of
    thing that works on one ffmpeg and not the next."""
    import subprocess
    cycle_mp4 = frame_dir / "cycle.mp4"
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
             "-framerate", f"{_ANIM_FPS}", "-i", str(frame_dir / "frame_%04d.png"),
             "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
             str(cycle_mp4)],
            capture_output=True, text=True, timeout=180)
        if r.returncode != 0 or not cycle_mp4.exists():
            logger.error("Producer: animated cycle encode failed: %s", (r.stderr or "")[:400])
            return False
    except Exception as e:  # noqa: BLE001
        logger.error("Producer: animated cycle encode failed: %s", e)
        return False

    dur = float(hold_seconds) if hold_seconds and hold_seconds > 0 else _INDEFINITE_CLIP_SECONDS
    if fades and hold_seconds and hold_seconds > 0:
        from playout.fades import fade_out_window
        fo_start, fo_dur = fade_out_window(dur, 0.4)
        vf = (f"fade=t=in:st=0:d=0.4:color=black,"
              f"fade=t=out:st={fo_start:.3f}:d={fo_dur:.3f}:color=black")
    else:
        vf = "null"
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
             "-stream_loop", "-1", "-i", str(cycle_mp4), "-t", f"{dur:.3f}",
             "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
             "-pix_fmt", "yuv420p", *COLOR_ARGS, str(raw_path)],
            capture_output=True, text=True, timeout=300)
        if r.returncode != 0 or not raw_path.exists():
            logger.error("Producer: animated clip encode failed: %s", (r.stderr or "")[:400])
            return False
    except Exception as e:  # noqa: BLE001
        logger.error("Producer: animated clip encode failed: %s", e)
        return False
    return True


def _render_and_publish(template: Dict[str, Any], ctx: Dict[str, Any],
                        png_path: Path, raw_path: Path, hold_seconds: float,
                        fades: bool, what: str) -> bool:
    """Render one still and encode it to `raw_path`. True on success.

    The temp names are unique per render, and the moves into place are atomic,
    because two threads legitimately reach the same cache key at the same
    time: a junction's live build and _prime_junction_card_async's background
    pre-build are MEANT to produce the same card, and several other callers
    (next_slide, startup_caption, advert_planner, testcard) render off their own
    threads too. With a temp path derived only from the key, whichever finished
    second renamed a file the first had already moved away — 2026-08-04
    05:41:16, FileNotFoundError straight out of the weather step's rename, and
    that step aired nothing at all.

    Path.replace is atomic and last-writer-wins, which is the right resolution
    here rather than an error: both threads rendered the same key, so their
    output is equivalent by construction."""
    stamp = uuid.uuid4().hex
    png_tmp = png_path.with_name(f"{png_path.stem}_{stamp}.png")
    raw_tmp = raw_path.with_name(f"{raw_path.stem}_raw_{stamp}.mp4")
    background = template.get("background") or {}
    elements = template.get("elements") or []

    # An animated image element turns the whole card into a sequence — see
    # _animated_element. Everything else about the card is drawn exactly as it
    # would be for a still, once per frame, so nothing here has to know which
    # kind it is beyond choosing the encoder.
    animated = _animated_element(template)
    sampled = _sample_animation(animated[1]) if animated else None
    if animated and sampled:
        frames, cycle = sampled
        frame_dir = raw_path.with_name(f"{raw_path.stem}_frames_{stamp}")
        try:
            frame_dir.mkdir(parents=True, exist_ok=True)
            t0 = time.time()
            # Only ONE element changes between frames. Redrawing the whole card
            # for each of them — background, every text run, the weather chart,
            # the poster — cost 90 to 145 SECONDS per card on this Pi, measured
            # 28 times in one day and 58 minutes of CPU in total, which is what
            # had the box at load 9.7 with a download crawling underneath it
            # (2026-08-13).
            #
            # So the static work is done twice, not 116 times: everything BELOW
            # the animated element into a base, everything ABOVE into a
            # transparent overlay. Per frame it is then a copy, the one animated
            # element, and a paste. The split is by index rather than "draw the
            # animation last" because an animated logo is often UNDER the text,
            # and moving it on top would change what the card looks like.
            #
            # `{"type": "transparent"}` is the existing primitive for "elements
            # only, no background, no amber frame" — see _render_frame.
            idx = animated[0]
            anim_el = elements[idx]
            base = _render_frame(background, elements[:idx], context=ctx)
            above = elements[idx + 1:]
            top = (_render_frame({"type": "transparent"}, above, context=ctx)
                   if above else None)
            logo_default = _default_logo_path() if anim_el.get("type") == "logo" else None
            for i, frame in enumerate(frames):
                img = base.copy()
                _draw_image_like_element(img, anim_el, default_path=logo_default,
                                         context=_derive_tokens(dict(ctx)),
                                         override_image=frame)
                if top is not None:
                    img.paste(top, (0, 0), top)
                if i == 0:
                    img.save(png_tmp)          # the still, for previews
                img.convert("RGB").save(frame_dir / f"frame_{i:04d}.png")
            logger.info("Producer %s: %d animated frame(s) from %s in %.1fs "
                        "(%.1fs cycle, looped to %.1fs)", what, len(frames),
                        Path(animated[1]).name, time.time() - t0, cycle, hold_seconds or 0)
            ok = _encode_animated_clip(frame_dir, raw_tmp, cycle, hold_seconds, fades)
        except Exception as e:  # noqa: BLE001
            logger.error("Producer %s animated render failed: %s", what, e)
            ok = False
        finally:
            shutil.rmtree(frame_dir, ignore_errors=True)
        if not ok:
            png_tmp.unlink(missing_ok=True)
            raw_tmp.unlink(missing_ok=True)
            return False
    else:
        if animated and not sampled:
            # Readable as an image but not as an animation. Fall through to the
            # still rather than losing the card — PIL will draw its first frame.
            logger.warning("Producer %s: %s looked animated but could not be sampled "
                           "— rendering it as a still", what, Path(animated[1]).name)
        try:
            img = _render_frame(background, elements, context=ctx)
            img.save(png_tmp)
        except Exception as e:  # noqa: BLE001
            logger.error("Producer %s frame failed: %s", what, e)
            png_tmp.unlink(missing_ok=True)
            return False
        if not _encode_held_clip(png_tmp, raw_tmp, hold_seconds, fades=fades):
            png_tmp.unlink(missing_ok=True)
            raw_tmp.unlink(missing_ok=True)
            return False
    try:
        raw_tmp.replace(raw_path)
        png_tmp.replace(png_path)
    except OSError as e:
        logger.error("Producer %s could not publish its render: %s", what, e)
        png_tmp.unlink(missing_ok=True)
        raw_tmp.unlink(missing_ok=True)
        return False
    return True


def _template_token_names(template: Dict[str, Any]) -> List[str]:
    """The {token} names this template's text elements genuinely contain.

    Truncated at 400 characters exactly as _draw_text_element truncates before
    substituting, so a token past the cut — one that can never reach the
    picture — can never reach the cache key either."""
    names: set = set()
    for el in (template.get("elements") or []):
        if el.get("type") == "text":
            names.update(re.findall(r"\{(\w+)\}", (el.get("text") or "")[:400]))
    return sorted(names)


def _render_context_fingerprint(template: Dict[str, Any], ctx: Dict[str, Any],
                                weather_tokens: Optional[Dict[str, Any]] = None) -> str:
    """The part of `ctx` that can actually change THIS template's picture, as a
    stable string for render_for_context's cache key.

    Hashing the whole context meant a card's key moved whenever anything in the
    context moved — and render_for_context merges the live forecast into every
    context, whatever the card. So the temperature ticking over gave a card
    containing no weather at all a brand-new key and a fresh 60-second encode
    off the run thread. That is what put 35-78 seconds of black on air at
    closedown (2026-08-06 00:05:38 -> 00:06:54): the test card had already been
    built four times over, byte-identical, under four different keys.

    So the key follows the PICTURE. Two things read the context at render time
    and nothing else does:

      * text elements, via _substitute_tokens — resolved through _derive_tokens
        first, so a derived token like {time_12h} still moves when the {time}
        behind it moves, and an unfilled token keys as the literal "{name}" it
        will actually render as;
      * auto-populated image sources, via _draw_image_like_element — "poster"
        reads image_path, "weather_chart" reads map_when.

    A drawn chart/map IS the live forecast even when no weather token appears
    in the template's text (the real "Weather Card" and "Weather Map" templates
    are exactly this), so those two sources keep the forecast figures in their
    key and go on re-rendering as it changes."""
    resolved = _derive_tokens(dict(ctx))

    def rendered(name: str) -> str:
        return _substitute_tokens("{%s}" % name, resolved)

    parts = [(name, rendered(name)) for name in _template_token_names(template)]
    sources = {el.get("source") for el in (template.get("elements") or [])
               if el.get("type") in ("image", "logo")}
    if "poster" in sources:
        parts.append(("image_path", str(ctx.get("image_path") or "none")))
    if "weather_chart" in sources:
        # Which time of day the chart depicts — see _draw_image_like_element.
        parts.append(("map_when", str(ctx.get("map_when") or "now")))
    if "weather_symbol" in sources:
        # A symbol is the forecast drawn rather than written, so it has to move
        # with the forecast even on a card whose text mentions no weather at
        # all. Keyed on the SYMBOL, not the wording behind it: "light rain"
        # becoming "drizzly" draws the same picture, and re-encoding a card for
        # a change that cannot be seen is exactly the waste that put 68 seconds
        # of black on air this morning.
        for el in (template.get("elements") or []):
            if el.get("source") != "weather_symbol":
                continue
            which = str(el.get("weather_day") or "now").strip().lower()
            key = {"now": "weather_condition",
                   "today": "day1_cond",
                   "tomorrow": "weather_tomorrow_condition"}.get(which, f"{which}_cond")
            parts.append((f"symbol_{which}",
                          symbol_for_condition(rendered(key))))
    if sources & {"weather_chart", "weather_map"}:
        parts.extend((name, rendered(name)) for name in sorted(weather_tokens or {}))
    return str(sorted(set(parts)))


def _template_version(template: Dict[str, Any]) -> str:
    """A short fingerprint of what this template CURRENTLY looks like.

    The render caches were keyed on the template's id alone, and an id does not
    change when you redesign the card it names — so every clip rendered from the
    old design stayed valid for ever and kept going to air. Reported 2026-08-12:
    an old Channel A promo card turned up in a break, one the operator had replaced
    long enough ago to be sure it was "no longer part of the system". It was:
    4,935 rendered clips sit in the cache and nothing had ever invalidated one.

    Including the content means a redesign simply misses the old key and renders
    again, and the stale clips age out with the rest of the cache. Cheap — an
    md5 of a small dict, once per render, against an ffmpeg encode.
    """
    import hashlib          # imported per-function in this module, not at the top
    try:
        return hashlib.md5(
            json.dumps(template, sort_keys=True, default=str).encode()).hexdigest()[:12]
    except Exception:  # noqa: BLE001 — never fail a render over the cache key
        return "nover"


def kind_wants_poster(kind: str) -> bool:
    """Whether ANY template tagged `kind` would actually draw the programme
    still — a `{image_path}` token in its text, or an image element sourced
    from "poster".

    Exists so a caller can decide whether it is worth FETCHING one. Resolving a
    poster reaches the share the media lives on: measured cold on this box at
    1538ms, and bounded at 4s precisely because it can be far worse. A card
    that does not show a still should not pay that, and the catch-up ident's
    own comment claimed it did not while the code fetched one every time —
    which is the couple of seconds the operator could see before a catch-up
    programme started (2026-08-13).

    True when it cannot tell, so a card never silently loses its picture: the
    cost of being wrong this way is a lookup, the other way is a blank space
    where the programme's still should be."""
    try:
        templates = [t for t in _load_registry() if kind in (t.get("kinds") or [])]
    except Exception:  # noqa: BLE001
        return True
    if not templates:
        return False        # no template for this kind at all — nothing to draw
    for t in templates:
        try:
            if "image_path" in _template_token_names(t):
                return True
            for el in (t.get("elements") or []):
                if el.get("type") in ("image", "logo") and el.get("source") == "poster":
                    return True
        except Exception:  # noqa: BLE001
            return True
    return False


def _weather_to_show(template: Dict[str, Any]) -> bool:
    """Whether there are figures for the weather picture this card is built on.
    True for a card without one, or with no towns set up (that says so itself)."""
    sources = {el.get("source") for el in (template.get("elements") or [])
               if el.get("type") in ("image", "logo")}
    if not sources & {"weather_map", "weather_chart"}:
        return True
    try:
        import teletext_config
        import teletext_feeds
        cfg = teletext_config.load_teletext_config()
        loc = cfg.get("weather_location") or {}
        towns = list((cfg.get("weather_map") or {}).get("cities") or [])
        if "weather_map" in sources:
            # The same towns its picture shows: see _render_weather_map_image.
            main = loc.get("name", "LONDON")
            here = [{"name": main, "lat": loc.get("lat", 50.9097), "lon": loc.get("lon", -1.4044)}]
            towns = [c for c in towns if c.get("name") and c.get("name") != main][:5]
            return bool(teletext_feeds._fetch_map_temperatures(here)
                        or teletext_feeds._fetch_map_temperatures(towns))
        return not towns or bool(teletext_feeds._fetch_map_temperatures(towns))
    except Exception:  # noqa: BLE001 — let the picture's own handling decide
        logger.debug("Could not tell whether there is any weather", exc_info=True)
        return True


def render_for_context(kind: str, context: Dict[str, Any], cache_root: Path,
                       hold_seconds: Optional[float] = None,
                       voiceover_audio: Optional[Path] = None,
                       channel_short: Optional[str] = None,
                       fades: bool = True):
    """If the user has designated a producer template for `kind`, render it
    fresh with `context`'s values substituted into its text tokens and
    auto-populated image sources (poster/weather), and return an
    AssetManifest via the same normalize_asset path every other generated
    card uses — so it drops straight into an existing junction's asset list.
    Returns None when no template is tagged for this kind, so the caller
    falls back to its own built-in title_card.py layout unchanged.

    Cached by the resolved content's hash (same shape as title_card.py):
    the same programme/title/poster combination reuses its render; a
    different one gets a fresh clip. Picked at random when more than one
    template is tagged for the same kind, for variety.

    What counts as "the same" is decided by _render_context_fingerprint — only
    the context this template's own text tokens and image sources actually
    read, NOT every key that happens to be in the context. Read that first
    before changing anything here: keying on the whole context re-encoded
    identical cards from scratch, on the run thread, mid-junction."""
    import hashlib
    import random

    templates = [t for t in _load_registry() if kind in (t.get("kinds") or [])]
    if not templates:
        return None
    template = random.choice(templates)
    # A forecast with no figures is left out, not broadcast as a card saying so
    # (and not kept: the picture is stored under today's other figures).
    if kind in ("weather", "weather_map") and not _weather_to_show(template):
        logger.warning("No weather figures to be had: leaving out the %r card", kind)
        return None

    ctx = dict(context or {})
    ctx.setdefault("station_name", _station_name())
    # Live figures, for any card that references a {weather_*} token. Cached, so
    # this is a dict lookup rather than a fetch on all but one render in 15
    # minutes — see weather_report, which also swallows a dead feed rather than
    # letting it reach a junction.
    weather_tokens: Dict[str, Any] = {}
    try:
        import weather_report
        weather_tokens = dict(weather_report.tokens() or {})
    except Exception:  # noqa: BLE001 — a card must survive a dead weather feed
        logger.debug("Weather tokens unavailable for this render", exc_info=True)
    for k, v in weather_tokens.items():
        ctx.setdefault(k, v)
    effective_hold = hold_seconds if hold_seconds is not None else template.get("hold_seconds", 5.0)

    # A template carrying a clock draws the moment it is rendered, so it is
    # deliberately left on the old whole-context key: that is what currently
    # gets it re-rendered, and narrowing the key would freeze the hands at
    # whatever time the first render happened to catch.
    ctx_key = (f"{sorted(ctx.items())}" if _template_is_time_sensitive(template)
               else _render_context_fingerprint(template, ctx, weather_tokens))
    key_src = (f"{template['id']}|{_template_version(template)}|{ctx_key}"
               f"|{effective_hold:.2f}|{bool(voiceover_audio)}|f{int(bool(fades))}"
               f"|{_logo_cache_key(template)}|{_anim_cache_key(template)}")
    key = hashlib.md5(key_src.encode()).hexdigest()
    _DYNAMIC_DIR.mkdir(parents=True, exist_ok=True)
    png_path = _DYNAMIC_DIR / f"{key}.png"
    raw_path = _DYNAMIC_DIR / f"{key}.mp4"

    if not raw_path.exists():
        if not _render_and_publish(template, ctx, png_path, raw_path, effective_hold,
                                   fades, f"render_for_context({kind!r})"):
            return None

    from playout.asset_pipeline import normalize_asset
    return normalize_asset(raw_path, "title_card", cache_root, title=ctx.get("title", ""),
                           channel_short=channel_short, voiceover_audio=voiceover_audio)


def _template_is_time_sensitive(template: Dict[str, Any]) -> bool:
    """Does the template contain any element whose content changes over time
    (a clock) — i.e. it must be re-rendered fresh for the current moment rather
    than replayed from the clip baked at save time?"""
    return any(el.get("type") == "clock" for el in (template.get("elements") or []))


def render_template_by_id(template_id: str, cache_root: Path,
                          hold_seconds: Optional[float] = None,
                          show_seconds: bool = False,
                          channel_short: Optional[str] = None):
    """Render ONE specific Producer template (by id) to an AssetManifest, FRESH
    for the current moment — used when a sequence step references a template, so
    a clock element shows the AIR time, not the time the template was saved (the
    baked `file_path` clip is fixed at save time). Returns None if the id is
    unknown or the render fails, so the caller can fall back to the baked clip.

    A template with a clock is cached per-minute (re-renders as the minute rolls
    over); a static template gets a stable cache key so it's rendered once and
    reused cheaply."""
    import hashlib
    template = next((t for t in _load_registry() if t.get("id") == template_id), None)
    if not template:
        return None
    time_sensitive = _template_is_time_sensitive(template)
    now = datetime.now()
    ctx: Dict[str, Any] = {"station_name": _station_name()}
    if time_sensitive:
        ctx["clock_dt"] = now
        ctx["clock_show_seconds"] = bool(show_seconds)
    effective_hold = hold_seconds if hold_seconds is not None else template.get("hold_seconds", 5.0)
    # Static templates → one stable key; clock templates → a fresh key each
    # minute (the second is never in the key: the still only re-renders per
    # minute, so a live second hand would just sit frozen anyway — see
    # _draw_clock_element).
    bucket = now.strftime("%Y%m%d%H%M") if time_sensitive else "static"
    key_src = (f"{template_id}|{_template_version(template)}|{bucket}"
               f"|{effective_hold:.2f}|sec{int(bool(show_seconds))}"
               f"|{_station_name()}|{_logo_cache_key(template)}|{_anim_cache_key(template)}")
    key = hashlib.md5(key_src.encode()).hexdigest()
    _DYNAMIC_DIR.mkdir(parents=True, exist_ok=True)
    png_path = _DYNAMIC_DIR / f"{key}.png"
    raw_path = _DYNAMIC_DIR / f"{key}.mp4"
    if not raw_path.exists():
        if not _render_and_publish(template, ctx, png_path, raw_path, effective_hold,
                                   True, f"render_template_by_id({template_id})"):
            return None

    from playout.asset_pipeline import normalize_asset
    return normalize_asset(raw_path, "title_card", cache_root, title=template.get("name", ""),
                           channel_short=channel_short)
