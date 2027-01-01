"""Local remote control: a Bluetooth/USB remote, an IR receiver decoded via
lirc/ir-keytable, or just a plain keyboard, plugged/paired straight into the
Pi — driving the same playout actions as cec_remote.py (toggle subtitles,
show teletext, return to schedule), but over a normal Linux input device
instead of the TV's own CEC bus.

WHY: HDMI-CEC "Remote Control Passthrough" turned out to be TV-specific and
often unsupported for non-certified devices (confirmed: a Panasonic VIERA TV
never forwarded a single key press, see cec_remote.py's docstring) — this is
the always-works fallback: any Bluetooth/USB remote or an IR receiver wired
to the Pi's GPIO all show up to Linux as the exact same kind of thing (a
standard HID/evdev input device sending KEY_SUBTITLE/KEY_EPG/KEY_RED/...
events), so one listener covers all three without needing to know which
kind of hardware is actually plugged in.

HOW: python-evdev reads /dev/input/eventN directly (no X server, no
desktop needed — this Pi runs mpv straight on the DRM console). The `pi`
user is already in the `input` group so /dev/input/event* is readable with
no extra capability grant (unlike CEC's need for CAP_NET_ADMIN)."""

from __future__ import annotations

import json
import os
import logging
import threading
import time
from pathlib import Path
from typing import Optional

import remote_actions

logger = logging.getLogger("local_remote")

_CONFIG_PATH = Path("config/local_remote_config.json")

# A sensible default mapping using the standard Linux "media center remote"
# key names (linux/input-event-codes.h) — a Bluetooth/IR remote's own
# firmware or an ir-keytable rc keymap decides which physical button sends
# which of these, but these are the conventional names for exactly this
# purpose. Overridable via /api/local-remote (or the UI's "Learn" button,
# which asks the user to press the real button and reads back whatever key
# name actually arrives).
#
# KEY_TEXT/KEY_EPG toggle teletext on/off with each press (see
# DirectPlayout.toggle_teletext) rather than "always show page 100", which
# would leave no way back to normal programming from the same button. The
# four colour keys are real fastext navigation (quiz answers etc.) while
# teletext is showing, so they're NOT used for returning to schedule —
# KEY_BACK (a plain "go back" key many remotes have) is used for that
# instead.
_DEFAULT_KEY_MAP = {
    "KEY_SUBTITLE": "toggle_subtitles",
    "KEY_TEXT": "show_teletext",
    "KEY_EPG": "show_teletext",
    "KEY_BACK": "return_to_schedule",
    # INFO: what is on, how far through, and what it is about. Both names are
    # mapped because handsets disagree about which one the "i" key sends, and a
    # key that does nothing on half the remotes in the house is worse than the
    # duplicate. A toggle, like Text and Guide — see DirectPlayout.show_info.
    "KEY_INFO": "info",
    "KEY_PROGRAM": "info",
    "KEY_RED": "fastext_red",
    "KEY_GREEN": "fastext_green",
    "KEY_YELLOW": "fastext_yellow",
    "KEY_BLUE": "fastext_blue",
    # ---- the rest of the television's own keys -------------------------
    # Everything below was reachable from the phone remote and the button grid
    # but had no default binding here, so a handset with these keys did
    # nothing with them. Standard linux/input-event-codes.h names throughout;
    # a remote that sends something else is mapped in Settings (or found with
    # scripts/capture_remote_keys.py, which prints what each button really
    # sends).
    "KEY_VOLUMEUP": "volume_up",
    "KEY_VOLUMEDOWN": "volume_down",
    "KEY_MUTE": "mute_toggle",
    "KEY_CHANNELUP": "channel_up",
    "KEY_CHANNELDOWN": "channel_down",
    # The d-pad. Up/down are CHANNEL on television and become guide navigation
    # while the guide is up — that remap lives server-side in
    # remote_actions._GUIDE_REMAP so the physical handset and the phone cannot
    # drift apart. Left/right are teletext subpage for the same reason, and are
    # already mapped above.
    "KEY_UP": "channel_up",
    "KEY_DOWN": "channel_down",
    # OK. A remote with a real centre key should use `select` rather than
    # relying on the guide's reveal-becomes-OK remap.
    "KEY_OK": "select",
    "KEY_SELECT": "select",
    "KEY_GUIDE": "show_epg",
    "KEY_HOME": "return_to_schedule",
    "KEY_EXIT": "return_to_schedule",
    "KEY_ESC": "return_to_schedule",
    "KEY_POWER": "standby_toggle",
    "KEY_SLEEP": "standby_toggle",
    # Transport. PLAYPAUSE is one key on most handsets, so it is the toggle;
    # separate PLAY and PAUSE keys get the explicit actions. These reach
    # catch-up and Control Desk clips, and hand over to the deck when a tape is
    # threaded — see DirectPlayout.hold_transport.
    "KEY_PLAYPAUSE": "pause",
    "KEY_PLAY": "play",
    "KEY_PAUSE": "pause",
    "KEY_STOP": "stop",
    "KEY_RECORD": "record",
    # Wind keys go to the deck; skip keys go to catch-up. A handset usually has
    # one pair or the other, and both pairs are common enough to bind.
    "KEY_REWIND": "tape_rw",
    "KEY_FASTFORWARD": "tape_ff",
    "KEY_PREVIOUSSONG": "seek_back",
    "KEY_NEXTSONG": "seek_forward",
    # Manual subpage flip (multi-part pages also auto-rotate on a timer —
    # see DirectPlayout.show_teletext) — Page Up/Down and Left/Right (the
    # web viewer's own arrow-key convention) both work by default.
    "KEY_PAGEUP": "teletext_subpage_next",
    "KEY_PAGEDOWN": "teletext_subpage_prev",
    "KEY_LEFT": "teletext_subpage_prev",
    "KEY_RIGHT": "teletext_subpage_next",
    # Standard Linux number-key names (top-row AND numpad) — a teletext page
    # number (e.g. 300 for news) can be typed once teletext is showing, not
    # just toggled on/off at a fixed page. Handled by remote_actions.dispatch's
    # digit accumulator, not a fixed action — universal enough across
    # keyboards/remotes that this isn't exposed as a user-editable mapping
    # the way the named actions above are. The subtitles page is special-cased
    # there too — 888 by UK convention, but set by config/teletext_config.json's
    # "subtitles_page" since other countries used other numbers — and toggles
    # subtitles rather than navigating anywhere.
    "KEY_0": "digit_0", "KEY_KP0": "digit_0",
    "KEY_1": "digit_1", "KEY_KP1": "digit_1",
    "KEY_2": "digit_2", "KEY_KP2": "digit_2",
    "KEY_3": "digit_3", "KEY_KP3": "digit_3",
    "KEY_4": "digit_4", "KEY_KP4": "digit_4",
    "KEY_5": "digit_5", "KEY_KP5": "digit_5",
    "KEY_6": "digit_6", "KEY_KP6": "digit_6",
    "KEY_7": "digit_7", "KEY_KP7": "digit_7",
    "KEY_8": "digit_8", "KEY_KP8": "digit_8",
    "KEY_9": "digit_9", "KEY_KP9": "digit_9",
}

