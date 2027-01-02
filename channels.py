"""The station's channels — several TV stations from one Pi, one library.

A channel is a NUMBER, a name, a subset of the media sources it may draw from,
and its own copies of whichever config files it wants to differ on. Everything
else — the library, the sidecars, the caches, the NAS and HDMI settings — is
shared, because scanning the same folders once per channel would waste the box
this whole project exists to be gentle on.

Two design points that are load-bearing:

**Config resolves per channel, falling back to the shared file.**
`config_path("schedule.json", 3)` is `config/channels/<id>/schedule.json` when
that file exists, else plain `config/schedule.json`. So the station that
already exists needs NO migration: it is channel 1, it has no per-channel
directory, and every lookup falls through to exactly the files it uses today. A
channel overrides a file simply by having one.

**Numbers are explicit and stable, never list positions.** Adding or deleting a
channel must not renumber the others: the operator will have muscle memory for
them and a remote button is bound to a number, not to "the third one". Stepping
up/down walks the sorted numbers and wraps, skipping gaps the way a tuner does.

Defensive throughout, like system_paths and station_identity: a missing or
malformed file gives you the single default channel rather than an exception,
because everything here sits under something that is trying to put a picture on
a screen.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import channel_share

logger = logging.getLogger(__name__)

# Anchored to this module's directory, not the process CWD — scripts/ helpers
# must read the same file the app does (the reasoning system_paths.py sets out).
_ROOT = Path(__file__).resolve().parent
CONFIG_DIR = _ROOT / "config"
_CHANNELS_PATH = CONFIG_DIR / "channels.json"
_CHANNEL_CONFIG_DIR = CONFIG_DIR / "channels"

# Serialises read-modify-write of channels.json. The web UI can add a channel
# while playout is reading `current`, and a half-written registry would take
# the station off air rather than merely losing an edit.
_lock = threading.RLock()

# `sources: None` means "every enabled source" — the honest default for a
# station that has never been told otherwise, and what channel 1 gets so its
# behaviour is bit-for-bit what it was before channels existed.
_ALL_SOURCES = None

_DEFAULT_ID = "main"


def _default_registry() -> Dict[str, Any]:
    """The single-channel registry an unconfigured station gets: whatever it is
    already called, on channel 1, with the whole library."""
    name = "Example Television"
    try:
        import station_identity
        name = station_identity.short() or station_identity.name() or name
    except Exception:  # noqa: BLE001 — branding is never worth failing over
        pass
    return {"current": 1,
            "channels": [{"number": 1, "id": _DEFAULT_ID, "name": name,
                          "sources": _ALL_SOURCES}]}


def _coerce(raw: Any) -> Dict[str, Any]:
    """Whatever was on disk, turned into a registry that is safe to use.

    Anything unusable is dropped rather than repaired-in-place: a channel with
    no number cannot be tuned to, and guessing one would silently collide with
    a real channel the operator does know the number of."""
    if not isinstance(raw, dict):
        return _default_registry()
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for c in (raw.get("channels") or []):
        if not isinstance(c, dict):
            continue
        try:
            number = int(c.get("number"))
        except (TypeError, ValueError):
            continue
        if number in seen:
            logger.warning("channels.json: duplicate channel number %s — keeping the first", number)
            continue
        seen.add(number)
        folders = c.get("folders")
        if isinstance(folders, dict):
            # {source: [relative dir, ...]} — normalised to forward slashes with
            # no leading/trailing separator, so comparisons are plain string work.
            #
            # "" is the source ROOT and is a REAL selection: "the files loose at
            # the top, and nothing in anybody's subdirectory". It used to be
            # discarded here as though it were blank, which made root-only
            # impossible to express — and that is precisely what the original
            # station needs once another channel is given a subfolder of its
            # own, or it silently starts airing that channel's furniture.
            # Hence `p is not None` rather than a truthiness test. An empty
            # LIST is still dropped just below, and still means "no selection,
            # use the whole source" — a different thing entirely.
            folders = {str(k): sorted({_norm_rel(p) for p in v if p is not None})
                       for k, v in folders.items() if isinstance(v, list)}
            folders = {k: v for k, v in folders.items() if v}
        else:
            folders = {}
        out.append({
            "number": number,
            "id": str(c.get("id") or slug(c.get("name") or f"channel{number}")),
            "name": str(c.get("name") or f"Channel {number}"),
            "sources": list(c["sources"]) if isinstance(c.get("sources"), list) else _ALL_SOURCES,
            "folders": folders,
        })
        shares = channel_share.tidy(c.get("shares"))
        if shares:                      # a guest on another's number: see channel_share.py
            out[-1]["shares"] = shares
    if not out:
        return _default_registry()
    hosts = {c["id"] for c in out if not c.get("shares")}
    for c in out:
        if c.get("shares") and c["shares"]["with"] not in hosts:
            del c["shares"]             # the host has gone: back on its own number
    out.sort(key=lambda c: c["number"])
    current = raw.get("current")
    try:
        current = int(current)
    except (TypeError, ValueError):
        current = out[0]["number"]
    if current not in seen:
        current = out[0]["number"]
    return {"current": current, "channels": out}


def load() -> Dict[str, Any]:
    """The registry. Never raises; an unreadable file gives the default."""
    with _lock:
        try:
            return _coerce(json.loads(_CHANNELS_PATH.read_text()))
        except FileNotFoundError:
            return _default_registry()
        except Exception as e:  # noqa: BLE001
            logger.warning("channels.json unreadable (%s) — using the default channel", e)
            return _default_registry()


def save(reg: Dict[str, Any]) -> bool:
    with _lock:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            _CHANNELS_PATH.write_text(json.dumps(_coerce(reg), indent=2))
            return True
        except Exception as e:  # noqa: BLE001
            logger.error("Could not save channels.json: %s", e)
            return False


def _norm_rel(p: Any) -> str:
    """A source-relative folder in one shape: forward slashes, no leading or
    trailing separator, no '.' for the root. Stored and compared this way so a
    path typed by hand, picked in the UI, or derived from a scan all match."""
    s = str(p or "").replace("\\", "/").strip().strip("/")
    return "" if s in (".", "") else s


def slug(name: str) -> str:
    """A filesystem-safe id from a channel name — it becomes a directory."""
    s = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    return s or "channel"


# --------------------------------------------------------------------------- reading
def list_channels() -> List[Dict[str, Any]]:
    """Every channel, in NUMBER order — the order the remote steps through."""
    return load()["channels"]


# Which channel an unqualified lookup means, for THIS thread/request only.
#
# There are two different "current channels" and conflating them is the whole
# point of this: the channel ON AIR (registry `current`, what the TV shows) and
# the channel BEING EDITED (whichever setup the operator has open in a browser
# tab). They are usually the same and need not be — editing channel 2's
# dayparts must not retune the television.
#
# A ContextVar rather than a global: two browser tabs can be editing different
# channels at the same time, and playout's own thread must never see either of
# them. Playout passes its channel number explicitly, so it is unaffected.
_editing: "contextvars.ContextVar[Optional[int]]" = contextvars.ContextVar(
    "channels_editing", default=None)


def set_editing(number: Optional[int]) -> None:
    """Scope unqualified lookups to `number` for this request. None restores
    'whatever is on air'."""
    _editing.set(number)


@contextlib.contextmanager
def scoped(number: Optional[int]):
    """Read this channel's config for the length of the block, then put back
    exactly what was scoped before — not "whatever is on air".

    For work done ABOUT one channel while another is on air: a card rendered in
    front of a catch-up programme belongs to the channel that programme came
    from, whatever the television happens to be tuned to. set_editing on its own
    is not enough for that, because it has no way back: a caller that finished
    by setting None would silently unpin a request the web layer had scoped with
    X-Channel. Restores by token, so nesting is safe.

    `number` of None means "leave the scope alone" rather than "on air", so a
    caller with nothing to scope to can use this unconditionally."""
    if number is None:
        yield
        return
    token = _editing.set(int(number))
    try:
        yield
    finally:
        _editing.reset(token)


def editing_number() -> int:
    """The channel this request is about — the one being edited if the caller
    said so, else the one on air."""
    n = _editing.get()
    return n if n is not None else load()["current"]


def get(number: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """One channel by number; with none given, the channel this request is
    about (see editing_number) — which is the on-air one unless a caller has
    scoped itself to another."""
    reg = load()
    want = number
    if want is None:
        want = _editing.get()
    if want is None:
        want = reg["current"]
    for c in reg["channels"]:
        if c["number"] == want:
            return c
    return None


def current_number() -> int:
    return load()["current"]


def current() -> Dict[str, Any]:
    """The channel on air. Always returns something — falls back to the lowest
    numbered channel if `current` has gone stale (e.g. it was deleted)."""
    reg = load()
    for c in reg["channels"]:
        if c["number"] == reg["current"]:
            return c
    return reg["channels"][0]


def exists(number: int) -> bool:
    return any(c["number"] == number for c in list_channels())


def step(delta: int, from_number: Optional[int] = None) -> int:
    """The channel `delta` steps up (or down) from `from_number`, WRAPPING at
    both ends and skipping gaps — 1, 2, 7 steps 7 -> 1, not 7 -> 8.

    Gaps are deliberate: an operator numbering channels 1, 3, 5 has three
    channels, not five, and the two missing numbers are not blank stations to
    sit on. A guest on another's number (channel_share.py) has no place of its own."""
    nums = [c["number"] for c in channel_share.dials()]
    if not nums:
        return 1
    here = channel_share.host(current_number() if from_number is None else from_number)
    try:
        i = nums.index(here)
    except ValueError:
        # Current channel isn't in the list any more — start from the bottom.
        return nums[0]
    return nums[(i + int(delta)) % len(nums)]


