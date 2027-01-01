"""Bluetooth pairing for the local remote — scan for handsets, pair/trust/
connect one, and forget one, from the Local Remote Settings panel.

WHY: local_remote.py listens to an input device that is ALREADY there
(/dev/input/eventN). Getting a Bluetooth handset as far as being one of those
meant an ssh session and bluetoothctl by hand — no use at all when the remote
IS the thing you were going to drive the station with, and invisible from the
UI when it goes wrong. Live 2026-11-20: the adapter had been rfkill
soft-blocked and /var/lib/bluetooth emptied since a June re-image, and
local_remote spent ~90,000 log lines over four weeks hunting for an
/dev/input/event5 that had not existed since. The settings panel showed an
empty device dropdown and said nothing about why.

HOW: bluetoothctl, not a new dependency. The D-Bus policy on this box
(/usr/share/dbus-1/system.d/bluetooth.conf, `policy context="default"`)
already allows any local user to talk to org.bluez, so scan/pair/trust/connect
all work as the `pi` user the service runs as — no sudo, no new capability,
unlike CEC's CAP_NET_ADMIN. rfkill is the ONE exception: unblocking the radio
needs root, so this module REPORTS a soft block (with the command to fix it)
rather than trying and failing silently.

Discovery runs on a background thread, not the request thread. A scan is 15-30
seconds of wall clock, and /api/local-remote is an on-air endpoint — blocking a
Flask worker that long on a playout box is not acceptable just to populate a
dropdown. The UI starts a scan, then polls for results while it runs."""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
from typing import Optional

logger = logging.getLogger("bluetooth_remote")

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# How long a scan runs when the UI doesn't say. Long enough for a handset that
# advertises on a slow duty cycle to be seen at least once, short enough that
# the operator doesn't think it has hung.
_DEFAULT_SCAN_SECONDS = 20
_MAX_SCAN_SECONDS = 60

# Bluetooth "major device class" for peripherals (keyboards, mice, remotes) —
# bits 8..12 of the 24-bit class. A handset that reports a class at all reports
# this one; BLE-only handsets report an Appearance or the HID UUID instead, so
# all three are checked, see _is_input_like.
_CLASS_MAJOR_PERIPHERAL = 0x05

# HID service UUID. The thing that actually makes a device able to send key
# presses, and so the most reliable "this is a remote" signal of the three.
_UUID_HID = "00001812"

_INPUT_ICONS = ("input-keyboard", "input-mouse", "input-gaming",
                "input-tablet", "input-remote")

# Background-scan state. Guarded by _lock because the request thread reads it
# while the scan thread writes it.
_lock = threading.Lock()
_scan_thread: Optional[threading.Thread] = None
_scan_until: float = 0.0
_scan_error: Optional[str] = None


def _strip(text: str) -> str:
    return _ANSI.sub("", text or "")


def _run(args: list, timeout: float = 15.0) -> tuple:
    """Run a bluetoothctl/rfkill command. Returns (ok, stripped output).

    Never raises: every caller here is serving a settings panel, where "the
    adapter said no" has to come back as a message rather than a 500."""
    if not shutil.which(args[0]):
        return False, f"{args[0]} is not installed on this system"
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"{args[0]} timed out after {timeout:.0f}s"
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    out = _strip((p.stdout or "") + (p.stderr or ""))
    return p.returncode == 0, out.strip()


def _bt(*args: str, timeout: float = 15.0) -> tuple:
    return _run(["bluetoothctl", *args], timeout=timeout)


def _rfkill_soft_blocked() -> Optional[bool]:
    """True if the Bluetooth radio is soft-blocked, None if we can't tell.

    This is checked separately from bluetoothd's own state because a soft block
    presents as a near-silent failure: `Powered: no`, `PowerState: off-blocked`,
    and bluetoothd logging nothing but "Failed to set mode: Failed (0x03)" into
    the journal. Powering on simply does not take, and the panel needs to say
    why rather than show an empty list."""
    ok, out = _run(["rfkill", "list", "bluetooth"], timeout=5.0)
    if not ok and "not installed" in out:
        return None
    for line in out.splitlines():
        line = line.strip().lower()
        if line.startswith("soft blocked:"):
            return line.endswith("yes")
    return None


