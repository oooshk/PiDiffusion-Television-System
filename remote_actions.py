"""The set of playout actions a remote-control key can be mapped to, shared
between the two remote-control input paths: cec_remote.py (a TV's own remote,
over HDMI-CEC) and local_remote.py (a Bluetooth/USB/IR remote or keyboard
plugged straight into the Pi). Both just decode a physical key press down to
one of these action names and call dispatch() — neither needs to know about
DirectPlayout directly, keeping them decoupled from the playout engine's own
lifecycle (safe to start/stop/crash-restart independently).

Each action fires an existing Control Desk HTTP endpoint (same ones the web
UI uses) via a plain loopback request."""

from __future__ import annotations

import os
import json
import logging
import threading
import time
import urllib.request
from typing import Any, Dict

logger = logging.getLogger("remote_actions")

# name -> (method, path, body). Extend here to expose a new action to both
# input paths at once.
ACTIONS = {
    "toggle_subtitles": ("POST", "/api/control/subtitles", {}),
    # No "page" in the body — the Text/TTX button toggles teletext on/off
    # with each press (see DirectPlayout.toggle_teletext), not "always show
    # page 100", which would leave no way back to normal programming from
    # the same button.
    "show_teletext": ("POST", "/api/control/teletext", {}),
    "return_to_schedule": ("POST", "/api/playback/return-to-schedule", {}),
    # Colour buttons: real teletext fastext navigation — follows whatever
    # page the CURRENTLY showing page links that colour to (e.g. the
    # quiz's answer choices). No-ops outside teletext.
    "fastext_red": ("POST", "/api/control/teletext/fastext", {"colour": "red"}),
    "fastext_green": ("POST", "/api/control/teletext/fastext", {"colour": "green"}),
    "fastext_yellow": ("POST", "/api/control/teletext/fastext", {"colour": "yellow"}),
    "fastext_blue": ("POST", "/api/control/teletext/fastext", {"colour": "blue"}),
    "teletext_reveal": ("POST", "/api/control/teletext/reveal", {}),
    # Manual subpage flip — multi-part pages (Listings/News/Weather) also
    # auto-rotate on their own timer (see DirectPlayout.show_teletext), this
    # is just the "jump there now" override.
    "teletext_subpage_next": ("POST", "/api/control/teletext/subpage", {"delta": 1}),
    "teletext_subpage_prev": ("POST", "/api/control/teletext/subpage", {"delta": -1}),
    # Channel up/down: the station's OWN channels (see channels.py), not an
    # input select. Wraps at both ends and skips gaps, as a tuner does — an
    # operator numbering channels 1, 3, 5 has three channels, not five.
    "channel_up": ("POST", "/api/channels/switch", {"delta": 1}),
    "channel_down": ("POST", "/api/channels/switch", {"delta": -1}),
    # Volume lives on the player, not the box mixer — see
    # DirectPlayout.adjust_volume for why.
    "volume_up": ("POST", "/api/control/volume", {"delta": 5}),
    "volume_down": ("POST", "/api/control/volume", {"delta": -5}),
    "mute_toggle": ("POST", "/api/control/volume", {"mute": True}),
    # INFO. What is on, how far through it is, and what it is about, in a band
    # across the bottom. A toggle like Text and Guide — see
    # DirectPlayout.show_info — so it can be dismissed rather than waited out.
    "info": ("POST", "/api/control/info", {}),
    # SWITCH OFF. Press twice on anything in the library — an advert, a
    # filler, a programme — to stop it ever being picked again. The first
    # press only asks, on screen; see DirectPlayout.switch_off_press.
    "switch_off": ("POST", "/api/control/switch-off", {}),
    "scramble": ("POST", "/api/control/scramble", {}),
    # GUIDE. The on-screen grid of every channel against a clock — see
    # playout/epg.py. A toggle, like Text: up on one press, back to the
    # picture on the next.
    "show_epg": ("POST", "/api/control/epg", {}),
    # Moving the cursor around the guide. Also reachable as the arrow keys
    # while it is up — see _GUIDE_REMAP, which is what a physical remote uses.
    # Walking off an edge scrolls or pages; the engine handles that.
    "epg_down": ("POST", "/api/control/epg", {"delta_row": 1}),
    "epg_up": ("POST", "/api/control/epg", {"delta_row": -1}),
    "epg_right": ("POST", "/api/control/epg", {"delta_col": 1}),
    "epg_left": ("POST", "/api/control/epg", {"delta_col": -1}),
    # OK: play what the cursor is on. Catch-up for something that has already
    # finished, join-in-progress for something on now.
    "epg_select": ("POST", "/api/control/epg", {"select": True}),
    # INFO while the guide is up: the highlighted programme in full, with its
    # synopsis — see DirectPlayout.epg_info. Reached by the INFO key through
    # _GUIDE_REMAP, so it is the same button on every remote.
    "epg_info": ("POST", "/api/control/epg", {"info": True}),
    # The reminder pop-up's two answers — reached by OK and Back/left while
    # it is up (see _REMINDER_REMAP), so they need no keys of their own.
    "reminder_switch": ("POST", "/api/control/reminder", {"switch": True}),
    "reminder_cancel": ("POST", "/api/control/reminder", {"cancel": True}),
    # OK/Select as its own key. Only the guide has anything for it to do today,
    # so off the guide it reports "nothing selected" and changes nothing —
    # which beats a physical remote's OK key returning an unknown-action error.
    "select": ("POST", "/api/control/epg", {"select": True}),
    "epg_page_down": ("POST", "/api/control/epg", {"delta_page": 1}),
    "epg_page_up": ("POST", "/api/control/epg", {"delta_page": -1}),
    "epg_later": ("POST", "/api/control/epg", {"delta_scroll": 1}),
    "epg_earlier": ("POST", "/api/control/epg", {"delta_scroll": -1}),
    # A WHOLE DAY at a time. delta_scroll is counted in half hours (see
    # _show_epg_locked), so 48 of them is 24 hours — same mechanism as the
    # half-hour nudge above rather than a second way of moving the window.
    # Backwards is bounded by how much catch-up history the guide keeps
    # (playout.epg._scroll_back_limit, currently 7 days); forwards is not,
    # because the schedule repeats weekly and there is always something there.
    "epg_day_later": ("POST", "/api/control/epg", {"delta_scroll": 48}),
    "epg_day_earlier": ("POST", "/api/control/epg", {"delta_scroll": -48}),
    # The teletext listings page, still worth its own action now that Guide
    # means the grid.
    "show_listings": ("POST", "/api/control/teletext", {"page": 200}),
    # Skipping through catch-up. Held clips only — scheduled playout is
    # positioned from the wall clock and cannot be seeked without desyncing
    # the junction that ends it. Two sizes, like a real machine: a nudge past
    # something, and a jump through a chunk of it.
    "seek_forward": ("POST", "/api/control/seek", {"delta": 30}),
    "seek_back": ("POST", "/api/control/seek", {"delta": -10}),
    "seek_forward_long": ("POST", "/api/control/seek", {"delta": 300}),
    "seek_back_long": ("POST", "/api/control/seek", {"delta": -300}),
    # STANDBY. Its own endpoint rather than /api/hdmi {"enabled": false},
    # because that is a SET and a remote's standby key is a TOGGLE — mapped to
    # a physical key it would only ever turn the station off.
    "standby_toggle": ("POST", "/api/control/standby", {}),
    "now_next": ("POST", "/api/control/now-next", {}),
    # THE VIDEO RECORDER. Record sets a timer for whatever the guide's cursor
    # is on; the shelf is where you play back what a timer recorded. Both are
    # no-ops with tape mode switched off, so a remote with these keys mapped
    # behaves sensibly on a station that does not use them.
    "record": ("POST", "/api/control/record", {}),
    "show_tapes": ("POST", "/api/control/tapes", {}),
    "tapes_down": ("POST", "/api/control/tapes", {"delta_row": 1}),
    "tapes_up": ("POST", "/api/control/tapes", {"delta_row": -1}),
    "tapes_select": ("POST", "/api/control/tapes", {"select": True}),
    "tapes_wipe": ("POST", "/api/control/tapes", {"wipe": True}),
    # Winding a tape. Not the same thing as seek_forward/seek_back: those jump
    # a fixed number of seconds through a held clip, these run the picture at
    # speed until you press play, which is what the buttons on the machine did.
    "tape_ff": ("POST", "/api/control/shuttle", {"direction": 1}),
    "tape_rw": ("POST", "/api/control/shuttle", {"direction": -1}),
    "tape_play": ("POST", "/api/control/shuttle", {"direction": 0}),
    # The deck's other two keys. Pause is a toggle, as it is on the machine;
    # stop takes the tape off and goes back to the shelf, because stopping one
    # is nearly always the prelude to choosing another.
    "tape_pause": ("POST", "/api/control/tape", {"action": "pause"}),
    "tape_stop": ("POST", "/api/control/tape", {"action": "stop"}),
    # PLAY / PAUSE / STOP for CATCH-UP (and any Control Desk clip). Separate
    # names from the deck's above, but they reach the same place when a tape is
    # threaded — hold_transport hands over rather than doing its own thing, so
    # whichever transport is up, one button has one meaning. A no-op on live
    # television, which is the point: see hold_transport.
    "play": ("POST", "/api/control/transport", {"action": "play"}),
    "pause": ("POST", "/api/control/transport", {"action": "pause"}),
    "stop": ("POST", "/api/control/transport", {"action": "stop"}),
    # The speed switch on the front of the deck: SP -> LP -> EP. It sets what
    # the NEXT timer records at, which is the order a machine worked in — you
    # set the switch, then you set the timer.
    "tape_speed": ("POST", "/api/control/tape-speed", {}),
    # PLUS+: key in the code printed beside the programme in the listings. The
    # number keys become the code's digits until it is complete or times out —
    # see _fire_digit.
    "plus_code": ("POST", "/api/control/plus", {"action": "start"}),
    "plus_cancel": ("POST", "/api/control/plus", {"action": "cancel"}),
}


