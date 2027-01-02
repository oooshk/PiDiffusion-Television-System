"""Named, reusable Control Desk sequences — save a built sequence once, then
run it on demand or nest it inside another sequence as a single step,
instead of rebuilding the same run of steps by hand every time. Same
"small JSON registry" shape as producer.py, minus the
render step: a sequence is just its list of steps, (re)built fresh each
time it's run rather than pre-rendered."""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_REGISTRY_PATH = Path("config/saved_sequences.json")

def _registry_path() -> Path:
    """The saved junction sequences for this channel.

    Resolved per CHANNEL, falling back to the shared file — see
    channels.config_path. A station with one channel, or a channel that has not
    overridden this, lands on exactly the file it always used.

    Resolved per CALL rather than cached at import: a channel change moves the
    file, and a module-level constant captured at startup would keep the
    station on the config of whichever channel happened to boot first."""
    try:
        import channels
        return Path(channels.config_path("saved_sequences.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _REGISTRY_PATH


def _registry_write_path() -> Path:
    """Where a SAVE goes. Reads fall back to the shared file
    (_registry_path); a write must not, or editing one channel would overwrite
    another's. See channels.config_write_path."""
    try:
        import channels
        return Path(channels.config_write_path("saved_sequences.json"))
    except Exception:  # noqa: BLE001
        return _REGISTRY_PATH



# --- The step model: WHAT to play, and HOW to choose it ---------------------
# A step that puts a piece of station furniture on screen says three things,
# each in its own field, because they are three independent choices:
#
#   type   WHAT pool it comes from — "ident" (a clip from the idents source),
#          "promo" or "card" (a Producer template; see producer.templates_in_pool)
#   pick   HOW it is chosen — "one" (this exact item) or "random" (drawn from
#          the pool when the step AIRS, so a junction that runs three times an
#          evening gets three different idents)
#   voice  what is SPOKEN over it — "default" (the station's own line),
#          "off" (silent), or "custom" (the step's `voiceover` text)
#
# Before this, WHAT and HOW were tangled together in the step TYPE: the builder
# offered both "Library: Ident" (a file, silent) and "Ident / Promo / Card" (an
# ident or a template, spoken), so two palette entries read as "ident" and the
# silent one had been chosen for the closing step of 'Into next programme'. The
# station generated a continuity line for that junction every time and threw it
# away ("the ident never spoke"). Splitting the fields
# means the choice is now visible in the step instead of implied by which entry
# somebody happened to pick.
STEP_POOLS = ("ident", "promo", "card")
PICKS = ("one", "random")
VOICES = ("default", "off", "custom")

# The media source a random ident is drawn from when the step does not name
# one. Every other draw from the library goes through the same source name.
DEFAULT_IDENT_SOURCE = "idents"

# Step types renamed after sequences had already been saved with them. Applied
# on read, so an existing sequence keeps playing rather than silently building
# nothing for that step.
LEGACY_STEP_TYPES = {"iba": "startup_caption"}


def _asset_is_promo(asset_id: Optional[str]) -> bool:
    """Is this Producer template tagged as a promo? Decides which of the two
    template pools an already-saved `card` step migrates into. Never raises —
    an unreadable registry just means "a card", which is what it was."""
    if not asset_id:
        return False
    try:
        import producer
        # template_pools() is cached against the registry file's own mtime, so
        # this is a dict lookup rather than a fresh 15 KB parse. It used to be
        # the latter, once per legacy `card` step, on every read of the
        # sequence registry — which put four JSON parses on the junction path.
        return producer.template_pools().get(asset_id) == "promo"
    except Exception:  # noqa: BLE001
        logger.debug("Could not read the pool for template %r", asset_id, exc_info=True)
        return False


def normalise_step(step: Dict[str, Any]) -> Dict[str, Any]:
    """One step in the modern shape, whatever shape it was saved in.

    This is the ONLY place the old shapes are understood, and it is idempotent,
    so it can be applied on the way in from disk, on the way out to a save, and
    again on the playout thread without changing its answer. Sequences saved
    before the split keep playing EXACTLY as they did — every branch below
    preserves the behaviour the old step had, rather than taking the
    opportunity to improve it."""
    if not isinstance(step, dict):
        return {}
    s = dict(step)
    t = LEGACY_STEP_TYPES.get(s.get("type"), s.get("type"))
    s["type"] = t

    # What the step's ORIGINAL type implied about its voice, before `voice`
    # existed. Resolved at the end, because an explicit mute has to beat it.
    implied_voice = None

    if t == "ident_vo":
        # The original "ident with a voice-over" step: always a random ident,
        # always the station's default line.
        s["type"] = "ident"
        s.setdefault("pick", "random")
        implied_voice = "default"
    elif t == "card" and ("card" in s or "pick" not in s):
        # The unified "Ident / Promo / Card" step, now split three ways. Every
        # one of them spoke the default line unless it was muted or carried its
        # own, so that is what they all migrate to.
        #
        # The guard is what makes this idempotent, and it is load-bearing: a
        # MODERN card step has no `card` key either, so without it a second
        # pass read one as "the ident half" and threw its asset_id away. `pick`
        # is the tell — normalising always sets it, and nothing else does.
        implied_voice = "default"
        if s.pop("card", None) == "producer":
            s["type"] = "promo" if _asset_is_promo(s.get("asset_id")) else "card"
            s.setdefault("pick", "one")
        else:
            # card in (None, "ident") — the unified step's ident half. It named
            # a file in `ident_path`, or drew one at random when it did not.
            s["type"] = "ident"
            ident_path = s.pop("ident_path", None)
            if ident_path:
                s["path"] = ident_path
                s.setdefault("pick", "one")
            else:
                s.setdefault("pick", "random")
    elif t == "ident" and "pick" not in s:
        # The old "Library: Ident" step — a raw file played silently, sharing
        # its code path with programme/film/advert/bumper. `pick` is what tells
        # a modern ident step from one of these: an old one never has it.
        implied_voice = "off"
        if s.pop("random", None) and s.get("source"):
            s["pick"] = "random"
        else:
            s["pick"] = "one"

    # Tidy the pool steps: `pick` decides which of the WHAT fields means
    # anything, and leaving the other behind makes a step that reads as though
    # it were still set to something it no longer plays.
    if s.get("type") in STEP_POOLS:
        if s.get("pick") not in PICKS:
            s["pick"] = "one" if (s.get("path") or s.get("asset_id")) else "random"
        if s["type"] == "ident":
            s.pop("asset_id", None)
            if s["pick"] == "random":
                s.pop("path", None)
                s.setdefault("source", DEFAULT_IDENT_SOURCE)
            else:
                s.pop("source", None)
        else:
            s.pop("path", None)
            s.pop("source", None)
        s.pop("random", None)

    # The voice, as one field. `mute` and a bare `voiceover` are how this was
    # said before the toggle existed, and both still arrive from older
    # sequences and from ad-hoc Control Desk runs.
    voice = s.get("voice")
    if voice not in VOICES:
        if s.get("mute"):
            voice = "off"
        elif (s.get("voiceover") or "").strip():
            voice = "custom"
        else:
            voice = implied_voice or "off"
    s["voice"] = voice
    s.pop("mute", None)
    if voice != "custom":
        # A line left behind by a step now set to silent (or to the default)
        # would be spoken again by the universal wrapper the moment anything
        # read `voiceover` directly.
        s.pop("voiceover", None)
    return s


def normalise_steps(steps: Any) -> List[Dict[str, Any]]:
    """A whole step list in the modern shape. Empty steps are dropped."""
    if not isinstance(steps, list):
        return []
    return [n for n in (normalise_step(s) for s in steps) if n]


def _load() -> List[Dict[str, Any]]:
    """Every saved sequence for this channel, with its steps NORMALISED.

    Normalising here rather than at each call site is what makes the migration
    lazy and total: everything that reads a sequence — playout, the API, the
    Sequence Builder, the priming passes — sees the modern shape, and the file
    on disk is rewritten the next time anything saves. Nothing has to be
    migrated ahead of time, and a channel whose sequences were written months
    ago needs no repair."""
    try:
        items = json.loads(_registry_path().read_text())
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(items, list):
        return []
    for entry in items:
        if isinstance(entry, dict):
            entry["steps"] = [_own_pages(s) for s in normalise_steps(entry.get("steps"))]
    return items


def _own_pages(step: Dict[str, Any]) -> Dict[str, Any]:
    """Every ready-made closedown used to name page 399, the headlines going round. On a
    channel without headlines there is no such page, and its own pages went round instead,
    which is what the step now says."""
    if step.get("type") == "teletext" and str(step.get("page")) == "399":
        try:
            import teletext
            import teletext_config
            tour = teletext_config.news_carousel()
            if not (tour and tour[0] == 399) and not teletext.load_static_page(399):
                return {k: v for k, v in step.items() if k != "page"}
        except Exception:  # noqa: BLE001 - it airs the same either way
            logger.debug("Could not ask the teletext about page 399", exc_info=True)
    return step


def _save(items: List[Dict[str, Any]]) -> None:
    _registry_write_path().parent.mkdir(parents=True, exist_ok=True)
    _registry_write_path().write_text(json.dumps(items, indent=2))


def list_sequences() -> List[Dict[str, Any]]:
    return _load()


def get_sequence(seq_id: str) -> Optional[Dict[str, Any]]:
    return next((s for s in _load() if s.get("id") == seq_id), None)


def _clean_sched(use_at, active):
    """Normalise the scheduling fields: use_at is a subset of the real moments;
    active is {days:[...], from:"HH:MM", to:"HH:MM"} or empty (= always)."""
    ua = sorted({m for m in (use_at or []) if m in MOMENTS})
    act = {}
    if isinstance(active, dict):
        days = [d.lower() for d in (active.get("days") or []) if isinstance(d, str)]
        if days:
            act["days"] = days
        if active.get("from") and active.get("to"):
            act["from"], act["to"] = str(active["from"]), str(active["to"])
        tags = active.get("tags") or []
        if isinstance(tags, str):
            tags = tags.split(",")
        tags = sorted({t.strip().lower() for t in tags if isinstance(t, str) and t.strip()})
        if tags:
            act["tags"] = tags
    return ua, act


# ---------------------------------------------------------------------------
# "Before programmes tagged ..." (2026-12-03). The playout engine tells this
# module which programme is coming up next (set_next_programme); a sequence
# whose `active.tags` matches it — a Library tag, or the word in the title —
# is used for that junction wherever the programme is scheduled. A sequence
# with tags AND a time window uses EITHER, so the window is a fallback for a
# programme that has not been tagged, and the tag a fallback for one that
# has moved.
# ---------------------------------------------------------------------------
_NEXT: Dict[str, Any] = {"title": "", "tags": set(), "key": ""}


def set_next_programme(title: Optional[str], tags=None, start: Optional[Any] = None) -> None:
    _NEXT["title"] = (title or "").lower()
    _NEXT["tags"] = {str(t).lower() for t in (tags or [])}
    # Which junction this is — the seed for its and/or choices (resolve_choices),
    # so everything built for it ahead of time and the junction itself agree.
    _NEXT["key"] = f"{datetime.now():%Y-%m-%d}|{start}|{_NEXT['title']}" if title else ""


# ---------------------------------------------------------------------------
# AND / OR between neighbouring steps (2026-12-13). A step with `or_next` true
# is an alternative to the step after it: "a clock OR an ident". A run of them
# is one choice among them all. Unmarked neighbours both play, as always.
# ---------------------------------------------------------------------------
def resolve_choices(steps: List[Dict[str, Any]], seed: str = "") -> List[Dict[str, Any]]:
    """`steps` with each OR group cut down to the one step that plays.

    The pick is seeded (by the junction, see set_next_programme), not drawn
    afresh on each call: the clock reel, the primed cards and lines, and the
    junction itself each read the sequence separately, minutes apart, and must
    all see the same choice — and so must a restart. An empty seed draws at
    random."""
    if not any(isinstance(s, dict) and s.get("or_next") for s in steps or []):
        return list(steps or [])
    import random as _random
    out: List[Dict[str, Any]] = []
    group: List[Dict[str, Any]] = []
    n = 0
    for step in steps:
        group.append(step)
        if step.get("or_next"):
            continue
        if len(group) == 1:
            out.append(step)
        else:
            rng = _random.Random(f"{seed}|{n}") if seed else _random
            out.append(rng.choice(group))
            n += 1
        group = []
    if group:  # a trailing "or" with nothing after it
        rng = _random.Random(f"{seed}|{n}") if seed else _random
        out.append(rng.choice(group))
    return out


def _tag_match(active: Optional[dict]) -> bool:
    import re as _re
    for t in (active or {}).get("tags") or []:
        if t in _NEXT["tags"]:
            return True
        if _NEXT["title"] and _re.search(r"\b" + _re.escape(t) + r"\b", _NEXT["title"]):
            return True
    return False


def _clean_music(music) -> Dict[str, Any]:
    """A sequence's optional music bed, normalised. Stored even when empty so
    an edit that clears it actually clears it, rather than leaving the old
    setting behind."""
    if not isinstance(music, dict):
        return {}
    source = str(music.get("source") or "").strip()
    path = str(music.get("path") or "").strip()
    if not source and not path:
        return {}
    try:
        vol = float(music.get("volume_db", -12.0))
    except (TypeError, ValueError):
        vol = -12.0
    # Above 0 dB the bed drowns the announcement it is supposed to sit under.
    return {"source": source, "path": path,
            "volume_db": max(-40.0, min(0.0, vol)),
            "enabled": bool(music.get("enabled", True))}


def _for_standby(steps: List[Dict[str, Any]], use_at: List[str], announce: Any) -> Dict[str, Any]:
    """What only a standby has: an announcer now and then. It can't have every kind of step (see standby.py)."""
    if "standby" not in use_at:
        return {}
    import standby
    wrong = standby.unsuitable(normalise_steps(steps))
    if wrong:
        raise ValueError(wrong)
    said = standby.clean_announce(announce)
    return {"announce": said} if said else {}


def save_sequence(name: str, steps: List[Dict[str, Any]],
                  use_at: Optional[List[str]] = None,
                  active: Optional[Dict[str, Any]] = None,
                  music: Optional[Dict[str, Any]] = None,
                  announce: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    name = (name or "").strip()
    if not name:
        raise ValueError("Missing name")
    if not steps:
        raise ValueError("No steps")
    ua, act = _clean_sched(use_at, active)
    spoken = _for_standby(steps, ua, announce)
    items = _load()
    entry = {"id": uuid.uuid4().hex[:12], "name": name,
             "steps": normalise_steps(steps),
             "use_at": ua, "active": act, "music": _clean_music(music), **spoken}
    items.append(entry)
    _save(items)
    return entry


def update_sequence(seq_id: str, name: str, steps: List[Dict[str, Any]],
                    use_at: Optional[List[str]] = None,
                    active: Optional[Dict[str, Any]] = None,
                    music: Optional[Dict[str, Any]] = None,
                    announce: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Overwrite an existing saved sequence's name + steps + schedule IN PLACE
    (same id). Returns the updated entry, or None if no sequence has that id."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Missing name")
    if not steps:
        raise ValueError("No steps")
    ua, act = _clean_sched(use_at, active)
    spoken = _for_standby(steps, ua, announce)
    items = _load()
    for entry in items:
        if entry.get("id") == seq_id:
            entry["name"] = name
            entry["steps"] = normalise_steps(steps)
            entry["use_at"] = ua
            entry["active"] = act
            entry["music"] = _clean_music(music)
            entry.pop("announce", None)
            entry.update(spoken)
            _save(items)
            return entry
    return None


def delete_sequence(seq_id: str) -> bool:
    items = _load()
    keep = [s for s in items if s.get("id") != seq_id]
    if len(keep) == len(items):
        return False
    _save(keep)
    return True


# --- Time-scheduled intermissions ------------------------------------------
# A sequence declares which junction MOMENT(s) it's for and WHEN it's active;
# playout picks the active sequence for each moment. This replaces the old
# junction-role + daypart-binding indirection.
from datetime import datetime  # noqa: E402

MOMENTS = ("break", "programme_junction", "closedown", "startup", "standby")
MOMENT_LABELS = {
    "break": "Mid-programme break",
    "programme_junction": "Between programmes",
    "closedown": "Closedown (overnight sign-off)",
    "startup": "Start of day (pre-transmission)",
    "standby": "Standby or breakdown",
}


def _hhmm(s) -> Optional[int]:
    try:
        h, m = str(s).split(":")
        return int(h) * 60 + int(m)
    except Exception:  # noqa: BLE001
        return None


def _active_now(active: Optional[dict], now: datetime) -> bool:
    """Is this sequence's active window open at `now`? No window = always on.
    A from>to window (e.g. 22:00→02:00) is treated as spanning midnight."""
    if not active:
        return True
    days = [d.lower() for d in (active.get("days") or [])]
    if days and now.strftime("%A").lower() not in days:
        return False
    f, t = _hhmm(active.get("from")), _hhmm(active.get("to"))
    if f is not None and t is not None and f != t:
        cur = now.hour * 60 + now.minute
        return (f <= cur < t) if f < t else (cur >= f or cur < t)
    return True


def _specificity(active: Optional[dict]) -> int:
    """How specific a sequence's window is — a dated + timed window beats a
    day-only or time-only one, which beats an 'always' one."""
    if not active:
        return 0
    return (1 if active.get("days") else 0) + (1 if active.get("from") and active.get("to") else 0)


def sequence_for_moment(moment: str, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The time-scheduled sequence to play at this junction `moment` right now,
    or None (→ the caller uses its built-in default). Of the sequences tagged
    for `moment` whose active window is open, the most specific window wins."""
    now = now or datetime.now()
    def _ok(s):
        act = s.get("active") or {}
        if not act.get("tags"):
            return _active_now(act, now)
        has_window = bool(act.get("days") or (act.get("from") and act.get("to")))
        return _tag_match(act) or (has_window and _active_now(act, now))

    cands = [s for s in _load() if moment in (s.get("use_at") or []) and _ok(s)]
    if not cands:
        return None
    # A tag that matches the programme itself beats any time window.
    cands.sort(key=lambda s: _specificity(s.get("active"))
               + (3 if _tag_match(s.get("active")) else 0), reverse=True)
    seq = cands[0]
    steps = seq.get("steps") or []
    if any(isinstance(s, dict) and s.get("or_next") for s in steps):
        seq = {**seq, "steps": resolve_choices(steps, f"{seq.get('id')}|{moment}|{_NEXT['key']}"
                                               if _NEXT.get("key") else "")}
    return seq