def _parse_show(out: str) -> dict:
    """bluetoothctl show / info output -> a flat dict of its `Key: value`
    lines, plus every UUID line collected into a list (a device has many, and
    one `UUID:` key would keep only the last)."""
    fields: dict = {}
    uuids: list = []
    for raw in out.splitlines():
        line = raw.strip()
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if key == "UUID":
            uuids.append(value)
        elif key and key not in fields:
            fields[key] = value
    fields["_uuids"] = uuids
    return fields


def _yes(fields: dict, key: str) -> bool:
    return (fields.get(key) or "").strip().lower() == "yes"


def _class_int(fields: dict) -> int:
    """The numeric device class from a `Class: 0x002e410c (3031308)` line."""
    raw = (fields.get("Class") or "").strip()
    m = re.search(r"0x([0-9a-fA-F]+)", raw)
    if m:
        try:
            return int(m.group(1), 16)
        except ValueError:
            return 0
    return 0


def _is_input_like(fields: dict) -> bool:
    """Whether this device looks like something that can send key presses.

    Three independent signals, because handsets disagree about which they
    advertise: a classic remote reports the peripheral device class, a BLE one
    reports an Appearance and/or the HID service UUID, and plenty report an
    icon once bluez has resolved them. Any one is enough — this only drives a
    "likely your remote" hint in the panel, so a false positive costs the
    operator nothing and a false negative hides the device they came for."""
    icon = (fields.get("Icon") or "").strip().lower()
    if icon in _INPUT_ICONS:
        return True
    if any(u.lower().startswith(_UUID_HID) for u in fields.get("_uuids") or []):
        return True
    cls = _class_int(fields)
    if cls and ((cls >> 8) & 0x1F) == _CLASS_MAJOR_PERIPHERAL:
        return True
    # BLE appearance: 0x03C0..0x03C4 is the HID range (keyboard, mouse, remote).
    m = re.search(r"0x([0-9a-fA-F]+)", (fields.get("Appearance") or ""))
    if m:
        try:
            if 0x03C0 <= int(m.group(1), 16) <= 0x03C4:
                return True
        except ValueError:
            pass
    return False


def adapter_status() -> dict:
    """The state of the Pi's own Bluetooth adapter, and whether anything is
    standing in the way of pairing."""
    blocked = _rfkill_soft_blocked()
    ok, out = _bt("show", timeout=8.0)
    fields = _parse_show(out) if ok else {}
    address = ""
    m = re.search(r"Controller ([0-9A-F:]{17})", out or "", re.I)
    if m:
        address = m.group(1)
    present = bool(address)
    problem = None
    if blocked:
        problem = ("The Pi's Bluetooth radio is blocked, so it cannot scan or "
                   "pair. Unblock it from a terminal with: "
                   "sudo rfkill unblock bluetooth")
    elif not present:
        problem = ("No Bluetooth adapter found. Check that the bluetooth "
                   "service is running: systemctl status bluetooth")
    elif not _yes(fields, "Powered"):
        problem = ("The Bluetooth adapter is powered off. Try Scan — that "
                   "powers it on — or check: systemctl status bluetooth")
    return {
        "present": present,
        "address": address,
        "name": fields.get("Name") or fields.get("Alias") or "",
        "powered": _yes(fields, "Powered"),
        "discovering": _yes(fields, "Discovering"),
        "soft_blocked": bool(blocked),
        "problem": problem,
    }


def _device_info(mac: str) -> dict:
    ok, out = _bt("info", mac, timeout=8.0)
    if not ok and "not available" in (out or "").lower():
        return {}
    fields = _parse_show(out)
    name = fields.get("Name") or fields.get("Alias") or ""
    return {
        "mac": mac,
        # A device bluez has not resolved a name for shows as its MAC with
        # dashes. That is noise in a list the operator is scanning by eye, so
        # it comes back as an empty name and the UI says "(unnamed)".
        "name": "" if name.replace("-", ":").upper() == mac.upper() else name,
        "paired": _yes(fields, "Paired"),
        "bonded": _yes(fields, "Bonded"),
        "trusted": _yes(fields, "Trusted"),
        "connected": _yes(fields, "Connected"),
        "icon": fields.get("Icon") or "",
        "input_like": _is_input_like(fields),
    }