# Friendly label + grouping for every action above, for the key-mapping panels.
#
# WHY HERE: ACTIONS is already the one place that defines what a button does
# (see api_remote_action's docstring — the phone remote, the Android app, CEC
# and the local remote all decode down to these same names). The settings panel
# used to hard-code eight of them in HTML, so the other fifty-odd were
# reachable from the phone remote and from /api/remote/<action> but could not
# be put on a physical key at all without hand-editing
# config/local_remote_config.json. Putting the labels next to the actions means
# an action added to ACTIONS tomorrow shows up in the panel on its own instead
# of being silently unmappable.
#
# Order within a group is the order the panel lists them in — grouped the way
# the keys sit on a handset, not alphabetically, because that is how an
# operator looks for them.
_CATALOGUE: list = [
    ("Basics", [
        ("standby_toggle", "Standby on/off"),
        ("return_to_schedule", "Return to schedule"),
        ("info", "Info banner"),
        ("switch_off", "Switch off what is on screen (press twice)"),
        ("now_next", "Now and next"),
        ("scramble", "Scramble the picture for a few seconds"),
        ("select", "OK / select"),
    ]),
    ("Channel and sound", [
        ("channel_up", "Channel up"),
        ("channel_down", "Channel down"),
        ("volume_up", "Volume up"),
        ("volume_down", "Volume down"),
        ("mute_toggle", "Mute on/off"),
    ]),
    ("Guide", [
        ("show_epg", "Show guide"),
        ("epg_up", "Guide: up"),
        ("epg_down", "Guide: down"),
        ("epg_left", "Guide: left"),
        ("epg_right", "Guide: right"),
        ("epg_select", "Guide: play what is selected"),
        ("epg_info", "Guide: programme details"),
        ("reminder_switch", "Reminder: switch over"),
        ("reminder_cancel", "Reminder: dismiss"),
        ("epg_page_up", "Guide: page up"),
        ("epg_page_down", "Guide: page down"),
        ("epg_earlier", "Guide: half an hour earlier"),
        ("epg_later", "Guide: half an hour later"),
        ("epg_day_earlier", "Guide: a day earlier"),
        ("epg_day_later", "Guide: a day later"),
    ]),
    ("Teletext", [
        ("show_teletext", "Teletext on/off"),
        ("show_listings", "Teletext listings page"),
        ("toggle_subtitles", "Subtitles on/off"),
        ("teletext_reveal", "Reveal (quiz answers)"),
        ("teletext_subpage_prev", "Previous subpage"),
        ("teletext_subpage_next", "Next subpage"),
        ("fastext_red", "Fastext red"),
        ("fastext_green", "Fastext green"),
        ("fastext_yellow", "Fastext yellow"),
        ("fastext_blue", "Fastext blue"),
    ]),
    ("Catch-up transport", [
        ("play", "Play"),
        ("pause", "Pause"),
        ("stop", "Stop"),
        ("seek_back", "Back 10 seconds"),
        ("seek_forward", "Forward 30 seconds"),
        ("seek_back_long", "Back 5 minutes"),
        ("seek_forward_long", "Forward 5 minutes"),
    ]),
    ("Number keys", [
        # NOT entries in ACTIONS: dispatch() routes "digit_N" to the teletext
        # page-number accumulator rather than firing one fixed action, so three
        # presses tune a page the way a real decoder did. They are still worth
        # listing here — a handset whose number keys send something other than
        # KEY_0..KEY_9 (this station's XING WEI air mouse sends QWERTY codes)
        # had no way at all to reach the digits, because the panel never showed
        # them and the defaults did not match.
        ("digit_1", "Number 1"),
        ("digit_2", "Number 2"),
        ("digit_3", "Number 3"),
        ("digit_4", "Number 4"),
        ("digit_5", "Number 5"),
        ("digit_6", "Number 6"),
        ("digit_7", "Number 7"),
        ("digit_8", "Number 8"),
        ("digit_9", "Number 9"),
        ("digit_0", "Number 0"),
    ]),
    ("Video recorder", [
        ("record", "Record what the guide is on"),
        ("show_tapes", "Tape shelf"),
        ("tapes_up", "Shelf: up"),
        ("tapes_down", "Shelf: down"),
        ("tapes_select", "Shelf: play selected tape"),
        ("tapes_wipe", "Shelf: wipe selected tape"),
        ("tape_play", "Deck: play"),
        ("tape_pause", "Deck: pause"),
        ("tape_stop", "Deck: stop"),
        ("tape_rw", "Deck: rewind"),
        ("tape_ff", "Deck: fast forward"),
        ("tape_speed", "Deck: recording speed (SP/LP/EP)"),
        ("plus_code", "Enter a PLUS+ code"),
        ("plus_cancel", "Cancel a PLUS+ code"),
    ]),
]


