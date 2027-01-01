#!/usr/bin/env python3
"""How each series actually runs across a week's schedule.

This is the only view that shows the ordering faults. The Rundown lists what
airs, not in what order a series' episodes fall, and the season/episode
numbering isn't in the title at all — titles are "Series: Episode Name" — so
this parses the MEDIA path with the same parse_episode_info the generator
uses. That has a useful side effect: anything this tool can't parse is
invisible to the ordering logic too. On 2026-08-02 three Better Call Saul
files used a scene convention the parser didn't read, the series looked one
episode long, and its pilot went out every day for a week.

Four verdicts, and the distinctions are the whole point:

  OK     strictly ascending. Nothing to see.
  WRAP   ascends, then returns to an earlier episode without repeating any.
         CORRECT: a fully-aired series loops back rather than vanishing from
         rotation, and a series with fewer episodes than slots MUST repeat
         eventually — Chernobyl has 5 episodes and drew 10 slots.
  DUP    the same episode twice in one week. The 2026-08-02 fault: the
         loop-back fired INSIDE a week instead of spreading the run across
         weeks. Four of five faulty series were this one bug.
  OUT    a descent to an episode that isn't the start of a run — the series
         went backwards mid-stream. A batch artefact: the picker's candidate
         list is filtered per slot, so a series with episodes left can look
         exhausted and be looped back to an old one.
  SOLO   only ONE episode of it is reachable, and only one exists. Repeating
         is the only thing the scheduler could do. Not a fault.
  SPLIT  only ONE episode is reachable but MORE exist elsewhere in the
         library — the rest sit in a source the schedule never draws from.
         This one is a fault, just not the scheduler's: French Fields
         repeated three times in a week and was written off on 2026-08-02 as
         "genuinely one episode in an enabled source". It has EIGHTEEN, and
         seventeen of them are unreachable. Same class of fault as Queer as
         Folk being filed under /Movies. Nothing in the scheduler can fix it;
         it is fixed by enabling/scanning the source the episodes are in.
  STRAND placed by a tag/directory recurring anchor, which walks its folder
         in FILENAME order deliberately (dated local news, a quiz ripped in
         track order). Episode order is not a promise those anchors make.

A naive monotonic check reports WRAP as broken and buries DUP and OUT among
them, which is why the first version of this check found nothing useful.
SOLO and STRAND exist for the same reason: a checker that reports correct
behaviour as a fault every week is a checker nobody reads. SPLIT exists for
the opposite reason — a fault that had already been mistaken for correct
behaviour once needs a name of its own.

Faults are reported in two groups because they have two different owners:
DUP/OUT are the scheduler's, SPLIT is the media library's.

    venv/bin/python3 scripts/series_order.py
    venv/bin/python3 scripts/series_order.py --schedule /tmp/sb.json
    venv/bin/python3 scripts/series_order.py --quiet     # faults only

Exits non-zero on any of them.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from series_info import parse_episode_info  # noqa: E402

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def collect(schedule: dict):
    """(plays, sources, filename_ordered) for every series in the week.

    plays            {series_key: [(day_index, time, (season, episode)), ...]}
    sources          {series_key: {source names its airings came from}}
    filename_ordered {series_keys placed by a tag/directory recurring anchor}

    That last set is excused from the ordering verdicts. Those anchors walk
    their strand in FILENAME order on purpose — the content they exist for
    (a dated local-news archive, a quiz ripped in track order) has no
    trustworthy episode numbering — so judging them by episode order reports
    a fault every single week. Rows carry the anchor that placed them; a
    schedule built before that was recorded simply has none, and is judged as
    it always was.
    """
    plays = defaultdict(list)
    sources = defaultdict(set)
    filename_ordered = set()
    for day in DAYS:
        for slot in schedule.get(day) or []:
            media = str(slot.get("media") or "")
            if not media:
                continue
            info = parse_episode_info(os.path.basename(media), media)
            if not info:
                continue
            key = info["series"].strip().lower()
            plays[key].append((DAYS.index(day), str(slot.get("time")),
                               (info["season"], info["episode"])))
            if slot.get("source"):
                sources[key].add(str(slot["source"]))
            if str(slot.get("anchor") or "").startswith(("tag:", "dir:")):
                filename_ordered.add(key)
    for p in plays.values():
        p.sort()
    return plays, sources, filename_ordered


def reachable_episodes(rec: dict, sources: set) -> int:
    """How many distinct episodes of this series the scheduler could actually
    have drawn on — its episode count in the SOURCES the week drew from, not
    the whole library.

    The two differ, and the difference is the whole story for French Fields:
    18 episodes on disk, 17 of them in a source the free-choice mix never
    touches, so the one reachable episode repeats. Judged against the library
    total that reads as a fault; judged against the reachable pool it is the
    only thing the scheduler could have done.
    """
    counts = rec.get("source_counts") or {}
    if counts and sources:
        reach = sum(n for src, n in counts.items() if src in sources)
        if reach:
            return reach
    return int(rec.get("episode_count") or 0)


def verdict(seq: list, first_episode=None) -> str:
    """OK / WRAP / DUP / OUT for one series' episode sequence.

    `first_episode` is the series' real first episode from the per-series
    library, and it is what separates a legitimate wrap from a fault. Judged
    against the week alone, hi-de-hi!'s S2E3 -> S1E2 looks like a wrap back to
    "the earliest episode seen" — but the series has nine seasons on disk and
    S1E1 is its first, so that descent was the picker going backwards into the
    middle of a run, not a completed series looping. Without a scanned library
    this falls back to the week's own minimum, which is the best guess
    available and the reason this check first read those faults as correct.
    """
    if len(set(seq)) != len(seq):
        return "DUP"
    descents = [b for a, b in zip(seq, seq[1:]) if b < a]
    if not descents:
        return "OK"
    start = tuple(first_episode) if first_episode else min(seq)
    return "WRAP" if all(b == start for b in descents) else "OUT"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--schedule", default="config/schedule.json")
    ap.add_argument("--quiet", action="store_true", help="only report faults")
    ap.add_argument("--min-airings", type=int, default=2,
                    help="ignore series with fewer airings than this (default 2 —"
                         " a single airing can't be out of order)")
    args = ap.parse_args()

    raw = json.loads(Path(args.schedule).read_text())
    plays_by_series, sources_by_series, filename_ordered = collect(raw.get("schedule", raw))

    # The per-series record, where it exists, turns "it repeated" into "it
    # repeated even though N episodes were still unaired" — the difference
    # between a library that's too small and a scheduler that's wrong.
    try:
        import series_library
        library = series_library.load_library()["series"]
    except Exception:  # noqa: BLE001
        library = {}

    counts = defaultdict(int)
    faults = []          # the scheduler's: DUP / OUT
    unreachable = []     # the library's: SPLIT
    for name, plays in sorted(plays_by_series.items()):
        if len(plays) < args.min_airings:
            continue
        seq = [se for _, _, se in plays]
        rec = library.get(name, {})
        reach = reachable_episodes(rec, sources_by_series.get(name) or set())
        total_eps = int(rec.get("episode_count") or 0)
        if name in filename_ordered:
            v = "STRAND"          # a tag/dir anchor: filename order, by design
        elif reach == 1:
            # One reachable episode: repeating it is all the scheduler can do.
            # Whether that is fine or a fault depends entirely on whether the
            # other episodes exist somewhere it cannot see.
            v = "SPLIT" if total_eps > 1 else "SOLO"
        else:
            v = verdict(seq, rec.get("first"))
        counts[v] += 1
        if v in ("DUP", "OUT"):
            faults.append(name)
        elif v == "SPLIT":
            unreachable.append(name)
        if args.quiet and v not in ("DUP", "OUT", "SPLIT"):
            continue
        held = f"{reach} reachable" if reach else "not scanned"
        if total_eps and total_eps != reach:
            held += f" of {total_eps}"
        pretty = " ".join("S%dE%d" % s for s in seq)
        print(f"  {v:6} {name[:24]:26} {len(seq):3} airings  {held:18}  {pretty}")

    total = sum(counts.values())
    print(f"\n  {total} multi-episode series:  "
          f"OK {counts['OK']}   WRAP {counts['WRAP']}   SOLO {counts['SOLO']}   "
          f"STRAND {counts['STRAND']}   DUP {counts['DUP']}   OUT {counts['OUT']}   "
          f"SPLIT {counts['SPLIT']}")
    if faults:
        print("  scheduling faults: " + ", ".join(faults))
    if unreachable:
        print("  library faults (episodes exist but the schedule can't reach "
              "them): " + ", ".join(unreachable))
    return 1 if (faults or unreachable) else 0


if __name__ == "__main__":
    raise SystemExit(main())