def devices() -> list:
    """Every device bluez currently knows about — paired ones plus whatever the
    last scan turned up. Input-like devices first, then connected, then named,
    so the handset the operator is looking for is at the top rather than buried
    among the neighbours' phones."""
    ok, out = _bt("devices", timeout=8.0)
    if not ok:
        return []
    out_list = []
    for line in _strip(out).splitlines():
        m = re.match(r"\s*Device\s+([0-9A-F:]{17})\s*(.*)", line.strip(), re.I)
        if not m:
            continue
        info = _device_info(m.group(1))
        if info:
            out_list.append(info)
    out_list.sort(key=lambda d: (not d["input_like"], not d["connected"],
                                 not d["paired"], not d["name"],
                                 d["name"].lower()))
    return out_list


def _scan_worker(seconds: int) -> None:
    global _scan_error, _scan_until
    # Powering on first: a scan against a powered-down adapter fails with a
    # bare "No default controller available", which tells the operator nothing.
    _bt("power", "on", timeout=8.0)
    ok, out = _bt("--timeout", str(seconds), "scan", "on",
                  timeout=seconds + 10.0)
    with _lock:
        # "Failed to start discovery" is the one worth surfacing; bluetoothctl
        # exits non-zero on a plain timeout too, which is the NORMAL end of a
        # --timeout scan and must not be reported as a failure.
        if not ok and "failed" in (out or "").lower():
            _scan_error = out.strip().splitlines()[-1] if out.strip() else "Scan failed"
            logger.warning("Bluetooth scan failed: %s", _scan_error)
        else:
            _scan_error = None
        _scan_until = 0.0


def start_scan(seconds: int = _DEFAULT_SCAN_SECONDS) -> dict:
    """Begin a background discovery run. Returns immediately — the UI polls
    scan_state() for results while it runs."""
    global _scan_thread, _scan_until, _scan_error
    seconds = max(5, min(int(seconds or _DEFAULT_SCAN_SECONDS), _MAX_SCAN_SECONDS))
    blocked = _rfkill_soft_blocked()
    if blocked:
        return {"error": "The Pi's Bluetooth radio is blocked. Unblock it with: "
                         "sudo rfkill unblock bluetooth"}
    with _lock:
        if _scan_thread is not None and _scan_thread.is_alive():
            return {"scanning": True, "seconds_left": max(0, int(_scan_until - time.time())),
                    "already_running": True}
        _scan_error = None
        _scan_until = time.time() + seconds
        _scan_thread = threading.Thread(target=_scan_worker, args=(seconds,),
                                        daemon=True)
        _scan_thread.start()
    logger.info("Bluetooth: scanning for %ds", seconds)
    return {"scanning": True, "seconds_left": seconds}


def scan_state() -> dict:
    with _lock:
        running = _scan_thread is not None and _scan_thread.is_alive()
        left = max(0, int(_scan_until - time.time())) if running else 0
        err = _scan_error
    return {"scanning": running, "seconds_left": left, "scan_error": err}


def _input_nodes() -> set:
    """The input-device paths local_remote can see right now, as a set."""
    try:
        import local_remote
        return {d["path"] for d in local_remote.list_devices() if d.get("has_keys")}
    except Exception:  # noqa: BLE001
        return set()