def _mappable(action: str) -> bool:
    """Whether an action name can be bound to a key. Everything in ACTIONS,
    plus the digit pseudo-actions dispatch() handles itself."""
    return action in ACTIONS or (
        action.startswith("digit_") and action[6:].isdigit())


def catalogue() -> list:
    """The mappable actions, grouped and labelled, for the key-mapping panels.

    Anything in ACTIONS that _CATALOGUE forgot is appended under "Other"
    rather than dropped — an action with no label is still mappable, and
    silently hiding it is how the panel came to cover eight actions out of
    sixty in the first place."""
    listed = {a for _group, items in _CATALOGUE for a, _label in items}
    out = [{"group": group,
            "actions": [dict({"action": a, "label": label}, **_context_info(a))
                        for a, label in items if _mappable(a)]}
           for group, items in _CATALOGUE]
    missing = [a for a in ACTIONS if a not in listed]
    if missing:
        out.append({"group": "Other",
                    "actions": [{"action": a, "label": a.replace("_", " ").capitalize()}
                                for a in missing]})
    return out

# The teletext subtitles page — typing it doesn't navigate to an actual
# content page (there isn't one), it toggles subtitles over the live
# picture. Special-cased in _fire_digit below rather than added as a real
# page.
#
# 888 is the UK convention, not a universal one, so the number lives in
# config/teletext_config.json ("subtitles_page") — other countries' services
# used different numbers, and US-era captioning was line 21 rather than a
# teletext page at all, which wants no page special-cased. Read per press
# rather than cached at import so an edit through the teletext editor takes
# effect without a restart, matching how every other teletext setting
# behaves (teletext_config's module docstring). A press costs one small
# JSON read, and only on the third digit.
_SUBTITLES_PAGE_FALLBACK = "888"


