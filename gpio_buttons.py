"""Push buttons wired to a Raspberry Pi's pins: volume, channel and standby on the
front of a television somebody has built.

Each goes between one GPIO pin and ground. The pin is held high by the Pi's own
resistor, so nothing else is needed, and pressing the button takes it low. A press
is the same as that action on any other remote (remote_actions.dispatch), so
"channel up" also moves up the guide while the guide is open.

It asks Linux for the pins itself, through /dev/gpiochipN (the "v2" interface of
linux/gpio.h, in every kernel since 5.10), and needs no library. That is the same on a Pi 4 and a
Pi 5, whose pins are on different chips. The user has to be in the `gpio` group,
as the first user of Raspberry Pi OS is. Anywhere without such pins it does nothing.

config/gpio_buttons.json: {"enabled": false, "buttons": [{"action": "volume_up", "pin": 5}, ...]},
where a pin is its GPIO number.
"""
from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import queue
import select
import struct
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import remote_actions

logger = logging.getLogger("gpio_buttons")

CONFIG_PATH = Path("config/gpio_buttons.json")
CHIPS = Path("/dev")

# GPIO number: where it is on the 40-pin header. 0 and 1 belong to add-on boards.
PINS = {2: 3, 3: 5, 4: 7, 5: 29, 6: 31, 7: 26, 8: 24, 9: 21, 10: 19, 11: 23, 12: 32, 13: 33, 14: 8, 15: 10, 16: 36,
        17: 11, 18: 12, 19: 35, 20: 38, 21: 40, 22: 15, 23: 16, 24: 18, 25: 22, 26: 37, 27: 13}
CONSOLE = (14, 15)          # the Pi's own serial console, where that is on: never tried when looking for a button
# Five beside one another at the end of the header, with a ground (pin 39) next to them,
# and nothing else that commonly wants them.
USUAL = [{"action": "volume_up", "pin": 5}, {"action": "volume_down", "pin": 6}, {"action": "channel_up", "pin": 13},
         {"action": "channel_down", "pin": 19}, {"action": "standby_toggle", "pin": 26}]
HELD = {"volume_up", "volume_down"}     # these go on for as long as the button is held
FIRST, AGAIN, MOST = 0.5, 0.2, 12.0     # seconds: until a held one repeats, between repeats, and then it must be stuck
SETTLE = 20_000                         # microseconds a button's contacts are given to stop bouncing
STALE = 4.0                             # a press the station could not get to in this long is forgotten


# ------------------------------------------------------------ linux/gpio.h, v2
def _iowr(nr: int, size: int, way: int = 3) -> int:
    return (way << 30) | (size << 16) | (0xB4 << 8) | nr


_CHIPINFO, _LINEINFO, _GETLINE = _iowr(0x01, 68, 2), _iowr(0x05, 256), _iowr(0x07, 592)
_USED, _ACTIVE_LOW, _INPUT, _RISING, _FALLING, _PULL_UP = 1, 1 << 1, 1 << 2, 1 << 4, 1 << 5, 1 << 8
_EVENT = struct.Struct("=QIIII24x")     # when, 1 pressed or 2 let go, which line, and two counts
_DEBOUNCE = 3
NAME = "tv-button"


def _text(b: bytes) -> str:
    return b.split(b"\0", 1)[0].decode("utf-8", "replace")


def _chip() -> Optional[str]:
    """The chip the header's pins are on, or None where there isn't one."""
    for p in sorted(CHIPS.glob("gpiochip*")):
        try:
            fd = os.open(p, os.O_RDWR | os.O_CLOEXEC)
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EPERM):
                raise PermissionError(p) from e
            continue
        try:
            buf = bytearray(68)
            fcntl.ioctl(fd, _CHIPINFO, buf)
            if _text(buf[32:64]).startswith(("pinctrl-bcm2", "pinctrl-rp1")) and struct.unpack_from("=I", buf, 64)[0] >= 28:
                return str(p)
        except OSError:
            continue
        finally:
            os.close(fd)
    return None


def _used_by(fd: int, pin: int) -> str:
    """What has the pin already, or "" if it is free."""
    buf = bytearray(256)
    struct.pack_into("=I", buf, 64, pin)
    fcntl.ioctl(fd, _LINEINFO, buf)
    return (_text(buf[32:64]) or "something else") if struct.unpack_from("=Q", buf, 72)[0] & _USED else ""


