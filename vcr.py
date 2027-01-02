"""The video recorder: timers, tapes, and the deck they share.

Tape mode is the alternative to catch-up, and it is ONE SWITCH for the whole
station rather than a per-channel setting: either this is a house with a video
recorder in it or it is not. With it on, nothing that has aired can be played
back unless you SET A TIMER FOR IT FIRST — which is the entire feature. The
guide stays either way; it is how you browse and how you set the timer. What
tape mode replaces is catch-up, not the listings.

Three things are worth understanding before changing any of this.

**A tape is metadata, never a second copy.** Re-encoding a film on this Pi is
hours of work for a picture nobody asked to be different. A tape is a reference
to the source file plus an in-point, a duration and a speed, and the tape LOOK
is a GPU shader applied at playback (shaders/vhs_*.glsl, applied by
DirectPlayout). So "recording" costs nothing but a few hundred bytes, and a
three-hour recording is available the moment its timer ends.

**A tape's contents are resolved at END TIME, from what actually went out.**
Not from what was listed when the timer was set. The schedule is regenerated
daily, slots move, and a machine that recorded 21:00-23:00 recorded whatever
was on 21:00-23:00 — so the contents come from schedule_history via the guide's
own resolver, which reads the dated archive for past dates and the live
schedule for everything else. Set a timer for a film, have the schedule change
under you, and you get what the channel actually broadcast. That is what a
video recorder does.

**Capacity is a feature, not a limitation to engineer around.** An E-180 holds
three hours at SP, six at LP, nine at EP, and a recording that outruns its tape
is CUT OFF where the tape ran out, mid-programme, exactly as it would be. One
tape per timer: this station has no cassette to insert or eject, so the timer
is the tape, and its capacity bounds that one recording. Switchable off for
anyone who finds it more annoying than charming.

The deck records ONE THING AT A TIME by default, so overlapping timers clash
and the clash is reported when the second one is set, not silently at record
time. Also switchable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import film_speed

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent
_CONFIG_PATH = _ROOT / "config" / "vcr.json"
_LIBRARY_PATH = _ROOT / "config" / "vcr" / "library.json"

# Serialises the read-modify-write of the library. Timers are set from the
# remote (a playout thread), from the web UI (a request thread) and finalised
# from whichever of those reads first, so this is not theoretical.
_lock = threading.RLock()

SPEEDS = ("SP", "LP", "EP")

DEFAULTS: Dict[str, Any] = {
    # The switch. Off means the station behaves exactly as it did before tape
    # mode existed: the guide offers catch-up per guide_config, and nothing
    # here is reachable.
    "enabled": False,
    # E-180 at each speed, in minutes. The tape everyone had.
    "tape_minutes": {"SP": 180, "LP": 360, "EP": 540},
    # Whether a recording is cut off when the tape runs out. On is the point of
    # the feature; off is for when it stops being funny.
    "capacity_enabled": True,
    # One deck, one tape. Overlapping timers are refused rather than queued.
    "one_at_a_time": True,
    "default_speed": "SP",
    # How long a tape survives on the shelf. Nothing here holds video, so this
    # is only about the shelf staying readable — 0 keeps them for ever.
    "keep_days": 0,
}

# Where a timer can sit in its life. `armed` until its end passes, then either
# a tape or nothing at all.
STATUS_ARMED = "armed"
STATUS_RECORDED = "recorded"
STATUS_MISSED = "missed"        # ended, but nothing was on to record
STATUS_CANCELLED = "cancelled"


# --------------------------------------------------------------------------- config
def load_config() -> Dict[str, Any]:
    """The deck's settings. Never raises — a missing or corrupt file gives the
    defaults, because this is read from inside the playout thread."""
    cfg = {**DEFAULTS, "tape_minutes": dict(DEFAULTS["tape_minutes"])}
    try:
        raw = json.loads(_CONFIG_PATH.read_text())
        if isinstance(raw, dict):
            for k in DEFAULTS:
                if k in raw:
                    cfg[k] = raw[k]
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        logger.warning("vcr.json unreadable (%s) — using defaults", e)
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["capacity_enabled"] = bool(cfg["capacity_enabled"])
    cfg["one_at_a_time"] = bool(cfg["one_at_a_time"])
    if cfg.get("default_speed") not in SPEEDS:
        cfg["default_speed"] = DEFAULTS["default_speed"]
    mins = cfg.get("tape_minutes")
    fixed = dict(DEFAULTS["tape_minutes"])
    if isinstance(mins, dict):
        for s in SPEEDS:
            try:
                fixed[s] = max(1, min(1440, int(mins.get(s, fixed[s]))))
            except (TypeError, ValueError):
                pass
    cfg["tape_minutes"] = fixed
    try:
        cfg["keep_days"] = max(0, min(365, int(cfg["keep_days"])))
    except (TypeError, ValueError):
        cfg["keep_days"] = DEFAULTS["keep_days"]
    return cfg


def save_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    for k in DEFAULTS:
        if k in (updates or {}):
            cfg[k] = updates[k]
    try:
        _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        tmp.replace(_CONFIG_PATH)
    except Exception as e:  # noqa: BLE001
        logger.error("Could not save vcr.json: %s", e)
    # The other half of guide_config.save: a recorder in, catch-up out.
    if (updates or {}).get("enabled"):
        import guide_config
        if guide_config.catchup_enabled():
            guide_config.save({"catchup_enabled": False})
            logger.info("Tape mode switched on, so catch-up is off")
    return load_config()


def enabled() -> bool:
    """Whether the station is in tape mode. Read per call, like every other
    switch here — an operator turning it off wants the guide to offer catch-up
    on the next press, not after a restart."""
    return load_config()["enabled"]


def capacity_minutes(speed: str) -> Optional[int]:
    """How long a tape holds at `speed`, or None when capacity is switched
    off."""
    cfg = load_config()
    if not cfg["capacity_enabled"]:
        return None
    return cfg["tape_minutes"].get(_norm_speed(speed))


def _norm_speed(speed: Any) -> str:
    s = str(speed or "").strip().upper()
    return s if s in SPEEDS else load_config()["default_speed"]


# --------------------------------------------------------------------------- store
def _blank_library() -> Dict[str, Any]:
    return {"timers": [], "tapes": []}


def _read() -> Dict[str, Any]:
    try:
        raw = json.loads(_LIBRARY_PATH.read_text())
        if not isinstance(raw, dict):
            return _blank_library()
        lib = _blank_library()
        for key in ("timers", "tapes"):
            v = raw.get(key)
            if isinstance(v, list):
                lib[key] = [x for x in v if isinstance(x, dict)]
        return lib
    except FileNotFoundError:
        return _blank_library()
    except Exception as e:  # noqa: BLE001
        logger.warning("The tape library is unreadable (%s) — starting empty", e)
        return _blank_library()


def _write(lib: Dict[str, Any]) -> bool:
    try:
        _LIBRARY_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _LIBRARY_PATH.with_name(_LIBRARY_PATH.name + ".tmp")
        tmp.write_text(json.dumps(lib, indent=1))
        tmp.replace(_LIBRARY_PATH)
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("Could not save the tape library: %s", e)
        return False


def _parse(ts: Any) -> Optional[datetime]:
    if isinstance(ts, datetime):
        return ts
    try:
        return datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- codes
def plus_code(channel: int, start: datetime, minutes: int) -> str:
    """This station's equivalent of a Video Plus+ code.

    Deliberately OURS rather than a pretend Plus+: the real codes are a
    specific published scheme (and 1992, not the 80s), so generating numbers
    that look like them and are not would be the one detail a viewer who
    remembers them would notice.

    Derived from the tuple it identifies — channel, start, duration — so the
    same programme always has the same code, on the television and in the
    listings and in the web UI, with nothing to keep in step and no allocation
    table to lose. Six digits: short enough to key in off a screen, long enough
    that two programmes in the same fortnight are very unlikely to collide.
    resolve_code handles a collision anyway by preferring the soonest match.
    """
    key = f"{int(channel)}|{start.replace(second=0, microsecond=0).isoformat()}|{int(minutes)}"
    digest = hashlib.sha1(key.encode()).hexdigest()
    return f"{100000 + int(digest[:8], 16) % 900000}"


def resolve_code(code: str, days_back: int = 1, days_ahead: int = 8) -> Optional[Dict[str, Any]]:
    """The programme a keyed-in code refers to, or None.

    Searches the listings the guide itself would draw, which is the only
    definition of "what is on" this station has. A code for something that has
    already finished is still resolvable a day back, so keying one in slightly
    late tells you you have missed it rather than saying the code is wrong.
    """
    code = str(code or "").strip()
    if not code.isdigit():
        return None
    now = datetime.now()
    window_start = now - timedelta(days=max(0, days_back))
    window_end = now + timedelta(days=max(1, days_ahead))
    best: Optional[Dict[str, Any]] = None
    for ch in _channel_numbers():
        for p in _programmes(ch, window_start, window_end):
            mins = int((p["end"] - p["start"]).total_seconds() // 60)
            if plus_code(ch, p["start"], mins) != code:
                continue
            cand = {"channel": ch, "start": p["start"], "end": p["end"],
                    "title": p.get("title") or "", "minutes": mins}
            # A collision is resolved towards the future: a code you are typing
            # is far more likely to be for something you have not missed.
            if best is None or (cand["start"] >= now and cand["start"] < best["start"]) \
                    or (best["start"] < now <= cand["start"]):
                best = cand
    return best


# --------------------------------------------------------------------------- listings
def _channel_numbers() -> List[int]:
    try:
        import channels
        return [c["number"] for c in channels.list_channels()]
    except Exception:  # noqa: BLE001
        return [1]


def _channel_name(number: int) -> str:
    try:
        import channels
        c = channels.get(number)
        return (c or {}).get("name") or f"Channel {number}"
    except Exception:  # noqa: BLE001
        return f"Channel {number}"


def _programmes(channel: int, start: datetime, end: datetime) -> List[Dict[str, Any]]:
    """What channel `channel` had on between `start` and `end`.

    Straight through the guide's own resolver rather than a second reading of
    the schedule: it already knows that a day's array is two runs either side of
    midnight, that a past date must come from the dated archive rather than from
    a weekday slot that has since been regenerated, and how overlapping
    closedowns are trimmed. A tape recorded off a different reading of the
    schedule than the one on screen would be a bug nobody could see coming.
    """
    try:
        from playout.epg import programmes_between
        return programmes_between(channel, start, end)
    except Exception:  # noqa: BLE001
        logger.exception("Could not read the listings for channel %s", channel)
        return []


# --------------------------------------------------------------------------- timers
def timers(include_finished: bool = True) -> List[Dict[str, Any]]:
    """Every timer, soonest first. Finalises anything due on the way past —
    see finalise_due for why that happens on a read."""
    finalise_due()
    with _lock:
        out = list(_read()["timers"])
    if not include_finished:
        out = [t for t in out if t.get("status") == STATUS_ARMED]
    out.sort(key=lambda t: str(t.get("start") or ""))
    return out


def set_timer(channel: int, start: Any, end: Any, speed: Optional[str] = None,
              title: Optional[str] = None) -> Dict[str, Any]:
    """Arm a timer. Channel, start, end and speed — the definition of one.

    Refuses rather than guesses: a timer that ends before it starts, one for
    something that has already finished (nothing can record the past), and —
    with one_at_a_time on — one that overlaps a timer already set. The clash is
    reported HERE, when there is somebody to tell, rather than discovered at
    record time when there is not.
    """
    cfg = load_config()
    s, e = _parse(start), _parse(end)
    if s is None or e is None:
        return {"error": "A timer needs a start and an end"}
    s = s.replace(second=0, microsecond=0)
    e = e.replace(second=0, microsecond=0)
    if e <= s:
        return {"error": "That timer ends before it starts"}
    if e <= datetime.now():
        return {"error": "That has already finished — you cannot record the past"}
    try:
        channel = int(channel)
    except (TypeError, ValueError):
        return {"error": "A timer has to name a channel"}
    if channel not in _channel_numbers():
        return {"error": f"There is no channel {channel}"}
    import internet_tv
    if internet_tv.on(channel):
        return {"error": "An Internet TV channel can't be recorded"}
    sp = _norm_speed(speed)

    with _lock:
        lib = _read()
        for t in lib["timers"]:
            if t.get("status") != STATUS_ARMED:
                continue
            ts, te = _parse(t.get("start")), _parse(t.get("end"))
            if ts is None or te is None:
                continue
            if ts == s and int(t.get("channel", -1)) == channel:
                return {"error": "That is already set to record", "timer": t,
                        "duplicate": True}
            if cfg["one_at_a_time"] and ts < e and s < te:
                return {"error": f"The deck is already recording {t.get('title') or 'something'} "
                                 f"at {ts:%H:%M} — one tape at a time",
                        "clash": t}
        minutes = int((e - s).total_seconds() // 60)
        cap = capacity_minutes(sp)
        timer = {
            "id": uuid.uuid4().hex[:12],
            "channel": channel,
            "channel_name": _channel_name(channel),
            "start": s.isoformat(),
            "end": e.isoformat(),
            "speed": sp,
            "minutes": minutes,
            "title": title or "",
            "code": plus_code(channel, s, minutes),
            "created": datetime.now().isoformat(),
            "status": STATUS_ARMED,
            "tape_id": None,
        }
        lib["timers"].append(timer)
        _write(lib)
    logger.info("VCR: timer set — CH%s %s %s-%s (%s%s)", channel, timer["title"] or "?",
                f"{s:%a %H:%M}", f"{e:%H:%M}", sp,
                f", tape holds {cap}min" if cap else "")
    over = (cap is not None and minutes > cap)
    return {"status": "ok", "timer": timer,
            "warning": (f"That is {minutes} minutes and the tape holds {cap} — "
                        f"it will run out {cap} minutes in") if over else None}


def set_timer_for_programme(channel: int, start: Any, end: Any,
                            title: Optional[str] = None,
                            speed: Optional[str] = None) -> Dict[str, Any]:
    """Record THIS programme — the guide's red button.

    A programme's own start and end, with no padding. Real machines padded
    because clocks disagreed; here the schedule and the recorder read the same
    clock, so padding would only ever record the neighbours as well.
    """
    return set_timer(channel, start, end, speed=speed, title=title)


def cancel_timer(timer_id: str) -> Dict[str, Any]:
    """Cancel an armed timer, or delete a finished one from the list."""
    with _lock:
        lib = _read()
        for t in lib["timers"]:
            if t.get("id") != timer_id:
                continue
            if t.get("status") == STATUS_ARMED:
                t["status"] = STATUS_CANCELLED
                t["cancelled"] = datetime.now().isoformat()
            else:
                lib["timers"] = [x for x in lib["timers"] if x.get("id") != timer_id]
            _write(lib)
            logger.info("VCR: timer %s for %r cancelled", timer_id, t.get("title"))
            return {"status": "ok", "timer": t}
    return {"error": "No such timer"}


def timer_for(channel: int, start: Any) -> Optional[Dict[str, Any]]:
    """The armed timer for the programme starting at `start` on `channel`, if
    there is one — so the guide can show that it is set and the red button can
    take it off again."""
    s = _parse(start)
    if s is None:
        return None
    s = s.replace(second=0, microsecond=0)
    for t in _read()["timers"]:
        if t.get("status") != STATUS_ARMED:
            continue
        if int(t.get("channel", -1)) == int(channel) and _parse(t.get("start")) == s:
            return t
    return None


def recording_now() -> Optional[Dict[str, Any]]:
    """The timer currently running, if any. The deck's red light."""
    now = datetime.now()
    for t in _read()["timers"]:
        if t.get("status") != STATUS_ARMED:
            continue
        s, e = _parse(t.get("start")), _parse(t.get("end"))
        if s and e and s <= now < e:
            return t
    return None