def set_current(number: int) -> Optional[Dict[str, Any]]:
    """Record the channel now on air. Returns it, or None if there's no such
    channel (the caller should not switch to something that isn't there)."""
    with _lock:
        reg = load()
        if not any(c["number"] == number for c in reg["channels"]):
            return None
        reg["current"] = int(number)
        save(reg)
        return get(number)


# --------------------------------------------------------------------------- editing
# What a remote can key and a set can show. Three digits are a teletext page, or 888.
LOWEST, HIGHEST = 1, 99


def number_from(value: Any) -> int:
    """A channel number out of what was typed: digits alone, 1 to 99. ValueError says
    what is wrong. They need not run on: 1, 2, 3, 7, 9 is five channels."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = "" if isinstance(value, bool) else str(value if value is not None else "").strip()
    if not (text.isascii() and text.isdigit()):
        raise ValueError(f"A channel number is a whole number from {LOWEST} to {HIGHEST}, in figures")
    if not LOWEST <= int(text) <= HIGHEST:
        raise ValueError(f"A channel number is from {LOWEST} to {HIGHEST}")
    return int(text)


def _next_free_number(reg: Dict[str, Any]) -> int:
    used = {c["number"] for c in reg["channels"]}
    n = 1
    while n in used:
        n += 1
    return n


# The furniture a channel is expected to have its OWN of. These are drawn by
# hard-coded source NAME in dozens of places (`get_random_from_source("idents")`),
# so the only way to give a channel its own is a directory INSIDE the shared
# source — see allows_path. A new channel gets one of each, created and ticked,
# because the mechanism is useless while there is nowhere to put the files.
_FURNITURE_SOURCES = ("idents", "bumpers", "adverts")
_MEDIA_SOURCES_PATH = CONFIG_DIR / "media_sources.json"


def _load_media_sources() -> Optional[Dict[str, Any]]:
    try:
        d = json.loads(_MEDIA_SOURCES_PATH.read_text())
        return d if isinstance(d, dict) and isinstance(d.get("sources"), list) else None
    except Exception:  # noqa: BLE001
        return None


def _short_for(name: str) -> str:
    """A station short-code from a channel name — initials for a multi-word
    name ("Example Television" -> "ET"), otherwise the first few letters."""
    words = [w for w in re.split(r"[^A-Za-z0-9]+", str(name or "")) if w]
    if len(words) > 1:
        return "".join(w[0] for w in words)[:4].upper()
    return (words[0][:4].upper() if words else "TV")


def _seed_fresh_config(chan: Dict[str, Any], clone_from: Optional[int] = None) -> None:
    """Give a new channel the config a FRESH INSTALL would have, not a copy of
    whatever the original station has been customised into — or, with
    `clone_from`, a copy of THAT channel's setup, because it was asked for.

    The shared-config fallback exists so the station that already existed needs
    no migration — it is channel 1, it has no directory, every lookup lands on
    the files it has always used. Applied to a NEW channel it does something
    quite different and unwanted: the new station silently inherits the old
    one's branding, Producer cards, junction sequences and teletext. Reported
    2026-08-10, as Channel 2 showing the Channel A test card — "a new channel creation
    should treat the system as if its a fresh install for that channel".

    So every splittable file is written up front from its `.example.json`, which
    IS the fresh-install default. Once the file exists there is nothing to fall
    back to, and the channel diverges from the moment it is created rather than
    from the first time something happens to write.

    `clone_from` is the deliberate opposite, and the distinction is consent: a
    fresh install is what you get when you did not ask, a clone is what you get
    when you did. It reads each file through config_path, so cloning a channel
    that inherits a file copies what that channel ACTUALLY USES rather than
    leaving a hole. It exists because a fresh install is a lot of work to
    undo — Channel B was created with no Producer cards and no junction
    sequences at all, so its junctions fall back to the built-in look, and
    rebuilding a card set by hand to match an existing station is the kind of
    job nobody should be asked to do twice.

    Two things are NOT cloned, both on purpose:

      * the SCHEDULE, seeded empty either way, so a new channel is visibly its
        own thing awaiting listings rather than a second copy of one that is
        already on air;
      * the channel's IDENTITY — its name, its short form and its LOGOS. A
        clone should wear its own badge, not the badge of the station it was
        copied from, which is the whole of the 2026-08-13 caption-card fault
        in another form. The cards that reference a logo simply draw nothing
        until this channel is given one.
    """
    import shutil
    d = _CHANNEL_CONFIG_DIR / chan["id"]
    d.mkdir(parents=True, exist_ok=True)
    inherited: List[str] = []
    for filename, _label in SPLITTABLE:
        target = d / filename
        if target.exists() or filename == "schedule.json":
            continue
        if clone_from is None:
            source = CONFIG_DIR / filename.replace(".json", ".example.json")
        else:
            # What that channel actually uses, fallback included.
            source = Path(config_path(filename, clone_from))
        if not source.exists():
            # No default to give it. Leaving the file absent means this one
            # file still falls back to the shared copy — recorded in the log
            # rather than guessed at, because inventing a schema here would
            # break the loader far more thoroughly than inheriting will.
            inherited.append(filename)
            continue
        try:
            shutil.copyfile(source, target)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not seed %s for channel %s: %s", filename, chan["number"], e)
            inherited.append(filename)
    # The example is branded for the sample station, and a clone's source is
    # branded for itself; this channel is neither.
    gfx = d / "graphics_config.json"
    if gfx.exists():
        try:
            cfg = json.loads(gfx.read_text())
            cfg["channel_name"] = chan["name"]
            cfg["channel_short"] = _short_for(chan["name"])
            if clone_from is not None:
                # See the docstring: a clone takes the LOOK, never the mark.
                cfg.pop("branding", None)
                cfg["dog_image"] = ""
                cfg["station_logo"] = ""
            gfx.write_text(json.dumps(cfg, indent=2) + "\n")
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not name channel %s in its graphics config: %s",
                           chan["number"], e)
    # Pages written by hand are only copied with a channel. A new one has a folder
    # of its own with nothing in it, or it would show the first channel's.
    try:
        dst = d / "teletext_pages"
        if not dst.exists():
            dst.mkdir(parents=True)
            if clone_from is not None:
                import teletext
                with scoped(clone_from):
                    src = teletext.pages_dir()
                for p in src.glob("*.json"):
                    if p.stem.isdigit():
                        shutil.copyfile(p, dst / p.name)
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not make a place for channel %s's teletext pages: %s", chan["number"], e)
    logger.info("Channel %s seeded %s (%d file(s) written%s)",
                chan["number"],
                f"as a copy of channel {clone_from}" if clone_from is not None
                else "as a fresh install",
                len(SPLITTABLE) - 1 - len(inherited),
                f"; still inheriting {', '.join(inherited)}" if inherited else "")


def _seed_furniture_folders(reg: Dict[str, Any], chan: Dict[str, Any]) -> None:
    """Create this channel's own idents/bumpers/adverts directories and tick
    them, WITHOUT changing what any existing channel airs.

    Two traps, both found by measuring rather than reading, and either one alone
    makes the obvious implementation wrong:

    1. `idents` ships NON-RECURSIVE. A per-channel directory inside it would
       never be scanned, so the folder would be ticked and permanently empty.
       Creating one therefore has to turn recursion on for that source.

    2. Recursion then makes the new channel's furniture visible to EVERY
       channel — and an unrestricted channel never even reaches the folder
       check, because allows_path returns True for it first. Channel A would have
       started airing Channel B's idents. So any other channel with no
       selection of its own for that source is pinned to the source ROOT,
       which is exactly the set it plays today: the loose files, and nothing
       from anybody's subdirectory.

    Best-effort: the roots live on the NAS and may be unreachable, and a channel
    that exists without its furniture directories is a small annoyance next to
    one that could not be created at all."""
    cfg = _load_media_sources()
    if not cfg:
        return
    by_name = {s.get("name"): s for s in cfg["sources"] if s.get("name")}
    allowed = chan.get("sources")
    folders = chan.setdefault("folders", {})
    cfg_changed = False
    for name in _FURNITURE_SOURCES:
        src = by_name.get(name)
        if not src or not src.get("enabled", True) or not src.get("path"):
            continue
        # An explicit narrowing is the operator's answer, not ours: if they
        # excluded this source, or already picked folders in it, leave it.
        if allowed is not None and name not in allowed and name not in folders:
            continue
        if folders.get(name):
            continue
        try:
            (Path(src["path"]) / chan["id"]).mkdir(parents=True, exist_ok=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not create the %s folder for channel %s: %s",
                           name, chan["number"], e)
            continue
        folders[name] = [chan["id"]]
        if not src.get("recursive"):
            src["recursive"] = True
            cfg_changed = True
            logger.info("Source %r switched to recursive, so per-channel folders "
                        "inside it are actually scanned", name)
        for other in reg["channels"]:
            if other is chan or (other.get("folders") or {}).get(name):
                continue
            # A folder choice also LETS a channel use a source it doesn't have
            # (_allows_path_for), so one without this source is left alone: the
            # pin would hand it another station's idents.
            if other.get("sources") is not None and name not in other["sources"]:
                continue
            other.setdefault("folders", {})[name] = [""]
            logger.info("Channel %s pinned to the root of %r so it keeps only the "
                        "%s it already plays", other["number"], name, name)
    if cfg_changed:
        try:
            _MEDIA_SOURCES_PATH.write_text(json.dumps(cfg, indent=2) + "\n")
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not save media sources after enabling recursion: %s", e)


def add(name: str, number: Optional[int] = None,
        sources: Optional[List[str]] = _ALL_SOURCES,
        folders: Optional[Dict[str, List[str]]] = None,
        clone_from: Optional[int] = None, bring_back: bool = False) -> Dict[str, Any]:
    """Create a channel. Returns {"channel": ...} or {"error": ...}.

    If one of the same name was removed, `bring_back` puts it on again as it was,
    with its schedule, settings and folders. Without that the new one starts clean,
    and what the old one left is set aside under another name, never deleted.

    Its config directory is created with an EMPTY schedule, so a new channel is
    visibly its own thing from the moment it exists. Without that it would fall
    through to the shared schedule and air an identical copy of channel 1,
    which looks like the feature is broken rather than like a channel awaiting
    a schedule.

    `clone_from` copies an existing channel's SETUP instead of the shipped
    defaults — its cards, sequences, rules, dayparts, teletext and so on, but
    never its schedule and never its name or logos. See _seed_fresh_config.
    Without it a new channel starts with nothing at all: Channel B was created
    that way and has no Producer cards and no junction sequences, so its
    junctions fall back to the built-in look, and rebuilding a card set by hand
    to match a station that already has one is a job nobody should be asked to
    do twice."""
    with _lock:
        reg = load()
        name = str(name or "").strip()
        if not name:
            return {"error": "A channel needs a name"}
        if number is None:
            number = _next_free_number(reg)
        try:
            number = number_from(number)
        except ValueError as e:
            return {"error": str(e)}
        if any(c["number"] == number for c in reg["channels"]):
            return {"error": f"Channel {number} already exists"}
        if clone_from is not None:
            try:
                clone_from = int(clone_from)
            except (TypeError, ValueError):
                return {"error": "The channel to copy from must be a channel number"}
            if not any(c["number"] == clone_from for c in reg["channels"]):
                return {"error": f"There is no channel {clone_from} to copy from"}
        base = slug(name)
        ids = {c["id"] for c in reg["channels"]}
        cid, n = base, 2
        while cid in ids:
            cid, n = f"{base}-{n}", n + 1
        home = _CHANNEL_CONFIG_DIR / cid
        if home.is_dir():
            if bring_back:
                try:
                    was = json.loads((home / _WAS).read_text())
                except (OSError, ValueError):
                    was = {}
                sources, folders = was.get("sources", sources), was.get("folders", folders)
            else:
                home.rename(home.with_name(f"{cid}.removed-{time.strftime('%Y%m%d-%H%M%S')}"))
        chan = {"number": number, "id": cid, "name": name,
                "sources": list(sources) if isinstance(sources, list) else _ALL_SOURCES,
                "folders": dict(folders) if isinstance(folders, dict) else {}}
        reg["channels"].append(chan)
        # Before the save, so the selections this makes — on the new channel AND
        # the root pins protecting the existing ones — reach disk in the same
        # write. Otherwise there is a window where recursion is on and nobody is
        # pinned, and what that window costs is the wrong idents going to air.
        try:
            _seed_furniture_folders(reg, chan)
        except Exception:  # noqa: BLE001 — the channel is worth having regardless
            logger.exception("Could not seed furniture folders for channel %s", number)
        try:
            _seed_fresh_config(chan, clone_from=clone_from)
        except Exception:  # noqa: BLE001 — an inheriting channel beats no channel
            logger.exception("Could not seed fresh config for channel %s", number)
        if not save(reg):
            return {"error": "Could not save the channel registry"}
        try:
            d = _CHANNEL_CONFIG_DIR / cid
            d.mkdir(parents=True, exist_ok=True)
            sched = d / "schedule.json"
            if not sched.exists():
                sched.write_text(json.dumps(
                    {day: [] for day in ("monday", "tuesday", "wednesday", "thursday",
                                         "friday", "saturday", "sunday")}, indent=2))
        except Exception as e:  # noqa: BLE001 — the channel exists either way
            logger.warning("Could not seed config for channel %s: %s", number, e)
        logger.info("Channel %s '%s' added (id=%s, sources=%s)", number, name, cid,
                    "all" if chan["sources"] is None else ",".join(chan["sources"]) or "none")
        return {"channel": chan}


def update(number: int, fields: Dict[str, Any]) -> Dict[str, Any]:
    """Rename a channel, renumber it, or change which sources it may use.

    The `id` (and so its config directory) deliberately does NOT follow a
    rename — moving a directory out from under a running station to keep a name
    tidy is not a trade worth making."""
    with _lock:
        reg = load()
        target = next((c for c in reg["channels"] if c["number"] == number), None)
        if target is None:
            return {"error": f"No channel {number}"}
        if "number" in fields and fields["number"] is not None:
            try:
                # One from before there was a limit keeps its number until it is changed.
                new_no = number if str(fields["number"]).strip() == str(number) else number_from(fields["number"])
            except ValueError as e:
                return {"error": str(e)}
            if new_no != number and any(c["number"] == new_no for c in reg["channels"]):
                return {"error": f"Channel {new_no} already exists"}
            if reg["current"] == number:
                reg["current"] = new_no
            target["number"] = new_no
        if "name" in fields and str(fields["name"] or "").strip():
            target["name"] = str(fields["name"]).strip()
        if "sources" in fields:
            s = fields["sources"]
            target["sources"] = list(s) if isinstance(s, list) else _ALL_SOURCES
        if "folders" in fields:
            f = fields["folders"]
            target["folders"] = dict(f) if isinstance(f, dict) else {}
        if not save(reg):
            return {"error": "Could not save the channel registry"}
        return {"channel": target}


def name_follows(number: int, was: str) -> bool:
    """After a rename: the name that goes on screen changes too, if it was the old one."""
    chan, path = get(number), own_config_path("graphics_config.json", number)
    try:
        cfg = json.loads(path.read_text())
        if not chan or str(cfg.get("channel_name") or "").strip().casefold() != was.strip().casefold():
            return False
        short = str(cfg.get("channel_short") or "").strip()
        if short in ("", _short_for(was), was.strip()):
            cfg["channel_short"] = chan["name"] if short == was.strip() else _short_for(chan["name"])
        cfg["channel_name"] = chan["name"]
        tmp = path.with_name(path.name + ".part")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        tmp.replace(path)
        return True
    except (OSError, ValueError):
        return False


def own_config_path(filename: str, number: Optional[int] = None) -> Path:
    """This channel's OWN copy of `filename` — no falling back to the shared
    file, except for the default channel, whose own copy IS the shared file.

    Deliberately not config_path. The read-falls-back rule is right for SETTINGS
    a channel has not got round to overriding: an unconfigured channel behaving
    like the original station is the whole point of it. It is wrong for a
    channel's own RUNNING STATE — where a series has got to, which cadences it
    has been given — because there "not set yet" means empty, not "inherit the
    other station's". Falling back there is what made a second channel look like
    it was already scheduling the first one's series. Reported 2026-08-13.

    The file need not exist: a channel that has never written one reads nothing
    and starts clean, which is the point."""
    if is_default(number):
        return CONFIG_DIR / filename
    c = get(number)
    if not c:
        return CONFIG_DIR / filename
    return _CHANNEL_CONFIG_DIR / c["id"] / filename


def set_lineup_folder(number: int, source: str, folder: str,
                      add: bool = True) -> Dict[str, Any]:
    """Put ONE folder of ONE source into a channel's line-up, or take it out.

    Additive, unlike `update`, which replaces `folders` wholesale: this is what
    the Library's one-click "add this to the channel" needs, and sending the
    whole picture back for a single tick is how two browser tabs quietly undo
    each other's edits.

    The rule that makes this sharper than it looks (see folders_for): a source
    with NO folders listed is used WHOLE, so adding the first folder to a source
    NARROWS it — every other folder in it stops being scheduled on this channel.
    That is the existing model, not something introduced here, but it is a
    surprising thing to do with one click, so `first` comes back in the result
    and the UI asks before the first one.

    Removing the last folder drops the key entirely, putting the source back to
    whole (if the channel names it in `sources`) or out of the line-up
    altogether (if the folder was the only reason it was in — see sources_for).
    """
    with _lock:
        reg = load()
        target = next((c for c in reg["channels"] if c["number"] == number), None)
        if target is None:
            return {"error": f"No channel {number}"}
        source = str(source or "").strip()
        if not source:
            return {"error": "No source given"}
        rel = _norm_rel(folder)
        folders = dict(target.get("folders") or {})
        picked = [_norm_rel(p) for p in (folders.get(source) or [])]
        was_whole = source not in folders
        if add:
            if rel not in picked:
                picked.append(rel)
            folders[source] = sorted(set(picked))
        else:
            picked = [p for p in picked if p != rel]
            if picked:
                folders[source] = sorted(set(picked))
            else:
                folders.pop(source, None)
        target["folders"] = folders
        if not save(reg):
            return {"error": "Could not save the channel registry"}
        logger.info("Channel %s line-up: %s %r in %r (now %s)", number,
                    "added" if add else "removed", rel or "(root)", source,
                    folders.get(source, "the whole source"))
        return {"channel": target, "folders": folders,
                "first": bool(add and was_whole),
                "whole": source not in folders}


def set_lineup_source(number: int, source: str, add: bool = True,
                      known_sources: Optional[List[str]] = None) -> Dict[str, Any]:
    """Put a WHOLE source into a channel's line-up, or take it out. Additive,
    like set_lineup_folder, and the other half of the line-up grid.

    Two things need care, both of them consequences of how the model stores
    "everything":

    `sources: None` means every source — a sentinel, not a list — so un-ticking
    one cannot just remove a name; there is nothing to remove it from. The full
    list is materialised first, minus the one being dropped, which is why
    `known_sources` is asked for: this module deliberately knows nothing about
    media_sources.json, and the caller that does hands the names in. Without
    them an un-tick on an unrestricted channel is refused rather than guessed
    at, because guessing would silently narrow the channel to whatever subset
    could be reconstructed.

    Removing a source also drops any FOLDER restriction under it, because a
    listed folder implies its source (see sources_for): leaving the folders
    behind would put the source straight back in by the side door, which reads
    as the tick not working."""
    with _lock:
        reg = load()
        target = next((c for c in reg["channels"] if c["number"] == number), None)
        if target is None:
            return {"error": f"No channel {number}"}
        source = str(source or "").strip()
        if not source:
            return {"error": "No source given"}
        named = target.get("sources")
        folders = dict(target.get("folders") or {})
        # Order is preserved rather than sorted on the way through: it carries
        # no meaning to the code, but rewriting a hand-ordered list on every
        # tick makes a no-op round trip look like a change in the file.
        if add:
            if named is not None and source not in named:
                target["sources"] = list(named) + [source]
        else:
            if named is None:
                if not known_sources:
                    return {"error": "This channel uses every source; the list of "
                                     "sources is needed before one can be removed"}
                named = list(known_sources)
            target["sources"] = [n for n in named if n != source]
            folders.pop(source, None)
            target["folders"] = folders
        if not save(reg):
            return {"error": "Could not save the channel registry"}
        logger.info("Channel %s line-up: source %r %s", number, source,
                    "added" if add else "removed")
        return {"channel": target}


def is_default(number: Optional[int] = None) -> bool:
    """True for the channel that runs on the SHARED config — the station as it
    was before channels existed. It is the one with no directory of its own, so
    its schedule, branding and rules are the plain `config/*.json` files."""
    return config_dir(number) is None


_WAS = "was.json"                # which parts of the library it drew on, for bringing it back


def left_behind() -> List[Dict[str, Any]]:
    """The removed channels that can be brought back: [{id, name, programmes}]."""
    import default_station
    used, out = {c["id"] for c in list_channels()}, []
    for f in sorted(_CHANNEL_CONFIG_DIR.glob(f"*/{_WAS}")):
        if f.parent.name in used or ".removed-" in f.parent.name:
            continue
        try:
            name = json.loads(f.read_text()).get("name") or f.parent.name
            week = json.loads((f.parent / "schedule.json").read_text())
        except (OSError, ValueError, AttributeError):
            continue
        out.append({"id": f.parent.name, "name": name,
                    "programmes": sum(bool(s.get("media")) and not default_station.is_stand_in({"path": s["media"]})
                                      for d in week.values() if isinstance(d, list) for s in d)})
    return out


def remove(number: int) -> Dict[str, Any]:
    """Delete a channel from the registry. Its config directory is LEFT ON
    DISK: a mis-click should not destroy a schedule someone built, and an
    orphan directory costs nothing. add(bring_back=True) puts it on again."""
    with _lock:
        reg = load()
        if len(reg["channels"]) <= 1:
            return {"error": "There has to be at least one channel"}
        target = next((c for c in reg["channels"] if c["number"] == number), None)
        if target is None:
            return {"error": f"No channel {number}"}
        # The channel on the SHARED config is the original station, and unlike
        # every other channel it cannot be put back: `add` always creates a
        # fresh directory with an empty schedule, so re-adding it would hand
        # back a blank station while the real config/schedule.json sat orphaned
        # and unreachable. Rename and renumber it freely — just never orphan it
        # from here. Undoing channels altogether is deleting channels.json,
        # which is a deliberate act at the filesystem, not a click.
        if is_default(number):
            return {"error": f"Channel {number} is the original station — it runs on the "
                             f"shared config, so removing it would strand that schedule with "
                             f"no way back. Rename or renumber it instead, or delete "
                             f"config/channels.json to undo channels entirely."}
        reg["channels"] = [c for c in reg["channels"] if c["number"] != number]
        if reg["current"] == number:
            reg["current"] = reg["channels"][0]["number"]
        if not save(reg):
            return {"error": "Could not save the channel registry"}
        try:
            (_CHANNEL_CONFIG_DIR / target["id"] / _WAS).write_text(json.dumps(
                {k: target.get(k) for k in ("name", "sources", "folders")}, indent=2))
        except OSError:
            logger.warning("Channel %s: could not note what it drew on", number)
        logger.info("Channel %s '%s' removed (its config directory is kept)", number, target["name"])
        return {"removed": target, "current": reg["current"]}


# --------------------------------------------------------------------------- config paths
def config_dir(number: Optional[int] = None) -> Optional[Path]:
    """Where this channel's own config files live, or None if it has none."""
    c = get(number)
    if not c:
        return None
    d = _CHANNEL_CONFIG_DIR / c["id"]
    return d if d.is_dir() else None


