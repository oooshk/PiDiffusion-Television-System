"""Rounded times for LISTINGS, without touching when anything actually airs.

Published television listings have always been rounded — a programme billed
for 9.00 might really start at 8.58 or 9.02, and nobody minds. The station
schedules to the second because it has to hit its junctions, but a listing
printed to the exact second reads like a railway timetable rather than a TV
page.

So this rounds what is DISPLAYED and nothing else. Playout, the "on now"
highlight and every timing decision keep the real value; only the text a
viewer or operator reads is tidied. The gap between the two is the point: it
is what makes a schedule look like it has a slight over- or under-run in it,
the way a real one does.

Off by default. `graphics_config.json`'s `round_listed_times` turns it on and
`round_listed_times_minutes` sets the granularity (5 unless told otherwise).

`round_on_air_times` extends the same tidying to what goes OUT — the announcer
saying "at four fifty-two" instead of "at four fifty", and the times printed on
coming-up/promo cards. See on_air_step().
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_DEFAULT_STEP = 5


_CONFIG_PATH = Path(__file__).resolve().parent / "config" / "graphics_config.json"


# Both rounding switches are ON unless the operator turns them off. A station
# that bills a programme at 8.58 and announces it "at eight fifty-eight" is the
# odd case, not the norm — every real listings page and every real announcer
# rounded. So an ABSENT key means on, and that includes a config file that
# can't be read at all: the defaults are what the station is supposed to look
# like, and falling back to them is not a degraded mode.
_DEFAULT_ROUND_LISTED = True
_DEFAULT_ROUND_ON_AIR = True


def rounding_step(cfg: Optional[dict] = None) -> int:
    """Minutes to round listings to, or 0 when the feature is off.

    Reads the config itself when not handed one, so a caller deep in a page
    renderer doesn't have to thread it down."""
    if cfg is None:
        try:
            cfg = json.loads(_CONFIG_PATH.read_text())
        except Exception:  # noqa: BLE001
            cfg = {}
    if cfg is None:
        cfg = {}
    if not cfg.get("round_listed_times", _DEFAULT_ROUND_LISTED):
        return 0
    try:
        step = int(cfg.get("round_listed_times_minutes", _DEFAULT_STEP))
    except (TypeError, ValueError):
        return _DEFAULT_STEP
    # A step of 1 is a no-op and anything past an hour stops being a listing
    # time at all; both are more likely a typo than an intention.
    return step if 2 <= step <= 60 else _DEFAULT_STEP


def on_air_step(cfg: Optional[dict] = None) -> int:
    """Minutes to round times that go OUT to, or 0 when off — the announcer's
    spoken times and the times printed on coming-up/promo cards.

    Deliberately gated behind the listings toggle as well as its own. Rounding
    one and not the other is worse than doing neither: the caption card says
    "4.50" while the announcer over it says "four fifty-two", and the mismatch
    is far more noticeable than an odd minute would have been. So this is the
    secondary switch under the primary one, in the UI and here.

    As with listings, this only changes what is SAID and SHOWN. The programme
    still starts on the exact second the schedule says — that gap is the whole
    point, and it is what makes a station sound like a real one rather than a
    speaking clock."""
    if cfg is None:
        try:
            cfg = json.loads(_CONFIG_PATH.read_text())
        except Exception:  # noqa: BLE001
            cfg = {}
    if cfg is None:
        cfg = {}
    if not cfg.get("round_on_air_times", _DEFAULT_ROUND_ON_AIR):
        return 0
    return rounding_step(cfg)


def round_for_air(text: str) -> str:
    """round_hhmm at the on-air step, reading the config itself — the form the
    playout call sites want, since they have a time in hand and no config."""
    return round_hhmm(text, on_air_step())


def round_hhmm(text: str, step: int) -> str:
    """"20:58" -> "21:00" at a 5-minute step. Returns the input unchanged when
    rounding is off or the value isn't a time — a listing must never lose its
    time to a parsing failure.

    Rolls past midnight rather than showing "24:00", so a 23:58 programme
    billed to the nearest five minutes reads "00:00" as it would on a real
    page."""
    if not step or not text:
        return text
    try:
        hh, mm = str(text).strip().split(":")[:2]
        total = int(hh) * 60 + int(mm)
    except (AttributeError, TypeError, ValueError):
        return text
    rounded = int((total + step / 2) // step) * step
    rounded %= 24 * 60
    return f"{rounded // 60:02d}:{rounded % 60:02d}"
