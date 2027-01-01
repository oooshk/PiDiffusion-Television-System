"""How subtitles look on screen: outline or a box behind them, colours, size,
weight, height and typeface — the settings a streaming service offers.

Box-wide, applied to mpv both at launch (so a restart keeps them) and live when
saved (so the operator sees the change straight away). mpv draws subtitles
itself, so this is only a set of mpv sub-* options; nothing is re-rendered.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent
_PATH = _ROOT / "config" / "subtitle_style.json"
FONTS_DIR = _ROOT / "fonts"

# The look before this existed (mpv's own defaults), so nothing changes on
# screen until somebody chooses otherwise.
DEFAULTS: Dict[str, Any] = {
    "style": "outline",          # outline | box | band
    "size": "medium",            # small | medium | large | xlarge
    "text_colour": "white",
    "box_colour": "black",
    "box_opacity": 70,           # percent, for box and band
    "bold": False,
    "position": "normal",        # normal | higher
    "font": "",                  # "" = mpv's default sans
}

SIZES = {"small": 30, "medium": 38, "large": 48, "xlarge": 60}   # mpv default is 38
TEXT_COLOURS = {"white": "#FFFFFF", "yellow": "#FFE14D", "cyan": "#5CE1FF",
                "green": "#7CFF7A", "grey": "#D0D0D0"}
BOX_COLOURS = {"black": "#000000", "grey": "#303030", "navy": "#0A1630"}
_BORDER_STYLE = {"outline": "outline-and-shadow", "box": "opaque-box",
                 "band": "background-box"}
_MARGIN = {"normal": 34, "higher": 90}


def load() -> Dict[str, Any]:
    cfg = dict(DEFAULTS)
    try:
        raw = json.loads(_PATH.read_text())
        if isinstance(raw, dict):
            cfg.update({k: raw[k] for k in DEFAULTS if k in raw})
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        logger.warning("subtitle_style.json unreadable (%s) — using defaults", e)
    return _clean(cfg)


def _clean(cfg: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(DEFAULTS)
    if cfg.get("style") in _BORDER_STYLE:
        out["style"] = cfg["style"]
    if cfg.get("size") in SIZES:
        out["size"] = cfg["size"]
    if cfg.get("text_colour") in TEXT_COLOURS:
        out["text_colour"] = cfg["text_colour"]
    if cfg.get("box_colour") in BOX_COLOURS:
        out["box_colour"] = cfg["box_colour"]
    try:
        out["box_opacity"] = max(20, min(100, int(cfg.get("box_opacity", DEFAULTS["box_opacity"]))))
    except (TypeError, ValueError):
        pass
    out["bold"] = bool(cfg.get("bold"))
    if cfg.get("position") in _MARGIN:
        out["position"] = cfg["position"]
    out["font"] = str(cfg.get("font") or "")
    return out


def save(patch: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load()
    cfg.update({k: v for k, v in (patch or {}).items() if k in DEFAULTS})
    cfg = _clean(cfg)
    _PATH.write_text(json.dumps(cfg, indent=2))
    return cfg


def _argb(hex_rgb: str, alpha_pct: int = 100) -> str:
    """mpv colours are #AARRGGBB."""
    a = round(255 * max(0, min(100, alpha_pct)) / 100)
    return f"#{a:02X}{hex_rgb.lstrip('#').upper()}"


def mpv_options(cfg: Dict[str, Any] = None) -> Dict[str, str]:
    """mpv property -> value for this style."""
    cfg = _clean(cfg or load())
    boxed = cfg["style"] != "outline"
    opts = {
        "sub-border-style": _BORDER_STYLE[cfg["style"]],
        "sub-font-size": str(SIZES[cfg["size"]]),
        "sub-color": _argb(TEXT_COLOURS[cfg["text_colour"]]),
        "sub-bold": "yes" if cfg["bold"] else "no",
        "sub-margin-y": str(_MARGIN[cfg["position"]]),
        "sub-font": cfg["font"] or "sans-serif",
    }
    if boxed:
        box = _argb(BOX_COLOURS[cfg["box_colour"]], cfg["box_opacity"])
        # opaque-box paints with the OUTLINE colour; background-box with the
        # back colour. Set both so either looks the same colour.
        opts.update({"sub-back-color": box, "sub-outline-color": box,
                     "sub-outline-size": "6", "sub-shadow-offset": "0"})
    else:
        # mpv's own defaults (outline 1.65, no shadow), so the default style
        # is exactly the look the station had before this setting existed.
        opts.update({"sub-outline-color": "#FF000000", "sub-outline-size": "1.65",
                     "sub-shadow-offset": "0", "sub-back-color": "#00000000"})
    return opts


def launch_args() -> list:
    args = [f"--{k}={v}" for k, v in mpv_options().items()]
    if FONTS_DIR.is_dir():
        # The bundled faces, so a chosen typeface renders the same on every box.
        args.append(f"--sub-fonts-dir={FONTS_DIR}")
    return args