def _subtitles_page() -> str:
    """The configured subtitles page, or "" if none. Never raises: a remote
    key press must still work if the config file is missing or unreadable,
    so any failure falls back to the historic UK 888."""
    try:
        import teletext_config
        return teletext_config.subtitles_page()
    except Exception:  # noqa: BLE001
        logger.exception("Could not read the teletext subtitles page — using %s",
                         _SUBTITLES_PAGE_FALLBACK)
        return _SUBTITLES_PAGE_FALLBACK

# Number keys map to "digit_0".."digit_9" (see cec_remote/local_remote's
# default key maps) rather than entries in ACTIONS — a teletext page number
# is a real remote's classic "press 3 digits, the page jumps" input, not a
# single fixed action, so it needs to accumulate across presses. Handled by
# dispatch() below rather than fire() directly.
_digit_buffer = ""
_digit_last_time = 0.0
_digit_lock = threading.Lock()
_DIGIT_TIMEOUT = 3.0  # seconds since the last digit before the buffer resets
_DIGIT_WAIT = 1.8     # how long 1 waits for a 2, where there is a channel 12
_DIGIT_LENGTH = 3     # every teletext page number is 3 digits (100-899)


# A teletext page build (ffmpeg-encodes a still to an mp4 — see
# DirectPlayout.show_teletext) can take anywhere from ~2s to ~45s+ depending
# on what else the Pi is doing at that moment (TTS synthesis, enrichment,
# another junction building). The call is fired on a background thread with
# a generous timeout rather than inline on the listener thread — inline, a
# slow build stalls cec_remote/local_remote's read loop for its entire
# duration, missing every key pressed meanwhile (confirmed live: a 44s page
# build blocked the local-remote listener the whole time). Fire-and-forget
# matches how a real remote works anyway — nothing waits for a confirmation.
_CALL_TIMEOUT = 90.0