def pair(mac: str) -> dict:
    """Pair, trust and connect a handset, then report the input device it
    became.

    All three steps, because any one alone leaves the operator stuck: pairing
    without trusting means bluez refuses the handset's own reconnection after
    the next power cycle (it comes back, gets rejected, and looks broken);
    trusting without connecting means nothing appears under /dev/input until
    the handset next wakes up.

    The input node is what the local-remote listener actually needs, so it is
    looked for here and handed back — that is the difference between "paired"
    and "the remote works", and it saves the operator matching a MAC against an
    event number by hand."""
    mac = (mac or "").strip().upper()
    if not re.fullmatch(r"[0-9A-F:]{17}", mac):
        return {"error": "Not a Bluetooth address"}
    before = _input_nodes()

    ok, out = _bt("pair", mac, timeout=45.0)
    low = (out or "").lower()
    already = "already" in low and "paired" in low
    if not (ok or already or "successful" in low):
        reason = out.strip().splitlines()[-1] if (out or "").strip() else "Pairing failed"
        if "authentication failed" in low or "passkey" in low or "pin" in low:
            reason += (" — this handset wants a PIN typed on the handset itself, "
                       "which cannot be done from here. Pair it from a terminal "
                       f"with: bluetoothctl pair {mac}")
        elif "not available" in low:
            reason += (" — the handset is no longer in range or has left pairing "
                       "mode. Put it back into pairing mode and scan again.")
        logger.warning("Bluetooth pair %s failed: %s", mac, reason)
        return {"error": reason}

    trust_ok, trust_out = _bt("trust", mac, timeout=15.0)
    conn_ok, conn_out = _bt("connect", mac, timeout=30.0)

    # A handset's input node does not appear the instant connect returns — the
    # kernel has to bind the HID driver first. Wait briefly rather than telling
    # the operator the pairing worked but there is nothing to select.
    new_node = ""
    deadline = time.time() + 6.0
    while time.time() < deadline:
        appeared = _input_nodes() - before
        if appeared:
            new_node = sorted(appeared)[0]
            break
        time.sleep(0.3)

    info = _device_info(mac)
    result = {
        "ok": True,
        "device": info,
        "trusted": trust_ok,
        "connected": conn_ok or info.get("connected", False),
        "input_device": new_node,
    }
    if not (conn_ok or info.get("connected")):
        result["warning"] = (
            "Paired and trusted, but it has not connected yet"
            + (f" ({conn_out.strip().splitlines()[-1]})" if (conn_out or '').strip() else "")
            + ". Press a button on the handset — a remote that sleeps will "
              "connect itself on the next press now that it is trusted.")
    elif not new_node:
        result["warning"] = (
            "Connected, but no new input device has appeared yet. Give it a few "
            "seconds and reopen this panel — the dropdown is filled from "
            "/dev/input.")
    if not trust_ok:
        result["warning"] = ((result.get("warning") or "") +
                             " Could not mark it trusted, so it may not "
                             "reconnect by itself after a reboot.").strip()
    logger.info("Bluetooth: paired %s (%s)%s", mac, info.get("name") or "unnamed",
                f", input node {new_node}" if new_node else "")
    return result


def connect(mac: str) -> dict:
    mac = (mac or "").strip().upper()
    if not re.fullmatch(r"[0-9A-F:]{17}", mac):
        return {"error": "Not a Bluetooth address"}
    before = _input_nodes()
    ok, out = _bt("connect", mac, timeout=30.0)
    if not ok and "successful" not in (out or "").lower():
        reason = out.strip().splitlines()[-1] if (out or "").strip() else "Connect failed"
        return {"error": reason}
    new_node = ""
    deadline = time.time() + 6.0
    while time.time() < deadline:
        appeared = _input_nodes() - before
        if appeared:
            new_node = sorted(appeared)[0]
            break
        time.sleep(0.3)
    return {"ok": True, "device": _device_info(mac), "input_device": new_node}


def disconnect(mac: str) -> dict:
    mac = (mac or "").strip().upper()
    if not re.fullmatch(r"[0-9A-F:]{17}", mac):
        return {"error": "Not a Bluetooth address"}
    ok, out = _bt("disconnect", mac, timeout=20.0)
    if not ok and "successful" not in (out or "").lower():
        return {"error": out.strip().splitlines()[-1] if (out or "").strip() else "Disconnect failed"}
    return {"ok": True, "device": _device_info(mac)}


def forget(mac: str) -> dict:
    """Remove the bond entirely. The handset must be put back into pairing mode
    before it can be added again — it will otherwise keep trying to reconnect
    to a bond this end no longer has, which is exactly the state a June
    re-image left this box in: the remote reconnecting all day to an adapter
    with an empty /var/lib/bluetooth, never once showing up as discoverable."""
    mac = (mac or "").strip().upper()
    if not re.fullmatch(r"[0-9A-F:]{17}", mac):
        return {"error": "Not a Bluetooth address"}
    ok, out = _bt("remove", mac, timeout=20.0)
    if not ok and "removed" not in (out or "").lower():
        return {"error": out.strip().splitlines()[-1] if (out or "").strip() else "Could not remove"}
    logger.info("Bluetooth: forgot %s", mac)
    return {"ok": True}


def status() -> dict:
    """Everything the Bluetooth section of the settings panel needs in one
    request: the adapter, the scan state, and the device list."""
    out = {"adapter": adapter_status(), "devices": devices()}
    out.update(scan_state())
    return out