def config_path(filename: str, number: Optional[int] = None) -> Path:
    """This channel's copy of `filename` if it has one, else the shared file.

    The fallback is what makes the existing station work untouched: it is
    channel 1, it has no directory of its own, and every lookup lands on the
    same `config/x.json` it has always used."""
    d = config_dir(number)
    if d is not None:
        p = d / filename
        if p.exists() or filename in NOT_SHARED:
            return p
    return CONFIG_DIR / filename


# --------------------------------------------------------------------------- source subsets
def config_write_path(filename: str, number: Optional[int] = None) -> Path:
    """Where a change to `filename` must be SAVED for this channel.

    Deliberately NOT the same as config_path. Reads fall back to the shared
    file so a channel that has not overridden something behaves exactly like
    the original station — but a WRITE must never follow that fallback, or the
    first time anyone edited channel 2's advert rules they would silently
    overwrite channel 1's. Read falls back; write forks.

    A non-default channel therefore gets its own copy, created on demand, and
    that is also how a channel comes to override a file in the first place:
    change the setting and it is yours from then on."""
    if is_default(number):
        return CONFIG_DIR / filename
    c = get(number)
    if not c:
        return CONFIG_DIR / filename
    d = _CHANNEL_CONFIG_DIR / c["id"]
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception as e:  # noqa: BLE001 — fall back rather than lose the edit
        logger.warning("Could not create config dir for channel %s (%s) — "
                       "saving to the shared file", c["number"], e)
        return CONFIG_DIR / filename
    return d / filename


