#!/usr/bin/env python3
"""Which socket the SOUND leaves by: an HDMI port, or the AV jack.

The picture is video_output.py's business (HDMI or composite, decided at boot).
Sound is not tied to it: any of the Pi's sockets can be played to at any time,
and changed while a programme runs. This module is the one place that knows
which socket a saved setting means, so the player, the settings page and the
sound monitor can't disagree.

WHY IT EXISTS. On 26 Dec 2026 the screen's cable had moved from HDMI 0 to
HDMI 1. The picture followed (mpv's "auto" connector); the sound was pinned to
HDMI 0 and played into an empty socket. The old list then made it hard to put
right: it named HDMI 0 "MACROSILICON", because a sound card remembers the last
thing plugged into it, and its "Default" entry meant the headphone jack without
saying so.

So:
  * nothing saved = AUTOMATIC: the sound follows the picture. HDMI port with
    the screen on it, or the AV jack on composite. Worked out afresh each time
    the player starts, and the player restarts when a screen is plugged in, so
    moving the cable moves the sound.
  * "plugged in" is read from the video connector, never from the sound card.
  * where the network-stream copy is installed for a socket (the tvstream_tee
    devices, docs/STREAMING.md) it is used, so the stream keeps its sound
    whichever socket is chosen.
  * a device this module does not know (a USB sound card typed in by hand) is
    left exactly as it was saved.

The saved value is still hdmi_config.json's `audio_device`; there is no second
setting to fall out of step with it.
"""

from __future__ import annotations

import glob
import os
import re
from pathlib import Path
from typing import Dict, List, Optional

import video_output

DRM_ROOT = Path("/sys/class/drm")
ASOUND_ROOT = Path("/proc/asound")

AUTO = "auto"
OTHER = "other"

# The board prints HDMI0 and HDMI1; the kernel counts the same two from 1.
SOCKETS: Dict[str, Dict] = {
    "hdmi0": {"label": "HDMI 0", "where": "the HDMI port next to the power socket",
              "card": "vc4hdmi0", "connector": "HDMI-A-1"},
    "hdmi1": {"label": "HDMI 1", "where": "the HDMI port next to the headphone socket",
              "card": "vc4hdmi1", "connector": "HDMI-A-2"},
    "jack": {"label": "Headphone / AV socket",
             "where": "the round 3.5 mm socket: headphones, or the red and white plugs of an AV cable",
             "card": video_output.JACK_CARD, "connector": None},
}
CHOICES = (AUTO,) + tuple(SOCKETS)


# --------------------------------------------------------------------------- what is there
def cards(root: Path = ASOUND_ROOT) -> Dict[str, int]:
    """ALSA cards by name -> number."""
    out: Dict[str, int] = {}
    try:
        for line in (root / "cards").read_text().splitlines():
            m = re.match(r"\s*(\d+)\s+\[(\S+)\s*\]", line)
            if m:
                out[m.group(2)] = int(m.group(1))
    except OSError:
        pass
    return out


def _connector_file(connector: str, name: str, root: Path) -> Optional[str]:
    for f in sorted(root.glob(f"card*-{connector}/{name}")):
        try:
            return f.read_text().strip()
        except OSError:
            continue
    return None


def plugged(socket: str, root: Path = DRM_ROOT) -> Optional[bool]:
    """Is something plugged into this socket? None = there is no way to tell
    (the AV jack has no detection, and composite boots have no HDMI ports)."""
    conn = SOCKETS[socket]["connector"]
    st = _connector_file(conn, "status", root) if conn else None
    return {"connected": True, "disconnected": False}.get(st or "")


def running(socket: str, root: Path = ASOUND_ROOT) -> bool:
    """Is sound actually being sent to this socket right now?"""
    num = cards(root).get(SOCKETS[socket]["card"])
    if num is None:
        return False
    try:
        return "RUNNING" in (root / f"card{num}/pcm0p/sub0/status").read_text()
    except OSError:
        return False


def tees(dirs=video_output._ALSA_CONF_DIRS) -> Dict[str, str]:
    """Sound card -> the installed device that plays to it AND copies into the
    network stream. Read out of the ALSA files, not assumed: docs/STREAMING.md
    tells people to edit 60-tvstream.conf to name the port their TV is on."""
    out: Dict[str, str] = {}
    for d in dirs:
        for f in sorted(glob.glob(os.path.join(d, "*tvstream*.conf"))):
            try:
                text = re.sub(r"^\s*#.*$", "", Path(f).read_text(), flags=re.M)
            except OSError:
                continue
            tee = re.search(r"^\s*pcm\.(tvstream_tee\w*)", text, re.M)
            card = re.search(r'^\s*slaves\.tv\.pcm\s+"[^"]*CARD=(\w+)', text, re.M)
            if tee and card:
                out.setdefault(card.group(1), tee.group(1))
    return out