_DEFAULT_CONFIG = {
    "enabled": False,
    "device": "",  # "" / "auto" = pick the first non-HDMI input device found
    "key_map": _DEFAULT_KEY_MAP,
}

_stop = threading.Event()
_thread: Optional[threading.Thread] = None
_last_seen: Optional[str] = None
# Key names already reported as unmapped, so the log says each one ONCE.
# Cleared when a listening session starts, so re-plugging a remote or
# changing device gives you a fresh report rather than silence.
_unmapped_logged: set = set()

# Devices that are actually the HDMI/CEC pseudo-input nodes vc4_hdmi exposes
# for its own housekeeping (jack detect, CEC-as-input on some kernels) —
# never real remotes, so auto-pick should skip them rather than "detecting"
# a phantom device and then never seeing a key from it.
_IGNORE_NAME_SUBSTR = ("vc4-hdmi",)

# The InputDevice the listener is currently blocked on, if any. save_config()
# closes it to break dev.read_loop() when the operator picks a DIFFERENT device
# in the settings panel — without that, the loop only notices a config change
# on the next KEY PRESS, which never arrives if it's attached to a silent
# device (live 2026-07-26: input-event numbering shifted, the listener ended up
# on "vc4-hdmi-1 HDMI Jack", and picking the real keyboard in the UI had no
# effect at all because the jack emits no events to wake the check).
_current_dev = None


# KEY_MIN_INTERESTING is a range marker in linux/input-event-codes.h that
# happens to share KEY_MUTE's code, not a key anyone presses — never the name
# to report for a press.
_ALIAS_MARKERS = ("KEY_MIN_INTERESTING",)