# The config a channel may have its own copy of. Everything else is a property
# of the BOX (mounts, HDMI, CEC, enrichment, the library itself) and stays one
# copy however many stations run on it.
#
# Of these, what is true of ONE channel only. A channel without the file has none,
# where falling back would turn every channel grey because the first one is.
NOT_SHARED = frozenset({"picture_look.json", "channel_theme.json", "wish_list.json", "news_config.json", "gap_fill.json",
                        "trailer_looks.json", "scrambler.json"})
SPLITTABLE = [
    ("schedule.json", "Schedule"),
    ("graphics_config.json", "Branding & graphics"),
    ("producer_templates.json", "Producer cards"),
    ("saved_sequences.json", "Junction sequences"),
    ("advert_rules.json", "Advert rules"),
    ("dayparts.json", "Dayparts"),
    ("rules.json", "Scheduling rules"),
    ("recurring_slots.json", "Recurring slots"),
    ("teletext_config.json", "Teletext"),
    ("voiceover_config.json", "Voice-over"),
    ("seasons.json", "Seasons"),
    ("auto_generate_config.json", "Auto-generate"),
    ("picture_look.json", "Picture look"),
    ("scrambler.json", "Scrambled channel"),
    ("channel_theme.json", "Theme"),
    ("wish_list.json", "Wish list"),
    ("gap_fill.json", "What it fills with"),
    ("trailer_looks.json", "Animated trailers"),
]


