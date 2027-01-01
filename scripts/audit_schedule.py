"""Audit the LIVE weekly schedule against the acceptance criteria for a
sound week: every day filled to its closedown, no slot collapsed to zero.

    venv/bin/python3 scripts/audit_schedule.py
    venv/bin/python3 scripts/audit_schedule.py --channel channel-4

Read-only. Answers the questions the repair plan asks to be confirmed "on the
Rundown/EPG" after a rebuild, but as numbers rather than by eye:

  * Is any programme slot published SHORTER than its own file? That is the
    signature of the 2026-11-04 collapse — a slot compressed to its junction.
  * When does each day's programming really end, and how long is the trailing
    closedown? A day ending at lunchtime with a 20-hour closedown is the
    fault; ~00:30 with roughly a 510-540 minute closedown is healthy.
  * Can every scheduled file actually be read right now? A listing full of
    paths that do not resolve is a day that will go out as filler.

Exit status is 1 if anything fails, so it can gate a rebuild.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from pathlib import Path

STATION = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STATION))
os.chdir(STATION)

import duration_cache  # noqa: E402

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday",
        "saturday", "sunday"]
PROG_TYPES = ("programs", "program", "programme", "films", "film")

# A slot published more than this far under its own file's length is compressed,
# not rounded. One minute of slack absorbs the ceil() in _retime_in_place.
COMPRESSION_TOLERANCE_MIN = 1.0
# Programming that stops before this is the collapse symptom the operator saw
# (an afternoon of closedown), not an early night.
EARLIEST_SANE_END_MIN = 20 * 60
# The last programme may run this far past the configured closedown.
END_TOLERANCE_MIN = 45


def load_schedule(channel: str | None) -> dict:
    if channel:
        p = STATION / "config/channels" / channel / "schedule.json"
        if p.exists():
            return json.loads(p.read_text())
        print(f"(no schedule.json for channel {channel!r}, using the shared one)")
    return json.loads((STATION / "config/schedule.json").read_text())


def settings(channel: str | None) -> dict:
    """The channel's own auto-schedule settings, else the shared ones."""
    for p in ([STATION / "config/channels" / channel / "auto_generate_config.json"] if channel else []) + [
            STATION / "config/auto_generate_config.json"]:
        try:
            return json.loads(p.read_text())
        except Exception:  # noqa: BLE001
            continue
    return {}


def latest_sane_end(cfg: dict, day: str) -> int:
    """Minutes past midnight by which programming should have finished."""
    try:
        end = int((cfg.get("per_day_hours") or {}).get(day, {}).get("end", cfg.get("end_hour", 24)))
    except (TypeError, ValueError):
        end = 24
    if end <= 6:
        end += 24
    return end * 60 + END_TOLERANCE_MIN


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", help="channel directory name, e.g. channel-4")
    ap.add_argument("--probe", action="store_true",
                    help="probe durations that are not cached (slow over SMB)")
    args = ap.parse_args()

    sched = load_schedule(args.channel)
    cfg = settings(args.channel)
    failures: list[str] = []
    print(f"{'day':<10} {'slots':>5} {'progs':>5} {'ends':>6} {'closedown':>9} "
          f"{'median':>6} {'compressed':>10} {'missing':>7}")
    print("-" * 70)

    for day in DAYS:
        slots = sched.get(day) or []
        progs = [s for s in slots if s.get("type") in PROG_TYPES]
        if not progs:
            print(f"{day:<10} {len(slots):>5} {'0':>5}   (no programme slots)")
            failures.append(f"{day}: no programme slots at all")
            continue

        compressed = []
        missing = 0
        for s in progs:
            path = s.get("media") or s.get("path")
            if not path:
                continue
            if not duration_cache.path_readable(path):
                missing += 1
                continue
            secs = duration_cache.get_duration(path, probe=args.probe)
            if secs is None:
                continue
            listed = float(s.get("duration") or 0)
            if listed + COMPRESSION_TOLERANCE_MIN < secs / 60.0:
                compressed.append((s.get("title") or "?", listed, secs / 60.0))

        last = progs[-1]
        first_h = int(str(progs[0].get("time", "0:0")).split(":")[0])
        h, m = (int(x) for x in str(last.get("time", "0:0")).split(":"))
        end_min = h * 60 + m + int(last.get("duration") or 0)
        if h < min(first_h, 6):       # an after-midnight row belongs to the night before
            end_min += 24 * 60
        closedowns = [int(c.get("duration") or 0) for c in slots
                      if c.get("type") == "closedown"]
        median = statistics.median(int(s.get("duration") or 0) for s in progs)

        print(f"{day:<10} {len(slots):>5} {len(progs):>5} "
              f"{end_min // 60 % 24:02d}:{end_min % 60:02d} "
              f"{max(closedowns) if closedowns else 0:>9} {median:>6.0f} "
              f"{len(compressed):>10} {missing:>7}")

        for title, listed, real in compressed[:3]:
            print(f"           ! '{title[:40]}' listed {listed:.0f} min, "
                  f"file is {real:.0f} min")
        if compressed:
            failures.append(f"{day}: {len(compressed)} slot(s) published shorter "
                            f"than their own file")
        if missing:
            failures.append(f"{day}: {missing} scheduled file(s) cannot be read")
        # A day whose programming stops before the evening, when the schedule
        # claims to run to 04:00, is the collapse — not a short day.
        if end_min < EARLIEST_SANE_END_MIN:
            failures.append(f"{day}: programming ends at "
                            f"{end_min // 60 % 24:02d}:{end_min % 60:02d}")
        elif end_min > latest_sane_end(cfg, day):
            failures.append(f"{day}: programming runs on to "
                            f"{end_min // 60 % 24:02d}:{end_min % 60:02d}")

    print()
    if failures:
        print(f"{len(failures)} PROBLEM(S):")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("The week passes the acceptance criteria.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
