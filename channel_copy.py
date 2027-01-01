"""Copy chosen settings from one channel to another.

Asked for 2026-12-09: "a settings copy function so i can say, XY and Z from
channel 4 - copy to channel 3". Works on the per-channel files (channels.SPLITTABLE),
but down to the single setting or the single card, because the wholesale copy
already exists (a new channel can be cloned) and is rarely what is wanted
between two stations that have both been set up.

Three things never travel, whatever is asked for:
  * the SCHEDULE: listings belong to the channel that airs them;
  * the channel's IDENTITY: its name and logos, as in channels._seed_fresh_config;
  * RUNNING STATE kept beside settings, such as when auto-generate last ran.

Every file is set aside before it is written, and undo() puts a whole copy back.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import channels

logger = logging.getLogger(__name__)

_NEVER = {
    "graphics_config.json": {"channel_name", "channel_short", "dog_image", "station_logo", "branding"},
    "auto_generate_config.json": {"last_run_date", "last_run_day", "last_run_status"},
}
# Files that are a list of things, and the key the list sits under (None: the file IS the list).
_LISTS = {
    "producer_templates.json": None,
    "saved_sequences.json": None,
    "recurring_slots.json": "slots",
    "seasons.json": "seasons",
    "dayparts.json": "dayparts",
    "rules.json": "rules",
}
_STAMP_RE = re.compile(r"^\d{8}-\d{6}-\d{6}$")


def _areas() -> List[tuple]:
    return [(f, label) for f, label in channels.SPLITTABLE if f != "schedule.json"]


def _read(filename: str, number: int) -> Any:
    """What the channel actually uses, the shared file included."""
    try:
        return json.loads(Path(channels.config_path(filename, number)).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [] if filename in _LISTS and _LISTS[filename] is None else {}


def _items(filename: str, data: Any) -> List[Dict[str, Any]]:
    key = _LISTS[filename]
    raw = data if key is None else (data or {}).get(key)
    return [x for x in (raw or []) if isinstance(x, dict)]


def _last(path: Any) -> str:
    return str(path or "").rstrip("/").split("/")[-1]


def _identity(filename: str, item: Dict[str, Any]) -> str:
    """What makes it the same thing on both channels."""
    if filename == "recurring_slots.json":
        what = item.get("series") or item.get("directory") or item.get("tag") or (item.get("news") or {}).get("title") or ""
        return "|".join([",".join(sorted(item.get("days") or [])), str(item.get("time")), str(what)])
    if filename == "dayparts.json":
        return f"{item.get('day') or ''}|{item.get('name')}"
    return str(item.get("id") or item.get("name") or item.get("label") or json.dumps(item, sort_keys=True))


def _label(filename: str, item: Dict[str, Any]) -> str:
    if filename == "recurring_slots.json":
        what = item.get("series") or (_last(item["directory"]) if item.get("directory") else None) \
            or (item.get("news") or {}).get("title") or item.get("note") or f"#{item.get('tag')}"
        days = item.get("days") or []
        when = ("Every day" if len(days) == 7 else ", ".join(d[:3].title() for d in days))
        return f"{what} ({when} {item.get('time')})"
    if filename == "dayparts.json":
        day = f"{item['day'].title()} " if item.get("day") else ""
        return f"{day}{str(item.get('name')).replace('_', ' ')} ({item.get('time_range')})"
    return str(item.get("name") or item.get("label") or item.get("id") or "Unnamed").replace("_", " ")


def _short(v: Any) -> str:
    if isinstance(v, bool):
        return "on" if v else "off"
    if v is None or v == "":
        return "not set"
    if isinstance(v, (list, dict)):
        return f"{len(v)} item{'' if len(v) == 1 else 's'}"
    s = str(v)
    return s if len(s) <= 40 else s[:37] + "..."


def _check(src: Any, dst: Any) -> Optional[str]:
    if not isinstance(src, int) or not isinstance(dst, int) or isinstance(src, bool) or isinstance(dst, bool):
        return "Choose which channel to copy from and to"
    if src == dst:
        return "Choose two different channels"
    for n in (src, dst):
        if not channels.exists(n):
            return f"There is no channel {n}"
    return None


def compare(src: int, dst: int) -> Dict[str, Any]:
    """Every area that can be copied, and how the two channels differ in it."""
    err = _check(src, dst)
    if err:
        return {"error": err}
    areas = []
    for filename, label in _areas():
        a, b = _read(filename, src), _read(filename, dst)
        rows = []
        if filename in _LISTS:
            there = {_identity(filename, x): x for x in _items(filename, b)}
            for x in _items(filename, a):
                k = _identity(filename, x)
                state = "new" if k not in there else "same" if there[k] == x else "different"
                rows.append({"key": k, "label": _label(filename, x), "state": state})
        # Plain settings: the whole of most files, and whatever sits beside the list in the others.
        skip = _NEVER.get(filename, set()) | {_LISTS.get(filename)}
        if isinstance(a, dict):
            b = b if isinstance(b, dict) else {}
            for k, v in a.items():
                if k in skip or k.startswith("_"):
                    continue
                state = "new" if k not in b else "same" if b[k] == v else "different"
                rows.append({"key": "set:" + k, "label": k.replace("_", " "), "state": state,
                             "from": _short(v), "to": _short(b.get(k)) if k in b else "not set"})
        areas.append({"file": filename, "label": label, "list": filename in _LISTS, "items": rows,
                      "changes": sum(r["state"] != "same" for r in rows)})
    return {"from": src, "to": dst, "areas": areas}


def _warnings(filename: str, items: List[Dict[str, Any]], dst: int) -> List[str]:
    """Things that will copy fine but find nothing to play on the other channel."""
    out = []
    try:
        media = {s["name"]: s for s in (channels._load_media_sources() or {}).get("sources", [])}
        for x in items:
            if filename == "recurring_slots.json":
                for d in [x.get("directory"), *(x.get("then") or [])]:
                    if d and not channels.allows_path(d + "/x", media, dst):
                        out.append(f"{_label(filename, x)}: this channel's line-up doesn't include the {_last(d)} folder")
                        break
            elif filename == "saved_sequences.json":
                for s in sorted({st["source"] for st in x.get("steps") or []
                                 if isinstance(st, dict) and st.get("source") in media}):
                    if not channels.allows_source(s, dst):
                        out.append(f"{_label(filename, x)}: this channel's line-up doesn't include {s}")
    except Exception:  # noqa: BLE001 - advice only
        logger.debug("Copy warnings skipped", exc_info=True)
    return out


def copy(src: int, dst: int, areas: List[Dict[str, Any]]) -> Dict[str, Any]:
    """areas: [{file, keys: [...], replace: bool}]. `replace` (lists only) also
    removes what the other channel has and the chosen set does not."""
    err = _check(src, dst)
    if err:
        return {"error": err}
    known = dict(_areas())
    todo: Dict[str, Any] = {}
    for a in areas or []:
        if not isinstance(a, dict) or a.get("file") not in known:
            return {"error": f"{(a or {}).get('file') if isinstance(a, dict) else a} can't be copied between channels"}
        keys = {str(k) for k in (a.get("keys") or [])}
        if keys:
            todo[a["file"]] = {"keys": keys, "replace": bool(a.get("replace"))}
    if not todo:
        return {"error": "Nothing was chosen to copy"}

    # A sequence is made of cards. Bring any it uses that the other channel lacks.
    brought = []
    if "saved_sequences.json" in todo:
        used = json.dumps([x for x in _items("saved_sequences.json", _read("saved_sequences.json", src))
                           if _identity("saved_sequences.json", x) in todo["saved_sequences.json"]["keys"]])
        have = {str(x.get("id")) for x in _items("producer_templates.json", _read("producer_templates.json", dst))}
        cards = todo.setdefault("producer_templates.json", {"keys": set(), "replace": False})
        for x in _items("producer_templates.json", _read("producer_templates.json", src)):
            cid = str(x.get("id") or "")
            wanted = cid and f'"{cid}"' in used and cid not in cards["keys"]
            if wanted and (cid not in have or cards["replace"]):
                cards["keys"].add(cid)
                brought.append(_label("producer_templates.json", x))
        if not cards["keys"]:
            del todo["producer_templates.json"]

    new, copied, warnings = {}, {}, []
    for filename, want in todo.items():
        a, b = _read(filename, src), _read(filename, dst)
        n = 0
        if filename in _LISTS:
            chosen = [x for x in _items(filename, a) if _identity(filename, x) in want["keys"]]
            n += len(chosen)
            warnings += _warnings(filename, chosen, dst)
            mine = _items(filename, b)
            if chosen and want["replace"]:
                merged = chosen
            else:
                by = {_identity(filename, x): x for x in chosen}
                merged = [by.pop(_identity(filename, x), x) for x in mine] + list(by.values())
            if filename == "recurring_slots.json":
                merged.sort(key=lambda r: str(r.get("time")))
            if _LISTS[filename] is None:
                b = merged
            else:
                b = dict(b if isinstance(b, dict) else {}, **{_LISTS[filename]: merged})
        if isinstance(a, dict):
            b = dict(b if isinstance(b, dict) else {})
            for k, v in a.items():
                if "set:" + k in want["keys"] and k not in _NEVER.get(filename, set()) and k != _LISTS.get(filename):
                    b[k] = v
                    n += 1
        if n:
            new[filename], copied[filename] = b, n
    if not new:
        return {"error": "None of those settings are on that channel any more. Reload and try again."}

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    written = []
    try:
        for filename, data in new.items():
            path = Path(channels.config_write_path(filename, dst))
            kept = path.with_name(f"{path.name}.precopy-{stamp}")
            if path.exists():
                shutil.copy2(path, kept)
            else:
                # It was using the main station's. An empty marker means undo removes the file.
                kept.write_text("")
            written.append(filename)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001 - all of it or none of it
        logger.exception("Settings copy failed part-way; putting it back")
        if written:
            undo(dst, stamp)
        return {"error": f"Could not copy: {e}"}
    logger.info("Copied settings from channel %s to %s: %s", src, dst, copied)
    return {"status": "copied", "stamp": stamp, "to": dst, "files": list(new),
            "copied": [{"label": known[f], "count": n} for f, n in copied.items()],
            "brought": brought, "warnings": warnings}


def undo(dst: int, stamp: str) -> Dict[str, Any]:
    """Put back every file one copy changed."""
    if not _STAMP_RE.match(str(stamp or "")) or not channels.exists(dst):
        return {"error": "That copy can't be found"}
    back = []
    for filename, _label_ in _areas():
        path = Path(channels.config_write_path(filename, dst))
        kept = path.with_name(f"{path.name}.precopy-{stamp}")
        if not kept.exists():
            continue
        if kept.stat().st_size == 0:
            path.unlink(missing_ok=True)
            kept.unlink()
        else:
            os.replace(kept, path)
        back.append(filename)
    if not back:
        return {"error": "That copy has already been undone"}
    logger.info("Undid settings copy %s on channel %s: %s", stamp, dst, back)
    return {"status": "undone", "files": back}
