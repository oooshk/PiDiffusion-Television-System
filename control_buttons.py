"""Control Desk quick-button grid.

A fixed grid of slots, each bindable to a one-tap function — a Producer card
(hold on air), a saved sequence (run it), a Library file (cut + hold), or a
transport/junction action (clock, test card, break, return to schedule, fade,
closedown). Assignments persist to config/control_buttons.json so they survive
a restart. Firing a button just calls the SAME operations the rest of the
Control Desk already exposes (see app.py's _fire_control_button) — this module
only owns the grid layout + persistence, not the playout.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_PATH = Path("config/control_buttons.json")

GRID_COLS = 4
GRID_ROWS = 4
GRID_SLOTS = GRID_COLS * GRID_ROWS   # 4x4 hardware-panel feel

VALID_KINDS = ("producer", "sequence", "library", "action")

# action ref -> (friendly label, emoji) for the built-in transport/junction taps
ACTIONS: Dict[str, Dict[str, str]] = {
    "clock":     {"label": "Clock", "icon": "🕐"},
    "testcard":  {"label": "Test Card", "icon": "📺"},
    "break":     {"label": "Commercial Break", "icon": "📢"},
    "return":    {"label": "Return to Schedule", "icon": "↩"},
    "fade":      {"label": "Fade to Black", "icon": "⬛"},
    "closedown": {"label": "Closedown", "icon": "🌙"},
    "standby":   {"label": "Please stand by", "icon": "⏳"},
    "scramble":  {"label": "Scramble for a few seconds", "icon": "📡"},
    "channel_up":   {"label": "Channel Up", "icon": "🔼"},
    "channel_down": {"label": "Channel Down", "icon": "🔽"},
}

# fields persisted for an assigned slot (others are ignored on save)
_ALLOWED_FIELDS = ("kind", "ref", "label", "color", "libkind")


def _load_raw() -> List[Optional[dict]]:
    try:
        data = json.loads(_PATH.read_text())
        buttons = data.get("buttons") if isinstance(data, dict) else data
    except Exception:  # noqa: BLE001 — missing/corrupt file -> empty grid
        buttons = []
    grid: List[Optional[dict]] = [None] * GRID_SLOTS
    for i, b in enumerate(buttons or []):
        if i < GRID_SLOTS and isinstance(b, dict) and b.get("kind"):
            grid[i] = b
    return grid


def _save(grid: List[Optional[dict]]) -> None:
    _PATH.parent.mkdir(parents=True, exist_ok=True)
    _PATH.write_text(json.dumps({"buttons": grid}, indent=2))


def get_buttons() -> List[Optional[dict]]:
    """The whole grid as a GRID_SLOTS-long list; empty slots are None."""
    return _load_raw()


def get_button(slot: int) -> Optional[dict]:
    if not (0 <= slot < GRID_SLOTS):
        return None
    return _load_raw()[slot]


def set_button(slot: int, fields: Dict[str, Any]) -> Optional[dict]:
    """Assign `slot`. Returns the stored entry, or None if the slot index or
    kind is invalid. A library binding may carry `libkind` (programme/film/…);
    an optional `label`/`color` override the display."""
    if not (0 <= slot < GRID_SLOTS):
        return None
    kind = (fields.get("kind") or "").strip()
    ref = (fields.get("ref") or "").strip()
    if kind not in VALID_KINDS or not ref:
        return None
    entry = {k: fields.get(k) for k in _ALLOWED_FIELDS if fields.get(k) not in (None, "")}
    entry["kind"] = kind
    entry["ref"] = ref
    grid = _load_raw()
    grid[slot] = entry
    _save(grid)
    logger.info("Control button %d set: %s %s", slot, kind, ref)
    return entry


def clear_button(slot: int) -> bool:
    if not (0 <= slot < GRID_SLOTS):
        return False
    grid = _load_raw()
    grid[slot] = None
    _save(grid)
    return True
