"""HDMI output settings, and the legacy HLS player.

**Read this before changing anything here.** This module dates from when the
station produced an HLS stream and mpv played that stream back. Playout has
since moved to direct file playback: `direct_playout.py` owns the live mpv
process and builds its command line from `config/hdmi_config.json` itself.

What is still live here: the settings store, and the connector/audio-device
enumeration the display panel lists (`get_settings`, `list_connectors`,
`list_audio_devices`, `apply_settings`). app.py's /api/hdmi endpoints use
those.

What is vestigial: `stream_url`, and this module's own start/stop of an mpv
playing that URL. There is no HLS stream to play any more. The setting is
kept only so an existing config file doesn't fail to load.

Original description follows.

By default the station was headless — it produced an HLS stream that a
Firestick or browser pulled over the network, and nothing was drawn to the
Pi's own HDMI ports. This module added the option to *also* drive a TV plugged
straight into the Pi, by playing the channel's own HLS stream to the DRM/KMS
console with ``mpv --vo=drm``. It's toggleable from the web UI and the choice
is persisted, so it can be left on to come back up automatically at boot.

Purely additive and defensive:
  * needs ``mpv`` (``sudo apt install mpv``) and a display connected to HDMI;
    when either is missing the toggle just reports why and stays off.
  * a small supervisor thread keeps the player alive — if mpv crashes or the
    stream drops out, it is respawned while the feature is enabled, so a TV
    left on this output doesn't go black permanently.
  * nothing here ever raises into the caller.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import List, Optional

import sound_output

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path("config/hdmi_config.json")
_LOG_PATH = Path("logs/hdmi.log")

_DEFAULTS = {
    "enabled": False,
    # Preferred AUDIO LANGUAGE, as an ISO-639 code ("eng", "fra", ...) or a
    # comma-separated priority list. Dual-audio rips are common in a film
    # library and the second language is often the one flagged `default`, so
    # mpv takes it: "I Now Pronounce You Chuck and Larry" went to air in Hindi
    # on 2026-08-22 with a perfectly good English track sitting at aid 2.
    # Empty string = no preference, i.e. mpv's own default-flag behaviour.
    "audio_language": "eng",
    # Which HDMI connector to use; "auto" lets mpv pick the connected one.
    # Otherwise an mpv connector name like "HDMI-A-1" / "HDMI-A-2".
    "connector": "auto",
    # mpv hardware decoder. "auto" is safe on desktops but mis-picks on a Pi;
    # use "v4l2m2m-copy" on a Raspberry Pi 4/5 for hardware H.264 decode.
    "hwdec": "auto",
    # mpv video output. "drm" scales in SOFTWARE (very heavy on a Pi when the
    # TV is 1080p/4K and the video is 720p). "gpu" offloads scaling to the GPU
    # (V3D) — set this to "gpu" on a Pi for smooth playback.
    "vo": "drm",
    # Which socket the sound leaves by. Empty = follow the picture (see
    # sound_output.py). Otherwise an mpv device id, e.g.
    # "alsa/plughw:CARD=vc4hdmi0,DEV=0" (run `mpv --audio-device=help`).
    "audio_device": "",
    # A/V sync trim (seconds), passed to mpv --audio-delay. Positive delays the
    # audio; NEGATIVE delays the video (use this when the picture runs ahead of
    # the sound). e.g. -0.15 holds the video back 150 ms.
    "audio_delay": 0.0,
    # Extra raw mpv flags, space-separated — an escape hatch so mpv can be
    # tuned from config without a code change. e.g.
    # "--audio-stream-silence=yes" keeps the HDMI audio alive across the
    # discontinuities between clips so the TV doesn't mute at each cut.
    "extra_args": "",
    # The stream the local display plays — the station's own HLS output.
    "stream_url": "http://localhost/stream.m3u8",
    # Even out volume across clips, applied live by mpv's own audio filter
    # during playback (dynaudnorm — see direct_playout.MpvIPC._mpv_args), so it
    # costs nothing extra to encode. THE STATION'S ONLY VOLUME LEVELLING.
    #
    # There was a second one: a render-time ffmpeg loudnorm baked into each
    # generated clip, for the HLS stream removed 2026-07-10. Its UI went on
    # 2026-08-04 — it normalized clips that this filter then re-levelled
    # anyway. The backend survives, off, in asset_pipeline
    # (_LOUDNORM_DEFAULTS / load_loudnorm_config, read from
    # graphics_config.json, NOT the config/loudnorm_config.json an earlier
    # version of this comment named — that file has never existed).
    "loudnorm_enabled": False,
    # Films at 25 frames a second instead of 24, for a 50 Hz television. The
    # schedule counts them 4% shorter to match. See film_speed.py.
    "film_speed": False,
    # How far down the screen the picture starts, in per cent of its height, for
    # whatever is watching that loses the top edge (a Slingbox does, and with it
    # the top of the curved glass). The picture is smaller by as much.
    "picture_lower": 0.0,
}
PICTURE_LOWER_MOST = 5.0

_lock = threading.Lock()
_proc: Optional[subprocess.Popen] = None
_want_running = False           # desired state the supervisor reconciles to
_supervisor: Optional[threading.Thread] = None
_last_error: Optional[str] = None


# --------------------------------------------------------------------------- config
def _load_cfg() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        data = json.loads(_CONFIG_PATH.read_text())
        for k in _DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return cfg


def _save_cfg(patch: dict) -> dict:
    cfg = _load_cfg()
    for k, v in patch.items():
        if k in _DEFAULTS:
            cfg[k] = v
    try:
        _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not save HDMI config: %s", e)
    return cfg


# --------------------------------------------------------------------------- probing
def mpv_installed() -> bool:
    return shutil.which("mpv") is not None


def connected_displays() -> List[str]:
    """HDMI connectors currently reporting a display plugged in, e.g.
    ['HDMI-A-1']. Read straight from the kernel DRM state — no display means
    the output can't do anything useful even if enabled."""
    out: List[str] = []
    try:
        for status in Path("/sys/class/drm").glob("card*/card*-HDMI-A-*/status"):
            try:
                if status.read_text().strip() == "connected":
                    # card1-HDMI-A-1 -> HDMI-A-1
                    name = status.parent.name.split("-", 1)[-1]
                    out.append(name)
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return sorted(set(out))


