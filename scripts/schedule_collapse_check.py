"""Reproduce the 2026-11-04 schedule collapse and prove the repair.

Runs the SAME day through the reconciliation pass under three mount conditions,
against either the repaired code or the real pre-fix code from git (--old), so
the before/after is a genuine A/B rather than a hand-written imitation.

Regression guard for the 2026-11-04 collapse: a dead media source made every
programme measure as zero seconds, so the reconciliation pass compressed a
whole day into three hours and handed the rest to the closedown.

Run from the live checkout — a worktree has no config/*.json and would silently
test defaults (the generator would quietly build against defaults and prove
nothing):

    venv/bin/python3 scripts/schedule_collapse_check.py

To see the fault it guards against, put the pre-fix schedule_generator.py and
duration_cache.py in a directory and point --old at it:

    mkdir -p /tmp/oldcode
    git show <pre-fix-rev>:schedule_generator.py > /tmp/oldcode/schedule_generator.py
    git show <pre-fix-rev>:duration_cache.py     > /tmp/oldcode/duration_cache.py
    venv/bin/python3 scripts/schedule_collapse_check.py --old --oldcode /tmp/oldcode

Writes only into a scratch directory; never touches config/schedule.json.
"""
import json
import logging
import os
import sys
from pathlib import Path

STATION = str(Path(__file__).resolve().parent.parent)
OLD = "--old" in sys.argv
# Scratch space for the fake media files and the recorded shapes — never the
# repo, and never config/.
SCRATCH = Path(os.environ.get("TMPDIR") or "/tmp") / "schedule-collapse-check"
SCRATCH.mkdir(parents=True, exist_ok=True)

# --old puts a pre-fix schedule_generator/duration_cache ahead of the live ones.
if OLD:
    _oc = (sys.argv[sys.argv.index("--oldcode") + 1]
           if "--oldcode" in sys.argv else str(SCRATCH / "oldcode"))
    sys.path.insert(0, _oc)
sys.path.insert(1, STATION)
os.chdir(STATION)

logging.basicConfig(level=logging.CRITICAL, format="  %(levelname)s %(message)s")

import duration_cache
from schedule_generator import TVScheduleGenerator

FAKE_MEDIA = SCRATCH / "fake_media"
DEAD_MEDIA = Path("/mnt/gone-nas/Movies")

# The day under test: minutes of REAL content per slot — what the dead mount
# made invisible.
LINEUP = [
    ("films",    "Heaven Can Wait",      95),
    ("programs", "Paranormal Witness",   45),
    ("programs", "Roseanne",             25),
    ("films",    "The Italian Job",     100),
    ("programs", "The Dick Emery Show",  30),
    ("films",    "McVicar",             110),
    ("programs", "Catchphrase",          30),
]


class FakeScanner:
    """Enough of MediaScanner for the reconciliation pass."""
    sources = {}

    def scan_source(self, name, force=False):
        return []

    def get_items_with_metadata(self, name, force=False):
        return []

    def disabled_paths(self, name):
        return set()


def build_day(media_root):
    """A day's slots as the generator publishes them, with honest timings."""
    slots = []
    minute = 9 * 60
    for stype, title, mins in LINEUP:
        slots.append({
            "time": f"{minute // 60:02d}:{minute % 60:02d}",
            "duration": mins,
            "type": stype,
            "source": stype,
            "title": title,
            "media": str(Path(media_root) / f"{title}.mkv"),
            # No break_plan/banded_adverts: this is about the slot's own file
            # being measurable, and empty advert lists keep the arithmetic
            # readable. junction_adverts absent => the junction is charged at
            # its reservation estimate, identically on every run.
        })
        minute += mins
    slots.append({"time": f"{minute // 60:02d}:{minute % 60:02d}",
                  "duration": 60, "type": "closedown",
                  "title": "Closedown", "source": None})
    return slots