def _call(method: str, path: str, body: dict, log_label: str, source: str) -> None:
    def _do():
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1{path}",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
                method=method,
            )
            urllib.request.urlopen(req, timeout=_CALL_TIMEOUT)
            logger.info("%s: %s", source, log_label)
        except Exception:  # noqa: BLE001
            logger.exception("%s: %s failed", source, log_label)
    threading.Thread(target=_do, daemon=True).start()


def dispatch(action: str, source: str = "remote") -> bool:
    """The single entry point both input paths call with a decoded action
    name — routes "digit_N" to the teletext page-number accumulator,
    anything else to fire()."""
    if action and action.startswith("digit_") and action[6:].isdigit():
        return _fire_digit(action[6:], source=source)
    return fire(action, source=source)


# While the GUIDE is on screen the arrow-ish keys navigate IT, the way they do
# on any set-top box, instead of retuning the television out from under it. The
# remap lives here rather than in the page so a physical remote's arrow keys
# behave the same — the same reasoning as the number keys in _fire_digit.
_GUIDE_REMAP = {
    # INFO on the guide is about the programme under the cursor, not the one
    # on air behind the guide.
    "info": "epg_info",
    "channel_up": "epg_up",
    "channel_down": "epg_down",
    "teletext_subpage_next": "epg_right",
    "teletext_subpage_prev": "epg_left",
    # Reveal has no meaning on the guide, and the centre key between two
    # arrows is where a hand expects OK — so on the guide it becomes OK. A
    # remote with a real OK key should use `select` instead.
    "teletext_reveal": "epg_select",
    # OK/Select on a physical remote is usually bound to whatever the current
    # screen's "do it" key is; on the guide that is play-this-programme.
    "select": "epg_select",
    # The colour buttons have nothing to follow on the guide (fastext is a
    # teletext idea), so tape mode takes two of them — RED to record, which is
    # the one convention every machine with a timer agreed on, and YELLOW for
    # the shelf. Both are no-ops when tape mode is off.
    "fastext_red": "record",
    "fastext_yellow": "show_tapes",
    # ...and the other two, which had nothing to do here either. GREEN sits
    # beside RED because it belongs to recording — it is the speed switch, set
    # BEFORE you press record, the order a real deck worked in. BLUE keys in a
    # Plus+ code, which is the other way a timer ever got set.
    "fastext_green": "tape_speed",
    "fastext_blue": "plus_code",
    # The SKIP keys scrub the guide's clock instead of seeking a clip. Nothing
    # is playing while the guide is up, so seek_* has nothing to act on there —
    # and moving the window is the thing a hand reaches for on a listings grid.
    # The long pair jumps a whole DAY, which is what makes yesterday and
    # tomorrow reachable without holding a key down: at half an hour a press,
    # 24 hours is forty-eight of them.
    "seek_forward": "epg_later",
    "seek_back": "epg_earlier",
    "seek_forward_long": "epg_day_later",
    "seek_back_long": "epg_day_earlier",
}

