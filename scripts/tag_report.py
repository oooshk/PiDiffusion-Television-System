"""How the library's tags are actually distributed — how many items carry any
tag at all, and the 30 most-used tags with whether each is canonical
(tag_taxonomy). Read-only; useful for spotting near-duplicate tags that should
be folded into a canonical one.

Run from the project root:  ./venv/bin/python scripts/tag_report.py
"""

from pathlib import Path
from collections import defaultdict
import os
import sys

os.chdir(Path(__file__).resolve().parents[1])
sys.path.insert(0, os.getcwd())

from media_scanner import MediaScanner          # noqa: E402
import tag_taxonomy as T                         # noqa: E402
sc = MediaScanner(Path("config/media_sources.json"))
counts = defaultdict(int); total = tagged = 0
for name in sc.sources:
    try:
        items = sc.get_items_with_metadata(name)
    except Exception as e:
        print("skip", name, e); continue
    for it in items:
        total += 1
        tags = T.normalize_tags((it.get("metadata") or {}).get("tags") or [])
        if tags: tagged += 1
        for t in tags: counts[t] += 1
print("total items=%d  tagged=%d  distinct tags=%d" % (total, tagged, len(counts)))
for t, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:30]:
    flag = "  (canonical)" if T.is_canonical(t) else ""
    print("  %4d  %s%s" % (c, t, flag))
