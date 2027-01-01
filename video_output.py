#!/usr/bin/env python3
"""Which socket the picture leaves by: HDMI, or composite (the yellow RCA plug
on the Pi 4's 3.5 mm AV jack).

**Read this before changing anything here.** On a Pi 4 these are not two
outputs you can have together. The KMS driver's `composite` option turns off
EVERY HDMI port (the overlay README says so in as many words), and the choice is
made at boot from /boot/firmware/config.txt. So switching is always:

    1. rewrite the boot files (root, via the installed helper — see below),
    2. reboot,
    3. the station notices what it booted into and drives that.

Step 3 is the important one. The player never trusts the saved choice, only
what the kernel actually brought up (`booted_output`). A boot file edited by
hand, a failed write, a reboot that hasn't happened yet: in every case the
player still drives the socket that exists, instead of asking a missing HDMI
port for 1920x1080 and leaving the screen black.

What the boot files get, and nothing else:

    config.txt   dtoverlay=vc4-kms-v3d          ->  dtoverlay=vc4-kms-v3d,composite
                                                    enable_tvout=1   (next line)
    cmdline      ... (unchanged) ...            ->  ... vc4.tv_norm=PAL

Switching back to HDMI removes exactly those, so the files come back byte for
byte as they were (tests/test_video_output.py holds that).

What changes for the player on composite (`effective_display_cfg`):
  * connector "auto" — the composite connector is the only one there is;
  * any --drm-mode / --drm-connector in the saved extra flags is dropped (they
    name an HDMI mode and port, and mpv would refuse to start on them);
  * sound goes to the AV jack (the "Headphones" ALSA card), through the jack
    copy of the network-stream tee when that is installed, so the stream keeps
    its sound.
The saved HDMI settings themselves are never touched, so going back to HDMI
puts every one of them back.

Writing /boot/firmware needs root. The web app runs as `pi`, so it calls a
root-owned copy of THIS file installed by docs/video-output-setup.sh at
HELPER_PATH, through `sudo -n`. Standard library only, for that reason.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

# Bump when the boot-file edits change, so the panel can say the installed
# helper is out of date instead of letting an old copy write the old way.
HELPER_VERSION = 1
HELPER_PATH = "/usr/local/bin/tvstation-video-output"

BOOT_DIR = Path("/boot/firmware")
DRM_ROOT = Path("/sys/class/drm")

OUTPUTS = ("hdmi", "composite")
TV_NORM = "PAL"            # UK sets. NTSC would need 480i and a different norm.

_OVERLAY_RE = re.compile(r"^(\s*dtoverlay\s*=\s*vc4-kms-v3d(?:-pi4)?)((?:,[^\s#]*)?)(.*)$")
_TVOUT_LINE = "enable_tvout=1"

# The AV jack, by ALSA card NAME (card numbers move; names don't).
JACK_CARD = "Headphones"
JACK_DEVICE = f"alsa/plughw:CARD={JACK_CARD},DEV=0"
# The jack twin of /etc/alsa/conf.d/60-tvstream.conf's tvstream_tee: TV sound
# plus a copy into the loopback the network stream records. Installed by
# docs/video-output-setup.sh.
JACK_TEE = "tvstream_tee_jack"
_ALSA_CONF_DIRS = ("/etc/alsa/conf.d", "/usr/share/alsa/alsa.conf.d")


# --------------------------------------------------------------------------- what booted
def booted_output(drm_root: Path = DRM_ROOT) -> str:
    """'composite' if the kernel brought up a composite connector, else 'hdmi'.

    On a Pi 4 the composite connector only exists when composite was enabled
    at boot, and then no HDMI connector does, so its presence alone answers
    the question."""
    return "composite" if glob.glob(str(drm_root / "card*-Composite-*")) else "hdmi"


# --------------------------------------------------------------------------- boot files (pure)
def _split_params(params: str) -> List[str]:
    return [p for p in params.split(",") if p]


def configured_output(config_text: str) -> Optional[str]:
    """What config.txt will boot into, or None if it has no active KMS overlay
    line (then this module will not touch it)."""
    for line in config_text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = _OVERLAY_RE.match(line)
        if m:
            return "composite" if "composite" in _split_params(m.group(2)) else "hdmi"
    return None


def cmdline_name(config_text: str) -> str:
    """The kernel command-line file the firmware reads: config.txt's `cmdline=`
    (this station boots its root from the NAS with cmdline-nfs.txt), else the
    stock cmdline.txt. Last one wins, as in the firmware."""
    name = "cmdline.txt"
    for line in config_text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            continue
        m = re.match(r"cmdline\s*=\s*(\S+)$", s)
        if m:
            name = m.group(1)
    if "/" in name or name.startswith("."):
        raise ValueError(f"unexpected cmdline= value {name!r}")
    return name


def set_config_txt(text: str, output: str) -> str:
    """config.txt rewritten to boot into `output`. Touches only the active
    vc4-kms-v3d overlay line (and the enable_tvout=1 line that follows it on
    composite). Raises ValueError if there is no such line, or more than one."""
    if output not in OUTPUTS:
        raise ValueError(f"unknown output {output!r}")
    lines = text.splitlines(keepends=True)
    hits = [i for i, ln in enumerate(lines)
            if not ln.lstrip().startswith("#") and _OVERLAY_RE.match(ln.rstrip("\r\n"))]
    if len(hits) != 1:
        raise ValueError(f"expected one active dtoverlay=vc4-kms-v3d line, found {len(hits)}")
    i = hits[0]
    raw = lines[i]
    body = raw.rstrip("\r\n")
    eol = raw[len(body):] or "\n"
    m = _OVERLAY_RE.match(body)
    params = [p for p in _split_params(m.group(2)) if p != "composite"]
    if output == "composite":
        params.append("composite")
    lines[i] = m.group(1) + "".join("," + p for p in params) + m.group(3) + eol
    nxt = i + 1
    has_tvout = nxt < len(lines) and lines[nxt].strip() == _TVOUT_LINE
    if output == "composite" and not has_tvout:
        lines.insert(nxt, _TVOUT_LINE + eol)
    elif output == "hdmi" and has_tvout:
        del lines[nxt]
    return "".join(lines)


def set_cmdline(text: str, output: str) -> str:
    """The one-line kernel command line with vc4.tv_norm set for composite, or
    removed for HDMI. Everything else is left exactly as it was."""
    if output not in OUTPUTS:
        raise ValueError(f"unknown output {output!r}")
    body = text.rstrip("\r\n")
    eol = text[len(body):]
    if "\n" in body:
        raise ValueError("cmdline file has more than one line")
    words = [w for w in body.split(" ") if not w.startswith("vc4.tv_norm=")]
    if output == "composite":
        words.append(f"vc4.tv_norm={TV_NORM}")
    return " ".join(words) + eol


# --------------------------------------------------------------------------- status + apply
def status(boot_dir: Path = BOOT_DIR, drm_root: Path = DRM_ROOT) -> Dict:
    """Everything the panel shows. Never raises."""
    out: Dict = {"booted": booted_output(drm_root), "configured": None,
                 "pending": False, "problem": None, "helper": helper_state()}
    try:
        cfg = (boot_dir / "config.txt").read_text()
        out["configured"] = configured_output(cfg)
        out["cmdline_file"] = cmdline_name(cfg)
        if out["configured"] is None:
            out["problem"] = "config.txt has no active dtoverlay=vc4-kms-v3d line"
    except Exception as e:  # noqa: BLE001
        out["problem"] = f"could not read the boot settings: {e}"
    out["pending"] = bool(out["configured"] and out["configured"] != out["booted"])
    return out


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tvstation-new")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def apply(output: str, boot_dir: Path = BOOT_DIR) -> Dict:
    """Rewrite the boot files to come up on `output` at the next boot. Backs
    each changed file up beside itself first (*.bak-video-YYYYmmdd-HHMMSS).
    Needs root on the real /boot/firmware. Returns what it did."""
    if output not in OUTPUTS:
        raise ValueError(f"unknown output {output!r}")
    cfg_path = boot_dir / "config.txt"
    cfg_old = cfg_path.read_text()
    cmd_path = boot_dir / cmdline_name(cfg_old)
    cmd_old = cmd_path.read_text()
    cfg_new = set_config_txt(cfg_old, output)
    cmd_new = set_cmdline(cmd_old, output)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    changed = []
    for path, old, new in ((cfg_path, cfg_old, cfg_new), (cmd_path, cmd_old, cmd_new)):
        if old == new:
            continue
        backup = path.with_name(f"{path.name}.bak-video-{stamp}")
        backup.write_text(old)
        _write_atomic(path, new)
        changed.append(path.name)
    os.sync()
    return {"output": output, "changed": changed, "configured": configured_output(cfg_new)}


# --------------------------------------------------------------------------- the helper
def helper_state(path: str = HELPER_PATH) -> Dict:
    """Whether the root-owned helper is installed, and the same version as this
    file. Read by looking at its text, never by running it."""
    try:
        text = Path(path).read_text()
    except OSError:
        return {"installed": False, "current": False}
    m = re.search(r"^HELPER_VERSION\s*=\s*(\d+)", text, re.M)
    ver = int(m.group(1)) if m else None
    return {"installed": True, "current": ver == HELPER_VERSION, "version": ver}


# --------------------------------------------------------------------------- the player
def _alsa_pcm_defined(name: str, dirs=_ALSA_CONF_DIRS) -> bool:
    pat = re.compile(rf"^\s*pcm\.{re.escape(name)}\b", re.M)
    for d in dirs:
        for f in glob.glob(os.path.join(d, "*.conf")):
            try:
                if pat.search(Path(f).read_text()):
                    return True
            except OSError:
                continue
    return False


def jack_audio_device(saved: str, tee_available: Optional[bool] = None) -> str:
    """The sound device to use on composite, given the one saved for HDMI.

    HDMI devices (vc4hdmi*, or the HDMI network-stream tee) become the AV jack;
    the tee becomes its jack twin when that is installed, so the network stream
    keeps its sound. Anything else (a USB sound card, say) was chosen on
    purpose and is left alone."""
    saved = (saved or "").strip()
    if tee_available is None:
        tee_available = _alsa_pcm_defined(JACK_TEE)
    if saved == "alsa/tvstream_tee":
        return f"alsa/{JACK_TEE}" if tee_available else JACK_DEVICE
    if not saved or "vc4hdmi" in saved or saved.startswith("alsa/hdmi"):
        return JACK_DEVICE
    return saved


def effective_display_cfg(cfg: Dict, output: Optional[str] = None,
                          tee_available: Optional[bool] = None) -> Dict:
    """The saved display settings as the player should use them on the output
    that actually booted. On HDMI, unchanged. Never modifies `cfg`."""
    output = output or booted_output()
    if output != "composite":
        return cfg
    eff = dict(cfg)
    eff["connector"] = "auto"
    extra = (cfg.get("extra_args") or "").split()
    eff["extra_args"] = " ".join(a for a in extra
                                 if not a.startswith(("--drm-mode", "--drm-connector")))
    eff["audio_device"] = jack_audio_device(cfg.get("audio_device") or "", tee_available)
    return eff


def audio_card_name(output: Optional[str] = None) -> str:
    """The ALSA card carrying the television's sound on this output."""
    return JACK_CARD if (output or booted_output()) == "composite" else "vc4hdmi1"


# --------------------------------------------------------------------------- CLI
def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Switch the TV picture between HDMI and composite (next boot).")
    ap.add_argument("--version", action="store_true", help="print the helper version")
    sub = ap.add_subparsers(dest="cmd")
    a = sub.add_parser("apply", help="rewrite the boot files for OUTPUT")
    a.add_argument("output", choices=OUTPUTS)
    sub.add_parser("status", help="print what booted and what is configured")
    args = ap.parse_args(argv)
    if args.version:
        print(HELPER_VERSION)
        return 0
    try:
        if args.cmd == "apply":
            print(json.dumps(apply(args.output)))
        elif args.cmd == "status":
            print(json.dumps(status()))
        else:
            ap.print_help()
            return 2
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"error": str(e)}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