def _key_names(code: int) -> list:
    """Every name evdev knows for this key code, the real one first.

    WHY THIS IS NOT JUST ecodes.KEY[code]: python-evdev returns a TUPLE, not a
    list, when several names share a code — and the `isinstance(name, list)`
    test this module used therefore never fired. The key name became the string
    "('KEY_MIN_INTERESTING', 'KEY_MUTE')", which cannot match any key_map entry
    and is meaningless as a saved binding. Ten codes are affected on this
    build; KEY_MUTE is one, so the MUTE key on every evdev remote has been
    unmappable all along despite "KEY_MUTE": "mute_toggle" sitting in the
    defaults, and Learn would have stored the bracketed string.

    All the names are returned, not one, because the map may legitimately be
    keyed by any of them — matching on every name means an existing config
    keeps working whichever alias it was written with."""
    from evdev import ecodes
    raw = ecodes.KEY.get(code)
    if raw is None:
        return [f"KEY_{code}"]
    names = [str(n) for n in raw] if isinstance(raw, (list, tuple)) else [str(raw)]
    real = [n for n in names if n not in _ALIAS_MARKERS]
    return real or names


_CFG_CACHE: dict = {"mtime": None, "cfg": None}


def _load_config() -> dict:
    # Cached on the file's mtime (2026-12-03): this is called on every wake of
    # the key loop, and the file lives on the NFS root, so a stat replaces a
    # read + parse + merge per wake. A save from the panel changes the mtime,
    # so it still takes effect on the very next press.
    try:
        mt = _CONFIG_PATH.stat().st_mtime_ns
    except OSError:
        mt = None
    if mt is not None and _CFG_CACHE["mtime"] == mt and _CFG_CACHE["cfg"] is not None:
        return {**_CFG_CACHE["cfg"], "key_map": dict(_CFG_CACHE["cfg"]["key_map"])}
    merged = _load_config_uncached()
    _CFG_CACHE.update(mtime=mt, cfg=merged)
    return {**merged, "key_map": dict(merged["key_map"])}


def _load_config_uncached() -> dict:
    try:
        cfg = json.loads(_CONFIG_PATH.read_text())
    except Exception:  # noqa: BLE001
        cfg = {}
    merged = dict(_DEFAULT_CONFIG)
    merged.update({k: v for k, v in cfg.items() if k != "key_map"})
    saved_map = cfg.get("key_map") or {}
    if cfg.get("full_key_map"):
        # The settings panel has taken ownership of the mapping, so what it
        # saved is the whole truth.
        #
        # WHY THIS FLAG EXISTS: merging _DEFAULT_KEY_MAP in on every load makes
        # an UNMAPPING impossible. Clearing a key in the panel removes it from
        # the saved map, the default for that action is merged straight back on
        # the next read, and the save after that writes the resurrected default
        # to disk — so "Clear" appeared to do nothing for any action with a
        # built-in default, which is most of them. Found before this shipped:
        # a full-panel save dropped the map from 65 entries to 57 on disk and
        # then grew it back again.
        #
        # The trade is that a NEW default added in a later version will not
        # appear by itself for anyone who has saved from the panel. That is the
        # right way round — the panel lists every action in the catalogue
        # whether or not it is mapped, so a new one is there to be bound, and
        # silently re-adding keys under an operator who has deliberately
        # cleared them is worse.
        merged["key_map"] = dict(saved_map)
    else:
        merged["key_map"] = {**_DEFAULT_KEY_MAP, **saved_map}
    return merged


def save_config(patch: dict) -> dict:
    cfg = _load_config()
    if "key_map" in patch:
        # A patch only ever edits the actions it is responsible for — replace
        # just THOSE entries so the digit_0.._digit_9 number-key mappings (and
        # any other custom ones) survive a save instead of being wiped by a
        # patch that never mentioned them.
        #
        # Which actions those are comes from "managed_actions" when the caller
        # says so, and falls back to the actions present in the patch itself.
        # The fallback alone cannot express a CLEARED mapping: the panel drops
        # the action from key_map entirely, so it is absent from .values(), so
        # the old entry is "kept" and unmapping a key in the UI did nothing at
        # all. The settings panel now sends the full list of actions it is
        # editing, so an action it omits is genuinely unmapped. Older callers
        # (the CEC panel, anything posting a bare key_map) keep the previous
        # behaviour.
        managed_actions = set(patch.get("managed_actions")
                              or patch["key_map"].values())
        keep = {k: v for k, v in cfg["key_map"].items() if v not in managed_actions}
        cfg["key_map"] = {**keep, **patch["key_map"]}
        if patch.get("managed_actions"):
            # The panel sent the full catalogue, so cfg["key_map"] is now the
            # complete intended mapping (the operator's bindings, plus the
            # digit keys and any hand-added custom entries that `keep` carried
            # through). Stop merging the defaults over the top of it from here
            # on, or a cleared key comes back — see _load_config.
            cfg["full_key_map"] = True
    device_changed = "device" in patch and (patch.get("device") or "").strip() != (cfg.get("device") or "").strip()
    for k in ("enabled", "device"):
        if k in patch:
            cfg[k] = patch[k]
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    if device_changed:
        _wake_listener("device selection changed")
    return status()


