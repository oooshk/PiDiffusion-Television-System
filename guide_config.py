"""Settings for the on-screen guide and catch-up.

Box-wide, not per channel: the guide is a grid of EVERY channel, so "which
channel's setting applies" has no sensible answer. Lives in its own file rather
than in playout.json, which decides whether there is a local TV output at all
and is not something a UI toggle should be writing near.

Defensive like the rest of the config layer — a missing or malformed file gives
the defaults, because this sits under something trying to put a picture on a
screen.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent
_PATH = _ROOT / "config" / "guide_config.json"

DEFAULTS: Dict[str, Any] = {
    # The Guide button and the grid itself.
    "enabled": True,
    # Playing something that has already aired. Independent of the guide: the
    # grid is still useful as a listing with catch-up off, and turning it off
    # is how you stop a viewer replaying last night instead of watching out.
    "catchup_enabled": True,
    # Adverts in catch-up, before the programme and at its breaks: "off",
    # "skippable" or "locked" (played in full). See playout/catchup.py.
    "catchup_adverts": "off",
    "catchup_advert_seconds": 60,       # about how long each of those breaks is
    # How many days of dated schedule archive to keep, and therefore how far
    # back the guide will scroll. See schedule_history.
    "history_days": 7,
    # The guide's typeface, by FAMILY name (its Regular/Bold files are found
    # in fonts/). Not the station's own face: the guide belongs to the box,
    # not to any one channel (2026-12-13).
    "font": "Barlow",
}


def load() -> Dict[str, Any]:
    cfg = dict(DEFAULTS)
    try:
        raw = json.loads(_PATH.read_text())
        if isinstance(raw, dict):
            for k in DEFAULTS:
                if k in raw:
                    cfg[k] = raw[k]
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        logger.warning("guide_config.json unreadable (%s) — using defaults", e)
    cfg["font"] = str(cfg.get("font") or DEFAULTS["font"])
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["catchup_enabled"] = bool(cfg["catchup_enabled"])
    if cfg["catchup_adverts"] not in ("off", "skippable", "locked"):
        cfg["catchup_adverts"] = DEFAULTS["catchup_adverts"]
    try:
        cfg["catchup_advert_seconds"] = max(20, min(180, int(cfg["catchup_advert_seconds"])))
    except (TypeError, ValueError):
        cfg["catchup_advert_seconds"] = DEFAULTS["catchup_advert_seconds"]
    try:
        cfg["history_days"] = max(1, min(31, int(cfg["history_days"])))
    except (TypeError, ValueError):
        cfg["history_days"] = DEFAULTS["history_days"]
    return cfg


def save(updates: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load()
    for k in DEFAULTS:
        if k in (updates or {}):
            cfg[k] = updates[k]
    cfg = {**cfg}
    try:
        _PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        tmp.replace(_PATH)
    except Exception as e:  # noqa: BLE001
        logger.error("Could not save guide_config.json: %s", e)
    # Catch-up or a video recorder, never both: choosing one puts the other
    # away (vcr.save_config does the same the other way round).
    if (updates or {}).get("catchup_enabled"):
        import vcr
        if vcr.enabled():
            vcr.save_config({"enabled": False})
            logger.info("Catch-up switched on, so tape mode is off")
    return load()


def enabled() -> bool:
    return load()["enabled"]


def catchup_enabled() -> bool:
    return load()["catchup_enabled"]


def history_days() -> int:
    return load()["history_days"]