# --------------------------------------------------------------------------- tapes
def finalise_due() -> int:
    """Turn every timer whose end has passed into a tape. Returns how many.

    Called from the reads rather than from a thread of its own. A tape holds no
    video — finalising is one pass over the listings — so there is nothing to
    be gained by doing it at the exact second the timer ends, and a great deal
    to be gained by it being impossible to miss: the station can be restarted,
    off air, or powered down through the whole recording and the tape is still
    there when somebody looks at the shelf. A machine that only recorded while
    somebody was watching would be a worse machine.
    """
    now = datetime.now()
    made = 0
    with _lock:
        lib = _read()
        dirty = False
        for t in lib["timers"]:
            if t.get("status") != STATUS_ARMED:
                continue
            e = _parse(t.get("end"))
            if e is None or e > now:
                continue
            tape = _build_tape(t)
            dirty = True
            if tape is None:
                t["status"] = STATUS_MISSED
                logger.info("VCR: timer for %r ended with nothing to record",
                            t.get("title") or t.get("start"))
                continue
            lib["tapes"].append(tape)
            t["status"] = STATUS_RECORDED
            t["tape_id"] = tape["id"]
            made += 1
            logger.info("VCR: tape %s recorded — %s (%d segment(s), %d min%s)",
                        tape["label"], tape["title"], len(tape["segments"]),
                        tape["minutes"], ", tape ran out" if tape["ran_out"] else "")
        if dirty:
            _prune(lib)
            _write(lib)
    return made