def _wake_listener(why: str) -> None:
    """Break the listener out of its blocking read_loop so _loop() reconnects
    with the current config. Closing the fd is what makes this work from
    another thread: read_loop() raises, _loop catches OSError and retries."""
    global _current_dev
    devs, _current_dev = _current_dev, None
    if not devs:
        return
    logger.info("Local remote: %s — reconnecting listener", why)
    # A LIST now: a composite handset is listened to on all of its nodes at
    # once (see _sibling_devices), so all of them have to be closed to break
    # the select loop out.
    for dev in (devs if isinstance(devs, list) else [devs]):
        try:
            dev.close()
        except Exception:  # noqa: BLE001
            pass


def list_devices() -> list:
    """Connected input devices for the settings-panel dropdown — path, name,
    and physical location (helps tell two identical Bluetooth remotes apart)."""
    try:
        import evdev
    except ImportError:
        return []
    out = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
            caps = dev.capabilities()
            has_keys = 1 in caps  # 1 == evdev.ecodes.EV_KEY
            out.append({"path": path, "name": dev.name, "phys": dev.phys or "",
                       "has_keys": has_keys})
        except Exception:  # noqa: BLE001
            continue
    return out


def _pick_device() -> Optional[str]:
    for d in list_devices():
        if not d["has_keys"]:
            continue
        if any(s in (d["name"] or "").lower() for s in _IGNORE_NAME_SUBSTR):
            continue
        return d["path"]
    return None


def _sibling_devices(path: str) -> list:
    """Every input node belonging to the SAME physical handset as `path`.

    A USB remote routinely presents as several devices at once — a keyboard, a
    mouse, a "Consumer Control" and a "System Control" — and its buttons are
    split across them. The XING WEI handset this was written for puts the
    digits and arrows on its keyboard node and the volume, transport and
    COLOUR keys on its consumer node, so a listener attached to either one
    receives half the remote and the other half looks broken. That is exactly
    how its colour buttons came to read as "not registering".

    Siblings are matched on evdev's `phys` (the USB topology path, which every
    node of one device shares) and fall back to the device NAME prefix, since
    composite devices name their nodes "<name>", "<name> Mouse", "<name>
    Consumer Control" and so on. HDMI pseudo-nodes are excluded as everywhere
    else here."""
    try:
        import evdev
    except ImportError:
        return [path]
    want_phys = want_name = None
    try:
        dev = evdev.InputDevice(path)
        want_phys = (dev.phys or "").split("/")[0] or None
        want_name = dev.name or None
        dev.close()
    except Exception:  # noqa: BLE001
        return [path]
    out = []
    for d in list_devices():
        if not d["has_keys"]:
            continue
        if any(s in (d["name"] or "").lower() for s in _IGNORE_NAME_SUBSTR):
            continue
        same = d["path"] == path
        if not same and want_phys and (d.get("phys") or "").split("/")[0] == want_phys:
            same = True
        if not same and want_name and (d["name"] or "").startswith(want_name.split(" Mouse")[0][:24]):
            same = True
        if same:
            out.append(d["path"])
    return out or [path]


def _resolve_devices(cfg: dict) -> list:
    """Every node to listen on. One handset, all of its nodes — see
    _sibling_devices."""
    one = _resolve_device(cfg)
    return _sibling_devices(one) if one else []


def _resolve_device(cfg: dict) -> Optional[str]:
    """The device to listen on: the configured one when it's still a plausible
    remote/keyboard, else auto-pick.

    Input-event numbering is NOT stable across reboots/replugs — a path pinned
    when it was the keyboard can silently become an HDMI jack (live
    2026-07-26: event4 went from "Logitech K400 Plus" to "vc4-hdmi-1 HDMI
    Jack", and the listener sat on it emitting nothing). So a configured path
    is checked against the same has-keys / not-an-HDMI-node rules auto-pick
    uses, and abandoned if it no longer passes."""
    configured = (cfg.get("device") or "").strip()
    if not configured:
        return _pick_device()
    for d in list_devices():
        if d["path"] != configured:
            continue
        bad_name = any(s in (d["name"] or "").lower() for s in _IGNORE_NAME_SUBSTR)
        if d["has_keys"] and not bad_name:
            return configured
        logger.warning("Local remote: configured device %s is now '%s' (no usable keys) — "
                       "input numbering must have shifted; auto-picking instead",
                       configured, d["name"])
        return _pick_device()
    logger.warning("Local remote: configured device %s is gone — auto-picking instead", configured)
    return _pick_device()


