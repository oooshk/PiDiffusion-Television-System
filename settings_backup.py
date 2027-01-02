"""Export and re-import this install's settings.

The settings are the `config/**/*.json` files, and they are gitignored — only the
`*.example.json` templates are committed. That means upgrading in place with
`git pull` already leaves them alone; what they do not survive is a fresh
clone, a move to another machine, or a dead card. This is that gap.

One implementation, two front ends: the web UI (app.py's /api/settings/*) and
scripts/settings_backup.sh, which is a thin wrapper around this module so the
two cannot drift apart.

RESTORE IS THE DANGEROUS DIRECTION and is written accordingly. An archive may
have come from anywhere — uploaded through the browser by someone who did not
make it — so members are not trusted: `extract()` refuses absolute paths,
anything containing `..`, symlinks, hard links, devices, and any path outside
`config/**/*.json` and `metadata/`. A plain `tarfile.extractall()` here would let
a crafted archive write anywhere the service account can reach.
"""

from __future__ import annotations

import logging
import re
import tarfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent
BACKUP_DIR = ROOT / "backups"

# Everything an archive is allowed to contain. `config/*.json` is the settings
# proper; `metadata/` is the per-file library metadata (tags, ratings,
# watersheds), which is optional because it can be large.
_CONFIG_DIR = "config"
_METADATA_DIR = "metadata"

# Local rollback copies (config/schedule.json.preweek-…) and the committed
# templates are not settings — the first are noise, the second come from git.
_EXCLUDE_SUFFIXES = (".example.json",)
_ROLLBACK_RE = re.compile(r"\.json\.")

_NAME_RE = re.compile(r"^tvstation-settings-[0-9]{8}-[0-9]{6}\.tar\.gz$")
_PRE_RESTORE_RE = re.compile(r"^pre-restore-[0-9]{8}-[0-9]{6}\.tar\.gz$")


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


# Never in a backup, never restored from one: the login's password hash,
# session secret and paired-device tokens belong to this box, as does the key
# of the second script server and the YouTube login for downloads. A backup is a
# file people copy around, and restoring one must not change who can log in.
_PRIVATE_FILES = ("auth.json", "script_writers.json", "youtube_login.json")


def _settings_files(with_metadata: bool = False) -> List[Path]:
    # Every settings file under config/, subfolders included: each extra
    # channel's own folder (config/channels/channel-4/ — its schedule, one-off
    # days, special days, teletext pages), schedule history (catch-up) and the
    # VCR library. Only the top level used to be taken, so a second channel's
    # whole setup was missing from every backup (found 2026-12-14).
    out = sorted(p for p in (ROOT / _CONFIG_DIR).rglob("*.json")
                 if p.is_file() and not p.name.endswith(_EXCLUDE_SUFFIXES)
                 and not _ROLLBACK_RE.search(p.name)
                 and not (p.parent == ROOT / _CONFIG_DIR and p.name in _PRIVATE_FILES))
    if with_metadata and (ROOT / _METADATA_DIR).is_dir():
        out.append(ROOT / _METADATA_DIR)
    return out


def create(with_metadata: bool = False, prefix: str = "tvstation-settings") -> Path:
    """Write an archive of the current settings. Returns its path."""
    items = _settings_files(with_metadata)
    if not items:
        raise RuntimeError("No live config/*.json to back up")
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    archive = BACKUP_DIR / f"{prefix}-{_stamp()}.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        for item in items:
            tf.add(item, arcname=item.relative_to(ROOT).as_posix())
    return archive


def listing() -> List[Dict[str, Any]]:
    """Archives on disk, newest first."""
    if not BACKUP_DIR.is_dir():
        return []
    out = []
    for p in BACKUP_DIR.glob("*.tar.gz"):
        try:
            st = p.stat()
        except OSError:
            continue
        out.append({
            "name": p.name,
            "bytes": st.st_size,
            "modified": st.st_mtime,
            # A safety copy taken automatically before a restore, rather than
            # one the operator asked for — worth showing differently.
            "automatic": bool(_PRE_RESTORE_RE.match(p.name)),
        })
    return sorted(out, key=lambda d: d["modified"], reverse=True)


