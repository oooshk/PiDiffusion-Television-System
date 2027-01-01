#!/usr/bin/env python3
"""Move finished downloads out of the staging folder into a folder per series.

The point of the foldering is NOT tidiness — it is addressability. A recurring
slot matches on `directory` (see schedule_generator._pick_next_in_directory),
which is the only matcher that survives a file being moved or its metadata
sidecar being lost, because a folder full of episodes goes on being a folder
full of episodes. A series sitting loose in the staging folder cannot be
booked by a rule at all, and staging is not even a configured media source, so
nothing in it can reach air by any route.

What it deliberately does NOT do:

  * one-offs stay loose. A folder per single edition would manufacture dozens
    of one-episode pseudo-series — the same noise the library already carries
    ~25 of and the UI already hides. --min-episodes (default 3) is the line.
  * nothing is moved while it is still downloading: a .part file is skipped,
    and so is any finished file that still has a .part sibling.
  * nothing is overwritten. A name collision in the destination is reported
    and skipped, never silently replaced.

Every move is written to a manifest next to the staging folder so the whole
run can be walked back with --undo.

    scripts/stage_promote.py                 # dry run — prints the plan
    scripts/stage_promote.py --apply
    scripts/stage_promote.py --undo manifest-20260803-084500.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from series_info import parse_episode_info  # noqa: E402

STAGING = Path("media/downloads/_staging")

import system_paths  # noqa: E402 — after the sys.path insert above

DEST_ROOT = system_paths.promote_dest()
MEDIA_SUFFIXES = {".mp4", ".mkv", ".avi", ".m4v", ".mov", ".ts", ".webm"}

# The trailing "[dQw4w9WgXcQ]" yt-dlp appends, and any bracketed aside, so a
# fallback series name isn't cut short by one.
_YTID_RE = re.compile(r"\s*[\[(][A-Za-z0-9_-]{11}[\])]\s*$")

# Where a title stops and the edition begins, for files the episode parser
# can't read at all: "Family Fortunes-The Anwylls Vs The Witesides",
# "The Krypton Factor - Full Episode (21.09.1977)". Splitting there is what
# groups those 51 and 7 files into one series each instead of leaving them
# looking like 58 unrelated programmes.
_EDITION_SPLIT_RE = re.compile(
    r"\s*(?:-|–|—|\(|\[|｜|\||：|:|\bFull Episode\b|\bTX\b|\bRX\b|\d{1,2}[./]\d{1,2}[./]\d{2,4})",
    re.IGNORECASE,
)


def series_of(path: Path) -> str | None:
    """The series a staged file belongs to — the parsed series name where the
    filename carries an episode code, else the title text before the edition.
    None when there is nothing usable to group on."""
    info = parse_episode_info(path.name, str(path))
    if info and info["series"].strip():
        return info["series"].strip()
    stem = _YTID_RE.sub("", path.stem)
    head = _EDITION_SPLIT_RE.split(stem, maxsplit=1)[0]
    head = " ".join(head.replace("_", " ").split()).strip(" -–—:：")
    return head if len(head) >= 3 else None


def folder_name(series: str) -> str:
    """A series name made safe to use as a directory on the NAS share."""
    name = re.sub(r'[<>:"/\\|?*]', "", series).strip(" .")
    return name or "Unsorted"


def staged_files() -> tuple[list[Path], list[Path]]:
    """(promotable files, files skipped because they're still downloading)."""
    if not STAGING.is_dir():
        raise SystemExit(f"no staging folder at {STAGING}")
    entries = list(STAGING.iterdir())
    in_flight = {e.name[: -len(".part")] for e in entries if e.suffix == ".part"}
    ready, busy = [], []
    for e in sorted(entries):
        if not e.is_file() or e.suffix.lower() not in MEDIA_SUFFIXES:
            continue
        (busy if e.name in in_flight else ready).append(e)
    return ready, busy


def plan(min_episodes: int) -> tuple[dict[str, list[Path]], dict[str, list[Path]], list[Path]]:
    """(groups to promote, groups left loose, files with no series at all)."""
    ready, _ = staged_files()
    groups: dict[str, list[Path]] = defaultdict(list)
    orphans: list[Path] = []
    for f in ready:
        s = series_of(f)
        if s:
            groups[s].append(f)
        else:
            orphans.append(f)
    promote = {k: v for k, v in groups.items() if len(v) >= min_episodes}
    leave = {k: v for k, v in groups.items() if len(v) < min_episodes}
    return promote, leave, orphans


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true",
                    help="actually move the files (default is a dry run)")
    ap.add_argument("--min-episodes", type=int, default=3,
                    help="fewest files that justify a folder (default 3)")
    ap.add_argument("--only", action="append", default=[],
                    help="promote only this series (repeatable)")
    ap.add_argument("--undo", metavar="MANIFEST",
                    help="move everything in a manifest back to staging")
    args = ap.parse_args()

    if args.undo:
        return undo(Path(args.undo), args.apply)

    promote, leave, orphans = plan(args.min_episodes)
    if args.only:
        wanted = {o.strip().lower() for o in args.only}
        promote = {k: v for k, v in promote.items() if k.strip().lower() in wanted}

    _, busy = staged_files()
    moves: list[tuple[Path, Path]] = []
    collisions: list[tuple[Path, Path]] = []
    for series in sorted(promote):
        dest_dir = DEST_ROOT / folder_name(series)
        existing = len(list(dest_dir.glob("*"))) if dest_dir.is_dir() else 0
        print(f"\n{series}  ->  {dest_dir}"
              f"{f'   (folder exists, {existing} files)' if existing else '   (new folder)'}")
        for f in sorted(promote[series]):
            target = dest_dir / f.name
            if target.exists():
                collisions.append((f, target))
                print(f"    SKIP (already there)  {f.name[:72]}")
            else:
                moves.append((f, target))
                print(f"    {f.name[:78]}")

    print("\n" + "=" * 72)
    print(f"{len(moves)} files would move into {len(promote)} folders")
    if collisions:
        print(f"{len(collisions)} skipped — a file of that name is already at the destination")
    if busy:
        print(f"{len(busy)} skipped — still downloading")
    if leave:
        n = sum(len(v) for v in leave.values())
        print(f"{n} files in {len(leave)} groups left loose "
              f"(fewer than {args.min_episodes} episodes): "
              + ", ".join(sorted(leave)[:8]) + ("..." if len(leave) > 8 else ""))
    if orphans:
        print(f"{len(orphans)} files with no readable series name, left loose")

    if not args.apply:
        print("\nDRY RUN — nothing moved. Re-run with --apply.")
        return 0
    if not moves:
        print("\nnothing to move.")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    manifest = STAGING.parent / f"promote-manifest-{stamp}.json"
    done: list[dict[str, str]] = []
    failed = 0
    for src, dst in moves:
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():          # re-check: the race is cheap to lose
                print(f"  SKIP (appeared at destination) {src.name}")
                continue
            src.rename(dst)
            done.append({"from": str(src), "to": str(dst)})
        except Exception as e:        # noqa: BLE001
            failed += 1
            print(f"  FAILED {src.name}: {e}")
    manifest.write_text(json.dumps({"moved_at": stamp, "moves": done}, indent=2))
    print(f"\nmoved {len(done)} files"
          + (f", {failed} failed" if failed else "")
          + f"\nmanifest: {manifest}")
    drop_scan_cache()
    print("Now rescan the library so the new folders are seen:\n"
          "  venv/bin/python3 -c \"import series_library; "
          "print(series_library.scan()['updated_at'])\"")
    return 1 if failed else 0


