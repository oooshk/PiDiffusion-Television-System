"""Single source of truth for the station's on-air identity.

Everything that used to hard-code "Example Television" / "ETV" — the web UI
chrome (page title, top-bar wordmark), the continuity announcer's spoken
lines, and (in time) on-screen furniture — now reads the name and call sign
from here, so the channel can be rebranded from ONE place: the Branding tab
writes ``channel_name`` / ``channel_short`` into ``config/graphics_config.json``
(the same file the graphics/DOG settings already live in) and every consumer
picks it up.

Deliberately read-only and defensive: a missing or malformed config never
raises into a caller, it just falls back to the historical Example Television
defaults. Reads are cheap — the file's cached and only re-read when its mtime
changes (at most ~once a second), so per-voice-over-line calls stay light
while a rename made in the UI is still picked up live without a restart.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict

_CONFIG_PATH = Path("config/graphics_config.json")

# The channel's historical identity — used as the fallback so that, until the
# user actually renames it in the Branding tab, nothing on-screen or on-air
# changes.
DEFAULT_NAME = "Example Television"
DEFAULT_SHORT = "ETV"

# No default logo. An unset logo means "this station hasn't got one", which
# cards render as nothing — the right answer for a fresh install. Pointing it
# at a shipped placeholder would put someone else's mark on air.
DEFAULT_LOGO = ""

# One entry per config FILE, so per channel. There used to be a single entry, and
# nothing was looked at again for a second after the last look: work being done
# for the other channel in that second (the overnight passes, a promo reel) was
# told this channel's name, and the other way round on air.
_caches: Dict[str, Dict[str, Any]] = {}


def _current() -> Dict[str, Any]:
    path = _CONFIG_PATH
    try:
        # Per CHANNEL, falling back to the shared file; otherwise the
        # continuity announcer keeps saying the name of the station you tuned
        # away from, which is worse than saying nothing.
        import channels
        path = Path(channels.config_path("graphics_config.json"))
    except Exception:  # noqa: BLE001 - an unconfigured station has one channel
        pass
    c = _caches.setdefault(str(path), {"name": DEFAULT_NAME, "short": DEFAULT_SHORT,
                                       "logo": DEFAULT_LOGO, "mtime": None, "checked": 0.0})
    now = time.time()
    # Throttle: don't stat/re-parse the file more than ~once a second even if
    # a caller hammers name()/short() in a tight loop.
    if now - c["checked"] < 1.0:
        return c
    c["checked"] = now
    try:
        mtime = path.stat().st_mtime
        if mtime == c["mtime"]:
            return c  # unchanged since last parse
        data = json.loads(path.read_text())
        c.update(name=str(data.get("channel_name") or "").strip() or DEFAULT_NAME,
                 short=str(data.get("channel_short") or "").strip() or DEFAULT_SHORT,
                 logo=str(data.get("station_logo") or "").strip() or DEFAULT_LOGO, mtime=mtime)
    except Exception:  # noqa: BLE001 - never let a bad/absent config break a caller
        pass  # keep whatever we last had (or the defaults)
    return c


def name() -> str:
    """Full station name, e.g. "Example Television" (spoken + displayed)."""
    return _current()["name"]


def short() -> str:
    """Short call sign / wordmark, e.g. "ETV" (top-bar logo, on-screen DOG)."""
    return _current()["short"]


def logo_path() -> str:
    """The station's logo image file, or "" if none is configured.

    Separate from the DOG image, which is deliberately a different thing: the
    DOG is the translucent watermark that sits over programmes, this is the
    mark a caption card puts on screen in its own right. A station can want
    one without the other, and they are rarely the same artwork.

    Existence is NOT checked here — the caller knows what to do about a
    missing file, and this may point at a NAS path that comes and goes."""
    return _current()["logo"]