def status() -> dict:
    cfg = _load_config()
    return {
        "enabled": cfg["enabled"],
        "device": cfg["device"],
        "key_map": cfg["key_map"],
        "actions": list(remote_actions.ACTIONS),
        # Grouped + labelled for the settings panel, so every action is
        # mappable rather than the eight that used to be hard-coded in the
        # template. See remote_actions.catalogue().
        "catalogue": remote_actions.catalogue(),
        "running": _thread is not None and _thread.is_alive(),
        "last_seen": _last_seen,
        "devices": list_devices(),
    }


def learn_next_key(device: Optional[str] = None, timeout: float = 10.0) -> Optional[str]:
    """Block (up to `timeout` seconds) for the next key-down event and return
    its key name — the "press the button you want to map now" flow behind the
    settings panel's Learn button. Runs on the request thread, not the
    listener's, so it works whether or not the listener is enabled/running.

    Listens on EVERY node of the handset, not one. A composite remote splits
    its buttons across several input devices — the XING WEI handset here puts
    digits and arrows on its keyboard node and the volume, transport and COLOUR
    keys on its consumer node — so a Learn attached to a single node can only
    capture the half of the remote that happens to live there. _listen has done
    this since the colour keys "would not register"; this never did, so Learn
    silently failed for every key on the other nodes.

    A requested device is also VALIDATED rather than trusted. The panel's
    dropdown is filled from the saved config, and a path pinned when it was the
    handset can later be an HDMI pseudo-node: live 2026-11-20 the handset moved
    to event0-event4, the config still said event5, event5 was "vc4-hdmi-0",
    and all thirteen Learn attempts timed out on a device that cannot emit a
    key. An unusable request now falls back to auto-picking instead of
    guaranteeing a 408."""
    try:
        import evdev
        from evdev import ecodes
    except ImportError:
        return None
    from select import select
    requested = (device or "").strip()
    if requested:
        # Same has-keys / not-an-HDMI-node test _resolve_device applies, so a
        # stale pinned path cannot make Learn impossible.
        usable = any(d["path"] == requested and d["has_keys"]
                     and not any(sub in (d["name"] or "").lower()
                                 for sub in _IGNORE_NAME_SUBSTR)
                     for d in list_devices())
        if not usable:
            logger.warning("Local remote: Learn asked for %s, which is not a usable "
                           "input device — auto-picking instead", requested)
            requested = ""
    base = requested or _pick_device()
    if not base:
        return None
    devs = {}
    for path in _sibling_devices(base):
        try:
            d = evdev.InputDevice(path)
        except Exception:  # noqa: BLE001 — one bad node must not lose the rest
            continue
        devs[d.fd] = d
    if not devs:
        return None
    logger.info("Local remote: Learn listening on %s",
                ", ".join(f"{d.path} ({d.name})" for d in devs.values()))
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            ready, _w, _x = select(list(devs), [], [],
                                   max(0.0, min(0.5, deadline - time.time())))
            for fd in ready:
                d = devs.get(fd)
                if d is None:
                    continue
                try:
                    events = list(d.read())
                except BlockingIOError:
                    continue
                for event in events:
                    if event.type != ecodes.EV_KEY or event.value != 1:
                        continue
                    name = _key_names(event.code)[0]
                    logger.info("Local remote: Learn captured %s on %s", name, d.path)
                    return name
    finally:
        for d in list(devs.values()):
            try:
                d.close()
            except Exception:  # noqa: BLE001
                pass
    return None


# Key presses are handed to ONE worker thread, in order (2026-12-03). Before,
# the listener did the guide-typing check and the screen-mode lookup (an HTTP
# round trip to the engine) inline, so whenever the engine was slow to answer
# — the Pi flat out building a junction or synthesising voice-overs — the
# listener stopped reading the handset and presses stacked up, then landed all
# at once or, after a long stall, looked like they had never happened.
import queue as _queue
_KEYQ: "_queue.Queue" = _queue.Queue(maxsize=64)
_worker: Optional[threading.Thread] = None