# ...and while the SHELF is up the same keys move down it instead. Its own map
# rather than more entries in the guide's, because "up" means a different thing
# on each screen and one map that had to be read alongside a mode flag is how
# the number keys got stuck on teletext page entry.
# While a reminder is asking "switch over?", OK and Back answer it — ahead of
# the guide and the shelf, as it sits on top of both.
_REMINDER_REMAP = {
    "select": "reminder_switch",
    "epg_select": "reminder_switch",
    "teletext_reveal": "reminder_switch",
    "epg_left": "reminder_cancel",
    "teletext_subpage_prev": "reminder_cancel",
    "return_to_schedule": "reminder_cancel",
}

_TAPES_REMAP = {
    "channel_up": "tapes_up",
    "channel_down": "tapes_down",
    "teletext_subpage_next": "tapes_down",
    "teletext_subpage_prev": "tapes_up",
    "teletext_reveal": "tapes_select",
    "select": "tapes_select",
    "epg_up": "tapes_up",
    "epg_down": "tapes_down",
    "epg_select": "tapes_select",
    # BLUE wipes the tape under the cursor, as the shelf's own footer says.
    "fastext_blue": "tapes_wipe",
    # RED on the shelf has nothing to record, so it is left alone rather than
    # doing something surprising to whichever tape happens to be highlighted.
}


def _label_of(action: str) -> str:
    """The catalogue's label for an action, or a readable fallback."""
    for _group, items in _CATALOGUE:
        for a, label in items:
            if a == action:
                return label
    return action.replace("_", " ").capitalize()


def _context_info(action: str) -> dict:
    """What this action BECOMES on each screen, and what reaches it by itself.

    WHY THE PANEL NEEDS THIS: fire() quietly rewrites 19 of these actions
    depending on what is on screen (see _GUIDE_REMAP/_TAPES_REMAP), and 15 rows
    exist only as the far side of that rewrite. Listed flat, as the panel did,
    they look like 64 independent things to bind — so the obvious way to get a
    key that walks the guide is to bind "Guide: up", which then does nothing at
    all on live television. Binding "Channel up" is the right answer and gets
    all three screens from one button, exactly as a set-top box does. The panel
    could not say so because it had no idea the rewrite existed."""
    info: dict = {}
    if action in _GUIDE_REMAP:
        info["on_guide"] = _label_of(_GUIDE_REMAP[action])
    if action in _TAPES_REMAP:
        info["on_shelf"] = _label_of(_TAPES_REMAP[action])
    reached_by = [k for k in set(_GUIDE_REMAP) | set(_TAPES_REMAP)
                  if _GUIDE_REMAP.get(k) == action or _TAPES_REMAP.get(k) == action]
    if reached_by:
        info["auto_from"] = sorted(_label_of(k) for k in reached_by)
    if action.startswith("digit_"):
        # Three-way, and none of it is a remap — _fire_digit decides per press.
        info["note"] = ("part of a PLUS+ code while one is being entered, "
                        "otherwise a teletext page number while text is "
                        "showing, otherwise a channel number")
    return info


_MODE_TIMEOUT = 2.0
_LAST_MODE: Dict[str, Any] = {"m": {}, "at": 0.0}


