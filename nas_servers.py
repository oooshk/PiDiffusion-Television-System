"""Registry of network storage servers the station knows about.

Purely descriptive for the two pre-existing entries — mounting/credentials
for those happen at the OS level (fstab), set up once via a
docs/system-actions-setup-*.sh script (same pattern as the Reconnect NAS /
Reboot buttons). This module reports what's configured and whether it's
currently reachable, for the "NAS Servers" panel and to pre-fill the Media
Source add-modal's path field.

It ALSO supports adding new servers straight from the UI, into a fixed pool
of "slots" (2, 3, 4 — slot 1 is the main one, already mounted).
That needs one narrowly-scoped privileged helper
(/usr/local/bin/tvstation-mount-nas.sh, installed by
docs/system-actions-setup-nas-generic.sh) since mounting a share means
editing /etc/fstab, which this unprivileged app process can't do itself.
"""

import json
import os
import subprocess
from pathlib import Path

import system_paths

_CONFIG_PATH = Path("config/nas_servers.json")

_MOUNT_SCRIPT = "/usr/local/bin/tvstation-mount-nas.sh"
_SLOTS = (2, 3, 4)


def load_servers() -> list:
    if not _CONFIG_PATH.exists():
        return []
    try:
        data = json.loads(_CONFIG_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    servers = data.get("servers", [])
    for s in servers:
        mp = s.get("mount_point")
        s["mounted"] = bool(mp and os.path.ismount(mp))
    return servers


def _save_servers(servers: list) -> None:
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_PATH.write_text(json.dumps({"servers": servers}, indent=2))


def _next_free_slot(servers: list) -> "int | None":
    used = {s.get("slot") for s in servers if s.get("slot")}
    for slot in _SLOTS:
        if slot not in used:
            return slot
    return None


def add_server(name: str, host: str, share: str, auth: str,
                username: str = None, password: str = None) -> dict:
    """Mount a new NAS server into the next free slot (2-4) and register it.
    Raises RuntimeError with a clear message on any failure — the caller
    (app.py) turns that into an HTTP error response.

    Needs the one-time setup script to have been run
    (docs/system-actions-setup-nas-generic.sh) — if the privileged mount
    script isn't installed yet, this fails with a message saying so rather
    than hanging on a sudo password prompt that will never come (same
    pattern as the existing reconnect-nas/reboot endpoints)."""
    if not os.path.exists(_MOUNT_SCRIPT):
        raise RuntimeError(
            "Not set up yet — run docs/system-actions-setup-nas-generic.sh once via SSH first")
    if auth not in ("guest", "credentials"):
        raise RuntimeError("auth must be 'guest' or 'credentials'")
    name = (name or "").strip()
    host = (host or "").strip()
    share = (share or "").strip()
    if not name or not host or not share:
        raise RuntimeError("name, host, and share are required")

    servers = load_servers()
    if any(s.get("name") == name for s in servers):
        raise RuntimeError(f"A server named '{name}' already exists")
    slot = _next_free_slot(servers)
    if slot is None:
        raise RuntimeError("All 3 available server slots (2, 3, 4) are already in use")

    if auth == "credentials":
        if not username or not password:
            raise RuntimeError("username and password are required for credentials auth")
        cred_path = system_paths.smb_credentials_file(slot)
        cred_path.write_text(f"username={username}\npassword={password}\n")
        cred_path.chmod(0o600)

    try:
        r = subprocess.run(
            ["sudo", "-n", _MOUNT_SCRIPT, "mount", str(slot), host, share, auth],
            capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Timed out mounting the new server")
    mount_point = system_paths.managed_mount_point(slot)
    if r.returncode != 0 or not os.path.ismount(mount_point):
        stderr = (r.stderr or "").strip()[-500:]
        raise RuntimeError(f"Mount failed: {stderr or 'unknown error'}")

    entry = {
        "name": name, "host": host, "share": share,
        "mount_point": mount_point, "auth": auth, "managed": True, "slot": slot,
    }
    servers.append(entry)
    _save_servers(servers)
    entry["mounted"] = True
    return entry


def _helper_supports(action: str) -> bool:
    """Whether the INSTALLED privileged helper knows `action`. The helper is
    installed by docs/system-actions-setup-nas-generic.sh, so a Pi set up before
    an action existed still has the older copy — better to say so plainly than
    to shell out and get a confusing usage error."""
    try:
        return f"    {action})" in Path(_MOUNT_SCRIPT).read_text()
    except OSError:
        return False


def storage_categories_using(mount_point: str) -> list:
    """Names of the storage categories whose files currently live on
    `mount_point` (see storage_offload) — removing a server out from under those
    would strand them."""
    import storage_offload           # local: storage_offload imports us
    using = []
    for name in storage_offload.CATEGORIES:
        st = storage_offload.category_status(name)
        if st.get("state") == "remote" and st.get("mount_point") == mount_point:
            using.append(st.get("label") or name)
    return using


def remove_server(name: str) -> dict:
    """Remove a server from the registry, unmounting it first when this app is
    what mounted it.

    Three cases, deliberately different:
      * managed slot 2-4 — this app mounted it, so undo that properly (fstab
        line, automount unit, credentials file) via the privileged helper.
      * slot 1 (the Pi's own runtime NAS) and anything `managed: false` — set up
        outside this app, in /etc/fstab. Deregistered from the panel only; the
        mount itself is left exactly as it is, because this app didn't create it
        and silently unmounting someone's hand-configured share would be rude.
      * a server some storage category is currently living on — refused, since
        removing it would strand those files. Move them back to local first.

    Returns {name, unmounted, still_mounted} describing what actually happened.
    Raises RuntimeError with a clear message on any refusal."""
    servers = load_servers()
    entry = next((s for s in servers if s.get("name") == name), None)
    if entry is None:
        raise RuntimeError(f"No server named '{name}'")

    in_use = storage_categories_using(entry.get("mount_point") or "")
    if in_use:
        raise RuntimeError(
            f"{', '.join(in_use)} still stored on '{name}' — move those back to "
            "local storage first, or they'd be stranded")

    slot = entry.get("slot")
    unmounted = False
    if entry.get("managed") and slot in _SLOTS:
        if not os.path.exists(_MOUNT_SCRIPT):
            raise RuntimeError(
                "Not set up yet — run docs/system-actions-setup-nas-generic.sh once via SSH first")
        if not _helper_supports("unmount"):
            raise RuntimeError(
                "The installed mount helper predates removal support — re-run "
                "docs/system-actions-setup-nas-generic.sh via SSH to update it")
        try:
            r = subprocess.run(["sudo", "-n", _MOUNT_SCRIPT, "unmount", str(slot)],
                               capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            raise RuntimeError("Timed out unmounting the server")
        if r.returncode != 0:
            raise RuntimeError(f"Unmount failed: {(r.stderr or '').strip()[-500:] or 'unknown error'}")
        unmounted = True

    servers = [s for s in servers if s.get("name") != name]
    for s in servers:
        s.pop("mounted", None)      # derived at load time, never persisted
    _save_servers(servers)
    mp = entry.get("mount_point")
    return {
        "name": name,
        "unmounted": unmounted,
        # True only for the deregister-only cases — the share is still mounted
        # by the OS, which the UI should say out loud rather than implying the
        # server is gone from the machine.
        "still_mounted": bool(not unmounted and mp and os.path.ismount(mp)),
    }