def _handle_key(names: list, pressed_at: float) -> None:
    name = names[0]
    try:
        if remote_actions.type_key(names, source="Local remote"):
            return
    except Exception:  # noqa: BLE001
        logger.debug("guide typing failed", exc_info=True)
    cfg = _load_config()
    _km = cfg.get("key_map") or _DEFAULT_KEY_MAP
    action = next((_km[n] for n in names if n in _km), None)
    if action:
        waited = time.time() - pressed_at
        logger.info("Local remote: %s -> %s (queued %.0f ms)", name, action, waited * 1000)
        remote_actions.dispatch(action, source="Local remote")
    elif name not in _unmapped_logged:
        _unmapped_logged.add(name)
        logger.info("Local remote: '%s' is not mapped to anything — add it to key_map in "
                    "Settings, or run scripts/capture_remote_keys.py to see every key "
                    "this handset sends", name)


def _work_keys() -> None:
    while True:
        names, pressed_at = _KEYQ.get()
        if time.time() - pressed_at > 8.0:
            # A press older than this would be a surprise, not a response.
            logger.warning("Local remote: dropped stale %s (%.1fs old)", names[0], time.time() - pressed_at)
            continue
        try:
            _handle_key(names, pressed_at)
        except Exception:  # noqa: BLE001
            logger.exception("Local remote: handling %s failed", names[0])


def _ensure_worker() -> None:
    global _worker, _hid_thread
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_work_keys, name="local-remote-keys", daemon=True)
        _worker.start()
    if _hid_thread is None or not _hid_thread.is_alive():
        _hid_thread = threading.Thread(target=_hid_consumer_loop, name="local-remote-hid", daemon=True)
        _hid_thread.start()


# -- Volume and mute straight from the receiver's raw reports (2026-12-03) ----
# The XING WEI handset sends each consumer key as a "down" report (02 e9 00 =
# Volume up) and then a "release" report (02 00 00). Over the 2.4 GHz link the
# release is sometimes lost. The kernel then believes the key is still held and
# IGNORES every further press of it until a release finally arrives — measured
# live: 1 volume press in 8 reaching the station, KEY_VOLUMEDOWN shown as held
# with nobody touching the remote. Reading /dev/hidrawN directly, every down
# report counts as a press whether or not the last release arrived. Only these
# usages are taken this way (the evdev path skips them while this runs); every
# other key still comes through evdev as before. Needs read access to the
# hidraw node: a rule in /etc/udev/rules.d/ (e.g. 99-station-remote-hidraw.rules).
# Consumer-page usage -> the key name the kernel gives it (hid-input.c). Every
# button on the handset's consumer channel has the same lost-release problem —
# the GUIDE key (AC Home) was the next one found — so all of them come this way.
# A usage not in the table is LEARNED: when evdev reports a key just after an
# unknown usage arrived raw, the pair is remembered (see _listen).
_HID_USAGES = {
    0x030: "KEY_POWER", 0x040: "KEY_MENU", 0x08D: "KEY_PROGRAM",
    0x09C: "KEY_CHANNELUP", 0x09D: "KEY_CHANNELDOWN",
    0x0B0: "KEY_PLAYCD", 0x0B1: "KEY_PAUSECD", 0x0B3: "KEY_FASTFORWARD",
    0x0B4: "KEY_REWIND", 0x0B5: "KEY_NEXTSONG", 0x0B6: "KEY_PREVIOUSSONG",
    0x0B7: "KEY_STOPCD", 0x0B8: "KEY_EJECTCD", 0x0CD: "KEY_PLAYPAUSE",
    0x0E2: "KEY_MUTE", 0x0E9: "KEY_VOLUMEUP", 0x0EA: "KEY_VOLUMEDOWN",
    0x183: "KEY_CONFIG", 0x18A: "KEY_MAIL", 0x192: "KEY_CALC", 0x194: "KEY_FILE",
    0x196: "KEY_WWW", 0x221: "KEY_SEARCH", 0x223: "KEY_HOMEPAGE", 0x224: "KEY_BACK",
    0x225: "KEY_FORWARD", 0x226: "KEY_STOP", 0x227: "KEY_REFRESH", 0x22A: "KEY_BOOKMARKS",
}
_HID_KEYS = set(_HID_USAGES.values())
_HID_LAST_UNKNOWN: dict = {"usage": None, "at": 0.0}
_hid_thread: Optional[threading.Thread] = None
_hid_active = False