def owns(filename: str, number: Optional[int] = None) -> bool:
    """Whether this channel has its OWN copy of `filename` rather than
    inheriting the shared one. The default channel owns everything by
    definition — the shared files ARE its files."""
    if is_default(number) or filename in NOT_SHARED:
        return True
    d = config_dir(number)
    return bool(d and (d / filename).exists())


def config_status(number: Optional[int] = None) -> List[Dict[str, Any]]:
    """Per splittable file: does this channel have its own, or inherit?

    The point of showing it is that inheritance is INVISIBLE otherwise. A
    channel reads the shared file until something writes, so an operator
    editing "the Producer cards" cannot tell whether they are about to fork a
    copy or are already looking at one."""
    return [{"file": f, "label": label,
             "own": owns(f, number), "default": is_default(number)}
            for f, label in SPLITTABLE]


def fork(filename: str, number: Optional[int] = None) -> Dict[str, Any]:
    """Give this channel its own copy of `filename`, seeded from whatever it
    currently inherits — so forking changes nothing until you then edit it.

    Doing this explicitly matters for the files an operator wants to DIVERGE
    without first making an edit they don't want (a channel that should start
    from the same Producer cards and grow apart)."""
    if is_default(number):
        return {"error": "The original station already owns every config file"}
    if filename not in {f for f, _ in SPLITTABLE}:
        return {"error": f"{filename} is not a per-channel file"}
    if owns(filename, number):
        return {"status": "already", "file": filename}
    src = config_path(filename, number)          # what it inherits today
    dst = config_write_path(filename, number)
    try:
        dst.write_text(src.read_text() if src.exists() else "{}")
    except Exception as e:  # noqa: BLE001
        return {"error": f"Could not copy {filename}: {e}"}
    logger.info("Channel %s forked its own %s", number or current_number(), filename)
    return {"status": "forked", "file": filename}


