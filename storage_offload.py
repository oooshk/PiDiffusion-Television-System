"""Move the station's own runtime storage between the local disk and a network NAS.

This is NOT the curated media library (films/programmes already live on the
existing NAS, configured via media_sources.json) — it's the Pi's own working
files: YouTube downloads staging, generated program-profile recordings, the
period archive copy, and the render/graphics caches.

Storage paths are hardcoded as relative Path("cache"), Path("graphics"),
Path("media/downloads") etc. across a dozen+ modules (playout/asset_pipeline.py,
playout/clock_ident.py, youtube_download.py, ...). Rather than refactor every
call site to read from config, each category's path is swapped between a real
local directory ("local") and a symlink into the NAS mount ("remote") — every
existing hardcoded path keeps working unmodified either way.
"""

import json
import os
import shutil
from pathlib import Path

import nas_servers

import system_paths

# Both come from config/system_paths.json (gitignored, seeded from the
# committed example) rather than being hard-coded to this station's own mount
# layout — see system_paths.py. Resolved at import, as before: a mount point
# does not move under a running process, and the offload helpers below read
# these constants directly.
NAS_MOUNT_POINT = system_paths.storage_nas_mount()
# The default server's storage root. Any registered NAS can host a category now
# (see storage_root_for / migrate's `server`); this stays as the default so an
# unspecified server means what it always did.
NAS_STORAGE_ROOT = system_paths.storage_root()

# `risky=True` categories are read live during air (direct_playout.py plays
# straight out of cache/, and graphics/ holds idents/testcards/generated
# cards) — a NAS hiccup here can black the screen the same way the watchdog
# work exists to prevent. `risky=False` categories are only read the way the
# existing library NAS already is: whole-file sequential reads, proven safe.
CATEGORIES = {
    "downloads": {"path": Path("media/downloads"), "label": "YouTube downloads (staging)", "risky": False},
    "cache": {"path": Path("cache"), "label": "Render cache", "risky": True},
    "graphics": {"path": Path("graphics"), "label": "Generated graphics", "risky": True},
}


def _load_extra_categories() -> None:
    """A box can list more folders here -- e.g. archives left by features it
    no longer uses -- in config/storage_categories.json:
    {"name": {"path": "media/x", "label": "...", "risky": false}}. Always
    read-only archives as far as the station goes; the built-ins win."""
    try:
        extra = json.loads(Path("config/storage_categories.json").read_text())
    except (OSError, ValueError):
        return
    for name, cfg in (extra or {}).items():
        if name in CATEGORIES or not isinstance(cfg, dict) or not cfg.get("path"):
            continue
        CATEGORIES[name] = {"path": Path(cfg["path"]), "label": str(cfg.get("label") or name),
                            "risky": bool(cfg.get("risky", False))}


_load_extra_categories()


def nas_reachable() -> bool:
    return os.path.ismount(str(NAS_MOUNT_POINT))


def storage_root_for(mount_point) -> Path:
    """Where this app keeps its runtime storage on a given NAS mount. Same
    "tvstation-storage" subdirectory on every server, so a category can be moved
    between servers without the layout changing."""
    return Path(mount_point) / "tvstation-storage"


def available_servers() -> list:
    """The NAS servers a category could currently be moved TO — mounted ones
    only, since migrating to an unreachable share would just fail. Each entry is
    {name, mount_point}, for the UI's "which NAS?" picker."""
    return [{"name": s["name"], "mount_point": s["mount_point"]}
            for s in nas_servers.load_servers()
            if s.get("mounted") and s.get("mount_point")]


def _resolve_server(server) -> Path:
    """Turn a server name OR mount point into a verified mount point. None means
    the Pi's own runtime NAS (NAS_MOUNT_POINT) — the only choice there used to
    be, so an unspecified server keeps the original behaviour."""
    if server in (None, ""):
        if not nas_reachable():
            raise RuntimeError(f"{NAS_MOUNT_POINT} is not mounted — is the NAS reachable?")
        return NAS_MOUNT_POINT
    for s in nas_servers.load_servers():
        if server in (s.get("name"), s.get("mount_point")):
            mp = s.get("mount_point")
            if not (mp and os.path.ismount(mp)):
                raise RuntimeError(f"'{s.get('name')}' is not currently mounted")
            return Path(mp)
    raise RuntimeError(f"No NAS server matching '{server}'")


def _server_name_for(path: Path):
    """Which registered server a resolved storage path sits on, if any — matched
    by mount point so the UI can name the server a category currently lives on
    rather than just saying "remote"."""
    best = None
    for s in nas_servers.load_servers():
        mp = s.get("mount_point")
        if not mp:
            continue
        try:
            if path == Path(mp) or Path(mp) in path.parents:
                # Longest match wins, so /mnt/nas/media beats /mnt/nas.
                if best is None or len(str(mp)) > len(str(best[1])):
                    best = (s.get("name"), mp)
        except (OSError, ValueError):
            continue
    return best or (None, None)


