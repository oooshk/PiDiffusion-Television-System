"""The setup wizard's memory: is this a fresh install, which steps are done,
and what is still missing (the checklist).

config/setup.json: {"complete": bool, "steps": {id: "done"|"skipped"},
"started": "...", "finished": "..."}. The wizard itself is static/setup.js;
every step saves through the station's ordinary settings APIs, so this file
only records progress — never settings.

A box that was set up before the wizard existed has no setup.json but has a
real library configured; it is treated as finished, not greeted with a
"Welcome" screen.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List

PATH = Path("config/setup.json")
MEDIA_SOURCES = Path("config/media_sources.json")

# In order. "box" steps run once per install; "channel" steps also run when a
# channel is added.
STEPS = [
    {"id": "welcome", "scope": "box"},
    {"id": "station", "scope": "channel"},
    {"id": "media", "scope": "channel"},
    {"id": "look", "scope": "channel"},
    {"id": "text", "scope": "channel", "optional": True},
    {"id": "output", "scope": "box"},
    {"id": "extras", "scope": "box", "optional": True},
    {"id": "security", "scope": "box", "optional": True},
    {"id": "week", "scope": "channel"},
]
_IDS = {s["id"] for s in STEPS}

# The example file's placeholders: a library still pointing here is not set up.
_PLACEHOLDER = "/path/to/your"


def _load() -> Dict[str, Any]:
    try:
        return json.loads(PATH.read_text())
    except (OSError, ValueError):
        return {}


def _save(d: Dict[str, Any]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=2))
    tmp.replace(PATH)


def real_sources() -> List[Dict[str, Any]]:
    """Configured media sources that point somewhere real: not the example, nor the
    test programme and advert."""
    import default_station
    try:
        srcs = json.loads(MEDIA_SOURCES.read_text()).get("sources", [])
    except (OSError, ValueError):
        return []
    return [s for s in srcs if isinstance(s, dict) and s.get("path")
            and not str(s["path"]).startswith(_PLACEHOLDER) and not default_station.is_stand_in(s)]


def _has_idents() -> bool:
    """Is an ident of its own put between programmes, whatever the library holds?"""
    try:
        import saved_sequences
        return any(st.get("type") == "ident" and st.get("path") for s in saved_sequences.list_sequences()
                   if "programme_junction" in (s.get("use_at") or []) for st in s.get("steps") or [])
    except Exception:  # noqa: BLE001 - only the checklist
        return False


def state() -> Dict[str, Any]:
    d = _load()
    if not d and real_sources():
        # Set up before the wizard existed: say so once, and remember it.
        d = {"complete": True, "steps": {}, "adopted": True,
             "finished": time.strftime("%Y-%m-%d %H:%M")}
        _save(d)
    return {"complete": bool(d.get("complete")),
            "first_run": not d.get("complete") and not d.get("steps"),
            "steps": d.get("steps", {}), "order": STEPS}


def mark(step: str, how: str = "done") -> Dict[str, Any]:
    if step not in _IDS or how not in ("done", "skipped"):
        raise ValueError(f"Unknown step or outcome: {step} {how}")
    d = _load()
    d.setdefault("started", time.strftime("%Y-%m-%d %H:%M"))
    d.setdefault("steps", {})[step] = how
    _save(d)
    return state()


def finish() -> Dict[str, Any]:
    d = _load()
    d["complete"] = True
    d["finished"] = time.strftime("%Y-%m-%d %H:%M")
    _save(d)
    return state()


def reopen() -> Dict[str, Any]:
    """Station › Maintenance › Run setup again: the answers stay, the wizard comes back."""
    d = _load()
    d["complete"] = False
    _save(d)
    return state()


def checklist() -> List[Dict[str, Any]]:
    """What a viewer would notice is missing, each tied to the step that
    fixes it. Cheap: config reads only, no library walk."""
    kinds = {}
    for s in real_sources():
        t = (s.get("type") or "").lower()
        t = {"films": "film", "programs": "program", "programme": "program",
             "programmes": "program", "adverts": "advert", "idents": "ident",
             "bumpers": "bumper"}.get(t, t)
        kinds[t] = kinds.get(t, 0) + 1
    items = [
        {"id": "programmes", "step": "media", "ok": bool(kinds.get("program") or kinds.get("film")),
         "text": "Somewhere to find programmes or films",
         "why": "Until there are some, the test programme plays."},
        {"id": "adverts", "step": "media", "ok": bool(kinds.get("advert")),
         "text": "An adverts folder",
         "why": "The test advert plays with the test programme. Your own programmes run straight on without one."},
        {"id": "idents", "step": "media", "ok": bool(kinds.get("ident")) or _has_idents(),
         "text": "A station idents folder",
         "why": "Without one, junctions use the generated clock and caption cards."},
    ]
    try:
        import auth
        items.append({"id": "login", "step": "security", "ok": auth.enabled(), "optional": True,
                      "text": "A password on the control panel",
                      "why": "Optional — anyone on your home network can change the station without one."})
    except Exception:  # noqa: BLE001
        pass
    return items