def _build_tape(timer: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What ended up on the tape for `timer`.

    Resolved from the listings for the window that was actually recorded, so a
    schedule change between setting the timer and it running gives you what
    went out — the thing a video recorder does that a bookmark does not.

    Capacity is applied here and nowhere else: segments are taken in order
    until the tape is full, and the one that straddles the end is CUT, not
    dropped. Half a programme is what was on the tape.
    """
    s, e = _parse(timer.get("start")), _parse(timer.get("end"))
    if s is None or e is None:
        return None
    channel = int(timer.get("channel", 1))
    speed = _norm_speed(timer.get("speed"))
    cap = capacity_minutes(speed)
    cap_secs = float(cap * 60) if cap else None

    segments: List[Dict[str, Any]] = []
    used = 0.0
    ran_out = False
    for p in _programmes(channel, s, e):
        media = p.get("media")
        if not media:
            # Nothing to play back — a closedown, a test card, or a slot whose
            # file the schedule never recorded. It still HAPPENED, so it is
            # skipped rather than treated as the end of the recording.
            continue
        seg_start = max(p["start"], s)
        seg_end = min(p["end"], e)
        secs = (seg_end - seg_start).total_seconds()
        if secs <= 1:
            continue
        if cap_secs is not None and used + secs > cap_secs:
            secs = cap_secs - used
            ran_out = True
        if secs <= 1:
            ran_out = True
            break
        segments.append({
            "media": media,
            "title": p.get("title") or "",
            # Where in the FILE the recording starts. The schedule puts a
            # programme's file on at the programme's start, so joining a
            # recording part way in is that many seconds into the file — the
            # same arithmetic playout itself uses to join a slot late.
            # Both in the file's own seconds: a film shown at 25 frames a second
            # gets through more than one in a second of air.
            "offset": round((seg_start - p["start"]).total_seconds() * film_speed.speed_of(media), 1),
            "seconds": round(secs * film_speed.speed_of(media), 1),
            "start": seg_start.isoformat(),
            "end": (seg_start + timedelta(seconds=secs)).isoformat(),
        })
        used += secs
        if ran_out:
            break
    if not segments:
        return None

    titles = [x["title"] for x in segments if x["title"]]
    return {
        "id": uuid.uuid4().hex[:12],
        "label": _next_label(),
        "timer_id": timer.get("id"),
        "channel": channel,
        "channel_name": timer.get("channel_name") or _channel_name(channel),
        "speed": speed,
        "title": titles[0] if titles else "Recording",
        "titles": titles,
        "recorded": datetime.now().isoformat(),
        "start": timer.get("start"),
        "end": timer.get("end"),
        "minutes": int(used // 60),
        "capacity_minutes": cap,
        "ran_out": ran_out,
        "segments": segments,
    }


def _next_label() -> str:
    """Tapes are numbered the way a shelf of them was: TAPE 001 upwards, and
    the number is never reused, so "the one I taped it on" stays true after a
    tidy-up."""
    lib = _read()
    highest = 0
    for t in lib["tapes"]:
        lab = str(t.get("label") or "")
        digits = "".join(ch for ch in lab if ch.isdigit())
        if digits:
            highest = max(highest, int(digits))
    return f"TAPE {highest + 1:03d}"


def _prune(lib: Dict[str, Any]) -> None:
    """Drop tapes past the keep window, and the finished timers behind them.

    Only ever called with the lock held, from finalise_due."""
    keep = load_config()["keep_days"]
    if keep <= 0:
        return
    cutoff = datetime.now() - timedelta(days=keep)
    live = []
    dropped = set()
    for t in lib["tapes"]:
        rec = _parse(t.get("recorded"))
        if rec is not None and rec < cutoff:
            dropped.add(t.get("id"))
            continue
        live.append(t)
    if not dropped:
        return
    lib["tapes"] = live
    lib["timers"] = [t for t in lib["timers"]
                     if t.get("status") == STATUS_ARMED or t.get("tape_id") not in dropped]
    logger.info("VCR: %d tape(s) past the keep window went to the bin", len(dropped))


def tapes() -> List[Dict[str, Any]]:
    """The shelf, newest first. Finalises anything due first, so a tape whose
    timer has just ended is on the shelf the first time anybody looks."""
    finalise_due()
    with _lock:
        out = list(_read()["tapes"])
    # Ordered by WHEN IT WAS TAPED, which is the date the shelf shows. Sorting
    # on the finalisation stamp instead put tapes in an order the dates beside
    # them contradicted whenever several were written out together.
    out.sort(key=lambda t: str(t.get("start") or t.get("recorded") or ""), reverse=True)
    return out


def snapshot() -> Dict[str, Any]:
    """Armed timers and tapes, for the guide's DRAWING path.

    Every arrow press re-renders the whole grid, so this must not do listing
    work: it reads the library once and only finalises when a timer has
    actually come due, which is a comparison against a handful of stored
    end times rather than a pass over the schedule. Without that check a
    keypress could pay for a tape build; without the check being here at all,
    a programme that finished recording thirty seconds ago would sit in the
    guide saying it was never recorded until something else happened to read
    the shelf.
    """
    with _lock:
        lib = _read()
        now = datetime.now()
        due = any(t.get("status") == STATUS_ARMED
                  and (_parse(t.get("end")) or now + timedelta(days=1)) <= now
                  for t in lib["timers"])
        if due:
            finalise_due()
            lib = _read()
    return {"timers": [t for t in lib["timers"] if t.get("status") == STATUS_ARMED],
            "tapes": lib["tapes"]}


def tape(tape_id: str) -> Optional[Dict[str, Any]]:
    for t in _read()["tapes"]:
        if t.get("id") == tape_id:
            return t
    return None


def tape_seconds(t: Dict[str, Any]) -> float:
    """How long a tape runs end to end — the sum of what is on it."""
    return float(sum(max(0.0, float(s.get("seconds") or 0.0))
                     for s in (t.get("segments") or [])))


def position(tape_id: str) -> float:
    """Where the tape is standing, in seconds from its start.

    ONE NUMBER, not a (segment, offset) pair. Which recording to thread up,
    where in that file to come in, how far along the bar on the shelf is and
    what the counter reads are all arithmetic on this — see
    DirectPlayout._tape_seek_point. Keeping a second copy of "where the tape
    is" is precisely the fault the guide spent eleven commits on.
    """
    t = tape(tape_id)
    if not t:
        return 0.0
    return max(0.0, min(float(t.get("position") or 0.0), tape_seconds(t)))


def set_position(tape_id: str, seconds: float) -> float:
    """Leave the tape standing at `seconds`; returns where it actually stands
    once clamped to the ends of the tape.

    Written through to the library rather than held in the engine, because a
    machine with a tape in it is where you left it — and this station is
    restarted far more often than a video recorder ever was. A move of under
    half a second doesn't rewrite the file: playback saves this every few
    seconds and the library is read on the drawing path.
    """
    with _lock:
        lib = _read()
        for t in lib["tapes"]:
            if t.get("id") != tape_id:
                continue
            pos = max(0.0, min(float(seconds or 0.0), tape_seconds(t)))
            if abs(float(t.get("position") or 0.0) - pos) < 0.5:
                return pos
            t["position"] = round(pos, 1)
            _write(lib)
            return pos
    return 0.0


def delete_tape(tape_id: str) -> Dict[str, Any]:
    """Wipe a tape. Nothing on disk goes with it — the recording was only ever
    a reference to the source file, which stays exactly where it was."""
    with _lock:
        lib = _read()
        found = next((t for t in lib["tapes"] if t.get("id") == tape_id), None)
        if not found:
            return {"error": "No such tape"}
        lib["tapes"] = [t for t in lib["tapes"] if t.get("id") != tape_id]
        lib["timers"] = [t for t in lib["timers"] if t.get("tape_id") != tape_id]
        _write(lib)
    logger.info("VCR: %s wiped (%s)", found.get("label"), found.get("title"))
    return {"status": "ok", "tape": found}


def tape_for_programme(channel: int, start: Any) -> Optional[Tuple[Dict[str, Any], int]]:
    """(tape, segment index) if some tape holds the programme that started at
    `start` on `channel`.

    This is what makes OK on the guide work in tape mode: the viewer navigates
    to the programme, not to the tape, and the machine finds the tape it is on
    and plays it FROM THERE — which is what somebody who taped an evening
    actually wants when they sit down to watch the second thing on it.
    """
    s = _parse(start)
    if s is None:
        return None
    for t in tapes():
        if int(t.get("channel", -1)) != int(channel):
            continue
        for i, seg in enumerate(t.get("segments") or []):
            seg_start, seg_end = _parse(seg.get("start")), _parse(seg.get("end"))
            if seg_start is None or seg_end is None:
                continue
            # The tape may have joined the programme late (a timer set for the
            # middle of it) or cut it short, so a segment matches the programme
            # it came from if it overlaps its start at all.
            if seg_start <= s < seg_end or abs((seg_start - s).total_seconds()) < 60:
                return t, i
    return None


def status() -> Dict[str, Any]:
    """One call for the UI: the switch, what is recording, what is armed and
    what is on the shelf."""
    cfg = load_config()
    finalise_due()
    rec = recording_now()
    armed = [t for t in timers() if t.get("status") == STATUS_ARMED]
    return {
        "enabled": cfg["enabled"],
        "config": cfg,
        "recording": rec,
        "armed": len(armed),
        "timers": timers(),
        "tapes": tapes(),
    }
