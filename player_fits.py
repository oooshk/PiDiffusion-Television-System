"""The player's settings, put the way the mpv that is installed understands them.

The station is written for mpv 0.40 (Raspberry Pi OS 13). An older one does not ignore a
setting it has never heard of: it stops, and there is no picture. Debian 12 has 0.35,
Ubuntu 24.04 has 0.37. Nothing here is used until a player has refused something."""
from __future__ import annotations

import re
from typing import List

# What newer versions call it -> what older ones did.
_OLD_NAMES = {"sub-outline-color": "sub-border-color", "sub-outline-size": "sub-border-size",
              "osd-outline-color": "osd-border-color", "osd-outline-size": "osd-border-size"}
# The same thing said at length, for a version without the short way.
_AT_LENGTH = {"--profile=fast": ["--scale=bilinear", "--cscale=bilinear", "--dscale=bilinear", "--dither-depth=no", "--correct-downscaling=no",
                                 "--linear-downscaling=no", "--sigmoid-upscaling=no", "--linear-upscaling=no", "--hdr-compute-peak=no"]}
_SAYS_NO = re.compile(r"Setting commandline option --([\w-]+)")


def _name(arg: str) -> str:
    return arg[2:].split("=", 1)[0] if arg.startswith("--") else ""


def name_for(name: str, no: List[str]) -> str:
    """What this player calls a property."""
    return _OLD_NAMES[name] if name in _OLD_NAMES and any(_name(a) == name for a in no) else name


def fitted(args: List[str], no: List[str]) -> List[str]:
    """`args` without what was refused (`no`), and with the older way of saying it where there is one."""
    bad = {_name(a) for a in no}
    out: List[str] = []
    for a in args:
        n = _name(a)
        if not n or n not in bad:
            out.append(a)
        elif n in _OLD_NAMES and _OLD_NAMES[n] not in bad:
            out.append(a.replace(n, _OLD_NAMES[n], 1))
        elif a in _AT_LENGTH:
            out += [x for x in _AT_LENGTH[a] if _name(x) not in bad]
    return out


def refused(said: str, args: List[str], no: List[str]) -> str:
    """The setting a player that stopped was complaining of; '' if it was something else."""
    m = _SAYS_NO.search(said)
    if not m:
        return ""
    bad = {_name(a) for a in no}
    for a in args:
        if _name(a) in (m.group(1), "no-" + m.group(1)) and _name(a) not in bad:
            return a
    return ""