def _watch(fd: int, pin: int) -> int:
    """Have the pin, held high, and say when it goes low and when it stops. A file to read events from."""
    req = bytearray(592)
    struct.pack_into("=I", req, 0, pin)
    req[256:256 + len(NAME)] = NAME.encode()
    struct.pack_into("=QI", req, 288, _INPUT | _ACTIVE_LOW | _PULL_UP | _RISING | _FALLING, 1)
    struct.pack_into("=IIQQ", req, 320, _DEBOUNCE, 0, SETTLE, 1)
    struct.pack_into("=I", req, 560, 1)
    fcntl.ioctl(fd, _GETLINE, req)
    return struct.unpack_from("=i", req, 588)[0]


def _events(fd: int) -> List[bool]:
    """What has happened to a pin since it was last asked: True for pressed, False for let go."""
    data = os.read(fd, _EVENT.size * 16)
    return [_EVENT.unpack_from(data, i)[1] == 1 for i in range(0, len(data) - _EVENT.size + 1, _EVENT.size)]


# ------------------------------------------------------------------- settings
def load() -> Dict[str, Any]:
    try:
        raw = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    try:
        buttons = _tidy(raw["buttons"]) if "buttons" in raw else [dict(b) for b in USUAL]
    except ValueError:
        buttons = []
    return {"enabled": bool(raw.get("enabled")), "buttons": buttons}


def _tidy(asked: Any) -> List[Dict[str, Any]]:
    """The buttons asked for. ValueError says what will not do."""
    out: List[Dict[str, Any]] = []
    for b in asked if isinstance(asked, list) else []:
        action, pin = (b.get("action"), b.get("pin")) if isinstance(b, dict) else (None, None)
        if not isinstance(action, str) or not remote_actions._mappable(action):
            raise ValueError("Choose what each button does.")
        if isinstance(pin, bool) or not isinstance(pin, int) or pin not in PINS:
            raise ValueError("Choose a pin for each button.")
        if any(o["pin"] == pin for o in out):
            raise ValueError(f"Two buttons are on pin {PINS[pin]}.")
        out.append({"action": action, "pin": pin})
    return out


def save(asked: Dict[str, Any]) -> Dict[str, Any]:
    new = load()
    if "buttons" in asked:
        new["buttons"] = _tidy(asked["buttons"])
    if "enabled" in asked:
        new["enabled"] = bool(asked["enabled"])
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(new, indent=2))
    tmp.replace(CONFIG_PATH)
    _again()
    return new


# ------------------------------------------------------------------ listening
_thread: Optional[threading.Thread] = None
_stop = threading.Event()
_finding = threading.Event()                # somebody is being asked to press a button: nothing is done with it
_let_go = threading.Event()                 # and the pins have been put down for that
_one_at_a_time = threading.Lock()
_wake_r, _wake_w = os.pipe()
os.set_blocking(_wake_r, False)
os.set_blocking(_wake_w, False)
_problems: Dict[int, str] = {}              # by pin: why it isn't being listened to
_trouble = ""                               # or why none is
_last: Optional[Dict[str, Any]] = None
_presses: "queue.Queue" = queue.Queue(maxsize=16)


def _again() -> None:
    """The listener is to look at the settings once more, now."""
    try:
        os.write(_wake_w, b".")
    except BlockingIOError:
        pass


def _do() -> None:
    """Presses, one after another: the station can take a moment over one, and the pins must not wait for it."""
    while True:
        action, at = _presses.get()
        if time.monotonic() - at > STALE:
            continue
        try:
            remote_actions.dispatch(action, source="Button")
        except Exception:  # noqa: BLE001
            logger.exception("Button: %s failed", action)


def _pressed(action: str, pin: int, held: bool = False) -> None:
    global _last
    _last = {"action": action, "pin": pin, "at": time.time()}
    if held and not _presses.empty():
        return                                  # the station is behind: no more on top
    try:
        _presses.put_nowait((action, time.monotonic()))
    except queue.Full:
        pass


def _session(chip: str, buttons: List[Dict[str, Any]]) -> None:
    """Listen until the settings change."""
    have: Dict[int, Dict[str, Any]] = {}
    down: Dict[int, List[float]] = {}           # by file: when it was pressed, and when it is next to repeat
    _problems.clear()
    fd = os.open(chip, os.O_RDWR | os.O_CLOEXEC)
    try:
        for b in buttons:
            try:
                have[_watch(fd, b["pin"])] = b
            except OSError as e:
                _problems[b["pin"]] = (f"Pin {PINS[b['pin']]} is used by something else on this Pi. Choose another."
                                       if e.errno == errno.EBUSY else f"Pin {PINS[b['pin']]} could not be used: {e.strerror}.")
                logger.warning("Buttons: %s", _problems[b["pin"]])
    finally:
        os.close(fd)
    logger.info("Buttons: listening to %s", ", ".join(f"pin {PINS[b['pin']]} ({b['action']})" for b in have.values()) or "none")
    try:
        while not _stop.is_set():
            soon = min((d[1] for d in down.values()), default=None)
            ready, _, _ = select.select([_wake_r, *have], [], [], None if soon is None else max(0.0, soon - time.monotonic()))
            if _wake_r in ready:
                return
            now = time.monotonic()
            for f in ready:
                b = have[f]
                for press in _events(f):
                    if not press:
                        down.pop(f, None)
                        continue
                    logger.info("Button: pin %d -> %s", PINS[b["pin"]], b["action"])
                    _pressed(b["action"], b["pin"])
                    if b["action"] in HELD:
                        down[f] = [now, now + FIRST]
            for f, (since, due) in list(down.items()):
                if now >= due:
                    if now - since > MOST:
                        down.pop(f)
                        continue
                    _pressed(have[f]["action"], have[f]["pin"], held=True)
                    down[f][1] = now + AGAIN
    finally:
        for f in have:
            os.close(f)


