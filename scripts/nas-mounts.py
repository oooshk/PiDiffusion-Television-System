#!/usr/bin/env python3
"""Which network mounts does this station's library live on?

Prints one line per mount: `mountpoint|server`. A mount counts when it is a
network share in /etc/fstab (cifs/smb3/nfs/nfs4) and at least one of the
station's media sources (config/media_sources.json) is inside it. Used by
nas-heal.sh and install-nas-heal.sh so neither has a particular NAS typed in.

    nas-mounts.py /path/to/retro-tv-station [--all]

--all lists every network share in fstab, whether the station uses it or not.
Standard library only: it runs as root from /usr/local/bin.
"""

import json
import os
import sys

NET_TYPES = {"cifs", "smb3", "smbfs", "nfs", "nfs4"}


def fstab_shares(path="/etc/fstab"):
    out = []
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3 or parts[2] not in NET_TYPES:
            continue
        spec, mountpoint = parts[0], parts[1].replace("\\040", " ")
        if spec.startswith("//"):                       # //server/share
            server = spec[2:].split("/", 1)[0]
        else:                                           # server:/export
            server = spec.split(":", 1)[0]
        out.append((os.path.normpath(mountpoint), server))
    return out


def library_paths(station_dir):
    try:
        data = json.load(open(os.path.join(station_dir, "config", "media_sources.json")))
    except (OSError, ValueError):
        return []
    return [os.path.normpath(s["path"]) for s in data.get("sources", [])
            if isinstance(s, dict) and s.get("path")]


def main(argv):
    if not argv:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    station_dir, want_all = argv[0], "--all" in argv[1:]
    paths = library_paths(station_dir)
    for mountpoint, server in fstab_shares():
        used = any(p == mountpoint or p.startswith(mountpoint.rstrip("/") + "/") for p in paths)
        if want_all or used:
            print(f"{mountpoint}|{server}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