def revert(filename: str, number: Optional[int] = None) -> Dict[str, Any]:
    """Drop this channel's own copy and go back to inheriting the shared one.

    The copy is RENAMED, not deleted — same `.prechange-<stamp>` convention the
    rest of the station uses before rewriting a config, because "revert" being
    unrecoverable is how someone loses an evening's work to a mis-click."""
    if is_default(number):
        return {"error": "The original station cannot revert — it owns the shared files"}
    if not owns(filename, number):
        return {"status": "already", "file": filename}
    p = config_write_path(filename, number)
    try:
        from datetime import datetime as _dt
        stamp = _dt.now().strftime("%Y%m%d-%H%M%S")
        p.rename(p.with_suffix(p.suffix + f".prerevert-{stamp}"))
    except Exception as e:  # noqa: BLE001
        return {"error": f"Could not set {filename} aside: {e}"}
    logger.info("Channel %s reverted %s to the shared config (its copy kept as .prerevert)",
                number or current_number(), filename)
    return {"status": "reverted", "file": filename}


def sources_for(number: Optional[int] = None) -> Optional[List[str]]:
    """Source names this channel may SCHEDULE from, or None for all of them.

    A source named only in `folders` counts as selected: ticking
    `idents/Channel B` plainly means "use idents", and making the operator tick
    the source as well would be two clicks for one intent — with a ticked
    folder inside an unticked source silently doing nothing, which is the worst
    of both.

    Only ever about programming. Enrichment, subtitles, thumbnails and
    downloads keep working across the whole library whatever is on air — they
    are library maintenance, and a channel restriction that stopped a file
    being improved because nothing currently airs it would be a bug, not a
    feature."""
    c = get(number)
    if not c:
        return None
    named = c.get("sources")
    implied = list((c.get("folders") or {}).keys())
    if named is None:
        return None                    # every source; folders still narrow within them
    return sorted(set(named) | set(implied))