def _running() -> bool:
    return _proc is not None and _proc.poll() is None


def _stream_ready() -> bool:
    """True once the local HLS playlist actually has media segments. mpv exits
    immediately if pointed at an empty/not-yet-live playlist, so we hold off
    launching it (and respawning it) until the playout has gone live — that's
    what stops the pre-live restart churn."""
    url = _load_cfg().get("stream_url") or _DEFAULTS["stream_url"]
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            body = r.read(65536).decode("utf-8", "ignore")
        return (".ts" in body) or (".m4s" in body)
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- player
def _build_cmd(cfg: dict) -> List[str]:
    vo = (cfg.get("vo") or "drm").strip()
    cmd = [
        "mpv",
        "--no-config",
        f"--vo={vo}",
        # hardware decode. "auto" mis-picks vulkan/cuda on a Pi and falls back
        # to software (stutter); set hwdec to "v4l2m2m-copy" on a Pi 4/5 to use
        # the bcm2835 hardware H.264 decoder (/dev/video10).
        f"--hwdec={(cfg.get('hwdec') or 'auto').strip()}",
        "--fullscreen",
        "--no-osc", "--no-input-default-bindings",
        "--msg-level=all=error",   # quiet, but real errors still land in logs/hdmi.log
        "--loop-playlist=inf",  # keep going if the live playlist momentarily ends
        "--cache=yes",
    ]
    if vo == "gpu":
        # render/scale on the V3D GPU straight to KMS (no X/Wayland needed)
        cmd.append("--gpu-context=drm")
    connector = (cfg.get("connector") or "auto").strip()
    if connector and connector != "auto":
        cmd.append(f"--drm-connector={connector}")
    audio = sound_output.resolve(cfg)
    if audio:
        cmd.append(f"--audio-device={audio}")
    try:
        delay = float(cfg.get("audio_delay") or 0.0)
    except (TypeError, ValueError):
        delay = 0.0
    if delay:
        cmd.append(f"--audio-delay={delay}")
    extra = (cfg.get("extra_args") or "").strip()
    if extra:
        cmd += extra.split()
    cmd.append(cfg.get("stream_url") or _DEFAULTS["stream_url"])
    return cmd


def _spawn() -> None:
    global _proc, _last_error
    cfg = _load_cfg()
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        logf = open(_LOG_PATH, "ab", buffering=0)
        _proc = subprocess.Popen(
            _build_cmd(cfg), stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
        )
        _last_error = None
        logger.info("HDMI output: mpv started (pid %s) -> %s", _proc.pid, cfg.get("stream_url"))
    except Exception as e:  # noqa: BLE001
        _proc = None
        _last_error = str(e)
        logger.error("HDMI output: failed to start mpv: %s", e)


def _kill() -> None:
    global _proc
    if _proc is not None:
        try:
            _proc.terminate()
            try:
                _proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _proc.kill()
        except Exception:  # noqa: BLE001
            pass
    _proc = None


def _supervise() -> None:
    """Reconcile the actual mpv process to the desired on/off state. Respawns
    on crash (with a short backoff so a hard-failing config doesn't spin)."""
    backoff = 2.0
    while True:
        try:
            with _lock:
                want = _want_running
                alive = _running()
                have_display = bool(connected_displays())
                can_run = mpv_installed() and have_display
                if want and can_run and not alive and _stream_ready():
                    _spawn()
                    backoff = min(backoff * 1.5, 30.0) if _proc is None else 2.0
                elif not want and alive:
                    _kill()
        except Exception:  # noqa: BLE001
            logger.exception("HDMI supervisor error")
        time.sleep(backoff if (_want_running and not _running()) else 3.0)


def _ensure_supervisor() -> None:
    global _supervisor
    if _supervisor is None or not _supervisor.is_alive():
        _supervisor = threading.Thread(target=_supervise, daemon=True)
        _supervisor.start()


