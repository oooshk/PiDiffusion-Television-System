"""Filesystem paths that differ between installs.

These used to be constants scattered through app.py, storage_offload.py,
nas_servers.py and scripts/ — every one of them hard-coded to the mount points
of the machine this station grew up on, including one that carried the
operator's own username. A clean clone on someone else's box inherited all of
it and had to be edited in five places to boot.

They now live in `config/system_paths.json`, which is gitignored and seeded
from the committed `config/system_paths.example.json` on first run — the same
split every other config in this project already uses, so a fresh clone gets
generic defaults and nobody's real layout reaches git.

Read fresh on each call rather than cached at import, matching
teletext_config: these are consulted a handful of times per operation (a mount
check, an offload), never in a per-frame path, and an operator editing the
file should not have to restart the station to see it take effect.
"""

from __future__ import annotations

import glob
import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)

# Anchored to this module's own directory rather than the process CWD, so a
# helper in scripts/ run from anywhere reads the same file the app does. A
# relative path would silently fall back to the generic defaults and, for
# something like stage_promote, file real media into the wrong place.
_CONFIG_PATH = Path(__file__).resolve().parent / "config" / "system_paths.json"

# Deliberately generic — a station that has not been configured should look
# obviously unconfigured, not silently inherit someone else's NAS layout.
_DEFAULTS: Dict[str, Any] = {
    "library_nas_mount": "/mnt/nas",
    "storage_nas_mount": "/mnt/nas-storage",
    "storage_subdir": "tvstation-storage",
    "promote_dest": "/mnt/nas-storage/Programmes",
    "managed_mount_prefix": "/mnt/nas-slot-",
    "smb_credentials_prefix": "~/.smb-nas-slot",
}


def load() -> Dict[str, Any]:
    cfg = dict(_DEFAULTS)
    try:
        raw = json.loads(_CONFIG_PATH.read_text())
        if isinstance(raw, dict):
            # `_`-prefixed keys are the inline documentation in the example
            # template, not settings.
            cfg.update({k: v for k, v in raw.items() if not k.startswith("_")})
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001 — a broken file must not stop playout
        logger.exception("Could not read %s — using defaults", _CONFIG_PATH)
    return cfg


def get(key: str) -> str:
    """One setting, with `~` expanded so a path under the service account's
    home works whoever that account is."""
    value = load().get(key, _DEFAULTS.get(key, ""))
    return str(Path(str(value)).expanduser()) if str(value).startswith("~") else str(value)


def path(key: str) -> Path:
    return Path(get(key))


def library_nas_mount() -> Path:
    """The share holding the media library."""
    return path("library_nas_mount")


def storage_nas_mount() -> Path:
    """The share this station offloads its own generated data to."""
    return path("storage_nas_mount")


def storage_root() -> Path:
    """Where that offloaded data actually lands."""
    return storage_nas_mount() / get("storage_subdir")


def promote_dest() -> Path:
    return path("promote_dest")


def nas_reconnect_wrappers(pattern: str = "/usr/local/bin/tvstation-reconnect-nas*.sh") -> List[Tuple[str, str]]:
    """The installed reconnect scripts whose share this machine still has, each
    with the state of its automount ("active", "failed", ...).

    A script outlives its share: the one for the NAS retired on 2026-12-02 is
    still installed, and it was the only one the station ran by itself. On 8 and
    9 December it "reconnected" that four times while the films' share stalled."""
    out = []
    for script in sorted(glob.glob(pattern)):
        try:
            unit = re.search(r"[\w\\-]+\.automount", Path(script).read_text())
            if not unit:
                continue
            r = subprocess.run(["systemctl", "show", "-p", "LoadState", "-p", "ActiveState", unit[0]],
                               capture_output=True, text=True, timeout=10)
            state = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
        except Exception:  # noqa: BLE001 — a script that cannot be judged is not run by itself
            logger.warning("Could not check %s", script, exc_info=True)
            continue
        if state.get("LoadState") == "loaded":
            out.append((script, state.get("ActiveState") or ""))
    return out


def managed_mount_point(slot: int | str) -> str:
    """Mount point for a UI-added NAS in `slot`. Must agree with the installed
    tvstation-mount-nas.sh wrapper, which does the actual mounting."""
    return f"{get('managed_mount_prefix')}{slot}"


def smb_credentials_file(slot: int | str) -> Path:
    return Path(f"{get('smb_credentials_prefix')}{slot}")
