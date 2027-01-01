"""Era presets — one dropdown that sets the station to a period's shape.

A preset is a portable, self-contained description of how a channel of some
era and country ran: when its broadcast day started and ended, what kind of
programming sat in which daypart, how much advertising it carried and in what
shape, whether it closed down at night. Selecting one rewrites the config
files that drive scheduling.

Three rules this module exists to enforce, all set by the operator:

1. **Authoritative about the era, silent about the rest.** What a preset
   describes it sets outright; it does not negotiate with what was there. But two
   of its files also hold how this station is run (is the nightly rebuild on, how
   soon may a film come round again), and those settings are left alone: see
   _PATCHED. The channel's regular programmes can be kept too (`keep_regular`).
   Every file is copied first and undo() puts the lot back.

2. **Portable, not personal.** Presets ship in the repo for other people to
   use. They must never contain anything about one box: no `/mnt/...` paths,
   no media-source names, no station branding, no HDMI or NAS settings.
   Content is referenced by TAG ONLY, using tag_taxonomy's canonical names, so
   a preset means the same thing against a stranger's library. `validate()`
   rejects a preset that breaks this.

3. **Structurally general.** Rolling news has no closedown and no films; US
   commercial television carried roughly double the UK's advertising, in more
   frequent breaks, with no closedown at all by the 1980s. So "there is a
   closedown" and "advertising is capped per clock hour" are FIELDS, not
   assumptions. A schema designed against the British presets alone would have
   hard-coded both.

What a preset does NOT set: media sources, NAS servers, branding, graphics,
HDMI output, or anything else specific to the machine it runs on.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

PRESET_DIR = Path("config/presets")
CONFIG_DIR = Path("config")

# Files a preset is allowed to rewrite. Anything not listed here is
# machine-specific and stays the operator's, whatever a preset asks for.
_WRITABLE_NAMES = {
    "dayparts": "dayparts.json",
    "recurring_slots": "recurring_slots.json",
    "advert_rules": "advert_rules.json",
    "auto_generate": "auto_generate_config.json",
    "picture": "picture_look.json",
    "news": "news_config.json",
}
# What each preset replaced, newest last, so they can be put back one at a time:
# somebody trying four eras in a row still gets to their own station again.
_UNDO_NAME = "preset_undo.json"
_UNDO_STEPS = 20


def _writable() -> dict:
    """The files a preset may rewrite, resolved for the channel ON AIR.

    A preset describes how one station of an era ran, so applying it must
    reshape THAT channel and no other. Resolved through
    channels.config_write_path, which forks a copy rather than following the
    read-time fallback to the shared file — otherwise setting channel 2 to
    "Commercial 1980s" would quietly rewrite channel 1's dayparts and advert rules."""
    try:
        import channels
        return {k: Path(channels.config_write_path(v)) for k, v in _WRITABLE_NAMES.items()}
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return {k: CONFIG_DIR / v for k, v in _WRITABLE_NAMES.items()}


# Backwards-compatible view for readers that just want the names/shape.
WRITABLE = {k: CONFIG_DIR / v for k, v in _WRITABLE_NAMES.items()}

# A preset that mentions any of these is malformed — they are properties of a
# particular installation, not of an era. Checked by validate() so a bad
# preset is caught in review rather than after it has rewritten someone's
# config.
_FORBIDDEN_SUBSTRINGS = ("/mnt/", "/home/", "/media/", "C:\\", "\\\\")
_FORBIDDEN_KEYS = ("source", "directory", "path", "file_path", "nas",
                   "channel_name", "branding", "dog_image", "audio_device")


# ---------------------------------------------------------------- loading --