# --------------------------------------------------------------------------- public API
def set_enabled(enabled: bool) -> dict:
    """Turn the local HDMI output on/off, persist the choice, and start/stop
    the player. Returns the current status()."""
    global _want_running
    _save_cfg({"enabled": bool(enabled)})
    with _lock:
        _want_running = bool(enabled)
        if not enabled:
            _kill()
    _ensure_supervisor()
    return status()


def apply_startup() -> None:
    """Called once at app boot: if the feature was left enabled, bring it up."""
    global _want_running
    cfg = _load_cfg()
    if cfg.get("enabled"):
        _want_running = True
        logger.info("HDMI output enabled in config — starting local display")
    _ensure_supervisor()


def status() -> dict:
    cfg = _load_cfg()
    displays = connected_displays()
    installed = mpv_installed()
    supported = installed and bool(displays)
    reason = None
    if not installed:
        reason = "mpv not installed (run: sudo apt install mpv)"
    elif not displays:
        reason = "no display connected to the Pi's HDMI"
    return {
        "enabled": bool(cfg.get("enabled")),
        "running": _running(),
        "supported": supported,
        "mpv_installed": installed,
        "displays": displays,
        "connector": cfg.get("connector", "auto"),
        "reason": reason,
        "error": _last_error,
    }


# --------------------------------------------------------------------------- UI settings
# Only these keys can be set from the UI (validated in apply_settings).
_SETTABLE = ("enabled", "connector", "hwdec", "vo", "audio_device",
             "audio_delay", "extra_args", "stream_url", "loudnorm_enabled",
             "audio_language", "film_speed")


def list_connectors() -> List[dict]:
    """All HDMI connectors and whether a display is plugged in — for the
    'video output' dropdown. The right one to pick is the 'connected' one."""
    out = []
    try:
        for status_f in sorted(Path("/sys/class/drm").glob("card*/card*-HDMI-A-*/status")):
            name = status_f.parent.name.split("-", 1)[-1]  # e.g. HDMI-A-1
            try:
                st = status_f.read_text().strip()
            except Exception:  # noqa: BLE001
                st = "unknown"
            out.append({"name": name, "status": st})
    except Exception:  # noqa: BLE001
        pass
    return out


def list_audio_devices() -> List[dict]:
    """The Pi's sound sockets for the setup wizard's list, "automatic" first.
    `connected` comes from the video connector: a sound card goes on naming the
    last screen it saw long after it was unplugged. Empty on a machine without
    the Pi's sound cards."""
    try:
        cfg = _load_cfg()
        st = sound_output.status(cfg)
        if not any(s["available"] for s in st["sockets"]):
            return []
        out = [{"id": "", "label": "Automatic: follow the picture", "connected": True,
                "selected": st["choice"] == sound_output.AUTO}]
        for s in st["sockets"]:
            if s["available"]:
                out.append({"id": sound_output.saved_value(s["id"]), "label": s["label"],
                            "connected": s["plugged"] is not False,
                            "selected": st["choice"] == s["id"]})
        if st["choice"] == sound_output.OTHER:
            out.append({"id": cfg["audio_device"], "label": cfg["audio_device"],
                        "connected": True, "selected": True})
        return out
    except Exception:  # noqa: BLE001
        logger.exception("Could not list the sound outputs")
        return []


def sound_status() -> dict:
    """The Sound card's state: the choice, and where the sound really goes."""
    return sound_output.status(_load_cfg())


def save_sound(choice: str) -> str:
    """Remember a sound choice; returns the device the player should use now."""
    _save_cfg({"audio_device": sound_output.saved_value(choice)})
    return sound_output.resolve(_load_cfg())


def picture_lower(cfg: Optional[dict] = None) -> float:
    """How far down the picture starts, in per cent. Anything unreadable is 0."""
    try:
        v = float((_load_cfg() if cfg is None else cfg).get("picture_lower") or 0)
    except (TypeError, ValueError):
        return 0.0
    return round(min(max(v, 0.0), PICTURE_LOWER_MOST), 1) if v == v else 0.0


def save_picture_lower(percent: float) -> float:
    """Remember it; returns what was kept."""
    return picture_lower(_save_cfg({"picture_lower": picture_lower({"picture_lower": percent})}))


def get_settings() -> dict:
    """The full editable config for the UI form."""
    cfg = _load_cfg()
    return {k: cfg.get(k, _DEFAULTS.get(k)) for k in _SETTABLE}


def apply_settings(patch: dict) -> dict:
    """Persist changed display settings and restart mpv so they take effect
    live (no app restart / no playout rebuild). Returns status()."""
    global _want_running
    clean = {}
    for k in _SETTABLE:
        if k not in patch:
            continue
        v = patch[k]
        if k in ("enabled", "loudnorm_enabled", "film_speed"):
            v = bool(v)
        elif k == "audio_delay":
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
        else:
            v = "" if v is None else str(v)
        clean[k] = v
    _save_cfg(clean)
    if "enabled" in clean:
        _want_running = clean["enabled"]
    with _lock:
        _kill()   # supervisor respawns with the new settings (if enabled + stream ready)
    _ensure_supervisor()
    return status()