# --------------------------------------------------------------------------- saved value <-> choice
def choice_of(saved: Optional[str]) -> str:
    """Which choice a saved `audio_device` stands for."""
    s = (saved or "").strip()
    if s in ("", AUTO):
        return AUTO
    pcm = s.split("/", 1)[-1]
    installed = tees()
    for name, sock in SOCKETS.items():
        if pcm == installed.get(sock["card"]) or re.search(rf"\bCARD={re.escape(sock['card'])}\b", pcm):
            return name
    if pcm == video_output.JACK_TEE:
        return "jack"
    # A tee whose file has gone can't be opened, and its name doesn't say which
    # port it was for. Following the picture beats silence.
    return AUTO if pcm.startswith("tvstream_tee") else OTHER


def device(socket: str) -> str:
    """The mpv device for a socket: its stream-copying twin where installed."""
    card = SOCKETS[socket]["card"]
    tee = tees().get(card) if "Loopback" in cards() else None
    return f"alsa/{tee}" if tee else f"alsa/plughw:CARD={card},DEV=0"


def follow_picture(connector: str = AUTO, booted: Optional[str] = None,
                   root: Path = DRM_ROOT) -> str:
    """The socket the picture is on. A port named in the settings wins; then
    the port in use; then any port with a screen on it."""
    if (booted or video_output.booted_output(root)) == "composite":
        return "jack"
    hdmi = [n for n, s in SOCKETS.items() if s["connector"]]
    for n in hdmi:
        if connector == SOCKETS[n]["connector"]:
            return n
    with_screen = [n for n in hdmi if plugged(n, root)]
    in_use = [n for n in hdmi
              if _connector_file(SOCKETS[n]["connector"], "enabled", root) == "enabled"]
    for group in ([n for n in with_screen if n in in_use], with_screen, in_use, hdmi):
        if group:
            return group[0]
    return "hdmi0"


def target(cfg: Dict, booted: Optional[str] = None, root: Path = DRM_ROOT) -> Optional[str]:
    """The socket these settings send the sound to, or None for a device this
    module does not know. An HDMI choice on a composite boot means the jack:
    the HDMI ports do not exist then."""
    choice = choice_of(cfg.get("audio_device"))
    if choice == OTHER:
        return None
    booted = booted or video_output.booted_output(root)
    if choice == AUTO or (booted == "composite" and choice != "jack"):
        return follow_picture((cfg.get("connector") or AUTO).strip(), booted, root)
    return choice


def resolve(cfg: Dict, booted: Optional[str] = None) -> str:
    """The device name to give the player. Never raises. Hands the saved value
    back unchanged on a machine without the Pi's sound cards."""
    saved = (cfg.get("audio_device") or "").strip()
    try:
        sock = target(cfg, booted)
        if sock is None or SOCKETS[sock]["card"] not in cards():
            return "" if saved == AUTO else saved
        return device(sock)
    except Exception:  # noqa: BLE001 — a wrong guess here must not stop the picture
        return "" if saved == AUTO else saved


def saved_value(choice: str) -> str:
    """What to store for a choice. Automatic is stored as nothing at all."""
    if choice not in CHOICES:
        raise ValueError(f"sound output must be one of {', '.join(CHOICES)}")
    return "" if choice == AUTO else device(choice)


# --------------------------------------------------------------------------- for the page
def status(cfg: Dict) -> Dict:
    """Everything the Sound card shows."""
    booted = video_output.booted_output(DRM_ROOT)
    here = cards()
    choice = choice_of(cfg.get("audio_device"))
    tgt = target(cfg, booted)
    sockets: List[Dict] = []
    for name, s in SOCKETS.items():
        usable = s["card"] in here and not (booted == "composite" and s["connector"])
        sockets.append({"id": name, "label": s["label"], "where": s["where"],
                        "available": usable, "plugged": plugged(name) if usable else None,
                        "playing": running(name) if usable else False})
    dev = resolve(cfg, booted)
    warning = None
    if tgt and plugged(tgt) is False:
        better = next((x for x in sockets if x["plugged"]), None)
        warning = f"Nothing is plugged into {SOCKETS[tgt]['label']}, so the sound can't be heard."
        if better:
            warning += f" There is something on {better['label']}."
    follows = follow_picture((cfg.get("connector") or AUTO).strip(), booted)
    return {"choice": choice, "target": tgt, "follows": follows, "device": dev, "booted": booted,
            "stream_copy": "tvstream_tee" in dev, "sockets": sockets, "warning": warning}