_SPLIT_CACHE: Dict[str, Any] = {"at": 0.0, "names": frozenset()}


def split_folders() -> frozenset:
    """Lower-cased names of the top-level folders a source is SPLIT into
    between channels -- e.g. one folder per channel plus a shared one. They
    hold many shows, so they are never a show themselves. A source counts as
    split when every channel takes only part of it (no channel has it whole,
    and a channel without a mapping for it has it whole). Same rule as the
    downloader's destination list in static/script.js. Cached for a minute:
    the schedule builder asks once per item."""
    import time as _t
    if _t.time() - _SPLIT_CACHE["at"] < 60:
        return _SPLIT_CACHE["names"]
    names = set()
    try:
        chans = list_channels()
        sources = {src for c in chans for src in ((c.get("folders") or {}).keys())}
        for src in sources:
            lists = [(c.get("folders") or {}).get(src) for c in chans]
            if any(not f or "" in f for f in lists):
                continue                      # someone takes it whole
            for f in lists:
                names.update(x.split("/")[0].strip().lower() for x in f if x.split("/")[0].strip())
    except Exception:  # noqa: BLE001 -- a hint for grouping, never worth failing over
        pass
    try:
        import wish_list
        names |= wish_list.shelves()    # a channel's own folder, and Sci-fi, History... in it
    except Exception:  # noqa: BLE001 -- the same
        pass
    _SPLIT_CACHE.update(at=_t.time(), names=frozenset(names))
    return _SPLIT_CACHE["names"]


