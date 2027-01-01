#!/usr/bin/env python3
"""Measure a schedule's advertising minutes against the IBA-style limits.

The 1980s commercial-TV code this station is modelled on is two numbers: **6 minutes an
hour averaged over the day**, and **7 minutes in any one clock hour**. Neither
is visible anywhere in the app, so this reads a schedule the same way the
Rundown does — `build_day_rundown`, which expands each slot into the actual
elements that will air — and buckets the resolved advert durations into clock
hours.

It counts what the schedule SAYS will play: adverts are picked at generation
time and persisted, so these are real file durations, not estimates. Breaks
whose adverts were never resolved fall back to the break's own planned length.

    python3 scripts/advert_compliance.py                  # live schedule.json
    python3 scripts/advert_compliance.py --schedule X.json --day monday
    python3 scripts/advert_compliance.py --verbose        # per-hour detail

Exit status is 0 whatever it finds — this reports, it doesn't gate anything.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

# IBA Code of Advertising Standards and Practice, as this station applies it.
DAILY_AVERAGE_TARGET = 6.0
CLOCK_HOUR_CEILING = 7.0


# Where a run of spots came from. Worth separating, because the three behave
# completely differently: junction breaks are a fixed cost per programme
# boundary (an hour with two junctions has already spent ~2x break_target before
# anything else), slot-fill breaks scale with how far a programme is stretched
# to reach a grid mark, and gap-fill is whatever's left over.
def _source_of(el):
    kind = el.get("kind")
    label = el.get("label") or ""
    if kind == "advert-break":
        return "junction"
    if kind == "break":
        return "mid-programme" if "Mid-programme" in label else "gap-fill"
    return None


# Only real content ends a break's run of spots. The cards, fades and bumpers
# between the header and the adverts are part of the break itself — treating
# them as terminators drops most of the day's advertising on the floor.
_RUN_ENDERS = {"programme", "closedown", "promo", "ident", "clock", "junction"}


def advert_sources(rundown):
    """Advert seconds per (source, clock hour), for the --breakdown report."""
    out = {}
    current = None
    for el in rundown:
        if int(el.get("day_offset") or 0):
            continue
        kind = el.get("kind")
        dur = float(el.get("dur") or 0.0)
        start = float(el.get("start_secs") or 0.0)
        src = _source_of(el)

        def add(source, at, secs):
            # Split across the hours the run really occupies, matching
            # advert_rows/_spread — otherwise the two halves of this report
            # disagree about which hours breach.
            t, left = at, secs
            while left > 0.01:
                hour = int(t // 3600) % 24
                chunk = min(3600.0 - (t % 3600.0), left)
                out[(source, hour)] = out.get((source, hour), 0.0) + chunk
                left -= chunk
                t += chunk

        if src is not None:
            current = src
            if dur > 0:            # unresolved header carries its own estimate
                add(src, start, dur)
                current = None
        elif kind == "advert" and current:
            add(current, start, dur)
        elif kind in _RUN_ENDERS:
            current = None
    return out


def advert_rows(rundown):
    """Advert seconds per clock hour, plus every break's total length.

    An advert row can straddle the hour boundary; its seconds are split across
    the hours it actually occupies rather than credited wholly to its start
    hour, which is how a regulator would count it.
    """
    per_hour = {h: 0.0 for h in range(24)}
    breaks = []          # (time, seconds) for each contiguous run of spots
    current = None

    for el in rundown:
        kind = el.get("kind")
        dur = float(el.get("dur") or 0.0)
        if kind == "advert":
            start = float(el.get("start_secs") or 0.0)
            _spread(per_hour, start, dur)
            if current is not None:
                current[1] += dur
            else:                       # a spot with no header before it
                breaks.append([el.get("time", "??:??"), dur])
                current = breaks[-1]
            continue

        if kind in ("break", "advert-break"):
            # Header. Its own dur is zeroed when the spots below are resolved;
            # when they aren't, the header carries the planned length and is
            # the only thing to count.
            breaks.append([el.get("time", "??:??"), 0.0])
            current = breaks[-1]
            if dur > 0:
                _spread(per_hour, float(el.get("start_secs") or 0.0), dur)
                current[1] = dur
                current = None          # planned-only: no spots will follow
            continue

        current = None                  # anything else ends the run

    return per_hour, [(t, s) for t, s in breaks if s > 0]


def _spread(per_hour, start_secs, dur):
    """Add `dur` seconds starting at `start_secs`, split across clock hours."""
    remaining = dur
    t = start_secs
    while remaining > 0.01:
        hour = int(t // 3600) % 24
        room = 3600 - (t % 3600)
        take = min(room, remaining)
        per_hour[hour] += take
        remaining -= take
        t += take


def scan_day(generator, slots):
    rundown = generator.build_day_rundown(slots)
    # Only this calendar day — a late film's overrun belongs to tomorrow's count.
    today = [el for el in rundown if int(el.get("day_offset") or 0) == 0]
    return advert_rows(today) + (advert_sources(rundown),)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--channel", type=int,
                    help="channel number: use its schedule, advert rules and junctions "
                         "(measured with another channel's junctions the hours come out wrong)")
    ap.add_argument("--schedule", help="schedule JSON to scan (default: the live one)")
    ap.add_argument("--day", action="append", dest="days",
                    help="scan only this day (repeatable)")
    ap.add_argument("--rules", help="advert rules to measure against "
                                    "(default: the live config; use the sandbox's "
                                    "<out>.rules.json to match how it was built)")
    ap.add_argument("--verbose", "-v", action="store_true",
                    help="show every clock hour, not just the ones over the ceiling")
    ap.add_argument("--breakdown", action="store_true",
                    help="also report where the week's advert time comes from "
                         "(junction / slot-fill / gap) and what the worst hours are made of")
    args = ap.parse_args()

    import channels
    with channels.scoped(args.channel) if args.channel else contextlib.nullcontext():
        args.schedule = args.schedule or str(channels.config_path("schedule.json", args.channel)
                                             if args.channel else ROOT / "config" / "schedule.json")
        report(args)


def report(args):
    from playout import advert_planner
    if args.rules:
        advert_planner._RULES_PATH = Path(args.rules)

    from media_scanner import MediaScanner
    from schedule_generator import TVScheduleGenerator

    scanner = MediaScanner(ROOT / "config" / "media_sources.json")
    generator = TVScheduleGenerator(scanner)

    schedule = json.loads(Path(args.schedule).read_text())
    days = [d for d in (args.days or DAYS) if d in schedule]

    rules = advert_planner.load_advert_rules()
    print(f"Schedule: {args.schedule}")
    print("Rules:    break_target={break_target_seconds}s  "
          "slot-fill {break_min_seconds}-{break_max_seconds}s (target {break_fill_target_seconds}s)  "
          "max spot {max_advert_seconds}s".format(**{
              k: rules.get(k, "?") for k in
              ("break_target_seconds", "break_min_seconds", "break_max_seconds",
               "break_fill_target_seconds", "max_advert_seconds")}))
    print()

    over_total = 0
    worst = (0.0, "", 0)
    longest = (0.0, "", "")
    week_minutes = []

    by_source = {}
    hour_mix = {}
    for day in days:
        per_hour, breaks, sources = scan_day(generator, schedule[day])
        for (src, hour), secs in sources.items():
            by_source[src] = by_source.get(src, 0.0) + secs
            hour_mix.setdefault((day, hour), {})[src] = secs
        # Only hours the station was actually on air count towards the average —
        # an overnight closedown hour with no adverts would drag it down.
        on_air = {h: s for h, s in per_hour.items() if s > 0}
        total_min = sum(per_hour.values()) / 60.0
        avg = (total_min / len(on_air)) if on_air else 0.0
        over = sorted((h for h, s in per_hour.items() if s / 60.0 > CLOCK_HOUR_CEILING))
        over_total += len(over)
        week_minutes.append(avg)

        for h, s in per_hour.items():
            if s / 60.0 > worst[0]:
                worst = (s / 60.0, day, h)
        for t, s in breaks:
            if s > longest[0]:
                longest = (s, day, t)

        flag = "  " if not over else "!!"
        print(f"{flag} {day:<10} {avg:4.1f} min/hr avg over {len(on_air):2d} on-air hours"
              f"   {total_min:5.1f} min total   {len(over)} hour(s) over {CLOCK_HOUR_CEILING:.0f}")
        if args.verbose:
            for h in sorted(per_hour):
                if per_hour[h] <= 0 and not args.verbose:
                    continue
                mark = " <-- over" if per_hour[h] / 60.0 > CLOCK_HOUR_CEILING else ""
                print(f"       {h:02d}:00  {per_hour[h]/60.0:5.2f} min{mark}")
        elif over:
            print("       over: " + ", ".join(
                f"{h:02d}:00 {per_hour[h]/60.0:.1f}" for h in over))

    print()
    week_avg = sum(week_minutes) / len(week_minutes) if week_minutes else 0.0
    print(f"Week average      {week_avg:.1f} min/hr   (IBA target {DAILY_AVERAGE_TARGET:.0f})")
    print(f"Hours over {CLOCK_HOUR_CEILING:.0f} min  {over_total}")
    print(f"Worst clock hour  {worst[0]:.1f} min  ({worst[1]} {worst[2]:02d}:00)")
    print(f"Longest break     {longest[0]/60.0:.1f} min  ({longest[1]} {longest[2]})"
          f"   against break_max_seconds={rules.get('break_max_seconds')}s")

    if args.breakdown and by_source:
        grand = sum(by_source.values())
        print("\nWhere the week's advert time comes from")
        for src, secs in sorted(by_source.items(), key=lambda x: -x[1]):
            print(f"  {src:<14} {secs/60:7.1f} min  {100*secs/grand:5.1f}%")
        print(f"  {'TOTAL':<14} {grand/60:7.1f} min")
        worst_hours = sorted(
            ((k, v) for k, v in hour_mix.items() if sum(v.values()) / 60 > CLOCK_HOUR_CEILING),
            key=lambda x: -sum(x[1].values()))
        if worst_hours:
            print(f"\nWorst over-ceiling hours, by composition")
            for (day, hour), mix in worst_hours[:10]:
                parts = "  ".join(f"{s}={v/60:.1f}"
                                  for s, v in sorted(mix.items(), key=lambda x: -x[1]))
                print(f"  {day:<10} {hour:02d}:00  {sum(mix.values())/60:5.1f} min   {parts}")
        else:
            print(f"\nNo clock hour exceeds {CLOCK_HOUR_CEILING:.0f} min.")


if __name__ == "__main__":
    main()