def _consumer_hidraw() -> list:
    """(path, report_id) for every hidraw node with a Consumer Control
    collection whose USB device is one of the handsets being listened to."""
    out = []
    want = set()
    for d in (_current_dev or []):
        try:
            want.add((d.info.vendor, d.info.product))
        except Exception:  # noqa: BLE001
            pass
    base = Path("/sys/class/hidraw")
    for h in sorted(base.glob("hidraw*")) if base.exists() else []:
        try:
            ident = os.path.basename(os.path.realpath(h / "device"))   # 0003:248A:8367.0002
            _bus, vid, pid = ident.split(".")[0].split(":")
            if want and (int(vid, 16), int(pid, 16)) not in want:
                continue
            desc = (h / "device" / "report_descriptor").read_bytes()
        except Exception:  # noqa: BLE001
            continue
        i = desc.find(bytes([0x05, 0x0C, 0x09, 0x01, 0xA1, 0x01, 0x85]))
        if i >= 0 and i + 7 < len(desc):
            out.append((f"/dev/{h.name}", desc[i + 7]))
    return out


def _hid_consumer_loop() -> None:
    global _hid_active
    from select import select
    while not _stop.is_set():
        nodes = _consumer_hidraw()
        fds = {}
        for path, rid in nodes:
            try:
                fds[os.open(path, os.O_RDONLY | os.O_NONBLOCK)] = (path, rid)
            except OSError as e:
                logger.info("Local remote: cannot read %s (%s) — volume keys stay on evdev", path, e)
        if not fds:
            _hid_active = False
            time.sleep(30)
            continue
        _hid_active = True
        logger.info("Local remote: reading volume/mute raw from %s",
                    ", ".join(p for p, _r in fds.values()))
        try:
            while not _stop.is_set():
                ready, _w, _x = select(list(fds), [], [], 2.0)
                for fd in ready:
                    try:
                        data = os.read(fd, 64)
                    except BlockingIOError:
                        continue
                    _path, rid = fds[fd]
                    if len(data) < 3 or data[0] != rid:
                        continue
                    usage = data[1] | (data[2] << 8)
                    if not usage:
                        continue                    # a release
                    name = _HID_USAGES.get(usage)
                    if not name:
                        _HID_LAST_UNKNOWN.update(usage=usage, at=time.time())
                        continue                    # evdev handles it (and teaches us)
                    if not _load_config().get("enabled"):
                        continue
                    global _last_seen
                    _last_seen = name
                    try:
                        _KEYQ.put_nowait(([name], time.time()))
                    except _queue.Full:
                        pass
        except OSError:
            logger.info("Local remote: raw volume reader lost the receiver — retrying")
        finally:
            _hid_active = False
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            time.sleep(2)


