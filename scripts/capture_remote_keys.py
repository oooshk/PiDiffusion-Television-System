#!/usr/bin/env python3
"""Watch EVERY input device at once and print what each key press emits.

For working out what a new remote's buttons actually send, which is otherwise
invisible: local_remote logs an unmapped key at DEBUG, so a button with no
entry in key_map produces silence and looks identical to a button that is not
reaching the box at all.

Two things this has to do that a one-device reader does not:

  * READ ALL NODES. A USB remote routinely presents as several input devices —
    a keyboard, a mouse, a "Consumer Control" and a "System Control" — and the
    colour buttons are frequently on a different node from the digits. Watching
    only the one the station is configured for is how you conclude a button
    "does not register" when it is simply arriving somewhere else.
  * NOT GRAB THEM. The station's own listener is reading too, and grabbing
    would take the remote away from it while this runs.

Usage:  ./venv/bin/python3 scripts/capture_remote_keys.py [seconds]
"""

import sys
import time
from typing import Dict

try:
    import evdev
    from evdev import ecodes
except ImportError:
    sys.exit("python-evdev is not installed in this interpreter")


def main() -> int:
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 60.0
    devices: Dict[int, evdev.InputDevice] = {}
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except Exception as e:  # noqa: BLE001 — a device we cannot open is not fatal
            print(f"  (skipping {path}: {e})")
            continue
        if ecodes.EV_KEY not in dev.capabilities():
            continue
        devices[dev.fd] = dev
        print(f"  watching {path:<20} {dev.name}")
    if not devices:
        return print("No input devices with keys.") or 1

    print(f"\nPress the buttons now — listening for {seconds:.0f}s. Ctrl-C to stop early.\n")
    # Elapsed time per press, because ORDER ALONE IS NOT ENOUGH. This reads
    # several devices through one select loop, so events from different nodes
    # arrive batched per readable fd rather than strictly in the order they
    # were pressed — and a remote whose buttons hit two nodes at once (a
    # keyboard code AND a consumer code) is exactly the case being diagnosed.
    # With a timestamp, a press separated by a pause is an unambiguous cluster
    # whatever order the fds happened to become readable in.
    print(f"  {'t+':>7}  {'device':<22} {'code':>5}  key name")
    print(f"  {'-'*7}  {'-'*22} {'-'*5}  {'-'*40}")
    started = time.time()

    from select import select
    seen = {}
    end = time.time() + seconds
    try:
        while time.time() < end:
            r, _w, _x = select(list(devices), [], [], max(0.0, end - time.time()))
            for fd in r:
                dev = devices[fd]
                try:
                    for event in dev.read():
                        if event.type != ecodes.EV_KEY or event.value != 1:
                            continue        # key DOWN only; up/repeat are noise here
                        name = ecodes.KEY.get(event.code) or ecodes.BTN.get(event.code)
                        if isinstance(name, (list, tuple)):
                            name = name[0]
                        label = name or f"(unnamed code {event.code})"
                        print(f"  {time.time() - started:7.2f}  {dev.path:<22} {event.code:>5}  {label}")
                        seen.setdefault((dev.path, dev.name), set()).add((event.code, label))
                except BlockingIOError:
                    continue
                except OSError as e:
                    print(f"  ({dev.path} went away: {e})")
                    devices.pop(fd, None)
    except KeyboardInterrupt:
        pass

    print("\n--- summary ---")
    if not seen:
        print("  Nothing arrived. Either the buttons send nothing over USB HID at all\n"
              "  (some remotes' colour keys are only wired for their own dongle's\n"
              "  proprietary mode), or the receiver is not paired/plugged in.")
        return 2
    for (path, dev_name), keys in sorted(seen.items()):
        print(f"\n  {path}  ({dev_name})")
        for code, label in sorted(keys):
            print(f"      {code:>5}  {label}")
    print("\n  Put the device path in config/local_remote_config.json as \"device\",")
    print("  and add the key names to \"key_map\", e.g.  \"KEY_RED\": \"fastext_red\".")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