def prime_cache(make_files, populated):
    """The duration cache as weeks of nightly probing had it on 2026-11-04 —
    then, for the dead-mount cases, the files simply are not there, which is
    what the failed automount did to every file on the share at once."""
    duration_cache._cache = {}
    if getattr(duration_cache, "_warned", None):
        duration_cache._warned.clear()
    if not populated:
        return
    root = FAKE_MEDIA if make_files else DEAD_MEDIA
    FAKE_MEDIA.mkdir(parents=True, exist_ok=True)
    for _stype, title, mins in LINEUP:
        path = str(root / f"{title}.mkv")
        if make_files:
            Path(path).write_bytes(b"x")
            st = os.stat(path)
            stamp = f"{st.st_mtime_ns}:{st.st_size}"
        else:
            stamp = "0:0"            # stale stamp; the file is gone anyway
        duration_cache._cache[path] = {"stamp": stamp, "seconds": mins * 60.0}


def shape(slots):
    g = TVScheduleGenerator(FakeScanner())
    progs = [s for s in slots
             if s["type"] in TVScheduleGenerator._RECONCILE_PROG_TYPES]
    last_end = (g._time_to_minutes(progs[-1]["time"])
                + int(progs[-1]["duration"])) if progs else 0
    return {
        "durations": [int(s["duration"]) for s in progs],
        "prog_ends": g._minutes_to_time(last_end % (24 * 60)),
        "prog_ends_min": last_end,
        "closedown": int(slots[-1]["duration"]),
    }


def scenario(label, make_files, populated, twice=False):
    slots = build_day(FAKE_MEDIA if make_files else DEAD_MEDIA)
    prime_cache(make_files, populated)
    before = shape(slots)
    g = TVScheduleGenerator(FakeScanner())
    g._reconcile_day_timings(slots, "tuesday")
    after = shape(slots)
    print(f"  {label}")
    print(f"    durations : {before['durations']} -> {after['durations']}")
    print(f"    prog ends : {before['prog_ends']} -> {after['prog_ends']}")
    if twice:
        # The docstring promises this pass is idempotent, and the schedule is
        # reconciled again on every edit and every rebuild — a pass that crept
        # a few seconds each time would walk the day off its guide times.
        g._reconcile_day_timings(slots, "tuesday")
        second = shape(slots)
        after["idempotent"] = (second["durations"] == after["durations"]
                               and second["prog_ends"] == after["prog_ends"])
        print(f"    re-run    : {second['durations']} "
              f"({'unchanged' if after['idempotent'] else 'CHANGED'})")
    return after


def main():
    which = "PRE-FIX (HEAD)" if OLD else "REPAIRED"
    print(f"\n{'=' * 64}\n{which} code\n{'=' * 64}")
    results = {}
    print("\n[healthy mount]")
    results["healthy"] = scenario("files present, durations cached", True, True, twice=True)
    print("\n[dead mount, duration cache populated — the Nov 4 state]")
    results["dead_cached"] = scenario("files gone, durations cached", False, True, twice=True)
    print("\n[dead mount, nothing cached — the worst case]")
    results["dead_empty"] = scenario("files gone, cache empty", False, False, twice=True)

    out = SCRATCH / ("shape-old.json" if OLD else "shape-new.json")
    out.write_text(json.dumps(results, indent=2))
    print(f"\nwrote {out.name}")

    if OLD:
        return 0

    # ---- Assertions against the acceptance criteria (repaired code only) ----
    print(f"\n{'=' * 64}\nASSERTIONS\n{'=' * 64}")
    content = [m for _t, _ti, m in LINEUP]
    failures = []

    def check(ok, msg):
        print(f"  [{'PASS' if ok else 'FAIL'}] {msg}")
        if not ok:
            failures.append(msg)

    # 1. Healthy: no slot may be published shorter than its own content.
    h = results["healthy"]
    check(all(d >= c for d, c in zip(h["durations"], content)),
          f"healthy: no slot compressed below its content {h['durations']} vs {content}")

    # 2. The Nov 4 state must now reconcile exactly as a healthy mount does —
    #    that is Fix 2b handing back last-known durations.
    dc = results["dead_cached"]
    check(dc["durations"] == h["durations"],
          f"dead+cached reconciles like healthy ({dc['durations']})")
    check(dc["prog_ends"] == h["prog_ends"],
          f"dead+cached ends at the same time as healthy ({dc['prog_ends']})")

    # 3. Nothing cached either: published timings preserved untouched (Fix 2a).
    de = results["dead_empty"]
    check(de["durations"] == content,
          f"dead+empty preserves the published listing ({de['durations']})")

    for name, r in results.items():
        if "idempotent" in r:
            check(r["idempotent"], f"{name}: reconciling twice changes nothing the second time")

    # 4. No case may end the day's programming before lunchtime — the symptom
    #    the operator actually saw (12:13, then closedown all afternoon).
    for name, r in results.items():
        check(r["prog_ends_min"] >= 15 * 60,
              f"{name}: programming runs past 15:00 (ends {r['prog_ends']})")

    # 5. Compare with the pre-fix run, if it has been made.
    old_file = SCRATCH / "shape-old.json"
    if old_file.exists():
        old = json.loads(old_file.read_text())
        od = old["dead_cached"]
        print(f"\n  pre-fix, dead mount: durations {od['durations']}, "
              f"programming ended {od['prog_ends']}, closedown {od['closedown']} min")
        check(sum(od["durations"]) < sum(dc["durations"]) / 2,
              "the pre-fix code really did collapse the day (and the fix does not)")
        check(od["prog_ends_min"] < 13 * 60,
              f"pre-fix day ended before 13:00, as the operator saw ({od['prog_ends']})")
    else:
        print("\n  (run with --old first to include the before/after comparison)")

    print("\n-- tail room / advert ledger --")
    tail_room_checks(check)

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S)")
        return 1
    print("All assertions passed.")
    return 0