def list_presets() -> List[Dict[str, Any]]:
    """Every shipped preset, as summaries for a dropdown. Never raises: a
    malformed file is logged and skipped rather than breaking the list."""
    out: List[Dict[str, Any]] = []
    if not PRESET_DIR.is_dir():
        return out
    for p in sorted(PRESET_DIR.glob("*.json")):
        try:
            d = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Skipping unreadable preset %s: %s", p.name, e)
            continue
        out.append({
            "id": d.get("id") or p.stem,
            "name": d.get("name") or p.stem,
            "description": d.get("description", ""),
            "country": (d.get("era") or {}).get("country", ""),
            "years": (d.get("era") or {}).get("years", ""),
            "picture": d.get("picture") or "off",
            "teletext": d.get("teletext") or {},  # whether it would have had a text service, and what sort
            "brand": d.get("brand", ""),          # it goes with a ready-made look (branding/packs.py)
            "kinds": [k for k, v in ((d.get("content_mix") or {}).get("genre_distribution") or {}).items() if v],
        })
    return out


def load(preset_id: str) -> Optional[Dict[str, Any]]:
    """One preset by id, or None. `preset_id` is matched against the filename
    stem — sanitised, so it can't escape the preset directory."""
    safe = re.sub(r"[^a-z0-9_-]", "", str(preset_id).lower())
    if not safe:
        return None
    p = PRESET_DIR / f"{safe}.json"
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None


# ------------------------------------------------------------- validation --