def _listen(device: str) -> None:
    """Blocks in dev.read_loop() for as long as the device stays connected —
    which can be the device's entire lifetime, well past any config edit the
    settings panel makes meanwhile. So the key map (and enabled flag) are
    re-read fresh on every key press here, NOT captured once at the top —
    a config saved from the UI must take effect on the very next press, not
    only after the listener happens to restart (device unplug, crash, or a
    full service restart, none of which a user should have to trigger just
    to pick up a new mapping)."""
    global _last_seen
    import evdev
    from evdev import ecodes
    from select import select
    global _current_dev
    paths = device if isinstance(device, list) else [device]
    # The device SETTING this session started with. The restart check below
    # compares against this rather than against the nodes actually in use, so
    # that an unusable configured path cannot start a restart loop — see there.
    session_cfg_device = (_load_config().get("device") or "").strip()
    devs = {}
    for path in paths:
        try:
            d = evdev.InputDevice(path)
        except Exception as e:  # noqa: BLE001 — one bad node must not lose the rest
            logger.warning("Local remote: cannot open %s (%s)", path, e)
            continue
        devs[d.fd] = d
    if not devs:
        raise OSError("no openable input device")
    _current_dev = list(devs.values())
    _unmapped_logged.clear()
    logger.info("Local remote: listening on %s",
                ", ".join(f"{d.path} ({d.name})" for d in devs.values()))
    # The same physical button can appear on TWO nodes of a composite handset
    # (a consumer-page key that the keyboard node also reports), which would
    # dispatch the action twice. Collapse a repeat of the SAME key name within
    # this window — comfortably shorter than any human double-press, and long
    # enough to cover the two nodes being read in one select pass.
    _DUP_WINDOW = 0.05
    last_key: tuple = ("", 0.0)
    _ensure_worker()
    try:
        while True:
            if _stop.is_set():
                return
            ready, _w, _x = select(list(devs), [], [], 1.0)
            cfg = _load_config()
            if not cfg.get("enabled"):
                logger.info("Local remote: disabled — stopping this session")
                return
            cfg_device = (cfg.get("device") or "").strip()
            # Restart only when the OPERATOR has changed the setting — that is
            # the only thing a restart can act on. Comparing the configured
            # path against the nodes actually in use spins instead, because a
            # configured path that is not usable is legitimately NOT among
            # them: _resolve_devices auto-picks something else, this check sees
            # a mismatch, restarts, auto-picks the same thing, and round again.
            #
            # The exists() test was meant to stop that and does not go far
            # enough — a stale path can exist and still be the wrong device.
            # Live 2026-11-20: input numbering shifted so the pinned
            # /dev/input/event5 became "vc4-hdmi-0", which exists, has no
            # usable keys, and is rejected by _resolve_device. The listener
            # reopened the handset every five seconds for minutes on end and
            # every Learn in the settings panel timed out with a 408, because
            # learn_next_key was opening the same dead HDMI node. The earlier
            # 2026-08-14 case (handset switched off, twenty log lines a minute
            # all night) is the same loop with a different trigger.
            if cfg_device != session_cfg_device:
                logger.info("Local remote: device changed to %s — restarting session", cfg_device)
                return
            for fd in ready:
                d = devs.get(fd)
                if d is None:
                    continue
                try:
                    events = list(d.read())
                except BlockingIOError:
                    continue
                for event in events:
                    if event.type != ecodes.EV_KEY or event.value != 1:
                        continue
                    names = _key_names(event.code)
                    name = names[0]
                    # Only the CONSUMER node's keys are read raw (see
                    # _hid_consumer_loop), so only skip them there. The XING WEI
                    # handset sends its power button from the "System Control"
                    # node, and KEY_POWER is also a consumer usage (0x030), so
                    # skipping by name alone dropped every power press: the raw
                    # reader never sees it and this path threw it away (live
                    # 2026-12-10, "power button's doing nothing now").
                    if _hid_active and name in _HID_KEYS \
                            and "Consumer" in (getattr(d, "name", "") or ""):
                        continue        # taken from the raw reports instead — see _hid_consumer_loop
                    if _hid_active and _HID_LAST_UNKNOWN["usage"] \
                            and time.time() - _HID_LAST_UNKNOWN["at"] < 0.15 \
                            and "Consumer" in (getattr(d, "name", "") or ""):
                        u = _HID_LAST_UNKNOWN["usage"]
                        _HID_USAGES[u] = name
                        _HID_KEYS.add(name)
                        _HID_LAST_UNKNOWN["usage"] = None
                        logger.info("Local remote: learned raw usage 0x%03X = %s", u, name)
                    now = time.time()
                    if name == last_key[0] and (now - last_key[1]) < _DUP_WINDOW:
                        continue        # same button, both nodes — see above
                    last_key = (name, now)
                    _last_seen = name
                    try:
                        _KEYQ.put_nowait((names, event.timestamp()))
                    except _queue.Full:
                        logger.warning("Local remote: key queue full — dropped %s", name)
    finally:
        _current_dev = None
        for d in list(devs.values()):
            try:
                d.close()
            except Exception:  # noqa: BLE001
                pass


def _loop() -> None:
    logger.info("Local remote listener thread started")
    while not _stop.is_set():
        cfg = _load_config()
        if not cfg.get("enabled"):
            if _stop.wait(30):
                return
            continue
        devices = _resolve_devices(cfg)
        devices = [d for d in devices if Path(d).exists()]
        if not devices:
            logger.warning("Local remote: no input device found — retrying in 30s")
            if _stop.wait(30):
                return
            continue
        try:
            _listen(devices)
        except ImportError:
            logger.error("Local remote: python-evdev not installed (pip install evdev) — giving up")
            return
        except OSError:
            # `devices`, NOT `device` — there is no such local here, and the
            # NameError that raised inside this handler killed the listener
            # thread outright instead of retrying. A handset that dropped out
            # mid-session (a Bluetooth remote going to sleep, which is the
            # ordinary case this branch exists for) never came back without a
            # full service restart.
            logger.warning("Local remote: %s disconnected — will retry",
                           ", ".join(devices))
        except Exception:  # noqa: BLE001
            logger.exception("Local remote: listener crashed")
        if _stop.wait(5):
            return  # brief backoff before retrying (unplugged remote, crash, etc.)


def start() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