# ---------------------------------------------------------------------------
# Tail room and the advert ledger.
#
# The same "unknown is not zero" fault had a second home. Tail room is
# window - content - breaks, so an unmeasurable programme charged as zero
# seconds declares the WHOLE slot to be empty space at its end — and the
# caller books adverts and filler into that space. That is the other half of
# what the 2026-11-04 outage put on air: not only compressed listings, but
# junk filling the slots. These check the measured path still works and the
# unmeasurable path refuses to invent room.
# ---------------------------------------------------------------------------

def tail_room_checks(check):
    g = TVScheduleGenerator(FakeScanner())
    FAKE_MEDIA.mkdir(parents=True, exist_ok=True)

    film = FAKE_MEDIA / "Tail Room Test.mkv"
    film.write_bytes(b"x")
    st = os.stat(film)
    duration_cache._cache = {
        str(film): {"stamp": f"{st.st_mtime_ns}:{st.st_size}", "seconds": 90 * 60.0}
    }
    # A 120-minute window around a 90-minute programme: 30 minutes of room.
    programs = [
        {"time": "09:00", "duration": 120, "type": "films", "source": "films",
         "title": "Tail Room Test", "media": str(film), "no_breaks": True},
        {"time": "11:00", "duration": 30, "type": "programs", "source": "programs",
         "title": "Next Thing", "media": str(film)},
    ]
    room = g._junction_tail_room_seconds(programs, 1)
    check(room is not None and 1500 <= room <= 1900,
          f"tail room measured for a readable programme: {room}")
    actual = g._actual_tail_room_seconds(programs, 1)
    check(actual is not None and 1500 <= actual <= 1900,
          f"actual tail room measured for a readable programme: {actual}")

    # Now the same day with the programme unmeasurable — a dead mount.
    gone = dict(programs[0], media="/mnt/gone-nas/Movies/Tail Room Test.mkv")
    dead_programs = [gone, programs[1]]
    duration_cache._cache = {}
    check(g._junction_tail_room_seconds(dead_programs, 1) is None,
          "tail room refuses to invent room for an unmeasurable programme")
    check(g._actual_tail_room_seconds(dead_programs, 1) is None,
          "actual tail room refuses to invent room for an unmeasurable programme")

    # The advert ledger must charge something for a spot it cannot measure,
    # or the per-hour cap stops capping.
    spots = ["/mnt/gone-nas/Adverts/a.mp4", "/mnt/gone-nas/Adverts/b.mp4"]
    charged = g._booked_advert_seconds(spots)
    check(charged == 2 * g._RUNDOWN_AVG_SPOT_SECS,
          f"unmeasurable advert spots charged at the typical length, not zero: {charged}")
    check(g._booked_advert_seconds([]) == 0.0, "no spots charges nothing")
    check(g._booked_advert_seconds(None) == 0.0, "absent spot list charges nothing")

if __name__ == "__main__":
    sys.exit(main())