def validate(preset: Dict[str, Any]) -> List[str]:
    """Problems with a preset, empty when it's fine. Enforces the portability
    rule above — a preset carrying a filesystem path or a media-source name
    would work on the box it was written on and silently produce an empty
    schedule on anyone else's."""
    problems: List[str] = []
    if not preset.get("id"):
        problems.append("missing 'id'")
    if not preset.get("name"):
        problems.append("missing 'name'")

    blob = json.dumps(preset).lower()
    for bad in _FORBIDDEN_SUBSTRINGS:
        if bad.lower() in blob:
            problems.append(f"contains a filesystem path ({bad!r}) — presets must be portable")

    def walk(node: Any, trail: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k.lower() in _FORBIDDEN_KEYS:
                    problems.append(
                        f"{trail}{k!r} is machine-specific — reference content by tag instead")
                walk(v, f"{trail}{k}.")
        elif isinstance(node, list):
            for item in node:
                walk(item, trail)

    walk(preset)

    import picture_look
    if preset.get("picture") and not any(x["id"] == preset["picture"] for x in picture_look.LOOKS):
        problems.append(f"there is no picture look {preset['picture']!r}")
    for dp in preset.get("dayparts", []):
        tr = dp.get("time_range", "")
        if not re.match(r"^\d{2}:\d{2}-\d{2}:\d{2}$", tr):
            problems.append(f"daypart {dp.get('name')!r} has a bad time_range {tr!r}")
    return problems


# --------------------------------------------------------------- coverage --

def required_tags(preset: Dict[str, Any]) -> List[str]:
    """Every canonical tag the preset depends on, deduped and ordered."""
    tags: List[str] = []
    for dp in preset.get("dayparts", []):
        tags.extend(dp.get("tags", []))
    for slot in preset.get("lineup", []):
        if slot.get("tag"):
            tags.append(slot["tag"])
    tags.extend((preset.get("content_mix") or {}).get("genre_distribution", {}).keys())
    seen: List[str] = []
    for t in tags:
        if t and t not in seen:
            seen.append(t)
    return seen


def coverage(preset: Dict[str, Any],
             library_tag_counts: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    """What the preset needs against what the library actually has.

    A preset is only as good as the tags in the library it's applied to —
    "kids, Saturday morning" produces empty slots if nothing is tagged `kids`.
    For a new user with an unsorted library this is the difference between a
    preset working and a day of holes, so it is reported BEFORE applying.
    Informational, never a blocker: an era is still worth setting up before
    the content to fill it exists.
    """
    if library_tag_counts is None:
        library_tag_counts = _library_tag_counts()
    wanted = required_tags(preset)
    have = {t: int(library_tag_counts.get(t, 0)) for t in wanted}
    missing = [t for t, n in have.items() if n == 0]
    thin = [t for t, n in have.items() if 0 < n < 3]
    return {
        "wanted": wanted,
        "counts": have,
        "missing": missing,
        "thin": thin,
        "ok": not missing,
        "summary": (
            "every tag this preset uses has content"
            if not missing else
            f"no content tagged: {', '.join(missing)} — those slots fall back to general programming"
        ),
    }


METADATA_DIR = Path("metadata")


def _library_tag_counts() -> Dict[str, int]:
    """Tag -> number of library items carrying it.

    Metadata lives in one JSON sidecar per media file under `metadata/`
    (see MetadataStore._sidecar_path), so this walks them rather than asking
    the store — there is no whole-library accessor. Tags are normalised on the
    way in so a sidecar written before tag_taxonomy existed still counts
    towards its canonical category.

    Best-effort: an unreadable tree yields an empty map, which surfaces in the
    preview as "nothing is tagged" rather than crashing it.
    """
    counts: Dict[str, int] = {}
    try:
        # normalize() takes ONE tag; normalize_tags() takes the list. Passing a
        # list to the former silently yields nothing useful, so be explicit.
        from tag_taxonomy import normalize_tags
    except Exception:  # noqa: BLE001
        normalize_tags = None  # type: ignore[assignment]
    try:
        for side in METADATA_DIR.rglob("*.json"):
            try:
                data = json.loads(side.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            tags = data.get("tags") or []
            if normalize_tags is not None:
                try:
                    tags = normalize_tags(tags)
                except Exception:  # noqa: BLE001
                    pass
            for tag in tags:
                counts[tag] = counts.get(tag, 0) + 1
    except Exception:  # noqa: BLE001
        logger.warning("Could not scan metadata for preset coverage", exc_info=True)
    return counts


# ---------------------------------------------------------------- mapping --

def to_config(preset: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The preset rendered into the actual config files it drives.

    Kept separate from apply() so a preview can show exactly what would be
    written without writing it, and so the mapping can be unit-tested without
    touching a live station.
    """
    return {
        "dayparts": _dayparts_from(preset),
        "recurring_slots": _slots_from(preset),
        "advert_rules": _advert_rules_from(preset),
        "auto_generate": _autogen_from(preset),
        "picture": _picture_from(preset),
        "news": {"enabled": False, **(preset.get("news") or {})},
    }


def _picture_from(preset: Dict[str, Any]) -> Dict[str, Any]:
    """The kind of set the era was watched on (picture_look.py), a clean picture
    unless the preset names one."""
    import picture_look
    return picture_look.of_look(preset.get("picture") or "off")


def _dayparts_from(preset: Dict[str, Any]) -> Dict[str, Any]:
    out = []
    for dp in preset.get("dayparts", []):
        entry = {"name": dp["name"], "time_range": dp["time_range"]}
        if dp.get("day"):
            entry["day"] = dp["day"]
        out.append(entry)
    return {"dayparts": out}


def _slots_from(preset: Dict[str, Any]) -> Dict[str, Any]:
    """Lineup points, by TAG. A preset never names a source or a directory —
    see the portability rule — so what ships is 'a quiz, weekdays at 19:00'
    and the scheduler resolves it against whatever the local library has."""
    slots = []
    for s in preset.get("lineup", []):
        entry = {"days": s["days"], "time": s["time"]}
        if s.get("tag"):
            entry["tag"] = s["tag"]
            if s["tag"] == "film":
                # Any film that suits the hour. A plain tag slot takes them in
                # order and keeps everything with that tag for itself, which for
                # "film" left the rest of the week without any.
                entry.update(random=True, source="films")
            elif s["tag"] not in ("local_news", "national_news"):
                # For the news, keeping the label to its slot is the point. For
                # "comedy" or "kids" it would keep them off for the rest of the week.
                entry["shared"] = True
        if s.get("note"):
            entry["note"] = s["note"]
        slots.append(entry)
    return {"slots": slots}


def _advert_rules_from(preset: Dict[str, Any]) -> Dict[str, Any]:
    """Era advertising described in human terms -> advert_rules.json's fields.

    The preset says "7 minutes an hour, two internal breaks, spots typically
    30-45s"; this turns that into the seconds-and-counts the engine wants. A
    preset with advertising disabled (BBC-style) produces a config that keeps
    the junction furniture but books no spots.
    """
    ad = preset.get("advertising") or {}
    enabled = bool(ad.get("enabled", True))
    per_hour_min = float(ad.get("minutes_per_hour", 7.0)) if enabled else 0.0
    break_secs = int(ad.get("break_target_seconds", 140))
    spot_lo, spot_hi = (ad.get("spot_seconds_typical") or [30, 45])[:2]
    internal = int(ad.get("internal_breaks_per_hour", 2)) if enabled else 0

    # BOTH branches must emit the SAME KEYS. apply() patches advert_rules
    # rather than replacing it (it carries operational settings a preset has no
    # business resetting), so a key emitted by only one branch survives a
    # switch and contradicts the preset now in force. Found by review, then
    # reproduced: public-service -> commercial-1980s left `break_fill_enabled: false`
    # stuck under `enabled: true`, silently disabling break filling for a
    # commercial era; the reverse left `break_target_seconds`,
    # `min_part_minutes` and `breaks_by_duration` behind under `enabled:
    # false`. Hence zeroed values below rather than omitted ones.
    return {
        "enabled": enabled,
        "within_programme_breaks": enabled and internal > 0,
        "break_fill_enabled": enabled,
        "max_advert_seconds_per_hour": int(round(per_hour_min * 60)),
        "break_target_seconds": break_secs if enabled else 0,
        "break_fill_target_seconds": break_secs if enabled else 0,
        "break_min_seconds": int(ad.get("break_min_seconds", max(60, break_secs // 2))) if enabled else 0,
        "break_max_seconds": int(ad.get("break_max_seconds", break_secs * 2)) if enabled else 0,
        "max_advert_seconds": int(spot_hi) if enabled else 0,
        "min_adverts_per_break": int(ad.get("min_adverts_per_break", 2)) if enabled else 0,
        "max_adverts_per_break": int(ad.get("max_adverts_per_break",
                                            max(2, round(break_secs / max(1, spot_lo))))) if enabled else 0,
        "breaks_by_duration": (ad.get("breaks_by_duration") or _breaks_by_duration(internal))
                              if enabled else [{"breaks": 0, "max_minutes": 999}],
        "min_part_minutes": int(ad.get("min_part_minutes", 5)) if enabled else 0,
    }


def _breaks_by_duration(internal_per_hour: int) -> List[Dict[str, int]]:
    """How many internal breaks a programme of a given length carries, derived
    from the era's breaks-per-hour rather than hard-coded to UK practice."""
    if internal_per_hour <= 0:
        return [{"breaks": 0, "max_minutes": 999}]
    step = max(10, int(60 / internal_per_hour))
    out = [{"breaks": 0, "max_minutes": max(10, step // 2)}]
    for n in range(1, max(6, -(-240 // step)) + 1):      # up to four hours: past the last of these there are none at all
        out.append({"breaks": n, "max_minutes": max(10, step // 2) + step * n})
    return out


def _autogen_from(preset: Dict[str, Any]) -> Dict[str, Any]:
    """Broadcast day and content mix. A channel that runs around the clock
    (rolling news, 1990s onward) has no closedown, so start/end span the whole
    day — the schema carries that as a field rather than assuming a sign-off."""
    day = preset.get("broadcast_day") or {}
    mix = preset.get("content_mix") or {}
    start = _hour_of(day.get("start", "00:00"))
    end = _hour_of(day.get("end", "24:00"), end=True)
    out: Dict[str, Any] = {
        "start_hour": start,
        "end_hour": end,
        "film_ratio": float(mix.get("film_ratio", 0.3)),
        "program_ratio": float(mix.get("programme_ratio", 0.7)),
        "genre_distribution": mix.get("genre_distribution", {}),
        "film_genre_distribution": mix.get("film_genre_distribution", {}),
    }
    per_day = day.get("per_day") or {}
    # Always there, even if empty: the last era's hours for a Saturday would
    # otherwise outlive it (this file is patched, see apply).
    out["per_day_hours"] = {
        d: {"start": _hour_of(v.get("start", day.get("start", "00:00"))),
            "end": _hour_of(v.get("end", day.get("end", "24:00")), end=True)}
        for d, v in per_day.items()
    }
    return out


def _hour_of(hhmm: str, end: bool = False) -> int:
    """'09:25' -> 9. An end time past midnight ('00:30') means the day runs
    into the next one, which the generator expresses as 24."""
    try:
        h, m = str(hhmm).split(":")
        h = int(h)
    except (ValueError, AttributeError):
        return 24 if end else 0
    if end and h == 0:
        return 24
    return max(0, min(24, h))


# ------------------------------------------------------------------ apply --

def _own(path: Path) -> Dict[str, Any]:
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(path)


# Files a preset PATCHES. They also hold how this station is run, which has
# nothing to do with an era: whether the nightly rebuild is on, how long before a
# film may come round again, the blackout, the start-up routine, the trailers.
# Replacing auto_generate_config.json whole used to switch the nightly rebuild off.
_PATCHED = ("advert_rules", "auto_generate", "news")


def apply(preset_id: str, sections: Optional[List[str]] = None,
          keep_regular: bool = False) -> Dict[str, Any]:
    """Write the preset into the live config, copying each file first.

    `sections` limits which files are written (defaults to all of them), and
    `keep_regular` leaves the channel's regular programmes as they are. What was
    there is kept as `<name>.prepreset-<timestamp>`, and undo() puts it back.
    """
    preset = load(preset_id)
    if not preset:
        return {"ok": False, "error": f"no such preset: {preset_id}"}
    problems = validate(preset)
    if problems:
        return {"ok": False, "error": "preset is not valid", "problems": problems}

    rendered = to_config(preset)
    targets = [t for t in (sections or list(rendered.keys()))
               if not (keep_regular and t == "recurring_slots")]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    written, backups, errors = [], [], []
    undo_files: Dict[str, Optional[str]] = {}

    writable = _writable()          # resolved for the channel being edited
    for name in targets:
        path = writable.get(name)
        if path is None:
            errors.append(f"{name} is not a file a preset may write")
            continue
        payload = rendered.get(name)
        if payload is None:
            continue
        if name == "news" and not payload["enabled"] and not _own(path):
            continue                    # it was no news channel, and is not to be one
        try:
            backup = None
            if path.exists():
                backup = path.with_suffix(path.suffix + f".prepreset-{stamp}")
                shutil.copy2(path, backup)
                backups.append(str(backup))
            if name in _PATCHED:
                payload = {**_own(path), **payload}
            _write(path, payload)
            undo_files[name] = backup.name if backup else None
            written.append(str(path))
            if name == "news" and payload["enabled"]:
                import channels
                from newsroom import desk
                desk.share_writer(channels.editing_number())
        except OSError as e:
            errors.append(f"{name}: {e}")
    if undo_files:
        try:
            _write(_undo_path(), {"steps": [*_steps(), {
                "preset": preset_id, "name": preset.get("name"),
                "at": datetime.now().isoformat(timespec="minutes"), "files": undo_files}][-_UNDO_STEPS:]})
        except OSError as e:
            errors.append(f"the note for undoing it: {e}")

    logger.info("Applied preset %r: wrote %d file(s), %d backup(s)%s",
                preset_id, len(written), len(backups),
                f", {len(errors)} error(s)" if errors else "")
    return {"ok": not errors, "preset": preset_id, "written": written,
            "backups": backups, "errors": errors}


def _undo_path() -> Path:
    return _writable()["dayparts"].with_name(_UNDO_NAME)


def _steps() -> List[Dict[str, Any]]:
    steps = _own(_undo_path()).get("steps")
    return [s for s in steps if isinstance(s, dict) and s.get("files")] if isinstance(steps, list) else []


def last_applied() -> Optional[Dict[str, Any]]:
    """The preset this channel was last given, if it can still be undone."""
    steps = _steps()
    return {k: steps[-1].get(k) for k in ("preset", "name", "at")} if steps else None


def undo() -> Dict[str, Any]:
    """Put back what the last preset replaced on this channel."""
    steps = _steps()
    note = steps[-1] if steps else None
    if not note:
        return {"ok": False, "error": "There is no preset to undo on this channel"}
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    writable = _writable()
    # All of it or none: half an old station and half a new one is neither.
    missing = [b for n, b in note["files"].items() if b and n in writable
               and not writable[n].with_name(Path(b).name).exists()]
    if missing:
        return {"ok": False, "error": f"The earlier settings are no longer there ({', '.join(missing)})"}
    done = []
    for name, backup in note["files"].items():
        path = writable.get(name)
        if path is None:
            continue
        now = _own(path)
        if path.exists():
            shutil.copy2(path, path.with_suffix(path.suffix + f".preundo-{stamp}"))
        if backup is None:
            path.unlink(missing_ok=True)        # it had none of its own before
        else:
            old = json.loads(path.with_name(Path(backup).name).read_text())
            if name == "auto_generate":
                # What the nightly rebuild has done since is still true.
                old.update({k: v for k, v in now.items() if k.startswith("last_run_")})
            _write(path, old)
        done.append(name)
    if steps[:-1]:
        _write(_undo_path(), {"steps": steps[:-1]})
    else:
        _undo_path().unlink(missing_ok=True)
    logger.info("Preset %r undone: %s", note.get("preset"), ", ".join(done))
    return {"ok": True, "preset": note.get("preset"), "name": note.get("name"), "restored": done}


def _effect_on_channel(rendered: Dict[str, Any]) -> Dict[str, Any]:
    """What the preset would do to THIS channel's own arrangements, in numbers
    the page can put into words."""
    from auto_schedule import load_auto_generate_config
    from rules_engine import load_dayparts, load_rules
    from schedule_generator import load_recurring_slots
    slots = load_recurring_slots()
    own = [s for s in slots if s.get("directory") or s.get("series") or s.get("news")]
    gen = rendered["auto_generate"]

    def outside(s: Dict[str, Any]) -> bool:
        try:
            h, m = (int(x) for x in str(s.get("time")).split(":"))
        except ValueError:
            return False
        for d in s.get("days") or []:
            day = gen["per_day_hours"].get(d) or {"start": gen["start_hour"], "end": gen["end_hour"]}
            first, last = day["start"] * 60, day["end"] * 60
            at = h * 60 + m
            if last <= first:
                last += 24 * 60
            if not (first <= at < last or first <= at + 24 * 60 < last):
                return True
        return False

    new_names = {d["name"] for d in rendered["dayparts"]["dayparts"]}
    old_names = {d.get("name") for d in load_dayparts()}
    rules = [r.get("id") or r.get("daypart") for r in load_rules()
             if r.get("daypart") in old_names and r.get("daypart") not in new_names]
    return {"regular": len(own), "regular_outside_hours": sum(outside(s) for s in own),
            "nightly": bool(load_auto_generate_config().get("enabled")),
            "rules_without_a_time": rules}


def preview(preset_id: str) -> Dict[str, Any]:
    """What applying this preset would do, without doing it."""
    preset = load(preset_id)
    if not preset:
        return {"ok": False, "error": f"no such preset: {preset_id}"}
    rendered = to_config(preset)
    try:
        effect = _effect_on_channel(rendered)
    except Exception:  # noqa: BLE001 — a preview without it is still a preview
        logger.exception("Could not work out what the preset changes on this channel")
        effect = None
    import picture_look
    return {
        "ok": True,
        "preset": {k: preset.get(k) for k in ("id", "name", "description", "era", "notes")},
        "problems": validate(preset),
        "coverage": coverage(preset),
        "config": rendered,
        "channel": effect,
        "picture": next((x["name"] for x in picture_look.LOOKS if x["id"] == rendered["picture"]["look"]), ""),
    }