def _dir_size(path: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += (Path(dirpath) / name).lstat().st_size
            except OSError:
                pass
    return total


def category_status(name: str) -> dict:
    cfg = CATEGORIES[name]
    p = cfg["path"]
    server = mount_point = None
    if p.is_symlink():
        target = p.resolve()
        reachable = target.exists()
        state = "remote"
        size = _dir_size(target) if reachable else 0
        # WHICH server, not just "remote" — with more than one NAS registered,
        # "remote" alone doesn't tell you where your files actually are.
        server, mount_point = _server_name_for(target)
    elif p.is_dir():
        state = "local"
        reachable = True
        size = _dir_size(p)
    else:
        state = "missing"
        reachable = False
        size = 0
    return {
        "category": name,
        "label": cfg["label"],
        "risky": cfg["risky"],
        "state": state,
        "reachable": reachable,
        "size_bytes": size,
        "server": server,
        "mount_point": mount_point,
    }


def all_status() -> list:
    return [category_status(name) for name in CATEGORIES]


def disk_overview() -> list:
    """Total/used/free space for the Pi's own disk plus every currently-
    mounted NAS server — one read-only df-style call per filesystem, no
    privileged access needed (shutil.disk_usage works on any mounted path)."""
    overview = []
    total, used, free = shutil.disk_usage("/")
    overview.append({
        "name": "This box (local disk)",
        "path": "/",
        "total_bytes": total, "used_bytes": used, "free_bytes": free,
    })
    for s in nas_servers.load_servers():
        mount_point = s.get("mount_point")
        if not (mount_point and s.get("mounted")):
            continue
        try:
            total, used, free = shutil.disk_usage(mount_point)
        except OSError:
            continue
        overview.append({
            "name": s["name"],
            "path": mount_point,
            "total_bytes": total, "used_bytes": used, "free_bytes": free,
        })
    return overview


def _move_tree(src: Path, dst: Path) -> None:
    """Move everything from src into dst, merging if dst already has content
    from a previous round trip (rather than assuming a clean destination)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        shutil.move(str(src), str(dst))
        return
    for item in src.iterdir():
        target = dst / item.name
        if item.is_dir() and not item.is_symlink():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            if target.exists():
                target.unlink()
            shutil.copy2(item, target)
    shutil.rmtree(src)


def migrate(name: str, target: str, confirm_risk: bool = False, server=None) -> None:
    """Move one category to `target` ("local" or "remote"). Raises on any
    problem; caller (app.py) is responsible for running this off the request
    thread and reporting progress/errors via its own job-state dict, same
    pattern as youtube_download.download_url().

    `server` picks WHICH NAS "remote" means — a registered server's name or its
    mount point. None keeps the original behaviour (the Pi's own runtime NAS at
    NAS_MOUNT_POINT), so existing callers are unaffected. Moving a category
    that's already remote to a DIFFERENT server relocates it there."""
    if name not in CATEGORIES:
        raise ValueError(f"unknown storage category: {name}")
    if target not in ("local", "remote"):
        raise ValueError("target must be 'local' or 'remote'")
    cfg = CATEGORIES[name]
    if cfg["risky"] and not confirm_risk:
        raise ValueError(
            f"'{name}' is read live during air — pass confirm_risk to move it anyway")

    link_path = cfg["path"]

    if target == "remote":
        mount_point = _resolve_server(server)
        storage_root = storage_root_for(mount_point)
        remote_target = storage_root / name
        if link_path.is_symlink():
            current = link_path.resolve()
            if current == remote_target:
                return                      # already on this exact server
            # Remote -> a DIFFERENT remote: relocate rather than refusing. Move
            # via the new location directly; the symlink is repointed only once
            # the files are across, so an interrupted move leaves the link still
            # pointing at real files.
            storage_root.mkdir(parents=True, exist_ok=True)
            if current.exists():
                _move_tree(current, remote_target)
            else:
                remote_target.mkdir(parents=True, exist_ok=True)
            link_path.unlink()
            link_path.symlink_to(remote_target, target_is_directory=True)
            return
        storage_root.mkdir(parents=True, exist_ok=True)
        if link_path.exists():
            _move_tree(link_path, remote_target)
        else:
            remote_target.mkdir(parents=True, exist_ok=True)
        link_path.symlink_to(remote_target, target_is_directory=True)
    else:  # target == "local"
        if not link_path.is_symlink():
            return  # already local
        remote_target = link_path.resolve()
        link_path.unlink()
        link_path.mkdir(parents=True, exist_ok=True)
        if remote_target.exists():
            _move_tree(remote_target, link_path)
