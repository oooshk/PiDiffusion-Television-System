"""What the scheduling rules, dayparts and regular slots actually cover.

Read-only. Built for the "What's covered" tab: three views of one channel's
scheduling setup, worked out from the live config and library so nobody has to
open each JSON file and cross-reference tags by hand.

  by_time    - a week grid: for each day and hour, the daypart in force, any
               tag restriction on it, and the regular slots starting then.
  rules      - every rule that names a tag, and the show folders carrying it
               (fully or only partly).
  folders    - every show folder the channel may programme: its tags (its own
               folder tags, inherited ones and the common per-episode ones),
               its regular slots and rules, and whether anything schedules it
               beyond general fill.

Tags are matched with rules_engine.tags_match and include folder tags via
MediaScanner.get_items_with_metadata, so this reports exactly what the
scheduler would see.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import rules_engine

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

# Programme-ish sources only: adverts, idents and music are not "shows".
_CONTENT_TYPES = ("programme", "program", "programs", "film", "films")

# Sub-folders that are part of one show rather than a show of their own, so
# "Blackadder/Season 2" counts as Blackadder.
_NOISE_DIR = re.compile(
    r"^(?:s(?:eason|eries)?[ ._-]*\d+.*|season.*|series.*|specials?|extras|sample|samples|"
    r"featurettes?|disc[ ._-]*\d+|cd[ ._-]*\d+|part[ ._-]*\d+|vol(?:ume)?[ ._-]*\d+|"
    r".*\(\d+p\)|.*complete.*)$", re.IGNORECASE)

# A tag on at least this share of a folder's episodes (and at least 2 of them)
# is offered as a folder-tag suggestion.
SUGGEST_SHARE = 0.6

_CACHE: Dict[Any, tuple] = {}
_CACHE_SECS = 600.0
_LOCK = threading.Lock()
_BUILDING: Dict[Any, bool] = {}
_ERRORS: Dict[Any, str] = {}


def _show_folder(rel_dir: str) -> str:
    """The show a file belongs to, as a folder path relative to its source root:
    its own directory, minus any trailing season/sample/extras-type parts."""
    parts = [p for p in rel_dir.split("/") if p]
    while len(parts) > 1 and _NOISE_DIR.match(parts[-1]):
        parts.pop()
    return "/".join(parts)


def _slot_label(path: str) -> str:
    return os.path.basename(str(path).rstrip("/")) or str(path)


def _rule_tags(rule: dict) -> List[str]:
    """Every tag a rule refers to, for coverage purposes."""
    out: List[str] = []
    for key in ("target_tag", "programme_tag"):
        out += rules_engine.tag_list(rule.get(key))
    return [t for t in out if t]


def _describe_rule(rule: dict) -> str:
    a = rule.get("action")
    tag = ", ".join(rules_engine.tag_list(rule.get("target_tag")))
    when = rule.get("when")
    if a == "restrict_to_tag":
        only = " (and never outside it)" if rule.get("exclusive") else ""
        return f"During {rule.get('daypart')}: only programmes tagged {tag}{only}"
    if a == "only_after_time":
        what = f"rating {rule.get('rating')}" if when == "rating" else (tag or "matching items")
        return f"{what}: not before {rule.get('time', '21:00')}"
    if a == "only_before_time":
        what = f"rating {rule.get('rating')}" if when == "rating" else (tag or "matching items")
        return f"{what}: not after {rule.get('time')}"
    if a == "play_next_with_tag":
        return f"After a programme tagged {rule.get('programme_tag')}: play one tagged {tag}"
    if a == "insert_bumper_with_tag":
        days = ", ".join(rule.get("day") or []) if isinstance(rule.get("day"), list) else rule.get("day")
        return f"{(days or 'Every day').title()}: bumper tagged {tag} {str(rule.get('position') or '').replace('_', ' ')}"
    return f"{when or ''} {a or ''}".strip()


def _load_slots() -> List[dict]:
    try:
        import channels
        p = Path(channels.config_path("recurring_slots.json"))
    except Exception:  # noqa: BLE001
        p = Path("config/recurring_slots.json")
    try:
        data = json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return []
    return list((data or {}).get("slots") or []) if isinstance(data, dict) else list(data or [])


def build(scanner, channel_number: Optional[int] = None, force: bool = False) -> Dict[str, Any]:
    """The coverage report for one channel, synchronously. Reading every
    programme sidecar over the NAS takes ~30s, so the web tab uses
    get_or_start() instead and never waits on this."""
    report = _build(scanner, channel_number)
    with _LOCK:
        _CACHE[channel_number] = (time.time(), report)
    return report


def get_or_start(scanner, channel_number: Optional[int] = None,
                 force: bool = False) -> Dict[str, Any]:
    """Whatever report is cached (possibly none), starting a background build
    when it is missing, stale or `force`d. The reply says which:
    {"report": ... or None, "building": bool, "age": seconds, "error": ...}."""
    import channels
    key = channel_number
    with _LOCK:
        hit = _CACHE.get(key)
        stale = (hit is None) or force or (time.time() - hit[0] >= _CACHE_SECS)
        start = stale and not _BUILDING.get(key)
        if start:
            _BUILDING[key] = True
            _ERRORS.pop(key, None)
        building = _BUILDING.get(key, False)

    if start:
        def _run() -> None:
            # The editing-channel context is per request; carry it into the
            # thread so rules/dayparts/slots load for the right channel.
            channels.set_editing(key)
            try:
                build(scanner, key)
            except Exception as e:  # noqa: BLE001
                import logging
                logging.getLogger(__name__).exception("Coverage build failed")
                with _LOCK:
                    _ERRORS[key] = str(e)
            finally:
                with _LOCK:
                    _BUILDING[key] = False
        threading.Thread(target=_run, daemon=True, name=f"coverage-{key}").start()

    return {
        "report": hit[1] if hit else None,
        "building": building,
        "age": (time.time() - hit[0]) if hit else None,
        "error": _ERRORS.get(key),
    }


def invalidate() -> None:
    """Mark every cached report stale (kept on screen until the rebuild lands)."""
    with _LOCK:
        for k, (t, r) in list(_CACHE.items()):
            _CACHE[k] = (0.0, r)


def _build(scanner, channel_number: Optional[int]) -> Dict[str, Any]:
    import channels
    rules = rules_engine.load_rules()
    dayparts = rules_engine.load_dayparts()
    slots = _load_slots()

    tag_rules = [r for r in rules if _rule_tags(r)]
    rule_tag_set = {t.lower() for r in tag_rules for t in _rule_tags(r)}

    # ---- folders -------------------------------------------------------------
    folders: Dict[str, Dict[str, Any]] = {}
    for name, source in (scanner.sources or {}).items():
        if not source.get("enabled", True):
            continue
        if (source.get("type") or "").lower() not in _CONTENT_TYPES:
            continue
        if "music" in (name or "").lower():
            continue
        if not channels.allows_source(name, channel_number) and not (
                (channels.get(channel_number) or {}).get("folders") or {}).get(name):
            continue
        root = str(source.get("path") or "").rstrip("/")
        try:
            items = scanner.get_items_with_metadata(name) or []
        except Exception:  # noqa: BLE001
            continue
        items = channels.filter_items(items, scanner.sources, channel_number)
        ft_exact = {str(e.get("path") or "").rstrip("/"): list(e.get("tags") or [])
                    for e in (source.get("folder_tags") or []) if isinstance(e, dict)}
        for it in items:
            path = str(it.get("path") or "")
            if not path:
                continue
            meta = it.get("metadata") or {}
            rel = os.path.relpath(os.path.dirname(path), root) if root else os.path.dirname(path)
            rel = "" if rel == "." else rel
            # A film library keeps each film in a folder of its own, so a film
            # source is one row, not hundreds.
            show = "" if (source.get("type") or "").lower() in ("film", "films") else _show_folder(rel)
            fkey = f"{name}::{show}"
            f = folders.get(fkey)
            if f is None:
                abs_dir = f"{root}/{show}" if show else root
                f = folders[fkey] = {
                    "source": name, "folder": show, "path": abs_dir,
                    "label": show.split("/")[-1] if show else name,
                    "group": show.split("/")[0] if "/" in show else ("" if not show else ""),
                    "count": 0, "disabled": 0, "after_21": 0,
                    "_tags": Counter(), "_own": Counter(),
                    "folder_tags": ft_exact.get(abs_dir, []),
                    "inherited_tags": [],
                }
                inh = scanner.inherited_tags(source, abs_dir + "/x")
                f["inherited_tags"] = [t for t in inh if t not in f["folder_tags"]]
            f["count"] += 1
            if meta.get("disabled"):
                f["disabled"] += 1
            if meta.get("watershed") == "after_21":
                f["after_21"] += 1
            tags = {str(t).strip().lower() for t in (meta.get("tags") or []) if str(t).strip()}
            f["_tags"].update(tags)
            f.setdefault("_files_tags", []).append(tags)

    # ---- slots -> folders ----------------------------------------------------
    slot_rows = []
    folder_slots: Dict[str, List[dict]] = defaultdict(list)
    for s in slots:
        dirs = [d for d in [s.get("directory")] + list(s.get("then") or []) if d]
        row = {
            "days": list(s.get("days") or []), "time": s.get("time"),
            "note": s.get("note") or "", "random": bool(s.get("random")),
            "repeats": bool(s.get("repeats")), "tag": s.get("tag"),
            "shows": [], "source": s.get("source"),
        }
        for d in dirs:
            d = str(d).rstrip("/")
            n = 0
            for fk, f in folders.items():
                if f["path"] == d or f["path"].startswith(d + "/") or d.startswith(f["path"] + "/"):
                    n += f["count"] if (f["path"] == d or f["path"].startswith(d + "/")) else 0
                    folder_slots[fk].append({"days": row["days"], "time": row["time"], "note": row["note"]})
            row["shows"].append({"path": d, "label": _slot_label(d), "episodes": n,
                                 "exists": os.path.isdir(d)})
        slot_rows.append(row)
    slot_rows.sort(key=lambda r: (min([DAYS.index(d) for d in r["days"] if d in DAYS] or [9]), r["time"] or ""))

    # ---- rules -> folders ----------------------------------------------------
    rule_rows = []
    folder_rules: Dict[str, List[dict]] = defaultdict(list)
    for r in tag_rules:
        tags = _rule_tags(r)
        covered = []
        for fk, f in folders.items():
            n = sum(1 for ts in f.get("_files_tags", []) if rules_engine.tags_match(ts, tags))
            if n:
                covered.append({"key": fk, "label": f["label"], "folder": f["folder"],
                                "source": f["source"], "matched": n, "count": f["count"]})
                folder_rules[fk].append({"id": r.get("id"), "matched": n, "full": n == f["count"]})
        covered.sort(key=lambda c: (c["matched"] == c["count"], c["folder"].lower()))
        rule_rows.append({
            "id": r.get("id"), "tags": tags, "description": _describe_rule(r),
            "daypart": r.get("daypart"), "action": r.get("action"),
            "folders": covered,
            "episodes": sum(c["matched"] for c in covered),
            "partial": sum(1 for c in covered if c["matched"] < c["count"]),
        })
    # Rating/time rules have no tag but are still worth listing.
    other_rules = [{"id": r.get("id"), "description": _describe_rule(r)}
                   for r in rules if r not in tag_rules]

    # ---- folder rows ---------------------------------------------------------
    folder_rows = []
    for fk, f in folders.items():
        n = f["count"]
        common = [(t, c) for t, c in f["_tags"].most_common() if c >= 2 and c / n >= SUGGEST_SHARE]
        have = {t.lower() for t in f["folder_tags"] + f["inherited_tags"]}
        suggest = [{"tag": t, "share": round(c / n, 2), "rule_tag": t in rule_tag_set}
                   for t, c in common if t not in have]
        suggest.sort(key=lambda s: (not s["rule_tag"], -s["share"]))
        rule_tag_presence = {t: f["_tags"][t] for t in rule_tag_set if f["_tags"].get(t)}
        status = ("regular" if folder_slots.get(fk) else
                  "rules" if folder_rules.get(fk) else "fill")
        folder_rows.append({
            "key": fk, "source": f["source"], "folder": f["folder"], "path": f["path"],
            "label": f["label"], "count": n, "disabled": f["disabled"],
            "after_21": f["after_21"],
            "folder_tags": f["folder_tags"], "inherited_tags": f["inherited_tags"],
            "common_tags": [{"tag": t, "share": round(c / n, 2)} for t, c in f["_tags"].most_common(8)],
            "rule_tags": rule_tag_presence,
            "suggest": suggest[:6],
            "slots": folder_slots.get(fk, []),
            "rules": folder_rules.get(fk, []),
            "status": status,
        })
    folder_rows.sort(key=lambda r: (r["source"].lower(), r["folder"].lower()))

    # ---- by time ---------------------------------------------------------------
    watershed = [r for r in rules if r.get("action") == "only_after_time"]
    grid = {}
    for day in DAYS:
        hours = []
        for h in range(24):
            m = h * 60 + 30
            dp = rules_engine.current_daypart(day, m, dayparts)
            restrict = rules_engine.restricted_tag(day, m, rules, dayparts)
            starts = [{"time": s["time"], "shows": [x["label"] for x in s["shows"]],
                       "note": s["note"], "random": s["random"]}
                      for s in slot_rows
                      if day in s["days"] and s["time"] and int(str(s["time"])[:2]) == h]
            hours.append({
                "hour": h, "daypart": dp,
                "restrict": rules_engine.tag_list(restrict) if restrict else [],
                "slots": starts,
                "watershed": any(h * 60 >= rules_engine._tmin(r.get("time", "21:00")) for r in watershed),
            })
        grid[day] = hours

    try:
        ch = channels.get(channel_number) or {}
        ch_name = ch.get("name") or ch.get("label") or f"Channel {channel_number}"
    except Exception:  # noqa: BLE001
        ch_name = ""
    return {
        "channel": {"number": channel_number, "name": ch_name},
        "generated_at": time.time(),
        "dayparts": dayparts,
        "rules": rule_rows,
        "other_rules": other_rules,
        "slots": slot_rows,
        "folders": folder_rows,
        "by_time": grid,
        "rule_tags": sorted(rule_tag_set),
        "totals": {
            "folders": len(folder_rows),
            "episodes": sum(r["count"] for r in folder_rows),
            "regular": sum(1 for r in folder_rows if r["status"] == "regular"),
            "rules": sum(1 for r in folder_rows if r["status"] == "rules"),
            "fill": sum(1 for r in folder_rows if r["status"] == "fill"),
        },
    }