def resolve(name: str) -> Path:
    """A path inside BACKUP_DIR for `name`, or raise. Never let a caller-
    supplied name escape the directory — this is reached straight from a URL."""
    if not (_NAME_RE.match(name) or _PRE_RESTORE_RE.match(name)):
        raise ValueError("Not a settings archive name")
    path = (BACKUP_DIR / name).resolve()
    if path.parent != BACKUP_DIR.resolve() or not path.is_file():
        raise ValueError("No such archive")
    return path


def _checked_members(tf: tarfile.TarFile) -> List[tarfile.TarInfo]:
    """The members we are willing to write, or raise on the first bad one.

    Refuses anything that is not a plain file or directory (symlinks and hard
    links can redirect a write outside the tree), anything absolute or
    containing `..`, and anything outside config/**/*.json and metadata/."""
    ok: List[tarfile.TarInfo] = []
    for m in tf.getmembers():
        if m.issym() or m.islnk() or m.ischr() or m.isblk() or m.isfifo():
            raise ValueError(f"Archive contains a link or device: {m.name}")
        if not (m.isreg() or m.isdir()):
            raise ValueError(f"Archive contains an unsupported entry: {m.name}")
        p = PurePosixPath(m.name)
        if p.is_absolute() or ".." in p.parts or not p.parts:
            raise ValueError(f"Unsafe path in archive: {m.name}")
        top = p.parts[0]
        if top == _CONFIG_DIR:
            # config/…/<something>.json and nothing else — not a template,
            # not a rollback copy, no hidden or odd path parts.
            if m.isdir():
                continue
            name = p.parts[-1]
            if len(p.parts) == 2 and name in _PRIVATE_FILES:
                continue                 # skipped quietly, never written

            if len(p.parts) < 2 or not name.endswith(".json") \
                    or name.endswith(_EXCLUDE_SUFFIXES) or _ROLLBACK_RE.search(name) \
                    or any(part.startswith(".") or not part for part in p.parts[1:]):
                raise ValueError(f"Not a settings file: {m.name}")
        elif top != _METADATA_DIR:
            raise ValueError(f"Archive reaches outside config/ and metadata/: {m.name}")
        ok.append(m)
    if not ok:
        raise ValueError("Archive contains no settings")
    return ok


def restore(archive: Path, safety_copy: bool = True) -> Dict[str, Any]:
    """Replace the live settings with the archive's. Returns what happened.

    Takes its own archive of what it is about to overwrite first, so a restore
    is itself reversible."""
    with tarfile.open(archive, "r:gz") as tf:
        members = _checked_members(tf)
        saved: Optional[Path] = None
        if safety_copy and _settings_files():
            saved = create(with_metadata=False, prefix="pre-restore")
        tf.extractall(ROOT, members=members)
    return {
        "restored": [m.name for m in members if m.isreg()],
        "safety_copy": saved.name if saved else None,
    }


def _cli() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Back up / restore station settings")
    sub = ap.add_subparsers(dest="action", required=True)
    b = sub.add_parser("backup"); b.add_argument("--with-metadata", action="store_true")
    sub.add_parser("list")
    r = sub.add_parser("restore"); r.add_argument("archive")
    s = sub.add_parser("show"); s.add_argument("archive")
    a = ap.parse_args()

    if a.action == "backup":
        p = create(with_metadata=a.with_metadata)
        print(f"Wrote {p} ({p.stat().st_size // 1024} KB)")
        if not a.with_metadata:
            print("  (library metadata NOT included — pass --with-metadata to add it)")
    elif a.action == "list":
        rows = listing()
        if not rows:
            print("No archives in backups/")
        for d in rows:
            print(f"  {d['name']}  {d['bytes'] // 1024:>6} KB"
                  f"{'  (auto pre-restore)' if d['automatic'] else ''}")
    elif a.action == "show":
        with tarfile.open(a.archive, "r:gz") as tf:
            for m in tf.getmembers():
                print(" ", m.name)
    elif a.action == "restore":
        res = restore(Path(a.archive))
        print(f"Restored {len(res['restored'])} file(s)")
        if res["safety_copy"]:
            print(f"Previous settings saved as backups/{res['safety_copy']}")
        print("Restart the station for it to take effect:  sudo systemctl restart tvstation")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