def _loop() -> None:
    global _trouble
    while not _stop.is_set():
        try:
            while os.read(_wake_r, 64):
                pass
        except BlockingIOError:
            pass
        wait: Optional[float] = None
        try:
            cfg = load()
            if _finding.is_set():
                _let_go.set()
            elif cfg["enabled"] and cfg["buttons"]:
                chip = _chip()
                _trouble = "" if chip else "This computer has no Raspberry Pi pins."
                if chip:
                    _session(chip, cfg["buttons"])
                    continue
            else:
                _trouble = ""
                _problems.clear()
        except PermissionError:
            _trouble, wait = NOT_ALLOWED, 60.0
        except Exception:  # noqa: BLE001
            logger.exception("Buttons: stopped listening")
            _trouble, wait = "Something went wrong. It will try again in a minute.", 60.0
        select.select([_wake_r], [], [], wait)


NOT_ALLOWED = "The station isn't allowed to use the pins. Add its user to the gpio group, then restart the Pi: sudo usermod -aG gpio $USER"


def start() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    threading.Thread(target=_do, daemon=True, name="buttons-do").start()
    _thread = threading.Thread(target=_loop, daemon=True, name="buttons")
    _thread.start()


def find(secs: float = 10.0) -> Optional[int]:
    """Which pin the next button pressed is on, or None if none is. Every free pin is listened
    to, each only as an input. ValueError says why it can't be done."""
    with _one_at_a_time:
        try:
            chip = _chip()
        except PermissionError:
            raise ValueError(NOT_ALLOWED)
        if not chip:
            raise ValueError("This computer has no Raspberry Pi pins.")
        listening = _thread is not None and _thread.is_alive()
        _let_go.clear()
        _finding.set()
        _again()
        have: Dict[int, int] = {}
        try:
            if listening:
                _let_go.wait(2)
            fd = os.open(chip, os.O_RDWR | os.O_CLOEXEC)
            try:
                for pin in PINS:
                    try:
                        if pin not in CONSOLE and not _used_by(fd, pin):
                            have[_watch(fd, pin)] = pin
                    except OSError:
                        continue
            finally:
                os.close(fd)
            time.sleep(0.1)                     # a pin rising as it is first held high is nobody's press
            for f in select.select(list(have), [], [], 0)[0]:
                _events(f)
            end = time.monotonic() + secs
            while have and time.monotonic() < end:
                for f in select.select(list(have), [], [], max(0.0, end - time.monotonic()))[0]:
                    if True in _events(f):
                        return have[f]
            return None
        finally:
            for f in have:
                os.close(f)
            _finding.clear()
            _again()


def status() -> Dict[str, Any]:
    cfg, chip, trouble, used = load(), None, _trouble, {}
    try:
        chip = _chip()
    except PermissionError:
        chip, trouble = "", NOT_ALLOWED
    if chip:
        try:
            fd = os.open(chip, os.O_RDWR | os.O_CLOEXEC)
            try:
                used = {p: w for p in PINS for w in (_used_by(fd, p),) if w and w != NAME}
            finally:
                os.close(fd)
        except OSError:
            pass
    return {**cfg, "here": chip is not None, "trouble": trouble if cfg["enabled"] or chip == "" else "",
            "problems": [{"pin": p, "text": t} for p, t in _problems.items()] if cfg["enabled"] else [],
            "pins": [{"pin": p, "at": at, "used": used.get(p, "")} for p, at in sorted(PINS.items(), key=lambda x: x[1])],
            "usual": USUAL, "catalogue": remote_actions.catalogue(),
            "last": {**_last, "at": PINS[_last["pin"]], "label": remote_actions._label_of(_last["action"]), "ago": round(time.time() - _last["at"], 1)} if _last else None}
