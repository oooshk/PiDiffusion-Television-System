#!/usr/bin/env python3
"""Rename a media source everywhere the station keeps its name.

A source's name is a key, not a label: schedules, recurring slots, the series
library, inserted breaks and the day history all name it, the item details live
in metadata/<name>/ (and point at their thumbnails as thumbnails/<name>/...),
and the scan cache is cache/media_scan/<name>.json. Renaming only the entry in
media_sources.json would orphan all of that.

    venv/bin/python scripts/rename_source.py "Old Name" "New Name"            # dry run
    venv/bin/python scripts/rename_source.py "Old Name" "New Name" --apply    # do it

--apply refuses while tvstation.service is running: the station holds these
files in memory and would write the old name back. Stop it first. Before
changing anything it writes backups/rename-source-<stamp>.tar.gz with every
file it is about to touch.

Settings backups (*.json.bak-..., *.json.pre...) are left alone on purpose:
they are snapshots of the past and restoring one should give the past back.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _live_json(root: Path):
    """Live settings files: config/**/*.json, never the *.json.<backup> copies."""
    for p in sorted((root / "config").rglob("*.json")):
        if p.is_file():
            yield p


def plan(old: str, new: str, root: Path = ROOT) -> dict:
    """Everything that would change. Reads only."""
    needle = f'"{old}"'
    path_part = f"/{old}/"
    edits = []          # (file, count)
    for p in _live_json(root):
        t = p.read_text(errors="replace")
        n = t.count(needle) + t.count(path_part)
        if n:
            edits.append((p, n))
    meta_dir = root / "metadata" / old
    if meta_dir.is_dir():
        for p in sorted(meta_dir.rglob("*.json")):
            t = p.read_text(errors="replace")
            n = t.count(needle) + t.count(f"thumbnails/{old}/")
            if n:
                edits.append((p, n))
    moves = [(root / d / old, root / d / new) for d in ("metadata", "thumbnails")
             if (root / d / old).exists()]
    scan = root / "cache" / "media_scan" / f"{old}.json"
    if scan.exists():
        # Each cached item carries its source name too.
        n = scan.read_text(errors="replace").count(needle)
        if n:
            edits.append((scan, n))
        moves.append((scan, scan.with_name(f"{new}.json")))
    clashes = [str(dst) for _, dst in moves if dst.exists()]
    return {"edits": edits, "moves": moves, "clashes": clashes}


def _replace(text: str, old: str, new: str) -> str:
    # The name as a whole JSON string, and as a folder in a stored path
    # (thumbnails/<name>/...). Nothing else: a title that merely contains the
    # words is left alone.
    return text.replace(f'"{old}"', f'"{new}"').replace(f"/{old}/", f"/{new}/") \
               .replace(f'"thumbnails/{old}/', f'"thumbnails/{new}/')


def apply(old: str, new: str, root: Path = ROOT) -> dict:
    pl = plan(old, new, root)
    if pl["clashes"]:
        raise SystemExit(f"refusing: already exists: {pl['clashes']}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = root / "backups" / f"rename-source-{stamp}.tar.gz"
    backup.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(backup, "w:gz") as tar:
        for p, _ in pl["edits"]:
            tar.add(p, arcname=str(p.relative_to(root)))
        for src, _ in pl["moves"]:
            if src.is_file():
                tar.add(src, arcname=str(src.relative_to(root)))
    for p, _ in pl["edits"]:
        t = p.read_text()
        tmp = p.with_name(p.name + ".rename-tmp")
        tmp.write_text(_replace(t, old, new))
        tmp.replace(p)
    for src, dst in pl["moves"]:
        src.rename(dst)
    return {"backup": str(backup), "files": len(pl["edits"]),
            "names": sum(n for _, n in pl["edits"]), "moved": [str(d) for _, d in pl["moves"]]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("old")
    ap.add_argument("new")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    if a.old == a.new or not a.new.strip() or "/" in a.new:
        raise SystemExit("new name must be different, non-empty and contain no '/'")
    if a.apply:
        active = subprocess.run(["systemctl", "is-active", "tvstation.service"],
                                capture_output=True, text=True).stdout.strip()
        if active == "active":
            raise SystemExit("tvstation.service is running: stop it first")
        r = apply(a.old, a.new)
        print(f"renamed in {r['files']} files ({r['names']} mentions); moved {r['moved']}")
        print(f"backup: {r['backup']}")
        return 0
    pl = plan(a.old, a.new)
    cfg = [(p, n) for p, n in pl["edits"] if "/metadata/" not in str(p)]
    meta = [n for p, n in pl["edits"] if "/metadata/" in str(p)]
    for p, n in cfg:
        print(f"  {n:5d}  {p.relative_to(ROOT)}")
    print(f"  {sum(meta):5d}  in {len(meta)} item-detail files under metadata/{a.old}/")
    for s, d in pl["moves"]:
        print(f"  move  {s.relative_to(ROOT)}  ->  {d.relative_to(ROOT)}")
    if pl["clashes"]:
        print("CLASH, would refuse:", pl["clashes"])
    print("dry run: nothing changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