def drop_scan_cache() -> None:
    """Invalidate the destination source's cached file listing.

    media_scanner's disk cache (cache/media_scan/<source>.json) is only ever
    invalidated by its 30-minute TTL or by the source's configured PATH
    changing — never by the directory's CONTENTS changing. So a promote is
    invisible to schedule generation for up to half an hour afterwards, and
    every rule aimed at a new folder reports "has no matching media" and
    silently doesn't fire. Dropping it here is the difference between the
    move taking effect now and appearing to have done nothing.
    """
    try:
        sources = json.loads(Path("config/media_sources.json").read_text())["sources"]
    except Exception as e:  # noqa: BLE001
        print(f"  (could not read media sources to clear scan cache: {e})")
        return
    dest = str(DEST_ROOT)
    for src in sources:
        if str(src.get("path", "")).rstrip("/") != dest.rstrip("/"):
            continue
        cache = Path("cache/media_scan") / f"{src['name']}.json"
        if cache.exists():
            cache.unlink()
            print(f"  cleared scan cache for source {src['name']!r}")
        return
    print(f"  (no configured source at {dest} — scan cache left alone)")


def undo(manifest_path: Path, apply: bool) -> int:
    data = json.loads(manifest_path.read_text())
    moves = data.get("moves", [])
    print(f"{len(moves)} files to move back to staging")
    if not apply:
        for m in moves[:20]:
            print(f"  {Path(m['to']).name[:78]}")
        print("\nDRY RUN — nothing moved. Re-run with --apply.")
        return 0
    back = 0
    for m in moves:
        src, dst = Path(m["to"]), Path(m["from"])
        if not src.exists() or dst.exists():
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            back += 1
        except Exception as e:  # noqa: BLE001
            print(f"  FAILED {src.name}: {e}")
    print(f"moved {back} files back")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
