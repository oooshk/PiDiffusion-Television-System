"""HDMI-CEC remote control: lets the TV's own remote drive playout actions
(toggle subtitles, show teletext, return to schedule, ...) over the CEC
bus baked into the same HDMI cable already carrying picture and sound — no
extra hardware, no IR receiver.

WHY: every other control surface (web UI, SSH) needs a phone/laptop. A
viewer holding the TV's own remote currently has no way to touch the
station at all.

HOW: the Pi's vc4_hdmi driver exposes CEC as normal /dev/cecN character
devices — no libcec/python-cec dependency needed, just v4l-utils' `cec-ctl`
(already installed on the Pi). This claims a logical address as a Playback
Device on the connected adapter, then runs `cec-ctl --monitor` (needs
CAP_NET_ADMIN — granted to the tvstation service via systemd
AmbientCapabilities, same mechanism already used for binding port 80),
scanning its output for "User Control Pressed" (CEC opcode 0x44) lines and
dispatching the configured action for that key's decoded ui-cmd name via
remote_actions.fire() — the same dispatch local_remote.py (a Bluetooth/USB/
IR remote or keyboard plugged straight into the Pi) uses for its own key
events, so both input paths share one action list.

CAVEAT (2026-07-25, verified against a real Panasonic VIERA TV): CEC
"Remote Control Passthrough" — forwarding actual remote key presses to a
connected device — is a separate, much less consistently implemented CEC
feature from basic linking (power sync etc.), and several TVs (confirmed:
Panasonic VIERA Link) only extend it to their own certified accessories.
The transport can be fully alive (the TV acknowledges/replies to messages
from the Pi) while still never sending a single User Control Pressed
message. If this never fires despite `running: true` in /api/cec, that's
very likely this TV's CEC implementation, not a bug here — local_remote.py
is the fallback path that works regardless of TV cooperation.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
from pathlib import Path
from typing import Optional

import remote_actions

logger = logging.getLogger("cec_remote")

_CONFIG_PATH = Path("config/cec_config.json")

# Standard CEC UI Command Code names (as cec-ctl decodes them) mapped to an
# action from remote_actions.ACTIONS. "sub-picture" (0x51) is the actual
# standard code a TV's dedicated Subtitle/CC button sends; there's no
# literal "teletext" code in the CEC spec, so the EPG/Guide button (0x53) —
# present on most remotes — stands in for it (toggles on/off, see
# DirectPlayout.toggle_teletext). The four colour buttons are real fastext
# navigation (quiz answers etc.) while teletext is showing, so they're NOT
# used for returning to schedule — "back" (0x0d) is the plain "go back"
# button most remotes have, used for that instead. Overridable via /api/cec.
_DEFAULT_KEY_MAP = {
    "sub-picture": "toggle_subtitles",
    "electronic-program-guide": "show_teletext",
    "back": "return_to_schedule",
    # INFO: the CEC code a TV remote's "i"/Display button sends. What is on,
    # how far through, and what it is about — a toggle, see
    # DirectPlayout.show_info.
    "display-information": "info",
    "f2-red": "fastext_red",
    "f3-green": "fastext_green",
    "f4-yellow": "fastext_yellow",
    "f1-blue": "fastext_blue",
    # Manual subpage flip (multi-part pages also auto-rotate on a timer —
    # see DirectPlayout.show_teletext) — page-up/page-down are the standard
    # CEC codes most remotes' dedicated page +/- buttons send.
    "page-up": "teletext_subpage_next",
    "page-down": "teletext_subpage_prev",
    # Standard CEC number-key codes — a real remote's numeric keypad, so a
    # teletext page number (e.g. 300 for news) can actually be typed once
    # teletext is showing, not just toggled on/off at a fixed page. Handled
    # by remote_actions.dispatch's digit accumulator, not a fixed action.
    # The subtitles page is special-cased there too — 888 by UK convention,
    # but set by config/teletext_config.json's "subtitles_page" since other
    # countries used other numbers — and toggles subtitles rather than
    # navigating anywhere.
    "number-0-or-number-10": "digit_0",
    "number-1": "digit_1",
    "number-2": "digit_2",
    "number-3": "digit_3",
    "number-4": "digit_4",
    "number-5": "digit_5",
    "number-6": "digit_6",
    "number-7": "digit_7",
    "number-8": "digit_8",
    "number-9": "digit_9",
}

_DEFAULT_CONFIG = {
    "enabled": False,
    "device": "/dev/cec1",
    "key_map": _DEFAULT_KEY_MAP,
}

_UI_COMMAND_RE = re.compile(r"ui-cmd\s*[:=]?\s*['\"]?([a-zA-Z0-9_-]+)", re.IGNORECASE)

_stop = threading.Event()
_thread: Optional[threading.Thread] = None
# The last ui-cmd seen on the bus (mapped or not) + when, so the settings
# panel can show "yes, key presses ARE arriving" even before a mapping is
# set up — the main diagnostic signal for the "is this TV's CEC even
# forwarding keys at all" question the Panasonic case above raises.
_last_seen: Optional[str] = None


def _load_config() -> dict:
    try:
        cfg = json.loads(_CONFIG_PATH.read_text())
    except Exception:  # noqa: BLE001
        cfg = {}
    merged = dict(_DEFAULT_CONFIG)
    merged.update({k: v for k, v in cfg.items() if k != "key_map"})
    merged["key_map"] = {**_DEFAULT_KEY_MAP, **(cfg.get("key_map") or {})}
    return merged


def save_config(patch: dict) -> dict:
    cfg = _load_config()
    if "key_map" in patch:
        # The settings panel only edits the 3 "named" action mappings
        # (subtitle/teletext/return) — replace just THOSE entries so the
        # digit_0.._digit_9 number-key mappings (and any other custom ones)
        # survive a save instead of being wiped by a patch that never
        # mentioned them.
        managed_actions = set(patch["key_map"].values())
        keep = {k: v for k, v in cfg["key_map"].items() if v not in managed_actions}
        cfg["key_map"] = {**keep, **patch["key_map"]}
    for k in ("enabled", "device"):
        if k in patch:
            cfg[k] = patch[k]
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    return status()


def status() -> dict:
    cfg = _load_config()
    return {
        "enabled": cfg["enabled"],
        "device": cfg["device"],
        "key_map": cfg["key_map"],
        "actions": list(remote_actions.ACTIONS),
        "running": _thread is not None and _thread.is_alive(),
        "last_seen": _last_seen,
    }


def _claim_and_monitor(device: str) -> None:
    """One cec-ctl --monitor session: claims a Playback logical address on
    `device`, then blocks reading its stdout for User Control Pressed lines
    until the process exits or _stop is set — which can be indefinitely, well
    past any config edit the settings panel makes meanwhile. So the key map
    (and enabled flag) are re-read fresh on every line here, NOT captured
    once at the top — a mapping saved from the UI must take effect on the
    very next key press, not only once this session happens to end (TV
    standby, cec-ctl crash, or a full service restart)."""
    global _last_seen
    cmd = ["cec-ctl", "-d", device, "--playback", "--monitor"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    last_ui_cmd: Optional[str] = None
    try:
        while not _stop.is_set():
            line = proc.stdout.readline()
            if not line:
                break
            cfg = _load_config()
            if not cfg.get("enabled"):
                logger.info("CEC remote: disabled — stopping this session")
                return
            if "UI_COMMAND" not in line and "user-control-pressed" not in line.lower():
                continue
            logger.debug("CEC raw: %s", line.rstrip())
            m = _UI_COMMAND_RE.search(line)
            if not m:
                continue
            ui_cmd = m.group(1).lower()
            _last_seen = ui_cmd
            # cec-ctl's monitor prints each message once per press (not a
            # held-key repeat stream), but be defensive against duplicate
            # lines for the exact same key in a row rather than double-firing.
            if ui_cmd == last_ui_cmd:
                continue
            last_ui_cmd = ui_cmd
            action = (cfg.get("key_map") or _DEFAULT_KEY_MAP).get(ui_cmd)
            if action:
                remote_actions.dispatch(action, source="CEC remote")
            else:
                logger.debug("CEC remote: no action mapped for '%s'", ui_cmd)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def _loop() -> None:
    logger.info("CEC remote listener thread started")
    while not _stop.is_set():
        cfg = _load_config()
        if not cfg.get("enabled"):
            if _stop.wait(30):
                return
            continue
        device = cfg.get("device") or "/dev/cec1"
        if not Path(device).exists():
            logger.warning("CEC remote: %s not found — retrying in 30s", device)
            if _stop.wait(30):
                return
            continue
        try:
            _claim_and_monitor(device)
        except FileNotFoundError:
            logger.error("CEC remote: cec-ctl not installed (apt install v4l-utils) — giving up")
            return
        except Exception:  # noqa: BLE001
            logger.exception("CEC remote: monitor session crashed")
        if _stop.wait(5):
            return  # brief backoff before reclaiming (TV standby, cec-ctl crash, etc.)


def start() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