def _mode() -> Dict[str, Any]:
    """What is on screen, over the loopback boundary this module keeps to.
    An unreachable engine reads as "nothing special up", which leaves every
    key doing its ordinary job."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{os.environ.get('STATION_PORT') or 80}/api/control/mode",
                                    timeout=_MODE_TIMEOUT) as r:
            m = json.loads(r.read().decode()) or {}
        _LAST_MODE.update(m=m, at=time.time())
        return m
    except Exception:  # noqa: BLE001
        # Slow or unreachable: use what was on screen a moment ago rather than
        # hold the key up (the guide/shelf don't vanish on their own in 2 s).
        if time.time() - _LAST_MODE["at"] < 60:
            return dict(_LAST_MODE["m"])
        return {}


def fire(action: str, source: str = "remote") -> bool:
    # One mode read, then route. Both screens are asked about together because
    # they are mutually exclusive and a second HTTP round trip per keypress is
    # latency the guide has already been through the mill over.
    if action in _GUIDE_REMAP or action in _TAPES_REMAP or action in _REMINDER_REMAP:
        mode = _mode()
        if mode.get("reminder") and action in _REMINDER_REMAP:
            action = _REMINDER_REMAP[action]
            logger.debug("%s: a reminder is asking, key means '%s'", source, action)
        elif mode.get("tapes") and action in _TAPES_REMAP:
            action = _TAPES_REMAP[action]
            logger.debug("%s: the shelf is up, key means '%s'", source, action)
        elif mode.get("epg") and action in _GUIDE_REMAP:
            action = _GUIDE_REMAP[action]
            logger.debug("%s: guide is up, key means '%s'", source, action)
    spec = ACTIONS.get(action)
    if not spec:
        return False
    method, path, body = spec
    _call(method, path, body, f"fired action '{action}'", source)
    return True


def _teletext_on() -> bool:
    """Whether a teletext page is on screen right now.

    Over the loopback HTTP boundary like everything else here, rather than
    reaching into the player object: this module is deliberately decoupled from
    DirectPlayout's lifecycle (see the module docstring), and that is what lets
    the remote inputs start, stop and survive a playout restart independently.
    Unreachable engine means "not in text", which is the safe reading — the
    number keys stay channel keys."""
    return bool(_mode().get("teletext"))


def _fire_channel_digit(digit: str, source: str = "remote") -> bool:
    """A number key OUTSIDE teletext picks a CHANNEL, the way it does on any
    television.

    Switches immediately when the digit can only mean one channel, and waits
    out the buffer window when it is a PREFIX of a longer number — so "2" is
    instant on a station with channels 1 and 2, while adding channel 21 makes
    "2" wait to see whether a "1" follows. Anything that matches nothing at all
    is ignored rather than guessed at."""
    global _digit_buffer, _digit_last_time
    with _digit_lock:
        now = time.time()
        if now - _digit_last_time > _DIGIT_TIMEOUT:
            _digit_buffer = ""
        _digit_buffer += digit
        _digit_last_time = now
        typed = _digit_buffer
    try:
        import channel_share
        numbers = [c["number"] for c in channel_share.dials()]
    except Exception:  # noqa: BLE001
        numbers = []
    exact = int(typed) if typed.isdigit() and int(typed) in numbers else None
    longer = any(str(n).startswith(typed) and str(n) != typed for n in numbers)
    if exact is not None and not longer:
        with _digit_lock:
            _digit_buffer = ""
        _call("POST", "/api/channels/switch", {"number": exact},
              f"channel {exact}", source)
        return True
    if longer:
        logger.debug("%s: channel digit '%s' (buffer=%s, waiting)", source, digit, typed)
        if exact is not None:                   # 1, where there is a 12 too: it is 1 if nothing follows
            def nothing_followed():
                global _digit_buffer
                with _digit_lock:
                    if _digit_buffer != typed or _digit_last_time != now:
                        return
                    _digit_buffer = ""
                _call("POST", "/api/channels/switch", {"number": exact}, f"channel {exact}", source)
            t = threading.Timer(_DIGIT_WAIT, nothing_followed)
            t.daemon = True
            t.start()
        return True
    logger.info("%s: no channel %s", source, typed)
    with _digit_lock:
        _digit_buffer = ""
    return True


def _fire_digit(digit: str, source: str = "remote") -> bool:
    """Accumulate teletext page digits. Once _DIGIT_LENGTH have arrived
    (or the buffer was stale and gets restarted by this digit), cut to that
    page — no separate "enter"/"go" key needed, matching how a real
    teletext remote behaves.

    Only while TEXT IS ON SCREEN. Off it, a number key means a channel, the way
    it does on any television — see _fire_channel_digit.

    ...and while a PLUS+ code is being keyed in, it means neither: the digits
    are the code. That mode is short-lived and the viewer started it with a
    deliberate press, so it takes the keys ahead of both — exactly like the
    machine, where the code went in on the same keypad and nothing else
    happened until it was finished or given up on."""
    if _mode().get("plus_entry"):
        _call("POST", "/api/control/plus", {"action": "digit", "digit": digit},
              f"PLUS+ digit '{digit}'", source)
        return True
    if not _teletext_on():
        return _fire_channel_digit(digit, source=source)
    global _digit_buffer, _digit_last_time
    with _digit_lock:
        now = time.time()
        if now - _digit_last_time > _DIGIT_TIMEOUT:
            _digit_buffer = ""
        _digit_buffer += digit
        _digit_last_time = now
        typed = _digit_buffer
        if len(_digit_buffer) < _DIGIT_LENGTH:
            logger.debug("%s: teletext digit '%s' (buffer=%s)", source, digit, _digit_buffer)
        else:
            _digit_buffer = ""
    # Show what has been typed, top left, as a real set did ("P2--", "P20-",
    # then "P201" while the page is fetched). The page itself clears it.
    _call("POST", "/api/control/teletext/entry", {"digits": typed},
          f"teletext entry '{typed}'", source)
    if len(typed) < _DIGIT_LENGTH:
        return True
    page = typed
    subs_page = _subtitles_page()
    if subs_page and page == subs_page:
        # Real UK teletext 888 isn't a silent subtitle toggle that leaves you
        # sitting on a full-page text screen — it drops you straight back to
        # the TV picture with subtitles now showing (2026-07-25, user-
        # corrected). return_to_schedule is a harmless no-op (logs, doesn't
        # raise) if teletext wasn't showing in the first place — e.g. 888
        # typed directly as a subtitle shortcut without ever opening teletext.
        _call("POST", "/api/control/teletext/entry", {"digits": ""}, "teletext entry cleared", source)
        fire("return_to_schedule", source=source)
        return fire("toggle_subtitles", source=source)
    try:
        page_num = int(page)
    except ValueError:
        return False
    _call("POST", "/api/control/teletext", {"page": page_num}, f"teletext page {page_num}", source)
    return True



# --------------------------------------------------------------------------
# Typing into the guide search from a handset with a keyboard (2026-12-02).
# Letters typed while the GUIDE is up build a search, shown on screen as you
# go; it runs 3 s after the last key, or at once on Enter. Backspace and
# Enter only take this meaning while something is being typed, so they keep
# their mapped jobs the rest of the time.
_TYPED = {"buf": "", "timer": None}
_TYPE_LOCK = threading.Lock()
_SEARCH_DELAY = 3.0       # handset keyboards are typed slowly; Enter searches at once


def _post_quiet(path: str, body: dict) -> None:
    def _do():
        try:
            req = urllib.request.Request(f"http://127.0.0.1{path}", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=_CALL_TIMEOUT).read()
        except Exception:  # noqa: BLE001
            logger.debug("guide typing: %s failed", path, exc_info=True)
    threading.Thread(target=_do, daemon=True).start()


def _letter(name: str):
    if name == "KEY_SPACE":
        return " "
    if name.startswith("KEY_") and len(name) == 5 and name[4].isalpha():
        return name[4].lower()
    return None


def _search_now(source: str) -> None:
    with _TYPE_LOCK:
        q = _TYPED["buf"].strip()
        _TYPED["buf"] = ""
        if _TYPED["timer"]:
            _TYPED["timer"].cancel()
            _TYPED["timer"] = None
    if q:
        logger.info("%s: guide search %r", source, q)
        _post_quiet("/api/epg/search", {"q": q})


def _arm(source: str) -> None:
    with _TYPE_LOCK:
        if _TYPED["timer"]:
            _TYPED["timer"].cancel()
        t = threading.Timer(_SEARCH_DELAY, _search_now, args=(source,))
        t.daemon = True
        _TYPED["timer"] = t
        t.start()


def type_key(names, source: str = "remote") -> bool:
    """Consume a key as guide-search typing. True if it was consumed."""
    names = list(names or [])
    name = names[0] if names else ""
    ch = next((c for c in (_letter(n) for n in names) if c), None)
    with _TYPE_LOCK:
        typing = bool(_TYPED["buf"])
    if ch is None:
        if not typing:
            return False
        if name == "KEY_BACKSPACE":
            with _TYPE_LOCK:
                _TYPED["buf"] = _TYPED["buf"][:-1]
                buf = _TYPED["buf"]
            _post_quiet("/api/epg/typing", {"text": buf})
            if buf:
                _arm(source)
            return True
        if name in ("KEY_ENTER", "KEY_KPENTER"):
            _search_now(source)
            return True
        if name == "KEY_ESC":
            with _TYPE_LOCK:
                _TYPED["buf"] = ""
            _post_quiet("/api/epg/typing", {"text": ""})
            return True
        return False
    if not typing and not _mode().get("epg"):
        return False                     # letters only type while the guide is up
    with _TYPE_LOCK:
        _TYPED["buf"] = (_TYPED["buf"] + ch)[:40]
        buf = _TYPED["buf"]
    _post_quiet("/api/epg/typing", {"text": buf})
    _arm(source)
    return True
