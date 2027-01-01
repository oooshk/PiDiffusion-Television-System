"""Watch the station's own sound, and take a programme off air when the box
cannot actually play it.

WHY THIS EXISTS. On 2026-11-13 the operator lost sound repeatedly and had to
report it each time, because nothing on the Pi noticed. The chain was measured:
a 1080p HEVC file overwhelms software decode -> the audio clock stalls -> the
playback watchdog correctly relaunches mpv -> relaunching CLOSES the HDMI audio
device -> the eARC soundbar loses its audio lock and goes silent, sometimes for
good. See docs and the `hdmi-audio-dropouts-earc` notes.

WHAT THIS CAN AND CANNOT SEE. Everything upstream of the sink is visible: ALSA
XRUNs, the device closing and reopening, the audio clock stalling, frames being
dropped. What is NOT visible is whether the soundbar actually made a noise —
HDMI audio is one-way, so the Pi can transmit perfectly into a silent room.
That is why this reports what it CAN prove rather than claiming "audio is fine".

WHY IT DOES NOT JUST RESET THE AUDIO. Tested on this box: setting mpv's
`audio-device` to its own value reports success and reinitialises nothing
(trigger_time unchanged). The only lever that genuinely reopens the HDMI stream
is restarting the player — which is the very thing that drops the eARC lock. An
"auto-recover" built on resetting audio would therefore cause MORE dropouts
than it cured. So recovery here removes the CAUSE instead: a programme the
machine is visibly drowning on is taken off air.

Deliberately NOT a second stalled-clock watchdog. direct_playout already has
one, and two things restarting the player would fight each other. This acts on
the state that comes BEFORE a stall — sustained dropped frames — so it can end
the programme cleanly instead of the player being killed under it.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path("config/audio_health_config.json")
_STATUS_PATH = Path("config/audio_health_status.json")

# Which ALSA card carries the television's sound. vc4hdmi1 (= HDMI-A-2) on this
# box; resolved by NAME so a card renumber can't quietly point this at the
# headphone jack and report a healthy stream nobody is listening to.
# On composite (Station > Output, at boot) the sound leaves by that headphone
# jack instead, so the card follows the output that actually booted.
_CARD_NAME = "vc4hdmi1"


def _tv_card_name() -> str:
    try:
        # Wherever the sound is being sent now: it can be moved to another
        # socket while the station runs. See sound_output.py.
        import hdmi_output
        import sound_output
        sock = sound_output.target(hdmi_output._load_cfg())
        if sock:
            return sound_output.SOCKETS[sock]["card"]
        import video_output
        return video_output.audio_card_name()
    except Exception:  # noqa: BLE001
        return _CARD_NAME

_DEFAULTS = {
    "enabled": True,
    # "skip"   — take an overloading programme off air (the actual recovery)
    # "report" — notice and log it, change nothing
    "action": "skip",
    # Dropped frames per second that counts as "this machine cannot play this".
    # Measured on a file that genuinely could not be decoded: ~20/s out of
    # 23.976. A healthy clip is 0. Five is far above noise and far below the
    # failure, so a brief hiccup at a junction never trips it.
    "max_drops_per_sec": 5.0,
    # ...and for how many consecutive samples. Nothing is acted on until the
    # machine has been visibly drowning for sustain x interval seconds, so a
    # single slow moment (a NAS stall, a cold TTS build) is never enough.
    "sustain_samples": 4,
    "sample_seconds": 5,
    # Never act twice in quick succession: skipping lands on the next item,
    # which deserves its own fair hearing before anything else is judged.
    "cooldown_seconds": 120,
    # Keep the most recent events for the settings panel.
    "max_events": 50,
}

_STATUS_DEFAULTS = {
    "running": False,
    "last_event": None,
    "last_event_at": None,
    "events": [],
    "xruns": 0,
    "reopens": 0,
    "skips": 0,
}

_lock = threading.Lock()
_wake = threading.Event()


def load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        data = json.loads(_CONFIG_PATH.read_text())
        for k in _DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return cfg


def save_config(patch: dict) -> dict:
    cfg = load_config()
    for k, v in (patch or {}).items():
        if k in _DEFAULTS:
            cfg[k] = v
    try:
        _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save audio health config: %s", e)
    _wake.set()
    return cfg


def load_status() -> dict:
    st = dict(_STATUS_DEFAULTS)
    try:
        data = json.loads(_STATUS_PATH.read_text())
        for k in _STATUS_DEFAULTS:
            if k in data:
                st[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return st


def _save_status(st: dict) -> None:
    try:
        _STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _STATUS_PATH.write_text(json.dumps(st, indent=2))
    except Exception as e:  # noqa: BLE001
        logger.debug("Could not save audio health status: %s", e)


def record_event(kind: str, detail: str, cfg: Optional[dict] = None) -> None:
    """Log one audio event and keep it for the settings panel.

    The whole point of the panel line is that the operator should not have to
    be the detector. An XRUN at 15:57 means nothing hours later unless it was
    written down WHEN it happened, next to what was on air."""
    cfg = cfg or load_config()
    with _lock:
        st = load_status()
        ev = {"at": datetime.now().isoformat(timespec="seconds"),
              "kind": kind, "detail": detail}
        st["events"] = ([ev] + list(st.get("events") or []))[:int(cfg.get("max_events", 50))]
        st["last_event"] = f"{kind}: {detail}"
        st["last_event_at"] = ev["at"]
        if kind == "xrun":
            st["xruns"] = int(st.get("xruns") or 0) + 1
        elif kind == "reopen":
            st["reopens"] = int(st.get("reopens") or 0) + 1
        elif kind == "skip":
            st["skips"] = int(st.get("skips") or 0) + 1
        _save_status(st)


def _card_index(name: str = _CARD_NAME) -> Optional[int]:
    """ALSA card number for `name`, or None. Read from /proc rather than
    hardcoded: the index moves, the name does not."""
    try:
        for line in Path("/proc/asound/cards").read_text().splitlines():
            if f"[{name:<14}]" in line or f"[{name}" in line:
                return int(line.split("[", 1)[0].strip().split()[0])
    except Exception:  # noqa: BLE001
        pass
    return None


def alsa_state(card: Optional[int]) -> Dict[str, Any]:
    """(state, trigger_time) of the HDMI playback substream. A missing file
    means the device is CLOSED — nothing has it open."""
    if card is None:
        return {"state": "UNKNOWN", "trigger": None}
    p = Path(f"/proc/asound/card{card}/pcm0p/sub0/status")
    try:
        txt = p.read_text()
    except Exception:  # noqa: BLE001
        return {"state": "CLOSED", "trigger": None}
    out = {"state": "CLOSED", "trigger": None}
    for line in txt.splitlines():
        if line.startswith("state:"):
            out["state"] = line.split(":", 1)[1].strip()
        elif line.startswith("trigger_time:"):
            out["trigger"] = line.split(":", 1)[1].strip()
    return out


def status() -> Dict[str, Any]:
    """Everything the settings panel needs in one call."""
    cfg = load_config()
    card = _card_index(_tv_card_name())
    a = alsa_state(card)
    st = load_status()
    return {
        "config": cfg,
        "status": st,
        "card": card,
        "alsa_state": a["state"],
        # Said plainly, because the honest answer is not "audio is fine": the
        # Pi cannot hear the room. This is what it can actually prove.
        "note": ("The station can see its own audio stream — stalls, dropouts "
                 "and restarts — but HDMI gives no way to tell whether the "
                 "soundbar is really making a noise."),
    }


def start_worker(player=None) -> threading.Thread:
    """Background monitor. `player` is the live DirectPlayout, used only to
    read mpv and (when recovering) to end the current item."""

    def loop():
        cfg = load_config()
        card_name = _tv_card_name()
        card = _card_index(card_name)
        prev = alsa_state(card)
        last_drops = None
        over = 0                 # consecutive samples spent visibly drowning
        over_path = None         # ...and on which file
        last_action = 0.0
        _save_status({**load_status(), "running": True})
        if card is None:
            logger.warning("Audio health: no ALSA card named %s — monitoring disabled",
                           card_name)
            return
        logger.info("Audio health: watching card%d (%s), action=%s",
                    card, card_name, cfg.get("action"))
        while True:
            cfg = load_config()
            interval = max(2, int(cfg.get("sample_seconds", 5)))
            _wake.clear()
            _wake.wait(interval)
            if not cfg.get("enabled", True):
                over = 0
                continue
            try:
                now_name = _tv_card_name()
                if now_name != card_name:
                    now_card = _card_index(now_name)
                    if now_card is not None:
                        card_name, card = now_name, now_card
                        prev = alsa_state(card)
                        logger.info("Audio health: sound moved, now watching card%d (%s)",
                                    card, card_name)
                cur = alsa_state(card)
                # --- stream-level events, always worth recording -----------
                if cur["state"] == "XRUN" and prev.get("state") != "XRUN":
                    record_event("xrun", _on_air(player), cfg)
                    logger.warning("Audio health: ALSA XRUN while playing %s", _on_air(player))
                if (cur.get("trigger") and prev.get("trigger")
                        and cur["trigger"] != prev["trigger"]):
                    # A new trigger time means the stream was torn down and
                    # started again — the moment an eARC sink loses its lock.
                    record_event("reopen", _on_air(player), cfg)
                    logger.info("Audio health: HDMI audio stream restarted — a soundbar "
                                "on eARC may need a moment to re-lock")
                prev = cur

                # --- overload, the thing that CAUSES all of the above -------
                drops = _get(player, "frame-drop-count")
                if not isinstance(drops, (int, float)):
                    over = 0
                    last_drops = None
                    continue
                playing = _get(player, "path")
                if playing != over_path:
                    over_path, over, last_drops = playing, 0, None
                rate = None
                if last_drops is not None and drops >= last_drops:
                    rate = (drops - last_drops) / float(interval)
                last_drops = drops
                if rate is None:
                    continue
                if rate >= float(cfg.get("max_drops_per_sec", 5.0)):
                    over += 1
                else:
                    over = 0
                    continue
                if over < int(cfg.get("sustain_samples", 4)):
                    continue
                # Sustained. Only ever act on a real programme — a junction
                # card or a hold is not something to "skip", and the operator's
                # own Control Desk choice is theirs to make.
                if time.time() - last_action < float(cfg.get("cooldown_seconds", 120)):
                    continue
                name = _on_air(player)
                detail = f"{name} — {rate:.0f} dropped frames/sec"
                # Only a format this box really can't decode is worth losing the
                # programme over, and only after a full minute. Anything else
                # dropping frames means the BOX is busy, which passes: 8 of the
                # 11 programmes ever stopped here were ordinary files it plays
                # perfectly well (Roseanne, 2026-12-09).
                if not _too_heavy(player):
                    record_event("overload", detail + " (box busy, left on air)", cfg)
                    logger.warning("Audio health: %s; an ordinary file, so the box is busy - "
                                   "leaving it on air", detail)
                    last_action = time.time()
                    over = 0
                    continue
                if over * interval < _HEAVY_SUSTAIN_SECS:
                    continue
                if cfg.get("action") != "skip":
                    record_event("overload", detail + " (reporting only)", cfg)
                    logger.warning("Audio health: %s; action is 'report', leaving it on air", detail)
                    over = 0
                    continue
                record_event("skip", detail, cfg)
                logger.warning("Audio health: %s — taking it off air rather than letting it "
                               "stall the audio clock and restart the player", detail)
                _skip_current(player, name)
                last_action = time.time()
                over = 0
            except Exception:  # noqa: BLE001 — monitoring must never cost a picture
                logger.debug("Audio health sample failed", exc_info=True)

    t = threading.Thread(target=loop, daemon=True, name="audio-health")
    t.start()
    return t


_HEAVY_SUSTAIN_SECS = 60


def _too_heavy(player) -> bool:
    """Is what's playing a format this machine can't decode in real time?"""
    codec = str(_get(player, "video-format") or "").lower()
    height = _get(player, "height") or 0
    return (codec in ("hevc", "h265", "av1", "vp9") and height >= 700) or height > 1100


def _get(player, prop):
    try:
        return player.mpv.get(prop) if player is not None else None
    except Exception:  # noqa: BLE001
        return None


def _on_air(player) -> str:
    p = _get(player, "path")
    return Path(p).name if p else "(nothing loaded)"


def _skip_current(player, name: str) -> None:
    """End whatever is playing so the engine moves on.

    `stop` rather than anything cleverer: every play loop in direct_playout
    already breaks when mpv's `path` goes None, so this uses the engine's own
    exit instead of inventing a second one. The slot then fills to the next
    programme exactly as it would for a file that ended early."""
    try:
        if player is None:
            return
        # Never cut across the operator: a Control Desk hold is a deliberate
        # choice, and a junction is furniture, not a programme.
        if getattr(player, "_hold_files", None) is not None:
            logger.info("Audio health: %s is overloading, but a Control Desk hold owns the "
                        "screen — leaving it to the operator", name)
            return
        player._overload_skip = _get(player, "path")
        player.mpv.command("stop")
        try:
            import transcode_queue
            if transcode_queue.load_config().get("enabled"):
                logger.info("Audio health: %s will stay off air until it has been converted",
                            name)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        logger.exception("Audio health: could not take %s off air", name)