def folders_for(number: Optional[int] = None) -> Dict[str, List[str]]:
    """{source: [relative dir, ...]} this channel is restricted to. A source
    absent from the mapping is used WHOLE."""
    c = get(number)
    return dict((c or {}).get("folders") or {})


# realpath() of a file on the NAS is several network round trips (an lstat per
# path component), and every channel check made eleven of them per item -- the
# file and every source root. filter_items runs over a whole source (1,600
# PiNAS items) for each recurring series slot, so a weekly rebuild spent most of
# its 13 minutes here (2026-11-16). Symlinks on the media mounts don't move
# under a running station, so a few minutes' memory is safe.
_RP_CACHE: Dict[str, tuple] = {}
_RP_TTL = 300.0


def _realpath(path: str) -> str:
    import time as _time
    now = _time.monotonic()
    hit = _RP_CACHE.get(path)
    if hit is not None and now - hit[0] < _RP_TTL:
        return hit[1]
    r = os.path.realpath(path)
    if len(_RP_CACHE) > 50000:
        _RP_CACHE.clear()
    _RP_CACHE[path] = (now, r)
    return r


def _owning_source(abs_path: str, sources: Optional[Dict[str, Any]]):
    """(source name, root) that `abs_path` sits under — the most specific one,
    since sources can nest (a "Kids" source inside a "Programmes" one)."""
    best = None
    try:
        p = _realpath(str(abs_path))
    except Exception:  # noqa: BLE001
        return None, None
    for name, cfg in (sources or {}).items():
        root = (cfg or {}).get("path")
        if not root:
            continue
        try:
            r = _realpath(str(root))
        except Exception:  # noqa: BLE001
            continue
        if p == r or p.startswith(r + os.sep):
            if best is None or len(r) > len(best[1]):
                best = (name, r)
    return best if best else (None, None)


def allows_path(abs_path: str, sources: Optional[Dict[str, Any]],
                number: Optional[int] = None) -> bool:
    """Whether this channel may PROGRAMME the file at `abs_path`.

    The item-level half of the channel restriction, and the one that makes
    per-channel idents/bumpers/adverts possible at all: those are drawn by
    hard-coded source NAME in ~56 places (`get_random_from_source("idents")`),
    so narrowing by source could never reach them. Narrowing by FOLDER does —
    one `idents` source with a directory per channel, and every one of those
    call sites keeps working untouched.

    Programming only. The Library browser, enrichment, scanning and thumbnails
    must never come through here."""
    return _allows_path_for(get(number), abs_path, sources)


def _allows_path_for(c: Optional[Dict[str, Any]], abs_path: str,
                     sources: Optional[Dict[str, Any]]) -> bool:
    """allows_path with the channel already looked up (see filter_items)."""
    if not c:
        return True
    allowed = c.get("sources")
    folders = c.get("folders") or {}
    if allowed is None and not folders:
        return True                                  # unrestricted channel
    name, root = _owning_source(abs_path, sources)
    if name is None:
        # Outside every configured source — a generated card, a cache clip, an
        # absolute path from a saved sequence. Not media this restriction is
        # about, so it is left alone.
        return True
    if allowed is not None and name not in allowed and name not in folders:
        return False
    subs = folders.get(name)
    if not subs:
        return True                                  # whole source
    try:
        rel = _norm_rel(os.path.relpath(_realpath(str(abs_path)), root))
    except Exception:  # noqa: BLE001
        return False
    # The file's own directory, matched against each allowed folder and
    # anything beneath it.
    rel_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
    return any(rel_dir == s or rel_dir.startswith(s + "/") for s in subs)


def filter_items(items, sources: Optional[Dict[str, Any]],
                 number: Optional[int] = None):
    """Scanned items narrowed to what this channel may programme."""
    c = get(number)
    if not c or (c.get("sources") is None and not (c.get("folders") or {})):
        return list(items or [])
    # The channel is looked up ONCE: allows_path re-read channels.json per item.
    return [it for it in (items or [])
            if _allows_path_for(c, (it or {}).get("path") or "", sources)]


def allows_source(source_name: str, number: Optional[int] = None) -> bool:
    allowed = sources_for(number)
    return True if allowed is None else source_name in allowed


def filter_sources(sources: Optional[Dict[str, Any]],
                   number: Optional[int] = None) -> Dict[str, Any]:
    """A scanner-style {name: source} dict narrowed to this channel.

    The single choke point for programming decisions — the equivalent of
    _live_day_slots for the schedule. Callers that are doing LIBRARY work
    (browsing, editing, scanning, enriching) must not come through here."""
    allowed = sources_for(number)
    if allowed is None:
        return dict(sources or {})
    return {n: s for n, s in (sources or {}).items() if n in allowed}
