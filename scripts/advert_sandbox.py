#!/usr/bin/env python3
"""Generate a whole week against candidate advert rules WITHOUT touching air.

Regenerating the live schedule to find out what a rules change does costs a
full rebuild and puts the result on air before it's been looked at. This runs
the same path the nightly refresh does (`regenerate_day` -> `TVScheduleGenerator
.generate_day_schedule`, with the saved Auto-Generate settings) against an
overridden `config/advert_rules.json`, and writes the result to a file of your
choosing instead of the live one.

    python3 scripts/advert_sandbox.py --set break_max_seconds=180 \
        --set break_min_seconds=90 --set break_fill_target_seconds=140 \
        --out /tmp/sandbox-schedule.json

Then measure it:

    python3 scripts/advert_compliance.py --schedule /tmp/sandbox-schedule.json \
        --rules /tmp/sandbox-schedule.rules.json

The candidate rules are written alongside the schedule as `<out>.rules.json`
so the scan reports against the same numbers that built it.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def coerce(v: str):
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    return v


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", action="append", dest="sets", default=[],
                    metavar="KEY=VALUE", help="override an advert rule (repeatable)")
    ap.add_argument("--preset", help="start from a named ADVERT_PRESETS id instead of the live rules")
    ap.add_argument("--out", default="/tmp/sandbox-schedule.json",
                    help="where to write the generated week")
    ap.add_argument("--day", action="append", dest="days", help="only this day (repeatable)")
    args = ap.parse_args()

    from playout import advert_planner

    rules = advert_planner.load_advert_rules()
    if args.preset:
        preset = next((p for p in advert_planner.ADVERT_PRESETS if p["id"] == args.preset), None)
        if not preset:
            sys.exit(f"No such preset: {args.preset}")
        rules.update(preset["rules"])
    for pair in args.sets:
        key, _, value = pair.partition("=")
        rules[key.strip()] = coerce(value.strip())

    out = Path(args.out)
    rules_path = out.with_suffix(".rules.json")
    rules_path.write_text(json.dumps(rules, indent=2))

    # Every read of the rules goes through this module-level path, and the
    # generator caches per instance — so pointing it at the sandbox copy before
    # any generator is built is enough to isolate the run.
    advert_planner._RULES_PATH = rules_path

    import auto_schedule
    from media_scanner import MediaScanner
    from schedule_generator import TVScheduleGenerator
    from scheduler import ScheduleManager

    cfg = auto_schedule.load_auto_generate_config()
    scanner = MediaScanner(ROOT / "config" / "media_sources.json")
    # A COPY of the live schedule: each day's build reads the preceding day to
    # find its overrun, so the week has to accumulate somewhere — just not in
    # config/schedule.json.
    out.write_text((ROOT / "config" / "schedule.json").read_text())
    sandbox = ScheduleManager(out)

    days = args.days or DAYS
    for day in days:
        generator = TVScheduleGenerator(
            scanner,
            content_distribution={"films": cfg.get("film_ratio", 0.5),
                                  "programs": cfg.get("program_ratio", 0.5)},
            hours=(cfg.get("start_hour", 7), cfg.get("end_hour", 24)),
            per_day_hours=auto_schedule.per_day_hours_tuples(cfg),
            copy_ready_only=bool(cfg.get("copy_ready_only", False)),
            genre_distribution=cfg.get("genre_distribution") or {},
            film_genre_distribution=cfg.get("film_genre_distribution") or {},
        )
        prev_day = DAYS[(DAYS.index(day) - 1) % 7]
        min_start = generator._overrun_into_next_day(sandbox.get_day_schedule(prev_day) or [])
        # A fresh generator per day, so it has to be told what the rest of the
        # sandbox week already holds — otherwise every day hands each series a
        # full weekly cadence of its own. Same call the live single-day
        # rebuilds make (auto_schedule.regenerate_day).
        generator.seed_week_from_schedule(
            {d: sandbox.get_day_schedule(d) or [] for d in DAYS}, exclude_day=day)
        slots = generator.generate_day_schedule(day, min_start_min=min_start)
        if not slots:
            print(f"  {day}: produced no slots", file=sys.stderr)
            continue
        sandbox.update_day_schedule(day, slots)
        print(f"  {day}: {len(slots)} slots")

    print(f"\nWrote {out}\nRules {rules_path}")


if __name__ == "__main__":
    main()
