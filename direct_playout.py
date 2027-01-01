"""Direct-playback playout — the FieldStation42 approach, adapted to this
station's existing scheduler + library.

WHY: transcoding the whole schedule into an HLS stream is the wrong job for a
Raspberry Pi — a Pi can hardware-DECODE video all day but cannot software-
ENCODE it in real time, so the just-in-time re-encodes (SD adverts → HD)
starve playback and cause the judder/stalls. This instead plays the scheduled
SOURCE files DIRECTLY through a persistent mpv, hardware-decoded, with ZERO
transcoding — the same reason FieldStation42 runs happily on a Pi 3.

HOW: one long-lived mpv (idle, fullscreen, on the DRM/KMS console) is driven
over its JSON IPC socket. We resolve today's schedule to an ordered timeline of
source files with real durations, find where the wall-clock is, `loadfile` the
current item and `seek` to the elapsed offset (so tuning in lands mid-programme
like a real channel), then advance file-by-file on mpv's end-file event.

PHASE 1 (this file): continuous direct playback of the scheduled files, live-
synced. Breaks-as-files and on-screen overlays (DOG / continuity VO) come next.

Run standalone on the box attached to the TV:
    python3 direct_playout.py
mpv flags are read from config/hdmi_config.json (vo / hwdec / connector /
audio_device / extra_args) so the display tuning we already did carries over.
"""

from __future__ import annotations

import glob
import json
import logging
import math
import os
import random
import re
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import codec_cache
import duration_cache
import inserted_breaks
import player_fits
import sound_output
import video_output
from playout.asset_pipeline import COLOR_ARGS
from playout.catchup import CatchupMixin
from playout.handover import HandoverMixin
from playout.opening import OpeningMixin

logger = logging.getLogger("direct_playout")

_SOCKET = "/tmp/tvstation-mpv.sock"
_HDMI_CFG = Path("config/hdmi_config.json")
# On Air / Off Air survives a restart, so it lives on disk rather than only in
# memory. It goes in playout.json — the box-wide file that already decides
# whether there IS a local TV output at all ({"mode": "direct"}) — NOT in a
# channel config: off air is the whole set being dark, not a property of the
# channel that happens to be tuned. See DirectPlayout._set_offair.
_PLAYOUT_CFG = Path("config/playout.json")

# path -> mpv aid to force, or None for "mpv's own choice is fine". One ffprobe
# per distinct file per run; every clip we render ourselves is single-track and
# so resolves to None on the first look and is never probed again.
_AUDIO_AID_CACHE: Dict[str, Optional[int]] = {}
# The operator's own choice of audio track for a file (Library > Edit >
# Picture & sound), by absolute path. Wins over the automatic choice below.
_AUDIO_AID_OVERRIDE: Dict[str, int] = {}

# How far an audio track's duration may sit from the video's before it's treated
# as the wrong mix for this picture. Real dual-audio rips (commentary, a second
# language) normally agree with the video to well under a second; the PAL/NTSC
# mismatch this exists to catch is out by whole percent.
_AUDIO_LEN_TOLERANCE = 2.0


def _preferred_audio_langs() -> List[str]:
    """The operator's audio-language preference, as a list of ISO-639 codes in
    priority order. Empty list = no preference.

    Read from the same box-wide display config that drives mpv's --alang, so
    the launch flag and this probe can never disagree about what is wanted.
    Box-wide is right: there is one output and one pair of ears (see
    /api/control/volume for the same reasoning)."""
    try:
        raw = json.loads(_HDMI_CFG.read_text()).get("audio_language", "eng")
    except Exception:  # noqa: BLE001 — no file, bad JSON: fall back to English
        raw = "eng"
    return [c.strip().lower() for c in str(raw or "").split(",") if c.strip()]


def _lang_matches(lang: Optional[str], prefer: List[str]) -> bool:
    """Does an ffprobe language tag match any preferred code?

    Compared on the first TWO letters, which is what makes "eng"/"en"/"english"
    all one language without carrying an ISO-639-1/2/3 table around. Narrow
    enough to keep "hin" and "eng" apart, which is the case this exists for."""
    if not lang or not prefer:
        return False
    l = lang.strip().lower()
    return any(l == p or l[:2] == p[:2] for p in prefer if p)


def _best_audio_aid(path: str) -> Optional[int]:
    """The 1-based mpv `aid` of the audio track whose duration best matches the
    video, or None to leave mpv's own default alone — see
    MpvIPC._select_audio_track_for for why this is decided by duration.

    None (not a track number) whenever there's nothing to fix: one audio track,
    no durations to compare, mpv's default already inside tolerance, or no
    alternative that's meaningfully better. Never raises — a probe failure just
    means "leave it to mpv"."""
    # Everything we render ourselves is single-track by construction, so don't
    # spend an ffprobe (~0.4s on this Pi) discovering that for every ident,
    # card and bumper a junction loads. Source media is what needs looking at.
    # Resolved, not string-prefixed: these paths reach here both relative
    # ("graphics/blackout_2.00s.mp4") and absolute, depending on the caller.
    try:
        ours = Path(path).resolve()
        if any(ours.is_relative_to(Path(d).resolve()) for d in ("cache", "graphics")):
            return None
    except Exception:  # noqa: BLE001 — an unresolvable path just gets probed
        pass
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=index,codec_type,duration:stream_tags=language",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            return None
        video_dur: Optional[float] = None
        # (duration or None, language or None) per audio stream, IN ORDER.
        # Order is the whole basis of the answer — mpv numbers aids by stream
        # order — so a stream whose duration won't parse still has to occupy
        # its slot. The previous version skipped those entirely, which silently
        # shifted every later track's aid by one.
        auds: List[tuple] = []
        for line in out.stdout.splitlines():
            parts = line.strip().split(",")
            if len(parts) < 3:
                continue
            kind, dur = parts[1], parts[2]
            lang = parts[3].strip().lower() if len(parts) > 3 else ""
            try:
                d: Optional[float] = float(dur)
            except ValueError:
                d = None
            if kind == "video":
                if video_dur is None and d is not None:
                    video_dur = d
            elif kind == "audio":
                auds.append((d, lang))
        if len(auds) < 2:
            return None

        # LANGUAGE OUTRANKS DURATION. mpv has already applied the preferred
        # language at load (--alang, see _mpv_args), so the track it is on is
        # the first one that matches. The duration heuristic below exists to
        # fix a PAL/NTSC mix against NTSC-film video, and that comparison must
        # therefore run WITHIN the preferred language — otherwise a file whose
        # English track is the mistimed one would be "fixed" by switching to a
        # language nobody asked for, which is a worse fault than the drift.
        prefer = _preferred_audio_langs()
        matching = [i for i, (_d, lang) in enumerate(auds)
                    if _lang_matches(lang, prefer)]
        candidates = matching if (prefer and matching) else list(range(len(auds)))
        # What mpv is on now: the first preferred-language track when --alang
        # had something to bite on, otherwise its default-flag pick, which this
        # has always approximated as the first track.
        current = candidates[0]
        if video_dur is None:
            return None               # nothing to compare; --alang has decided
        devs = {i: abs(auds[i][0] - video_dur)
                for i in candidates if auds[i][0] is not None}
        if not devs or current not in devs:
            return None
        if devs[current] <= _AUDIO_LEN_TOLERANCE:
            return None               # the track mpv is on is fine
        best = min(devs, key=lambda i: devs[i])
        if best == current or devs[best] > _AUDIO_LEN_TOLERANCE:
            return None               # nothing meaningfully better
        return best + 1               # mpv aids are 1-based
    except Exception:  # noqa: BLE001
        logger.exception("Audio track probe failed for %s", path)
        return None


# --------------------------------------------------------------------------- mpv IPC
class MpvIPC:
    # The audio filter chain set at launch, or "" when levelling is off.
    # See _mpv_args; read by the per-clip fade.
    base_af: str = ""

    """Minimal mpv JSON-IPC client over its unix socket. Launches a persistent
    idle mpv and sends it commands; no per-clip process churn."""

    def __init__(self, socket_path: str = _SOCKET):
        self._refused: List[str] = []       # settings this player does not know: see _launch
        self.socket_path = socket_path
        self.proc: Optional[subprocess.Popen] = None
        self._sock: Optional[socket.socket] = None
        self._rid = 0
        self._lock = threading.Lock()
        self._buf = b""
        # Last path handed to loadfile() — see loadfile.
        self.last_file: Optional[str] = None
        # None = no explicit operator choice this programme; True/False = one.
        self._sub_override: Optional[bool] = None
        # True while subtitles are up because a programme ASKED for them, as
        # opposed to the operator switching them on — so they can be taken back
        # down for the next programme that didn't ask.
        self._sub_forced = False
        # Paths with an online subtitle lookup already in flight, so a viewer
        # jabbing the subtitle key does not start six searches — see
        # _select_subtitles_for.
        self._sub_fetch_inflight: set = set()
        self._sub_fetch_lock = threading.Lock()
        # Rate-limiting for the "mpv send failed" storm — see _note_send_failure.
        self._send_fail_since = 0.0
        self._send_fail_count = 0
        self._send_fail_logged = 0.0
        # Subtitle on/off state (mpv's "sid" property) — off by default (see
        # --sid=no below), reapplied after every loadfile since mpv resets a
        # per-file property like this back to its launch-flag default on each
        # new file rather than carrying a runtime set_property forward.
        # Toggled by the Control Desk / a CEC remote's Subtitle button
        # (see DirectPlayout.set_subtitles / cec_remote.py).
        self._sid = "no"
        # Subtitle sync nudge (mpv's "sub-delay" property, seconds) — a
        # downloaded .srt is sometimes timed to a slightly different
        # cut/release than the actual file (confirmed live: ~30s out on a
        # real fetch), and that can't be auto-detected from the API alone,
        # so this is a live Control Desk slider. Kept PER FILE PATH: the same
        # path reloading (e.g. resuming after a break) keeps whatever the
        # viewer dialled in; a genuinely different file resets to 0 rather
        # than carrying over an offset that has nothing to do with it.
        self._sub_delay = 0.0
        self._sub_delay_path = None
        # The SAVED offset for the programme now on air (Library → Edit →
        # "Subtitle delay"), which the reset above starts from instead of 0.
        # A per-title figure is the right home for this: an .srt cut against a
        # different release is out by the same amount every single time that
        # file plays, so dialling it in live and losing it at the end of the
        # programme means dialling it in again next time. Only one programme is
        # ever on air, hence one baseline rather than a growing map.
        # See DirectPlayout._subtitle_prefs, which loads it.
        self._sub_delay_base = 0.0
        self._sub_delay_base_path: Optional[str] = None

    def _mpv_args(self) -> List[str]:
        cfg = {}
        try:
            cfg = json.loads(_HDMI_CFG.read_text())
        except Exception:  # noqa: BLE001
            pass
        # Composite instead of HDMI (chosen in Station > Output, takes effect at
        # boot): the saved settings name an HDMI port, mode and sound card, so
        # use them as video_output translates them for the socket that actually
        # booted. On HDMI this hands back cfg unchanged. See video_output.py.
        try:
            cfg = video_output.effective_display_cfg(cfg)
        except Exception:  # noqa: BLE001
            logger.exception("video output: could not adapt display settings")
        args = [
            "mpv", "--no-config", "--idle=yes", "--force-window=yes",
            "--fullscreen", "--no-osc", "--no-input-default-bindings",
            "--msg-level=all=warn",
            # KEEP THE FILE LOADED AT EOF so mpv never drops back to idle
            # between clips. With --keep-open=no mpv UNLOADS at end-of-file and
            # tears the ALSA/HDMI audio device down with it, then re-opens it for
            # the next clip. Measured live 2026-07-28: one ALSA AO init per clip
            # (21 inits for ~22 clip loads across a 50-minute stretch), and every
            # one of those re-opens swallows the first fraction of a second on an
            # HDMI sink. That is the "audio clipped at the start of clips" report
            # that SURVIVED c74d9df: pinning the output format below stopped the
            # device being re-negotiated when the format changed MID-playback,
            # but nothing stopped it being closed at eof. Holding the file open
            # keeps one device open across the whole schedule — measured on the
            # real advert path, 5 AO inits for 5 clips -> 1.
            #
            # --keep-open-pause=no is REQUIRED, not cosmetic. Plain
            # --keep-open=yes PAUSES at eof and mpv carries that pause into the
            # next loadfile, so the following clip never advances and never
            # reaches eof — verified to hang playout dead after the first clip.
            # With pause=no mpv just stops on the last frame: eof-reached still
            # goes true on time (measured 3.92s on a 4.00s clip, vs 3.98s with
            # keep-open=no), and every wait-loop in this file already tests
            # eof-reached, so clip timing is unchanged. The visible difference is
            # that the last frame is held across the inter-clip gap instead of
            # blanking to idle black.
            "--keep-open=yes", "--keep-open-pause=no",
            f"--input-ipc-server={self.socket_path}",
            f"--vo={cfg.get('vo') or 'gpu'}",
            f"--hwdec={cfg.get('hwdec') or 'auto'}",
            # A broadcast channel doesn't want subtitles bursting on for any
            # film that happens to ship with a same-name .srt sidecar or a
            # "default" embedded subtitle track — mpv auto-loads/shows both
            # by default (--sub-auto=exact). Off unless a future setting
            # turns it back on for a specific need.
            "--sid=no", "--sub-auto=no",
            # PREFERRED AUDIO LANGUAGE. mpv otherwise takes the track flagged
            # `default`, which on a dual-audio rip is regularly not the one the
            # viewer wants: "I Now Pronounce You Chuck and Larry" (Dual Audio
            # English Hindi) has Hindi at aid 1 with default=yes and English at
            # aid 2, and went to air in Hindi on 2026-08-22. --alang is mpv's
            # own answer, applied at load with no probe, so it costs nothing and
            # works on every clip. Empty config = don't pass it at all, so a
            # station that wants mpv's default-flag behaviour still gets it.
            # PIN THE AUDIO OUTPUT FORMAT so the HDMI sink is opened ONCE and
            # never re-negotiated between clips. The library is wildly mixed —
            # measured live 2026-07-26: voice-over cards are 24000 Hz mono AAC
            # (Kokoro TTS's native rate), adverts 44100 Hz mono, programmes
            # 48000 Hz 5.1 AC3 — so almost every clip boundary changed rate,
            # channel count AND codec at once. mpv's default gapless-audio
            # ("weak") reinitialises the audio device on any format change, and
            # on HDMI that re-negotiation swallows the first fraction of a
            # second: the reported "delay before the audio plays" on VO cards,
            # and adverts/programmes "missing a bit of audio" at the top.
            # Resampling everything to one fixed format costs nothing (it
            # already goes through the dynaudnorm filter below) and keeps the
            # device open across the whole schedule.
            "--audio-samplerate=48000",
            "--audio-channels=stereo",
            "--audio-format=s16",
            "--gapless-audio=yes",
        ]
        # How subtitles LOOK (box or outline, colours, size): the operator's
        # choice in Live > Subtitles, as launch flags so a restart keeps it.
        try:
            import subtitle_style
            args += subtitle_style.launch_args()
        except Exception:  # noqa: BLE001 — never stop mpv launching
            logger.debug("Subtitle style not applied at launch", exc_info=True)
        # RESTORE THE OPERATOR'S LEVEL as a launch flag rather than a
        # set_property after connecting. mpv's software volume belongs to the
        # PLAYER and dies with it (the same class as pause/speed/mute — see
        # loadfile), so without this every restart and every _health_restart
        # came back at mpv's default 100. A flag applies before the first frame;
        # setting it over IPC afterwards would put a burst of full-volume audio
        # on air in the gap. Absent from the config = don't pass it at all, so
        # an install that has never touched the volume launches as before.
        alang = str(cfg.get("audio_language", "eng") or "").strip()
        if alang:
            args.append(f"--alang={alang}")
        vol = _read_volume_state()
        if vol.get("volume") is not None:
            args.append(f"--volume={vol['volume']:.0f}")
        if vol.get("mute") is not None:
            args.append(f"--mute={'yes' if vol['mute'] else 'no'}")
        # A/V sync trim from the display settings panel. This was being READ
        # from hdmi_config.json and then never passed to mpv, so the UI slider
        # silently did nothing (found 2026-07-26 while tracing the audio-delay
        # reports). 0 is a no-op, so an unset/zero config behaves as before.
        try:
            a_delay = float(cfg.get("audio_delay") or 0)
        except (TypeError, ValueError):
            a_delay = 0.0
        if a_delay:
            args.append(f"--audio-delay={a_delay}")
        import hdmi_output
        lower = hdmi_output.picture_lower(cfg)
        if lower:
            args.append(f"--video-margin-ratio-top={lower / 100:.3f}")
        if (cfg.get("vo") or "gpu") == "gpu":
            args.append("--gpu-context=drm")
        conn = (cfg.get("connector") or "").strip()
        if conn and conn != "auto":
            args.append(f"--drm-connector={conn}")
        # Which socket the sound leaves by. Nothing saved = follow the picture;
        # leaving the flag out would mean the headphone jack. See sound_output.py.
        aud = sound_output.resolve(cfg)
        if aud:
            args.append(f"--audio-device={aud}")
        # A full second of sound in hand, not mpv's default 0.1s. Any stall longer
        # than the buffer (opening the guide, a busy moment on the Pi) stops and
        # restarts the HDMI audio stream, and the TV/soundbar then stays SILENT
        # until the player is restarted: seen 2026-12-09 at 16:06:26 and 16:21:15
        # with the HDMI link itself connected throughout. vc4's ceiling is ~1.36s.
        args += ["--alsa-buffer-time=1000000", "--alsa-periods=10"]
        extra_raw = cfg.get("extra_args") or ""
        # The Pi 4's V3D can't run mpv's default high-quality scalers
        # (lanczos + sigmoid/linear upscaling) at 1080p50: upscaling an SD
        # source to HD blows past the ~20ms per-frame budget and mpv drops
        # roughly half the frames (measured ~200 drops/6s → ~21fps presented),
        # which reads as motion judder. profile=fast swaps in cheap bilinear
        # scaling and clears the budget — it's exactly what mpv's own "too
        # slow" log line suggests. A CODE default (like video-sync below) so a
        # Settings-panel save can't silently drop it; override via extra_args.
        # NB a shader that draws at the full size of the screen overruns it all the
        # same, which is why picture_look.py draws on smaller copies.
        if "--profile" not in extra_raw:
            args.append("--profile=fast")
            # The pictures it works on, one byte a colour. Left to itself mpv takes
            # two, and the Pi's memory is what a picture look runs out of: 21
            # thousandths of a second against 14 for the same look (20 is the limit).
            args.append("--fbo-format=rgba8")
        # Smooth motion on mixed-framerate content (the judder fix). A CODE
        # default, not just a config extra-arg, because saving the HDMI Settings
        # panel overwrites extra_args and kept silently dropping it — this way it
        # always applies unless the user explicitly overrides video-sync.
        if "--video-sync" not in extra_raw:
            args.append("--video-sync=display-resample")
        # How far the sound may be nudged to stay with the picture, in per cent. mpv's own
        # 0.125 went from one side to the other several times a minute, and a film's music
        # wandered by 3 ms; at this it is 0.2 ms, and still keeps up (measured on a Pi 4,
        # 1 January 2027). Two clocks in one machine differ by far less.
        if "--video-sync-max-audio-change" not in extra_raw:
            args.append("--video-sync-max-audio-change=0.02")
        for extra in extra_raw.split():
            args.append(extra)
        try:
            gc = json.loads(Path("config/graphics_config.json").read_text())
        except Exception:  # noqa: BLE001
            gc = {}
        # The kind of set the channel is seen on (picture_look.py): shaders and
        # the saturation control, there from the first frame. Changed over IPC
        # after that: see MpvIPC.look_apply.
        import picture_look
        look = picture_look.for_player()
        args += [f"--glsl-shaders-append={p}" for p in look["shaders"]]
        if look["saturation"]:
            args.append(f"--saturation={look['saturation']}")
        # Loudness levelling for THIS output only — applied live by mpv's own
        # audio filter during playback (no up-front pre-encode pass, unlike the
        # rendered continuity assets in asset_pipeline). Uses `dynaudnorm`, NOT
        # `loudnorm`: loudnorm carries a ~3-second lookahead that mpv re-primes
        # on every loadfile, which blanked the first second+ of audio on each
        # new item (user-reported). dynaudnorm levels continuously from the
        # first frame with no startup lookahead — the right tool for a live
        # feed; loudnorm stays where it belongs, the two-pass file render.
        # Peak target is derived from the same true-peak headroom the config
        # already carried, so the intended ceiling is preserved. gausssize=31
        # (~default) keeps the gain changes smooth so dialogue doesn't pump.
        # altboundary (b=1): dynaudnorm's DEFAULT boundary handling mis-gains
        # the first frames of each freshly-loaded clip (empty gain history →
        # over-boost → an audibly clipped/distorted attack), which on short
        # idents/adverts swallowed the opening moment — user #16. The
        # alternative boundary mode fixes the start/end without touching the
        # steady-state leveling (confirmed live on air: clean attacks, no
        # dialogue pumping). A smaller window made it WORSE, so it's the
        # boundary strategy that matters here, not the window length.
        # ...and the two settings that stop it turning tape hiss into a hiss.
        #
        # maxgain was dynaudnorm's default of 10, i.e. up to +20dB. At the
        # START and END of a clip there is no programme material — just the
        # noise floor of a 1980s off-air recording — so the leveller wound the
        # gain all the way up and put that noise floor on air at full volume.
        # Reported 2026-08-14 as a hiss "as each advert starts and stops",
        # which is exactly where an advert has silence at its edges.
        #
        # threshold is the direct cure and is what it exists for: frames whose
        # magnitude is below it are left ALONE rather than normalised, so
        # near-silence stays near-silent. 0.015 is about -36dBFS — below any
        # real dialogue, above the hiss on these transfers.
        #
        # maxgain is capped as well rather than relying on the threshold alone,
        # because the two catch different halves of it: the threshold stops
        # silence being lifted, the cap stops a merely-quiet passage being
        # lifted too far. Both are config so they can be tuned without a code
        # change; 0 disables the threshold, which is ffmpeg's own default.
        if cfg.get("loudnorm_enabled"):
            tp = float(gc.get("loudness_true_peak_db", -1.5))
            peak = min(0.99, max(0.10, 10 ** (tp / 20.0)))
            # DEFAULTS RESTORE THE ORIGINAL BEHAVIOUR (m=10, no threshold).
            # Lowering the cap to 4 was tried on air and was the wrong shape of
            # fix: measured across a whole advert it is a flat ~2.7dB offset,
            # not a taper, so it made the station uniformly quieter without
            # touching what the operator could actually hear — "they fade out
            # well before the end", which the measurements show nothing in this
            # chain does. The knobs stay so the trade can be made deliberately;
            # the defaults no longer make it for you.
            maxgain = float(gc.get("loudness_max_gain", 10.0))
            thresh = float(gc.get("loudness_threshold", 0.0))
            maxgain = min(100.0, max(1.0, maxgain))
            thresh = min(1.0, max(0.0, thresh))
            # Remembered so a per-clip filter can EXTEND it rather than
            # replace it — see DirectPlayout._clip_fade_af. Without the base
            # string kept here the only way back to it is mpv's `af` property,
            # which reports a parsed filter list rather than what was set.
            self.base_af = (f"lavfi=[dynaudnorm=f=500:g=31:p={peak:.3f}"
                            f":m={maxgain:.2f}:t={thresh:.4f}:b=1]")
            args.append(f"--af={self.base_af}")
        return args

    # ---- the picture look (picture_look.py) ----
    tape_shader: Optional[str] = None       # the look of the tape that is in, if one is
    _look_worn: Optional[tuple] = None      # what mpv was last told; None = not known

    def look_apply(self, path: Optional[str] = None) -> None:
        """Wear the look of the channel on air. `path` is the file about to play,
        if there is one: a file of 50 pictures a second, or a tape, leaves the Pi
        time for the light version only."""
        try:
            import channels
            import picture_look
            fast = bool(self.tape_shader) or picture_look.is_fast(path or self.last_file)
            look = picture_look.for_player(channels.current_number(), fast=fast)
            # The tape first: it is the tape that is watched on the set.
            shaders = ([self.tape_shader] if self.tape_shader else []) + look["shaders"]
            worn = (tuple(shaders), look["saturation"])
            if worn == self._look_worn:
                return
            for name, value in (("glsl-shaders", shaders), ("saturation", look["saturation"])):
                r = self.command("set_property", name, value)
                if r is None or r.get("error") not in (None, "success"):
                    logger.warning("mpv did not take the picture look (%s): %s", name, r)
                    return
            self._look_worn = worn
        except Exception:  # noqa: BLE001 — the picture matters more than the look
            logger.exception("Could not put the picture look on")

    def start(self) -> None:
        self._look_worn = None
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._buf = b""
        try:
            os.unlink(self.socket_path)
        except OSError:
            pass
        # An older player stops dead at a setting it has never heard of: Ubuntu 24.04's and
        # Debian 12's had no picture at all for want of --sub-border-style. What it refuses
        # is put its own way, or left out, and it is started again.
        while not self._launch():
            pass

    def _launch(self) -> bool:
        """Start the player and connect to it. False = it refused a setting, which will be
        put differently next time."""
        args = player_fits.fitted(self._mpv_args(), self._refused)
        logger.info("Launching mpv: %s", " ".join(args))
        log = Path("/tmp/tvstation-mpv.log")
        logf = open(log, "ab", buffering=0)
        logf.write(b"\n=== mpv launch " + datetime.now().isoformat().encode() + b" ===\n")
        said_from = logf.tell()
        self.proc = subprocess.Popen(args, stdout=logf, stderr=logf,
                                     stdin=subprocess.DEVNULL)
        # wait for the IPC socket to appear + connect
        for _ in range(100):
            if self.proc.poll() is not None:
                with open(log, "rb") as f:
                    f.seek(said_from)
                    said = f.read().decode("utf-8", "replace")
                no = player_fits.refused(said, args, self._refused)
                if not no:
                    raise RuntimeError("mpv stopped as it started: " + (said.strip()[-400:] or "it did not say why"))
                logger.warning("This version of mpv does not take %s; going on without", no)
                self._refused.append(no)
                return False
            if os.path.exists(self.socket_path):
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(self.socket_path)
                    # Without this, an mpv that goes unresponsive (crashed
                    # but the socket doesn't cleanly EOF) makes recv() block
                    # forever — freezing the ENTIRE playout loop permanently,
                    # since every _play_* method's hold-loop goes through
                    # get()/command(). A timeout turns that into a clean
                    # failure instead (command() already treats a None
                    # reply/send error as "give up"), so the caller's own
                    # eof/path-is-None checks can actually run and recover.
                    s.settimeout(5.0)
                    self._sock = s
                    logger.info("Connected to mpv IPC")
                    return True
                except OSError:
                    pass
            time.sleep(0.1)
        raise RuntimeError("mpv IPC socket never came up")

    def command(self, *args) -> Optional[dict]:
        """Send a command, return its reply dict (skipping async events)."""
        if not self._sock:
            return None
        if self._refused and args[0] == "set_property":
            args = (args[0], player_fits.name_for(args[1], self._refused), *args[2:])
        with self._lock:
            self._rid += 1
            rid = self._rid
            # Coerce Path args to str: mpv's JSON IPC only takes strings, and
            # json.dumps() raises on a PosixPath. Callers routinely hand us a
            # Path (e.g. resolve_voice_audio() returns Optional[Path], passed
            # straight into command("audio-add", vo_path, ...)), which crashed
            # the whole break-playout thread mid-junction — mpv then sat idle
            # until the 20s watchdog restarted it, i.e. a blank screen at the
            # break. Coercing here protects every call site, not just that one.
            clean_args = [str(a) if isinstance(a, Path) else a for a in args]
            payload = json.dumps({"command": clean_args, "request_id": rid}) + "\n"
            try:
                self._sock.sendall(payload.encode())
            except OSError as e:
                self._note_send_failure(e)
                return None
            self._note_send_ok()
            # read lines until we get the reply for this request_id
            deadline = time.time() + 10
            while time.time() < deadline:
                line = self._readline()
                if line is None:
                    return None
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("request_id") == rid:
                    return msg
                # otherwise it's an event or another reply — ignore
        return None

    def _readline(self) -> Optional[str]:
        while b"\n" not in self._buf:
            try:
                chunk = self._sock.recv(65536)
            except OSError:
                return None
            if not chunk:
                return None
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode("utf-8", "ignore")

    # While mpv is gone every call here fails, and the play loop plus the
    # priming threads keep calling — ~10 a second. Logged one line each, a
    # 5.5-minute outage (the HDMI display dropping on 2026-07-30, which took
    # mpv with it) buried its own cause under thousands of identical warnings.
    # First failure and recovery are logged in full; the stretch between is
    # summarised on this interval, with a count, so the log says how long it
    # was down without drowning what happened either side of it.
    _SEND_FAIL_SUMMARY_SECONDS = 30.0

    def _note_send_failure(self, err: BaseException) -> None:
        now = time.time()
        if not self._send_fail_since:
            self._send_fail_since = now
            self._send_fail_count = 0
            self._send_fail_logged = now
            logger.warning("mpv send failed: %s (further failures summarised)", err)
        self._send_fail_count += 1
        if now - self._send_fail_logged >= self._SEND_FAIL_SUMMARY_SECONDS:
            self._send_fail_logged = now
            logger.warning("mpv still unreachable after %.0fs (%d failed sends): %s",
                           now - self._send_fail_since, self._send_fail_count, err)

    def _note_send_ok(self) -> None:
        if self._send_fail_since:
            logger.info("mpv reachable again after %.0fs (%d failed sends)",
                        time.time() - self._send_fail_since, self._send_fail_count)
            self._send_fail_since = 0.0
            self._send_fail_count = 0

    def get(self, prop: str):
        r = self.command("get_property", prop)
        return r.get("data") if r else None

    def _select_subtitles_for(self, video_path: Optional[str]) -> None:
        """Turn subtitles on for whatever's now loaded: subtitle_fetch's
        local sidecar .srt if one matches (and, if the operator has opted
        in with an OpenSubtitles API key, an online fetch saved next to the
        film for next time), else fall back to mpv's own "auto" (an embedded
        track, if the file has one). Called both right after loadfile() (a
        new file might have a different/no sidecar) and immediately when the
        viewer toggles subtitles on mid-file — an online fetch only ever
        happens here, on an explicit ask, never silently in the background
        of a file nobody asked to see subtitled."""
        srt = None
        t0 = time.monotonic()
        online = False
        if video_path:
            import subtitle_fetch
            # LOCAL ONLY on this thread. The online search is two sequential
            # OpenSubtitles requests at timeout=10, and when their API is slow
            # to answer BOTH time out: measured on air 2026-11-20 at 16.1s,
            # 16.2s, 16.8s, 20.0s, 20.1s and 26.1s, every one of it in the
            # fetch and 0.0s in mpv, with the viewer's subtitle key simply dead
            # for that whole time. A local sidecar is 0.01s, so the press now
            # does that much and nothing more, and the search goes to a thread
            # (below) that adds the .srt if and when it arrives.
            #
            # This also corrects the reading in the comment below: the cost IS
            # the fetch, not something downstream of it. The split logging is
            # what finally said so.
            # The engine's own generated clips (cards, VO idents, fades) live
            # in cache/ — on NFS, in a folder of tens of thousands of files.
            # Searching that for a sidecar took 15-28s per clip on air
            # (2026-12-02), stalling every junction that loaded one. They
            # never have subtitles, so don't look. A promo reel and the news are
            # the ones that do: their words are beside them under the same name.
            if _is_generated_clip(video_path):
                own = Path(video_path).with_suffix(".srt")
                news = _is_news(video_path)
                srt = own if (news or own.parent.parent.name == "promo_reels") and own.exists() else None
                online = False
                if srt and news:            # above its strip, until the next file
                    self.command("set_property", "file-local-options/sub-margin-y", _NEWS_SUB_MARGIN)
            else:
                srt = subtitle_fetch.local_sidecar(video_path)
                online = not srt and _wants_online_subtitles(video_path)
        t_fetch = time.monotonic() - t0
        t1 = time.monotonic()
        if srt:
            self.command("sub-add", str(srt), "select")
            if _wants_online_subtitles(video_path):
                self._subtitles_wanted(video_path)      # a programme's; an advert's were made from its own sound
        else:
            self.command("set_property", "sid", "auto")
        t_mpv = time.monotonic() - t1
        # The subtitle toggle (888) was reported as laggy, and
        # guesses the OpenSubtitles fetch. Measured off the log 2026-08-03: the
        # fetch returned "no trustworthy match" in 85ms at 08:22:57.249 and the
        # POST still did not return until 08:23:49.951 — 52.7s later, with the
        # app serving every other request normally throughout. So the cost is
        # downstream of the fetch, not the fetch. Splitting the two halves is
        # what tells us which the next time it happens; logged only when it IS
        # slow, so the ordinary sub-second toggle stays quiet.
        if t_fetch + t_mpv >= 2.0:
            logger.info("Subtitle select took %.1fs — %.1fs finding a .srt, %.1fs in mpv (%s)",
                        t_fetch + t_mpv, t_fetch, t_mpv, "sub-add" if srt else "sid=auto")
        if online:
            self._fetch_subtitles_online_async(video_path)

    @staticmethod
    def _subtitles_wanted(video_path: str) -> None:
        """Have a .srt that has just gone up checked against the soundtrack, if
        it never has been (subtitle_sync.wanted, which only starts a thread)."""
        try:
            import subtitle_sync
            subtitle_sync.wanted(video_path)
        except Exception:  # noqa: BLE001 - never the picture
            logger.debug("Subtitle sync not asked for", exc_info=True)

    def _fetch_subtitles_online_async(self, video_path: str) -> None:
        """Chase an online subtitle WITHOUT the viewer waiting for it.

        Subtitles are already on by the time this starts — from an embedded
        track via sid=auto — so this only ever upgrades the picture, never
        provides the response. If one is found it is added mid-programme, which
        is exactly what a sidecar arriving late looks like to a viewer.

        Two guards matter. The path is checked against what is ACTUALLY on
        screen before the sub-add, because a search can outlive the programme
        that asked for it and mpv's subtitle state belongs to the PLAYER, not
        the clip — a late sub-add would otherwise caption the next programme
        with the last one's dialogue. And a path already being searched is not
        searched again, so holding the subtitle key down cannot start a queue
        of identical requests."""
        with self._sub_fetch_lock:
            if video_path in self._sub_fetch_inflight:
                return
            self._sub_fetch_inflight.add(video_path)

        def _work() -> None:
            try:
                import subtitle_fetch
                t0 = time.monotonic()
                srt = subtitle_fetch.ensure_subtitles(
                    video_path, allow_online=True,
                    timeout=_SUB_ONLINE_TIMEOUT)
                took = time.monotonic() - t0
                if not srt:
                    if took >= 2.0:
                        logger.info("Online subtitle search found nothing for %s "
                                    "(%.1fs, off the viewer's thread)",
                                    Path(video_path).name, took)
                    return
                now_playing = self.last_file
                if now_playing and str(now_playing) != str(video_path):
                    logger.info("Online subtitle arrived for %s after %.1fs, but %s is "
                                "on screen now — not applying it",
                                Path(video_path).name, took, Path(now_playing).name)
                    return
                self.command("sub-add", str(srt), "select")
                self._subtitles_wanted(video_path)
                logger.info("Online subtitle added mid-programme after %.1fs: %s",
                            took, Path(srt).name)
            except Exception:  # noqa: BLE001 — a background nicety must never
                               # take down playout
                logger.exception("Online subtitle fetch failed for %s", video_path)
            finally:
                with self._sub_fetch_lock:
                    self._sub_fetch_inflight.discard(video_path)

        threading.Thread(target=_work, daemon=True,
                         name="subtitle-online-fetch").start()

    def _select_audio_track_for(self, path: Optional[str]) -> None:
        """Pick the audio track that actually MATCHES the picture, when mpv's
        own choice doesn't.

        mpv takes the first/default-flagged audio track. On a dual-audio rip
        that track is sometimes the PAL-paced (25fps) mix sitting against
        NTSC-film (23.976fps) video, which runs ~4% fast and drifts further out
        of sync the longer the programme goes — inaudible in the opening
        minutes, minutes adrift by the end. Live on air 2026-07-30: "Queer as
        Folk S01E17 Solution", whose default track runs 2562s against a 2672s
        picture (ratio 0.9591 = 23.976/25) while its SECOND track matches the
        video exactly. Every other episode in that folder is fine, so this
        can't be a blanket "always take track 2" — it has to be decided per
        file, by duration.

        Only overrides mpv when the default track is materially off AND another
        track is a clearly better match, so a normal single-track file (and the
        near-identical durations of a normal dual-track one) is left alone.

        The probe runs on a THREAD: source media lives on the NAS, where an
        ffprobe costs 1-2s, and loadfile() is called for every advert in a break
        as well as every clip in a junction — seconds of that on the play path
        is exactly the sort of latency the junction timing work went to some
        trouble to remove. Nothing is lost by deciding late: the drift this
        catches only becomes audible minutes in, so switching a second or two
        after the cut is inaudible, and a cached answer (the common case, since
        adverts and idents repeat) applies immediately anyway."""
        if not path or str(path).endswith(".edl"):
            return      # a clock reel's EDL chooses its own track (clock_reel.prepare)
        chosen = _AUDIO_AID_OVERRIDE.get(os.path.abspath(path))
        if chosen:
            self._apply_audio_aid(path, chosen)
            return
        cached = _AUDIO_AID_CACHE.get(path, "miss")
        if cached != "miss":
            self._apply_audio_aid(path, cached)
            return

        def _work():
            aid = _best_audio_aid(path)
            _AUDIO_AID_CACHE[path] = aid
            self._apply_audio_aid(path, aid)

        threading.Thread(target=_work, daemon=True).start()

    def _apply_audio_aid(self, path: str, aid: Optional[int]) -> None:
        """Switch to audio track `aid` if the file it was decided for is still
        the one on air — a threaded probe can land after the next cut."""
        if aid is None:
            return
        if self.get("path") not in (path, str(Path(path).resolve())):
            return
        logger.info("Audio track %d selected for %s (%s)", aid, Path(path).name,
                    "chosen in the Library" if _AUDIO_AID_OVERRIDE.get(os.path.abspath(path))
                    else "mpv's default track doesn't match the video length")
        self.command("set_property", "aid", aid)

    loads = 0       # how many files it has been given: see DirectPlayout._new_picture_up
    next_gain = 0.0     # dB for the next file only, after the levelling and beside the volume

    def loadfile(self, path: str, start: float = 0.0) -> None:
        """`start` is where in the file to open it, for a picture that must not
        show the file's own beginning first."""
        # Remember what was last put on screen. Every route to the picture goes
        # through here, so this is the engine's own answer to "what is on air",
        # available without asking mpv — which matters because the status poll
        # reads it every few seconds from every open tab, and an IPC round trip
        # there would have web traffic taking the lock playout drives the
        # picture through. The on-demand /api/playback/on-air-file still asks
        # mpv directly when the freshest possible answer is worth a round trip.
        # Absolute, always. Callers pass a mix — generated cache clips come
        # through relative ("cache/control_desk/x.mp4"), library media absolute
        # — and the Rundown compares this against schedule rows, which are
        # always absolute. Normalising here means the comparison can be a plain
        # equality rather than every reader guessing which form it got.
        try:
            self.last_file = os.path.abspath(path)
        except Exception:  # noqa: BLE001 — a bookkeeping detail, never the picture
            self.last_file = path
        # A programme uploaded inside a box fills the screen instead: zoom to the
        # box picture_box.py found. Passed WITH the load, as a per-file option, so
        # the first frame is already right and the next file starts unzoomed.
        self.look_apply(self.last_file)
        crop = None
        clock_opts = None
        opts = [f"start={start:.2f}"] if start > 0.5 else []
        gain, self.next_gain = self.next_gain, 0.0
        if gain:
            opts.append(f"volume-gain={gain:g}")
        if str(path).endswith(".edl"):
            # A junction clock playing out of its pre-built reel: point it at
            # the second airing NOW, with its fades — see playout/clock_reel.py.
            try:
                from playout import clock_reel
                clock_opts = clock_reel.prepare(path)
            except Exception:  # noqa: BLE001 — the reel still plays, just unfaded
                logger.exception("Clock reel prepare failed")
        elif _is_news(path):
            opts.append(f"sub-margin-y={_NEWS_SUB_MARGIN}")     # its subtitles go above its strip
        elif not _is_generated_clip(path):
            import picture_box
            crop = picture_box.crop_for(self.last_file)
            import film_speed
            if film_speed.speed_of(self.last_file) != 1.0:
                opts.append(film_speed.MPV_OPTION)
        if clock_opts:
            r = self.command("loadfile", path, "replace", -1, clock_opts)
            if r is not None and r.get("error") not in (None, "success"):
                logger.warning("mpv refused the clock's options (%s) — loading it plain", r.get("error"))
                self.command("loadfile", path, "replace")
        elif crop or opts:
            if crop:
                logger.info("Boxed picture: showing %s as %s", Path(path).name, crop)
                opts.append(f"video-crop={crop}")
            r = self.command("loadfile", path, "replace", -1, ",".join(opts))
            if r is not None and r.get("error") not in (None, "success"):
                logger.warning("mpv refused the load with %s (%s) — loading it plain", opts, r.get("error"))
                self.command("loadfile", path, "replace")
        else:
            self.command("loadfile", path, "replace")
        self.loads += 1
        if path != self._sub_delay_path:
            # A new file starts from ITS OWN saved offset, not from zero and
            # not from the last file's — see _sub_delay_base. Matched on the
            # absolute path because callers pass a mix of relative and absolute
            # (self.last_file, set just above, is the normalised form).
            self._sub_delay = (self._sub_delay_base
                               if (self._sub_delay_base_path
                                   and self.last_file == self._sub_delay_base_path)
                               else 0.0)
            self._sub_delay_path = path
        self.command("set_property", "sub-delay", self._sub_delay)
        self._select_audio_track_for(path)
        if self._sid != "no":
            self._select_subtitles_for(path)

    def zoom_if_on_air(self, path: str, crop: str) -> bool:
        """A box was found in `path` while it was already playing. True if it is on."""
        if self.last_file == path and self.get("path") == path:
            logger.info("Boxed picture: showing %s as %s (already on air)", Path(path).name, crop)
            self.command("set_property", "file-local-options/video-crop", crop)
            return True
        return False

    def set_subtitles(self, enabled: bool) -> None:
        # An explicit choice, which outranks a programme's "always subtitle
        # this" flag until the programme ends (see clear_subtitle_override).
        # Without that, switching them off during a foreign film would last
        # only until the next ad break: every break reloads the file, and the
        # flag would put them straight back.
        self._sub_override = bool(enabled)
        self._sub_forced = False
        self._sid = "auto" if enabled else "no"
        if enabled:
            self._select_subtitles_for(self.get("path"))
        else:
            self.command("set_property", "sid", "no")

    def clear_subtitle_override(self) -> None:
        """Forget the operator's choice — called when a new PROGRAMME starts,
        so it lasts for the programme they made it during and no longer."""
        self._sub_override = None

    def release_forced_subtitles(self) -> None:
        """Take subtitles back down if a previous programme's flag is what put
        them up. Without this a single subtitled film would leave them on for
        everything after it, which is not what tagging one film asked for.
        An operator who switched them on themselves is left alone."""
        if self._sub_forced:
            self._sub_forced = False
            self._sid = "no"
            self.command("set_property", "sid", "no")

    def apply_subtitle_preference(self, always: bool) -> None:
        """Honour a programme's `subtitles` metadata for the file just loaded,
        unless the operator has already said otherwise for this programme."""
        if self._sub_override is not None:
            return
        if always and self._sid == "no":
            self._sid = "auto"
            self._sub_forced = True
            self._select_subtitles_for(self.get("path"))

    def set_subtitle_delay(self, seconds: float) -> None:
        self._sub_delay = float(seconds)
        self._sub_delay_path = self.get("path")
        self.command("set_property", "sub-delay", self._sub_delay)

    def set_subtitle_baseline(self, path: Optional[str], seconds: float) -> None:
        """Arm this programme's SAVED subtitle offset, so every load of that
        file starts there — including the reload after each ad break, which is
        why it is armed for the programme rather than set once at its start.

        Applied immediately if the file is already on screen; a live Control
        Desk nudge afterwards still wins for as long as that file is up (it
        goes through set_subtitle_delay, above)."""
        try:
            self._sub_delay_base_path = os.path.abspath(path) if path else None
        except Exception:  # noqa: BLE001 — bookkeeping, never the picture
            self._sub_delay_base_path = path
        self._sub_delay_base = float(seconds or 0.0)
        if self._sub_delay_base_path and self.last_file == self._sub_delay_base_path:
            self._sub_delay = self._sub_delay_base
            self._sub_delay_path = self.get("path")
            self.command("set_property", "sub-delay", self._sub_delay)

    def seek_abs(self, seconds: float) -> None:
        if seconds and seconds > 0.5:
            self.command("seek", seconds, "absolute")

    def stop(self) -> None:
        try:
            self.command("quit")
        except Exception:  # noqa: BLE001
            pass
        if self.proc:
            try:
                self.proc.terminate()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- player
def _slot_secs(slot: dict) -> int:
    """Seconds-since-midnight of a slot's scheduled HH:MM start."""
    try:
        h, m = (slot.get("time") or "00:00").split(":")
        return int(h) * 3600 + int(m) * 60
    except (ValueError, AttributeError):
        return 0


# A broadcast day does NOT end at midnight — it ends when the station signs
# off, which here is routinely 03:00-05:00 the following morning. schedule_
# generator writes that tail into the SAME day's array, with ordinary
# wall-clock times ("00:23", "02:53", and a trailing closedown at "04:31"),
# because those times are what the listing has to print.
#
# So a day's array is really two runs: everything up to midnight, then the
# after-midnight tail. Sorting the whole thing by time-of-day — which is what
# every reader used to do — moves that tail to the FRONT of its own day, about
# 22 hours early. Live consequences on 2026-08-08/09, all one bug:
#   * Saturday aired its SUNDAY-morning slots on SATURDAY morning
#     ("slot 4/27 Paranormal Witness: The Motel" 02:12, "slot 5/27 Jessabelle"
#     02:53, "slot 6/27 Closedown" 04:31);
#   * with the tail spent, the array ran out when the 22:12 film ended, giving
#     "Large 85320s slack gap before ?" and a night of random slack fill;
#   * the leading 00:00 closedown row was left claiming 00:00->09:00 (540 min)
#     over a window the previous day's tail actually owns.
# The wrap is unambiguous in the STORED order (which is already correct): the
# one place the clock goes backwards, from the late evening into the small
# hours. Detect it there rather than trusting a sort.
_WRAP_FROM_SECS = 12 * 3600     # a genuine wrap leaves a PM time...
_WRAP_INTO_SECS = 12 * 3600     # ...and lands in the small hours, never midday


def _split_broadcast_day(raw: List[dict]) -> Tuple[List[dict], List[dict]]:
    """(before midnight, after midnight) for one day's stored slot array.

    The tail's times are already on the FOLLOWING calendar day's clock, which
    is what makes this worth separating: once split, both halves can be
    compared against a plain _now_secs() with no offset arithmetic anywhere
    else. An array that never wraps (an ordinary day ending before midnight)
    returns (everything, [])."""
    prev = None
    for i, s in enumerate(raw):
        cur = _slot_secs(s)
        if (prev is not None and cur < prev
                and prev >= _WRAP_FROM_SECS and cur < _WRAP_INTO_SECS):
            return raw[:i], raw[i:]
        prev = cur
    return list(raw), []


# Only real programmes and films are worth an online subtitle search. Every
# loadfile used to run one with subtitles on -- break cards, fades, bumpers,
# adverts, idents -- and it blocks the playout thread: on 2026-11-16 the
# OpenSubtitles search was taking 11-18s, so each mid-programme break froze on
# its 3.5s end card for ~15s before the first advert (it had been ~4s), and the
# Rundown ran a couple of adverts ahead of the picture. Furniture still gets a
# local .srt if one sits next to it; it just never goes online.
_SUB_SRC = {"at": -1e9, "sources": {}}
_SUB_PROGRAMME_TYPES = ("program", "programs", "programme", "film", "films")

# How long each OpenSubtitles request may take on the VIEWER-TRIGGERED path.
# subtitle_fetch's default is 10s per request and _search makes two of them in
# sequence, so a slow API cost ~20s. Measured on air 2026-11-20: 16.1s, 16.2s,
# 16.8s, 20.0s, 20.1s and 26.1s, all of it in the fetch, with the viewer's
# subtitle key dead throughout. The search is now off the press thread as well
# (see MpvIPC._fetch_subtitles_online_async), but a subtitle that lands half a
# minute into the programme is still no use to whoever asked for it.
# enrichment.py's background sweep keeps the longer default.
_SUB_ONLINE_TIMEOUT = 3.5


_GENERATED_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache") + os.sep


def _is_generated_clip(path: Optional[str]) -> bool:
    """True for files the station rendered itself under cache/ (cards, VO
    idents, blackouts) — never programmes, never subtitled."""
    if not path:
        return False
    try:
        return os.path.abspath(str(path)).startswith(_GENERATED_CACHE_DIR)
    except Exception:  # noqa: BLE001
        return False


# From the bottom, of a screen 720 high: the strip along the news is up to 115.
_NEWS_SUB_MARGIN = 125


def _is_news(path: str) -> bool:
    """Is it a half hour of news the station made, its own or for another channel?"""
    return os.path.abspath(str(path)).startswith(os.path.join(_GENERATED_CACHE_DIR, "news", ""))


def _wants_online_subtitles(path: Optional[str]) -> bool:
    if not path:
        return False
    try:
        import channels
        now = time.monotonic()
        if now - _SUB_SRC["at"] > 300:
            data = json.loads((channels.CONFIG_DIR / "media_sources.json").read_text())
            _SUB_SRC["sources"] = {s["name"]: s for s in data.get("sources", [])
                                   if isinstance(s, dict) and s.get("name")}
            _SUB_SRC["at"] = now
        name, _root = channels._owning_source(str(path), _SUB_SRC["sources"])
        if not name:
            return False            # generated cards, cache clips, blackouts
        kind = (_SUB_SRC["sources"].get(name, {}).get("type") or "").lower()
        return kind in _SUB_PROGRAMME_TYPES
    except Exception:  # noqa: BLE001 — unknown: behave as before
        return True


def _now_secs() -> int:
    n = datetime.now()
    return n.hour * 3600 + n.minute * 60 + n.second


def _counter_reading(seconds: Any) -> str:
    """A tape counter reading, for the log. Its own four lines rather than an
    import of the shelf's: that module pulls in PIL, and this one is imported
    on a station with no graphics stack at all."""
    s = int(max(0.0, float(seconds or 0.0)))
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def _any_hdmi_status() -> Optional[str]:
    """'connected' if ANY HDMI connector reports connected, 'disconnected' if
    there are HDMI connectors and none is, None if there are none at all.

    For connector "auto", which is how most installs run and is exactly the
    case _watch_playback_health used to skip entirely: mpv picks whichever
    connector has a display, so "is a display connected anywhere" is the right
    question. On the station Pi the TV is on the second port (HDMI-A-2) and
    HDMI-A-1 always reads disconnected, so asking about the first one alone
    would be wrong in a way that never recovers."""
    statuses = []
    for f in glob.glob("/sys/class/drm/*-HDMI-A-*/status"):
        try:
            statuses.append(Path(f).read_text().strip())
        except OSError:
            continue
    if not statuses:
        return None
    return "connected" if "connected" in statuses else "disconnected"


def _connector_status(connector: str) -> Optional[str]:
    """'connected' | 'disconnected' | 'unknown' for a DRM connector name
    (e.g. 'HDMI-A-2') via sysfs — the same signal mpv itself relies on to
    pick a primary DRM device. None if the connector doesn't exist. Globbed
    because the cardN prefix isn't fixed (varies by system)."""
    matches = glob.glob(f"/sys/class/drm/*-{connector}/status")
    if not matches:
        return None
    try:
        return Path(matches[0]).read_text().strip()
    except OSError:
        return None


# --------------------------------------------------------------------------- mid-programme ad breaks
# Reinstated from the old HLS engine's playout/advert_planner.py — real
# UK-TV convention of splitting a long film/programme into parts with
# commercial breaks, rather than only ever airing adverts between shows.
# The old engine did this by slicing a pre-normalized programme's .ts
# segments; there's no such thing here (direct playback is zero-transcode),
# so it's reimplemented as: play the source file up to a time boundary, cut
# to a break, then reload the SAME file and seek to resume — no re-encoding.
# A still picture does not need twenty-five identical frames a second. These
# cards are a single PNG held for N seconds, and encoding them at full rate was
# most of what a card cost to build. Measured on this box, a 65-second still:
# 25fps 31.9s, 5fps 5.9s, 1fps 2.6s — same duration to the millisecond, same
# picture. 5 keeps a comfortable margin for anything that samples frames while
# still cutting the cost by five, and is only ever used where there is no fade
# to render.
_STILL_FPS = 5

_ADVERT_RULES_PATH = Path("config/advert_rules.json")
_ADVERT_RULES_DEFAULTS = {
    "enabled": True,
    "within_programme_breaks": True,
    "break_target_seconds": 150,
    "min_part_minutes": 5,
    "blackout_enabled": True,
    "blackout_seconds": 0.5,
    # Adverts longer than this are never selected — some YouTube-sourced
    # items are actually multi-minute compilation reels, not single spots.
    # 0/None disables the cap. Also protects the break budget (a single
    # over-long draw could otherwise blow a whole break reservation).
    "max_advert_seconds": 150,
    # Kept in step with advert_planner._DEFAULTS, which the schedule build uses.
    "min_advert_seconds": 8,
    "max_advert_plays_per_day": 3,
    "max_advert_seconds_per_hour": 420,
    "breaks_by_duration": [
        {"max_minutes": 20, "breaks": 0},
        {"max_minutes": 35, "breaks": 1},
        {"max_minutes": 55, "breaks": 2},
        {"max_minutes": 80, "breaks": 3},
        {"max_minutes": 9999, "breaks": 4},
    ],
}


# Break furniture sizing (used by _play_break to keep a break inside the
# reservation the scheduler budgeted for it — see the ~100s film-tail overrun
# quantified 2026-07-20). The END-OF-PART/PART-N+1 cards render ~3.5s each; we
# reserve one card's worth at the end so the closing card lands in-budget.
_BREAK_CARD_RESERVE_SECS = 4.0
# A little give so a break can round UP to a spot that slightly overshoots
# rather than always stopping short — landing a hair long is cheap, dead air is
# not, and the schedule's per-break furniture allowance absorbs a few seconds.
_SPOT_FIT_SLACK_SECS = 6.0
# Draw budget for filling a break's advert run — not a target, just a hard
# ceiling so a small/skewed library (lots of brand repeats or over-length
# reels to skip past) can't loop forever. Generous enough for even the
# longest slot-fill break (break_fill_max_seconds=720s) at the shortest
# realistic spot length.
_BREAK_DRAW_MAX_ITERS = 120


def _advert_rules_path() -> Path:
    """This channel's advert rules, the same file its schedule was built with.
    Reading the shared one regardless ran every channel's live breaks to the
    first channel's rules."""
    try:
        import channels
        return Path(channels.config_path("advert_rules.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _ADVERT_RULES_PATH


def _load_advert_rules() -> dict:
    rules = dict(_ADVERT_RULES_DEFAULTS)
    try:
        rules.update(json.loads(_advert_rules_path().read_text()))
    except Exception:  # noqa: BLE001
        pass
    return rules


def _breaks_for_duration(minutes: float, rules: dict) -> int:
    """How many ad breaks a programme of this length should carry."""
    for band in sorted(rules.get("breaks_by_duration", []), key=lambda b: b["max_minutes"]):
        if minutes <= band["max_minutes"]:
            return int(band["breaks"])
    return 0


# --------------------------------------------------------------------------- Control Desk
# Manual live overrides (clock/test card/commercial break/sequence builder/
# queue-a-file/voice-over-now) — reinstated from playout/controller.py's
# Control Desk, which built these against the old HLS engine's segment-based
# Channel/hold machinery. There's no such channel here; "hold" is just:
# stop following the schedule and loop a fixed list of files until released.
# The old renderers (clock ident, test card, start-up caption, VO-over-a-graphic)
# all still work as-is — they're one-time ffmpeg/PIL renders, not the
# continuous transcode this station moved away from — they just come back as
# an AssetManifest (segment-based), so _manifest_to_file below stream-copies
# (no re-encode) that into one standalone file mpv can loadfile directly.
_RENDER_CACHE_DIR = Path("cache/normalized")
# Set (per thread) while an OPTIONAL junction step is built cold, on air,
# with the holder already looping. Card joins then skip the ffmpeg transition
# render and air the cards back to back on their own baked fades: that render
# is 20-40s on a quiet Pi and took 66-121s under load on 2026-12-08 21:56,
# all of it blank screen. Operator: "Yes, use a cut".
_COLD_BUILD = threading.local()

_CD_STANDALONE_DIR = Path("cache/control_desk")
# The guide's frames. Redrawn on every keypress and kept by nobody, so they
# live on tmpfs and are written uncompressed — see playout/epg.py's save. One
# file per frame (see show_epg), with the old ones swept up behind.
_EPG_FRAME_DIR = Path("/tmp/tvstation-epg")

_BLACKOUT_DIR = Path("graphics")


def _read_offair_flag() -> bool:
    """The stored On Air / Off Air state, read at construction.

    Absent key = on air, which is what every install had before this was
    persisted, so an untouched playout.json keeps its old behaviour."""
    try:
        return bool(json.loads(_PLAYOUT_CFG.read_text()).get("offair", False))
    except Exception:  # noqa: BLE001 — no file, bad JSON: assume on air
        return False


def _console_when_offair() -> bool:
    """Whether going Off Air should hand the screen back to the console
    (showing the Pidiffusion caption) rather than holding on black.

    Read per call, not cached, so the switch takes effect on the very next
    toggle instead of at the next restart. Defaults to False: the old
    behaviour keeps mpv on the display, which is faster to come back from and
    does not re-run the HDMI handshake — see _release_display for the trade."""
    try:
        cfg = json.loads(_PLAYOUT_CFG.read_text())
        return bool(cfg.get("console_when_offair", False))
    except Exception:  # noqa: BLE001
        return False


def _write_offair_flag(offair: bool) -> None:
    """Persist On Air / Off Air, preserving every other key in playout.json
    (`mode` in particular — losing it would boot the box as a headless control
    panel with no TV output at all).

    Best-effort and never raises: failing to record the flag must not take the
    station off air, it just means the next restart comes back on air."""
    try:
        try:
            cfg = json.loads(_PLAYOUT_CFG.read_text())
        except Exception:  # noqa: BLE001
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        if bool(cfg.get("offair", False)) == bool(offair):
            return                     # no change — don't churn the file
        cfg["offair"] = bool(offair)
        # Write-then-rename: a power cut mid-write must not leave a truncated
        # playout.json, which would lose `mode` as above.
        tmp = _PLAYOUT_CFG.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        tmp.replace(_PLAYOUT_CFG)
    except Exception:  # noqa: BLE001
        logger.warning("Could not record On Air/Off Air state in %s — it will "
                       "come back ON AIR after a restart", _PLAYOUT_CFG, exc_info=True)


def _read_volume_state() -> dict:
    """The stored output level, read when mpv is LAUNCHED.

    The level is mpv's own software volume (see DirectPlayout.adjust_volume for
    why, rather than the ALSA mixer), and mpv's software volume dies with the
    player — so every restart, and every _health_restart, previously came back
    at mpv's default 100 and blew the set's doors off at whatever hour it
    happened. It belongs in playout.json for the same reason Off Air does: it is
    box-wide (there is one output and one volume — see /api/control/volume), and
    it is something the operator SET and expects to still be set.

    Returns {} when there is nothing stored or the stored value is nonsense, so
    an untouched playout.json launches mpv exactly as it did before."""
    out: dict = {}
    try:
        cfg = json.loads(_PLAYOUT_CFG.read_text())
        if not isinstance(cfg, dict):
            return {}
        if cfg.get("volume") is not None:
            # Clamped on the way IN as well as out: a hand-edited 500 in the
            # file must not launch mpv amplifying and clipping.
            out["volume"] = max(0.0, min(100.0, float(cfg["volume"])))
        if cfg.get("mute") is not None:
            out["mute"] = bool(cfg["mute"])
    except Exception:  # noqa: BLE001 — no file, bad JSON, non-numeric level
        return {}
    return out


def _write_volume_state(volume: Optional[float], mute: Optional[bool]) -> None:
    """Persist the output level, preserving every other key in playout.json
    (`mode` and `offair` in particular — see _write_offair_flag).

    Best-effort and never raises: failing to record the level must not stop the
    volume actually changing, it just means the next restart comes back at
    whatever was last stored."""
    if volume is None:
        return
    try:
        try:
            cfg = json.loads(_PLAYOUT_CFG.read_text())
        except Exception:  # noqa: BLE001
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        level = max(0.0, min(100.0, float(volume)))
        muted = bool(mute)
        if cfg.get("volume") == level and bool(cfg.get("mute", False)) == muted:
            return                     # no change — don't churn the file
        cfg["volume"] = level
        cfg["mute"] = muted
        # Write-then-rename, as above: a power cut mid-write must not leave a
        # truncated playout.json and lose `mode`.
        tmp = _PLAYOUT_CFG.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        tmp.replace(_PLAYOUT_CFG)
    except Exception:  # noqa: BLE001
        logger.warning("Could not record the volume in %s — it will come back at "
                       "the last stored level after a restart", _PLAYOUT_CFG,
                       exc_info=True)


def _ensure_blackout_clip(seconds: float) -> Optional[str]:
    """A brief black+silent filler clip — the classic UK-TV cut-to-black beat
    between a programme and its break, and between individual spots within
    one. Generated once with a plain ffmpeg call (no AssetManifest/segment
    machinery — this is a static file played directly via loadfile, not
    something transcoded on every use) and cached at the same path the old
    HLS engine used, so a clip made before the direct-playback pivot is
    reused rather than rebuilt."""
    seconds = max(0.1, float(seconds))
    raw = _BLACKOUT_DIR / f"blackout_{seconds:.2f}s.mp4"
    if raw.exists():
        return str(raw)
    raw.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=black:size=1920x1080:rate=25:duration={seconds}",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", str(seconds),
        # Tag the range (see playout/asset_pipeline.py's normalize_asset). It
        # matters most here of all: this clip is nothing BUT black, so an
        # untagged one is exactly the case where a decoder guessing level 0
        # instead of 16 shows up as "black isn't black".
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
        "-c:a", "aac", "-b:a", "128k",
        str(raw),
    ]
    try:
        # Timeout scales with the clip: a flat 30s wasn't enough for the longest
        # of these (a 30s 1080p black encode takes longer than that on a Pi), and
        # the kill left a TRUNCATED file behind — which the raw.exists() check
        # above then served to air forever, since a partial file exists just as
        # happily as a good one. Found live as a 48-byte blackout_30.00s.mp4 with
        # no moov atom. Hence both the roomier budget and the unlink below.
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=max(30.0, seconds * 4))
        if result.returncode != 0:
            logger.error("Blackout clip generation failed: %s", result.stderr.strip())
            raw.unlink(missing_ok=True)
            return None
        return str(raw)
    except Exception:  # noqa: BLE001
        logger.exception("Blackout clip generation failed")
        raw.unlink(missing_ok=True)
        return None


def _silence() -> Optional[str]:
    """Five minutes of nothing, to keep the player going under pages drawn over it."""
    out = _BLACKOUT_DIR / "silence.m4a"
    if out.exists():
        return str(out)
    part = out.with_name("silence.part.m4a")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "anullsrc=r=48000:cl=stereo", "-t", "300", "-c:a", "aac", "-b:a", "64k", str(part)],
                       check=True, capture_output=True, timeout=60)
        part.replace(out)
        return str(out)
    except (OSError, subprocess.SubprocessError):
        logger.exception("Silence could not be made")
        part.unlink(missing_ok=True)
        return None


def _ensure_static_clip() -> Optional[str]:
    """A short greyscale TV-static ('snow') clip, rendered once and cached, then
    looped by mpv for the STANDBY step's "dead channel" look. Deliberately tiny
    (480x270) and silent so it costs almost nothing to decode/loop — the whole
    point of standby is to free the cores for enrichment, not spend them drawing
    noise. mpv scales it up to the screen (the blocky result is exactly the
    retro analogue-snow look). Silent on purpose: the live-output loudness
    filter would otherwise amplify any hiss to full volume."""
    raw = _BLACKOUT_DIR / "static_snow.mp4"
    if raw.exists():
        return str(raw)
    raw.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "nullsrc=s=480x270:r=25:d=6",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        # Per-pixel, per-frame random luma = full black-to-white snow. Slow to
        # GENERATE, but it's one-off and cached; decode of the result is cheap.
        "-vf", "format=gray,geq=lum='random(1)*255',format=yuv420p",
        "-t", "6",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
        "-c:a", "aac", "-b:a", "128k",
        str(raw),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            logger.error("Static clip generation failed: %s", result.stderr.strip())
            raw.unlink(missing_ok=True)
            return None
        return str(raw)
    except Exception:  # noqa: BLE001
        # Bin the partial: the raw.exists() check above can't tell a truncated
        # file from a good one, so leaving it would serve it to air forever
        # (see _ensure_blackout_clip).
        logger.exception("Static clip generation failed")
        raw.unlink(missing_ok=True)
        return None


class DirectPlayout(CatchupMixin, OpeningMixin, HandoverMixin):
    """Plays today's schedule as a live channel: resolves each slot to source
    files LAZILY (no whole-day probing), plays them straight through mpv, seeks
    into the current programme by wall-clock, and advances slot-by-slot. Advert
    breaks are filled with real ad files and cut to the next programme at its
    scheduled time, so programmes stay roughly anchored to the clock."""

    def __init__(self, scanner=None, scheduler=None):
        self.mpv = MpvIPC()
        self._stop = threading.Event()
        self._scanner = scanner        # reuse the app's singletons when embedded
        self._scheduler = scheduler
        # Which of the station's channels is on air. Only ever one — this is a
        # single Pi driving a single TV — so switching means re-pointing this
        # player, not running a second one. See switch_channel and channels.py.
        try:
            import channels
            self._channel_number = channels.current_number()
        except Exception:  # noqa: BLE001 — an unconfigured station is channel 1
            self._channel_number = 1
        # Bumped on every channel change so the run loop knows to abandon the
        # running order it is part-way through and re-tune, the same way the
        # Control Desk hold and the midnight rollover interrupt it.
        self._channel_gen = 0
        self._switch_seq = 0        # presses of a channel button: see switch_channel
        self._tuner = None          # channel_change.Tuner, once it has been used
        self._joining = False       # the next file is a new channel's first: see _open_at
        # Continuity VO primed for the NEXT programme: `path` is a fully
        # rendered ident+VO clip (see _clip_with_voiceover), built in the
        # background while the current show plays, so the junction never
        # waits and there's no live audio-mixing at play time.
        self._vo = {"title": None, "path": None}
        self._vo_priming = None
        # (path, mtime, size) -> the file to actually play for it: itself when
        # it already carries audio, else a silenced remux. Memoised because the
        # probe would otherwise run on every step build, on the junction's
        # critical path. See _with_silent_audio.
        self._silent_audio_fixed: dict = {}
        # Guards the background pre-warm so a rescan storm can't start a second
        # walk over the same library. See prewarm_silent_audio.
        self._silent_warming = False
        # Background-primed continuity lines for the other junction slot
        # types. now-next/tomorrow get their whole built card+audio primed
        # ahead, same shape as _evening_promo. transition's `path` is a
        # fully rendered bumper+VO clip, same shape/reasoning as `_vo`
        # above. closedown/ident-vo only cache the spoken line + its
        # resolved audio (their FILE — an advert, ident, or override — is
        # always chosen freshly at build time, never cached). Falls back to
        # today's exact synchronous build whenever a key doesn't match —
        # see playout/llm_script.py and the _prime_*_async methods.
        self._transition = {"title": None, "path": None}
        self._transition_priming = None
        self._closedown = {"key": None, "text": None, "audio": None}
        self._closedown_priming = None
        self._now_next = {"key": None, "files": None}
        self._now_next_priming = None
        self._tomorrow = {"key": None, "files": None}
        self._tomorrow_priming = None
        # Only the spoken line is cached, not a built file — the ident FILE
        # itself may be overridden per-sequence-step (ident_path/mute), so
        # the actual ident clip is always chosen synchronously as today;
        # priming only saves the slow part (LLM text + TTS synth).
        self._ident_vo = {"key": None, "text": None}
        self._ident_vo_priming = None
        # The junction's closing Producer "card" step(s), fully pre-rendered
        # (finished FILES, keyed by next-programme title -> {asset_id: file})
        # — unlike _ident_vo above, which only caches the spoken line. See
        # _prime_junction_card_async for why a whole-file cache is needed
        # here specifically.
        self._junction_card: Dict[str, Any] = {"key": None, "files": None}
        self._junction_card_priming: Optional[str] = None
        # live status for the web UI
        self._running = False
        self._now = {"title": None, "type": None}
        # Which PROGRAMME this slot belongs to, distinct from self._now (which
        # tracks whatever's literally on screen this second — an ident, a
        # break card, a hold, etc). Set only when a real programme starts
        # (never touched during its junction/breaks), so the sidebar can keep
        # showing "The Golden Girls" as the on-air title straight through a
        # mid-programme break instead of it flipping to "Mid Programme Break".
        self._current_programme: Optional[dict] = None
        # Cross-midnight overrun state, maintained by _resume_overnight_overrun
        # on every pass of run()'s outer loop (see _overrunning_yesterday_slot).
        # _overrun_cover_until: today's clock time (secs) that YESTERDAY's last
        #   programme is still scheduled to occupy, or 0 when nothing overruns.
        #   Today's leading 00:00 "closedown" row up to that point is only the
        #   scheduler's cover for that overrun, not a real sign-off.
        # _overrun_spent_key: the overrun slot whose media has already played
        #   out, so re-entering the loop inside the same window can't spin on
        #   trying to resume a file with nothing left in it.
        self._overrun_cover_until: int = 0
        self._overrun_spent_key: Optional[tuple] = None
        # Set when yesterday's overrun finishes, so the next tune-in starts at
        # the next UNSTARTED slot instead of joining a passed one mid-file.
        self._overrun_needs_clean_tune: bool = False
        self._thread = None
        # "Coming up next" lower-third aston shown over the tail of a programme.
        # _pending_next_title is set at each slot start (the next programme's
        # name); _aston holds {title, trigger_pos, shown} while a programme is
        # armed, or None. See _arm_aston / _aston_tick / _clear_aston.
        self._pending_next_title: Optional[str] = None
        self._aston: Optional[dict] = None
        # Shared guard so the two "coming up later this evening" round-ups (the
        # multi-slide break-slot promo AND the single slack-fill card) can't
        # fire back-to-back at the same evening junction — see _evening_promo_*.
        self._last_evening_promo_at = 0.0
        # Control Desk: a manual override, looping until returned to schedule.
        self._hold_files: Optional[List[str]] = None
        self._hold_label: Optional[str] = None
        # When a hold is a lone ident (Control Desk "play ident"), freeze on the
        # last frame and hold the still until the operator acts, rather than
        # re-looping the animation — real-TV ident-under-announcement (#17).
        self._hold_freeze = False
        # Seconds to seek into a Control Desk hold's first file before it starts
        # (a "play from this position" scrub) — consumed once by _play_hold; 0 =
        # from the top.
        self._hold_start_seconds = 0.0
        # A hold that is a TAPE: the same files, but each with an in-point and a
        # length, because a recording joins a programme wherever the timer
        # started and leaves it wherever the timer (or the tape) ran out. Held
        # alongside _hold_files rather than instead of it, so everything that
        # already asks "is something held?" keeps working untouched.
        self._hold_segments: Optional[List[dict]] = None
        # The tape currently threaded up, for the status line and so the shuttle
        # keys know they have something to wind.
        self._tape_playing: Optional[dict] = None
        # Where that tape is standing, and whether it is sitting on a frozen
        # frame. Both kept here rather than asked of mpv, because the status
        # poll that reads them runs from every open remote every few seconds —
        # see the note on mpv.loadfile about IPC on that path.
        self._tape_counter: Optional[float] = None
        self._tape_paused = False
        # Bumped by every hold()/return_to_schedule() call — lets _play_hold's
        # inner wait-loops tell "still this same hold" apart from "operator
        # switched to a DIFFERENT hold" (both leave _hold_files non-None), so
        # e.g. clock -> commercial break cuts over immediately rather than
        # waiting for whatever clip the clock happened to be mid-file on.
        self._hold_gen = 0
        # Signalled whenever _hold_gen moves, so _play_hold's idle wait drops
        # out AT ONCE instead of finishing its poll. A frozen still (teletext,
        # the guide) sat in a 0.3s sleep, so every arrow press paid up to a
        # third of a second before the new frame was even asked for — which on
        # the guide, where you press repeatedly, is most of what made it feel
        # clunky.
        self._hold_changed = threading.Event()
        # Serialises the guide's read-render-write. Every remote press arrives
        # on its OWN thread (remote_actions._call), so two presses could both
        # read the cursor before either had moved it — one step for two presses
        # — and Select could read a position a render was midway through
        # replacing, playing the programme before the highlighted one.
        self._epg_lock = threading.RLock()
        # 'Off air': the operator has switched the local TV output off from the
        # Control Desk. We DON'T tear mpv down for this (that drops the Pi to its
        # console and makes coming back on air slow — DRM mode-set + TV re-sync +
        # file re-open); instead we hold on a black, silent frame with mpv still
        # driving the display, so On Air is instant. See set_offair().
        #
        # Read from disk, not defaulted to False: this used to be memory-only,
        # so every restart silently put the station back ON AIR while the UI
        # toggle still read Off. run() puts the blackout up once mpv is going.
        self._offair = _read_offair_flag()
        # The teletext page currently on screen (if any) — lets the colour
        # buttons (teletext_fastext) and Reveal (teletext_reveal) act on
        # "whatever's showing" without the remote-control caller having to
        # track page/fastext state itself. See show_teletext.
        # "carousel": the rolling carousel page currently touring, or None —
        # see _cycle_teletext_carousel for why "page" can't identify it.
        self._teletext_state: Dict[str, Any] = {"page": None, "subpage": 1, "fastext": {},
                                                "reveal": False, "carousel": None}
        # Which minute's still-clock file is currently on screen, if any —
        # see _render_clock_minute_file's cleanup for why this matters.
        self._clock_active_key: Optional[str] = None
        # Timestamps of watchdog-triggered restarts (_watch_playback_health),
        # for backoff — a persistently broken cause (not a transient glitch)
        # shouldn't restart-storm forever, see that method.
        self._health_restart_times: List[float] = []
        # A junction sequence (break / programme_junction) that a Control Desk
        # hold cut short mid-flight — {"moment", "steps" (the not-yet-fully-
        # played remainder), "boundary"} — resumed once the hold clears
        # (see the top of run()'s outer loop) instead of being silently lost.
        # Without this, a teletext/remote hold during a junction permanently
        # dropped whatever hadn't aired yet (the ad break, the coming-up
        # slides, the ident) with no sign anything was missing — the log line
        # for a truncated run looked identical to a complete one.
        self._pending_junction: Optional[dict] = None
        # What this junction has put to air: how many adverts, and which. A
        # bumper closes an ad run, so it needs one to close; and a spot moved
        # from the gap fill into the break must not then air twice.
        self._junction_spots = 0
        self._junction_spots_aired: set = set()
        # Set by audio_health when it stops a programme the box can't decode.
        self._overload_skip: Optional[str] = None
        # Last position seen in the programme part on air (see _play_part).
        self._prog_pos: Optional[float] = None
        # Live ceiling (seconds) for the advert_break step currently being
        # built inside a junction sequence — set by _run_junction_steps just
        # before building that one step, cleared right after. None = no
        # sequence context (Control Desk "force break", slack-fill adverts),
        # so _pick_break_adverts falls back to the flat config default. See
        # _run_junction_steps for how this is computed.
        self._advert_break_ceiling: Optional[float] = None
        # Pre-resolved advert list for the advert_break step currently being
        # built inside a programme_junction sequence — set by
        # _run_junction_steps from schedule_generator's _resolve_day_adverts
        # output (a slot's "junction_adverts"), cleared right after. None =
        # nothing pre-resolved (legacy schedule, or a "break" moment, which
        # gets its own resolved list via _break_ctx instead) — falls back to
        # the live _advert_break_ceiling-sized draw.
        self._junction_pre_resolved_adverts: Optional[List[str]] = None
        # The title of the programme a programme_junction is currently handing
        # over TO, while that junction is running (None otherwise). The closing
        # card's default voice-over used to name whatever slot the WALL CLOCK
        # sat in, which during a junction is still the OUTGOING programme — on
        # air, "Now on Example Television, it's Mickey Mouse - Mickey's Garden"
        # played as the last thing before Madagascar started (2026-07-27
        # 22:29). It also guaranteed a cache miss against the line
        # _prime_ident_vo_async had already primed for the INCOMING programme,
        # so every one of those cards paid a cold 40-90s TTS synth on the
        # junction's critical path. See _card_with_default_vo.
        self._junction_next_title: Optional[str] = None
        # ...and the same answer, pinned PER BUILDER THREAD, because the clips
        # are not built on the thread that owns the attribute above.
        # _run_junction_steps builds the steps on a background thread which
        # RUNS AHEAD of the play loop and keeps going after it stops, so the
        # attribute is cleared by _play_programme_junction's `finally` while
        # the closing ident is still being built. Measured on air 2026-11-19:
        # the 13:45 junction's play loop ended at 13:45:00.46 (boundary
        # reached), the builder built step 10/10 — the closing ident — at
        # 13:45:01, found `_junction_next_title` already None, fell back to the
        # wall clock (by then inside The Upper Hand's own slot) and announced
        # "Coming up, Foghorn Leghorn…", the programme AFTER the one the
        # junction was introducing, while the same junction's slides were
        # keyed to The Upper Hand. Each builder thread stamps its own copy
        # here, so the title lives exactly as long as the build that needs it.
        self._junction_build_local = threading.local()
        # Wall-clock of the last junction-holder load, per moment — so the
        # "holder is up because a build is running late" warning is logged
        # once per wait rather than per poll. See _ensure_junction_holder.
        self._holder_logged_at: float = 0.0
        # The holding picture chosen for the junction currently running, as
        # (moment, file, description) — STICKY for the whole of that junction.
        # _holder_file draws a RANDOM station ident every time it is called and
        # the play loop calls it once per build-wait, so a junction that had to
        # wait twice put up TWO DIFFERENT idents, each looped for its whole
        # wait. Reported live 2026-07-29: "it played two different ident files
        # several times over" — 09:55:32 held ETV-Version2-1987 (8.1s, looped
        # for 40s) and 09:56:26 held ETV-Version1-1987 (10.1s, looped for 27s).
        # See _sticky_holder_file / _reset_junction_holder.
        self._holder_pick = None
        # The teletext step already toured by the live overlay in the junction
        # currently running. Its per-page clips all carry this same dict, and
        # the tour consumes the step's whole hold in one go, so the parts after
        # the first must not each start another. See _play_teletext_step_live.
        self._seq_step_toured_live: Optional[dict] = None
        # (date, slot-seconds) of the programme whose programme_junction has
        # already been put to air — so the SAME junction can never run twice.
        # run() tail-attributes a junction to the END of the preceding slot;
        # when a Control Desk hold (teletext page, remote button, Off Air) cuts
        # that junction short, the outer loop plays the hold, finishes the
        # junction from _pending_junction, and then RE-TUNES — landing back in
        # the outgoing programme with a few seconds of it left, whose tail then
        # played the whole junction over again for the same boundary. Live
        # 2026-07-29: the junction into 13:00 aired its 10 planned adverts at
        # 12:53:15, was held/resumed five times, completed at 12:57:21 — and a
        # second, complete junction started at 12:57:26 for the same 13:00,
        # replaying adverts 1-3 of the SAME pre-resolved list (and a second
        # closing ident) into 154s of room. That is the reported shape
        # exactly: listed adverts skipped (7 of the 10 dropped by the ceiling
        # on the replay), idents repeated, then generic gap-fill adverts.
        # See _junction_already_aired_for / _mark_junction_aired_for.
        self._junction_aired_for: Optional[Tuple[str, int]] = None
        # Whether the last _play_slack_infill call fell all the way through to
        # the last-resort station ident (so a gap only ever uses one).
        self._slack_used_ident: bool = False
        # Whether the closing ident/card announcing the NEXT programme has just
        # been to air. Once it has, absolutely nothing may go between it and the
        # programme — no fill, no card, no black (operator rule, 2026-08-03:
        # "UNDER NO CIRCUMSTANCES should there be an ident shown for a new
        # programme, followed by a blank or holding card/slide"). Set by every
        # path that puts one out; read by the run loop's trailing _fill_slack_to.
        self._closing_ident_aired: bool = False
        # Advert rotation: a shuffled "bag" of every eligible advert, drawn
        # down to empty (then reshuffled) before anything repeats — plain
        # random.choice-with-replacement let a brand with more files in the
        # library (e.g. several PG Tips cuts) dominate air time just by
        # having more entries in the pool. See _draw_advert.
        self._advert_bag: List[Dict[str, Any]] = []
        # Paths we've already logged a stalled-mount stat warning for (see
        # _safe_exists) — a dead NAS share is persistent for the whole outage,
        # so without this every slot resolution attempt during it would log
        # again (once per poll, potentially for hours).
        self._stalled_path_warned: set[str] = set()
        # Media paths whose poster lookup has already timed out (see
        # _thumbnail_for). Same reasoning as _stalled_path_warned, but this one
        # also SKIPS the retry: a programme gets a poster lookup at every one of
        # its breaks, and re-paying the timeout at each of them means each break
        # is late by the timeout again, on air.
        self._poster_lookup_stalled: set[str] = set()
        # Automatic stalled-share recovery (see _maybe_recover_mount).
        self._nas_recover_lock = threading.Lock()
        self._nas_recover_last: float = 0.0
        self._nas_recover_fails: int = 0

    # How many distinct stat failures on a NAS-backed path before we try the
    # reconnect script, and how long to leave between attempts. The share is
    # either coming back on its own or it isn't; hammering it does not help,
    # and restarting the automount unit mid-outage is not free.
    _NAS_RECOVER_FAIL_THRESHOLD = 3
    _NAS_RECOVER_MIN_INTERVAL = 600.0

    def _maybe_recover_mount(self, path: str) -> None:
        """Kick the NAS automount after repeated stat failures.

        The reconnect script has existed for a while but only behind a button
        in the web UI, so recovery needed an operator to notice. On 2026-08-02
        the share stalled at 04:26 and nothing reconnected it for over three
        hours — the schedule ran on slack fill while the listed programme sat
        unreachable, because nobody was awake to press it.

        systemd's automount does NOT retry on its own once it hits
        mount-start-limit-hit, which is exactly the state a flapping share
        leaves it in. Rate-limited and fired off-thread: this runs from
        _safe_exists, which is on the playout loop, and must never block it."""
        if "/mnt/nas-" not in path:
            return
        with self._nas_recover_lock:
            self._nas_recover_fails += 1
            now = time.time()
            if (self._nas_recover_fails < self._NAS_RECOVER_FAIL_THRESHOLD
                    or now - self._nas_recover_last < self._NAS_RECOVER_MIN_INTERVAL):
                return
            self._nas_recover_last = now
            self._nas_recover_fails = 0

        def _run():
            # Only a share that has really gone. One that is merely slow may have
            # the programme on air playing from it, and nas-heal.timer looks at
            # those every minute, with more patience than there is here.
            import system_paths
            gone = [s for s, state in system_paths.nas_reconnect_wrappers() if state != "active"]
            if not gone:
                logger.warning("NAS share looks stalled, but it is still connected — left to nas-heal")
                return
            logger.warning("NAS share looks stalled — running %s", ", ".join(gone))
            try:
                for script in gone:
                    r = subprocess.run(["sudo", "-n", script],
                                       capture_output=True, text=True, timeout=90)
                    if r.returncode != 0:
                        break
                if r.returncode == 0:
                    logger.info("NAS reconnect finished; the share should be back "
                                "on the next slot resolution")
                    # Anything we gave up on during the outage deserves another
                    # look now the mount is back.
                    self._stalled_path_warned.clear()
                else:
                    logger.warning("NAS reconnect failed (rc=%s): %s",
                                   r.returncode, (r.stderr or "").strip()[:200])
            except Exception as e:  # noqa: BLE001
                logger.warning("NAS reconnect could not be run: %s", e)

        threading.Thread(target=_run, name="nas-recover", daemon=True).start()

    # -- managed-service surface (so the web UI can see/control it) -----------
    def start(self):
        """Start the playout loop in a background thread (idempotent)."""
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, daemon=True)
        self._thread.start()

    def is_running(self) -> bool:
        return self._running

    # What is literally on screen, and WHEN it went up. A property so every one
    # of the dozen places that assign _now stamps the time without having to
    # remember to — the Rundown lines its "on now" highlight up with this.
    @property
    def _now(self) -> dict:
        return self.__dict__.get("_now_value") or {"title": None, "type": None}

    @_now.setter
    def _now(self, value: dict) -> None:
        self.__dict__["_now_value"] = value
        self.__dict__["_now_since"] = time.time()

    def live_position(self) -> dict:
        """What is on screen, since when, and how far into its file — for the
        Rundown to measure how far ahead of or behind its projection the
        station is actually running. The position is one IPC read, cached for
        a few seconds: several open tabs polling must not queue on the player."""
        now = dict(self._now)
        kind = (now.get("type") or "").lower()
        pos = None
        if kind in ("program", "programme", "programs", "film", "films") and self._hold_files is None:
            cache = getattr(self, "_live_pos_cache", None)
            if cache and time.time() - cache[0] < 3.0:
                pos = cache[1]
            else:
                try:
                    v = self.mpv.get("time-pos")
                    pos = float(v) if v is not None else None
                except Exception:  # noqa: BLE001
                    pos = None
                self._live_pos_cache = (time.time(), pos)
        return {"kind": kind, "title": now.get("title"),
                "since": self.__dict__.get("_now_since"),
                "file": self.mpv.last_file, "position": pos,
                "held": self._hold_files is not None, "offair": self.is_offair()}

    def status(self) -> dict:
        return {
            "mode": "direct",
            "running": self._running,
            "now_playing": dict(self._now),
            # The FILE on screen, as opposed to now_playing's label for it.
            # Free — read from what loadfile last recorded, no IPC.
            "file": self.mpv.last_file,
            "programme_context": self._programme_context(),
            "held": self._hold_files is not None,
        }

    def _programme_context(self) -> Optional[dict]:
        """The programme whose SLOT the station is in — what the "On Air Now"
        card names. Distinct from now_playing, which is whatever is literally on
        screen this second: an ident, a break card, a tape.

        `_current_programme` is set by the run loop as each slot starts, and a
        HOLD suspends that loop — so while a tape or a Control Desk clip is up
        it goes on naming whatever was playing when the hold took the screen.
        Reported 2026-08-12 at 01:20: a tape had been in since 01:06, this still
        named the programme that ENDED at 01:09, and "up next" — which reads the
        wall clock — had already moved past the one in between. Three surfaces
        and three different answers, none of which was the film the listings
        said was on.

        So under a hold it comes from the RUNNING ORDER: the slot the wall clock
        is actually in. The card then names the programme the tape is playing
        over, up-next names the one after that, and now_playing still says what
        is really on the screen — which is what the hold banner reads.

        Off air is the exception: nothing is on, and naming a programme would
        be the same lie in the other direction.
        """
        stale = dict(self._current_programme) if self._current_programme else None
        if self._hold_files is None or self.is_offair():
            return stale
        try:
            slots, idx = self._todays_slots_now_idx()
            slot = self._current_programme_slot(slots, idx) if idx >= 0 else None
            if slot:
                return {"title": slot.get("title") or slot.get("type"),
                        "type": slot.get("type")}
        except Exception:  # noqa: BLE001 — a status poll must never raise
            logger.debug("Could not place the hold against the running order",
                         exc_info=True)
        return stale

    def up_next(self, count: int = 4) -> List[dict]:
        """The next `count` programmes in the RUNNING ORDER — what will actually
        air next, rather than what the calendar day's array happens to list.

        This used to return nothing, which sent the sidebar off to
        /api/next-programs instead; that reads the calendar day, so overnight it
        answered with the WRONG NIGHT's programmes — today's after-midnight tail,
        which does not air until tomorrow morning. Going through
        _todays_slots_now_idx puts it on the same running order as the
        television, the announcer and the Now & Next band.

        Cheap enough for the 5s status poll: two in-memory day lookups and a
        sort of a couple of dozen slots. Best-effort — the sidebar losing its
        line-up is never worth an error."""
        try:
            slots, idx = self._todays_slots_now_idx()
            return [dict(s) for s in self._upcoming_programme_slots(slots, idx, count)]
        except Exception:  # noqa: BLE001
            logger.debug("up_next failed", exc_info=True)
            return []

    def _log_air(self, kind: str, path: str, duration: Optional[float] = None,
                 context: Optional[str] = None) -> None:
        """Record an on-air event for the Analytics tab's playout log. The old
        HLS engine wrote these; direct playout didn't, so the Analytics feed
        went stale when that engine was removed. Best-effort — logging must
        never interfere with playout."""
        try:
            import playout_log
            from title_utils import clean_title
            if duration is None:
                duration = duration_cache.get_duration(path) or 0.0
            name = clean_title(Path(path).stem) or Path(path).name
            lib = str(path) if os.path.isabs(str(path)) and "/cache/" not in str(path) else None
            playout_log.log_event(kind, name, float(duration or 0.0), path=lib,
                                  context=context or ("programme" if kind == "program" else None),
                                  channel=getattr(self, "_channel_number", None))
        except Exception:  # noqa: BLE001
            pass

    # As-run kinds for junction step types; anything not listed is presentation.
    _STEP_AIR_KINDS = {"promo_reel": "promo", "advert_break": "advert", "bumper": "bumper", "ident": "ident",
                       "promo": "promo", "trailer": "promo", "programme": "program",
                       "hold": "control desk", "tape": "tape", "testcard": "presentation"}
    _STEP_AIR_LABELS = {"promo_reel": "Later this evening", "coming_up": "Coming up", "on_tomorrow": "On tomorrow",
                        "break_resume_card": "End of break card",
                        "break_end_card": "End of break card", "clock": "Clock",
                        "teletext": "Teletext", "standby": "Standby", "card": "Card"}

    def _air_source(self, f: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """(library path, spoken line, name) behind a file about to air. A
        silenced copy maps back to its original, a voiced mix to the clip it is
        spoken over; a rendered card has no library file. `name` is the best
        file name to title it by when there is no library path."""
        path, text = str(f), None
        name = Path(path).name
        if name.startswith("vo_"):
            try:
                d = json.loads(Path(path).with_suffix(".vo.json").read_text())
                text = (d.get("text") or "").strip() or None
                over = d.get("over_path") or d.get("over")
                path = str(over) if over else path
            except Exception:  # noqa: BLE001
                pass
        if Path(path).name.startswith("silent_"):
            for key, out in list((getattr(self, "_silent_audio_fixed", None) or {}).items()):
                if str(out) == path:
                    path = str(key).split("|", 1)[0]
                    break
        # Rendered output lives in the station's own cache, not the library.
        # Older voice-over sidecars name only the file they are spoken over.
        if not os.path.isabs(path) or "/cache/" in path or "/retro-tv-station/" in path:
            stem = Path(path).stem
            rendered = (re.fullmatch(r"[0-9a-f]{12,40}", stem) is not None
                        or stem.startswith(("xf_", "vo_", "silent_", "blackout_")))
            return None, text, (None if rendered else Path(path).name)
        return path, text, Path(path).name

    def _step_air_title(self, step: dict, lib_path: Optional[str], name: Optional[str]) -> str:
        from title_utils import clean_title
        typ = step.get("type") or ""
        if lib_path or name:
            n = Path(lib_path or name)
            return clean_title(n.stem) or n.name
        if step.get("title"):
            return str(step["title"])
        if step.get("asset_id"):
            try:
                import producer
                for t in json.loads(producer._registry_path().read_text()) or []:
                    if isinstance(t, dict) and t.get("id") == step["asset_id"]:
                        return str(t.get("name") or "Card")
            except Exception:  # noqa: BLE001
                pass
        # Not suffixed with the incoming programme: Coming up and On tomorrow
        # cards list LATER programmes, so "On tomorrow: <next show>" misread.
        return self._STEP_AIR_LABELS.get(typ) or typ.replace("_", " ").capitalize() or "Clip"

    def _log_step_air(self, f: str, step: dict, started: float, context: str,
                      finished: bool = True) -> None:
        """One as-run entry for a junction/break/closedown clip that has just
        finished airing, with how long it was really on screen. Everything
        that goes out belongs in the as-run log — before this only programmes
        and some adverts were written, so a break or a gap fill could not be
        reconstructed from it. Best-effort: logging never costs the picture."""
        try:
            import playout_log
            typ = step.get("type") or ""
            if typ == "fade" or not f:
                return
            lib_path, text, name = self._air_source(f)
            playout_log.log_event(
                self._STEP_AIR_KINDS.get(typ, "presentation"),
                self._step_air_title(step, lib_path, name),
                float(duration_cache.get_duration(str(f)) or 0.0),
                text=text, path=lib_path,
                aired_seconds=(time.time() - started) if finished else None,
                context=context, ts=started, channel=getattr(self, "_channel_number", None))
        except Exception:  # noqa: BLE001
            logger.debug("As-run entry for %s failed", f, exc_info=True)

    def _log_vo(self, slot_kind: str, text: Optional[str]) -> None:
        """Record a continuity VO line's full spoken text for the Analytics
        tab, alongside the played-item log — logged at the point each line
        is decided (whether a background-primed or template/LLM line), so
        the user can see exactly what was/will be said without listening to
        the audio."""
        if not text:
            return
        try:
            import playout_log
            playout_log.log_event("vo", slot_kind, 0.0, text=text)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _planned_line(kind: str, *parts: Any) -> Optional[Any]:
        """The line the OVERNIGHT pass already decided and synthesised for this
        slot, if there is one — see tts_prime_queue.

        Used in front of the LLM/template generation in each primer rather than
        instead of it: a plan is a guaranteed cache hit (the audio was built
        hours ago, off air), and generating a fresh random phrasing when one is
        already waiting is the single biggest source of cold synthesis on this
        box. Falls through to the normal path whenever the plan is missing,
        stale, or for another day."""
        try:
            import tts_prime_queue
            line = tts_prime_queue.planned(kind, *parts)
            if line:
                DirectPlayout._log_prime_use(f"plan:{kind}", True, parts and parts[0])
                return line
            DirectPlayout._log_prime_use(f"plan:{kind}", False, parts and parts[0])
        except Exception:  # noqa: BLE001 — a missing plan is not an error
            pass
        return None

    @staticmethod
    def _log_prime_use(kind: str, hit: bool, want: Any = None) -> None:
        """Record whether a junction found what a primer had stored for it.

        The TTS cache log (tts_metrics) can only see work that reached the
        synthesiser, and a prime that LANDS is exactly the case that doesn't —
        the finished clip or stored line is reused and nothing is resolved at
        all. So a primer storing under a key the junction never asks for is
        indistinguishable, in that log, from one that was never wanted. This is
        the other half: one record per lookup, hit or miss, with the key that
        was asked for."""
        try:
            import tts_metrics
            tts_metrics.prime_use(kind, hit=hit, want=str(want) if want is not None else "")
        except Exception:  # noqa: BLE001
            pass

    # -- Control Desk: manual live overrides ----------------------------------
    def hold(self, files: List[str], label: Optional[str] = None,
             freeze: bool = False, start_seconds: float = 0.0,
             segments: Optional[List[dict]] = None,
             segment_index: int = 0, segment_enter: Optional[float] = None,
             then: str = "loop", catchup: Optional[dict] = None,
             keep_picture: bool = False) -> dict:
        """Cut to `files`, looping them until another Control Desk action or
        return_to_schedule() is called — the direct-mode equivalent of the
        old engine's Channel.hold, minus the segment/live-channel machinery
        (this just replaces what run()'s main loop plays next).

        `freeze` (a single-file ident hold): play the clip through once, then
        hold on its last frame instead of re-looping the animation (#17).
        `start_seconds` seeks that far into the first file before playing (the
        Control Desk position bar — "play from here"); consumed once, so if the
        hold loops it restarts from the top.

        `segments` makes this a TAPE: [{media, offset, seconds}, ...], each file
        entered at its in-point and left after its length rather than played
        whole. Everything else about the hold is unchanged — which is the point
        of putting it here instead of building a second playback path.
        `segment_enter` comes in PART WAY through `segment_index`'s file, which
        is how a tape resumes from where it was stopped.

        `then` says what happens when the files have played once through:
        "loop" (the default, and what every Control Desk hold has always done),
        "guide" — put the programme guide up, which is what catch-up wants, and
        "schedule" — hand the screen back to what is on air.

        `keep_picture` stops whatever was choosing the next clip but leaves the
        picture running: `files` are not played. A channel change uses it, and
        then the new channel's first file takes over from the old picture."""
        files = [f for f in files if f and (keep_picture or self._safe_exists(f))]
        if not files:
            return {"error": "Nothing to hold on"}
        # Any hold that ISN'T our own blackout means real output is on screen,
        # so we're on air again (keeps the On Air/Off Air switch honest if an
        # operator fires a Control Desk action while off air).
        if label != "Off air":
            self._set_offair(False)
        # Anything that is not the guide's own backdrop takes the screen from
        # it — catch-up playback, teletext, a Control Desk clip — so its
        # overlay must come off with it, or the grid would sit over the top.
        if not str(label or "").startswith(self._EPG_HOLD):
            self._epg_overlay_clear()
        # Anything that is not itself a tape takes the tape look off with it.
        # The shader is a property of the PLAYER, not of the clip, so without
        # this the next thing on screen — a Control Desk clip, teletext, the
        # schedule — would still be wearing it.
        if segments is None:
            # Where the tape had got to, BEFORE the screen changes and mpv's
            # clock starts describing something else. A tape taken out part way
            # through goes back on the shelf standing where it stopped, whether
            # it was stopped with STOP or by the guide taking the screen.
            self._tape_remember_position()
            self._tape_look_clear()
            self._tape_playing = None
            self._tape_counter = None
        # Winding is a property of the tape on screen, so anything replacing it
        # stops the wind — otherwise the next thing to play would inherit 16x
        # and a muted soundtrack. Same for a tape being wound ON THE SHELF, and
        # for the counter, which describes a tape that is no longer up.
        self._tape_shuttle_stop()
        self._shelf_wind_stop(repaint=False)
        self._tape_osd_clear()
        # PAUSE is a property of the player, not of the clip, and it survives a
        # loadfile — so without this a tape paused and then left by any route
        # except STOP would freeze whatever came next, for ever. Nothing
        # recovers that on its own: the stall watchdog deliberately exempts a
        # paused player (see the run loop), and the deck's own Pause key refuses
        # once the tape is off. Same reasoning as _clear_hold_playback_state,
        # which does this for junctions.
        self._tape_unpause()
        self._hold_label = label
        self._hold_freeze = bool(freeze) and len(files) == 1
        self._hold_start_seconds = max(0.0, float(start_seconds or 0.0))
        self._hold_segments = list(segments) if segments else None
        self._hold_segment_index = max(0, int(segment_index or 0))
        self._hold_segment_enter = segment_enter
        self._hold_then = then if then in ("loop", "guide", "schedule") else "loop"
        self._hold_catchup = catchup        # see CatchupMixin._play_catchup
        self._hold_keep = bool(keep_picture)
        self._hold_files = files
        self._hold_gen += 1
        self._hold_changed.set()
        logger.info("Control Desk: holding on %s (%d file(s))%s", label or "?", len(files),
                    f" from +{self._hold_start_seconds:.0f}s" if self._hold_start_seconds > 1 else "")
        return {"status": "held", "titles": [Path(f).name for f in files]}

    def return_to_schedule(self) -> dict:
        """Drop whatever Control Desk override is on screen and reveal
        wherever the day's actual schedule has gotten to in the meantime.

        Also clears any aston/Now & Next band still on screen. It isn't a hold,
        so this used to refuse with "Not currently held" and leave the band
        exactly where it was — which reads as the button being broken, since
        from the sofa an overlay stuck over the picture is precisely the thing
        you press Return to Schedule to get rid of."""
        cleared_band = self._aston is not None and not (self._aston or {}).get("hidden")
        if cleared_band:
            self._clear_aston()
        if self._hold_files is None:
            if cleared_band:
                logger.info("Control Desk: cleared the on-screen band (nothing was held)")
                return {"status": "returned", "cleared": "band", "now_playing": dict(self._now)}
            # SAY SO. This refusal used to be silent, and that silence is
            # exactly what made a failed channel landing impossible to
            # diagnose: the landing thread calls this 1.2s after the interlude
            # goes up, and when it declined there was nothing in the log at all
            # — no clue whether the hold had already gone, or whether this was
            # never reached. A channel change that never lands leaves the
            # station on the static with no explanation (seen 2026-08-13 01:32
            # and 2026-08-15 22:15, both stepping DOWN).
            logger.info("Return to schedule: nothing to return from — no hold and no band "
                        "on screen (currently: %s / %s)",
                        self._now.get("type"), self._now.get("title"))
            return {"error": "Nothing to return from — no hold or band on screen"}
        self._set_offair(False)   # returning to the schedule is, by definition, on air
        self._epg_overlay_clear()
        self._tape_remember_position()   # standing where it stopped — see hold()
        self._tape_shuttle_stop()
        self._shelf_wind_stop(repaint=False)
        self._tape_osd_clear()
        self._tape_unpause()      # a paused tape must not freeze the schedule
        self._tape_look_clear()   # off tape: the picture is broadcast again
        self._tape_playing = None
        self._tape_counter = None
        self._hold_gen += 1
        self._hold_changed.set()
        self._hold_files = None
        self._hold_segments = None
        self._hold_label = None
        # Drop any junction a hold interrupted, rather than resuming it.
        #
        # The resume exists so a brief teletext look mid-junction doesn't lose
        # the rest of the ident and promo. But it also meant that pressing
        # Return to Schedule handed the screen straight back to a junction that
        # was already stuck waiting on a slow step — which put the looping ident
        # back up within half a second, and read as the button doing nothing.
        # Seen live 2026-08-05 09:01:15, and it is why an operator ends up
        # restarting the station to get out of it.
        #
        # So the operator's explicit "return to schedule" now wins outright.
        # The cost is a junction losing its tail after an interruption; the
        # programme still starts on time, and a missing promo is a far smaller
        # thing than an ident you cannot get off the screen.
        if self._pending_junction is not None:
            logger.info("Control Desk: dropping the interrupted junction — "
                        "returning to schedule means the schedule")
            self._pending_junction = None
        logger.info("Control Desk: returned to schedule")
        return {"status": "returned", "now_playing": dict(self._now)}

    # -- Channels: several stations from one Pi -------------------------------
    # How long the static "snow" sits between stations. Long enough to read as
    # a tuner hunting, short enough that it never reads as a fault — an old set
    # took about this long to lock.
    _CHANNEL_INTERLUDE_SECONDS = 1.2
    # How long the "3 · Channel A" banner stays up once we land.
    _CHANNEL_BANNER_SECONDS = 4.0
    # Hold labels for a channel change carry this prefix so the landing thread
    # can tell ITS OWN interlude from an operator action that arrived during it.
    _CHANNEL_HOLD_PREFIX = "Ch "

    # The channel number sits in its own overlay — not the aston (2), not the
    # DOG (0) — so it can be up over the static while everything else is
    # cleared, and torn down on its own.
    _CHANNEL_OSD_OVERLAY_ID = 3
    _CHANNEL_OSD_GREEN = (86, 255, 96)

    def _overlay_bytes(self, path, data: bytes) -> str:
        """Stage raw BGRA for an mpv overlay-add and return the path to pass it.

        NEVER rewrite the file an overlay is already pointing at. mpv mmaps that
        file and keeps the mapping for as long as the overlay is up, so opening
        it O_TRUNC — which is exactly what Path.write_bytes does — pulls the
        pages out from under a live mapping, and the next frame mpv composites
        dies on SIGBUS. The player goes instantly, with nothing in its own log.
        From this side it looks like "mpv send failed: [Errno 32] Broken pipe"
        and a black screen until the watchdog relaunches it 30 seconds later.

        It killed transmission twice on 2026-08-13 (11:38:44 and 19:29:16),
        both times within a second of a burst of volume presses: the volume bar
        is drawn on the REQUEST thread and is full-screen, 8 MB a time, so two
        presses close together had one truncating the buffer the other had just
        handed to mpv. The animated DOG does the same thing to itself about
        eleven times a second, which is the same crash waiting on a slower dice
        roll — hence one helper here and no direct writes left anywhere.

        Writing a new file and renaming it over the old name is what makes it
        safe: the rename swaps the directory entry only, so mpv's existing
        mapping keeps its own (now unlinked) inode, intact and untouched, until
        the overlay-add that follows replaces it."""
        path = str(path)
        tmp = f"{path}.{threading.get_ident():x}.new"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        return path

    def _channel_osd_bgra(self, number: int, sw: int, sh: int) -> Optional[bytes]:
        return self._corner_osd_bgra(f"CH {number:02d}", sw, sh)

    def _corner_osd_bgra(self, text: str, sw: int, sh: int) -> Optional[bytes]:
        """"CH 03" as an old set drew it: chunky green characters in the top
        right, straight onto the picture, no band behind them.

        Deliberately NOT the aston. A lower-third with a name on it is a
        broadcast graphic — this is the television telling you what you just
        tuned to, which is a different thing and belongs in the corner."""
        try:
            from PIL import Image, ImageDraw, ImageFont
            img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            size = max(24, int(sh * 0.085))
            font = (ImageFont.truetype(self._ASTON_FONT, size)
                    if Path(self._ASTON_FONT).exists() else ImageFont.load_default())
            w = draw.textlength(text, font=font)
            x, y = sw - w - int(sw * 0.045), int(sh * 0.055)
            # A soft dark edge so it stays legible over snow, which is the one
            # thing a plain green glyph disappears into.
            for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2), (-2, -2), (2, 2)):
                draw.text((x + dx, y + dy), text, font=font, fill=(0, 0, 0, 190))
            draw.text((x, y), text, font=font, fill=self._CHANNEL_OSD_GREEN + (255,))
            r, g, b, a = img.split()
            return Image.merge("RGBA", (b, g, r, a)).tobytes()
        except Exception:  # noqa: BLE001
            logger.exception("Channel OSD render failed")
            return None

    def _show_channel_osd(self, number: int) -> bool:
        try:
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            data = self._channel_osd_bgra(number, sw, sh)
            if not data:
                return False
            raw = self._overlay_bytes("/tmp/tvstation-chosd.bgra", data)
            self.mpv.command("overlay-remove", self._CHANNEL_OSD_OVERLAY_ID)
            self.mpv.command("overlay-add", self._CHANNEL_OSD_OVERLAY_ID, 0, 0,
                             raw, 0, "bgra", sw, sh, sw * 4)
            return True
        except Exception:  # noqa: BLE001
            logger.exception("Channel OSD failed")
            return False

    def _hide_channel_osd(self) -> None:
        try:
            self.mpv.command("overlay-remove", self._CHANNEL_OSD_OVERLAY_ID)
        except Exception:  # noqa: BLE001
            pass

    def rejoin(self) -> dict:
        """Tune to the channel that is on already, to pick up a schedule that has just
        been made without waiting for the end of what is playing. A moment of snow, then
        the clock, the same as a change of channel (see switch_channel)."""
        static = _ensure_static_clip()
        if not static:
            return {"status": "unchanged"}
        self.hold([static], label=f"{self._CHANNEL_HOLD_PREFIX}{self._channel_number}")
        gen = getattr(self, "_hold_gen", 0)

        def _land():
            time.sleep(self._CHANNEL_INTERLUDE_SECONDS)
            if getattr(self, "_hold_gen", 0) == gen:        # nothing else has been put up since
                self._joining = True
                self.return_to_schedule()
        threading.Thread(target=_land, name="rejoin", daemon=True).start()
        return {"status": "rejoined"}

    def switch_channel(self, number: int, handing_over: bool = False) -> dict:
        """Tune to another of the station's channels, or on a number that is shared,
        to whoever has it now. `handing_over` puts on the next one of those, with
        nothing shown of a channel being changed (playout/handover.py).

        The one mpv is REUSED, never restarted — set_offair goes to some
        trouble to avoid a restart because of the HDMI re-sync cost, and a
        channel change has to feel at least as instant as that.

        What is seen meanwhile is a setting: snow, the old channel carrying on,
        or a tuning bar. See channel_change.py. All three are the same HOLD.

        The interlude is a Control Desk HOLD on the static clip, which is doing
        real work rather than being decorative: every playback loop in this file
        already bails on `_hold_files is not None`, so holding is what
        interrupts a programme mid-flow. Without it a switch would not take
        effect until whatever is playing happened to end, which for a film is
        an hour of nothing appearing to happen. Clearing the hold then sends
        run() round the outer loop, where it re-tunes against the NEW channel's
        schedule by wall clock — the same path a cold start takes, which is why
        landing mid-programme comes free.
        """
        try:
            import channel_share
            import channels
        except Exception:  # noqa: BLE001
            return {"error": "Channels are not available"}
        chan = channels.get(number)
        if not chan:
            return {"error": f"No channel {number}"}
        dial = channel_share.host(chan["number"])
        if not handing_over:
            on = channel_share.on_now(dial)
            if self._same_number(dial):
                on = self._channel_number       # they may be changing over this moment
            if on != number and number != dial:
                times = "; ".join(channel_share.say(t) for t in chan["shares"]["times"])
                return {"error": f"{chan['name']} is on channel {dial} {times}. "
                                 f"{(channels.get(on) or {}).get('name')} has it now."}
            chan = channels.get(on) or chan
        if chan["number"] == self._channel_number:
            return {"status": "unchanged", "channel": chan}
        # Captured BEFORE _apply_channel moves it, or the log below reads the
        # already-updated value and every switch prints "Channel change: 2 -> 2".
        from_number, pressed = self._channel_number, time.time()
        self._switch_seq = seq = getattr(self, "_switch_seq", 0) + 1
        self._tuning = True
        import channel_change
        style = "keep" if handing_over else channel_change.load()["mode"]
        static = _ensure_static_clip()
        label = f"{self._CHANNEL_HOLD_PREFIX}{chan['number']}"
        if style != "snow":
            # The old picture runs on; the hold only stops its loops.
            self.hold([static or "nothing"], label=label, keep_picture=True)
            if style == "keep":
                if not handing_over:
                    self._show_channel_osd(dial)
            else:
                self._tune_across(channel_share.host(from_number), dial)
        elif static:
            self.hold([static], label=label)
        hold_gen = getattr(self, "_hold_gen", 0)
        self._apply_channel(chan)
        if style == "snow":
            self.mpv.look_apply()       # the snow is seen on the new channel's set
            # Straight onto the snow, the way a set showed it while it hunted —
            # the number is up BEFORE the picture, not announced after it.
            self._show_channel_osd(dial)

        gen = self._channel_gen

        def _land():
            tuner = self._tuner if style == "tune" else None
            try:
                if style == "snow":
                    time.sleep(self._CHANNEL_INTERLUDE_SECONDS)
                self._wait_old_channel_out(chan, gen, hold_gen)
                if tuner is not None:
                    tuner.opaque.wait(3.0)      # nothing may change behind it before that
                if self._switch_seq != seq:
                    return                      # pressed again: that one lands now
                if tuner is not None:
                    self._clear_dog()           # the old channel's logo goes while the snow hides it
                # Only drop OUR interlude. An operator who hit teletext or Off
                # Air during the snow means it, and their hold outranks ours.
                #
                # LOGGED, because this is the step that intermittently does not
                # happen: twice now a channel change has left the static on
                # screen for good (2026-08-13 01:32, 2026-08-15 22:15 — both
                # CH-, against 50 switches that landed). Nothing said whether
                # the hold had gone early, whether the label had changed under
                # us, or whether this thread ran at all. One line per landing
                # settles that the next time it happens; a switch is a handful
                # of presses an evening, so the volume is nothing.
                held, label = self._hold_files is not None, str(self._hold_label or "")
                ours = label.startswith(self._CHANNEL_HOLD_PREFIX)
                logger.info("Channel landing (ch %s): held=%s label=%r ours=%s",
                            chan["number"], held, label, ours)
                loads = self.mpv.loads
                if held and ours:
                    self._joining = True
                    r = self.return_to_schedule()
                    if r.get("error"):
                        logger.warning("Channel landing (ch %s): the interlude would not clear — "
                                       "%s. The static stays on screen until something else "
                                       "moves it.", chan["number"], r["error"])
                elif not held:
                    # Something cleared the interlude before this thread woke.
                    # Harmless if the run loop then tuned in — and the "Tuning
                    # in" line right after says whether it did.
                    logger.info("Channel landing (ch %s): the interlude had already gone; "
                                "leaving the run loop to it", chan["number"])
                if held and ours and self._new_picture_up(loads, seq):
                    logger.info("Channel %s was on screen %.1fs after the button (%s)",
                                chan["number"], time.time() - pressed, style)
                if self._switch_seq != seq:
                    return
                self._tuning = False            # the picture is up: everything else may have the Pi
                self._after_landing()
                if tuner is not None:
                    self._picture_moving(seq)
                    tuner.land()
                    time.sleep(tuner.IN)
                # The number stays over the first seconds of the new channel,
                # then clears itself — no band, no programme name.
                if self._switch_seq == seq and not handing_over:
                    self._show_channel_osd(dial)
                    time.sleep(self._CHANNEL_BANNER_SECONDS)
                if self._switch_seq == seq:
                    self._hide_channel_osd()
                self._watch_channel_landed(chan, gen)
            except Exception:  # noqa: BLE001 — an overlay is never worth the picture
                logger.exception("Channel landing failed")
                self._hide_channel_osd()
            finally:
                if self._switch_seq == seq:
                    self._tuning = False
                    if tuner is not None:
                        tuner.land()    # whatever happened, the snow comes off
        threading.Thread(target=_land, daemon=True, name="channel-switch").start()
        logger.info("Channel change: %s -> %s '%s'", from_number,
                    chan["number"], chan["name"])
        return {"status": "switching", "channel": chan}

    def _tune_across(self, from_number: int, to_number: int) -> None:
        """Set the needle moving: see channel_change.Tuner."""
        try:
            import channel_change
            import channel_share
            if self._tuner is None or not self._tuner.running:
                self._tuner = channel_change.Tuner(
                    self.mpv.command, sorted(c["number"] for c in channel_share.dials()), from_number,
                    int(self.mpv.get("osd-width") or 1920), int(self.mpv.get("osd-height") or 1080),
                    scale=channel_change.load()["scale"])
            self._tuner.to(to_number)
        except Exception:  # noqa: BLE001 — a decoration, never the picture
            logger.exception("The tuning bar could not start")
            self._tuner = None

    # Longer than a slow share takes to open a file, short of the watchdogs.
    _NEW_PICTURE_MAX_SECONDS = 20.0

    def _new_picture_up(self, loads: int, seq: int) -> bool:
        """Wait until the player shows a file it was given after `loads` files."""
        until = time.time() + self._NEW_PICTURE_MAX_SECONDS
        while time.time() < until and self._switch_seq == seq and not self._stop.wait(0.05):
            if (self.mpv.loads > loads and not self.mpv.get("seeking")
                    and self.mpv.get("time-pos") is not None
                    and os.path.abspath(str(self.mpv.get("path") or "")) == self.mpv.last_file):
                return True
        return False

    _MOVING_MAX_SECONDS = 2.5

    def _picture_moving(self, seq: int) -> None:
        """Wait for the new channel to be running, not just showing its first
        picture. A file opened part-way stands still for about 1.3 seconds
        while the player reads ahead, and the snow can cover that."""
        until, first = time.time() + self._MOVING_MAX_SECONDS, self.mpv.get("time-pos")
        while time.time() < until and self._switch_seq == seq and not self._stop.wait(0.05):
            at = self.mpv.get("time-pos")
            if first is None or at is None or at < first:
                first = at
            elif at - first > 0.25:
                return

    # Must stay under _CHANNEL_LANDED_GRACE_SECONDS, which restarts playout.
    _CHANNEL_OUT_MAX_SECONDS = 15.0

    def _wait_old_channel_out(self, chan: dict, gen: int, hold_gen: int) -> None:
        """Keep the interlude up until the run loop has come out to it.

        The interlude is what stops the old channel's loops, and they only look
        at it between clips. When one was busy choosing its next clip for longer
        than the interlude lasted, it looked, saw no hold, and carried on: live
        2026-12-24 17:56, two minutes of one channel's information films, weather and
        clock went out on another before the film came up.

        Counted in HOLDS, not channel changes: the hold goes up a moment before
        the channel moves, and a loop quick enough to reach it in between noted
        the old channel. This then waited its whole limit for something that
        had happened: 17 seconds of snow, 6 of 45 times, 24-30 December."""
        began = time.time()
        while (time.time() - began < self._CHANNEL_OUT_MAX_SECONDS
               and self._channel_gen == gen and self._hold_files is not None
               and getattr(self, "_hold_reached", -1) < hold_gen):
            if self._stop.wait(0.05):
                return
        waited = time.time() - began
        if waited > 1:
            logger.info("Channel landing (ch %s): waited %.1fs for the last channel's playout to stop",
                        chan.get("number"), waited)

    # How long a channel change gets to actually put a picture up before the
    # interlude is treated as wedged. The landing itself is 1.2s and a re-tune
    # is normally under a second after it (measured 0.2s once the
    # uninterruptible sleep was removed), so this is enormously generous — it
    # has to be, because a cold NAS can make opening the new channel's file
    # genuinely slow and cutting that off would be worse than the fault.
    _CHANNEL_LANDED_GRACE_SECONDS = 25.0

    def _watch_channel_landed(self, chan: dict, gen: int) -> None:
        """Did the switch actually reach a picture? Recover it if not.

        Twice a channel change has left the static up for good — 2026-08-13
        01:32 and 2026-08-15 22:15, both stepping DOWN, against 50 switches
        that landed cleanly. The station sat on snow until it was restarted.
        Nothing in the log said why, and the ordinary stall watchdog cannot see
        it: that one fires when NOTHING is on screen, and here the interlude is
        on screen and looping perfectly.

        Two things happen here, and the first matters more than the second.
        _health_restart dumps every thread's stack BEFORE it recovers, so the
        next occurrence finally leaves the evidence that would identify the
        race — which is the only way this gets properly fixed. And the picture
        comes back on its own instead of the operator finding snow.

        Tightly conditioned, because a false positive restarts a working
        station: it fires only if no FURTHER switch has happened (the
        generation is unchanged), the interlude is still the thing held, and
        that hold is still ours."""
        deadline = time.time() + self._CHANNEL_LANDED_GRACE_SECONDS
        while time.time() < deadline:
            if self._stop.wait(0.5):
                return
            if self._channel_gen != gen:
                return              # another switch — that one owns the outcome now
            if self._hold_files is None:
                return              # landed, or something else took the screen
        if self._channel_gen != gen or self._hold_files is None:
            return
        if not str(self._hold_label or "").startswith(self._CHANNEL_HOLD_PREFIX):
            return                  # teletext/Off Air/a tape — the operator meant that
        logger.error("Channel change to %s never landed: the interlude is still on screen "
                     "%.0fs later and nothing has tuned in. Recovering, and dumping thread "
                     "stacks first so this can finally be diagnosed.",
                     chan.get("number"), self._CHANNEL_LANDED_GRACE_SECONDS)
        self._health_restart(f"channel change to {chan.get('number')} never landed")

    def channel_step(self, delta: int) -> dict:
        """Channel up (+1) / down (-1), wrapping and skipping gaps."""
        try:
            import channels
            return self.switch_channel(channels.step(delta, self._channel_number))
        except Exception:  # noqa: BLE001
            logger.exception("Channel step failed")
            return {"error": "Could not change channel"}

    def _apply_channel(self, chan: dict) -> None:
        """Re-point this player at `chan`: its schedule, and a clean slate for
        everything that was true only of the channel we just left.

        The resets matter more than they look. Every one of these is either a
        NAME the UI would otherwise keep showing, or a rotation/priming cache
        belonging to the old channel — a "coming up next" voice-over for a
        programme on a station the viewer has just left is worse than none."""
        try:
            import channels
            channels.set_current(chan["number"])
        except Exception:  # noqa: BLE001 — the switch still happens in memory
            logger.exception("Could not record the current channel")
        self._channel_number = chan["number"]
        self._channel_gen += 1
        try:
            path = Path(channels.config_path("schedule.json", chan["number"]))
            if self._scheduler is not None:
                # Re-point the EXISTING manager rather than replacing it. app.py
                # constructs one ScheduleManager and hands that same object to
                # DirectPlayout, so the web layer and playout are holding the
                # one instance. Swapping ours severed that: playout moved to the
                # new channel while every /api/schedule read stayed on
                # config/schedule.json, and the UI went on showing — and
                # editing — channel 1 after a switch.
                self._scheduler.schedule_path = path
                self._scheduler.schedule = self._scheduler._load_schedule()
            else:
                from scheduler import ScheduleManager
                self._scheduler = ScheduleManager(path)
        except Exception:  # noqa: BLE001
            logger.exception("Could not load channel %s's schedule — keeping the current one",
                             chan["number"])
        # What was on air belonged to the old channel.
        self._current_programme = None
        self._now = {"title": None, "type": None}
        self._pending_junction = None
        self._junction_aired_for = None
        self._closing_ident_aired = False
        self._overrun_cover_until = 0
        self._overrun_spent_key = None
        self._clear_aston()
        self._reset_junction_holder()
        # Primed continuity and furniture, all of it for the old channel's
        # next programme.
        self._vo = {"title": None, "path": None}
        self._transition = {"title": None, "path": None}
        self._now_next = {"key": None, "files": None}
        self._tomorrow = {"key": None, "files": None}
        self._ident_vo = {"key": None, "text": None}
        self._junction_card = {"key": None, "files": None}
        self._closedown = {"key": None, "text": None, "audio": None}
        self._pending_next_title = None
        # These three were missed: the forecast's lines and the evening line-up
        # carry the station's name too, and a clock line is a channel's own.
        self._weather_vo = {}
        self._evening_promo = {"key": None, "files": []}
        self._clock_vo_cache = None
        # Rotation state: the advert bag and slack pool are drawn from THIS
        # channel's sources, so both have to be rebuilt rather than reused.
        self._advert_bag = []
        self._slack_pool = []
        self._slack_pool_at = 0.0
        self._slack_recent = []
        # The pool is built once the new channel is on screen: see _after_landing.

    _tuning = False             # a channel button was pressed and its picture is not up yet
    _TUNING_MAX_SECONDS = 25.0

    def _once_tuned(self, work, name: str) -> None:
        """Do `work` now, or, while a channel is being changed, when its picture is up.

        A dozen jobs for the next junction used to start before the new channel's
        file was opened, and took the Pi from it: 9 of the 18 seconds TVS took at
        22:43 on 1 January 2027. Dropped if the channel is changed again."""
        if not self._tuning:
            work()
            return
        gen, until = self._channel_gen, time.time() + self._TUNING_MAX_SECONDS

        def later():
            while self._tuning and time.time() < until:
                if self._stop.wait(0.2):
                    return
            if self._channel_gen == gen and not self._stop.is_set():
                try:
                    work()
                except Exception:  # noqa: BLE001 — every one of them can be made later
                    logger.exception("Could not start %s after the channel change", name)
        threading.Thread(target=later, daemon=True, name=name).start()

    def _after_landing(self) -> None:
        """Start the new channel's gap-filling pool, for the same reason run()
        does at startup: the first gap shouldn't find it empty. Not at the
        press, where it took the Pi's time from getting the picture up."""
        try:
            self._slack_candidates()
        except Exception:  # noqa: BLE001
            logger.debug("Could not start the slack-fill pool build after a channel switch", exc_info=True)
        self._make_holder()

    def channel_info(self) -> dict:
        """What's on air, channel-wise — for /api/channels and the UI chrome."""
        try:
            import channels
            return {"current": self._channel_number, "tuning": self._tuning,
                    "channels": channels.list_channels()}
        except Exception:  # noqa: BLE001
            return {"current": self._channel_number, "channels": []}

    # Volume step per press. Coarse enough that a few taps make a real
    # difference from the sofa, fine enough to settle on a level.
    _VOLUME_STEP = 5

    def volume_state(self) -> dict:
        """Current output level, for the remote's readout."""
        try:
            return {"volume": int(round(float(self.mpv.get("volume") or 0))),
                    "mute": bool(self.mpv.get("mute"))}
        except Exception:  # noqa: BLE001
            return {"volume": None, "mute": False}

    def adjust_volume(self, delta: int) -> dict:
        """Nudge the output level, clamped to 0-100.

        Deliberately mpv's own software volume rather than the ALSA mixer: the
        mixer is shared with everything else on the box and its state outlives
        the station, so turning the telly down here would quietly turn down a
        later process too. mpv's is per-player and dies with it.

        Capped at 100 even though mpv would allow 130 — above 100 it amplifies
        and clips, which on a 1980s off-air recording sounds like a fault.

        FAST PATH (2026-12-02): the sound changes first, in one relative mpv
        command clamped by volume-max; drawing the full-screen volume bar and
        saving the level to playout.json (on the NAS) then happen in the
        background. Done in line they made each press take ~0.3 s, which on a
        held or repeated volume key reads as lag."""
        try:
            self.mpv.command("set_property", "volume-max", 100)
            self.mpv.command("add", "volume", float(delta))
            if delta > 0:
                # Nudging the level up while muted plainly means "let me hear it".
                self.mpv.command("set_property", "mute", False)
        except Exception:  # noqa: BLE001
            logger.exception("Could not change the volume")
        state = self.volume_state()
        self._volume_followup_async(state)
        return state

    def toggle_mute(self) -> dict:
        try:
            self.mpv.command("cycle", "mute")
        except Exception:  # noqa: BLE001
            logger.exception("Could not toggle mute")
        state = self.volume_state()
        self._volume_followup_async(state)
        return state

    def _volume_followup_async(self, state: dict) -> None:
        """Bar on screen + level saved, off the key press's path. Only the
        LATEST press does the work, so a held key draws once, not per step."""
        self._vol_follow_gen = gen = getattr(self, "_vol_follow_gen", 0) + 1

        def _work():
            time.sleep(0.03)                 # let a burst of presses settle
            if gen != self._vol_follow_gen:
                return
            st = self.volume_state()
            logger.info("Volume -> %s%s", st.get("volume"), " (muted)" if st.get("mute") else "")
            self._volume_osd(st)
            if gen == self._vol_follow_gen:
                _write_volume_state(st.get("volume"), st.get("mute"))
        threading.Thread(target=_work, daemon=True, name="volume-osd").start()

    # Clear of the DOG (0), the aston (2), the channel number (3), the guide
    # (5) and the tape counter (6).
    _VOLUME_OSD_OVERLAY_ID = 7
    _VOLUME_OSD_SECONDS = 2.5

    def _volume_osd(self, state: Optional[dict] = None) -> None:
        """Put the volume bar on screen for a couple of seconds, the way a
        television does when you press volume.

        Called from adjust_volume/toggle_mute rather than from any one remote,
        so the handset, the phone at /remote, HDMI-CEC and the sidebar all get
        it without being able to drift apart — the same reasoning that keeps
        the colour buttons remapped server-side.

        Its own overlay id, so it can sit over a programme without disturbing
        the DOG or the aston, and so putting it up never takes down the tape
        counter. Best-effort throughout: the volume must still change on a set
        that cannot draw."""
        try:
            st = state if state is not None else self.volume_state()
            level = st.get("volume")
            if level is None:
                return
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            data = self._volume_osd_bgra(int(level), bool(st.get("mute")), sw, sh)
            if not data:
                return
            raw = self._overlay_bytes("/tmp/tvstation-volosd.bgra", data)
            self.mpv.command("overlay-add", self._VOLUME_OSD_OVERLAY_ID, 0, 0,
                             raw, 0, "bgra", sw, sh, sw * 4)
            # Bump the generation even when no timer follows: it is what
            # invalidates a timer armed by an EARLIER press, which would
            # otherwise take down the bar this call just put up.
            self._volume_osd_gen = gen = getattr(self, "_volume_osd_gen", 0) + 1
            muted = bool(st.get("mute"))
            self._mute_osd_up = muted
            if muted:
                # MUTE STAYS UP. A volume bar that times out is right for a
                # level change — you looked, you know. Mute is a MODE, and one
                # you can leave the set in: with the indicator gone there is
                # nothing on screen saying why a television with a picture has
                # no sound, and the operator goes hunting a fault they pressed
                # themselves. So it stays until unmuted, and _set_dog puts it
                # back after each clip (see _restore_mute_osd).
                return
            # Off again by itself, generation-checked so a timer armed by an
            # earlier press cannot take down the bar a later one put up — the
            # same trap the tape counter documents, and volume is the key most
            # likely to be pressed repeatedly.
            t = threading.Timer(self._VOLUME_OSD_SECONDS, self._volume_osd_expire, args=(gen,))
            t.daemon = True
            t.start()
        except Exception:  # noqa: BLE001 — the bar must never cost the sound
            logger.debug("Could not draw the volume bar", exc_info=True)

    # Clear of the DOG (0), teletext (1), the aston (2), the channel number (3),
    # the guide (5), the tape counter (6) and the volume bar (7).
    _INFO_OVERLAY_ID = 8
    _INFO_SECONDS = 12.0

    def show_info(self) -> dict:
        """The INFO banner: what is on, how far through it is, and what it is
        about — the `i` key on the handset.

        A TOGGLE, like Text and Guide: up on one press, gone on the next. A
        banner that could only be waited out would be the one piece of furniture
        on this station you cannot dismiss.

        What is on comes from playout.epg.programmes_between — the guide's own
        reading of the schedule, wrap and all. Asking the run loop instead would
        have been a sixth copy of the broadcast-day rule, and it would also be
        wrong under a hold, where _current_programme goes on naming whatever was
        playing when the hold took the screen (see _programme_context).

        Best-effort throughout: a set that cannot draw still has its programme
        on."""
        try:
            if getattr(self, "_info_up", False):
                self._hide_info()
                return {"status": "hidden"}
            from playout import epg
            now = datetime.now()
            # An hour either side: enough to catch a film that started before
            # the window and to name what is on at the moment of a junction.
            progs = epg.programmes_between(self._channel_number,
                                           now - timedelta(hours=8),
                                           now + timedelta(hours=1)) or []
            cur = next((p for p in progs
                        if p.get("start") and p.get("end")
                        and p["start"] <= now < p["end"]), None)
            if not cur:
                # Nothing listed AT THIS MINUTE. Usually that does not mean the
                # programme is unlisted — it means it is OVER-RUNNING its slot,
                # which is the normal state of a film that had a break spliced
                # into it. So look for what is actually on screen among the
                # listings before concluding anything: matched on the FILE,
                # because the title on the OSD is whatever the run loop last
                # set and the file is what mpv is really playing.
                #
                # Reported 2026-08-13: the banner said "not in tonight's
                # listings" about a film that was in them, 19:58–21:46, and
                # simply still running at 21:50.
                on_file = (self.mpv.last_file or "").strip()
                ctx = self._programme_context() or {}
                title = (ctx.get("title") or (self._now or {}).get("title") or "")
                past = [p for p in progs if p.get("start") and p["start"] <= now]
                match = None
                if on_file:
                    match = next((p for p in reversed(past)
                                  if (p.get("media") or "").strip() == on_file), None)
                if match is None and title:
                    match = next((p for p in reversed(past)
                                  if (p.get("title") or "").strip().lower()
                                  == title.strip().lower()), None)
                if match is not None:
                    cur = {**match, "overrunning": True}
                else:
                    # Genuinely not in the listings: a slack fill, a Control Desk
                    # clip, a tape, or off the end of the day. A button that does
                    # nothing at all is the worst answer available — it reads as
                    # a broken remote rather than as an unlisted programme.
                    cur = {"title": title, "media": on_file,
                           "start": None, "end": None, "unlisted": True}
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            try:
                import channels
                cname = (channels.get(self._channel_number) or {}).get("name") or ""
            except Exception:  # noqa: BLE001
                cname = ""
            img = epg.render_info_banner(cur.get("title") or "", cur.get("media") or "",
                                         cur.get("start"), cur.get("end"), now, cname,
                                         sw, sh, unlisted=bool(cur.get("unlisted")),
                                         overrunning=bool(cur.get("overrunning")))
            if img is None:
                return {"error": "Could not draw the banner"}
            raw = self._overlay_bytes("/tmp/tvstation-info.bgra",
                                      img.convert("RGBA").tobytes("raw", "BGRA"))
            self.mpv.command("overlay-add", self._INFO_OVERLAY_ID, 0, 0,
                             raw, 0, "bgra", sw, sh, sw * 4)
            self._info_up = True
            self._info_gen = gen = getattr(self, "_info_gen", 0) + 1
            # Off again by itself, generation-checked so a timer armed by an
            # earlier press cannot take down a banner a later one put up — the
            # same trap the volume bar and tape counter both document.
            t = threading.Timer(self._INFO_SECONDS, self._hide_info, args=(gen,))
            t.daemon = True
            t.start()
            logger.info("Info banner: %r (%s)", cur.get("title"),
                        f"{cur['start'].strftime('%H:%M')}–{cur['end'].strftime('%H:%M')}"
                        if cur.get("start") and cur.get("end") else "not listed")
            return {"status": "shown", "title": cur.get("title")}
        except Exception:  # noqa: BLE001 — never let a banner cost the picture
            logger.exception("Info banner failed")
            return {"error": "Could not show the banner"}

    def _hide_info(self, gen: Optional[int] = None) -> None:
        if gen is not None and getattr(self, "_info_gen", 0) != gen:
            return
        self._info_up = False
        try:
            self.mpv.command("overlay-remove", self._INFO_OVERLAY_ID)
        except Exception:  # noqa: BLE001
            pass

    def _volume_osd_bgra(self, level: int, muted: bool, sw: int, sh: int) -> Optional[bytes]:
        """"VOL 70" the way the same old set drew "CH 03" — chunky green
        characters in the top right, straight onto the picture, no band behind
        them, with a slim bar under the number.

        Deliberately the CHANNEL display's family and not the aston's, for the
        reason _channel_osd_bgra gives: a lower third with a name on it is a
        broadcast graphic, and this is the television telling you about
        ITSELF. Same font, same green, same corner, same soft dark edge — a
        plain green glyph vanishes into snow, and so does a plain green bar."""
        try:
            from PIL import Image, ImageDraw, ImageFont
            text = "MUTE" if muted else f"VOL {level:d}"
            img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            size = max(24, int(sh * 0.085))
            font = (ImageFont.truetype(self._ASTON_FONT, size)
                    if Path(self._ASTON_FONT).exists() else ImageFont.load_default())
            green = self._CHANNEL_OSD_GREEN + (255,)
            edge = (0, 0, 0, 190)
            offsets = ((-2, 0), (2, 0), (0, -2), (0, 2), (-2, -2), (2, 2))

            # The number sits exactly where the channel number does, so the two
            # never look like different systems talking.
            w = draw.textlength(text, font=font)
            x, y = sw - w - int(sw * 0.045), int(sh * 0.055)
            for dx, dy in offsets:
                draw.text((x + dx, y + dy), text, font=font, fill=edge)
            draw.text((x, y), text, font=font, fill=green)

            # ...and the bar under it, right-aligned to the same edge. Drawn as
            # an outline plus a filled portion rather than a panel: this has to
            # sit ON the picture like the number above it.
            bar_w = max(int(sw * 0.16), int(w))
            bar_h = max(6, int(sh * 0.014))
            bx1 = sw - int(sw * 0.045)
            bx0 = bx1 - bar_w
            by = y + size + int(sh * 0.02)
            for dx, dy in offsets:
                draw.rectangle([bx0 + dx, by + dy, bx1 + dx, by + bar_h + dy], outline=edge, width=3)
            draw.rectangle([bx0, by, bx1, by + bar_h], outline=green, width=2)
            # A muted set still shows WHERE the level is: what you want to know
            # before unmuting is how loud it is about to be, and an empty bar
            # reads as the volume having been lost rather than silenced.
            filled = int((bar_w - 4) * max(0, min(100, level)) / 100.0)
            if filled > 0:
                if muted:
                    # Hollowed out — present, but plainly not sounding.
                    for i in range(0, filled, max(6, bar_h)):
                        draw.rectangle([bx0 + 2 + i, by + 2,
                                        min(bx0 + 2 + i + 2, bx0 + 2 + filled), by + bar_h - 2],
                                       fill=green)
                else:
                    draw.rectangle([bx0 + 2, by + 2, bx0 + 2 + filled, by + bar_h - 2], fill=green)

            r, g, b, a = img.split()
            return Image.merge("RGBA", (b, g, r, a)).tobytes()
        except Exception:  # noqa: BLE001
            logger.exception("Volume OSD render failed")
            return None

    def _volume_osd_expire(self, gen: int) -> None:
        if getattr(self, "_volume_osd_gen", 0) != gen:
            return          # a later press owns the display now
        try:
            self.mpv.command("overlay-remove", self._VOLUME_OSD_OVERLAY_ID)
        except Exception:  # noqa: BLE001
            logger.debug("Could not clear the volume bar", exc_info=True)

    def _restore_mute_osd(self) -> None:
        """Put the MUTE indicator back after a clip change, while muted.

        An overlay does not survive a loadfile — which is why _set_dog is
        re-applied after every one — so without this the indicator would go
        down at the first advert and the set would be left silent with nothing
        on screen explaining why. That is the exact wild-goose chase this is
        meant to prevent, so a persistent indicator that quietly isn't is worse
        than none at all.

        Asks mpv for the live mute state rather than trusting the flag: mute
        belongs to the PLAYER and can be changed from the handset, /remote,
        CEC or the sidebar, and a stale flag would either strand the indicator
        on an unmuted set or drop it from a muted one.

        Called from _set_dog, which is this engine's one hook that already runs
        after every loadfile — piggybacking on it is what keeps this working at
        all eleven call sites instead of the one I remembered to change."""
        if not getattr(self, "_mute_osd_up", False):
            return
        try:
            if not bool(self.mpv.get("mute")):
                self._mute_osd_up = False
                return
            self._volume_osd(self.volume_state())
        except Exception:  # noqa: BLE001 — the picture matters more than the bar
            logger.debug("Could not restore the mute indicator", exc_info=True)

    def teletext_on(self) -> bool:
        """Whether a teletext page is ACTUALLY on screen — what decides whether
        the remote's number keys mean a PAGE or a CHANNEL.

        The hold label, not `_teletext_state["page"]`. That field is a memo of
        the last page shown, so the colour buttons and subpage keys know what
        they are acting on; nothing ever clears it, and reading it here left the
        number keys stuck on page entry for the rest of the session after one
        visit to teletext. The hold is self-clearing: when it goes, so has the
        text. Same test the fastext and subpage handlers already use."""
        try:
            return (self._hold_files is not None
                    and str(self._hold_label or "").startswith("Teletext "))
        except Exception:  # noqa: BLE001
            return False

    def is_offair(self) -> bool:
        return self._offair

    def _set_offair(self, offair: bool) -> None:
        """The ONLY place `_offair` is assigned, so every route back on air
        gets recorded — not just the switch. A Control Desk action while off
        air puts real output on screen and so is a return to air (see hold());
        if that didn't persist, the flag on disk would still say Off and the
        next restart would black out a station the operator had put back up."""
        offair = bool(offair)
        if offair == self._offair:
            return
        self._offair = offair
        _write_offair_flag(offair)

    def set_offair(self, offair: bool) -> dict:
        """Toggle the local TV output On/Off Air WITHOUT restarting mpv.

        Off air: hold on a black, silent frame (mpv keeps driving the display,
        so the TV shows black rather than the Pi's console) — a special case of
        the Control Desk hold. On air: drop that hold and resume the schedule
        where it's got to. Because mpv never stops, coming back On Air is
        instant — no DRM mode-set, no TV HDMI re-sync, no file re-open.

        Falls back cleanly if the engine isn't running (nothing to blank), and
        if it isn't actually the off-air hold on screen when going On Air (e.g.
        a Control Desk override took over meanwhile) it leaves that alone."""
        if offair:
            self._set_offair(True)
            if self._running:
                # Hand the screen back to the console instead of holding black,
                # when the operator has asked for that. mpv OWNS the display
                # (vo=gpu, gpu-context=drm), so the only way the Pi's own
                # console can be seen is for mpv to let the DRM device go —
                # there is no way to show both.
                if _console_when_offair():
                    if self._release_display():
                        return {"status": "offair", "offair": True, "console": True}
                    # Falling through on failure is deliberate: a black screen
                    # is a far better outcome than no output at all.
                    logger.warning("Off air: could not hand over to the console — "
                                   "holding on black instead")
                black = _ensure_blackout_clip(2.0)
                if black:
                    # freeze=True: play the 2s once then hold on the last black
                    # frame at ~0 CPU (same mechanism as the ident hold, #17).
                    self.hold([black], label="Off air", freeze=True)
            return {"status": "offair", "offair": True}
        self._set_offair(False)
        # Coming back from the console: mpv was stopped, so bring it back
        # before anything tries to talk to it.
        if not self._display_held():
            self._resume_display()
        # Only lift OUR blackout — never yank a Control Desk clip the operator
        # put up while off air.
        if self._hold_files is not None and self._hold_label == "Off air":
            self.return_to_schedule()
        return {"status": "onair", "offair": False}

    # Where the caption is written. tty1 is the active VT and is owned by the
    # user the station runs as, so no privilege is needed to draw on it.
    _CONSOLE_TTY = "/dev/tty1"
    _SPLASH = "scripts/pidiffusion-splash.sh"

    def _display_held(self) -> bool:
        """Whether mpv is currently holding the screen."""
        try:
            return bool(self.mpv.proc and self.mpv.proc.poll() is None)
        except Exception:  # noqa: BLE001
            return False

    def _release_display(self, message: str = "TRANSMITTER OFF") -> bool:
        """Stop mpv so the kernel console reappears, then draw the caption.

        This is the ONLY way to show the console: mpv drives the display
        directly through DRM, and whoever holds that device owns the screen.
        fbcon is bound (vtcon1), so the console comes back by itself the moment
        mpv lets go — this just makes sure what lands there is a station
        caption rather than the last twenty lines of the log.

        BE AWARE OF WHAT THIS COSTS. set_offair's whole design was to keep mpv
        running so going back on air needed no DRM mode-set and no TV HDMI
        re-sync. Releasing the display gives that up: coming back takes a
        couple of seconds, and the HDMI handshake runs again — which on a chain
        with an eARC soundbar is exactly the moment the sink can lose its audio
        lock. That is the trade for seeing the console, which is why it is a
        setting rather than the behaviour."""
        try:
            # Stop the LOOP, not just the player. Stopping mpv alone leaves the
            # run loop going, and it carries on issuing loadfile into a dead
            # socket — seen on air 2026-11-13, it announced the next programme
            # two seconds after the display had been given away, then sat out
            # of step with the player when it came back and held a blackout
            # until the service was restarted. Same teardown restart_player
            # uses, for the same reason: the engine and the player have to stop
            # and start together or they disagree about what is on screen.
            self.stop()
            if self._thread:
                self._thread.join(timeout=6)
            # Give the device up properly before anything draws: a caption
            # written while mpv is still releasing DRM is simply overwritten.
            for _ in range(20):
                if not self._display_held():
                    break
                time.sleep(0.1)
            time.sleep(0.4)
            splash = Path(self._SPLASH)
            if not splash.exists():
                logger.warning("Off air: %s is missing — console is bare", splash)
                return True          # the console IS back; it just has no caption
            try:
                with open(self._CONSOLE_TTY, "w") as tty:
                    subprocess.run(["bash", str(splash), message],
                                   stdout=tty, stderr=subprocess.DEVNULL, timeout=10)
            except OSError as e:
                # Couldn't open the tty (no console, or it is not ours). The
                # screen is still handed over, so report success rather than
                # bouncing back to a picture the operator asked to be rid of.
                logger.warning("Off air: console is back but the caption could not "
                               "be drawn on %s: %s", self._CONSOLE_TTY, e)
            logger.info("Off air: display handed back to the console")
            return True
        except Exception:  # noqa: BLE001
            logger.exception("Off air: handing the display to the console failed")
            return False

    def _resume_display(self) -> None:
        """Take the screen back from the console and put the picture up.

        start() rather than mpv.start(): the whole loop was stopped to give the
        display away, so the whole loop comes back, and it re-tunes to the
        wall-clock position the way it does on any other restart. Starting the
        player alone brings a picture back but leaves the engine believing it
        is still mid-file somewhere else."""
        try:
            logger.info("On air: taking the display back from the console")
            self.start()
        except Exception:  # noqa: BLE001
            logger.exception("On air: could not restart the player")

    def _manifest_to_file(self, manifest) -> Optional[str]:
        """Turn an AssetManifest (segment-based — what the old renderers
        below produce) into one standalone playable file via a fast
        stream-copy concat (no re-encode), cached by the manifest's own
        directory name so re-showing the same build is instant."""
        if manifest is None:
            return None
        try:
            from playout.asset_pipeline import concat_to_mp4
            out = _CD_STANDALONE_DIR / f"{Path(manifest.directory).name}.mp4"
            if out.exists() or concat_to_mp4(manifest, out):
                return str(out)
        except Exception:  # noqa: BLE001
            logger.exception("Could not flatten %s to a standalone file", getattr(manifest, "title", "?"))
        return None

    def producer_card_file(self, template_id: str) -> Optional[str]:
        """A Producer template as a playable clip, rendered FRESH.

        The `file_path` in the registry is baked at SAVE time from one still
        frame (_render_template_files), so anything that made the card move —
        an animated GIF or WEBP in an image element — is flattened to whichever
        frame the render happened to catch, and a clock element is frozen at the
        time it was saved. Putting a card to air played that file, which is why
        an animated card sat there as a photograph of itself. Reported
        2026-08-13.

        render_template_by_id is the path that keeps the animation (and redraws
        a clock for the current minute); it is what sequence steps have always
        used. Cached on its own key, so a card that has been to air once is
        instant afterwards.

        Falls back to the baked clip if the fresh render fails, because a still
        card on air beats no card on air."""
        try:
            import producer
            m = producer.render_template_by_id(template_id, _RENDER_CACHE_DIR)
            f = self._manifest_to_file(m) if m else None
            if f:
                return f
            logger.info("Producer card %s: no fresh render — falling back to the "
                        "clip baked at save time", template_id)
        except Exception:  # noqa: BLE001 — never let this cost the card
            logger.exception("Could not render Producer card %s fresh", template_id)
        try:
            import producer
            tpl = next((t for t in producer.list_producer_templates()
                        if t.get("id") == template_id), None)
            return (tpl or {}).get("file_path")
        except Exception:  # noqa: BLE001
            return None

    def _producer_template_has_kind(self, asset_id: Optional[str], kind: str) -> bool:
        """Is this Producer template tagged with `kind` (weather / holder / …)?

        Used to give a card the treatment its DESIGNATION calls for rather than
        the treatment its step type happens to imply — a weather card wants the
        forecast spoken over it whether the operator reached it via the
        dedicated `weather` step or by picking the template in a plain `card`
        step. Never raises: an unreadable registry just means "no special
        treatment", which is the old behaviour."""
        if not asset_id:
            return False
        try:
            import producer
            for t in producer.list_producer_templates() or []:
                if t.get("id") == asset_id:
                    return kind in (t.get("kinds") or [])
        except Exception:  # noqa: BLE001
            logger.exception("Could not read Producer template kinds for %r", asset_id)
        return False

    def _render_producer_card_file(self, step: dict) -> Optional[str]:
        """The finished (un-voiced) file for a `card` step with
        card=="producer" — a fresh Producer template render, falling back to
        the saved baked clip if the fresh render fails. Render FRESH so a
        clock template shows the AIR time, not the time it was saved (the
        baked file_path clip freezes the clock at save time — the recurring
        "closedown clock shows the wrong time" bug, the closedown "1992
        Clock" card); cheap cache hit for a static template, re-renders a
        clock one per minute. Factored out so _prime_junction_card_async can
        build the exact same file ahead of time."""
        import producer
        aid = step.get("asset_id")
        # A template saved with hold_seconds <= 0 means "hold until the operator
        # cuts away" — right for a Control Desk hold, wrong here, where nothing
        # cuts away: producer renders it as a 60s clip and the junction then sits
        # on a caption for a full minute when its voiceover is over in eight
        # seconds. A junction card has somewhere to be. Same reasoning, and the
        # same fix, as the END OF PART card in advert_planner._build_break_card.
        # The step builder writes `hold` for card-ish steps and `seconds` for
        # timed ones, and this read only `seconds` — so a card set to 30
        # seconds in the builder silently fell through to the 6s junction
        # default. That is the closedown clock "lasting about five seconds"
        # instead of the half-minute it was set to. Accept either, so
        # sequences already saved start behaving as they were written.
        hold = step.get("seconds")
        if hold in (None, ""):
            hold = step.get("hold")
        try:
            hold = float(hold) if hold not in (None, "") else 0.0
        except (TypeError, ValueError):
            hold = 0.0
        m = producer.render_template_by_id(
            aid, _RENDER_CACHE_DIR,
            hold_seconds=(hold if hold > 0 else self._JUNCTION_CARD_HOLD_SECONDS))
        f = self._manifest_to_file(m) if m else None
        if f:
            return f
        registry = producer.list_producer_templates()
        entry = next((a for a in registry if a.get("id") == aid), None)
        path = entry.get("file_path") if entry else None
        return path if path and self._safe_exists(path) else None

    # How long the still-per-minute mode's standalone clip runs. Long enough
    # to comfortably outlast the ~60s it's actually on screen for — NOT
    # short-and-looped: _play_hold reloads (loadfile) a single-file hold's
    # path fresh every time it reaches the end, and every one of those
    # reloads is a visible glitch (briefly reported as "flashes every
    # second" when this was 2s — reloading every 2s, not literally every
    # frame). One static clip covering the whole minute means the only
    # reload is the deliberate once-a-minute one from _keep_clock_still_live
    # switching to the next minute's file, which is an expected/accepted
    # cut, not a glitch. A static loop is much cheaper to encode than the
    # ticking clock (measured ~23s for a 65s clip, vs. ticking's ~1.2s of
    # compute per second of CHANGING footage) but still not free — see
    # _keep_clock_still_live's prep lead time, sized for this.
    _CLOCK_STILL_CLIP_SECONDS = 65.0
    # Ticking-seconds mode's chunk size — matches the old engine's own
    # _CLOCK_CHUNK_SECONDS tuning.
    _CLOCK_TICK_CHUNK_SECONDS = 20.0

    def show_clock(self, branded: Optional[bool] = None,
                   tick: Optional[bool] = None) -> dict:
        """Cut to the on-air clock and hold — the graphics-generated analogue
        clock face (playout/clock_ident.py). `branded`/`tick` override the
        config defaults for a single press (Control Desk dropdown); when None
        each falls back to graphics_config (`clock_style`, `clock_show_seconds`).
        A generic unbranded face with no ticking seconds is the default; the
        branded rainbow-stripe ETV face is opt-in (#13). Two tick modes,
        controlled by clock_show_seconds:

        False (default) — a STILL frame per MINUTE, regenerated ~5s ahead
        of each minute rolling over by _keep_clock_still_live. A still
        costs about the same ~1-2s to render regardless of what it shows,
        so a 60s-wide window to prepare the next one is nowhere near this
        Pi 4's render-speed ceiling — genuinely live, and can never drift
        or repeat, unlike ticking video (below).

        True — the second hand actually ticks, via a per-second-frame video
        chunk (_CLOCK_TICK_CHUNK_SECONDS long), looped. This Pi 4 renders
        that SLOWER than realtime (~1.2s of compute per second of
        footage — see build_clock_ident's docstring), so it can't be kept
        live-extended forever: the second hand will visibly reset every
        ~_CLOCK_TICK_CHUNK_SECONDS. A known, explicitly opted-into
        trade-off for wanting the ticking motion at all on this hardware."""
        gc = self._graphics_config()
        # Generic (unbranded) face is the default now; the branded ETV clock is
        # opt-in via config `clock_style: "branded"` or a per-press override
        # (Control Desk dropdown). Tick (second hand) still defaults OFF (#13).
        if branded is None:
            branded = (gc.get("clock_style") == "branded")
        if tick is None:
            tick = bool(gc.get("clock_show_seconds"))
        if tick:
            return self._show_clock_ticking(branded=branded)
        return self._show_clock_still(branded=branded)

    def _render_clock_minute_file(self, dt: datetime, branded: bool = False) -> Optional[str]:
        """One minute's still clock face -> a short standalone silent clip,
        cached by minute (so re-preparing the same minute, e.g. a retry, is
        instant). Deliberately bypasses build_clock_ident/normalize_asset's
        segment machinery — this is a single PIL-rendered frame, cheap
        enough to encode directly, same spirit as _ensure_blackout_clip.

        The style (`b`randed / `g`eneric) is baked into the filename BEFORE the
        minute key so a generic and branded render of the same minute don't
        collide, while the stale-file cleanup (which keys on the trailing
        minute) still protects whichever minute is on screen."""
        # A Producer template designated as the "clock" kind (Producer studio)
        # drives the face when present — the operator's own design — else the
        # built-in generic/branded clock. Style key: p=producer, b=branded,
        # g=generic, so the three don't share cached minute files (#12/#13).
        use_producer = False
        try:
            import producer
            use_producer = producer.has_clock_template()
        except Exception:  # noqa: BLE001
            use_producer = False
        style = "p" if use_producer else ("b" if branded else "g")
        key = dt.strftime("%Y%m%d%H%M")
        out = _CD_STANDALONE_DIR / f"clock_still_{style}_{key}.mp4"
        if out.exists():
            return str(out)
        _CD_STANDALONE_DIR.mkdir(parents=True, exist_ok=True)
        # One new file per minute, forever, would otherwise grow unbounded
        # if the clock's left running for hours — but NEVER touch the key
        # currently on screen: _play_hold re-opens a single-file hold's path
        # fresh on every loop lap rather than looping it inside mpv, so
        # unlinking the active file here would break that file's own NEXT
        # lap, not just tidy up an old one.
        active = self._clock_active_key
        for stale in _CD_STANDALONE_DIR.glob("clock_still_*"):
            stale_key = stale.stem.split("_")[-1]
            if stale_key not in (key, active):
                stale.unlink(missing_ok=True)
        png = _CD_STANDALONE_DIR / f"clock_still_{style}_{key}.png"
        try:
            img = None
            if use_producer:
                img = producer.render_clock_template(dt, show_seconds=False)
            if img is None:   # no template (or it vanished mid-run) — built-in
                from playout.clock_ident import render_clock_still
                img = render_clock_still(dt, show_seconds=False, branded=branded)
            img.save(png)
        except Exception:  # noqa: BLE001
            logger.exception("Clock still render failed")
            png.unlink(missing_ok=True)
            return None
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", str(_STILL_FPS), "-i", str(png),
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", str(self._CLOCK_STILL_CLIP_SECONDS), "-r", str(_STILL_FPS),
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
            "-c:a", "aac", "-b:a", "128k",
            str(out),
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except Exception:  # noqa: BLE001
            logger.exception("Clock still encode failed")
            png.unlink(missing_ok=True)
            return None
        png.unlink(missing_ok=True)
        if result.returncode != 0:
            logger.error("Clock still encode failed: %s", result.stderr.strip())
            return None
        return str(out)

    def _show_clock_still(self, branded: bool = False) -> dict:
        """First press of the button takes as long as one full clip render
        (~20-25s, same cost _keep_clock_still_live's background prep pays
        every subsequent minute) — this is a deliberate trade for a clip
        long enough to never need a mid-minute reload once it's showing
        (see _CLOCK_STILL_CLIP_SECONDS). A faster-but-shorter placeholder
        clip, upgraded once the real one's ready, would trade that one-time
        wait back for the same reload-glitch this exists to avoid — not
        worth it for a manual, occasional operator action."""
        now = datetime.now()
        f = self._render_clock_minute_file(now, branded=branded)
        if not f:
            return {"error": "Could not build the clock"}
        result = self.hold([f], label="Clock")
        if "error" not in result:
            self._clock_active_key = now.strftime("%Y%m%d%H%M")
            threading.Thread(target=self._keep_clock_still_live,
                            args=(self._hold_gen, branded), daemon=True).start()
        return result

    # How long before the minute boundary to start rendering the next
    # minute's clip — needs to comfortably clear the ~23s a 65s static loop
    # measured taking to encode, not just the ~1-2s a single frame would.
    _CLOCK_PREP_LEAD_SECONDS = 35

    def _keep_clock_still_live(self, gen: int, branded: bool = False):
        """Prepares next minute's still ~_CLOCK_PREP_LEAD_SECONDS ahead of the
        boundary and switches to it exactly on the minute via the normal
        hold() call — which bumps the generation, so this loop re-adopts the
        new one as "still us" rather than mistaking its own refresh for the
        operator switching away. If the operator presses a genuinely
        different Control Desk action in between, the next generation check
        catches that and this thread stops cleanly."""
        while not self._stop.is_set():
            if self._hold_gen != gen:
                return
            now = datetime.now()
            next_minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            prep_at = next_minute - timedelta(seconds=self._CLOCK_PREP_LEAD_SECONDS)
            wait = (prep_at - datetime.now()).total_seconds()
            if wait > 0 and self._stop.wait(wait):
                return
            if self._hold_gen != gen:
                return
            f = self._render_clock_minute_file(next_minute, branded=branded)
            if not f:
                continue  # try again next lap rather than dying silently
            switch_wait = (next_minute - datetime.now()).total_seconds()
            if switch_wait > 0 and self._stop.wait(switch_wait):
                return
            if self._hold_gen != gen:
                return
            result = self.hold([f], label="Clock")
            if "error" in result:
                return
            self._clock_active_key = next_minute.strftime("%Y%m%d%H%M")
            gen = self._hold_gen  # that hold() call was us — keep tracking it

    def _show_clock_ticking(self, branded: bool = False) -> dict:
        try:
            from playout.clock_ident import build_clock_ident
            m = build_clock_ident(_RENDER_CACHE_DIR, hold_seconds=self._CLOCK_TICK_CHUNK_SECONDS,
                                  branded=branded)
        except Exception:  # noqa: BLE001
            logger.exception("Clock ident build failed")
            return {"error": "Could not build the clock ident"}
        f = self._manifest_to_file(m) if m else None
        if not f:
            return {"error": "Could not build the clock ident"}
        return self.hold([f], label="Clock")

    def set_subtitles(self, enabled: bool) -> dict:
        """Toggle the current programme's embedded subtitle track. Off by
        default (MpvIPC._mpv_args' --sid=no) — a broadcast channel doesn't
        want subtitles bursting on for every film that ships one — but a
        viewer may want them on. Driven by the Control Desk and/or a CEC
        remote's Subtitle button (cec_remote.py)."""
        self.mpv.set_subtitles(bool(enabled))
        # Say so on screen. Without it a press during the adverts, or in a
        # quiet stretch of a film, shows nothing at all, and the natural next
        # press turns them straight back off (2026-12-15, Front of the Class).
        try:
            hint = ""
            if enabled and not self.mpv.get("current-tracks/sub"):
                hint = "None on this clip \u2014 they'll show on anything that has them"
            self._say("Subtitles on" if enabled else "Subtitles off", 3000, hint)
        except Exception:  # noqa: BLE001 — the toggle itself has already worked
            logger.debug("Could not show the subtitle notice", exc_info=True)
        return {"status": "ok", "subtitles": bool(enabled)}

    def apply_subtitle_style(self) -> None:
        """Push the saved subtitle look to the running player, live."""
        try:
            import subtitle_style
            for prop, val in subtitle_style.mpv_options().items():
                self.mpv.command("set_property", prop, val)
        except Exception:  # noqa: BLE001
            logger.exception("Could not apply the subtitle style")

    def subtitle_file_changed(self, video: str, srt: str) -> None:
        """A programme's .srt was re-timed (or restored) by subtitle_sync. If
        that programme is on screen, take the new file and its saved delay
        now, rather than at its next load."""
        try:
            on = os.path.abspath(self.mpv.last_file or "")
            if not on or on != os.path.abspath(video):
                return
            _always, delay = self._subtitle_prefs(video)
            self.mpv.set_subtitle_baseline(video, delay)
            if self.mpv._sid != "no":
                self.mpv.command("sub-add", str(srt), "select")
            logger.info("Subtitles for the programme on air replaced live: %s (delay %+.1fs)",
                        Path(srt).name, delay)
        except Exception:  # noqa: BLE001 — never the picture
            logger.exception("Could not swap the subtitle on air")

    def set_subtitle_delay(self, seconds: float) -> dict:
        """Nudge subtitle timing +/- `seconds` (mpv's sub-delay) — a live
        Control Desk slider for when a fetched .srt doesn't quite match the
        actual file's cut. Resets to 0 automatically on the next genuinely
        different file (see MpvIPC.loadfile)."""
        self.mpv.set_subtitle_delay(seconds)
        return {"status": "ok", "subtitle_delay": self.mpv._sub_delay}

    _TT_ENTRY_OVERLAY_ID = 10      # clear of every other overlay (0, 2, 3, 5-9)
    _TT_ENTRY_SECS = 3.5           # a little past remote_actions._DIGIT_TIMEOUT

    def teletext_entry(self, typed: str) -> dict:
        """Show a half-typed page number top left over the teletext page, as
        a real set did: "P2--", then "P20-", replaced by the page when it
        arrives. An empty `typed` clears it; so does giving up for
        _TT_ENTRY_SECS, matching the remote's own digit timeout."""
        typed = "".join(c for c in str(typed or "") if c.isdigit())[:3]
        gen = getattr(self, "_tt_entry_gen", 0) + 1
        self._tt_entry_gen = gen
        if not typed or not self.teletext_on():
            self._tt_entry_clear()
            return {"status": "cleared"}
        try:
            import teletext
            from PIL import Image
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            # The page still is 1280x720 scaled to the screen: scale to match.
            # Same size, same place, so the digits sit on the header's own cells.
            strip = teletext.render_entry_strip(typed).convert("RGBA")
            w, h = max(1, round(strip.width * sw / 1280)), max(1, round(strip.height * sh / 720))
            strip = strip.resize((w, h), Image.LANCZOS)
            r, g, b, a = strip.split()
            raw = self._overlay_bytes("/tmp/tvstation-ttentry.bgra",
                                      Image.merge("RGBA", (b, g, r, a)).tobytes())
            self.mpv.command("overlay-remove", self._TT_ENTRY_OVERLAY_ID)
            self.mpv.command("overlay-add", self._TT_ENTRY_OVERLAY_ID, 0, 0,
                             raw, 0, "bgra", w, h, w * 4)
        except Exception:  # noqa: BLE001
            logger.exception("Teletext page entry display failed")
            return {"error": "could not draw"}

        def _expire():
            if getattr(self, "_tt_entry_gen", 0) == gen:
                self._tt_entry_clear()
        threading.Timer(self._TT_ENTRY_SECS, _expire).start()
        return {"status": "ok", "typed": typed}

    def _tt_entry_clear(self) -> None:
        try:
            self.mpv.command("overlay-remove", self._TT_ENTRY_OVERLAY_ID)
        except Exception:  # noqa: BLE001
            pass

    def show_teletext(self, page: int = 100, subpage: int = 1,
                      reveal: Optional[bool] = None,
                      _from_carousel: bool = False) -> dict:
        """Cut to a teletext page, rendered as a still, and hold on it — the
        remote-control "Text"/EPG-button equivalent of show_testcard/
        show_clock. Re-rendered fresh each press (teletext pages are cheap:
        a single PIL frame) rather than cached, since most pages (news,
        listings, weather) are live-generated and would go stale otherwise.

        Loads the PNG straight into mpv (freeze=True — the same "hold on the
        last frame" mechanism an ident hold uses, #17) rather than ffmpeg-
        encoding it into a dummy video first: that used to take anywhere
        from ~15s to 45s+ under load (a full 65s h264 encode, just to have
        something for mpv to loop), which made page changes feel broken —
        "held on teletext_100" instantly, but the picture only actually cut
        over ~40s later (2026-07-25, user-reported: "should be
        instantaneous"). A raw still needs no encode at all.

        `reveal` (None = keep whatever the Reveal button last set, see
        teletext_reveal) shows/hides any {conceal}...{reveal} spans — quiz
        answers/spoilers, the real teletext "Reveal" feature. Remembers the
        page/subpage/fastext links in self._teletext_state so the colour
        buttons (teletext_fastext) and Reveal (teletext_reveal) know what
        page they're acting on without the caller having to track it."""
        if not _from_carousel:
            span = self._carousel_range_for(page)
            if span:
                return self._start_teletext_carousel(page, span[0], span[1])
        if reveal is None:
            reveal = self._teletext_state["reveal"]
        try:
            import teletext
            import teletext_config
            if not teletext_config.enabled():
                self._show_no_text()
                return {"error": "This channel has no teletext service"}
            data = teletext.resolve_page(page, subpage=subpage, scheduler=self._scheduler,
                                         live=self.on_and_next())
            if not data:
                return {"error": f"No such teletext page: {page}"}
            img = teletext.render_page(
                page, data["title"], data["rows"], subpage=subpage,
                total_subpages=data.get("total_subpages", 1),
                fastext=data.get("fastext"), fastext_labels=data.get("fastext_labels"),
                reveal=reveal,
            )
            png = _CD_STANDALONE_DIR / f"teletext_{page}_{subpage}.png"
            _CD_STANDALONE_DIR.mkdir(parents=True, exist_ok=True)
            img.save(png)
        except Exception:  # noqa: BLE001
            logger.exception("Teletext page %s build failed", page)
            return {"error": "Could not build the teletext page"}
        total_subpages = data.get("total_subpages", 1)
        self._teletext_state.update(page=page, subpage=subpage,
                                    total_subpages=total_subpages,
                                    fastext=data.get("fastext") or {}, reveal=reveal)
        if not _from_carousel:
            # Tuning any page by hand ends whatever rolling carousel was
            # running — the same "never fight the viewer" rule the subpage
            # carousel already follows via _hold_gen.
            self._teletext_state["carousel"] = None
        result = self.hold([str(png)], label=f"Teletext {page}", freeze=True)
        # The page has arrived: the typed number gives way to its own header.
        self._tt_entry_gen = getattr(self, "_tt_entry_gen", 0) + 1
        self._tt_entry_clear()
        if "error" not in result and total_subpages > 1 and not _from_carousel:
            # Real teletext hardware automatically rotates a multi-part page's
            # subpages on a timer (the classic Listings/News/Weather "subpage
            # carousel") rather than making the viewer press anything
            # (2026-07-25, user-reported: ours only supported manual
            # left/right navigation, no auto-cycle).
            #
            # NOT when the carousel itself is what called us: it already loops,
            # so spawning another thread per advance left two carousels running
            # against the same page, each re-adopting the other's generation.
            # A stale one could then fire in the window between a page press and
            # its hold() bumping _hold_gen, putting ITS page back on screen —
            # "select 301, it shows, then reverts to 300, and never rotates".
            threading.Thread(target=self._cycle_teletext_subpages,
                             args=(self._hold_gen, page, subpage, total_subpages),
                             daemon=True).start()
        return result

    def on_and_next(self) -> tuple:
        """What is on, and what follows, from OUR running order. The schedule's
        own idea of what comes next reads the calendar day, so in the small
        hours it lists tomorrow morning instead of the rest of tonight."""
        upcoming = self.up_next(6)
        if not upcoming and self._scheduler:
            upcoming = self._scheduler.get_next_programs(6)
        return (dict(self._programme_context() or self._now or {}) or None), upcoming

    _NO_TEXT_OVERLAY_ID = 12       # above everything else (0, 2, 3, 5-11)

    def _show_no_text(self) -> None:
        """"NO TEXT" in the corner for a moment: Text was pressed on a channel
        without a teletext service, and the programme carries on."""
        try:
            sw, sh = int(self.mpv.get("osd-width") or 1920), int(self.mpv.get("osd-height") or 1080)
            data = self._corner_osd_bgra("NO TEXT", sw, sh)
            if data:
                raw = self._overlay_bytes("/tmp/tvstation-notext.bgra", data)
                self.mpv.command("overlay-add", self._NO_TEXT_OVERLAY_ID, 0, 0, raw, 0, "bgra", sw, sh, sw * 4)
                t = threading.Timer(2.5, lambda: self.mpv.command("overlay-remove", self._NO_TEXT_OVERLAY_ID))
                t.daemon = True
                t.start()
        except Exception:  # noqa: BLE001 — only a notice
            logger.debug("Could not show that there is no text", exc_info=True)

    # Fallback pace for both carousels below, when teletext_config has no
    # usable subpage_dwell_seconds — matches the pace real Ceefax/ORACLE
    # decoders rotated at.
    _TELETEXT_SUBPAGE_SECONDS = 10.0

    def _teletext_dwell_seconds(self) -> float:
        """How long one subpage/page is held before the carousel advances,
        from teletext_config's `subpage_dwell_seconds`.

        Read per advance rather than once per carousel, so an edit through
        the teletext editor takes effect on the next flip instead of at the
        next restart — the same contract the web viewer's own carousel
        already honours (templates/teletext.html loadScanConfig). Any
        unusable value falls back to the historic 10s rather than stopping
        the rotation."""
        try:
            import teletext_config
            dwell = float(teletext_config.load_teletext_config().get("subpage_dwell_seconds"))
        except (TypeError, ValueError):
            return self._TELETEXT_SUBPAGE_SECONDS
        except Exception:  # noqa: BLE001
            logger.exception("Could not read the teletext subpage dwell")
            return self._TELETEXT_SUBPAGE_SECONDS
        if not (dwell > 0) or dwell == float("inf"):   # also catches NaN
            return self._TELETEXT_SUBPAGE_SECONDS
        return max(1.0, dwell)

    def _cycle_teletext_subpages(self, gen: int, page: int, subpage: int, total: int) -> None:
        """Background carousel for a multi-part teletext page — see
        show_teletext. Stops the moment _hold_gen changes (a manual subpage
        flip, a different colour/page press, or leaving teletext entirely
        all bump it), so it can never fight the viewer or outlive the page
        it belongs to; re-adopts the new generation after each successful
        advance of its own, same pattern _keep_clock_still_live uses."""
        while not self._stop.is_set():
            if self._stop.wait(self._teletext_dwell_seconds()):
                return
            if self._hold_gen != gen:
                return
            # Belt and braces alongside the generation check: if the page on
            # screen is no longer the one this carousel belongs to, it has been
            # superseded — never put its own page back up over the new one.
            if self._teletext_state.get("page") != page:
                return
            subpage = subpage + 1 if subpage < total else 1
            result = self.show_teletext(page, subpage, _from_carousel=True)
            if "error" in result:
                return
            gen = self._hold_gen

    # ---- rolling carousel page (teletext_config's "carousel_page") --------
    # A page number that isn't a page: tuning it tours a whole RANGE of pages
    # and each one's subpages, the teletext equivalent of leaving the news
    # channel on. Same shape as the subpage carousel above — the only
    # difference is that this one advances the page number as well as the
    # subpage, so the two share _teletext_dwell_seconds and the same
    # _hold_gen guard rather than growing a second mechanism.

    def _carousel_range_for(self, page: int) -> Optional[Tuple[int, int]]:
        """(first, last) source pages if `page` is the configured rolling
        carousel page, else None. Never raises — an unreadable config must
        leave the page behaving exactly as it did before this existed."""
        try:
            import teletext
            import teletext_config
            spec = teletext_config.news_carousel()
        except Exception:  # noqa: BLE001
            logger.exception("Could not read the teletext carousel config")
            return None
        if not spec:
            return None
        carousel_page, first, last = spec
        if page != carousel_page:
            return None
        # A real authored page with this number wins. The default carousel
        # number (399) is free on a stock install, but it is only a default —
        # someone else's station may already have a page there, and shadowing
        # it would make their own page unreachable with no clue why.
        try:
            if teletext.load_static_page(carousel_page):
                logger.info("Teletext %d is an authored page — not treating it as the carousel",
                            carousel_page)
                return None
        except Exception:  # noqa: BLE001
            pass
        return first, last

    def _start_teletext_carousel(self, carousel_page: int, first: int, last: int) -> dict:
        """Put the first page of the range on screen and set the tour going.

        Pages are resolved lazily, one at a time, as the tour reaches them —
        NOT expanded up front. Resolving 301-349 eagerly would put up to 49
        page builds (several of them a network fetch — see teletext_feeds)
        on the key press, which is precisely the lag this subsystem is
        already trying to shed. One page costs the same as tuning that page
        directly."""
        pages = list(range(first, last + 1))
        shown = self._show_carousel_page(pages, 0, 1)
        if shown is None:
            # Nothing in the range resolves — an empty/unreachable news feed,
            # say. Report it rather than cutting to a blank hold.
            return {"error": f"Nothing to show on page {carousel_page}: "
                             f"no page in {first}-{last} could be built"}
        idx, subpage, result = shown
        self._teletext_state["carousel"] = carousel_page
        logger.info("Teletext %d: rolling carousel over pages %d-%d, starting at %d",
                    carousel_page, first, last, pages[idx])
        threading.Thread(target=self._cycle_teletext_carousel,
                         args=(self._hold_gen, carousel_page, pages, idx, subpage),
                         daemon=True).start()
        return result

    def _show_carousel_page(self, pages: List[int], idx: int, subpage: int):
        """Show pages[idx]/`subpage`, walking on to the next page that does
        resolve if that one doesn't (the feed shrank between laps, a story
        page 3xx past the current story count). Returns
        (idx, subpage, result), or None if a whole lap resolved nothing."""
        for _ in range(len(pages)):
            result = self.show_teletext(pages[idx], subpage, _from_carousel=True)
            if "error" not in result:
                return idx, subpage, result
            idx = (idx + 1) % len(pages)
            subpage = 1
        return None

    def _cycle_teletext_carousel(self, gen: int, carousel_page: int,
                                 pages: List[int], idx: int, subpage: int) -> None:
        """The tour itself: hold, advance to the next subpage of this page or
        to the next page, show it, repeat.

        Guarded exactly like _cycle_teletext_subpages — _hold_gen changing
        means the viewer went somewhere else — plus a check that this
        carousel is still the one that owns the screen, since every page it
        shows is a legitimate page in its own right and _teletext_state's
        "page" therefore can't identify the tour the way it identifies a
        single-page rotation."""
        while not self._stop.is_set():
            if self._stop.wait(self._teletext_dwell_seconds()):
                return
            if self._hold_gen != gen:
                return
            if self._teletext_state.get("carousel") != carousel_page:
                return
            try:
                total = max(1, int(self._teletext_state.get("total_subpages") or 1))
            except (TypeError, ValueError):
                total = 1
            if subpage < total:
                subpage += 1
            else:
                subpage = 1
                idx = (idx + 1) % len(pages)
            shown = self._show_carousel_page(pages, idx, subpage)
            if shown is None:
                logger.info("Teletext %d: no page in %d-%d resolves any more — carousel stopped, "
                            "leaving the last page on screen",
                            carousel_page, pages[0], pages[-1])
                return
            idx, subpage, _ = shown
            gen = self._hold_gen

    def teletext_subpage(self, delta: int) -> dict:
        """Flip to the next/previous subpage of whatever teletext page is
        currently showing (multi-part pages — Listings, News, Weather —
        each have several) — the remote-control equivalent of the web
        viewer's Left/Right arrow keys. Clamped to the page's real subpage
        count rather than wrapping, same as the web viewer. No-op if
        teletext isn't showing (2026-07-25, user-reported: subpages weren't
        reachable at all from the remote-control path, only the web viewer)."""
        if self._hold_files is None or not (self._hold_label or "").startswith("Teletext "):
            return {"status": "ignored", "reason": "teletext not showing"}
        st = self._teletext_state
        total = st.get("total_subpages", 1)
        new_subpage = max(1, min(total, st["subpage"] + delta))
        if new_subpage == st["subpage"]:
            return {"status": "ignored", "reason": "no such subpage"}
        return self.show_teletext(st["page"], new_subpage)

    def toggle_teletext(self) -> dict:
        """The real teletext remote behaviour: the Text/TTX button toggles
        teletext on (page 100) or off (back to the schedule) with each
        press — not a fixed "always show page 100" action, which would
        leave no way to get back to normal programming from the same
        button (2026-07-25, user request)."""
        if self._hold_files is not None and (self._hold_label or "").startswith("Teletext "):
            return self.return_to_schedule()
        return self.show_teletext(100)

    # The guide's hold label. Its own prefix, so epg_on() and the teletext
    # handlers can each tell whether THEIR thing is the one on screen.
    _EPG_HOLD = "Guide"
    # How far the window slides when the cursor runs out of programmes to step
    # onto — into empty schedule, or off the end of what a channel has listed.
    _WINDOW_STEP = 30

    def _snapshot_before_guide(self) -> None:
        """Remember what was on air when the guide opened, for resume_previous.

        A TAPE is deliberately not captured. The deck keeps its own position in
        config/vcr/library.json and has its own transport for getting back to
        it, and a second copy of "where the tape is" is the guide's own
        eleven-commit fault in a different form — so a tape falls back to the
        schedule here and is resumed from the shelf, where it was chosen."""
        try:
            if self._hold_files is None or self._hold_segments is not None:
                self._pre_guide = {"kind": "schedule"}
                return
            st = self._catchup_now()
            try:
                pos = float(self.mpv.get("time-pos") or 0.0) if not st else 0.0
            except Exception:  # noqa: BLE001
                pos = 0.0
            self._pre_guide = {"kind": "hold",
                               "files": list(self._hold_files),
                               "label": self._hold_label,
                               "then": getattr(self, "_hold_then", "loop"),
                               "at": max(0.0, pos),
                               **(self._catchup_snapshot(st) if st else {})}
        except Exception:  # noqa: BLE001 — never let this cost the guide
            self._pre_guide = {"kind": "schedule"}

    def resume_previous(self) -> dict:
        """Back to whatever was on before the guide took the screen — the live
        schedule, or the catch-up programme at the point it was interrupted.

        Closing the guide has always called return_to_schedule(), which is
        right when you were watching live television and wrong when you were
        half way through something on catch-up: it threw the programme away and
        put the schedule up instead. PLAY means "carry on with what I was
        watching", so it puts the catch-up back where it was rather than
        starting it again — the position is read at the moment the guide opens,
        which is the last moment it is still true."""
        snap = getattr(self, "_pre_guide", None) or {"kind": "schedule"}
        self._pre_guide = None
        if snap.get("kind") != "hold" or not snap.get("files"):
            logger.info("Play: back to the schedule")
            return self.return_to_schedule()
        at = float(snap.get("at") or 0.0)
        logger.info("Play: back to '%s' at +%.0fs", snap.get("label") or "?", at)
        return self.hold(list(snap["files"]), label=snap.get("label"),
                         start_seconds=at, then=snap.get("then") or "loop",
                         catchup=snap.get("catchup"))

    def epg_on(self) -> bool:
        """Whether the programme guide is on screen right now."""
        return (self._hold_files is not None
                and str(self._hold_label or "").startswith(self._EPG_HOLD))

    def _prewarm_guide(self) -> None:
        """Render one guide frame to a throwaway path at start-up, purely to
        fill the font and schedule caches.

        Never goes near the screen and never touches _epg_state — it exists so
        the operator's first press is a warm render rather than a cold one."""
        try:
            if self._stop.wait(20):        # let the cold tune-in finish first
                return
            from playout.epg import render_epg
            began = time.time()
            render_epg(_EPG_FRAME_DIR / "warm.bmp", on_air=self._number_shown())
            (_EPG_FRAME_DIR / "warm.bmp").unlink(missing_ok=True)
            logger.info("Guide caches warmed in %.0fms — first press will be quick",
                        (time.time() - began) * 1000)
            # The shelf too, when there is a recorder to have one. Its cassettes
            # are composited images and the first draw of each is the expensive
            # one, so this is the same bargain as the guide: a moment at startup
            # against a slow first press from the sofa.
            try:
                import vcr
                if vcr.enabled():
                    from playout.tape_shelf import render_shelf
                    began = time.time()
                    render_shelf(index=0)
                    logger.info("Tape shelf warmed in %.0fms",
                                (time.time() - began) * 1000)
            except Exception:  # noqa: BLE001
                logger.debug("Could not pre-warm the tape shelf", exc_info=True)
        except Exception:  # noqa: BLE001 — a cold first press is the only cost
            logger.debug("Could not pre-warm the guide", exc_info=True)

    def _archive_today(self) -> None:
        """Keep a dated copy of this channel's schedule, once a day.

        The other writer (auto_schedule) only fires when a day is REGENERATED,
        which leaves a hole: a station left running on a hand-built schedule
        would accumulate no history at all, and catch-up would have nothing to
        offer. This fills it from the side that always runs.

        Once per calendar day per channel — cheap enough to sit in the tune-in
        path, which is reached far more often than that."""
        try:
            import schedule_history, guide_config
            today = datetime.now().date()
            key = (self._channel_number, today)
            if getattr(self, "_archived_key", None) == key:
                return
            self._archived_key = key
            day = today.strftime("%A").lower()
            slots = self._scheduler.get_day_schedule(day) if self._scheduler else None
            if slots:
                schedule_history.record(self._channel_number, today, slots,
                                        guide_config.history_days())
        except Exception:  # noqa: BLE001 — history is never worth the picture
            logger.debug("Could not archive today's schedule", exc_info=True)

    def transport_state(self) -> dict:
        """What the playback keys have to act on, for the remotes to draw only
        the keys that do something. No mpv round trip: every open remote asks
        this every few seconds.

        transport: "tape", "catchup", "clip" (a Control Desk clip) or None.
        None for live television and for the holds nobody pauses: the guide,
        the shelf, teletext and other stills, the clock, the test card and the
        static between channels."""
        label = str(self._hold_label or "")
        guide, shelf = self.epg_on(), self.tapes_on()
        kind = None
        if self._hold_files is None or guide or shelf:
            pass
        elif self._hold_segments is not None:
            kind = "tape"
        elif getattr(self, "_hold_then", None) == "guide":
            kind = "catchup"        # only catch-up goes back to the guide
        elif (self._hold_freeze or label in ("Clock", "Test Card")
              or label.startswith(self._CHANNEL_HOLD_PREFIX)):
            pass
        else:
            kind = "clip"
        winding = (getattr(self, "_shuttle", 0) if kind == "tape"
                   else getattr(self, "_shelf_wind_rate", 0.0) if shelf else 0)
        st = self._catchup_now() if kind == "catchup" else None
        return {"transport": kind,
                # "locked" or "skippable" while catch-up is showing its adverts.
                "adverts": st["mode"] if st and st["ads"] else None,
                "paused": bool(kind and getattr(self, "_tape_paused", False)),
                "winding": bool(winding),
                # The guide came up over catch-up or a clip, which PLAY goes
                # back to (resume_previous).
                "resume": bool(guide and (getattr(self, "_pre_guide", None) or {})
                               .get("kind") == "hold")}

    def hold_transport(self, action: str) -> dict:
        """PLAY / PAUSE / STOP for whatever is HELD — catch-up, or any Control
        Desk clip. The companion to seek_relative, and restricted the same way
        and for the same reason: scheduled playout is positioned from the wall
        clock, so pausing live television would hold the picture while the
        schedule walked on without it and the programme would come back already
        over. A held clip has no such contract — it plays until you stop it.

        A TAPE is delegated to the deck's own keys rather than refused. The
        machine already has PLAY, PAUSE and STOP that know about counters,
        segment boundaries and winding, and a second set that did something
        subtly different would be the worse of the two outcomes: one button,
        one meaning, whichever transport happens to be threaded up.

        PAUSE is a toggle, like the button on a machine. PLAY is NOT — it means
        play, so it always clears the pause rather than putting one on."""
        action = str(action or "").strip().lower()
        if action not in ("play", "pause", "stop"):
            return {"status": "ignored", "reason": f"unknown transport action {action!r}"}
        if self._hold_segments is not None:
            # A tape is threaded — the deck owns these keys.
            if action == "pause":
                return self.tape_pause()
            if action == "stop":
                return self.tape_stop()
            return self.tape_shuttle(0)      # the deck's PLAY: wind rate zero
        # PLAY on the GUIDE means "carry on with what I was watching" — the
        # live schedule, or the catch-up programme at the point the guide
        # interrupted it. Closing the guide has always gone to the schedule
        # whichever it was, which threw away a half-watched programme.
        if action == "play" and self.epg_on():
            return self.resume_previous()
        if self._hold_files is None:
            return {"status": "ignored",
                    "reason": "only catch-up and Control Desk clips can be paused"}
        try:
            if action == "stop":
                # Back to wherever this hold was chosen from — the guide for
                # catch-up, the schedule otherwise. _finish_hold is the one
                # place that decision lives; see its docstring.
                then = getattr(self, "_hold_then", "schedule")
                logger.info("Transport: STOP (%s)", then)
                self._finish_hold(then if then != "loop" else "schedule")
                return {"status": "ok", "stopped": True}
            paused = (not bool(self.mpv.get("pause"))) if action == "pause" else False
            self.mpv.command("set_property", "pause", paused)
            self._tape_paused = paused      # for transport_state; hold() clears it
            logger.info("Transport: %s", "paused" if paused else "playing on")
            st = self._catchup_now()
            if st:
                self._catchup_bar(st, "pause" if paused else "play")
            return {"status": "ok", "paused": paused}
        except Exception:  # noqa: BLE001
            logger.exception("Could not %s the held clip", action)
            return {"error": f"Could not {action}"}

    def seek_relative(self, seconds: float) -> dict:
        """Skip forward or back through whatever is HELD — catch-up, or any
        Control Desk clip.

        Only while held, and that restriction is the point. Scheduled playout
        is positioned from the wall clock: the run loop works out where a slot
        should be and joins it there, and the next junction fires on a real
        time boundary. Seeking live would move the picture without moving any
        of that, so the programme would simply be cut off at its scheduled end
        having skipped the bit you jumped over. A held clip has no such
        contract — it plays until you stop it — so it is free to seek."""
        if self._hold_files is None:
            return {"status": "ignored",
                    "reason": "only catch-up and Control Desk clips can be skipped"}
        # A TAPE is wound, not skipped. No video recorder ever had a "+30
        # seconds" key, and here it would do real damage as well as being wrong:
        # a jump forward past the segment's out-point ends that recording early,
        # and a jump back past its in-point steps into the previous one — see
        # _play_tape_segments, which is watching those boundaries. The wind keys
        # are the tape's own transport and they know about them.
        if self._hold_segments is not None:
            logger.info("Skip refused: a tape is threaded up — wind it instead")
            return {"status": "ignored",
                    "reason": "a tape is wound, not skipped — use rewind or fast forward"}
        try:
            if getattr(self, "_hold_then", None) == "guide":
                st = self._catchup_now()
                return (self._catchup_seek(st, float(seconds)) if st else
                        {"status": "ignored", "reason": "the programme hasn't started yet"})
            pos = self.mpv.get("time-pos")
            dur = self.mpv.get("duration")
            if pos is None:
                return {"error": "Nothing playing"}
            target = max(0.0, float(pos) + float(seconds))
            if isinstance(dur, (int, float)) and dur > 0:
                target = min(target, float(dur) - 1.0)
            self.mpv.seek_abs(target)
            logger.info("Skip %+.0fs -> %.0fs", seconds, target)
            return {"status": "ok", "position": round(target, 1),
                    "duration": round(float(dur), 1) if isinstance(dur, (int, float)) else None}
        except Exception:  # noqa: BLE001
            logger.exception("Seek failed")
            return {"error": "Could not skip"}

    # Its own overlay id, clear of the DOG (0) and the channel OSD.
    _EPG_OVERLAY_ID = 5

    def _epg_overlay(self, img) -> bool:
        """Blit a rendered guide straight onto mpv's OSD.

        The guide used to be a FILE, loaded with loadfile on every keypress.
        Everything about that measured fast — render 70ms, mpv reporting the new
        path within 90ms — and yet the picture on the television still trailed
        the cursor by a press, because a decoded frame is not a presented one
        and mpv is in no hurry to redraw a still it is holding.

        An overlay is the mechanism for this: the same one the DOG and the
        channel number already use. No file to open, no decode, no playback
        state touched — the pixels change and that is all.

        Rendered at 720p and scaled to the OSD, which is what happens to the
        video on this station anyway (dwidth 1280 into a 1920 OSD), so the
        guide is exactly as sharp as the programmes around it."""
        try:
            # The OSD size is asked of mpv at most every 30 s, not twice per
            # keypress: two IPC round trips each press, on a busy player.
            _oc = getattr(self, "_osd_size_cache", None)
            if not _oc or time.monotonic() - _oc[2] > 30:
                _oc = (int(self.mpv.get("osd-width") or 1920),
                       int(self.mpv.get("osd-height") or 1080), time.monotonic())
                self._osd_size_cache = _oc
            sw, sh = _oc[0], _oc[1]
            if (img.width, img.height) != (sw, sh):
                from PIL import Image as _Img
                img = img.resize((sw, sh), _Img.BILINEAR)
            _EPG_FRAME_DIR.mkdir(parents=True, exist_ok=True)
            # PIL reorders the channels itself on the way out. Doing it by hand
            # with split()/merge() got the bands the wrong way round and put the
            # whole guide out in orange and brown.
            raw = self._overlay_bytes(
                _EPG_FRAME_DIR / "overlay.bgra",
                (img if img.mode == "RGBA" else img.convert("RGBA")).tobytes("raw", "BGRA"))
            self.mpv.command("overlay-add", self._EPG_OVERLAY_ID, 0, 0,
                             raw, 0, "bgra", sw, sh, sw * 4)
            return True
        except Exception:  # noqa: BLE001
            logger.exception("Guide overlay failed")
            return False

    def _epg_overlay_clear(self) -> None:
        try:
            self.mpv.command("overlay-remove", self._EPG_OVERLAY_ID)
        except Exception:  # noqa: BLE001
            pass

    def epg_select(self) -> dict:
        """OK on the guide: play whatever the cursor is on.

        Catch-up in the plain sense — the schedule already records the FILE
        behind every slot, so replaying something missed earlier is cutting to
        that file. Goes through queue_item, the same "cut to a Library file and
        hold" the Control Desk uses, so it interrupts immediately and Return to
        Schedule puts the channel back where it should be.

        A programme still to come has nothing to play, so it says so rather
        than silently doing nothing."""
        with self._epg_lock:
            st = getattr(self, "_epg_state", None) or {}
            f = st.get("focused")
        if not f:
            return {"error": "Nothing selected"}
        # ON NOW: go and watch it, do not start it again. Replaying a programme
        # from the beginning when it is half way through is never what OK
        # means on a guide — you pressed it to get to the thing, not to
        # restart it. On another channel that means tuning there; on this one
        # it just means getting the grid out of the way.
        if f.get("airing"):
            ch = f.get("channel")
            if ch is not None and not self._same_number(ch):
                logger.info("Guide: tuning to channel %s for %r (already on air)",
                            ch, f.get("title"))
                return self.switch_channel(int(ch))
            logger.info("Guide: %r is on now — closing the guide rather than "
                        "restarting it", f.get("title"))
            return self.return_to_schedule()

        if not f.get("ended"):
            # Still to come: a reminder, as a set-top box does. RECORD is
            # still the button for a tape timer.
            return self._epg_remind_press(f)

        # TAPE MODE: what has been on is watchable if and only if you taped it.
        # That is the entire feature, so it is checked before catch-up's own
        # rules and it deliberately does not fall through to them — a station in
        # tape mode that quietly played the file anyway would be a station with
        # catch-up and a red dot drawn on it.
        if f.get("tape_mode"):
            if f.get("tape_id"):
                logger.info("Guide: %r is on %s — playing from segment %s",
                            f.get("title"), f.get("tape_label"), f.get("tape_segment"))
                return self.play_tape(f["tape_id"], segment=int(f.get("tape_segment") or 0))
            if not f.get("ended"):
                return {"error": f"{f.get('title') or 'That'} hasn't been on yet — "
                                 f"press RECORD to set a timer"}
            return {"error": f"{f.get('title') or 'That'} was not recorded"}

        media = f.get("media")
        if not media:
            return {"error": f"No recording for {f.get('title') or 'that'}"}
        if not f.get("ended"):
            return {"error": f"{f.get('title') or 'That'} hasn't been on yet"}
        if f.get("ended"):
            try:
                import guide_config
                if not guide_config.catchup_enabled():
                    logger.info("Catch-up is switched off; not replaying %r", f.get("title"))
                    return {"status": "ignored", "reason": "catch-up is switched off"}
            except Exception:  # noqa: BLE001
                pass
        logger.info("Guide: playing %r from the guide (%s)", f.get("title"),
                    "catch-up" if f.get("ended") else "join in progress")
        # A station ident in front of it, where one has been designed, and back
        # to the guide when it finishes rather than round again — a programme
        # somebody chose to watch has an end, and replaying it is the one thing
        # they did not ask for.
        card = self._catchup_card_file(f.get("title"), f.get("start"), media,
                                       f.get("channel"))
        files = ([card] if card else []) + [media]
        if card:
            logger.info("Catch-up: ident card first, then %r", f.get("title"))
        return self.hold(files, label=f.get("title") or Path(media).stem,
                         then="guide", catchup={"channel": f.get("channel")})

    # How long a catch-up ident sits on screen when its template does not say.
    # Long enough to read a station name off, short enough that nobody waiting
    # for a programme they chose starts wondering what happened.
    # ------------------------------------------------------------------
    # Reminders: OK on a programme still to come, confirmed by a second OK.
    # A minute before it starts the box says so; at the start it offers to
    # switch over. See reminders.py for the store.
    # ------------------------------------------------------------------
    _REMINDER_OVERLAY_ID = 11       # above everything else (0, 2, 3, 5-10)
    _REMINDER_CONFIRM_SECS = 30.0
    _REMINDER_WARN_SECS = 60
    _REMINDER_SOON_SHOW_SECS = 15.0
    _REMINDER_START_SHOW_SECS = 30.0
    _REMINDER_LATE_SECS = 120       # past this after the start, drop it unshown

    def _epg_remind_press(self, f: dict) -> dict:
        """First OK asks (drawn over the guide); a second OK on the same
        programme within half a minute does it. Moving the cursor, or Back,
        withdraws the question."""
        key = (f.get("channel"), f.get("start"))
        c = getattr(self, "_epg_confirm", None)
        if c and c.get("key") == key and time.time() < c.get("until", 0):
            self._epg_confirm = None
            try:
                import reminders
                if c["mode"] == "cancel":
                    r = reminders.remove(f.get("channel"), f.get("start"))
                else:
                    r = reminders.add(f.get("channel"), f.get("start"), f.get("end"),
                                      f.get("title") or "")
            except Exception:  # noqa: BLE001
                logger.exception("Reminder could not be saved")
                r = {"error": "The reminder could not be saved"}
            self.show_epg()
            return r
        gen = getattr(self, "_epg_confirm_gen", 0) + 1
        self._epg_confirm_gen = gen
        self._epg_confirm = {"key": key, "gen": gen,
                             "mode": "cancel" if f.get("reminder") else "set",
                             "until": time.time() + self._REMINDER_CONFIRM_SECS}
        t = threading.Timer(self._REMINDER_CONFIRM_SECS + 0.5,
                            self._epg_confirm_expire, args=(gen,))
        t.daemon = True
        t.start()
        self.show_epg()
        return {"status": "confirm", "mode": self._epg_confirm["mode"],
                "title": f.get("title")}

    def _epg_confirm_expire(self, gen: int) -> None:
        c = getattr(self, "_epg_confirm", None)
        if c and c.get("gen") == gen:
            self._epg_confirm = None
            if self.epg_on():
                self.show_epg()

    def reminder_prompt_on(self) -> bool:
        """A reminder is on screen asking Switch or Cancel — what makes OK and
        Back mean those (see remote_actions._REMINDER_REMAP)."""
        p = getattr(self, "_reminder_prompt", None)
        return bool(p and p.get("buttons"))

    def _reminder_loop(self) -> None:
        """Every few seconds: warn a minute ahead, prompt at the start."""
        time.sleep(20)                    # off the cold tune-in
        while True:
            try:
                self._reminder_tick(datetime.now())
            except Exception:  # noqa: BLE001
                logger.exception("Reminder check failed")
            time.sleep(5)

    def _reminder_tick(self, now: datetime) -> None:
        import reminders
        for r in reminders.all_reminders(now):
            try:
                start = datetime.fromisoformat(r["start"])
            except (KeyError, TypeError, ValueError):
                continue
            lead = (start - now).total_seconds()
            ch, title = r.get("channel"), r.get("title") or ""
            if 0 < lead <= self._REMINDER_WARN_SECS and not r.get("warned"):
                reminders.mark_warned(ch, r["start"])
                if self.is_offair():
                    continue
                logger.info("Reminder: %r on channel %s starts in %ds", title, ch, int(lead))
                self._show_reminder("soon", r, start)
            elif lead <= 0:
                reminders.remove(ch, r["start"])
                if lead < -self._REMINDER_LATE_SECS:
                    logger.info("Reminder for %r dropped unshown — %ds late (box busy "
                                "or restarted)", title, int(-lead))
                elif self.is_offair():
                    logger.info("Reminder for %r not shown: the station is off air", title)
                else:
                    logger.info("Reminder: %r is starting on channel %s", title, ch)
                    self._show_reminder("start", r, start)

    def _show_reminder(self, mode: str, r: dict, start: datetime) -> None:
        ch = r.get("channel")
        media, end = "", None
        try:
            from playout import epg
            for p in epg.programmes_between(int(ch), start - timedelta(minutes=1),
                                            start + timedelta(minutes=1)) or []:
                if p.get("start") == start:
                    media, end = p.get("media") or "", p.get("end")
                    break
            if end is None and r.get("end"):
                end = datetime.fromisoformat(r["end"])
            import channels
            cname = (channels.get(int(ch)) or {}).get("name") or ""
        except Exception:  # noqa: BLE001
            cname = ""
        buttons = None
        if mode == "start":
            if not self._same_number(ch):
                buttons = [("OK", "Switch"), ("<", "Cancel")]
            elif self._hold_files is not None:
                # Same channel, but the guide or a catch-up is covering it.
                buttons = [("OK", "Watch"), ("<", "Cancel")]
        try:
            from playout import epg
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            img = epg.render_reminder_popup(mode, r.get("title") or "", cname,
                                            int(ch), start, end, media, sw, sh, buttons)
            raw = self._overlay_bytes("/tmp/tvstation-reminder.bgra",
                                      img.convert("RGBA").tobytes("raw", "BGRA"))
            self.mpv.command("overlay-add", self._REMINDER_OVERLAY_ID, 0, 0,
                             raw, 0, "bgra", sw, sh, sw * 4)
        except Exception:  # noqa: BLE001 — never let a pop-up cost the picture
            logger.exception("Reminder pop-up failed")
            return
        gen = getattr(self, "_reminder_gen", 0) + 1
        self._reminder_gen = gen
        self._reminder_prompt = {"channel": int(ch), "title": r.get("title"),
                                 "buttons": bool(buttons), "gen": gen}
        secs = self._REMINDER_START_SHOW_SECS if buttons else self._REMINDER_SOON_SHOW_SECS
        t = threading.Timer(secs, self._hide_reminder, args=(gen,))
        t.daemon = True
        t.start()

    def _hide_reminder(self, gen: Optional[int] = None) -> None:
        p = getattr(self, "_reminder_prompt", None)
        if gen is not None and (not p or p.get("gen") != gen):
            return
        self._reminder_prompt = None
        try:
            self.mpv.command("overlay-remove", self._REMINDER_OVERLAY_ID)
        except Exception:  # noqa: BLE001
            pass

    def reminder_answer(self, switch: bool) -> dict:
        """OK (switch over) or Back (cancel) on the "starting now" pop-up."""
        p = getattr(self, "_reminder_prompt", None)
        if not p:
            return {"status": "ignored", "reason": "no reminder on screen"}
        self._hide_reminder()
        if not switch:
            logger.info("Reminder: stayed put rather than watch %r", p.get("title"))
            return {"status": "cancelled"}
        if not self._same_number(p["channel"]):
            logger.info("Reminder: switching to channel %s for %r", p["channel"], p.get("title"))
            return self.switch_channel(p["channel"])
        logger.info("Reminder: back to the schedule for %r", p.get("title"))
        return self.return_to_schedule()

    _CATCHUP_CARD_SECONDS = 5.0

    def _catchup_card_file(self, title: Optional[str], start_iso: Optional[str],
                           media: Optional[str],
                           channel: Optional[int] = None) -> Optional[str]:
        """The ident that plays before a catch-up programme, if the operator has
        designed one.

        A Producer template tagged `catchup` — so it is designed in the Producer
        section like every other card on this station, with the station's own
        logo and fonts, rather than being a second card system with its own
        settings. No template tagged, no card: catch-up then behaves exactly as
        it did before, which is what makes this safe to add.

        `channel` is the channel the SELECTED PROGRAMME came from, not the one
        on air, and the whole render is scoped to it. The guide is a grid of
        every channel, so OK on it regularly means "play that channel's
        programme" while the television is tuned elsewhere — and reading the
        templates unscoped put the on-air station's ident in front of it.
        Reported 2026-08-13: catching up on a Channel B programme got the Channel A
        replay ident, on a channel that has no replay ident at all.
        """
        try:
            import producer
            import channels
            when = ""
            if start_iso:
                try:
                    when = datetime.fromisoformat(start_iso).strftime("%a %d %b, %H:%M")
                except (TypeError, ValueError):
                    when = ""
            # The poster, bounded — see _thumbnail_for — and only when the
            # designed card actually SHOWS one. The comment here used to claim
            # "a card that does not never pays for it" while the code fetched
            # one unconditionally, so every catch-up play paid a poster lookup
            # whatever was on the card. Measured cold on this box at 1538ms and
            # bounded at 4s, in front of a programme somebody has just chosen to
            # watch — reported 2026-08-13 as catch-up taking a couple of seconds
            # to start, and misread (by both of us) as the CARD re-rendering.
            # It is not: that render is cached and measures 4ms after the first.
            with channels.scoped(channel):
                poster = (self._thumbnail_for(media) or "") if producer.kind_wants_poster("catchup") else ""
                ctx = {"title": title or "", "time": when,
                       "subheading": f"Originally shown {when}" if when else "",
                       "image_path": poster}
                # BOUNDED here rather than left to the template: a card designed
                # with an indefinite hold (what a test card or a holder wants) would
                # otherwise sit for a full minute in front of a programme somebody
                # has just chosen to watch.
                m = producer.render_for_context("catchup", ctx, _RENDER_CACHE_DIR,
                                                hold_seconds=self._CATCHUP_CARD_SECONDS)
            return self._manifest_to_file(m) if m else None
        except Exception:  # noqa: BLE001 — never let a card cost the programme
            logger.exception("Could not build the catch-up ident")
            return None

    def show_epg(self, page: Optional[int] = None,
                 scroll_minutes: Optional[int] = None,
                 delta_page: int = 0, delta_scroll: int = 0,
                 delta_row: int = 0, delta_col: int = 0) -> dict:
        """Put the programme guide on screen, or move around it.

        Held as a frozen still, exactly like a teletext page — the same
        mechanism, because the requirement is the same: a picture that stays up
        until the viewer does something. Holding is also what interrupts
        whatever is playing, so this reaches the screen immediately rather than
        at the next junction.

        Absolute page/scroll when given, otherwise a delta from where the guide
        already is — so the remote can send "next page" without tracking state
        the engine already has.

        Serialised: every press arrives on its own thread, and the read-render-
        write below is not atomic without this."""
        if getattr(self, "_epg_confirm", None) and (delta_row or delta_col or delta_page
                                                     or delta_scroll or page is not None
                                                     or scroll_minutes is not None):
            back = delta_col < 0 and not (delta_row or delta_page or delta_scroll)
            self._epg_confirm = None
            if back:
                # Left is the question's Back: close it, leave the cursor be.
                with self._epg_lock:
                    return self._show_epg_locked(None, None, 0, 0, 0, 0)
        if delta_col and not (delta_row or delta_page or delta_scroll) \
                and page is None and scroll_minutes is None and self.epg_search_active():
            return self.epg_search_step(delta_col)
        if (delta_row or delta_page or delta_scroll or page is not None
                or scroll_minutes is not None) and getattr(self, "_epg_search", None):
            self._epg_search["until"] = 0              # any other move leaves the results
            self._search_box("", 0)
        with self._epg_lock:
            return self._show_epg_locked(page, scroll_minutes, delta_page,
                                         delta_scroll, delta_row, delta_col)

    def _show_epg_locked(self, page, scroll_minutes, delta_page, delta_scroll,
                         delta_row, delta_col) -> dict:
        blank = {"page": 0, "scroll": 0, "row": 0, "at": None}
        # Anything with an explicit page/scroll or a non-zero delta came from a
        # KEYPRESS. The ticker's own repaint passes none of those, so this
        # timestamp means "when the operator last touched it" and nothing else
        # — which is what _start_epg_ticker uses to decide whether the guide is
        # being read or has been left on.
        if page is not None or scroll_minutes is not None or delta_page or \
                delta_scroll or delta_row or delta_col:
            self._epg_last_input = time.time()
        st = getattr(self, "_epg_state", None) or blank
        opening = False
        if not self.epg_on():
            # A NAVIGATION press with the guide closed does nothing. Without
            # this an arrow key would summon the guide over whatever is
            # playing, which is not what a stray press on the sofa should do —
            # Guide opens the guide. Only an explicit open (absolute page or
            # scroll, i.e. toggle_epg) gets through.
            if (delta_page or delta_scroll or delta_row or delta_col) and \
                    page is None and scroll_minutes is None:
                return {"status": "ignored", "reason": "the guide is not on screen"}
            st = blank                            # a fresh open starts at now
            self._epg_confirm = None
            # toggle_epg opens with page=0, so only a LATER page overrides it.
            opening = not page
        from datetime import datetime as _dt
        new_page = st["page"] + delta_page if page is None else page
        new_scroll = st["scroll"] + delta_scroll * 30 if scroll_minutes is None else scroll_minutes
        new_row = st.get("row", 0) + delta_row
        new_at = st.get("at")

        # An explicit scroll RELEASES the cursor. The window follows the cursor
        # (see render_epg), so holding on to a cursor from the old window drags
        # the window straight back to it and the scroll appears to do nothing:
        # asking to go back eighteen hours landed on today, still on today's
        # programme. That is what put the operator on a Coast to Coast that had
        # not aired yet, and then on its neighbours. Clearing it lets the
        # renderer pick a programme inside the window actually asked for.
        if scroll_minutes is not None or delta_scroll:
            new_at = None

        # Left/right step by PROGRAMME, using the neighbours the last render
        # reported. The window then follows the cursor (see render_epg), rather
        # than the cursor being an index into whatever the window happens to
        # contain — which is what made "right" sometimes move the highlight and
        # sometimes slide the grid underneath it.
        # When there is no neighbour to step onto, the WINDOW moves instead —
        # and the cursor is released for the same reason as an explicit scroll
        # above, or it would pull the window straight back and nothing would
        # happen at all.
        if delta_col > 0:
            nxt = st.get("next")
            if nxt:
                new_at = nxt
            else:
                new_scroll += self._WINDOW_STEP        # nothing further in this row
                new_at = None
        elif delta_col < 0:
            prv = st.get("prev")
            if prv:
                new_at = prv
            else:
                new_scroll -= self._WINDOW_STEP        # back is where catch-up lives
                new_at = None

        # Up/down change channel, keeping the same point in TIME. Only page when
        # there is a page to go to — clamping a page that does not exist used to
        # drop the cursor back to the top row, so pressing down at the bottom
        # jumped to the top.
        rows_here = int(st.get("rows") or 1)
        pages_here = int(st.get("pages") or 1)
        if delta_row > 0 and st.get("row", 0) >= rows_here - 1:
            if new_page + 1 < pages_here:
                new_page += 1
                new_row = 0
            else:
                new_row = st.get("row", 0)        # already at the bottom
        elif delta_row < 0 and st.get("row", 0) <= 0:
            if new_page > 0:
                new_page -= 1
                new_row = 10 ** 6                 # clamped to the last row below
            else:
                new_row = 0
        try:
            from playout.epg import render_epg
            at = None
            if new_at:
                try:
                    at = _dt.fromisoformat(new_at)
                except Exception:  # noqa: BLE001
                    at = None
            # No file: straight to pixels and onto the OSD. See _epg_overlay
            # for why loading a frame per keypress could never keep up.
            info = render_epg(None, page=max(0, new_page), on_air=self._number_shown(),
                              scroll_minutes=new_scroll,
                              focus_row=max(0, new_row), focus_at=at,
                              confirm=(getattr(self, "_epg_confirm", None) or {}).get("mode"),
                              # A fresh open starts on the channel being
                              # watched, on what it has on now.
                              focus_channel=self._number_shown() if opening else None)
        except Exception:  # noqa: BLE001
            logger.exception("Guide build failed")
            return {"error": "Could not build the guide"}
        if not info:
            return {"error": "Nothing to show in the guide"}
        # One line per press saying what the cursor landed on. The guide's
        # faults have all been "the screen and the engine disagree", and
        # without this the only evidence is which programme wrongly started.
        _f = info.get("focused") or {}
        logger.info("Guide: cursor -> %r (%s) [row %d, window %s]",
                    (_f.get("title") or "-")[:48], (_f.get("start") or "")[11:16],
                    info["focus_row"], info["window_start"][5:16])
        self._epg_state = {"page": info["page"], "scroll": info["scroll_minutes"],
                           "row": info["focus_row"], "at": info.get("focus_at"),
                           "prev": info.get("focus_prev"), "next": info.get("focus_next"),
                           "rows": info["rows"], "pages": info["pages"],
                           "count": info["focus_count"],
                           "per_page": info.get("per_page"),
                           "focused": info.get("focused")}
        # The BACKDROP is held once, when the guide opens — a black still, so
        # the programme is off screen while you browse. Navigation after that
        # only repaints the overlay, which is why it keeps up: no loadfile, no
        # decode, no playback state touched.
        if not self.epg_on():
            # What was on BEFORE the guide took the screen, so PLAY can put it
            # back. Snapshotted here because this is the one moment it is still
            # true: the hold below replaces it.
            self._snapshot_before_guide()
            black = _ensure_blackout_clip(2.0)
            if black:
                self.hold([black], label=f"{self._EPG_HOLD} backdrop", freeze=True)
        # Any move on the guide closes an open INFO card (it is drawn into the
        # guide's own frame, so the new frame simply replaces it) and cancels a
        # card still waiting on its synopsis.
        self._epg_card_up = False
        self._epg_card_token = getattr(self, "_epg_card_token", 0) + 1
        img = info.pop("image", None)
        if img is not None:
            self._epg_last_image = img
            self._epg_overlay(img)
        # Keep it current for as long as it is on screen. Every repaint until
        # now came from a KEYPRESS, so a guide left up simply froze: the
        # operator left it on overnight and came back to the previous day's
        # listings, with the "now" marker hours out of date (2026-11-19).
        self._start_epg_ticker()
        # Start looking up whatever the cursor has landed on, so INFO on it is
        # instant. Background, deduplicated, most-recent-first — see synopsis.py.
        try:
            _ff = info.get("focused") or {}
            if _ff.get("media") or _ff.get("title"):
                import synopsis
                synopsis.prefetch(_ff.get("media"), _ff.get("title"))
        except Exception:  # noqa: BLE001
            pass
        return {"status": "ok", **info}

    # How long INFO waits for a synopsis that isn't known yet before drawing the
    # card anyway ("Looking up a synopsis…") and filling it in when it lands.
    _EPG_CARD_WAIT = 2.5

    # How often a guide left on screen redraws itself. A minute is the finest
    # the display can show (listings are HH:MM), and the repaint is the same
    # overlay blit navigation already does — no loadfile, no decode.
    _EPG_TICK_SECONDS = 60.0
    # How long a guide must sit untouched before the ticker re-anchors it to
    # now instead of merely repainting it. Long enough that someone reading
    # down the listings is never yanked back to the present; short enough that
    # a guide left on overnight is current again well before anyone returns.
    _EPG_REANCHOR_IDLE_SECONDS = 300.0

    def _start_epg_ticker(self) -> None:
        """Redraw the guide once a minute while it is on screen.

        Re-entrant: every keypress calls this, and a ticker already running is
        left alone rather than restarted, so holding a direction key cannot
        spawn a thread per press.

        The redraw keeps the operator's PAGE and SCROLL exactly as they are and
        re-renders against the clock — so the live window advances, the "now"
        marker moves, and a day boundary brings the new day's listings in. It
        never moves the cursor, because the one thing worse than a stale guide
        is one that reshuffles under your thumb as you are about to press OK.
        """
        t = getattr(self, "_epg_ticker", None)
        if t is not None and t.is_alive():
            return

        def loop():
            while not self._stop.wait(self._EPG_TICK_SECONDS):
                if not self.epg_on():
                    return                      # guide closed — this thread is done
                try:
                    # A plain repaint does NOT advance the guide. The window
                    # follows the CURSOR (see epg.render_epg: "the cursor is a
                    # programme, not a grid position"), so preserving the
                    # cursor preserves the window with it — measured
                    # 2026-11-23, a guide left up all night repainted once a
                    # minute for seventeen hours and still read
                    # "[window 11-22T13:00]", which is the very staleness this
                    # ticker was added to cure.
                    #
                    # So an IDLE guide is re-anchored to now (page 0, scroll 0
                    # — what a fresh open does), while one the operator is
                    # actively working is only repainted. Re-anchoring under
                    # someone's thumb would move the cursor as they went to
                    # press OK; leaving a forgotten guide on yesterday is the
                    # fault being fixed. The idle test separates the two.
                    idle = time.time() - getattr(self, "_epg_last_input", 0.0)
                    with self._epg_lock:
                        if not self.epg_on():
                            return
                        if idle >= self._EPG_REANCHOR_IDLE_SECONDS:
                            # A re-anchor is an explicit open (page 0, scroll
                            # 0), which _show_epg_locked records as operator
                            # input. Put the stamp back afterwards: if the
                            # ticker counted as a press, an abandoned guide
                            # would look freshly-touched and advance only once
                            # every idle period instead of once a minute.
                            stamp = getattr(self, "_epg_last_input", 0.0)
                            self._show_epg_locked(0, 0, 0, 0, 0, 0)
                            self._epg_last_input = stamp
                        else:
                            self._show_epg_locked(None, None, 0, 0, 0, 0)
                except Exception:  # noqa: BLE001 — a failed repaint must not
                    # take the guide down; the previous frame stays on screen
                    # and the next tick tries again.
                    logger.debug("Guide refresh failed", exc_info=True)

        self._epg_ticker = threading.Thread(target=loop, daemon=True, name="epg-ticker")
        self._epg_ticker.start()

    _SEARCH_OSD_ID = 9          # above the guide (5) and the volume bar (7)

    def _say(self, text: str, ms: int = 3500, hint: str = "") -> None:
        """A message box ABOVE the guide. mpv's show-text sits underneath
        overlay-add pictures, and the guide is one, so text shown that way
        was hidden whenever the guide was up (2026-12-02)."""
        self._search_box(text, ms / 1000.0, hint)

    def _search_box(self, text: str, seconds: float = 4.0, hint: str = "") -> None:
        try:
            self._search_box_gen = gen = getattr(self, "_search_box_gen", 0) + 1
            if not text:
                self.mpv.command("overlay-remove", self._SEARCH_OSD_ID)
                return
            from PIL import Image, ImageDraw, ImageFont
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            scale = sh / 1080.0
            try:
                font = ImageFont.truetype("fonts/clearfacegothic-bold.ttf", max(14, int(40 * scale)))
            except Exception:  # noqa: BLE001
                font = ImageFont.load_default()
            try:
                hfont = ImageFont.truetype("fonts/clearfacegothic-bold.ttf", max(11, int(26 * scale)))
            except Exception:  # noqa: BLE001
                hfont = font
            pad = int(18 * scale)
            gap = int(10 * scale)
            probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
            l, t, r, b = probe.textbbox((0, 0), text, font=font)
            hl = ht = hr = hb = 0
            if hint:
                hl, ht, hr, hb = probe.textbbox((0, 0), hint, font=hfont)
            w = min(sw - 2 * pad, max(r - l, hr - hl) + 2 * pad)
            h = (b - t) + 2 * pad + ((hb - ht) + gap if hint else 0)
            img = Image.new("RGBA", (w, h), (12, 18, 40, 235))
            d = ImageDraw.Draw(img)
            d.rectangle([0, 0, w - 1, h - 1], outline=(255, 214, 0, 255), width=max(2, int(3 * scale)))
            d.text((pad - l, pad - t), text, font=font, fill=(255, 255, 255, 255))
            if hint:
                d.text((pad - hl, pad + (b - t) + gap - ht), hint, font=hfont, fill=(255, 214, 0, 255))
            b_, g_, r_, a_ = img.split()[2], img.split()[1], img.split()[0], img.split()[3]
            data = Image.merge("RGBA", (b_, g_, r_, a_)).tobytes()
            raw = self._overlay_bytes("/tmp/tvstation-search.bgra", data)
            x = max(0, (sw - w) // 2)
            y = int(sh * 0.06)
            self.mpv.command("overlay-add", self._SEARCH_OSD_ID, x, y, raw, 0, "bgra", w, h, w * 4)

            def _expire():
                if getattr(self, "_search_box_gen", 0) == gen:
                    try:
                        self.mpv.command("overlay-remove", self._SEARCH_OSD_ID)
                    except Exception:  # noqa: BLE001
                        pass
            t_ = threading.Timer(seconds, _expire)
            t_.daemon = True
            t_.start()
        except Exception:  # noqa: BLE001
            logger.debug("Could not draw the search box", exc_info=True)

    _SEARCH_RESULTS_SECONDS = 10.0

    def epg_search(self, query: str) -> dict:
        """Find a programme by name and put the guide's cursor on it.

        Searches every channel's listings from now to a week ahead for a title
        containing `query` (any case), opens the guide if it is not up, and
        moves the cursor onto the earliest match — the same highlight the
        arrow keys move, so OK / INFO / RECORD then act on it as usual.
        Searching the same words again steps on to the next match. For the
        next _SEARCH_RESULTS_SECONDS after a search LEFT/RIGHT step through
        the matches instead of along the row (see epg_search_step); any other
        key, or the time running out, puts the arrows back. (2026-12-02)"""
        q = (query or "").strip().lower()
        if not q:
            return {"error": "Type part of a programme name"}
        from datetime import datetime as _dt, timedelta as _td
        from playout.epg import _channel_rows, _on_number, _scroll_back_limit
        now = _dt.now()
        # Back as far as catch-up keeps programmes, forward a week. The past
        # ones are there to be WATCHED (OK plays them from catch-up).
        try:
            back = _td(minutes=int(_scroll_back_limit()))
        except Exception:  # noqa: BLE001
            back = _td(days=-7)
        hits = []
        for idx, ch in enumerate(_channel_rows()):
            try:
                progs = _on_number(ch["number"], now + back, now + _td(days=7))
            except Exception:  # noqa: BLE001
                continue
            for pr in progs:
                if q in (pr.get("title") or "").lower():
                    hits.append((pr["start"], idx, pr.get("title") or "", ch.get("name") or "",
                                 pr["end"] <= now))
        if not hits:
            self._epg_search = None
            self._say(f"Nothing matching {query.strip()!r} in the guide")
            return {"status": "none", "message": f"Nothing matching \u201c{query.strip()}\u201d in the guide"}
        hits.sort(key=lambda h: (h[0], h[1]))
        prev = getattr(self, "_epg_search", None) or {}
        # Start on the next showing (or what is on now); LEFT goes back into
        # catch-up from there. Nothing still to come: start on the latest.
        i = next((k for k, h in enumerate(hits) if not h[4]), len(hits) - 1)
        if prev.get("q") == q and self.epg_on() and prev.get("hits"):
            i = (prev.get("i", -1) + 1) % len(hits)
        self._epg_search = {"q": q, "hits": hits, "i": i}
        return self._epg_search_show(i)

    def epg_search_active(self) -> bool:
        st = getattr(self, "_epg_search", None) or {}
        return bool(st.get("hits")) and time.time() < st.get("until", 0) and self.epg_on()

    def epg_search_step(self, delta: int) -> dict:
        """LEFT/RIGHT while search results are up: previous / next match."""
        st = getattr(self, "_epg_search", None) or {}
        hits = st.get("hits") or []
        if not hits:
            return {"status": "none"}
        st["i"] = (st.get("i", 0) + (1 if delta > 0 else -1)) % len(hits)
        return self._epg_search_show(st["i"])

    def _epg_search_show(self, i: int) -> dict:
        from datetime import datetime as _dt
        st = self._epg_search
        start, idx, title, chname, past = st["hits"][i]
        with self._epg_lock:
            if not self.epg_on():
                self._show_epg_locked(0, 0, 0, 0, 0, 0)        # open it at now
            es = getattr(self, "_epg_state", None) or {}
            per = int(es.get("per_page") or es.get("rows") or 1) or 1
            page, row = divmod(idx, per)
            es.update(page=page, row=row, at=start.isoformat())
            self._epg_state = es
            res = self._show_epg_locked(page, None, 0, 0, 0, 0)
        if isinstance(res, dict) and res.get("error"):
            return res
        st["until"] = time.time() + self._SEARCH_RESULTS_SECONDS
        n = len(st["hits"])
        when = start.strftime("%H:%M") if start.date() == _dt.now().date() else start.strftime("%a %H:%M")
        if past:
            when = f"{when}  \u00b7  catch-up"
        _n = _dt.now()
        if past:
            ok = "OK  watch from catch-up"
        elif start <= _n:
            ok = "OK  watch now"
        else:
            ok = "not on yet"
        hint = "   \u00b7   ".join((["Left / Right  more results"] if len(st["hits"]) > 1 else [])
                                + [ok, "Up / Down  back to the guide"])
        nav = f"   ({i + 1} of {n})" if n > 1 else ""
        self._say(f"{title}  \u00b7  {chname} {when}{nav}", self._SEARCH_RESULTS_SECONDS * 1000, hint)
        logger.info("Guide search %r -> %r on %s at %s (%d of %d)", st["q"], title, chname, when, i + 1, n)
        return {"status": "found", "title": title, "channel": chname, "when": when,
                "match": i + 1, "of": n}

    def epg_info(self) -> dict:
        """INFO on the guide: the highlighted programme in full — when, which
        episode, what kind of thing, and a proper synopsis. A toggle: INFO
        again (or any move) goes back to the grid. Off the guide, INFO is the
        ordinary now-showing banner. Asked for 2026-11-16."""
        if not self.epg_on():
            return self.show_info()
        with self._epg_lock:
            base = getattr(self, "_epg_last_image", None)
            if getattr(self, "_epg_card_up", False):
                self._epg_card_up = False
                self._epg_card_token = getattr(self, "_epg_card_token", 0) + 1
                if base is not None:
                    self._epg_overlay(base)
                return {"status": "hidden"}
            f = dict((getattr(self, "_epg_state", None) or {}).get("focused") or {})
            if not f or base is None:
                return {"error": "Nothing selected"}
            self._epg_card_token = token = getattr(self, "_epg_card_token", 0) + 1
        import synopsis
        details = synopsis.describe(f.get("media"), f.get("title"))
        entry = synopsis.lookup(details, deadline=self._EPG_CARD_WAIT)
        shown = self._draw_epg_card(token, f, details, entry)
        if shown and entry is None:
            def _later():
                e2 = synopsis.lookup(details, deadline=20.0)
                self._draw_epg_card(token, f, details,
                                    e2 if e2 is not None else {"text": "", "error": True})
            threading.Thread(target=_later, daemon=True, name="epg-card-synopsis").start()
        return {"status": "shown" if shown else "ignored", "title": f.get("title")}

    def _draw_epg_card(self, token: int, f: dict, details: dict,
                       entry: Optional[dict]) -> bool:
        from playout import epg
        cname = ""
        try:
            if f.get("channel") is not None:
                import channels
                cname = (channels.get(int(f["channel"])) or {}).get("name") or ""
        except Exception:  # noqa: BLE001
            cname = ""
        with self._epg_lock:
            if token != getattr(self, "_epg_card_token", 0) or not self.epg_on():
                return False
            img = epg.render_programme_card(getattr(self, "_epg_last_image", None),
                                            f, details, entry, cname)
            if img is None:
                return False
            self._epg_overlay(img)
            self._epg_card_up = True
        logger.info("Guide: INFO on %r (%s)", f.get("title"),
                    "looking it up" if entry is None
                    else ((entry or {}).get("source") or "no synopsis"))
        return True

    # A second Guide press within this of the first is treated as impatience,
    # not as "close it". The guide takes a moment to reach the screen, so the
    # natural response to seeing nothing happen is to press again — which on a
    # toggle puts it away, and the third press brings it back. Reported exactly
    # that way ("it took three presses before anything moved"), twice. Long
    # enough to cover the open, far short of a deliberate close.
    _EPG_REOPEN_GRACE = 1.5

    def toggle_epg(self) -> dict:
        """The Guide button: up on the first press, back to the picture on the
        next — the same toggle the Text button does, and for the same reason."""
        if self.epg_on():
            if time.time() - getattr(self, "_epg_opened_at", 0) < self._EPG_REOPEN_GRACE:
                logger.info("Guide pressed again while it was still appearing — "
                            "ignoring rather than closing it")
                return {"status": "ignored", "reason": "the guide is still opening"}
            return self.return_to_schedule()
        try:
            import guide_config
            if not guide_config.enabled():
                logger.info("Guide pressed but the guide is switched off in settings")
                return {"status": "ignored", "reason": "the guide is switched off"}
        except Exception:  # noqa: BLE001 — a missing config means the default, on
            pass
        self._epg_opened_at = time.time()
        return self.show_epg(page=0, scroll_minutes=0)

    # ----------------------------------------------------------------- tape mode
    # The shelf's hold label. Its own prefix like the guide's, so each screen
    # can tell whether IT is the one up — the number keys, the arrows and the
    # OK key all mean different things depending on the answer.
    _TAPES_HOLD = "Tapes"
    # A PLAYING tape is labelled separately from the shelf, and the difference
    # is load-bearing: tapes_on() drives the remote's key remap, so when a tape
    # playing was labelled "Tapes: TAPE 002" the engine reported the shelf as
    # being on screen for the whole programme — and every arrow key spent that
    # time moving a cursor on a shelf nobody could see, with OK restarting the
    # tape instead of doing its ordinary job. Found by watching the operator use
    # it on air, which is the only way it would ever have been found.
    _TAPE_PLAY_HOLD = "Tape"

    def tapes_on(self) -> bool:
        """Whether the tape SHELF is on screen right now — not whether a tape
        is playing, which is `_tape_playing`."""
        lab = str(self._hold_label or "")
        return (self._hold_files is not None
                and lab.startswith(self._TAPES_HOLD)
                and not lab.startswith(f"{self._TAPE_PLAY_HOLD}:"))

    def _tape_look_apply(self, speed: str) -> bool:
        """Put the tape look on the picture, GPU-side.

        mpv's shaders are a settable list at runtime, which is the whole reason
        tape mode is affordable: the look costs one shader pass and no
        re-encoding, so a "recording" stays a reference to the original file
        rather than a second copy of it — hours of ffmpeg on this Pi, per tape.

        The channel's own picture look stays on over it (MpvIPC.look_apply): the
        tape is being watched on that set.
        """
        path = Path(f"shaders/vhs_{str(speed or 'sp').lower()}.glsl")
        if not path.exists():
            logger.warning("No tape shader for %s — playing it clean", speed)
            return False
        self.mpv.tape_shader = str(path.resolve())
        self.mpv.look_apply()
        logger.info("Tape look: %s", path.name)
        return True

    def _tape_look_clear(self) -> None:
        """Back to broadcast."""
        if self.mpv.tape_shader:
            self.mpv.tape_shader = None
            self.mpv.look_apply()

    # ---------------------------------------------------------- the counter
    # A tape's position is ONE NUMBER: seconds from the start of the tape, the
    # counter reading. Which recording to thread up and where in that file to
    # come in are arithmetic on it (_tape_seek_point); so is the bar on the
    # shelf and so is what the on-screen counter says. The number itself lives
    # in the library (vcr.set_position), not in the engine, so a tape is where
    # you left it after a restart — which on this station is a great deal more
    # often than a video recorder was ever switched off.
    _TAPE_OSD_OVERLAY_ID = 6          # clear of the DOG (0), aston (2), guide (5)
    _TAPE_OSD_SECONDS = 4.0
    # How often a playing tape writes its position through. Often enough that a
    # power cut costs you seconds, rarely enough that it is not a write per
    # frame; leaving the tape always saves exactly, so this is only the crash
    # case.
    _TAPE_SAVE_SECONDS = 20.0

    @staticmethod
    def _tape_seek_point(segments: List[dict], counter: float) -> Tuple[int, float]:
        """(which segment, where in ITS FILE) for a counter reading.

        A segment is a window onto a file — `offset` in, `seconds` long — so
        the file position is the segment's own in-point plus however far into
        that segment the counter has got."""
        left = max(0.0, float(counter or 0.0))
        for i, s in enumerate(segments):
            secs = max(0.0, float(s.get("seconds") or 0.0))
            if left < secs or i == len(segments) - 1:
                return i, max(0.0, float(s.get("offset") or 0.0)) + min(left, secs)
            left -= secs
        return 0, 0.0

    @staticmethod
    def _tape_counter_at(segments: List[dict], index: int, file_pos: float) -> float:
        """The counter reading for a position in segment `index`'s file — the
        inverse of _tape_seek_point."""
        if not segments:
            return 0.0
        i = max(0, min(int(index), len(segments) - 1))
        before = sum(max(0.0, float(s.get("seconds") or 0.0)) for s in segments[:i])
        seg = segments[i]
        within = float(file_pos or 0.0) - max(0.0, float(seg.get("offset") or 0.0))
        return max(0.0, before + max(0.0, min(within, float(seg.get("seconds") or 0.0))))

    def _tape_length(self) -> float:
        """How long the tape on screen runs, end to end."""
        return sum(max(0.0, float(s.get("seconds") or 0.0))
                   for s in (self._hold_segments or []))

    def _tape_position_live(self) -> Optional[float]:
        """Where the playing tape is right now, from mpv's own clock. None when
        no tape is threaded up or mpv has not opened the file yet."""
        segs = self._hold_segments
        if not segs:
            return None
        try:
            pos = self.mpv.get("time-pos")
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(pos, (int, float)):
            return None
        return self._tape_counter_at(segs, int(getattr(self, "_tape_segment", 0) or 0),
                                     float(pos))

    def _tape_save_position(self, tape_id: Optional[str], counter: float) -> None:
        """Write a counter reading through to the library. Never raises — a tape
        that cannot record where it stopped is still a tape you can watch."""
        if not tape_id:
            return
        try:
            import vcr
            vcr.set_position(tape_id, counter)
        except Exception:  # noqa: BLE001
            logger.debug("Could not save the tape position", exc_info=True)

    def _tape_remember_position(self, counter: Optional[float] = None) -> None:
        """Leave the PLAYING tape standing where it is. Called on the way out of
        a tape by every route — stop, the guide, a channel change — because
        which button took the screen is not something the shelf should care
        about."""
        playing = getattr(self, "_tape_playing", None) or {}
        if not playing.get("id"):
            return
        pos = counter
        if pos is None:
            # mpv's clock describes WHATEVER IS LOADED, and by the time this
            # runs the player may already be on something else — the guide's
            # backdrop, the schedule rejoining a film. Trusting it then records
            # that other file's position against this tape: reported
            # 2026-08-12, a tape standing at 0:42:43 came back reading 0:00:22,
            # which was a few seconds into what took the screen from it.
            #
            # So only believe the live clock while the tape's own file is still
            # the one loaded. Otherwise fall back to _tape_counter — the
            # reading the segment loop kept while the tape WAS on screen, which
            # is the last one that described this tape.
            expected = None
            segs = self._hold_segments or []
            i = int(getattr(self, "_tape_segment", 0) or 0)
            if 0 <= i < len(segs):
                expected = segs[i].get("media")
            on_screen = getattr(self.mpv, "last_file", None)
            same = bool(expected and on_screen
                        and os.path.abspath(expected) == on_screen)
            pos = self._tape_position_live() if same else getattr(self, "_tape_counter", None)
            if not same:
                logger.info("Tape: %s is no longer the file on screen — using the "
                            "counter this tape last kept rather than mpv's clock",
                            Path(expected).name if expected else "?")
        if pos is None:
            return
        self._tape_save_position(playing["id"], pos)
        logger.info("Tape: %s left standing at %s", playing.get("label") or "?",
                    _counter_reading(pos))

    def _tape_unpause(self) -> None:
        """Take the deck off pause. See hold() for why this is not optional."""
        try:
            if self.mpv.get("pause"):
                self.mpv.command("set_property", "pause", False)
        except Exception:  # noqa: BLE001
            pass
        self._tape_paused = False

    def _tape_osd(self, state: str, counter: Optional[float] = None,
                  rate: float = 0.0) -> None:
        """Put the counter on screen for a few seconds.

        A real machine kept the counter on its front panel and put it on the
        television only when you pressed something, so that is what this does:
        it goes up on a deck key and comes off again, rather than sitting over
        the programme. Its own small overlay in the corner, not a full-screen
        one like the guide — a wind repaints this several times a second."""
        try:
            from playout.tape_shelf import render_counter
            from PIL import Image as _Img
            pos = counter if counter is not None else (self._tape_position_live() or 0.0)
            label = (getattr(self, "_tape_playing", None) or {}).get("label")
            img = render_counter(state, pos, self._tape_length(), label=label, rate=rate)
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            scale = max(0.5, sh / 720.0)
            if abs(scale - 1.0) > 0.01:
                img = img.resize((int(img.width * scale), int(img.height * scale)),
                                 _Img.BILINEAR)
            _EPG_FRAME_DIR.mkdir(parents=True, exist_ok=True)
            raw = self._overlay_bytes(_EPG_FRAME_DIR / "counter.bgra",
                                      img.convert("RGBA").tobytes("raw", "BGRA"))
            margin = int(sh * 0.06)
            self.mpv.command("overlay-add", self._TAPE_OSD_OVERLAY_ID,
                             margin, sh - img.height - margin,
                             raw, 0, "bgra", img.width, img.height, img.width * 4)
            self._tape_osd_gen = gen = getattr(self, "_tape_osd_gen", 0) + 1
            # Off again by itself. Generation-checked, so the timer armed by an
            # earlier press cannot take down the display a later one put up.
            t = threading.Timer(self._TAPE_OSD_SECONDS, self._tape_osd_expire, args=(gen,))
            t.daemon = True
            t.start()
        except Exception:  # noqa: BLE001 — the counter must never cost the picture
            logger.debug("Could not draw the tape counter", exc_info=True)

    def _deck_note(self, heading: str, detail: str = "", sub: str = "",
                   accent: bool = False, seconds: Optional[float] = None) -> None:
        """Put a line from the DECK on screen for a few seconds — the record
        speed, a code being keyed in. Shares the counter's overlay so only one
        of them is ever up: they are the same machine talking."""
        try:
            from playout.tape_shelf import render_deck_note
            from PIL import Image as _Img
            img = render_deck_note(heading, detail, sub, accent=accent)
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            scale = max(0.5, sh / 720.0)
            if abs(scale - 1.0) > 0.01:
                img = img.resize((int(img.width * scale), int(img.height * scale)),
                                 _Img.BILINEAR)
            _EPG_FRAME_DIR.mkdir(parents=True, exist_ok=True)
            raw = self._overlay_bytes(_EPG_FRAME_DIR / "decknote.bgra",
                                      img.convert("RGBA").tobytes("raw", "BGRA"))
            margin = int(sh * 0.06)
            self.mpv.command("overlay-add", self._TAPE_OSD_OVERLAY_ID,
                             margin, sh - img.height - margin,
                             raw, 0, "bgra", img.width, img.height, img.width * 4)
            self._tape_osd_gen = gen = getattr(self, "_tape_osd_gen", 0) + 1
            t = threading.Timer(seconds if seconds is not None else self._TAPE_OSD_SECONDS,
                                self._tape_osd_expire, args=(gen,))
            t.daemon = True
            t.start()
        except Exception:  # noqa: BLE001
            logger.debug("Could not draw the deck note", exc_info=True)

    # ------------------------------------------------------- the record speed
    def tape_speed_cycle(self, speed: Optional[str] = None) -> dict:
        """SP -> LP -> EP, from the remote.

        A machine set its recording speed on the DECK, before you set the
        timer — the speed was a property of the deck that evening, not of each
        booking. So this changes what the next timer will record at, exactly
        like turning the switch on the front, and says so on screen because
        there is no front panel to read.
        """
        try:
            import vcr
        except Exception:  # noqa: BLE001
            return {"error": "The recorder is unavailable"}
        if not vcr.enabled():
            return {"status": "ignored", "reason": "tape mode is switched off"}
        cfg = vcr.load_config()
        cur = cfg.get("default_speed") or "SP"
        if speed and str(speed).upper() in vcr.SPEEDS:
            nxt = str(speed).upper()
        else:
            order = list(vcr.SPEEDS)
            nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
        vcr.save_config({"default_speed": nxt})
        mins = vcr.load_config()["tape_minutes"].get(nxt) or 0
        hours = mins / 60.0
        logger.info("VCR: record speed %s -> %s (%s on a tape)", cur, nxt,
                    f"{hours:.0f} hours" if hours == int(hours) else f"{hours:.1f} hours")
        self._deck_note("REC SPEED", nxt,
                        f"{hours:.0f} hours on a tape" if hours else "")
        return {"status": "ok", "speed": nxt, "tape_minutes": mins}

    # --------------------------------------------------------- Plus+ code entry
    # How long a half-typed code waits for the next digit before giving up. The
    # same three seconds the number keys use everywhere else on this remote.
    _PLUS_ENTRY_TIMEOUT = 8.0
    _PLUS_CODE_DIGITS = 6

    def plus_entry_on(self) -> bool:
        return getattr(self, "_plus_entry", None) is not None

    def plus_entry_start(self) -> dict:
        """Start keying in a Plus+ code, the way you did on the machine: press
        the button, type the number off the listing, and it sets the timer.

        The digits are shown as they are typed — this is the one place on the
        television where the viewer has to know what they have entered so far,
        and a code half typed with no feedback is how you end up recording
        something else."""
        try:
            import vcr
            if not vcr.enabled():
                return {"status": "ignored", "reason": "tape mode is switched off"}
        except Exception:  # noqa: BLE001
            return {"error": "The recorder is unavailable"}
        self._plus_entry = ""
        self._plus_entry_at = time.time()
        logger.info("PLUS+: waiting for a code")
        self._plus_note()
        return {"status": "ok", "entry": ""}

    def plus_entry_cancel(self) -> dict:
        self._plus_entry = None
        self._tape_osd_clear()
        logger.info("PLUS+: cancelled")
        return {"status": "ok"}

    def _plus_note(self, message: str = "") -> None:
        """The code as it stands, with the digits still to come as dashes."""
        typed = getattr(self, "_plus_entry", "") or ""
        shown = " ".join(list(typed) + ["_"] * (self._PLUS_CODE_DIGITS - len(typed)))
        self._deck_note("PLUS+ CODE", shown,
                        message or "key in the code from the listing",
                        seconds=self._PLUS_ENTRY_TIMEOUT)

    def plus_entry_digit(self, digit: str) -> dict:
        """One key of a Plus+ code. Sets the timer on the last digit."""
        if not self.plus_entry_on():
            return {"status": "ignored", "reason": "not keying in a code"}
        if time.time() - getattr(self, "_plus_entry_at", 0) > self._PLUS_ENTRY_TIMEOUT:
            # Left half-typed. Start again from this key rather than bolting it
            # onto a number from a minute ago.
            self._plus_entry = ""
        self._plus_entry_at = time.time()
        d = str(digit or "").strip()
        if not d.isdigit():
            return {"status": "ignored", "reason": "not a digit"}
        self._plus_entry = (self._plus_entry or "") + d[0]
        if len(self._plus_entry) < self._PLUS_CODE_DIGITS:
            self._plus_note()
            return {"status": "ok", "entry": self._plus_entry}
        return self._plus_entry_submit()

    def _plus_entry_submit(self) -> dict:
        code = self._plus_entry or ""
        self._plus_entry = None
        try:
            import vcr
            found = vcr.resolve_code(code)
        except Exception:  # noqa: BLE001
            logger.exception("PLUS+ %s could not be resolved", code)
            self._deck_note("PLUS+ CODE", code, "the recorder is unavailable",
                            accent=True)
            return {"error": "The recorder is unavailable"}
        if not found:
            logger.info("PLUS+ %s matches nothing in the listings", code)
            self._deck_note("PLUS+ CODE", code, "no programme with that code",
                            accent=True)
            return {"error": f"No programme has the code {code}"}
        r = vcr.set_timer(found["channel"], found["start"], found["end"],
                          title=found.get("title"))
        if r.get("error"):
            logger.info("PLUS+ %s -> %r, but the timer was refused: %s", code,
                        found.get("title"), r["error"])
            self._deck_note("PLUS+ CODE", code, r["error"], accent=True)
            return r
        when = found["start"].strftime("%a %H:%M")
        logger.info("PLUS+ %s -> timer set for %r (%s)", code, found.get("title"), when)
        self._deck_note("TIMER SET", found.get("title") or "Programme",
                        f"{when}  ·  {vcr.load_config()['default_speed']}")
        # The guide, if it is up, should show the red dot immediately.
        if self.epg_on():
            self.show_epg()
        return {"status": "ok", "code": code, "timer": r.get("timer")}

    def _tape_osd_expire(self, gen: int) -> None:
        if getattr(self, "_tape_osd_gen", 0) == gen:
            self._tape_osd_clear()

    def _tape_osd_clear(self) -> None:
        self._tape_osd_gen = getattr(self, "_tape_osd_gen", 0) + 1
        try:
            self.mpv.command("overlay-remove", self._TAPE_OSD_OVERLAY_ID)
        except Exception:  # noqa: BLE001
            pass

    def play_tape(self, tape_id: Optional[str] = None,
                  segment: Optional[int] = None,
                  counter: Optional[float] = None) -> dict:
        """Thread up a tape and play it.

        Everything about playback is the ordinary Control Desk hold — which is
        what makes a tape interruptible by the guide, a channel change, Return
        to Schedule and everything else that already knows how to take the
        screen. What is different is the in/out points (see _play_tape_segments)
        and the look.

        WHERE it starts, in order of precedence: an explicit `counter`; the
        start of `segment` when one is named — the guide names one, because
        choosing a programme off the listings means that programme from its
        beginning, not wherever the tape happens to be standing; and otherwise
        THE COUNTER, so OK on the shelf picks a part-watched tape up where it
        was left. That last one is the ordinary case."""
        try:
            import vcr
        except Exception:  # noqa: BLE001
            return {"error": "The recorder is unavailable"}
        if not vcr.enabled():
            return {"error": "Tape mode is switched off"}
        t = vcr.tape(tape_id) if tape_id else (vcr.tapes() or [None])[0]
        if not t:
            return {"error": "No such tape"}
        segs = [s for s in (t.get("segments") or []) if s.get("media")]
        if not segs:
            return {"error": f"{t.get('label') or 'That tape'} is blank"}
        # Whatever was in the machine comes out standing where it stopped —
        # before _tape_playing starts describing the new tape, or the old one's
        # position would be written against the new one's name.
        self._tape_remember_position()
        length = sum(max(0.0, float(s.get("seconds") or 0.0)) for s in segs)
        enter: Optional[float] = None
        if counter is None and segment is None:
            counter = vcr.position(t.get("id"))
            # A tape wound to its very end plays from the start rather than
            # ending the moment it begins. Auto-rewind should have left it at
            # zero already (see _play_tape_segments); this is the case where it
            # was wound there by hand.
            if length - counter < 2.0:
                counter = 0.0
        if counter is not None:
            idx, enter = self._tape_seek_point(segs, counter)
        else:
            idx = max(0, min(int(segment or 0), len(segs) - 1))
            counter = self._tape_counter_at(segs, idx, float(segs[idx].get("offset") or 0.0))
        files = [s["media"] for s in segs]
        self._tape_playing = {"id": t.get("id"), "label": t.get("label"),
                              "title": t.get("title"), "speed": t.get("speed"),
                              "segments": len(segs)}
        # Which segment is up, set HERE as well as by the playout thread when it
        # gets there. A press that takes the screen back off this tape in the
        # meantime reads this to work out the counter, and the previous tape's
        # index against this tape's segments is a position on neither.
        self._tape_segment = idx
        self._tape_counter = counter
        r = self.hold(files, label=f"{self._TAPE_PLAY_HOLD}: {t.get('label')}",
                      segments=segs, segment_index=idx, segment_enter=enter)
        if r.get("error"):
            self._tape_playing = None
            return r
        self._tape_look_apply(t.get("speed") or "SP")
        logger.info("Tape: %s in, playing %r from segment %d/%d at %s (counter %s)",
                    t.get("label"), t.get("title"), idx + 1, len(segs),
                    t.get("speed") or "SP", _counter_reading(counter))
        self._tape_osd("play", counter=counter)
        return {"status": "playing", "tape": self._tape_playing, "segment": idx,
                "counter": round(float(counter), 1)}

    def epg_record(self) -> dict:
        """RECORD on the guide: set a timer for whatever the cursor is on, or
        take one off if it is already set.

        A toggle, because the button that armed it is the button a hand goes
        back to. The programme's own start and end with no padding — the
        schedule and the recorder read the same clock, so padding would only
        record the neighbours."""
        try:
            import vcr
        except Exception:  # noqa: BLE001
            return {"error": "The recorder is unavailable"}
        if not vcr.enabled():
            return {"status": "ignored", "reason": "tape mode is switched off"}
        with self._epg_lock:
            st = getattr(self, "_epg_state", None) or {}
            f = (st.get("focused") or {}) if self.epg_on() else {}
        if not f:
            return {"error": "Nothing selected"}
        if f.get("timer_id"):
            r = vcr.cancel_timer(f["timer_id"])
            logger.info("Guide: timer for %r cancelled", f.get("title"))
        else:
            r = vcr.set_timer_for_programme(f.get("channel"), f.get("start"),
                                            f.get("end"), title=f.get("title"))
            if r.get("error"):
                logger.info("Guide: could not set a timer for %r — %s",
                            f.get("title"), r["error"])
        # Repaint, so the red dot appears (or goes) under the cursor without
        # the viewer having to move it to find out whether the press worked.
        self.show_epg()
        return r

    def show_tapes(self, index: Optional[int] = None, delta: int = 0) -> dict:
        """Put the tape shelf on screen, or move the cursor down it.

        Held and blitted exactly like the guide — same backdrop, same overlay —
        because from the sofa they are two pages of one system."""
        try:
            import vcr
            if not vcr.enabled():
                return {"status": "ignored", "reason": "tape mode is switched off"}
        except Exception:  # noqa: BLE001
            return {"error": "The recorder is unavailable"}
        # Moving the cursor takes your hand off the wind keys: a machine winds
        # the tape that is IN it, so pointing at another one has to stop it
        # (and leave it standing where it got to). No repaint — the render
        # below is about to happen anyway.
        self._shelf_wind_stop(repaint=False)
        with self._epg_lock:
            st = getattr(self, "_tapes_state", None) or {"index": 0}
            if not self.tapes_on():
                # Same rule as the guide: a navigation press with nothing on
                # screen does nothing. Only an explicit open gets through.
                if delta and index is None:
                    return {"status": "ignored", "reason": "the shelf is not on screen"}
                st = {"index": 0}
            want = int(st.get("index", 0)) + int(delta) if index is None else int(index)
            try:
                from playout.tape_shelf import render_shelf
                info = render_shelf(index=max(0, want))
            except Exception:  # noqa: BLE001
                logger.exception("Tape shelf build failed")
                return {"error": "Could not build the tape shelf"}
            sel = info.get("selected") or {}
            self._tapes_state = {"index": info["index"], "count": info["count"],
                                 "selected": sel.get("id")}
            logger.info("Tapes: cursor -> %s (%d of %d)", sel.get("label") or "-",
                        info["index"] + 1, max(1, info["count"]))
            if not self.tapes_on():
                black = _ensure_blackout_clip(2.0)
                if black:
                    self.hold([black], label=f"{self._TAPES_HOLD} backdrop", freeze=True)
            self._epg_overlay(info["image"])
        return {"status": "ok", "index": info["index"], "count": info["count"],
                "selected": sel or None}

    def toggle_tapes(self) -> dict:
        """The Tapes button: the shelf, then back to the picture."""
        if self.tapes_on():
            return self.return_to_schedule()
        return self.show_tapes(index=0)

    def tapes_select(self) -> dict:
        """OK on the shelf: play the tape under the cursor."""
        st = getattr(self, "_tapes_state", None) or {}
        if not st.get("selected"):
            return {"error": "No tape selected"}
        return self.play_tape(st["selected"])

    def tapes_wipe(self) -> dict:
        """BLUE on the shelf: wipe the tape under the cursor.

        Nothing on disk goes with it — a recording was only ever a reference to
        the source file — so this is losing the recording, not the programme."""
        try:
            import vcr
        except Exception:  # noqa: BLE001
            return {"error": "The recorder is unavailable"}
        st = getattr(self, "_tapes_state", None) or {}
        if not st.get("selected"):
            return {"error": "No tape selected"}
        r = vcr.delete_tape(st["selected"])
        self.show_tapes(index=max(0, int(st.get("index", 0)) - 1))
        return r

    # ------------------------------------------------- winding off the shelf
    # A tape that is not playing can still be wound — that is most of what the
    # keys on a video recorder were for. There is no picture to shuttle, so
    # this is arithmetic on the counter rather than seeking in a file, and it
    # goes at the speed a deck's spools did: a three-hour tape rewinds in a
    # couple of minutes at the first step, in twenty seconds at the fastest.
    _SHELF_WIND_STEPS = (60.0, 180.0, 480.0)
    # How often the shelf redraws while winding. Fast enough that the counter
    # is a counter and not a slideshow, slow enough that it costs a few
    # milliseconds a second.
    _SHELF_WIND_TICK = 0.25
    # How often a wind writes the counter through to the library. The end of a
    # wind always writes exactly; this is only so that pulling the plug
    # mid-rewind doesn't put the tape back where it started.
    _SHELF_WIND_SAVE = 2.0

    def _shelf_wind(self, direction: int) -> dict:
        """Wind the tape under the cursor without playing it."""
        try:
            import vcr
        except Exception:  # noqa: BLE001
            return {"error": "The recorder is unavailable"}
        st = getattr(self, "_tapes_state", None) or {}
        tape_id = st.get("selected")
        if not tape_id:
            return {"status": "ignored", "reason": "no tape selected"}
        t = vcr.tape(tape_id)
        if not t:
            return {"error": "No such tape"}
        length = vcr.tape_seconds(t)
        # Same rocker rule as shuttling a playing tape: again in the same
        # direction winds faster, the other way starts over at the slowest.
        cur = getattr(self, "_shelf_wind_rate", 0.0)
        step = 0
        if cur and (cur > 0) == (direction > 0):
            try:
                step = min(len(self._SHELF_WIND_STEPS) - 1,
                           self._SHELF_WIND_STEPS.index(abs(cur)) + 1)
            except ValueError:
                step = 0
        rate = self._SHELF_WIND_STEPS[step]
        self._shelf_wind_stop(repaint=False)
        self._shelf_wind_pos = vcr.position(tape_id)
        self._shelf_wind_rate = rate * (1 if direction > 0 else -1)
        self._shelf_wind_gen = gen = getattr(self, "_shelf_wind_gen", 0) + 1
        # The library read ONCE, for every repaint this wind will do. The shelf
        # would otherwise re-read (and finalise) the whole library four times a
        # second for a number this thread already knows.
        try:
            snap = vcr.status()
        except Exception:  # noqa: BLE001
            snap = None
        # Read BEFORE the spools start: the thread below owns _shelf_wind_pos
        # from the moment it is running, and logging it afterwards reported the
        # first tick's worth of wind as the position the wind began at.
        started_at = self._shelf_wind_pos
        threading.Thread(target=self._shelf_wind_loop, name="tape-wind", daemon=True,
                         args=(tape_id, length, gen, snap)).start()
        logger.info("Tape: %s %s on the shelf at %.0fx (counter %s)", t.get("label"),
                    "fast forward" if direction > 0 else "rewind", rate,
                    _counter_reading(started_at))
        return {"status": "ok", "wind": self._shelf_wind_rate,
                "counter": round(started_at, 1)}

    def _shelf_wind_loop(self, tape_id: str, length: float, gen: int,
                         snap: Optional[dict]) -> None:
        """Run the spools until something stops them or the tape runs out."""
        last_saved = last_tick = time.time()
        while (not self._stop.is_set() and getattr(self, "_shelf_wind_gen", 0) == gen
               and self.tapes_on()):
            rate = getattr(self, "_shelf_wind_rate", 0.0)
            if not rate:
                break
            # Off the WALL CLOCK, not a fixed step per tick: drawing the shelf
            # costs about half as long again as the tick itself, so counting in
            # steps wound a tape at two thirds of the rate on the screen beside
            # it. Measured — six seconds at 60x then 180x moved 465s, not 720.
            now_t = time.time()
            elapsed, last_tick = now_t - last_tick, now_t
            pos = getattr(self, "_shelf_wind_pos", 0.0) + rate * elapsed
            at_end = pos <= 0 or pos >= length
            self._shelf_wind_pos = max(0.0, min(pos, length))
            self._shelf_repaint(wind="ff" if rate > 0 else "rew", rate=abs(rate),
                                counter=self._shelf_wind_pos, snap=snap)
            if at_end:
                logger.info("Tape: wound to the %s", "end" if rate > 0 else "start")
                self._shelf_wind_stop()
                return
            if time.time() - last_saved >= self._SHELF_WIND_SAVE:
                last_saved = time.time()
                self._tape_save_position(tape_id, self._shelf_wind_pos)
            # Bounded, and _stop cuts it short at shutdown. Everything else that
            # ends a wind does so by moving _shelf_wind_gen on, which the top of
            # this loop reads.
            self._stop.wait(self._SHELF_WIND_TICK)

    def _shelf_wind_stop(self, repaint: bool = True) -> None:
        """Stop the spools and leave the tape standing where they stopped."""
        if not getattr(self, "_shelf_wind_rate", 0.0):
            return
        self._shelf_wind_rate = 0.0
        self._shelf_wind_gen = getattr(self, "_shelf_wind_gen", 0) + 1
        st = getattr(self, "_tapes_state", None) or {}
        pos = getattr(self, "_shelf_wind_pos", 0.0)
        if st.get("selected"):
            self._tape_save_position(st["selected"], pos)
            logger.info("Tape: wind stopped at %s", _counter_reading(pos))
        if repaint and self.tapes_on():
            self._shelf_repaint()

    def _shelf_repaint(self, wind: Optional[str] = None, rate: float = 0.0,
                       counter: Optional[float] = None,
                       snap: Optional[dict] = None) -> None:
        """Redraw the shelf where it is, without moving the cursor.

        Serialised on the same lock as every other draw: a wind repaints from
        its own thread while the operator is still pressing keys, and two
        threads composing the screen at once is how the guide came to show one
        thing while the engine believed another."""
        try:
            from playout.tape_shelf import render_shelf
            with self._epg_lock:
                st = getattr(self, "_tapes_state", None) or {}
                kw: Dict[str, Any] = {}
                if snap:
                    kw = {"tapes": snap.get("tapes") or [],
                          "timers": [t for t in (snap.get("timers") or [])
                                     if t.get("status") == "armed"],
                          "recording": snap.get("recording")}
                info = render_shelf(index=int(st.get("index", 0)), wind=wind,
                                    wind_rate=rate, position=counter, **kw)
                self._epg_overlay(info["image"])
        except Exception:  # noqa: BLE001
            logger.debug("Could not repaint the shelf", exc_info=True)

    # Successive presses of the same shuttle key wind faster, the way holding a
    # machine's key did. 16x is about as fast as a picture stays legible.
    _SHUTTLE_STEPS = (4.0, 8.0, 16.0)
    # Rewind is repeated small backward seeks — mpv cannot play backwards. This
    # pair gives roughly 5x at the first step, and the judder it produces is
    # exactly what a tape rewinding with the picture up looked like, so the
    # cheap implementation is also the right one.
    _RW_STEP_SECONDS = 0.4
    _RW_INTERVAL = 0.08

    def tape_shuttle(self, direction: int) -> dict:
        """Fast forward (+1) or rewind (-1) a tape; 0 stops and plays on.

        Only while a TAPE is on screen. Scheduled playout is positioned from
        the wall clock and cannot be wound without desyncing the junction that
        ends it — the same reason seek_relative refuses off a hold."""
        if self._hold_segments is None:
            # Nothing threaded up. On the SHELF that is not a refusal: the tape
            # under the cursor is a tape in the machine, and winding one without
            # watching it is most of what these keys were ever used for. See
            # _shelf_wind — no picture to shuttle, so it moves the counter.
            if self.tapes_on():
                if int(direction or 0) == 0:
                    self._shelf_wind_stop()
                    return {"status": "ok", "wind": 0}
                return self._shelf_wind(int(direction))
            return {"status": "ignored", "reason": "only a tape can be wound"}
        direction = int(direction or 0)
        if direction == 0:
            self._tape_shuttle_stop()
            self._tape_osd("play")
            return {"status": "ok", "shuttle": 0}
        cur = getattr(self, "_shuttle", 0)
        # Same direction again — wind faster. Reversing starts over at the
        # slowest step, which is what a hand expects from a rocker.
        step = 0
        if cur and (cur > 0) == (direction > 0):
            try:
                step = min(len(self._SHUTTLE_STEPS) - 1,
                           self._SHUTTLE_STEPS.index(abs(cur)) + 1)
            except ValueError:      # never set by us — start again at the bottom
                step = 0
        rate = self._SHUTTLE_STEPS[step]
        self._tape_shuttle_stop(keep_state=True)
        self._shuttle = rate * direction
        try:
            if getattr(self, "_shuttle_mute", None) is None:
                self._shuttle_mute = bool(self.mpv.get("mute"))
            self.mpv.command("set_property", "mute", True)
            # A shuttled tape did not look like a played one: the heads cross
            # tracks and the picture breaks into rolling bands of noise. Same
            # swap mechanism as the speed shaders, so it costs nothing.
            self._tape_look_apply("shuttle")
            if direction > 0:
                # Forward is mpv's own speed control — it decodes and presents
                # in order, so the picture stays a picture.
                self.mpv.command("set_property", "speed", rate)
            else:
                self._shuttle_thread = threading.Thread(
                    target=self._rewind_loop, args=(rate, self._hold_gen),
                    daemon=True, name="tape-rewind")
                self._shuttle_thread.start()
        except Exception:  # noqa: BLE001
            logger.exception("Shuttle failed")
            self._tape_shuttle_stop()
            return {"error": "Could not wind the tape"}
        logger.info("Tape: %s %.0fx", "fast forward" if direction > 0 else "rewind", rate)
        self._tape_osd("ff" if direction > 0 else "rew", rate=rate)
        return {"status": "ok", "shuttle": self._shuttle}

    def tape_pause(self) -> dict:
        """PAUSE: freeze the picture where it is, or let it run on again.

        A toggle, like the button on the machine. Winding is stopped first —
        a deck that was fast-forwarding and is then paused shows you the frame
        it stopped on, not a still of a picture still running at 8x."""
        if self._hold_segments is None:
            return {"status": "ignored", "reason": "no tape is playing"}
        try:
            if getattr(self, "_shuttle", 0):
                self._tape_shuttle_stop()
            paused = not bool(self.mpv.get("pause"))
            self.mpv.command("set_property", "pause", paused)
            # Kept here as well as asked of mpv, so the status poll every remote
            # holds open can answer "is it paused" without an IPC round trip
            # per tab per few seconds — see the note on mpv.loadfile.
            self._tape_paused = paused
            logger.info("Tape: %s", "paused" if paused else "playing on")
            self._tape_osd("pause" if paused else "play")
            return {"status": "ok", "paused": paused}
        except Exception:  # noqa: BLE001
            logger.exception("Could not pause the tape")
            return {"error": "Could not pause"}

    def tape_stop(self) -> dict:
        """STOP: take the tape off and go back to the shelf.

        Deliberately the shelf rather than the schedule: stopping a tape is
        almost always the prelude to choosing another one, and the television is
        one more button away either way.

        The tape is left STANDING WHERE IT STOPPED — hold() records the counter
        on the way out, and OK on the shelf picks it up from there."""
        if self._hold_segments is None:
            return {"status": "ignored", "reason": "no tape is playing"}
        self._tape_shuttle_stop()
        self._tape_unpause()          # never stop paused
        where = self._tape_position_live()
        logger.info("Tape: stopped at %s", _counter_reading(where))
        self._finish_hold("shelf")
        return {"status": "ok", "counter": round(float(where or 0.0), 1)}

    def _rewind_loop(self, rate: float, gen: int) -> None:
        """Wind backwards by repeated small seeks.

        mpv will not play backwards, so this is the only way to do it — and the
        judder is the point rather than a defect: it is what the picture did.
        Bound to the hold generation, so anything that takes the screen stops
        the wind with it."""
        while (not self._stop.is_set() and self._hold_gen == gen
               and getattr(self, "_shuttle", 0) < 0 and self._hold_segments is not None):
            try:
                pos = self.mpv.get("time-pos")
                if not isinstance(pos, (int, float)):
                    break
                target = pos - self._RW_STEP_SECONDS * (rate / 5.0)
                if target <= 0.2:
                    self.mpv.seek_abs(0.0)
                    break
                self.mpv.seek_abs(target)
            except Exception:  # noqa: BLE001
                break
            # Interruptible: a wait, never a sleep. A bare sleep in a playout
            # thread is the bug class this codebase keeps finding (five so far),
            # and a rewind that cannot be stopped is exactly that bug again.
            if self._stop.wait(self._RW_INTERVAL):
                return
        if getattr(self, "_shuttle", 0) < 0:
            self._tape_shuttle_stop()

    def _tape_shuttle_stop(self, keep_state: bool = False) -> None:
        """Back to play: normal speed, sound back on, off pause, and the tape's
        own look rather than the shuttle's.

        The unpause is what makes PLAY release PAUSE, the way it does on the
        machine — a deck sitting on a still frame that ignores its own play key
        is a broken deck. It is also why the wind keys work off a still."""
        was_winding = bool(getattr(self, "_shuttle", 0))
        if not keep_state:
            self._shuttle = 0
        self._tape_unpause()
        try:
            self.mpv.command("set_property", "speed", 1.0)
            was = getattr(self, "_shuttle_mute", None)
            if was is not None and not keep_state:
                self.mpv.command("set_property", "mute", bool(was))
                self._shuttle_mute = None
            playing = getattr(self, "_tape_playing", None)
            if was_winding and not keep_state and playing:
                self._tape_look_apply(playing.get("speed") or "SP")
        except Exception:  # noqa: BLE001
            pass

    def teletext_fastext(self, colour: str) -> dict:
        """A colour button, while teletext is showing: follow whatever page
        the CURRENT page's fastext bar links that colour to (e.g. the
        Bamboozle quiz's answer choices — see teletext_quiz.py) — same
        "Red/Green/Yellow/Blue" navigation a real teletext remote's colour
        buttons do. No-op (not an error) if teletext isn't showing or the
        current page has no link for that colour, since a colour button is
        also a normal remote key that shouldn't misbehave outside teletext."""
        if self._hold_files is None or not (self._hold_label or "").startswith("Teletext "):
            return {"status": "ignored", "reason": "teletext not showing"}
        target = (self._teletext_state.get("fastext") or {}).get(colour)
        if not target:
            return {"status": "ignored", "reason": f"no {colour} link on this page"}
        return self.show_teletext(int(target))

    def teletext_reveal(self) -> dict:
        """The real teletext "Reveal" button: flips concealed text visible/
        hidden on whatever page is currently showing (quiz answers,
        spoilers — see {conceal}/{reveal} markup in teletext.py)."""
        if self._hold_files is None or not (self._hold_label or "").startswith("Teletext "):
            return {"status": "ignored", "reason": "teletext not showing"}
        st = self._teletext_state
        return self.show_teletext(st["page"], st["subpage"], reveal=not st["reveal"])

    def show_testcard(self) -> dict:
        try:
            from playout.testcard import ensure_testcard
            m = ensure_testcard(_RENDER_CACHE_DIR)
        except Exception:  # noqa: BLE001
            logger.exception("Testcard build failed")
            return {"error": "Could not build the test card"}
        f = self._manifest_to_file(m) if m else None
        if not f:
            return {"error": "Could not build the test card"}
        return self.hold([f], label="Test Card")

    def force_break(self) -> dict:
        """Build and hold on a full ad-break junction (bumper -> adverts)
        right now — the same pieces/rules used for mid-programme breaks
        (_play_break), just held indefinitely instead of resuming a
        programme afterwards."""
        self._ensure_deps()
        rules = _load_advert_rules()
        files: List[str] = []
        blackout = (_ensure_blackout_clip(rules.get("blackout_seconds", 0.5))
                   if rules.get("blackout_enabled", True) else None)
        if blackout:
            files.append(blackout)
        bumper = self._bumper_file()
        if bumper:
            files.append(bumper)
        if blackout:
            files.append(blackout)

        for p in self._pick_break_adverts(rules, by_hand=True):
            files.append(p)
            if blackout:
                files.append(blackout)

        if not files:
            return {"error": "Could not build a break — check the bumpers/adverts media sources"}
        return self.hold(files, label="Commercial Break")

    def queue_item(self, path: str, kind: str = "programme", title: Optional[str] = None,
                   start_seconds: float = 0.0) -> dict:
        """Cut to a specific Library file and hold on it. `kind` is accepted
        for parity with the old engine's API but unused here — there's no
        per-kind normalize step in direct mode, every file just plays as-is.
        `start_seconds` plays it from that offset (the position bar)."""
        if not path or not self._safe_exists(path):
            return {"error": "File not found"}
        return self.hold([path], label=title or Path(path).stem, start_seconds=start_seconds)

    def insert_voiceover(self, text: str, graphic: str = "card") -> dict:
        """Generate (or reuse) a spoken line over the chosen graphic and cut
        to it live, held until another action or a return to schedule."""
        text = (text or "").strip()
        if not text:
            return {"error": "Missing text"}
        self._ensure_deps()
        try:
            from playout.continuity_voice import build_continuity_asset
            m = build_continuity_asset(text, _RENDER_CACHE_DIR, slot_key="adhoc",
                                       graphic=graphic, scanner=self._scanner)
        except Exception:  # noqa: BLE001
            logger.exception("Voice-over generation failed")
            return {"error": "Voice-over generation failed — check the TTS provider/voice settings"}
        f = self._manifest_to_file(m) if m else None
        if not f:
            return {"error": "Voice-over generation failed — check the TTS provider/voice settings"}
        return self.hold([f], label="Voice-over")

    def replay_recent_vo(self, kind: str = "transition", index: int = 0) -> dict:
        """DIAGNOSTIC: build a fresh bumper+VO (kind="transition") or
        ident+VO (kind="coming_up_next") clip from a recently-generated
        real line, via the same _clip_with_voiceover pre-render every real
        junction/break now uses, and cut live to it — so you can check it
        plays cleanly without waiting for/needing a real ad break. `index`
        0 = most recent line, 1 = the one before that, etc. Held until
        another action or return_to_schedule()."""
        if kind not in ("transition", "coming_up_next"):
            return {"error": "kind must be 'transition' (bumper) or 'coming_up_next' (ident)"}
        import playout_log
        matches = [e for e in playout_log.read_recent_events(300)
                  if e.get("kind") == "vo" and e.get("title") == kind and e.get("text")]
        if index >= len(matches):
            return {"error": f"No recent '{kind}' voice-over line at index {index} "
                             f"(only {len(matches)} logged)"}
        text = matches[index]["text"]
        base = self._bumper_file() if kind == "transition" else self._ident_file()
        if not base:
            return {"error": f"No {'bumper' if kind == 'transition' else 'ident'} file available"}
        clip = self._clip_with_voiceover(base, text, ident=(kind == "coming_up_next"))
        if not clip:
            return {"error": "Could not build the preview clip"}
        r = self.hold([clip], label=f"VO replay: {kind}")
        r["text"] = text
        return r

    # --- Control Desk: sequence builder --------------------------------------
    SEQUENCE_STEP_TYPES = (
        "fade", "clock", "teletext", "testcard", "startup_caption", "closedown", "caption",
        "advert_break", "ident_vo", "now_next", "coming_up", "on_tomorrow",
        "programme", "film", "advert", "ident", "promo", "card", "bumper",
        "producer", "saved", "standby", "break_end_card", "break_resume_card",
        "holder", "filler", "weather",
    )

    @staticmethod
    def _step_voice(step: dict) -> str:
        """What this step speaks: "default" (the station's own continuity
        line), "off" or "custom" (the step's own `voiceover` text).

        Reads the modern `voice` field, falling back to the mute/voiceover
        pair it replaced — steps arrive here from a saved sequence (already
        normalised on load, see saved_sequences._load) but also straight off
        the API for an ad-hoc Control Desk run, which never went through it.

        The fallback has to know that the OLD `card` and `ident_vo` steps spoke
        the default line without saying so, or an ad-hoc run of one would come
        out silent — which is the fault this split was made to fix, reappearing
        by the back door."""
        try:
            import saved_sequences
            if step.get("voice") in saved_sequences.VOICES:
                return step["voice"]
        except Exception:  # noqa: BLE001 — fall through to the legacy reading
            pass
        if step.get("mute"):
            return "off"
        if (step.get("voiceover") or "").strip():
            return "custom"
        return "default" if step.get("type") in ("card", "ident_vo") else "off"

    def _build_sequence_step(self, step: dict, _depth: int = 0) -> List[str]:
        """Build a step (see _build_sequence_step_raw), then — if it carries a
        `voiceover` text — speak that line over the step's (first) clip, so any
        card/graphic can be a "card with a voiceover", not just the built-in
        caption card."""
        files = self._build_sequence_step_raw(step, _depth)
        vo = (step.get("voiceover") or "").strip()
        if vo and files:
            try:
                files = list(files)
                files[0] = self._clip_with_voiceover(
                    files[0], vo, ident=step.get("type") in ("ident", "ident_vo")) or files[0]
            except Exception:  # noqa: BLE001
                logger.exception("Card voiceover failed for step %r", step)
        return files

    # Silence prepended before the spoken line. The announcer used to start
    # talking at exactly t=0 of a freshly-loaded clip, and the opening words
    # were lost every time (reported live 2026-07-27: "its still clipping the
    # sound at the start. i hear the end of what I assume is 'break'"). A beat
    # of lead-in is also just how a real continuity link sounds — the ident
    # gets a moment before the voice comes in.
    _VO_LEAD_SECONDS = 1.0

    # How long a junction's Producer card is rendered for when the template
    # doesn't say. Deliberately short: _clip_with_voiceover stretches the clip
    # to fit the spoken line, so this is a FLOOR, not the time on screen — a
    # card with an 8s continuity link airs for ~8s. Its only job is to stop a
    # template saved as "hold indefinitely" (hold_seconds <= 0, meaning "until
    # the operator cuts away") rendering as producer._INDEFINITE_CLIP_SECONDS
    # and parking a full minute of caption in the middle of every junction.
    # schedule_generator._estimate_step_seconds has always budgeted ~8s for
    # these, so the 60s clip was overrunning the slot's own reservation too.
    _JUNCTION_CARD_HOLD_SECONDS = 6.0

    # Longest item a `filler` sequence step will reach for when the step itself
    # doesn't say. Cartoon-length: long enough to be worth scheduling, short
    # enough that one inside a junction can't run into the programme it is
    # introducing. Override per step with `max_seconds`.
    _FILLER_STEP_MAX_SECONDS = 420.0

    # Cap on how long a held clip's OWN duration can force `hold` to be. The
    # `video_len` term below exists only so an animated ident completes its
    # own run instead of being cut mid-position (idents are 8-10s); without a
    # cap, a Producer card built from a long static-image placeholder (seen
    # live: a 60s "Static 1992" card) forces a 60s hold and a ~25s ffmpeg
    # re-encode on a Pi, even though the picture is a single frame and the
    # spoken line is a few seconds — the 2026-07-29 23:00 junction spent 25 of
    # its 31s gap on exactly this build. `hold` is still `max(...)` against
    # the VO+lead+fade term below, so this cap can never truncate the actual
    # announcer line — only a video that's naturally longer than both the cap
    # and the VO gets shortened (and its last visible frame is held to fill
    # the rest, same as always).
    _MAX_HELD_CLIP_SECS = 15.0

    def _voiceover_deadline(self, boundary: int):
        """Context manager marking the calling thread as building something
        that is ON AIR NOW, due by `boundary` (a wall-clock second-of-day).

        Two things follow from it, both in continuity_tts: this thread's line
        jumps the synthesis queue ahead of speculative priming, and if it still
        cannot be synthesised before the programme is due it is abandoned and
        the card airs without the announcer.

        The operator's rule is that nothing in a junction may delay a
        programme: an ident without its voice is better than an ident looping
        while the voice is made. Switchable — `drop_late_voiceovers` off
        restores the old always-wait behaviour."""
        import contextlib
        import continuity_tts
        import voiceover_config
        try:
            cfg = voiceover_config.load_voiceover_config()
        except Exception:  # noqa: BLE001
            return contextlib.nullcontext()
        if not cfg.get("drop_late_voiceovers", True):
            return contextlib.nullcontext()
        # boundary is seconds-of-day; the gate works in time.monotonic().
        room = max(0.0, float(boundary) - _now_secs())
        try:
            cap = float(cfg.get("voiceover_max_wait_seconds", 20.0))
        except (TypeError, ValueError):
            cap = 20.0
        return continuity_tts.synthesis_priority(
            continuity_tts.PRIORITY_ON_AIR,
            deadline=time.monotonic() + min(room, max(0.0, cap)))

    def _voiceover_due_by(self, due: float):
        """Context manager for a build whose card/ident goes to air at `due`
        (a wall-clock second-of-day): its voice-over jumps the synthesis queue
        ahead of speculative priming, and is DROPPED if it cannot be made by
        `due` -- the picture is then built and aired without it. A `due` at or
        before now means "only a line that is already made": nothing waits on a
        cold synth at all.

        Operator, 2026-11-15: "if the voice overs aren't ready by the time the
        promo cards or idents are ready, they should just show the promo or
        idents without the VO, so at least we know the system is working."
        Live 17:50:54 that day: after a channel change the closing ident's
        pre-build queued at BACKGROUND priority, with no deadline, behind four
        priming lines (weather, line-up, tomorrow); Kokoro took up to 79s each
        while x265 was software-decoding, so the black holder sat on air for
        117s and both promo steps were skipped. _voiceover_deadline caps its
        wait at voiceover_max_wait_seconds because it serves builds that are
        ALREADY late (holder on screen); this one is for builds with lead time,
        so the deadline is the air time itself. `drop_late_voiceovers` off
        restores always-wait, as it does there."""
        import contextlib
        import continuity_tts
        import voiceover_config
        try:
            cfg = voiceover_config.load_voiceover_config()
        except Exception:  # noqa: BLE001
            return contextlib.nullcontext()
        if not cfg.get("drop_late_voiceovers", True):
            return contextlib.nullcontext()
        room = max(0.0, float(due) - _now_secs())
        return continuity_tts.synthesis_priority(continuity_tts.PRIORITY_ON_AIR,
                                                 deadline=time.monotonic() + room)

    def _drop_late_voiceovers_enabled(self) -> bool:
        import voiceover_config
        try:
            return bool(voiceover_config.load_voiceover_config().get("drop_late_voiceovers", True))
        except Exception:  # noqa: BLE001
            return True

    # How long before the closing step is due its pre-build must have its
    # voice-over: room for the ffmpeg mux that bakes the line into the ident
    # (a few seconds on this Pi) after the synth itself.
    _TAIL_VO_MUX_MARGIN_SECS = 8

    def _closing_overrun_secs(self) -> int:
        """Seconds of grace the CLOSING ident/card may run past the programme's
        start so its announcement finishes instead of being cut mid-sentence —
        voiceover_config's `closing_ident_overrun_seconds`, 0 to disable.

        Only the closing step ever gets this. The ident's picture already
        stretches to cover a long line (asset_pipeline's freeze_extend); what it
        lacked was permission to reach the end of it before the wall clock took
        the screen away."""
        import voiceover_config
        try:
            cfg = voiceover_config.load_voiceover_config()
            return max(0, int(float(cfg.get("closing_ident_overrun_seconds", 4.0))))
        except Exception:  # noqa: BLE001 — never lose the ident to a config read
            return 4

    _IDENT_VO_CHOICES = ("after", "last_second")

    def _ident_vo_choice(self, clip_file: str) -> Optional[str]:
        """How the announcer goes over THIS ident, from its Library entry
        ("ident_vo"): "after" its music, over its "last_second", or None for
        the normal placement one beat in. Looked up on the library file, which
        `clip_file` may stand in for (a silent-audio or other prepared copy)."""
        try:
            from metadata_store import MetadataStore, find_source_for_path
            lib = self._air_source(clip_file)[0] or clip_file
            found = find_source_for_path(getattr(self._scanner, "sources", {}), lib)
            if not found:
                return None
            meta = MetadataStore().load(found[0], found[1], lib) or {}
            v = str(meta.get("ident_vo") or "")
            return v if v in self._IDENT_VO_CHOICES else None
        except Exception:  # noqa: BLE001 — a preference, never a failure
            return None

    def _clip_with_voiceover(self, clip_file: str, vo_text: str,
                             min_hold: float = 3.0, ident: bool = False) -> Optional[str]:
        """A new clip = `clip_file`'s video held long enough for the spoken
        `vo_text`, with the voice-over as its audio. Cached by (clip, text).
        Returns the original clip on any failure (card without the VO).

        `ident`: the clip is a station ident, so a SHORT one gets its line
        moved off its music (played out first, or ducked only in its last
        second) — see playout/vo_timing.py and voiceover_config's
        short_ident_vo. Cards and bumpers keep the normal placement."""
        import hashlib
        import subprocess
        import voiceover_config
        from playout.asset_pipeline import probe_duration
        try:
            vo = voiceover_config.resolve_voice_audio(vo_text, "sequence")
        except Exception:  # noqa: BLE001
            vo = None
        if not vo or not self._safe_exists(str(vo)):
            return clip_file
        vo = str(vo)
        # Size the held clip to the VO's true length so the announcer is never
        # cut off (the clip bakes `-t hold` with the VO as its audio). If the VO
        # can't be probed, hold GENEROUSLY rather than falling back to min_hold —
        # a short VO under a slightly-too-long frozen card is invisible, but a
        # long line baked into a 3s clip gets chopped (the "VOs are often
        # clipped" report). 12s comfortably covers any continuity line.
        vo_secs = probe_duration(vo)
        if vo_secs is None:
            logger.warning("Could not probe VO length (%s) — holding generously so it isn't clipped", vo)
            vo_secs = 12.0
        lead = self._VO_LEAD_SECONDS
        # Promo/coming-up/closedown cards bake a fade-to-black into their own
        # final ~0.4s (title_card._render_held_clip / producer._encode_held_clip).
        # If we froze the clip's LAST frame under the voice-over, we'd freeze
        # that BLACK frame — the card visibly dimmed out while the announcer was
        # still speaking ("we'll be back tomorrow…" over a black screen). So
        # trim the trailing fade off before the freeze, clone the last VISIBLE
        # frame under the whole VO, and fade out only at the true end (after the
        # line finishes). A card shorter than the fade (or unprobeable) just
        # skips the trim.
        _CARD_TAIL_FADE = 0.45   # covers the builders' 0.4s baked fade-out
        cd_dur = probe_duration(clip_file) or 0.0
        trim = cd_dur - _CARD_TAIL_FADE if cd_dur > _CARD_TAIL_FADE + 0.3 else 0.0
        # The clip must be long enough for BOTH the spoken line AND the source
        # clip's own run — an ident longer than the voice-over used to be cut
        # off mid-animation, because the hold was sized from the VO alone
        # (reported live 2026-07-27: "the ident its playing over stops mid
        # position, where it should complete the ident, then hold on the final
        # image"). Whichever finishes last decides the length; tpad's clone
        # below then freezes the last VISIBLE frame for whatever's left.
        video_len = min(trim if trim > 0 else cd_dur, self._MAX_HELD_CLIP_SECS)
        # Does the clip carry its own soundtrack (an ident's music)? Then it
        # must be MIXED under the voice, not dropped: this build used to map
        # only the voice-over as the output audio, so every ident VO silenced
        # the ident music entirely (operator, 2026-11-10: "the voice overs on
        # the station idents totally silence the ident music") — and the
        # overlay_duck_db knob appeared dead because this path never read it.
        # The bed is ducked by overlay_duck_db ONLY while the line is actually
        # being spoken (timeline-enabled volume), so the music plays untouched
        # either side of the voice.
        bed_secs = None
        try:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a",
                 "-show_entries", "stream=codec_name,duration", "-of", "csv=p=0", clip_file],
                capture_output=True, text=True, timeout=10)
            first = (probe.stdout.strip().splitlines() or [""])[0]
            has_bed = bool(first)
            try:
                bed_secs = float(first.split(",")[1])
            except (IndexError, ValueError):
                bed_secs = None
        except Exception:  # noqa: BLE001
            has_bed = False
        vo_cfg = {}
        try:
            vo_cfg = voiceover_config.load_voiceover_config()
        except Exception:  # noqa: BLE001
            vo_cfg = {}
        # WHEN the voice comes in. Normally one beat (`lead`) in; over a SHORT
        # ident that ducked its jingle for almost all of it (the 6.3s Channel A
        # Christmas ident under a 3s line), so there the line waits for the
        # music to play out, or comes in for its last second only — see
        # playout/vo_timing.py. Only an ident with music is ever moved.
        vo_at = lead
        # Set PER IDENT now (Library > Edit > "Announcer over this ident"),
        # not by a channel-wide length rule: an unmarked ident always gets the
        # normal placement. The operator, 2026-12-11: "since it's per ident,
        # the overall option ... can be removed".
        choice = self._ident_vo_choice(clip_file) if (ident and has_bed) else None
        if choice:
            try:
                from playout import vo_timing
                clip_secs = bed_secs or cd_dur
                music_end = vo_timing.music_end_seconds(clip_file, bed_secs)
                place = vo_timing.place_voiceover(
                    clip_secs=clip_secs, music_end=music_end, vo_secs=vo_secs,
                    lead=lead, mode=choice, force=True)
                vo_at = place.vo_at
                if place.short:
                    logger.info("Ident marked '%s' (%.1fs, music to %s): voice-over %s at %.2fs "
                                "instead of %.2fs — %s", choice, clip_secs,
                                f"{music_end:.2f}s" if music_end else "the end",
                                "after the music" if place.mode == "after" else "for its last second",
                                vo_at, lead, Path(clip_file).name)
            except Exception:  # noqa: BLE001 — never lose the VO over its timing
                logger.exception("Short-ident VO placement failed; using the normal lead")
                vo_at = lead
        hold = max(min_hold, vo_at + vo_secs + 0.75, video_len)
        # Finish the fade a frame before the clip ends, not exactly on it —
        # see playout/fades.py.
        from playout.fades import fade_out_window
        fade_out_start, fade_out_dur = fade_out_window(hold, 0.4)
        # NB no setpts after the trim: resetting PTS to zero stops tpad's clone
        # padding from firing (the frozen tail then never gets added and the
        # card cuts off at the trim point). trim=0:N already starts at PTS 0, so
        # it isn't needed anyway.
        vchain = ""
        if trim > 0:
            vchain += f"trim=0:{trim:.2f},"
        vchain += ("tpad=stop_mode=clone:stop_duration=3600,"
                   f"fade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.3f}:color=black")
        # "freeze2" in the key: this build now trims the card's own fade-out and
        # holds the last VISIBLE frame (fixes the dim-to-black-under-VO bug) —
        # bump so the previously cached black-hold clips aren't served.
        # "lead1" in the key: clips now carry a lead-in silence and are sized to
        # the video as well as the voice-over, so previously cached (clipped)
        # renders must not be served.
        # "tvrange" in the key: the mix now tags -color_range tv, so the cached
        # untagged renders (whose black level a decoder had to guess at) must
        # not be served either.
        # "fadeend" in the key: the fade-out now completes a frame BEFORE the
        # clip ends instead of exactly on it, so the cached renders — whose
        # last frame is the one still showing 10% of the picture, and the one
        # mpv holds while the next clip loads — must not be served.
        duck_db = -18.0
        if has_bed:
            try:
                duck_db = float(vo_cfg.get("overlay_duck_db", -18.0))
            except Exception:  # noqa: BLE001
                duck_db = -18.0
        # "bedmix"+duck in the key: cached renders made before the bed existed
        # (voice-only audio) must not be served, and a changed duck level must
        # re-render rather than serve the old mix.
        key = hashlib.md5((
            f"{clip_file}|{vo_text}|{hold:.1f}|{trim:.2f}|{lead:.2f}|lead1|tvrange|fadeend"
            f"|bedmix{int(has_bed)}d{duck_db:.1f}"
            # Only a MOVED line changes the key, so every ident and card that
            # keeps the normal placement still hits its existing cached mix.
            + (f"|at{vo_at:.2f}" if vo_at != lead else "")
        ).encode()).hexdigest()
        out = _CD_STANDALONE_DIR / f"vo_{key}.mp4"
        if out.exists():
            try:
                os.utime(out)       # "recently used", for cache_janitor
            except OSError:
                pass
            self._note_vo_clip(out, clip_file, vo_text)
            return str(out)
        _CD_STANDALONE_DIR.mkdir(parents=True, exist_ok=True)
        if has_bed:
            # Duck window: a touch before the voice comes in to a touch after
            # it ends, so the dip breathes with the line instead of gating
            # word-by-word. amix duration=longest + the baked -t hold means a
            # bed shorter than the hold simply falls silent where it really
            # ends. normalize=0: the duck is the deliberate gain-staging, so
            # amix's automatic 1/sqrt(n) cut would just bury both; alimiter
            # catches the sum clipping.
            from playout.vo_timing import duck_window
            duck_from, duck_to = duck_window(vo_at, vo_secs)
            afc = (
                f"[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"volume=volume={duck_db}dB:enable='between(t,{duck_from:.2f},{duck_to:.2f})'[bed];"
                f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"adelay={int(vo_at * 1000)}:all=1[vo];"
                f"[bed][vo]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
                f"alimiter=limit=0.95[a]"
            )
        else:
            afc = f"[1:a]adelay={int(lead * 1000)}:all=1[a]"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", clip_file, "-i", vo,
            "-filter_complex",
            f"[0:v]{vchain}[v];{afc}",
            "-map", "[v]", "-map", "[a]", "-t", f"{hold:.2f}",
            # Tag the range explicitly rather than inheriting it from the input
            # (see playout/asset_pipeline.py's normalize_asset). Untagged, this
            # mix's range depended on whichever clip it was built FROM, so a
            # card built over an older untagged asset came out "unknown" while
            # the same card over a freshly normalised one came out "tv" — and
            # this is the path every junction card and ident voice-over goes
            # through, i.e. exactly where the fade-to-black lands.
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
            "-c:a", "aac", "-b:a", "128k", str(out),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            logger.error("Card voice-over mix failed: %s", r.stderr.strip())
            return clip_file
        self._note_vo_clip(out, clip_file, vo_text)
        return str(out)

    def _note_vo_clip(self, out: Path, clip_file: str, vo_text: str) -> None:
        """Record which spoken line went into which mix, as a sidecar beside it.

        The mix is named for an md5 of (clip, text, timings), and by the time it
        airs the text is long gone: a junction plays a FINISHED file primed up
        to half an hour earlier on another thread, so nothing at the point of
        playing knows what the announcer is about to say. That left "the
        voice-over isn't right for this card" unanswerable from the log — the
        only VO record is _log_vo, written when a line is DECIDED (i.e. during
        priming, against a programme that starts ~28 min later), which is why
        correlating it with what played next produced 8 phantom mismatches.
        This note is read back as each clip airs (see _vo_clip_note), so the
        pairing is observed rather than inferred.

        Written on cache HITS too, so the 2869 mixes built before this existed
        get a note the first time they're reused instead of staying anonymous.
        Best-effort throughout: a missing note must never cost us a clip."""
        try:
            side = out.with_suffix(".vo.json")
            if side.exists():
                return
            side.write_text(json.dumps({"text": vo_text, "over": Path(clip_file).name,
                                        "over_path": str(clip_file)}))
        except Exception:  # noqa: BLE001
            pass

    def _vo_clip_note(self, path: str) -> str:
        """The log suffix naming the line a voice-over mix speaks, and the card
        it speaks it over. Empty for every other file, so it can be appended to
        any play line unconditionally."""
        try:
            if not Path(path).name.startswith("vo_"):
                return ""
            d = json.loads(Path(path).with_suffix(".vo.json").read_text())
            text = (d.get("text") or "").strip()
            if not text:
                return ""
            return f'  — VO over {d.get("over") or "?"}: "{text}"'
        except Exception:  # noqa: BLE001
            return ""

    # A file longer than this is never remuxed to add silence (see
    # _with_silent_audio). Interstitials are seconds long; a feature film is
    # not, and remuxing one on the junction's critical path would hold the
    # holder card on screen for minutes to fix a fault it almost certainly
    # doesn't have — every advert and ident in this library carries audio.
    _SILENT_FIX_MAX_SECS = 180.0

    def _with_silent_audio(self, path: str) -> str:
        """`path` if it already carries audio, else a cached copy with a silent
        track added. The video stream is COPIED, so this costs a remux, not an
        encode, and the picture is untouched.

        A clip with NO audio stream makes mpv close the ALSA device; reopening
        it on the next clip costs the HDMI sink a second or two to re-acquire
        its audio lock, and that silence lands on whatever plays next, with the
        picture already running. Measured 2026-08-04 over a full night: both
        break bumpers are silent, and the device closed on the bumper then
        reopened on the first advert at all 17 breaks — exactly the operator's
        report that audio "starts about 2 seconds after the video does", every
        break, on the first advert only, in sync once it arrives.

        _ensure_blackout_clip already avoids this by building its black with
        anullsrc, which is why a black beat between spots never triggered it.
        This extends the same guarantee to library files, which reach mpv
        directly — a bumper/ident/advert step hands its path straight to
        loadfile, so normalize_asset's own silent-source handling never sees
        them. Best-effort: any failure returns the original, which is no worse
        than before this existed."""
        try:
            st = os.stat(path)
            key = f"{path}|{st.st_mtime_ns}|{st.st_size}"
        except OSError:
            return path
        cached = self._silent_audio_fixed.get(key)
        if cached is not None and cached != path and not os.path.exists(cached):
            # The silenced copy has gone (cache_janitor used to age it out of
            # cache/control_desk after a week), but the verdict persists across
            # restarts. Handing mpv the missing file held the screen black
            # until the load timed out: live 2026-12-10, every Channel A break opened
            # with ~10s of black where the 1s break bumper should have been.
            # Forget it and rebuild below.
            self._silent_audio_fixed.pop(key, None)
            cached = None
        if cached is not None:
            return cached
        try:
            # The probe is the expensive part of this — ~100-300ms over the NAS
            # — and it is the SAME ffprobe the scheduler's codec cache already
            # runs, so ask that instead: it persists its answers to disk, keyed
            # by path+mtime+size. Before, the verdicts lived only in memory, so
            # every restart re-probed the whole short-form library: 205 probes
            # taking 123-168s (measured 2026-08-04). A restart landing shortly
            # before a junction left that junction building its cards against a
            # saturated box, and from the sofa that is a holder ident looping —
            # the 09:42 stall on 2026-08-04.
            has_audio = codec_cache.has_audio_track(path)
            if has_audio:                   # already has sound — the common case
                self._silent_audio_fixed[key] = path
                return path
            if has_audio is None:
                # Couldn't read the file at all. Play it as-is (which is what
                # the failed remux below amounted to anyway) and deliberately
                # DON'T memoise: an unreachable share is a blip to retry, not a
                # verdict about the file.
                return path
            secs = duration_cache.get_duration(path, raw=True) or 0.0
            if secs > self._SILENT_FIX_MAX_SECS:
                logger.warning("%s has no audio track and is %.0fs — too long to remux here, so "
                               "playing it as-is; the audio device will close on it and the NEXT "
                               "clip will lose its opening while the TV re-locks",
                               Path(path).name, secs)
                self._silent_audio_fixed[key] = path
                return path
            import hashlib
            digest = hashlib.md5(key.encode()).hexdigest()
            out = _CD_STANDALONE_DIR / f"silent_{digest}.mp4"
            if not out.exists():
                _CD_STANDALONE_DIR.mkdir(parents=True, exist_ok=True)
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", path,
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    # Copy the picture — this must not re-encode a source asset.
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                    "-shortest", "-movflags", "+faststart", str(out),
                ]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                if r.returncode != 0 or not out.exists():
                    logger.error("Could not add a silent track to %s: %s",
                                 Path(path).name, r.stderr.strip()[:300])
                    out.unlink(missing_ok=True)
                    self._silent_audio_fixed[key] = path
                    return path
                logger.info("%s had no audio track — playing a silenced remux so the audio device "
                            "stays open across it", Path(path).name)
            self._silent_audio_fixed[key] = str(out)
            return str(out)
        except Exception:  # noqa: BLE001
            logger.exception("Silent-audio check failed for %s", path)
            return path

    # The source types whose files reach mpv directly, via a bare loadfile, and
    # so never pass through normalize_asset's own silent-source handling — the
    # ones _with_silent_audio exists for. Programmes and films are excluded:
    # they are normalized, and they are far past _SILENT_FIX_MAX_SECS anyway.
    _SILENT_WARM_TYPES = ("ident", "bumper", "advert")

    # Breathing room between probes. 200-odd interstitials at ~100-300ms of
    # NAS ffprobe each is a slow walk however it's paced; the pause is here so
    # it stays a trickle behind live playout rather than a burst against a
    # share that already round-trips every stat (actimeo=1).
    _SILENT_WARM_GAP_SECS = 0.05

    # How long the pre-warm will stand aside for a junction build before
    # carrying on regardless. A junction that never finishes must not park this
    # thread for the life of the process.
    _SILENT_WARM_YIELD_MAX_SECS = 120.0

    # How many PAGES a carousel step will tour — stories, not clips. Each page
    # is shown in full: a news story that runs to four subpages contributes
    # four clips, because stopping after the first leaves the viewer reading
    # half an article and moving on, which is what this used to do.
    _SEQ_CAROUSEL_MAX_PAGES = 12
    # ...and a ceiling on the clips that produces, since each is a still encode
    # and a dozen four-subpage stories is a long build for one sequence step.
    # Reached first, the tour simply stops on a page boundary.
    _SEQ_CAROUSEL_MAX_CLIPS = 40

    def _wait_out_junction_build(self) -> None:
        """Hold the pre-warm still while a junction is building its own clips.

        The pre-warm is background work with no deadline; a junction build has
        one, and the holder ident is on screen for the whole of it. Both
        competing for the same box is what the 2026-08-04 09:42 stall looked
        like from the sofa — a station ident looping, twice over."""
        waited = 0.0
        while getattr(self, "_fill_rendering_since", None) is not None:
            if waited >= self._SILENT_WARM_YIELD_MAX_SECS:
                logger.info("Silent-audio pre-warm: a junction has been building for %.0fs — "
                            "carrying on rather than waiting it out any longer", waited)
                return
            if self._stop.wait(1.0):
                return
            waited += 1.0
        if waited:
            logger.info("Silent-audio pre-warm: stood aside for %.0fs while a junction built its "
                        "clips", waited)

    # Where the silent-audio verdicts are remembered between restarts. Without
    # this every start re-probed all 205 short-form assets — roughly two
    # minutes of ffprobe against the NAS, beginning 45s after boot, which is
    # exactly when a first junction is trying to build its cards.
    # _wait_out_junction_build keeps the two from overlapping; this stops most
    # of the work happening at all.
    _SILENT_VERDICTS_PATH = Path("cache/silent_audio_verdicts.json")

    def _load_silent_verdicts(self) -> None:
        """Seed the in-memory map from disk. Keys carry mtime and size, so a
        file that has changed simply misses and is probed again."""
        try:
            raw = json.loads(self._SILENT_VERDICTS_PATH.read_text())
            if isinstance(raw, dict):
                self._silent_audio_fixed.update({str(k): str(v) for k, v in raw.items()})
                logger.info("Silent-audio: %d verdict(s) remembered from the last run",
                            len(self._silent_audio_fixed))
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001
            logger.warning("Could not read the silent-audio verdicts; probing afresh")

    def _save_silent_verdicts(self) -> None:
        try:
            self._SILENT_VERDICTS_PATH.parent.mkdir(parents=True, exist_ok=True)
            self._SILENT_VERDICTS_PATH.write_text(json.dumps(self._silent_audio_fixed))
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not save the silent-audio verdicts: %s", e)

    def prewarm_silent_audio(self, source_name: Optional[str] = None, delay: float = 0.0) -> None:
        """Build the silent-audio remuxes for short-form assets ahead of air, in
        the background.

        _with_silent_audio is correct but has a cold edge: it remuxes on FIRST
        USE, which is a junction's critical path. Observed 2026-08-04 06:31:58 —
        `Break Bumper 1982.mp4` was built at its first junction, ffmpeg ran ~1s
        past the end of the 0.5s blackout, and the audio device restarted at
        06:32:03. That is precisely the fault the remux exists to prevent,
        caused this time by the gap while building it. The 06:13 break, whose
        remux already existed, closed no device at all.

        So the steady state is right and only the first use is wrong. Doing that
        first use here — off air, off the playout thread — means the junction
        that needs one always finds it ready. Idempotent and cheap to repeat:
        the ffmpeg output is keyed by path+mtime+size and persists on disk, so a
        second pass over an unchanged library probes and builds nothing.

        `source_name` limits the pass to one source, for the single-source
        rescan. `delay` holds it off at startup so it doesn't contend with the
        cold tune-in for NAS I/O."""
        if getattr(self, "_silent_warming", False):
            return
        self._silent_warming = True
        threading.Thread(target=self._prewarm_silent_audio, args=(source_name, delay),
                         daemon=True, name="silent-warm").start()

    def _prewarm_silent_audio(self, source_name: Optional[str], delay: float) -> None:
        """The slow walk, off the playout thread. See prewarm_silent_audio."""
        try:
            if delay and self._stop.wait(delay):
                return
            if not self._scanner:
                return
            self._load_silent_verdicts()
            started = time.time()
            checked = fixed = known = 0
            # EVERY source, deliberately — NOT self._channel_sources(). This is
            # cache maintenance (pre-building silent remuxes so the first use
            # isn't on air), and a file is no less worth prewarming because the
            # channel currently on air happens not to carry it. Narrowing this
            # to the live channel would mean every channel change was followed
            # by a run of cold first-uses. See channels.sources_for.
            for name, source in (self._scanner.sources or {}).items():
                if self._stop.is_set():
                    return
                if source_name and name != source_name:
                    continue
                if not source.get("enabled", True):
                    continue
                if (source.get("type") or "").lower() not in self._SILENT_WARM_TYPES:
                    continue
                for item in self._scanner.scan_source(name) or []:
                    if self._stop.is_set():
                        return
                    path = item.get("path")
                    if not path:
                        continue
                    checked += 1
                    known += 1 if any(k.startswith(path + "|")
                                      for k in self._silent_audio_fixed) else 0
                    self._wait_out_junction_build()
                    if self._stop.is_set():
                        return
                    # Best-effort by construction: _with_silent_audio never
                    # raises and returns the original on any failure, so a bad
                    # file costs this pass one probe and nothing else.
                    if self._with_silent_audio(path) != path:
                        fixed += 1
                    if self._SILENT_WARM_GAP_SECS and self._stop.wait(self._SILENT_WARM_GAP_SECS):
                        return
            if checked:
                self._save_silent_verdicts()
                logger.info("Silent-audio pre-warm: checked %d short-form asset(s) in %.0fs "
                            "(%d already known from a previous run), %d have no audio track "
                            "and now have a silenced remux ready",
                            checked, time.time() - started, known, fixed)
        except Exception:  # noqa: BLE001 — a warm-up must never sink playout
            logger.exception("Silent-audio pre-warm failed")
        finally:
            # The point of this pass is that the NEXT start doesn't repeat it,
            # so don't leave the last few verdicts sitting unsaved behind
            # codec_cache's every-20 flush.
            try:
                codec_cache.flush()
            except Exception:  # noqa: BLE001
                logger.exception("Could not persist the pre-warm's codec probes")
            self._silent_warming = False

    def _build_sequence_step_raw(self, step: dict, _depth: int = 0) -> List[str]:
        """One step -> zero or more standalone file paths. Never raises — a
        bad/unbuildable step is logged and contributes nothing, so one broken
        step doesn't sink the whole sequence the operator built.

        The step is NORMALISED first (saved_sequences.normalise_step): a
        sequence off disk has already been through it, but a Control Desk run
        posts its steps straight to the API, so this is where those get the
        modern shape. Idempotent, so doing it twice costs nothing."""
        try:
            import saved_sequences
            step = saved_sequences.normalise_step(step) or step
        except Exception:  # noqa: BLE001 — an unreadable step still gets a try
            logger.exception("Could not normalise sequence step %r", step)
        stype = step.get("type")
        try:
            if stype == "promo_reel":
                # Put in by _with_promo_reel, never by a saved sequence.
                f = step.get("path")
                return [f] if f and self._safe_exists(f) else []
            if stype == "advert_break":
                # Prefer whatever schedule_generator already picked at
                # day-build time (see _resolve_day_adverts) — a mid-programme
                # break's list via _break_ctx (set by _play_break), or a
                # programme_junction's via _junction_pre_resolved_adverts (set
                # by _run_junction_steps) — playing it back exactly as
                # planned instead of drawing fresh. Falls back to a live,
                # one-brand-per-break rotation sized to _advert_break_ceiling
                # only when nothing's been pre-resolved (a schedule built
                # before this existed, or no schedule/junction context at all
                # — e.g. Control Desk's manual "force break").
                ctx = getattr(self, "_break_ctx", None) or {}
                planned = ctx.get("adverts")
                if planned:
                    # A MID-PROGRAMME break: its budget IS break_target_seconds
                    # and there's no trailing sequence furniture to reserve for,
                    # so the planned list plays as-is (clamping it here would
                    # wrongly drop the last spot of every ordinary break).
                    off = self._planned_switched_off(planned)
                    out = [p for p in planned if p and p not in off and self._safe_exists(p)]
                    dropped = [p for p in planned if p and p in off]
                    for d in dropped:
                        logger.info("Advert %s was planned for this break but is "
                                    "switched off in the Library — not airing it",
                                    Path(d).name)
                    if out:
                        return out
                elif planned is not None:
                    # Resolved to NOTHING, as _play_break's own flow already
                    # honours: the hour's allowance is spent. Falling through
                    # drew a full break live and put the hour over the limit
                    # the schedule had just been trimmed to.
                    logger.info("Break %s: no adverts booked, so none air",
                                ctx.get("part_no") or "")
                    return []
                planned = getattr(self, "_junction_pre_resolved_adverts", None)
                if planned is not None and not planned:
                    # An EMPTY resolved list is a decision, not an absence: this
                    # junction's clock hour has no advertising allowance left
                    # (schedule_generator._trim_to_hour_ceiling), or the junction
                    # had no room for a break. Return no spots rather than
                    # falling through to the live draw at the bottom, which would
                    # undo the ceiling. `None` still means "nothing was ever
                    # resolved" and still draws live.
                    # It used to count the advert library here, only to word a
                    # line in the log — on air, over the network, with nothing
                    # to show meanwhile: up to 11 seconds of blank screen at
                    # every such junction (2026-12-25, eight in one day).
                    logger.info("Junction ad break: no adverts booked here, so none air")
                    return []
                if planned:
                    off = self._planned_switched_off(planned)
                    out = [p for p in planned if p and p not in off and self._safe_exists(p)]
                    dropped = [p for p in planned if p and p in off]
                    for d in dropped:
                        logger.info("Advert %s was planned for this break but is "
                                    "switched off in the Library — not airing it",
                                    Path(d).name)
                    # A PROGRAMME JUNCTION: honour the live ceiling even though
                    # the list was pre-resolved. The schedule sizes it at build
                    # time, but the room the junction really gets can be far
                    # smaller — a no_breaks filler slot only ever reserved a
                    # plain ident (~20s) while still carrying the whole ~7-min
                    # sequence, a slot can overrun, a cached duration can be
                    # stale. Dropping the spots that don't fit ends the ad run
                    # early and CLEANLY; without this the wall-clock boundary
                    # cut it mid-advert and took the rest of the junction with
                    # it (live 2026-07-26: a 22s window behind a cartoon was
                    # handed ~6 min of adverts, and the viewer saw a second of
                    # each element then a hard cut into the next programme).
                    ceiling = self._advert_break_ceiling
                    if ceiling is not None:
                        planned_secs = sum(duration_cache.get_duration(p) or 0.0 for p in out)
                        kept, acc = [], 0.0
                        for p in out:
                            secs = duration_cache.get_duration(p) or 0.0
                            # + the changeovers, which are airtime too
                            if (acc + secs + (len(kept) + 1) * self._CLIP_CHANGEOVER_SECS
                                    > ceiling + self._ADVERT_FINISH_GRACE_SECS / 2):
                                continue
                            kept.append(p)
                            acc += secs
                        # Say so, with the numbers. This drop used to be
                        # COMPLETELY silent, and the airtime it freed came
                        # straight back as generic, live-drawn gap-fill adverts
                        # from _fill_slack_to — which on air reads exactly as
                        # reported on 2026-07-29: "it skipped listed adverts ...
                        # and then played more adverts". Same "log it even where
                        # it can't be fully fixed" contract as the holder logging
                        # and _slack_used_ident.
                        if len(kept) < len(out):
                            logger.warning(
                                "Junction ad break: only %d of the %d adverts the SCHEDULE planned "
                                "for this junction fit — %.0fs of %.0fs planned, ceiling %.0fs. "
                                "DROPPED: %s. Whatever room this frees is filled with generic "
                                "gap-fill adverts instead, so the rundown will not match what airs.",
                                len(kept), len(out), acc, planned_secs, ceiling,
                                "; ".join(Path(p).name for p in out if p not in kept))
                        else:
                            logger.info("Junction ad break: airing all %d scheduled advert(s) "
                                        "(%.0fs against a %.0fs ceiling)", len(kept), acc, ceiling)
                        out = kept
                    if out:
                        return out
                # No pre-resolved list at all (Control Desk 'force break', a
                # schedule built before junction_adverts existed, a slack-fill
                # gap) — draw live. Logged so "the rundown said X, air showed Y"
                # is never a mystery.
                logger.info("Advert break: nothing pre-resolved for this break — drawing live to a "
                            "%s ceiling", ("%.0fs" % self._advert_break_ceiling)
                            if self._advert_break_ceiling is not None else "default")
                return self._pick_break_adverts(_load_advert_rules(), self._advert_break_ceiling)
            if stype == "now_next":
                # A "now and next" promo card, resolved live against today's
                # schedule at the point the sequence plays.
                return self._build_now_next_step()
            if stype == "coming_up":
                # The multi-slide "coming up later" line-up (poster + voiced
                # narration per programme) from the current point in the day.
                return self._build_coming_up_step(int(step.get("count") or 3))
            if stype == "on_tomorrow":
                # A multi-slide preview of tomorrow's opening programmes.
                return self._build_tomorrow_step(int(step.get("count") or 3))
            if stype in ("ident", "ident_vo"):
                # A station ident: this exact clip, or one drawn from the
                # idents source when the step airs. What it SPEAKS is the
                # step's own `voice` — see _build_ident_vo_step. `ident_vo` is
                # normalised to `ident` on the way in and only reaches here if
                # that failed; it must still play rather than air nothing.
                return self._build_ident_vo_step(step)
            if stype in ("promo", "card"):
                # A Producer template — a promo or a caption card. The two are
                # the same machinery and differ only in which pool a RANDOM
                # pick draws from (producer.templates_in_pool).
                aid = step.get("asset_id")
                if step.get("pick") == "random":
                    aid = self._pick_producer_template(stype)
                    if not aid:
                        return []
                    step = {**step, "asset_id": aid}
                # A Producer template tagged as ANY of the weather kinds is
                # a weather card, however it was placed. Reached as a plain
                # `card` step it rendered with no forecast context (so the
                # {weather_*} tokens stayed unresolved) and then got the
                # DEFAULT card voice-over spoken over it — "Now on ETV,
                # it's <the next programme>". Reported on air 2026-08-03:
                # the weather card "plays the next slides announcement"
                # instead of the weather. Hand it to the `weather` branch,
                # which renders with the real figures and speaks the actual
                # forecast over it.
                #
                # All three kinds, not just 'weather'. The map and five-day
                # cards were added later with their own kinds, and this
                # check still named only the original — so dropping them
                # into a sequence as cards (the obvious way to build a
                # forecast run, and how the operator built theirs) gave a
                # map and an outlook with NO commentary, while the plain
                # weather card beside them spoke normally. Reported
                # 2026-08-05. The kind also decides which segment it is, so
                # each card gets the line that belongs to it: the map is
                # spoken as the wide shot, the outlook as the week ahead.
                #
                # Still reachable although the weather kinds are FURNITURE and
                # so are never drawn at random (producer.FURNITURE_KINDS): a
                # step that names one by hand is exactly how this station's
                # forecast run is built, and those steps still arrive here.
                _WEATHER_CARD_SEGMENTS = (("weather_map", "map"),
                                          ("weather_5day", "five_day"),
                                          ("weather", "today"))
                for _kind, _seg in _WEATHER_CARD_SEGMENTS:
                    if self._producer_template_has_kind(aid, _kind):
                        # An explicit `when` on the step still wins — the
                        # kind is the default, not an override.
                        return self._build_sequence_step_raw(
                            {**step, "type": "weather",
                             "when": step.get("when") or _seg}, _depth)
                # A clock design (tagged "clock" in Producer) is a clock: it
                # ticks, to the second, out of a reel built ahead of time. As a
                # still card it showed the minute it was rendered, and built
                # while the programme before played that could be half an hour
                # out. Never voiced, as before (_card_with_default_vo).
                if self._is_clock_card(step):
                    reel_clip = self._clock_reel_clip(step, template_id=aid, card=True)
                    if reel_clip:
                        return [reel_clip]
                # A sequence that's nothing but a closing card (no
                # fade/bumper/ad-break before it) never takes the
                # split/pre-build path in _play_programme_junction_inner
                # (that needs a non-empty body), so this is otherwise a
                # cold build on the junction's critical path. Use the
                # background-primed finished file when it matches this
                # junction's incoming programme — see
                # _prime_junction_card_async / _junction_card.
                if self._step_voice(step) == "default":
                    primed = self._junction_card
                    # The junction's own title, not the attribute: cards are
                    # built on the junction builder thread, which outlives
                    # _play_programme_junction's scope. See
                    # _pinned_junction_title.
                    pinned = self._pinned_junction_title()
                    if pinned and primed.get("key") == pinned:
                        built = (primed.get("files") or {}).get(aid)
                        if built and self._safe_exists(built):
                            logger.info("Using pre-primed junction card for %r", pinned)
                            return [built]
                f = self._render_producer_card_file(step)
                if not f:
                    return []
                return [self._card_with_default_vo(f, step)]
            if stype == "saved":
                # A saved sequence nested inside another one being built —
                # the "reusable building block" half of save/load; the
                # "run on demand" half is api_run_saved_sequence in app.py,
                # which just calls run_sequence(entry['steps']) directly.
                if _depth >= 4:
                    logger.warning("Saved-sequence nesting too deep, stopping at %r", step)
                    return []
                seq_id = step.get("sequence_id")
                if not seq_id:
                    return []
                import saved_sequences
                entry = saved_sequences.get_sequence(seq_id)
                if not entry:
                    return []
                out: List[str] = []
                for sub_step in saved_sequences.resolve_choices(entry.get("steps", [])):
                    out.extend(self._build_sequence_step(sub_step, _depth + 1))
                return out
            if stype == "fade":
                rules = _load_advert_rules()
                c = _ensure_blackout_clip(float(step.get("seconds") or rules.get("blackout_seconds", 0.5)))
                return [c] if c else []
            if stype == "clock":
                from playout.clock_ident import build_clock_ident
                # Generic face by default (config clock_style / per-step
                # "branded" override), matching the on-screen clock (#13).
                branded = step.get("branded")
                if branded is None:
                    branded = self._graphics_config().get("clock_style") == "branded"
                # Out of a reel built ahead, ticking to the real second — see
                # _clock_reel_clip. A long hold (a closedown clock) is a
                # one-off build as before, still static unless the step ticks.
                reel_clip = self._clock_reel_clip(step)
                if reel_clip:
                    return [reel_clip]
                try:
                    import producer
                    design = producer.clock_template_id()
                except Exception:  # noqa: BLE001
                    design = None
                m = build_clock_ident(_RENDER_CACHE_DIR, hold_seconds=float(step.get("seconds") or 6.0),
                                      branded=bool(branded), show_seconds=bool(step.get("show_seconds")),
                                      template_id=design)
                f = self._manifest_to_file(m) if m else None
                return [f] if f else []
            if stype == "teletext":
                import teletext_config
                if not teletext_config.enabled():
                    logger.info("Teletext step: this channel has no teletext service, so it airs nothing")
                    return []
                page = self._step_page(step)
                if page:
                    from playout.teletext_video import build_teletext_page_clip
                    secs = float(step.get("seconds") or 15.0)
                    # The carousel page is a TRIGGER, not a page — nothing
                    # resolves at 399, so a step naming it built nothing and
                    # simply vanished from the run with no warning. In a
                    # sequence it means what it means on the keypad: tour the
                    # range. Expand it into one clip per page that resolves.
                    span = self._carousel_range_for(int(page))
                    if span:
                        first, last = span
                        import teletext as _tt
                        files = []
                        pages_done = 0
                        for p in range(first, last + 1):
                            if (pages_done >= self._SEQ_CAROUSEL_MAX_PAGES
                                    or len(files) >= self._SEQ_CAROUSEL_MAX_CLIPS):
                                break
                            # Ask the page how many subpages it has and build
                            # every one. This used to hardcode subpage=1, so a
                            # four-page news story aired only its first page and
                            # the carousel moved on mid-article.
                            try:
                                data = _tt.resolve_page(p, 1, scheduler=self._scheduler)
                            except Exception:  # noqa: BLE001
                                data = None
                            if not data:
                                continue
                            total = max(1, int(data.get("total_subpages") or 1))
                            # Don't START an article the clip ceiling can't let
                            # us finish — being cut off mid-story is the very
                            # fault this is fixing, and stopping a page early is
                            # the same thing by another route. (Unless nothing
                            # has been built yet and one page alone exceeds the
                            # ceiling, where something beats nothing.)
                            if files and len(files) + total > self._SEQ_CAROUSEL_MAX_CLIPS:
                                break
                            built = 0
                            for sp in range(1, total + 1):
                                if len(files) >= self._SEQ_CAROUSEL_MAX_CLIPS:
                                    break
                                cm = build_teletext_page_clip(
                                    p, _RENDER_CACHE_DIR, subpage=sp, seconds=secs,
                                    scheduler=self._scheduler, media_scanner=self._scanner)
                                cf = self._manifest_to_file(cm) if cm else None
                                if cf:
                                    files.append(cf)
                                    built += 1
                            if built:
                                pages_done += 1
                        if files:
                            logger.info("Teletext step: page %s is the carousel — %d page(s) "
                                        "from %d-%d, %d clip(s) including subpages",
                                        page, pages_done, first, last, len(files))
                            return files
                        logger.warning("Teletext step: carousel page %s had nothing to tour in "
                                       "%d-%d — the step airs nothing", page, first, last)
                        return []
                    m = build_teletext_page_clip(
                        int(page), _RENDER_CACHE_DIR, subpage=int(step.get("subpage") or 1),
                        seconds=secs,
                        scheduler=self._scheduler, media_scanner=self._scanner)
                    if not m:
                        logger.warning("Teletext step: page %s did not resolve — the step airs "
                                       "nothing. (A page number that is not a real page, such as "
                                       "the subtitles page, has nothing to render.)", page)
                else:
                    from playout.teletext_video import build_teletext_loop
                    m = build_teletext_loop(_RENDER_CACHE_DIR, scheduler=self._scheduler,
                                            media_scanner=self._scanner,
                                            seconds_per_page=step.get("seconds"))
                f = self._manifest_to_file(m) if m else None
                return [f] if f else []
            if stype == "filler":
                # A short programme from the filler library, as an explicit
                # sequence step. Until now this could only happen implicitly, in
                # _play_slack_infill, when a gap happened to open up — the
                # Rundown could only call it "Gap — short programme or promo,
                # picked at air time" because nothing had chosen it in advance.
                # As a step it is schedulable, and as a POSSIBILITY it simply
                # doesn't play when there isn't room, which is what the operator
                # wants of a cartoon between programmes.
                #
                # `max_seconds` bounds what it will reach for. Without it a long
                # item picked inside a junction would eat the tail of the
                # programme the junction is introducing — the slot budget
                # (_estimate_step_seconds) can only reserve what it can predict.
                budget = float(step.get("max_seconds") or self._FILLER_STEP_MAX_SECONDS)
                f = self._pick_slack_short(int(budget))
                if not f:
                    logger.info("Sequence 'filler' step: nothing in the library fits %ds — skipping",
                                int(budget))
                    return []
                self._log_air("program", f)
                return [f]
            if stype == "weather":
                # The designated Producer "weather" card, rendered fresh so its
                # {weather_*} tokens carry the CURRENT forecast, and spoken over
                # with a line built from the same figures. Previously this card
                # kind existed but nothing automatic ever reached for it — it was
                # Control Desk manual only.
                import producer
                import weather_report
                # A real weather forecast is not one caption — it is a card for
                # now, moving on to a card for later or for tomorrow, with the
                # announcer talking across the change. `when` therefore takes a
                # LIST as well as a single value:
                #     {"type": "weather", "when": ["today", "tomorrow"]}
                # Each segment renders its own card and is spoken over with just
                # that segment's forecast, so the commentary follows the picture.
                when = step.get("when") or "today"
                segments = [when] if isinstance(when, str) else list(when)
                segments = [str(w).lower() for w in segments if str(w).strip()] or ["today"]

                explicit_vo = (step.get("voiceover") or "").strip()
                hold = step.get("seconds") or self._JUNCTION_CARD_HOLD_SECONDS
                out: List[str] = []
                # Which spoken details a segment may mention. Empty/absent =
                # everything, exactly as before.
                vo_parts = step.get("vo_parts") or None
                for i, seg in enumerate(segments):
                    # "map" and "five_day" are their own cards, each with its
                    # own Producer kind, so a forecast can run map -> today ->
                    # tomorrow -> outlook the way a real one did.
                    if seg in ("map", "chart", "weather_map"):
                        kind, heading = "weather_map", "Weather"
                    elif seg in ("five_day", "fiveday", "outlook", "week"):
                        kind, heading = "weather_5day", "The Outlook"
                    else:
                        seg = "tomorrow" if seg == "tomorrow" else "today"
                        kind = "weather"
                        heading = "Tomorrow" if seg == "tomorrow" else "Today"
                    # A card the primer already finished — render, voice and
                    # mux — goes straight to air. This is the difference
                    # between a forecast appearing at once and the junction
                    # sitting on a blank screen for 20-31 seconds a card, which
                    # is what it did on 2026-08-05 with only the LINE primed.
                    #
                    # Only when this step wants exactly what the primer built:
                    # its own hold would need a different render, a
                    # multi-segment run cuts between cards without fades, and
                    # anything with its own voiceover/vo_parts/mute is asking
                    # for a different soundtrack.
                    # ...and not when the step asks for a map of a particular
                    # time of day. The primer builds the map of NOW, so handing
                    # that to a step that asked for the morning would put the
                    # wrong weather on screen — the one failure worse than
                    # being slow.
                    if (len(segments) == 1 and not step.get("seconds") and not vo_parts
                            and not explicit_vo and self._step_voice(step) != "off"
                            and str(step.get("map_when") or "now").lower() == "now"):
                        ready = self._primed_weather_card(
                            self._weather_segment_key(seg if kind == "weather" else kind))
                        if ready:
                            logger.info("Weather card for %r was primed — airing it as-is", seg)
                            out.append(ready)
                            continue
                    # `segment` reaches the template as a token, so one design
                    # can title itself "TODAY" or "TOMORROW" per card instead of
                    # needing two templates. The differing context also gives
                    # each card its own cache key, so they don't collide.
                    # `map_when` picks WHICH map: now, this morning, this
                    # afternoon, tomorrow… One template serves them all — the
                    # step says which time it wants, so a forecast can run a
                    # morning map into an afternoon one without needing two
                    # near-identical designs to keep in step.
                    map_when = str(step.get("map_when") or "now").strip().lower()
                    ctx = {"segment": seg, "heading": heading}
                    if kind == "weather_map":
                        ctx["map_when"] = map_when
                        import teletext_feeds
                        label = teletext_feeds.MAP_WHEN_LABELS.get(map_when)
                        if label and not step.get("heading"):
                            ctx["heading"] = label
                    if kind == "weather_5day":
                        self._choose_outlook_range()
                    m = producer.render_for_context(
                        kind, ctx,
                        _RENDER_CACHE_DIR, hold_seconds=hold,
                        # Cards in a run CUT to one another. With the baked
                        # fades in, each segment dipped to black and came back
                        # up, which is not how a forecast looked. A single
                        # weather card keeps its fades, like every other card.
                        fades=(len(segments) == 1))
                    f = self._manifest_to_file(m) if m else None
                    if not f:
                        logger.info("Sequence 'weather' step: no Producer template is tagged "
                                    "%r — skipping that segment", kind)
                        continue
                    # An explicit `voiceover` on the step speaks once, over the
                    # first card only (the wrapper would otherwise repeat it on
                    # every one); the default is per-segment commentary.
                    if explicit_vo or self._step_voice(step) == "off":
                        out.append(f)
                        continue
                    # Prefer the line the primer already synthesised. Not just
                    # faster — with the late-line cap in force an unprimed line
                    # is refused rather than waited for, so re-deriving the
                    # wording here would silently cost the card its voice even
                    # though the audio was sitting in the cache. Only the
                    # default commentary is primed; a step with its own
                    # `vo_parts` is asking for something else and builds it.
                    seg_key = self._weather_segment_key(seg if kind == "weather" else kind)
                    line = None if vo_parts else self._primed_weather_line(seg_key)
                    if not line:
                        if kind == "weather_5day":
                            line = weather_report.spoken_five_day()
                        elif kind == "weather_map":
                            # The map is the wide shot: the announcer sets the
                            # scene over it rather than reading a column of
                            # figures.
                            # Since 2026-11-16 that scene is the REGION, read
                            # from the towns the map shows (spoken_map). A step
                            # asking for particular parts, or for a map of some
                            # other time than now, keeps the home-town line.
                            if vo_parts or map_when != "now":
                                line = weather_report.spoken_forecast(
                                    "today", vo_parts or ["condition", "wind", "warning"])
                            else:
                                line = weather_report.spoken_map()
                        else:
                            line = weather_report.spoken_forecast(seg, vo_parts)
                    if line:
                        # The junction's own path, where it matters most: with
                        # the late-line cap in force an unprimed forecast is
                        # REFUSED rather than waited for, so a card whose line
                        # was derived here used to go out silent. Assembling it
                        # from recordings takes a fraction of a second, which no
                        # deadline refuses. See weather_fragments.
                        try:
                            import weather_fragments
                            weather_fragments.ensure_audio(line, slot="sequence")
                        except Exception:  # noqa: BLE001
                            logger.debug("Weather fragments unavailable", exc_info=True)
                    out.append((self._clip_with_voiceover(f, line) or f) if line else f)
                return out
            if stype == "testcard":
                f = self._testcard_file()       # this channel's own
                return [f] if f else []
            if stype == "holder":
                # The designated Producer 'holder' card (or the ident/test-card
                # fallback) as an explicit sequence step — the same picture the
                # junction uses to cover a build, placeable on its own.
                f, _what = self._holder_file("programme_junction", wait=120.0)
                return [f] if f else []
            if stype == "standby":
                # Low-power "illusion of TV off": a frozen black frame or a
                # looping static clip. The turbo-enrichment coupling happens in
                # the PLAY path (_play_standby), not here — this just yields the
                # cheap clip to hold. mode: "black" (default) | "static".
                if (step.get("mode") or "black").lower() == "static":
                    c = _ensure_static_clip()
                else:
                    c = _ensure_blackout_clip(2.0)
                return [c] if c else []
            if stype in ("break_end_card", "break_resume_card"):
                # The "END OF PART N" / "PART N+1" break cards, resolved against
                # the live break context set by _play_break (part number +
                # programme still). Outside a break (no context) they still
                # render with sensible defaults so a preview isn't blank.
                ctx = getattr(self, "_break_ctx", None) or {}
                part = int(ctx.get("part_no") or 1)
                heading = (f"END OF PART {part}" if stype == "break_end_card"
                           else f"PART {part + 1}")
                f = self._break_card_file(heading, ctx.get("title"), ctx.get("source_path"))
                return [f] if f else []
            if stype == "startup_caption":
                from playout.startup_caption import ensure_startup_caption
                m = ensure_startup_caption(_RENDER_CACHE_DIR)
                f = self._manifest_to_file(m) if m else None
                return [f] if f else []
            if stype == "closedown":
                from playout.advert_planner import build_closedown
                now = datetime.now()
                day_name = now.strftime("%A").lower()
                cached = self._closedown
                precomputed = ((cached["text"], cached["audio"])
                               if cached.get("key") == day_name and cached.get("text") else None)
                # A saved sequence tagged "startup" REPLACES the generic
                # pre-transmission routine (caption then clock), the same way a
                # Producer card tagged with a kind replaces a built-in card.
                # build_closedown reserves room at the end of the gap so the
                # overnight loop stops short and the startup lands ON the first
                # programme's start; only what fills that room changes.
                startup_seq = None
                try:
                    import saved_sequences
                    startup_seq = saved_sequences.sequence_for_moment("startup", now)
                except Exception:  # noqa: BLE001 — fall back to the built-in
                    logger.exception("Could not check for a startup sequence")
                # Reserve the SAVED sequence's own length, not the built-in
                # routine's. This used to hold back caption+clock minutes (5 by
                # default) whatever the substitute actually was, so a longer
                # saved startup began late by the difference and lost its tail
                # at the programme boundary — a 10-minute sequence in front of a
                # 09:00 programme started at 08:55 and was cut, instead of
                # opening at 08:50.
                startup_override = None
                if startup_seq:
                    startup_override = sum(self._estimate_seq_step_seconds(s)
                                           for s in (startup_seq.get("steps") or []))
                    logger.info("Startup sequence %r reserved %.0fs (%.1f min) at the end of the "
                                "closedown gap, so it opens that far before the first programme",
                                startup_seq.get("name"), startup_override, startup_override / 60)
                pieces = build_closedown(self._scanner, _RENDER_CACHE_DIR, float(step.get("minutes") or 5),
                                         day_name=day_name,
                                         now_min=now.hour * 60 + now.minute, scheduler=self._scheduler,
                                         precomputed_closedown=precomputed,
                                         include_startup=not startup_seq,
                                         startup_seconds_override=startup_override)
                out = [f for f in (self._manifest_to_file(p) for p in pieces) if f]
                if startup_seq:
                    built = []
                    for sub in (startup_seq.get("steps") or []):
                        built.extend(self._build_sequence_step(sub, _depth + 1) or [])
                    if built:
                        # This path builds the steps itself rather than going
                        # through run_sequence, so the sequence's own music bed
                        # has to be applied here too or it would be silently
                        # dropped exactly where it is most wanted.
                        music = startup_seq.get("music") or {}
                        if music.get("enabled", True) and (music.get("source") or music.get("path")):
                            try:
                                from playout import music_bed
                                trk = music_bed.resolve_track(music, self._scanner)
                                if trk:
                                    built = music_bed.apply(built, trk,
                                                            float(music.get("volume_db", -12.0)))
                            except Exception:  # noqa: BLE001
                                logger.exception("Startup music bed failed; running without it")
                        logger.info("Closedown: startup routine replaced by saved sequence %r "
                                    "(%d clip(s))", startup_seq.get("name"), len(built))
                        out.extend(built)
                    else:
                        # An override that builds nothing would leave the gap
                        # ending on the loop with no start-up at all. Better the
                        # generic routine than silence.
                        logger.warning("Startup sequence %r built nothing — using the built-in "
                                       "routine instead", startup_seq.get("name"))
                        from playout.advert_planner import build_startup_sequence
                        out.extend(f for f in (self._manifest_to_file(p) for p in
                                               build_startup_sequence(_RENDER_CACHE_DIR,
                                                                      _load_advert_rules())) if f)
                return out
            if stype == "caption":
                text = (step.get("text") or "").strip()
                if not text:
                    return []
                from playout.continuity_voice import build_continuity_asset
                m = build_continuity_asset(text, _RENDER_CACHE_DIR, slot_key="sequence",
                                           graphic="card", scanner=self._scanner)
                f = self._manifest_to_file(m) if m else None
                return [f] if f else []
            if stype in ("programme", "film", "advert", "ident", "bumper"):
                path = step.get("path")
                # RANDOM: the step names a source rather than a file, and the
                # pick happens HERE, per airing — so a junction that runs three
                # times an evening gets three different idents. Picking at save
                # time would have frozen one file into the sequence and called
                # it random. Channel-aware, like every other draw from the
                # library (see _pick_from_source).
                if step.get("random") and step.get("source"):
                    item = self._pick_from_source(step["source"])
                    path = (item or {}).get("path")
                    if path:
                        logger.info("Sequence step '%s': random from %s -> %s",
                                    stype, step["source"], Path(path).name)
                    else:
                        logger.warning("Sequence step '%s' wanted a random file from "
                                       "%r and that source has nothing this channel "
                                       "may use. Nothing airs for this step.",
                                       stype, step["source"])
                        return []
                if path and step.get("window") and self._safe_exists(path):
                    from playout import film_window
                    framed = film_window.ensure(path)
                    if framed:
                        return [framed]
                if path and self._safe_exists(path):
                    # A silent library file closes the audio device and costs
                    # the NEXT clip its opening — see _with_silent_audio.
                    return [self._with_silent_audio(path)]
                # Returning [] SILENTLY here is how a junction sequence loses a
                # whole step with nothing in the log to show for it. Found live
                # 2026-07-29: every bumper step in both saved sequences pointed
                # at a bumpers folder on a share that does not exist on this
                # box (the real bumpers were under a different mount) — so no
                # sequence bumper had gone to air at all, and
                # the step still cost 12s of reserved room in the ad-break
                # sizing estimate.
                logger.warning("Sequence step '%s' has no playable file — %s. Nothing airs for this "
                               "step; fix its file in Producer -> Sequence Builder.", stype,
                               ("file missing: %s" % path) if path else "no path is configured")
                return []
            if stype == "producer":
                import producer
                # Render the template FRESH for right now, so a clock element
                # shows the air time instead of the time the template was saved
                # (the baked file_path clip is frozen at save time). Falls back
                # to that baked clip only if the fresh render fails.
                m = producer.render_template_by_id(
                    step.get("asset_id"), _RENDER_CACHE_DIR,
                    hold_seconds=float(step["seconds"]) if step.get("seconds") else None,
                    show_seconds=bool(step.get("show_seconds")))
                f = self._manifest_to_file(m) if m else None
                if f:
                    return [f]
                registry = producer.list_producer_templates()
                entry = next((a for a in registry if a.get("id") == step.get("asset_id")), None)
                path = entry.get("file_path") if entry else None
                return [path] if path and self._safe_exists(path) else []
        except Exception:  # noqa: BLE001
            logger.exception("Sequence step failed: %r", step)
        return []

    def run_sequence(self, steps: List[dict], music: Optional[dict] = None) -> dict:
        """Build every step in order and hold on the result — an instant
        switch is just a length-1 sequence; a built run is however many
        steps the operator assembled. Plays through once then loops the
        whole thing, same as every other Control Desk hold."""
        self._ensure_deps()
        try:   # an "or" between two steps: one of them, drawn for this run
            import saved_sequences
            steps = saved_sequences.resolve_choices(steps)
        except Exception:  # noqa: BLE001
            pass
        if not steps:
            return {"error": "No steps to run"}
        files: List[str] = []
        for step in steps:
            files.extend(self._build_sequence_step(step))
        if not files:
            return {"error": "Sequence produced nothing playable — check the steps (missing files, empty media sources?)"}

        # An optional music bed under the WHOLE run. Applied here, once the
        # clips exist, because it has to be sliced across them to stay
        # continuous — mixing a track into each clip on its own would restart
        # it at every card. See playout/music_bed.
        if music and music.get("enabled", True):
            try:
                from playout import music_bed
                track = music_bed.resolve_track(music, self._scanner)
                if track:
                    files = music_bed.apply(files, track,
                                            float(music.get("volume_db", -12.0)))
                    logger.info("Sequence music bed: %s under %d clip(s)",
                                Path(track).name, len(files))
                elif music.get("source") or music.get("path"):
                    logger.warning("Sequence music bed configured but no track resolved")
            except Exception:  # noqa: BLE001 — music must never stop the sequence
                logger.exception("Sequence music bed failed; running without it")
        # A lone ident ("play ident" from Control Desk / a one-ident button)
        # freezes on its last frame rather than looping the animation (#17). A
        # multi-step run or a dynamic promo keeps the old loop-until-returned.
        lone_ident = len(steps) == 1 and steps[0].get("type") in ("ident", "ident_vo")
        return self.hold(files, label="Sequence", freeze=lone_ident)

    def build_showreel(self, cards: bool = True, sequences: bool = True) -> dict:
        """Everything this channel has had MADE for it, back to back, once.

        A review reel: every Producer card and every saved sequence, built the
        same way they are built for air — cards through producer_card_file, so
        they animate and their clocks read now, and sequences through
        _build_sequence_step, so a step that picks an ident or an advert picks a
        real one. What comes out is what would go out, which is the only version
        of this worth watching.

        Scoped to the channel ON AIR, because that is whose furniture is being
        judged and whose sources the sequence steps draw from. Reviewing another
        channel's cards means putting that channel to air first.

        Ends with `then="schedule"` rather than looping: a reel you have to
        remember to stop is one that eventually gets left running.

        Returns the hold result with a `reel` manifest of what went in and what
        was skipped, so the UI can say "12 cards, 3 sequences" rather than
        leaving the operator to work out what they are watching."""
        self._ensure_deps()
        files: List[str] = []
        made: List[dict] = []
        skipped: List[dict] = []
        if cards:
            try:
                import producer
                for t in producer.list_producer_templates() or []:
                    tid, name = t.get("id"), t.get("name") or "Untitled card"
                    f = self.producer_card_file(tid) if tid else None
                    if f and self._safe_exists(f):
                        files.append(f)
                        made.append({"kind": "card", "name": name})
                    else:
                        skipped.append({"kind": "card", "name": name,
                                        "why": "nothing playable rendered"})
            except Exception:  # noqa: BLE001
                logger.exception("Showreel: could not list the Producer cards")
        if sequences:
            try:
                import saved_sequences
                for s in saved_sequences.list_sequences() or []:
                    name = s.get("name") or "Untitled sequence"
                    try:
                        built: List[str] = []
                        for step in (s.get("steps") or []):
                            built.extend(self._build_sequence_step(step))
                    except Exception:  # noqa: BLE001 — one bad sequence must not
                        # cost the rest of the reel; it is the most likely thing
                        # to fail, since a step can reference a missing file.
                        logger.exception("Showreel: sequence %r failed to build", name)
                        built = []
                    built = [f for f in built if f and self._safe_exists(f)]
                    if built:
                        files.extend(built)
                        made.append({"kind": "sequence", "name": name,
                                     "clips": len(built)})
                    else:
                        skipped.append({"kind": "sequence", "name": name,
                                        "why": "built nothing playable"})
            except Exception:  # noqa: BLE001
                logger.exception("Showreel: could not list the saved sequences")
        if not files:
            return {"error": "Nothing made for this channel yet — no Producer "
                             "cards or saved sequences that build to anything"}
        logger.info("Showreel: %d clip(s) — %s%s", len(files),
                    ", ".join(f"{m['kind']} {m['name']!r}" for m in made),
                    f" (skipped {len(skipped)})" if skipped else "")
        r = self.hold(files, label="Showreel", then="schedule")
        if "error" not in r:
            r["reel"] = {"clips": len(files), "made": made, "skipped": skipped}
        return r

    def _ensure_deps(self):
        if self._scanner is None:
            from media_scanner import MediaScanner
            from metadata_store import MetadataStore
            self._scanner = MediaScanner(Path("config/media_sources.json"),
                                         metadata_store=MetadataStore())
        if self._scheduler is None:
            from scheduler import ScheduleManager
            self._scheduler = ScheduleManager(Path("config/schedule.json"))

    def _ident_file(self) -> Optional[str]:
        """A random station ident/ID clip, played before a fresh programme.
        Seasonally-tagged idents (e.g. "christmas") are boosted while a
        matching season is active — see seasons.py."""
        # Channel-aware: a station with its own idents folder gets its own
        # idents, from the one shared "idents" source. See _pick_from_source.
        try:
            item = self._pick_from_source("idents", content_kind="idents")
            if item and item.get("path") and self._safe_exists(item["path"]):
                return item["path"]
        except Exception:  # noqa: BLE001
            pass
        return None

    def _bumper_file(self) -> Optional[str]:
        """A random 'break' bumper, played going into an advert break.
        Seasonally-tagged bumpers are boosted while a matching season is
        active — see seasons.py."""
        try:
            item = self._pick_from_source("bumpers", content_kind="bumpers")
            if item and item.get("path") and self._safe_exists(item["path"]):
                return item["path"]
        except Exception:  # noqa: BLE001
            pass
        return None

    def _real_break_points(self, source_path: Optional[str]) -> List[float]:
        """Real break points for this file — detected by the analysis
        pipeline, or hand-entered in the Library — from its metadata
        sidecar, if any. Authentic to where the original broadcast actually
        cut, rather than an evenly-paced guess."""
        if not source_path:
            return []
        raw: List[float] = []
        try:
            from metadata_store import MetadataStore, find_source_for_path
            found = find_source_for_path(getattr(self._scanner, "sources", {}), source_path)
            if found:
                source_name, source_root = found
                meta = MetadataStore().load(source_name, source_root, source_path)
                raw = [float(t) for t in (meta or {}).get("break_points") or []]
        except Exception:  # noqa: BLE001
            logger.debug("Could not look up break points for %s", source_path, exc_info=True)
        # PROGRAMME time: a recording with an inserted break left out has its
        # points moved up, and the place each block was cut from added — the
        # original broadcaster broke there, so ours goes there too.
        try:
            import inserted_breaks
            return inserted_breaks.content_break_points(
                source_path, raw, duration_cache.get_duration(source_path, probe=False, raw=True) or 0.0)
        except Exception:  # noqa: BLE001
            return raw

    # A programme must be at least this much longer than its leader for the
    # trim to be allowed. The arithmetic downstream works in "content length =
    # duration - leader", and an unreadable or not-yet-probed file can come
    # back as 0 or a couple of seconds — which would make the content length
    # zero and end the programme the instant it started. Far wider than any
    # probe error, and anything inside it keeps the untrimmed behaviour.
    _LEADER_MIN_CONTENT_SECS = 120.0

    def _leader_trim(self, source_path: Optional[str]) -> float:
        """How many seconds of technical leader to skip at the head of this
        file — 0.0 unless the facility is switched on AND a human has confirmed
        this file's boundary in the Library.

        The boundary is the END OF THE FIRST BLACK, which on a real Channel A tape
        leaves the station's own rainbow ident on air and only drops the
        engineering clock in front of it. Keeping period idents is the point of
        this station; see break_detection.detect_leader.

        Best-effort and silent on any failure: a sidecar that cannot be read
        over a sleeping share means "no trim", never an exception on the thread
        that is about to put a programme on air."""
        if not source_path:
            return 0.0
        try:
            import break_detection
            if not break_detection.leader_trimming_enabled():
                return 0.0
            from metadata_store import MetadataStore, find_source_for_path
            found = find_source_for_path(getattr(self._scanner, "sources", {}), source_path)
            if not found:
                return 0.0
            source_name, source_root = found
            meta = MetadataStore().load(source_name, source_root, source_path)
            end = break_detection.confirmed_leader_end(meta)
            if end <= 0:
                return 0.0
            total = duration_cache.get_duration(source_path) or 0.0
            if total < end + self._LEADER_MIN_CONTENT_SECS:
                logger.warning(
                    "Not trimming the %.1fs leader off %s: its duration reads as %.0fs, "
                    "which is not enough content behind the leader to trust. Airing it whole.",
                    end, Path(source_path).name, total)
                return 0.0
            logger.info("Trimming %.2fs of leader off '%s' (confirmed in the Library) — "
                        "it joins at the end of the first black, so any station ident "
                        "after it still airs.", end, Path(source_path).name)
            return end
        except Exception:  # noqa: BLE001
            logger.debug("Could not look up a leader for %s", source_path, exc_info=True)
            return 0.0

    def _graphics_config(self) -> dict:
        """The branding and furniture settings for the channel ON AIR.

        graphics_config.json is one of the SPLITTABLE files (channels.SPLITTABLE)
        — every channel may have its own DOG, aston and clock face — but the
        furniture below read `config/graphics_config.json` straight off disk,
        which is the SHARED file, i.e. the DEFAULT channel's. So the default
        channel's DOG went out over every channel whatever that channel's own
        settings said, and setting a DOG on a channel with a directory of its
        own appeared to do nothing at all. Reported 2026-08-13.

        The channel number is passed EXPLICITLY rather than left to
        channels.config_path's default, because playout must never be steered by
        a browser tab's X-Channel — see the note on channels._editing."""
        p = Path("config/graphics_config.json")
        try:
            import channels
            p = Path(channels.config_path("graphics_config.json", self._channel_number))
        except Exception:  # noqa: BLE001 — an unconfigured station has one channel
            pass
        try:
            return json.loads(p.read_text())
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def _dog_mode(gc: dict) -> str:
        """Single tri-state DOG setting: 'off' | 'text' | 'image'. Derives a
        default from the older dog_enabled/show_channel_logo pair so existing
        configs keep working, but dog_mode (set by the UI) always wins."""
        mode = gc.get("dog_mode")
        if mode in ("off", "text", "image"):
            return mode
        if gc.get("dog_enabled"):
            return "image"
        if gc.get("show_channel_logo") is False:
            return "off"
        return "text"

    # When the logo shows (graphics config "dog_show"):
    #   always       over everything the channel puts out, as it always has
    #   first        the first minute of each programme, and of each part after a
    #                break, then it goes
    #   first_faint  the same minute, then it stays, faintly
    # In the last two it is off over adverts, idents and cards: it says which
    # channel this programme is on, and an advert is not the channel's programme.
    # And with "dog_hide_closedown", never from the goodnight to the opening.
    _DOG_SHOW = ("always", "first", "first_faint")
    _closing_down = False
    _dog_lock = threading.RLock()
    _dog_gen = 0            # goes up whenever the logo is set again: an older timer then does nothing
    _dog_timer: Optional[threading.Timer] = None
    _dog_up = False         # whether it is on the screen
    _dog_programme: Optional[bool] = None   # what _set_dog was last told; None = taken off
    _dog_level = 1.0        # how much of its set strength the logo is drawn at just now

    @staticmethod
    def _dog_number(gc: dict, key: str, default: float, lo: float, hi: float) -> float:
        try:
            v = gc.get(key)
            return max(lo, min(hi, float(default if v is None or v == "" else v)))
        except (TypeError, ValueError):
            return default

    def _dog_strength(self, gc: dict) -> float:
        """1.0 solid, 0.1 barely there: the page shows it as transparency."""
        return self._dog_number(gc, "dog_opacity", 0.85, 0.05, 1.0)

    def _dog_ass(self, gc: dict, level: float = 1.0) -> Optional[str]:
        """ASS markup for the on-screen channel logo (DOG) — the station call
        sign in the top-right, drawn by mpv's OSD (GPU-composited, no re-encode)."""
        text = (gc.get("channel_short") or "").strip()
        if not text:
            import station_identity
            text = station_identity.short()
        if not text:
            return None
        # top-right, subtle, semi-transparent — the classic corner DOG. &H45& is
        # what the usual 0.85 strength has always looked like in text.
        strength = self._dog_strength(gc) * 0.73 / 0.85 * level
        alpha = max(0, min(255, round(255 * (1 - strength))))
        return "{\\an9\\fs30\\bord1.5\\shad0\\alpha&H%02X&}" % alpha + text

    @staticmethod
    def _card_ass(text: str) -> str:
        """Centered caption shown over the cut-to-black either side of a
        mid-programme break — "END OF PART 1" / "PART 2" — the same beat as
        the old engine's title cards, minus the programme-still thumbnail
        (this is drawn free by mpv's OSD, no per-use render)."""
        return "{\\an5\\fs64\\b1\\bord3\\shad2}" + text

    def _dog_look(self) -> dict:
        """The picture look as the player is wearing it over this file: one it has
        no time for goes without the curve (MpvIPC.look_apply)."""
        import picture_look
        look = picture_look.load(getattr(self, "_channel_number", None))
        fast = (getattr(self.mpv, "tape_shader", None)
                or picture_look.is_fast(getattr(self.mpv, "last_file", None)))
        return picture_look.light(look) if fast else look

    def _dog_picture(self, sw: int, sh: int) -> tuple:
        """Where the picture is on the screen, without its black borders."""
        d = self.mpv.get("osd-dimensions")
        try:
            left, top = max(0, int(d["ml"])), max(0, int(d["mt"]))
            w, h = sw - left - max(0, int(d["mr"])), sh - top - max(0, int(d["mb"]))
            if w > sw // 4 and h > sh // 4:
                return left, top, w, h
        except (KeyError, TypeError, ValueError):
            pass
        return 0, 0, sw, sh

    @staticmethod
    def _dog_shift(gc: dict) -> tuple:
        """How far the logo is moved from its corner, as parts of the picture's
        width and height: right and down are more than 0."""
        out = []
        for k in ("dog_shift_x", "dog_shift_y"):
            try:
                v = float(gc.get(k) or 0)
            except (TypeError, ValueError):
                v = 0.0
            out.append(min(max(v, -1.0), 1.0) if v == v else 0.0)
        return tuple(out)

    # The last few channels' logos, ready drawn, so that going back to one is at once.
    _dog_kept: Dict[tuple, tuple] = {}
    _DOG_KEEP, _DOG_KEEP_BYTES = 10, 12_000_000

    def _prepare_dog_frames(self, gc: dict, sw: int, sh: int):
        """Decode the DOG image into raw BGRA overlay frame(s), sized/positioned
        per the graphics config; cached so it's only rebuilt when something
        changes. A static PNG yields a single frame; an animated GIF/WEBP
        yields one per source frame with its own display duration. Returns
        (x, y, w, h, frames) where frames is [(raw_bgra_bytes, duration_ms), ...]."""
        img = gc.get("dog_image") or "graphics/dog.png"
        if not self._safe_exists(img):
            return None
        # It is laid over the picture, where the picture look does not reach it,
        # so the look is put on the logo itself: grey, lines and all.
        import picture_look
        look = self._dog_look()
        # On a curved set it stands inside the picture and bends with it, rather
        # than beside the glass in the black border of a 4:3 programme.
        picture = self._dog_picture(sw, sh) if look["curve"] else (0, 0, sw, sh)
        try:
            key = (img, Path(img).stat().st_mtime, gc.get("dog_scale"),
                   gc.get("dog_position"), gc.get("dog_opacity"),
                   gc.get("dog_margin"), self._dog_shift(gc), sw, sh, picture,
                   picture_look.logo_key(look))
        except OSError:
            return None
        if getattr(self, "_dog_key", None) == key:
            return self._dog_prepared
        kept = self._dog_kept.get(key)
        if kept:                # another channel's, or this one's from before
            self._dog_prepared, self._dog_key = kept, key
            return kept
        try:
            from PIL import Image, ImageSequence
            scale = float(gc.get("dog_scale") or 0.12)
            opacity = self._dog_strength(gc)
            margin = int(float(gc.get("dog_margin") or 0.03) * sw)
            src = Image.open(img)
            animated = getattr(src, "is_animated", False)
            pos = gc.get("dog_position") or "top-right"
            px, py, pw, ph = picture
            w = h = None
            frames = []
            for frame in ImageSequence.Iterator(src):
                im = frame.convert("RGBA")
                if w is None:
                    w = max(16, int(scale * sw))
                    h = max(1, round(w * im.height / im.width))
                    x = px + ((pw - w - margin) if "right" in pos else margin)
                    y = py + ((ph - h - margin) if "bottom" in pos else margin)
                    # Moved by hand from there, but never off the picture.
                    right, down = self._dog_shift(gc)
                    x = max(px, min(px + pw - w, x + round(right * pw)))
                    y = max(py, min(py + ph - h, y + round(down * ph)))
                im = picture_look.on_logo(im.resize((w, h)), look, y - py, ph)
                im, at_x, at_y = picture_look.bend(im, look, x, y, picture)
                if opacity < 1.0:
                    im.putalpha(im.getchannel("A").point(lambda p: int(p * opacity)))
                # mpv wants the colours already multiplied by the alpha ("RGBa").
                # Handed plain RGBA it ADDS the full colour to the picture, and
                # the logo looks solid whatever its strength is set to.
                r, g, b, a = im.convert("RGBa").split()
                raw_bytes = Image.merge("RGBA", (b, g, r, a)).tobytes()
                duration_ms = frame.info.get("duration", 100) if animated else 0
                frames.append((raw_bytes, max(20, duration_ms)))
            w, h = im.size
            self._dog_prepared = (at_x, at_y, w, h, frames)
            self._dog_key = key
            if len(frames) * w * h * 4 <= self._DOG_KEEP_BYTES:
                self._dog_kept = dict([*self._dog_kept.items(), (key, self._dog_prepared)][-self._DOG_KEEP:])
            return self._dog_prepared
        except Exception:  # noqa: BLE001
            logger.exception("DOG image prepare failed")
            return None

    def _start_dog_anim(self, x: int, y: int, w: int, h: int, frames: list):
        """Cycle an animated DOG's frames onto the mpv overlay on a background
        thread, timed by each frame's own GIF/WEBP duration. Re-entrant: a
        call with the already-running sequence is a no-op, so repeated
        _set_dog() calls (e.g. every hold-file load) don't restart/flicker it."""
        key = (x, y, w, h, id(frames))
        if (getattr(self, "_dog_anim_key", None) == key
                and getattr(self, "_dog_anim_thread", None)
                and self._dog_anim_thread.is_alive()):
            return
        self._stop_dog_anim()
        self.mpv.command("overlay-remove", 0)
        self._dog_anim_key = key
        stop = threading.Event()
        self._dog_anim_stop_event = stop

        def loop():
            i = 0
            while not stop.is_set() and not self._stop.is_set():
                data, duration_ms = frames[i % len(frames)]
                raw = self._overlay_bytes("/tmp/tvstation-dog.bgra",
                                          self._dog_at_level(data, self._dog_level))
                self.mpv.command("overlay-add", 0, x, y, raw, 0, "bgra", w, h, w * 4)
                stop.wait(max(0.02, duration_ms / 1000.0))
                i += 1

        self._dog_anim_thread = threading.Thread(target=loop, daemon=True, name="dog-anim")
        self._dog_anim_thread.start()

    def _stop_dog_anim(self):
        ev = getattr(self, "_dog_anim_stop_event", None)
        if ev:
            ev.set()
            # Let the frame it is drawing finish, or that frame can land after
            # the caller has taken the logo off, and stay there.
            t = getattr(self, "_dog_anim_thread", None)
            if t and t.is_alive() and t is not threading.current_thread():
                t.join(0.5)
        self._dog_anim_key = None

    @staticmethod
    def _dog_at_level(data: bytes, level: float) -> bytes:
        """The same logo, weaker. All four channels together, because the
        colours are already multiplied by the alpha."""
        if level >= 0.999:
            return data
        return data.translate(bytes(int(v * max(0.0, level)) for v in range(256)))

    def _clear_dog(self):
        """Take the logo off, and make sure nothing timed puts it back."""
        with self._dog_lock:
            self._dog_new_turn()
            self._dog_programme = None
            self._dog_off()

    def logo_changed(self):
        """The logo's settings, or the picture look, were changed while the channel
        is on: show them now. If it has a time to be up for, that starts again, so
        that both its strengths are seen. Over an advert it waits, as it does."""
        with self._dog_lock:
            if self._dog_programme is not None:
                self._set_dog(self._dog_programme)

    def picture_shape_found(self, path: str, crop: str):
        """picture_box.py has just found the real picture inside `path`: if that is
        on now, show it so, and move the logo to it."""
        if self.mpv.zoom_if_on_air(path, crop):
            self.logo_changed()

    def set_picture_lower(self, percent: float) -> bool:
        """Start the picture this far down the screen, while the programme plays,
        and move the logo with it. False if the player would not."""
        r = self.mpv.command("set_property", "video-margin-ratio-top", round(percent / 100.0, 3))
        if not r or r.get("error") != "success":
            return False
        self.logo_changed()
        return True

    def _dog_follow(self, gen: int, tries: int = 4):
        """On a curved set the logo stands in the picture, and a file just loaded
        may not have its shape yet when the logo goes up. Look again, and move it."""
        try:
            with self._dog_lock:
                if gen != self._dog_gen or self._stop.is_set():
                    return
                gc = self._graphics_config()
                if self._dog_mode(gc) != "image" or not self._dog_look()["curve"]:
                    return
                if self._dog_up:
                    was = getattr(self, "_dog_key", None)
                    self._prepare_dog_frames(gc, int(self.mpv.get("osd-width") or 1920),
                                             int(self.mpv.get("osd-height") or 1080))
                    if getattr(self, "_dog_key", None) != was:
                        self._set_dog_inner(gc, self._dog_level)
            if tries > 1:
                t = threading.Timer(1.0, self._dog_follow, (gen, tries - 1))
                t.daemon, t.name = True, "dog-follow"
                t.start()
        except Exception:  # noqa: BLE001 — a logo must never trouble the programme under it
            logger.exception("Could not move the logo")

    def _dog_new_turn(self):
        """Whatever the logo was waiting to do, it no longer is."""
        self._dog_gen += 1
        if self._dog_timer:
            self._dog_timer.cancel()
            self._dog_timer = None

    def _dog_off(self):
        self._dog_up = False
        self._stop_dog_anim()
        self.mpv.command("overlay-remove", 0)
        self.mpv.command("osd-overlay", 1, "none", "")

    def _dog_belongs_here(self) -> bool:
        """Whether the channel's mark belongs over what is currently on screen.

        A DOG is a watermark on a channel's OUTPUT. Teletext is the text
        service with the picture switched off, and the interlude static is the
        television hunting between stations — neither is the channel's output,
        and no station ever put its mark on either. _play_hold re-applies the
        DOG on every pass, so without this it went up over both. Reported
        2026-08-13.

        Read off the hold label, the same test teletext_on already uses for the
        number keys: the hold is self-clearing, so when the text or the snow
        goes, the mark comes back on its own with the next pass."""
        try:
            if self._hold_files is None:
                return True
            # Catch-up (played from the guide) is a recording, not this
            # channel's live output — and it is often ANOTHER channel's
            # programme, so this channel's mark over it is simply wrong.
            # Catch-up is the only hold that uses then="guide". (2026-12-02)
            if getattr(self, "_hold_then", None) == "guide":
                return False
            label = str(self._hold_label or "")
            return not (label.startswith("Teletext ")
                        or label.startswith(self._CHANNEL_HOLD_PREFIX))
        except Exception:  # noqa: BLE001 — never lose the DOG to this test
            return True

    def _set_dog(self, programme: bool = False):
        """Apply the corner logo, then put back anything else a loadfile drops.

        `programme` says a programme (or the next part of one) has just come up,
        which is when the logo's minute starts if it is set to show for one.

        A thin wrapper so the restore runs whichever of the body's several
        exits is taken. It is called after every loadfile in the engine, which
        makes it the natural (and only) place to re-assert a persistent
        overlay; `finally` so a DOG that can't be drawn doesn't also cost the
        viewer the MUTE indicator."""
        try:
            with self._dog_lock:
                self._dog_new_turn()
                self._dog_programme = programme
                gc = self._graphics_config()
                show = gc.get("dog_show")
                if (self._closing_down and gc.get("dog_hide_closedown")) or self._news_playing():
                    self._dog_off()         # (the news has the station's name on every page)
                elif show not in self._DOG_SHOW or show == "always":
                    self._set_dog_inner(gc)
                elif not programme:
                    self._dog_off()
                else:
                    self._set_dog_inner(gc)
                    t = threading.Timer(self._dog_number(gc, "dog_first_seconds", 60, 5, 1800),
                                        self._dog_minute_over, (self._dog_gen,))
                    t.daemon, t.name = True, "dog-minute"
                    self._dog_timer = t
                    t.start()
                if self._dog_up:
                    self._dog_follow(self._dog_gen)
        finally:
            self._restore_mute_osd()

    _DOG_FADE_STEPS = 10
    _DOG_FADE_SECS = 1.0

    def _dog_minute_over(self, gen: int):
        """The logo's minute is up: fade it to faint, or away. Every step checks
        that nothing has set the logo again since (a break, a new programme, a
        channel change): whoever did that owns it now."""
        try:
            gc = self._graphics_config()
            faint = 0.0
            if gc.get("dog_show") == "first_faint":
                faint = min(1.0, self._dog_number(gc, "dog_faint_opacity", 0.25, 0.05, 1.0)
                            / self._dog_strength(gc))
            elif gc.get("dog_show") != "first":
                return      # set back to "all the time" during the minute
            for i in range(1, self._DOG_FADE_STEPS + 1):
                with self._dog_lock:
                    if gen != self._dog_gen or self._stop.is_set():
                        return
                    if i == self._DOG_FADE_STEPS and faint <= 0:
                        self._dog_off()
                    else:
                        self._set_dog_inner(gc, 1 - (1 - faint) * i / self._DOG_FADE_STEPS, fading=True)
                time.sleep(self._DOG_FADE_SECS / self._DOG_FADE_STEPS)
        except Exception:  # noqa: BLE001 — a logo must never trouble the programme under it
            logger.exception("Logo fade failed")

    def _set_dog_inner(self, gc: dict, level: float = 1.0, fading: bool = False):
        self._dog_level = level
        mode = self._dog_mode(gc) if self._dog_belongs_here() else "off"
        if mode == "off":
            self._dog_off()
            return
        self._dog_up = True
        if mode == "image":
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            d = self._prepare_dog_frames(gc, sw, sh)
            if d:
                x, y, w, h, frames = d
                self.mpv.command("osd-overlay", 1, "none", "")
                if len(frames) > 1:
                    self._start_dog_anim(x, y, w, h, frames)
                else:
                    self._stop_dog_anim()
                    raw = self._overlay_bytes("/tmp/tvstation-dog.bgra",
                                              self._dog_at_level(frames[0][0], level))
                    if not fading:      # taking it down between steps would flicker
                        self.mpv.command("overlay-remove", 0)
                    self.mpv.command("overlay-add", 0, x, y, raw, 0, "bgra", w, h, w * 4)
                return
            # image mode but the file's missing/unreadable — fall through to
            # text rather than silently showing nothing.
        self._stop_dog_anim()
        self.mpv.command("overlay-remove", 0)   # clear any png overlay
        ass = self._dog_ass(gc, level)
        if ass is not None:
            self.mpv.command("osd-overlay", 1, "ass-events", ass, 1280, 720)
        else:
            self.mpv.command("osd-overlay", 1, "none", "")

    _PROG_TYPES = ("programs", "program", "programme", "films", "film")

    # -- rolling news (newsroom/) ------------------------------------------------
    _edition: Optional[tuple] = None    # the half hour being played, and its channel
    _news_on: Optional[int] = None      # the channel, in a slot of rolling news

    def _latest_news(self, slot: dict) -> dict:
        """A slot of rolling news with the newest half hour there is in it; any other as it is."""
        self._edition = self._news_on = None
        if slot.get("news") != "bulletin" and not slot.get("carries"):
            return slot
        import channels
        from newsroom import carry, wheel
        number = self._news_on = channels.current_number()
        if slot.get("carries"):                     # another channel's, on this one
            slot, number = carry.live(slot, number, datetime.now())
            self._news_on = number
            if number is None:
                return slot
        else:
            slot = wheel.live(slot, number, datetime.now())
        if slot.get("edition"):
            self._edition = (slot["edition"], number)
        self._follow_news()
        return slot

    def _news_playing(self) -> Optional[tuple]:
        """(the half hour, its channel) while that is what is on the screen; (None, its channel)
        while it is the cards that say there will be news."""
        ed, on = self._edition, self._news_on
        if on is None or self._hold_files is not None:
            return None
        file = self.mpv.last_file
        if ed and file == ed[0]["file"]:
            return ed
        from newsroom import studio
        return (None, on) if studio.is_cards(on, file) else None

    def _follow_news(self) -> None:
        t = getattr(self, "_news_strip", None)
        if t is None or not t.is_alive():
            from newsroom.strip import Strip
            strip = Strip(self.mpv, self._overlay_bytes, self._news_playing)
            self._news_strip = threading.Thread(target=strip.run, args=(self._stop,), daemon=True, name="news-strip")
            self._news_strip.start()

    def _note_next_programme(self, slots: List[dict], idx: int) -> None:
        """Tell saved_sequences which programme is coming up, with its Library
        tags, so a junction sequence set to "before programmes tagged news"
        is chosen for it wherever it is scheduled."""
        try:
            import saved_sequences
            nxt = next((s for s in slots[idx + 1:] if s.get("type") in self._PROG_TYPES
                        and (s.get("media") or s.get("path"))), None)
            if not nxt:
                saved_sequences.set_next_programme(None, ())
                return
            media = nxt.get("media") or nxt.get("path")
            tags = self._scanner.tags_for_path(media) if (self._scanner and media) else set()
            saved_sequences.set_next_programme(nxt.get("title"), tags, start=nxt.get("time"))
        except Exception:  # noqa: BLE001
            logger.debug("Could not note the next programme", exc_info=True)

    def _next_programme_title(self, slots: List[dict], idx: int) -> Optional[str]:
        from title_utils import clean_title
        for s in slots[idx + 1:]:
            if s.get("type") in self._PROG_TYPES and (s.get("media") or s.get("path")):
                return clean_title(s.get("title"))
        return None

    # -- "Coming up next" lower-third aston ------------------------------------
    _ASTON_LEAD_SECONDS = 30    # fallback lead time if graphics_config sets none
    # A DEDICATED overlay-add id — DOG uses 0, the live-teletext sustain loop
    # uses 1 (see _sustain_teletext_live), so this stays clear of both.
    _ASTON_OVERLAY_ID = 2
    _ASTON_FONT = "fonts/Courier-Bold.ttf"   # same as title_card/start-up/break cards
    # Same house palette as playout/title_card.py, for visual consistency
    # with every other generated graphic on the station.
    _ASTON_NAVY = (10, 20, 32)
    _ASTON_AMBER = (240, 168, 48)
    _ASTON_CREAM = (245, 240, 225)
    _ASTON_SIZES = {"small": 0.8, "medium": 1.0, "large": 1.5}

    def _aston_bgra(self, title: str, sw: int, sh: int, eyebrow: str = "COMING UP NEXT") -> Optional[bytes]:
        """The lower-third "COMING UP NEXT / <title>" band as a full-screen
        BGRA bitmap, sized sw×sh, for mpv's overlay-add — a navy semi-
        transparent band with an amber accent edge, an amber eyebrow and the
        cream programme name.

        This does the SAME visual job the old `osd-overlay`/ass-events aston
        did, but drawn as a bitmap and composited via overlay-add instead —
        the mechanism the DOG logo and teletext already use successfully on
        this hardware. `osd-overlay`'s ass-events format was confirmed live
        (2026-07-26) to be silently accepted by mpv (no error, a valid
        bounding box even) but never actually rendered on this DRM output —
        while overlay-add's raw-bitmap path does, so that's what every
        on-screen graphic here should use, not just DOG/teletext."""
        try:
            from PIL import Image, ImageDraw, ImageFont
            # One line per newline, each already formatted "HH:MM Title" by the
            # caller. Whitespace is collapsed WITHIN a line but newlines are
            # kept — they used to be collapsed too, which is why the band could
            # only ever say one thing and Now & Next came out as a single
            # "now → next" run rather than a listing.
            lines = [" ".join(l.split()) for l in str(title or "").split("\n")]
            lines = [l for l in lines if l] or [""]
            t = lines[0]
            # Everything is a share of the screen's height, and the same size however
            # many lines there are. Room is left at the foot: a set that crops the
            # edge of the picture used to take the bottom off the name.
            n = len(lines)
            k = self._ASTON_SIZES.get(str(self._graphics_config().get("coming_up_aston_size") or ""), 1.0)
            line_h = int(sh * 0.046 * k)
            name_top = int(sh * (0.014 + 0.032 * k))
            band_h = name_top + line_h * n + int(sh * 0.024)
            band_y0 = sh - band_h
            accent_w = max(4, int(sw * 0.006))
            pad_x = int(sw * 0.0375)
            img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            draw.rectangle([0, band_y0, sw, sh], fill=self._ASTON_NAVY + (216,))
            draw.rectangle([0, band_y0, accent_w, sh], fill=self._ASTON_AMBER + (64,))
            has_font = Path(self._ASTON_FONT).exists()
            f_eyebrow = (ImageFont.truetype(self._ASTON_FONT, int(sh * 0.022 * k))
                        if has_font else ImageFont.load_default())
            f_name = (ImageFont.truetype(self._ASTON_FONT, int(sh * 0.034 * k))
                     if has_font else ImageFont.load_default())
            eyebrow_y = band_y0 + int(sh * 0.014)
            draw.text((pad_x, eyebrow_y), eyebrow, font=f_eyebrow,
                      fill=self._ASTON_AMBER + (255,))
            # Trim to fit the available width rather than a fixed character
            # count — a bold condensed name and a wide one differ a lot. The
            # ellipsis is reserved from the start of the trim loop (not
            # appended after), so the FINAL string — with the "…" already
            # on it — is what's checked against max_w, never overflowing.
            max_w = sw - pad_x * 2

            def _fit(s: str) -> str:
                if draw.textlength(s, font=f_name) <= max_w:
                    return s
                while s and draw.textlength(s + "…", font=f_name) > max_w:
                    s = s[:-1]
                return (s.rstrip() + "…") if s else "…"

            # Lines sit under the eyebrow, evenly spaced. Times and titles are
            # already in the strings, so a two-line band reads as a listing:
            #   01:05  The Golden Girls
            #   01:35  Saltwater
            name_y = band_y0 + name_top
            for i, line in enumerate(lines):
                draw.text((pad_x, name_y + i * line_h), _fit(line), font=f_name,
                          fill=self._ASTON_CREAM + (255,))
            r, g, b, a = img.split()
            return Image.merge("RGBA", (b, g, r, a)).tobytes()
        except Exception:  # noqa: BLE001
            logger.exception("Aston bitmap render failed")
            return None

    def _aston_config(self) -> dict:
        """Read graphics_config.json's aston settings, once per arm attempt —
        cheap (a small JSON file), so no caching. `tags` empty means no
        restriction (shows for any programme); `start`/`end` "00:00"/"23:59"
        means no time restriction either — both are the pre-existing
        behaviour, so an unconfigured station is unaffected."""
        gc = self._graphics_config()
        return {
            "enabled": bool(gc.get("coming_up_aston", True)),
            "lead_seconds": float(gc.get("coming_up_aston_lead_seconds") or self._ASTON_LEAD_SECONDS),
            "tags": [t.strip().lower() for t in (gc.get("coming_up_aston_tags") or []) if t and t.strip()],
            "start": gc.get("coming_up_aston_start") or "00:00",
            "end": gc.get("coming_up_aston_end") or "00:00",
            "template_id": gc.get("aston_template_id") or "",
            "display_seconds": float(gc.get("coming_up_aston_display_seconds") or 0),
        }

    def _aston_enabled(self) -> bool:
        return self._aston_config()["enabled"]

    @staticmethod
    def _aston_time_ok(start_str: str, end_str: str) -> bool:
        """Is `now` inside the configured [start, end) window? Handles a
        window that wraps past midnight (e.g. 18:00-02:00). Equal start/end
        (the default) means "always" — no restriction."""
        try:
            now_min = datetime.now().hour * 60 + datetime.now().minute
            sh, sm = (int(x) for x in start_str.split(":"))
            eh, em = (int(x) for x in end_str.split(":"))
            s, e = sh * 60 + sm, eh * 60 + em
            if s == e:
                return True
            if s < e:
                return s <= now_min < e
            return now_min >= s or now_min < e   # wraps past midnight
        except Exception:  # noqa: BLE001
            return True

    def _arm_aston(self, media_path: str, source_path: Optional[str] = None) -> None:
        """Arm the coming-up-next aston for the programme now starting: show it
        `lead_seconds` before the file ends, naming _pending_next_title.
        No-op (and disarmed) when disabled, outside the configured time
        window, the CURRENTLY AIRING programme doesn't carry a configured
        tag (tags empty = no restriction), there's no known next programme,
        or the file is too short to bother / has no probeable duration."""
        self._clear_aston()
        cfg = self._aston_config()
        title = self._pending_next_title
        if not title or not cfg["enabled"]:
            logger.debug("Aston not armed: next_title=%r enabled=%s (%s)",
                        title, cfg["enabled"], Path(media_path).name)
            return
        if not self._aston_time_ok(cfg["start"], cfg["end"]):
            logger.debug("Aston not armed: outside configured window %s-%s (%s)",
                        cfg["start"], cfg["end"], Path(media_path).name)
            return
        if cfg["tags"]:
            item_tags = self._scanner.tags_for_path(source_path or media_path) if self._scanner else set()
            if not (set(cfg["tags"]) & item_tags):
                logger.debug("Aston not armed: %s has tags %s, none of configured %s",
                            Path(media_path).name, sorted(item_tags), cfg["tags"])
                return
        # In FILE time, because the trigger is compared with the player's
        # position: where the programme ends, which is before any inserted
        # break left at the end of the recording (never played).
        import inserted_breaks
        dur = inserted_breaks.content_end_file(
            media_path, duration_cache.get_duration(media_path, raw=True) or 0)
        lead = cfg["lead_seconds"]
        if dur <= lead + 10:
            logger.debug("Aston not armed: duration=%.1fs too short for %s",
                        dur, Path(media_path).name)
            return
        self._aston = {"title": title, "trigger": dur - lead, "shown": False,
                       "template_id": cfg["template_id"], "display_seconds": cfg["display_seconds"]}
        logger.info("Aston armed: next=%r trigger=%.0fs (duration=%.0fs) for %s",
                   title, self._aston["trigger"], dur, Path(media_path).name)

    def _aston_tick(self) -> None:
        """Cheap per-poll check (called from the play loops): once the current
        file passes the trigger position, draw the aston band (one-shot). If
        a display duration is configured, a later tick removes it again once
        that many seconds have passed — otherwise (display_seconds=0) it just
        stays up the way it always has, until _clear_aston runs at the
        junction."""
        a = self._aston
        if not a:
            return
        # Auto-hide FIRST, and on the wall clock — see the display check below
        # for why, and so a band can still time out while whatever's on screen
        # has no time-pos at all (a Control Desk hold, a still).
        if a.get("shown") and not a.get("hidden"):
            display = a.get("display_seconds") or 0
            if display > 0 and time.time() - (a.get("shown_wall") or 0) >= display:
                try:
                    self.mpv.command("overlay-remove", self._ASTON_OVERLAY_ID)
                except Exception:  # noqa: BLE001
                    pass
                a["hidden"] = True
                return
        pos = self.mpv.get("time-pos")
        if pos is None:
            return
        if not a["shown"]:
            if pos < a["trigger"]:
                return
            try:
                sw = int(self.mpv.get("osd-width") or 1920)
                sh = int(self.mpv.get("osd-height") or 1080)
                bgra = None
                tmpl_id = a.get("template_id")
                if tmpl_id:
                    try:
                        import producer
                        bgra = producer.render_aston_bgra(tmpl_id, a["title"], sw, sh)
                    except Exception:  # noqa: BLE001 -- fall back to built-in
                        logger.exception("Aston Producer template render failed (id=%r), falling back", tmpl_id)
                        bgra = None
                if not bgra:
                    bgra = self._aston_bgra(a["title"], sw, sh)
                if bgra:
                    raw = self._overlay_bytes("/tmp/tvstation-aston.bgra", bgra)
                    self.mpv.command("overlay-remove", self._ASTON_OVERLAY_ID)
                    self.mpv.command("overlay-add", self._ASTON_OVERLAY_ID, 0, 0,
                                     raw, 0, "bgra", sw, sh, sw * 4)
                    logger.info("Aston shown: %r at pos=%.0fs", a["title"], pos)
                    a["shown_at"] = pos
                    a["shown_wall"] = time.time()
            except Exception:  # noqa: BLE001 — never let an overlay glitch break playout
                logger.exception("Coming-up aston overlay failed")
            a["shown"] = True
            return
        # NB the auto-hide is handled at the top of this method, against the WALL
        # CLOCK rather than time-pos. It used to compare `pos - shown_at`, both
        # positions within the CURRENT FILE — so the moment the clip changed (or
        # a held clip looped) pos reset to ~0, the difference went negative, and
        # the band could never reach its display duration. It then sat on screen
        # until the next junction's _clear_aston, which is what "the Now & Next
        # banner won't go away" was.

    def _clear_aston(self) -> None:
        """Remove the aston band and disarm it (called when the programme ends,
        before the junction)."""
        if self._aston is not None:
            try:
                self.mpv.command("overlay-remove", self._ASTON_OVERLAY_ID)
            except Exception:  # noqa: BLE001
                pass
        self._aston = None

    # How long a MANUALLY triggered "Now & Next" flash stays up — independent
    # of the automatic pre-programme-end banner's configured display_seconds,
    # which can be 0 ("stays up until the programme ends") and would leave a
    # manual flash on screen for the rest of the show.
    _NOW_NEXT_FLASH_SECONDS = 10.0

    @staticmethod
    def _listed_time(slot: dict) -> str:
        """A slot's start as it should APPEAR on screen — rounded the same way
        the announcer says it and the listings print it (listing_times), so the
        band agrees with "at five past one" rather than showing the schedule's
        internal 01:07."""
        t = str((slot or {}).get("time") or "").strip()
        if not t:
            return ""
        try:
            import listing_times
            return listing_times.round_for_air(t) or t
        except Exception:  # noqa: BLE001
            return t

    def show_now_next_aston(self) -> dict:
        """Control Desk keypad action: flash the aston band right now with
        BOTH what's on and what's next, instead of waiting for the automatic
        near-the-end trigger. Reuses the same renderer/overlay as the
        automatic banner (a Producer template if one's designated, else the
        built-in look) with a "NOW & NEXT" eyebrow and a combined title, and
        hands off to the normal _aston_tick auto-hide machinery so it clears
        itself after _NOW_NEXT_FLASH_SECONDS without any separate timer."""
        try:
            slots, idx = self._todays_slots_now_idx()
        except Exception:  # noqa: BLE001
            logger.exception("Now & Next: could not read today's schedule")
            return {"error": "Could not read the schedule"}
        cur = self._current_programme_slot(slots, idx)
        upcoming = self._upcoming_programme_slots(slots, idx, 1)
        from title_utils import clean_title
        # Now, and next: two lines, never more. "HH:MM Title", starting with
        # what is on now. It used to be a single "now → next" run with no
        # times, which read as only naming the next thing — and said nothing at
        # all when `cur` was None (during a junction, when the last programme
        # has ended and the next has not begun, which is exactly when someone
        # presses this).
        rows = []
        if cur:
            rows.append((self._listed_time(cur), clean_title(cur.get("title"))))
        for s in upcoming:
            rows.append((self._listed_time(s), clean_title(s.get("title"))))
        rows = [(t, n) for t, n in rows if n]
        if not rows:
            return {"error": "Nothing to show"}
        text = "\n".join(f"{t}  {n}" if t else n for t, n in rows)
        now_title = clean_title(cur.get("title")) if cur else None
        next_title = clean_title(upcoming[0].get("title")) if upcoming else None
        heading = "NOW & NEXT" if cur and upcoming else "ON NOW" if cur else "COMING UP NEXT"
        if not self._flash_aston(text, heading, self._NOW_NEXT_FLASH_SECONDS):
            return {"error": "Could not show the banner"}
        logger.info("Now & Next shown: %r", text)
        return {"status": "ok", "now": now_title, "next": next_title}

    # Two presses of the handset's switch-off button inside this many seconds,
    # on the same thing, switch it off. One press only asks.
    _SWITCH_OFF_CONFIRM_SECS = 6.0

    def switch_off_press(self) -> dict:
        """The handset's SWITCH OFF button: what is on screen, and whether this
        press confirms switching it off.

        First press puts up "Press again to switch off: <title>". A second
        press within _SWITCH_OFF_CONFIRM_SECS on the SAME file confirms; if the
        picture has moved on to something else in between, that press asks
        about the new thing instead, so a late second press can never switch
        off the wrong advert. Writing the change is the caller's job (the web
        app owns the metadata store); this only decides.

        Returns {status: "ask"|"confirm"|"nothing", path, title}."""
        from title_utils import clean_title
        f = self.mpv.last_file
        lib = self._air_source(f)[0] if f else None
        if not lib:
            self._flash_aston("Nothing on screen can be switched off", "SWITCH OFF", 3.0)
            return {"status": "nothing", "path": None, "title": None}
        title = clean_title(Path(lib).stem) or Path(lib).name
        now = time.time()
        pending = getattr(self, "_switch_off_pending", None)
        if pending and pending.get("path") == lib and now <= pending.get("until", 0):
            self._switch_off_pending = None
            return {"status": "confirm", "path": lib, "title": title}
        self._switch_off_pending = {"path": lib, "until": now + self._SWITCH_OFF_CONFIRM_SECS}
        self._flash_aston(f"Press again to switch off: {title}", "SWITCH OFF?",
                          self._SWITCH_OFF_CONFIRM_SECS)
        logger.info("Switch-off button: asking about %s", Path(lib).name)
        return {"status": "ask", "path": lib, "title": title}

    def switch_off_done(self, title: str, ok: bool) -> None:
        """Say on screen what the second press did."""
        if ok:
            self._flash_aston(f"Switched off: {title}", "SWITCHED OFF", 4.0)
        else:
            self._flash_aston(f"Could not switch off {title}", "SWITCH OFF", 4.0)

    def _flash_aston(self, text: str, eyebrow: str, seconds: float) -> bool:
        """Put the aston band up NOW and hand it to _aston_tick's ordinary
        auto-hide, so it clears itself after `seconds` with no separate timer.

        Shared by the Now & Next flash and the channel banner — the two want
        the same band with different words, and a second copy of the overlay
        handling would be a second place for the Producer-template fallback to
        drift."""
        try:
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            bgra = None
            tmpl_id = self._aston_config().get("template_id")
            if tmpl_id:
                try:
                    import producer
                    bgra = producer.render_aston_bgra(tmpl_id, text, sw, sh, eyebrow=eyebrow)
                except Exception:  # noqa: BLE001 -- fall back to built-in
                    logger.exception("Aston: Producer template render failed (id=%r)", tmpl_id)
                    bgra = None
            if not bgra:
                bgra = self._aston_bgra(text, sw, sh, eyebrow=eyebrow)
            if not bgra:
                return False
            raw = self._overlay_bytes("/tmp/tvstation-aston.bgra", bgra)
            self.mpv.command("overlay-remove", self._ASTON_OVERLAY_ID)
            self.mpv.command("overlay-add", self._ASTON_OVERLAY_ID, 0, 0,
                             raw, 0, "bgra", sw, sh, sw * 4)
            pos = self.mpv.get("time-pos") or 0.0
            # The same shown/shown_at/display_seconds shape _aston_tick already
            # knows how to auto-hide — trigger=0 because it is already up, and
            # template_id kept so a redesignated template is picked up mid-flash.
            self._aston = {"title": text, "trigger": 0.0, "shown": True, "shown_at": pos,
                           "shown_wall": time.time(),
                           "template_id": tmpl_id, "display_seconds": seconds}
            return True
        except Exception:  # noqa: BLE001
            logger.exception("Aston flash failed (%r)", eyebrow)
            return False

    def _upcoming_programmes(self, slots: List[dict], idx: int, count: int) -> List[Tuple[str, str]]:
        """Up to `count` distinct (title, "HH:MM") pairs for the next
        scheduled programmes after `idx` — the round-up list for the evening
        promo line-up, not just the single next show (that's
        _next_programme_title, spoken over the ident itself)."""
        out: List[Tuple[str, str]] = []
        seen = set()
        for s in slots[idx + 1:]:
            if s.get("type") not in self._PROG_TYPES or not (s.get("media") or s.get("path")):
                continue
            title = s.get("title")
            if not title or title in seen:
                continue
            seen.add(title)
            from title_utils import clean_title
            out.append((clean_title(title), s.get("time") or ""))
            if len(out) >= count:
                break
        return out

    _EVENING_PROMO_MIN_GAP_SECS = 900   # don't show two evening round-ups within 15 min

    def _upcoming_programme_slots(self, slots: List[dict], idx: int, count: int) -> List[dict]:
        """Up to `count` distinct upcoming programme SLOTS after `idx` (with
        media, for the poster) — the multi-slide evening line-up's source."""
        out, seen = [], set()
        for s in slots[idx + 1:]:
            if s.get("type") not in self._PROG_TYPES or not (s.get("media") or s.get("path")):
                continue
            title = s.get("title")
            if not title or title in seen:
                continue
            seen.add(title)
            out.append(s)
            if len(out) >= count:
                break
        return out

    def _lineup_complete(self, slots: List[dict], idx: int, upcoming: List[dict]) -> bool:
        """Whether the last programme on these cards really is the last one of
        that part of the day. Only then may the announcer close with "and
        that's the line-up this evening" — said over a run that has more
        programmes after it, it was simply untrue (2026-12-03)."""
        try:
            if not upcoming:
                return False
            more = self._upcoming_programme_slots(slots, idx, len(upcoming) + 1)
            if len(more) <= len(upcoming):
                return True
            from playout.continuity_script import daypart_phrase
            hour = lambda sl: int(((sl.get("time") or "0:0").split(":")[0]) or 0)
            return daypart_phrase(hour(more[len(upcoming)])) != daypart_phrase(hour(upcoming[-1]))
        except Exception:  # noqa: BLE001
            return False

    def _build_lineup_slides(self, slots: List[dict], lines: List[str]) -> List[str]:
        """One promo card per slot — a Producer 'promo' template if one's
        designated, else the built-in coming-up card (build_coming_up_next) —
        each with that programme's poster and its own narration line spoken over
        it. Shared by the evening promo, "coming up later", and "on tomorrow"
        line-ups. SLOW (renders + TTS) — build async / off the run loop."""
        from playout.next_slide import build_coming_up_next
        import station_identity
        out: List[str] = []
        for slot, line in zip(slots, lines):
            thumb = self._thumbnail_for(slot.get("media") or slot.get("path"))
            from title_utils import clean_title
            m = build_coming_up_next(clean_title(slot.get("title")) or "", slot.get("time") or "",
                                     _RENDER_CACHE_DIR, image_path=thumb or None,
                                     channel_short=station_identity.short(), speak=False)
            f = self._manifest_to_file(m) if m else None
            if not f:
                continue
            out.append((self._clip_with_voiceover(f, line) or f) if line else f)
        return self._join_with_transition(out)

    # -- Transitions between the cards of a run (2026-12-03) --------------------
    # Every card is built with a short fade in and out baked in, so a run of
    # them dips to black between cards. The promo design's Producer option
    # "transition" can ask for something else; the run is then joined into ONE
    # clip with the baked fades trimmed off and the chosen effect between cards
    # (ffmpeg xfade), with a short audio crossfade under it. Any failure plays
    # the separate cards exactly as before.
    TRANSITIONS = {
        "fade": "Fade through black", "crossfade": "Crossfade", "cut": "Straight cut",
        "dissolve": "Dissolve", "wipeleft": "Wipe left", "wiperight": "Wipe right",
        "slideleft": "Slide left", "slideup": "Slide up", "circleopen": "Circle open",
        "pixelize": "Pixelate", "random": "Random",
    }
    _XFADE_NAME = {"crossfade": "fade"}
    _BAKED_FADE = 0.45          # the builders' 0.4 s baked fade, with a frame spare

    def _transition_setting(self) -> dict:
        try:
            import producer
            tr = (producer.options_for_kind("promo") or {}).get("transition") or {}
        except Exception:  # noqa: BLE001
            tr = {}
        if not tr:
            tr = self._graphics_config().get("card_transition") or {}
        t = str(tr.get("type") or "fade")
        try:
            secs = max(0.2, min(1.5, float(tr.get("seconds") or 0.6)))
        except (TypeError, ValueError):
            secs = 0.6
        return {"type": t if t in self.TRANSITIONS else "fade", "seconds": secs}

    def _join_with_transition(self, files: List[str]) -> List[str]:
        files = [f for f in files if f]
        tr = self._transition_setting()
        t = tr["type"]
        if t == "fade" or len(files) < 2:
            return files
        if getattr(_COLD_BUILD, "on", False):
            logger.info("Cards built late on air — straight cut between %d cards instead of "
                        "rendering a %s transition", len(files), self.TRANSITIONS.get(t, t))
            return files
        if t == "random":
            t = random.choice([k for k in self.TRANSITIONS if k not in ("fade", "random", "cut")])
        d = tr["seconds"]
        try:
            import hashlib
            import subprocess
            from playout.asset_pipeline import probe_duration
            key = hashlib.md5(f"{'|'.join(files)}|{t}|{d:.2f}|xf1".encode()).hexdigest()
            out = _CD_STANDALONE_DIR / f"xf_{key}.mp4"
            if out.exists():
                return [str(out)]
            n = len(files)
            lens, cuts = [], []
            for i, f in enumerate(files):
                L = float(probe_duration(f) or 0)
                if L <= 2 * self._BAKED_FADE + d + 0.5:
                    return files                    # too short to trim safely
                a = self._BAKED_FADE if i > 0 else 0.0
                b = L - self._BAKED_FADE if i < n - 1 else L
                cuts.append((a, b))
                lens.append(b - a)
            parts = []
            for i, (a, b) in enumerate(cuts):
                parts.append(f"[{i}:v]trim={a:.3f}:{b:.3f},setpts=PTS-STARTPTS,fps=25,"
                             f"scale=1920:1080,setsar=1,format=yuv420p[v{i}]")
                parts.append(f"[{i}:a]atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS,"
                             f"aresample=48000,aformat=channel_layouts=stereo[a{i}]")
            if t == "cut":
                parts.append("".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[vo][ao]")
            else:
                name = self._XFADE_NAME.get(t, t)
                vprev, aprev, acc = "v0", "a0", lens[0]
                for i in range(1, n):
                    off = acc - d
                    vlab = "vo" if i == n - 1 else f"vx{i}"
                    alab = "ao" if i == n - 1 else f"ax{i}"
                    parts.append(f"[{vprev}][v{i}]xfade=transition={name}:duration={d:.2f}:offset={off:.3f}[{vlab}]")
                    parts.append(f"[{aprev}][a{i}]acrossfade=d={d:.2f}[{alab}]")
                    vprev, aprev, acc = vlab, alab, acc + lens[i] - d
            cmd = ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
            for f in files:
                cmd += ["-i", f]
            tmp = out.with_suffix(".part.mp4")
            cmd += ["-filter_complex", ";".join(parts), "-map", "[vo]", "-map", "[ao]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-r", "25", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                    "-movflags", "+faststart", str(tmp)]
            t0 = time.monotonic()
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if r.returncode != 0 or not tmp.exists():
                logger.warning("Card transition (%s) failed — playing the cards separately: %s",
                               t, (r.stderr or "")[-300:])
                return files
            tmp.replace(out)
            logger.info("Joined %d cards with a %s transition in %.1fs", n,
                        self.TRANSITIONS.get(t, t), time.monotonic() - t0)
            return [str(out)]
        except Exception:  # noqa: BLE001
            logger.exception("Card transition failed — playing the cards separately")
            return files

    def _build_evening_promo_slides(self, upcoming_slots: List[dict],
                                    planned_lines: Optional[List[str]] = None) -> List[str]:
        """The multi-slide voiced evening line-up: one card per upcoming
        programme with its line-up narration spoken over it. Returns the clip
        files, played once in order. SLOW (renders + TTS) — bg-thread only.

        `planned_lines` is the overnight pass's narration for this break (see
        tts_prime_queue): already synthesised, so the renders below are the
        only work left. Given one, the LLM is not asked — a fresh line would be
        a different line, and therefore a cold synthesis of four of them."""
        from playout.continuity_script import evening_promo_lines, brand_line
        from playout import llm_script
        pairs = [(s.get("title"), s.get("time") or "") for s in upcoming_slots]
        if planned_lines and len(planned_lines) == len(pairs):
            for line in planned_lines:
                self._log_vo("evening_promo", line)
            return self._build_lineup_slides(upcoming_slots, list(planned_lines))
        lines = evening_promo_lines(pairs)
        for i, (title, time_str) in enumerate(pairs):
            llm_line = llm_script.generate_line("evening_promo_slide", {
                "title": title, "time_str": time_str,
                "position": i + 1, "total": len(pairs),
                "path": (upcoming_slots[i].get("media") or upcoming_slots[i].get("path")),
            })
            if llm_line:
                lines[i] = brand_line(llm_line)
        for line in lines:
            self._log_vo("evening_promo", line)
        return self._build_lineup_slides(upcoming_slots, lines)

    def _live_day_slots(self, day: str) -> List[dict]:
        """A day's schedule, time-sorted, with any slot the user has
        disabled (Edit Programme -> Disable) filtered out entirely — the
        gap left behind is covered by the normal between-programme fill
        logic (_fill_slack_to), exactly like any other gap in the schedule.
        The single choke point every playout-time reader of the schedule
        goes through, so a disabled programme never airs from any of them
        (the main run loop, now/next, coming-up, evening promo, tomorrow
        preview, overnight-resume)."""
        raw = [s for s in (self._scheduler.get_day_schedule(day) or [])
               if not s.get("disabled")]
        # Ordered by BROADCAST day, not time-of-day: each half is sorted, but
        # the after-midnight tail stays after the evening it follows. See
        # _split_broadcast_day for what a flat sort did to this.
        head, tail = _split_broadcast_day(raw)
        return sorted(head, key=_slot_secs) + sorted(tail, key=_slot_secs)

    def _channel_sources(self) -> Dict[str, Any]:
        """The media sources THIS CHANNEL may programme from.

        The single choke point for that decision, exactly as _live_day_slots is
        for the schedule — so a channel restriction can't be half-applied by one
        caller remembering it and another forgetting.

        LIBRARY work deliberately does not come through here: enrichment,
        subtitles, thumbnails, downloads and the silent-audio prewarm keep
        working across everything, whatever is on air. A channel says what may
        be SCHEDULED, never what may be improved — a kids channel that stopped
        the station fetching subtitles for a film it doesn't carry would be a
        bug wearing a feature's clothes."""
        try:
            import channels
            return channels.filter_sources(getattr(self._scanner, "sources", None),
                                           self._channel_number)
        except Exception:  # noqa: BLE001 — never let channel config cost us the picture
            logger.debug("Channel source filter unavailable; using every source", exc_info=True)
            return dict(getattr(self._scanner, "sources", None) or {})

    def _channel_allows(self, path: Optional[str]) -> bool:
        """Whether THIS CHANNEL may put `path` to air.

        The item-level companion to _channel_sources, and the piece that makes
        per-channel idents/bumpers/adverts work: those are drawn by hard-coded
        source name (`get_random_from_source("idents")`) in dozens of places, so
        narrowing by source can never reach them — narrowing by FOLDER does.
        One `idents` source with a directory per channel, and every one of those
        call sites keeps working untouched.

        Library paths must not come through here; see channels.allows_path."""
        if not path:
            return True
        try:
            import channels
            return channels.allows_path(path, getattr(self._scanner, "sources", None),
                                        self._channel_number)
        except Exception:  # noqa: BLE001 — a restriction must never cost the picture
            return True

    def _switched_off(self) -> set:
        """Every library path the operator has switched OFF, across all sources.

        A break plan is resolved when the DAY is built and then stored in the
        schedule, so disabling something in the Library afterwards does not
        reach the plans already written — the live draw honours `disabled`
        (media_scanner.is_eligible) but a planned list was drawn before the
        switch was thrown. Reported 2026-08-12: an advert disabled "a while ago"
        aired anyway, and it was sitting in seven break plans across the next
        three days.

        So the plan proposes and this disposes: an item the operator has turned
        off never airs, whatever a plan built earlier says. Cheap — the scanner
        caches this per source and invalidates it on any enable/disable."""
        off: set = set()
        try:
            self._ensure_deps()
            for name in (self._scanner.sources or {}):
                off |= self._scanner.disabled_paths(name)
        except Exception:  # noqa: BLE001 — a break must never fail over this
            logger.debug("Could not read the disabled set", exc_info=True)
        return off

    def _planned_switched_off(self, paths) -> set:
        """Which of THESE planned paths the operator has switched off.

        The break plan only needs an answer for the handful of adverts it is
        about to air. _switched_off() builds the set for the WHOLE library,
        and from cold (after a restart, or after any Library edit clears the
        cache) that read every sidecar of every source: 35s on 2026-12-02,
        13s of it Films and 17s Programmes, spent on a blank screen in the
        middle of a junction. This reads just these few sidecars, or uses
        the warm per-source cache where there is one."""
        off: set = set()
        try:
            from metadata_store import find_source_for_path
            sc = self._scanner
            sources = getattr(sc, "sources", {}) or {}
            warm = getattr(sc, "_disabled_cache", {}) or {}
            for p in paths or []:
                if not p:
                    continue
                found = find_source_for_path(sources, p)
                if not found:
                    continue
                name, root = found
                if name in warm:
                    if p in warm[name]:
                        off.add(p)
                    continue
                meta = sc.metadata_store.load(name, root, p)
                if (meta or {}).get("disabled"):
                    off.add(p)
        except Exception:  # noqa: BLE001 — a break must never fail over this
            logger.debug("Could not check planned adverts against the disabled set", exc_info=True)
        return off

    def _pick_from_source(self, source_name: str, content_kind: Optional[str] = None):
        """A random item from `source_name` that this channel may use.

        Draws from the whole eligible POOL and filters, rather than taking
        get_random_from_source's single pick and re-rolling it: on a channel
        restricted to a small folder, re-rolling would usually miss and would
        make the miss rate depend on how big everyone else's folder is."""
        self._ensure_deps()
        try:
            if content_kind:
                pool, preferred, strength = self._seasonal_pool(source_name, content_kind)
                if preferred and random.random() < strength:
                    pool = preferred
            else:
                pool = self._scanner.get_eligible(source_name) or []
                pool = [i for i in pool
                        if i.get("path") and self._channel_allows(i.get("path"))]
            if not pool:
                return None
            return random.choice(pool)
        except Exception:  # noqa: BLE001
            logger.debug("Channel-aware pick from %r failed", source_name, exc_info=True)
            return None

    # How long the station will fill (adverts, short filler) to reach the next
    # programme of a schedule that changed under it, before it would rather
    # join the one the clock is in part-way through. See _changed_running_order.
    _SCHEDULE_SWAP_MAX_FILL_SECS = 900

    @staticmethod
    def _slot_sig(s: dict) -> tuple:
        """What makes two running-order rows the same slot, for spotting a
        saved schedule change. Not the whole dict: playout annotates slots."""
        return (s.get("time"), s.get("type"),
                s.get("media") or s.get("path") or s.get("title"),
                int(s.get("duration") or 0))

    def _changed_running_order(self, slots: List[dict], idx: int):
        """None if today's running order is still the one being followed.

        Otherwise ("adopt", new, j) — carry on with `new`, slot j next — or
        ("retune", new, j) — drop back to the outer loop and re-tune by the
        clock, joining whatever is on part-way, as a restart would.

        j is the slot that was coming up anyway when it survived the change
        unaltered (so a change elsewhere in the day never skips or repeats
        anything, even running late), else the first slot not yet started (a
        minute's grace). Re-tune instead when that is more than
        _SCHEDULE_SWAP_MAX_FILL_SECS away, or there is none, or it would be
        the day's first slot."""
        try:
            new = self._running_order()
        except Exception:  # noqa: BLE001 — keep airing what we have
            logger.exception("Could not re-read today's running order")
            return None
        if not new or [self._slot_sig(s) for s in new] == [self._slot_sig(s) for s in slots]:
            return None
        j = None
        if idx + 1 < len(slots):
            want = self._slot_sig(slots[idx + 1])
            j = next((k for k, s in enumerate(new) if self._slot_sig(s) == want), None)
        if j is None:
            now = _now_secs()
            j = next((k for k, s in enumerate(new) if _slot_secs(s) >= now - 60), len(new))
        if (j >= len(new) or j == 0
                or _slot_secs(new[j]) - _now_secs() > self._SCHEDULE_SWAP_MAX_FILL_SECS):
            return ("retune", new, j)
        return ("adopt", new, j)

    def _running_order(self) -> List[dict]:
        """What should actually be on air today, in order — the thing run()
        follows.

        A calendar day's own array is NOT the answer, in either direction:
          * the small hours belong to YESTERDAY's broadcast day, and yesterday's
            array is the only place those slots exist (00:23 Paranormal Witness,
            02:53 Jessabelle, the 04:31 sign-off). Today's array cannot reach
            them, which is why the night became slack fill;
          * today's OWN after-midnight tail belongs to TOMORROW, so it is left
            out here and picked up by tomorrow's running order.
        Both halves carry times on TODAY's clock once split, so everything
        downstream keeps comparing against a plain _now_secs().

        Today's leading 00:00 closedown row is re-based onto the end of
        yesterday's tail rather than dropped: it exists to stop a tune-in
        before the day's open airing slot 0 early, and that job is still real
        for whatever gap is left between the sign-off and the open. When the
        tail runs right up to the open it collapses to nothing and is omitted."""
        from datetime import timedelta
        today = datetime.now().strftime("%A").lower()
        yday = (datetime.now() - timedelta(days=1)).strftime("%A").lower()
        # By actual DATE, so a one-off schedule (Christmas Day) airs on its
        # date and its after-midnight tail the morning after — see
        # dated_schedules.py.
        _d0 = datetime.now().date()
        head, _tomorrows = _split_broadcast_day(
            [s for s in (self._scheduler.get_day_schedule(today, on=_d0) or [])
             if not s.get("disabled")])
        head = sorted(head, key=_slot_secs)
        _y_head, tail = _split_broadcast_day(
            [s for s in (self._scheduler.get_day_schedule(yday, on=_d0 - timedelta(days=1)) or [])
             if not s.get("disabled")])
        tail = sorted(tail, key=_slot_secs)
        if not tail:
            # A closedown that began before midnight is in neither half, so after
            # it the station did not know it was closed: Channel 4, shut from
            # 23:56, filled the night with films and adverts (2026-12-29).
            last = max(_y_head, key=_slot_secs, default=None)
            over = (_slot_secs(last) + int(last.get("duration") or 0) * 60 - 86400) if last else 0
            if (over > 0 and last.get("type") == "closedown" and head and _slot_secs(head[0]) > 0
                    and head[0].get("type") != "closedown"):
                return [{**last, "time": "00:00", "duration": over // 60, "carried": True}] + head
            return head
        tail_end = _slot_secs(tail[-1]) + int(tail[-1].get("duration") or 0) * 60
        out = list(tail)
        for s in head:
            if s.get("type") == "closedown" and _slot_secs(s) == 0:
                # The leading cover row — keep only the part yesterday's tail
                # doesn't already own. Copied, never mutated: these dicts are
                # the scheduler's own and are read again by the EPG.
                left = (_slot_secs(s) + int(s.get("duration") or 0) * 60) - tail_end
                if left <= 0:
                    continue
                s = {**s, "time": "%02d:%02d" % (tail_end // 3600, (tail_end % 3600) // 60),
                     "duration": left // 60}
            out.append(s)
        return out

    def _path_for_title(self, title: Optional[str]) -> Optional[str]:
        """The media file behind a programme TITLE in today's schedule.

        Several of the continuity priming threads are handed a title and
        nothing else, but grounding the LLM script needs the file — that's what
        the metadata sidecar (genre, synopsis) is keyed on. See
        llm_script.programme_context. Best-effort: no match, no grounding, and
        the line is written from the title alone exactly as it was before."""
        if not title:
            return None
        try:
            want = str(title).strip().lower()
            day = datetime.now().strftime("%A").lower()
            for s in self._live_day_slots(day):
                if str(s.get("title") or "").strip().lower() == want:
                    return s.get("media") or s.get("path")
        except Exception:  # noqa: BLE001
            return None
        return None

    def _time_for_title(self, title: Optional[str]) -> Optional[str]:
        """When that programme is next on today ("HH:MM"), or None. A line written
        during closedown is for hours later: judged by the clock on the wall, the
        first programme of the morning was introduced "through the night"."""
        if not title:
            return None
        try:
            want, now = str(title).strip().lower(), datetime.now()
            times = sorted(str(s.get("time") or "") for s in self._live_day_slots(now.strftime("%A").lower())
                           if str(s.get("title") or "").strip().lower() == want and s.get("time"))
            return next((t for t in times if t >= now.strftime("%H:%M")), times[-1] if times else None)
        except Exception:  # noqa: BLE001
            return None

    def _todays_slots_now_idx(self) -> Tuple[List[dict], int]:
        """The running order on air now, and the index of the slot the wall
        clock is currently sitting in (-1 if it hasn't started) — the anchor
        for the "now/next" and "coming up later" promo steps.

        The BROADCAST running order, not the calendar day's array. In the small
        hours those are different schedules: what is on air belongs to
        YESTERDAY's broadcast day, while today's own array holds an
        after-midnight tail that does not air until TOMORROW morning.

        Reading the calendar day put every continuity surface a full day out.
        Reported on air 2026-08-10 at 01:35 — "the now and next banner is a day
        out, its showing monday into tuesday": at 01:35 on Monday this picked
        Monday's 00:53 Predestination as "now" and 02:33 The Imitation Game as
        "next", both of which actually air on TUESDAY, while Sunday's tail was
        the thing genuinely on screen. _running_order() is what run() itself
        follows, so going through it is what makes the announcer, the band and
        the television agree."""
        self._ensure_deps()
        slots = self._running_order()
        now = _now_secs()
        idx = -1
        for i, s in enumerate(slots):
            if _slot_secs(s) <= now:
                idx = i
        return slots, idx

    _CLOSED_SETTLE_SECONDS = 20 * 60    # the goodnight, the anthem and the fade
    _CLOSED_BEFORE_SECONDS = 45 * 60    # a start-up routine can be 15 minutes and more

    def well_closed_down(self) -> bool:
        """The station is shut and will be for a while: no goodnight still
        playing, no start-up about to. For work that would show in the picture.

        Not the same as having no current programme, which is also true of
        every junction between two programmes, at any hour."""
        try:
            slots, idx = self._todays_slots_now_idx()
            if idx < 0 or slots[idx].get("type") != "closedown":
                return False
            now, start = _now_secs(), _slot_secs(slots[idx])
            ends = (_slot_secs(slots[idx + 1]) if idx + 1 < len(slots)
                    else start + int(slots[idx].get("duration") or 0) * 60)
            return now - start >= self._CLOSED_SETTLE_SECONDS and ends - now >= self._CLOSED_BEFORE_SECONDS
        except Exception:  # noqa: BLE001 — not knowing is not leave to start
            return False

    def _current_programme_slot(self, slots: List[dict], idx: int) -> Optional[dict]:
        """The programme slot at or most recently before `idx` — what's "on
        now" for a now/next promo (skips back over any break/junction slot)."""
        for i in range(min(idx, len(slots) - 1), -1, -1):
            if slots[i].get("type") in self._PROG_TYPES:
                return slots[i]
        return None

    def _junction_has_step(self, stype: str) -> bool:
        """Does the programme_junction sequence actually contain a `stype`
        step? Nothing else can make one play.

        Asked before priming, because a line that nobody will ever ask for is
        the most expensive thing on this box: synthesis is serial at 45-90s a
        line, and a speculative one does not merely waste a minute — it puts a
        minute in front of whatever the next junction genuinely needs. Measured
        2026-11-19: `now_next` is primed at the start of every programme (77s
        that evening) and this station's sequence has no now_next step at all,
        so not one of those lines has ever been to air."""
        try:
            import saved_sequences
            seq = saved_sequences.sequence_for_moment("programme_junction") or {}
            return any(s.get("type") == stype for s in (seq.get("steps") or []))
        except Exception:  # noqa: BLE001 — never let this stop a prime
            return True

    def _build_now_next_step(self) -> List[str]:
        """A single "now and next" promo card: the NEXT programme's poster with
        a line naming what's on now and what follows. Uses the background-
        primed version if it's ready for this exact now/next pair (see
        _prime_now_next_async); otherwise builds it synchronously, same as
        always."""
        slots, idx = self._todays_slots_now_idx()
        upcoming = self._upcoming_programme_slots(slots, idx, 1)
        if not upcoming:
            return []
        cur = self._current_programme_slot(slots, idx)
        key = (cur.get("title") if cur else None, upcoming[0].get("title"))
        cached = self._now_next
        if cached.get("key") == key and cached.get("files"):
            self._log_prime_use("now_next", True, key)
            return list(cached["files"])
        self._log_prime_use("now_next", False, key)
        return self._build_now_next_step_raw(cur, upcoming)

    def _build_now_next_step_raw(self, cur: Optional[dict], upcoming: List[dict],
                                 override_line: Optional[str] = None) -> List[str]:
        from playout.continuity_script import now_next_line
        line = override_line or now_next_line(
            cur.get("title") if cur else None,
            upcoming[0].get("title") or "", upcoming[0].get("time") or "")
        self._log_vo("now_next", line)
        return self._build_lineup_slides(upcoming, [line])

    def _prime_now_next_async(self, slots: List[dict], idx: int):
        """Build the now-next promo card ahead of time on a background
        thread — mirrors _prime_vo_async. Optionally asks the LLM for the
        line first; either way the slow part (card render + TTS) never runs
        on the live playout thread.

        Only when a now_next step is actually placed — see _junction_has_step.
        A now-next card can only reach air from such a step, and priming one
        for a sequence that has none spent a cold synthesis per programme on a
        card that could never play."""
        if not self._junction_has_step("now_next"):
            return
        upcoming = self._upcoming_programme_slots(slots, idx, 1)
        if not upcoming:
            return
        cur = self._current_programme_slot(slots, idx)
        key = (cur.get("title") if cur else None, upcoming[0].get("title"))
        if self._now_next.get("key") == key or self._now_next_priming == key:
            return
        self._now_next_priming = key

        gen = self._channel_gen     # a line for a channel since left is dropped
        def _work():
            try:
                from playout import llm_script
                from playout.continuity_script import brand_line
                override = self._planned_line(
                    "now_next", cur.get("title") if cur else None, upcoming[0].get("title"))
                if not override:
                    llm_line = llm_script.generate_line("now_next", {
                        "title": upcoming[0].get("title"),
                        "time_str": upcoming[0].get("time"),
                        "path": upcoming[0].get("media") or upcoming[0].get("path"),
                    })
                    override = brand_line(llm_line) if llm_line else None
                files = self._build_now_next_step_raw(cur, upcoming, override_line=override)
                if files:
                    if self._channel_gen != gen:
                        return
                    self._now_next = {"key": key, "files": files}
            except Exception:  # noqa: BLE001
                logger.exception("Now-next prime failed")
            finally:
                self._now_next_priming = None

        threading.Thread(target=_work, daemon=True, name="prime-now-next").start()

    def _build_coming_up_step(self, count: int) -> List[str]:
        """The multi-slide "coming up later" line-up from the current point in
        today's schedule (same look as the evening promo, on demand).

        Consumes the pre-primed slides (built during the previous programme by
        _prime_junction_slides_async) when they're for THIS junction — skipping
        the cold TTS builds entirely — else builds them fresh."""
        slots, idx = self._todays_slots_now_idx()
        primed = getattr(self, "_junction_slides", None)
        if primed and primed.get("files"):
            # Built for a DIFFERENT station? Then it is not ours, whatever its
            # schedule key says — see where this is stamped.
            built_for = primed.get("channel")
            if built_for is not None and built_for != self._channel_number:
                logger.warning("Discarding pre-primed slides built for channel %s — this is "
                               "channel %s. They would have announced another station's "
                               "listings.", built_for, self._channel_number)
                self._junction_slides = None
                primed = None
        if primed and primed.get("files"):
            if primed.get("key") in self._junction_slides_keys(slots, idx):
                files = [f for f in primed["files"] if f and self._safe_exists(f)]
                self._junction_slides = None   # consume once
                if files:
                    logger.info("Using pre-primed junction slides (%d)", len(files))
                    self._log_prime_use("junction_slides", True, primed.get("key"))
                    return files
        logger.info("Coming-up slides were NOT pre-primed for this junction — building them now "
                    "(cold TTS, on the junction's critical path)")
        self._log_prime_use("junction_slides", False,
                            f"wanted {self._junction_slides_keys(slots, idx)} "
                            f"had {(primed or {}).get('key')!r}")
        return self._coming_up_slides(slots, idx, count)

    def _junction_slides_keys(self, slots: List[dict], idx: int) -> List[str]:
        """Every key a primed "coming up" slide set may legitimately carry for
        the junction about to play.

        _prime_junction_slides_async keys its set on the INCOMING programme's
        slot ("the junction fires INTO the next programme slot; prime from that
        slot's index"), but _build_coming_up_step looks the set up from
        _todays_slots_now_idx — the slot the WALL CLOCK is in. Because run()
        TAIL-ATTRIBUTES the junction (it airs at the END of the outgoing slot),
        those two are different slots for the whole of a normal junction, so the
        keys never matched and the primed set was thrown away: across
        2026-07-28 the log has dozens of "Primed junction slides" lines and
        essentially no "Using pre-primed junction slides" ones, i.e. every
        junction paid the cold Kokoro build it had already paid in the
        background. Accept EITHER key (the primer's `j` is recomputed here the
        same way it computes it)."""
        keys = [self._junction_slides_key(slots, idx)]
        j = next((i for i in range(idx + 1, len(slots))
                  if slots[i].get("type") in self._PROG_TYPES
                  and (slots[i].get("media") or slots[i].get("path"))), None)
        if j is not None:
            keys.append(self._junction_slides_key(slots, j))
        return [k for k in keys if k]

    def _coming_up_slides(self, slots: List[dict], idx: int, count: int) -> List[str]:
        """The "coming up later" line-up slides for the programmes AFTER `idx`.
        Factored out of _build_coming_up_step so the background primer
        (_prime_junction_slides_async) can build the EXACT same set/lines a
        junction will — every card + voice-over is cached by content, so priming
        this ahead of time makes the junction's own build a set of cache hits."""
        upcoming = self._upcoming_programme_slots(slots, idx, max(2, min(4, count)))
        if not upcoming:
            return []
        from playout.continuity_script import evening_promo_lines
        pairs = [(s.get("title"), s.get("time") or "") for s in upcoming]
        # Two to four narrated slides, at every single junction — by volume the
        # largest demand on the synthesiser there is. If the overnight pass
        # already wrote and spoke them for this junction, use those: the
        # phrasing pool is random per call, so generating again here would
        # produce different text and therefore a cold synthesis of every slide.
        # Looked up by the first programme the set NAMES rather than by the
        # junction's anchor slot, because the primer and the live fallback
        # reach here from different anchors (see _junction_slides_keys) and
        # `upcoming` is what they agree on.
        lines = self._planned_line("coming_up", upcoming[0].get("time"),
                                   upcoming[0].get("title"))
        if not (isinstance(lines, list) and len(lines) == len(upcoming)):
            lines = evening_promo_lines(pairs, final=self._lineup_complete(slots, idx, upcoming))
        return self._build_lineup_slides(upcoming, lines)

    @staticmethod
    def _tomorrow_day(now: Optional[datetime] = None) -> str:
        """The day an "on tomorrow" card means: the next BROADCAST day. Until
        closedown that is the coming morning, so after midnight it is already
        today's date. Counting from the calendar skipped a day: at 01:24 on
        Christmas Eve it offered Christmas Day (2026-12-24)."""
        from datetime import timedelta
        now = now or datetime.now()
        return (now if now.hour < 5 else now + timedelta(days=1)).strftime("%A").lower()

    def _build_tomorrow_step(self, count: int) -> List[str]:
        """A multi-slide "on tomorrow" preview — the opening programmes of
        tomorrow's schedule, each with its poster and a preview line. Uses
        the background-primed version if ready for today's date (see
        _prime_tomorrow_async); otherwise builds it synchronously, as always."""
        from datetime import timedelta
        self._ensure_deps()
        day = self._tomorrow_day()
        key = (day, max(2, min(4, count)))
        cached = self._tomorrow
        if cached.get("key") == key and cached.get("files"):
            self._log_prime_use("tomorrow", True, key)
            return list(cached["files"])
        self._log_prime_use("tomorrow", False, key)
        slots = self._live_day_slots(day)
        upcoming = self._upcoming_programme_slots(slots, -1, max(2, min(4, count)))
        if not upcoming:
            return []
        return self._build_tomorrow_step_raw(upcoming)

    def _build_tomorrow_step_raw(self, upcoming: List[dict],
                                 override_lines: Optional[List[str]] = None) -> List[str]:
        from playout.continuity_script import tomorrow_lines
        pairs = [(s.get("title"), s.get("time") or "") for s in upcoming]
        lines = override_lines or tomorrow_lines(pairs)
        for line in lines:
            self._log_vo("tomorrow", line)
        return self._build_lineup_slides(upcoming, lines)

    def _junction_step_count(self, stype: str, default: int) -> int:
        """The `count` the programme_junction sequence's `stype` step actually
        asks for, so a background primer builds the SAME set the junction will
        look up. _build_tomorrow_step keys its cache on (day, count); the primer
        defaulted to 3 while this station's sequence asks for 2, so the key
        never matched and every junction rebuilt the "on tomorrow" slides from
        cold TTS despite having primed them (found 2026-07-29)."""
        try:
            import saved_sequences
            seq = saved_sequences.sequence_for_moment("programme_junction") or {}
            st = next((s for s in seq.get("steps", []) if s.get("type") == stype), None)
            if st and st.get("count"):
                return int(st["count"])
        except Exception:  # noqa: BLE001 — priming must never disturb playout
            logger.debug("Could not read the '%s' step count", stype, exc_info=True)
        return default

    def _prime_tomorrow_async(self, count: Optional[int] = None):
        """Build tomorrow's preview slides ahead of time — tomorrow's
        schedule doesn't depend on live playback state at all, so this can
        run any time (triggered once per slot advance, deduped by day).

        `count` defaults to whatever the junction sequence's on_tomorrow step
        asks for, so the primed set's cache key matches the one
        _build_tomorrow_step will look up — see _junction_step_count."""
        from datetime import timedelta
        if count is None:
            count = self._junction_step_count("on_tomorrow", 3)
        day = self._tomorrow_day()
        key = (day, max(2, min(4, count)))
        if self._tomorrow.get("key") == key or self._tomorrow_priming == key:
            return
        self._tomorrow_priming = key
        built_for = self._channel_number

        def _work():
            try:
                self._ensure_deps()
                slots = self._live_day_slots(day)
                upcoming = self._upcoming_programme_slots(slots, -1, max(2, min(4, count)))
                if not upcoming:
                    return
                from playout import llm_script
                from playout.continuity_script import brand_line
                override_lines = self._planned_line("tomorrow", day, max(2, min(4, count)))
                if not (isinstance(override_lines, list)
                        and len(override_lines) == len(upcoming)):
                    override_lines = None
                if not override_lines:
                    llm_lines = []
                    for s in upcoming:
                        llm_lines.append(llm_script.generate_line("tomorrow_slide", {
                            "title": s.get("title"), "time_str": s.get("time"),
                            "path": s.get("media") or s.get("path"),
                        }))
                    override_lines = ([brand_line(l) for l in llm_lines]
                                      if all(llm_lines) else None)
                files = self._build_tomorrow_step_raw(upcoming, override_lines=override_lines)
                if files and built_for == self._channel_number:
                    self._tomorrow = {"key": key, "files": files}
            except Exception:  # noqa: BLE001
                logger.exception("Tomorrow prime failed")
            finally:
                self._tomorrow_priming = None

        threading.Thread(target=_work, daemon=True, name="prime-tomorrow").start()

    def _pick_producer_template(self, pool: str) -> Optional[str]:
        """The id of a Producer template drawn at random from `pool` ("promo"
        or "card"), or None if that pool is empty on this channel.

        Picked HERE, per airing, for the same reason a random ident is: doing
        it at save time would freeze one card into the sequence and still call
        it random. Furniture (test cards, clocks, holders, the weather set) is
        never in a pool — see producer.templates_in_pool."""
        try:
            import producer
            import random
            items = producer.templates_in_pool(pool) or []
            if not items:
                logger.warning("Sequence step wanted a random %s and this channel has "
                               "no %s templates. Nothing airs for this step.", pool, pool)
                return None
            chosen = random.choice(items)
            logger.info("Sequence step '%s': random from %d -> %r",
                        pool, len(items), chosen.get("name"))
            return chosen.get("id")
        except Exception:  # noqa: BLE001 — a step must never sink the sequence
            logger.exception("Could not pick a random %s template", pool)
            return None

    # How long after a programme slot's listed time that slot still counts as
    # "the one being introduced" when nothing else says. A junction's boundary
    # IS the incoming slot's start, so its closing ident is routinely built a
    # second or two the far side of it, and a cold build can be a minute late.
    _INCOMING_SLOT_GRACE_SECS = 90

    def _pinned_junction_title(self) -> Optional[str]:
        """The incoming programme's title as the junction itself named it —
        this builder thread's own copy first (see _junction_build_local), then
        the playout thread's `_junction_next_title`. None outside a junction.

        No wall-clock derivation: this is the answer that comes from the SLOT,
        and it is also the key the primers store under, so it is what makes a
        primed line/card match instead of paying a cold synthesis."""
        return (getattr(self._junction_build_local, "title", None)
                or self._junction_next_title)

    def _junction_incoming_title(self) -> Optional[str]:
        """The cleaned title of the programme the junction being built is
        handing over to — what a default continuity line must name.

        Prefers the SLOT the junction was entered for (_pinned_junction_title).
        Only derives anything from the wall clock when there is no junction at
        all — an ad-hoc Control Desk ident run.

        That derivation resolves the INCOMING slot, never the one the clock has
        already entered. "The next programme after the slot the clock is in" is
        the programme AFTER the one the junction introduces, because the
        junction runs right up to (and often a little past) that slot's start —
        which is how the 13:45 ident on 2026-11-19 came to announce Foghorn
        Leghorn over a junction into The Upper Hand."""
        t = self._pinned_junction_title()
        if t:
            return t
        from title_utils import clean_title
        slots, idx = self._todays_slots_now_idx()
        cur = slots[idx] if 0 <= idx < len(slots) else None
        if cur and cur.get("type") in self._PROG_TYPES and cur.get("title"):
            since = _now_secs() - _slot_secs(cur)
            if 0 <= since <= self._INCOMING_SLOT_GRACE_SECS:
                # The clock has only just crossed into this slot: this IS the
                # programme being introduced.
                return clean_title(cur.get("title"))
        upcoming = self._upcoming_programme_slots(slots, idx, 1)
        return clean_title(upcoming[0].get("title")) if upcoming else None

    def _build_ident_vo_step(self, step: dict) -> List[str]:
        """A station ident clip, with whatever the step's `voice` asks for.

        `pick` says WHICH ident: "one" plays the step's own `path`, "random"
        draws from the step's source when the step AIRS (so a junction that
        runs three times an evening gets three different idents). `voice`
        says what is spoken over it — "default" is the "Now on <station>…"
        continuity line built here, naming the upcoming programme; a custom
        line is applied by the _build_sequence_step wrapper instead; "off" is
        the silent ident the old "Library: Ident" step played."""
        f = None
        # An EXCLUSIVE season (e.g. Christmas idents) wins over everything,
        # including a step that names one fixed ident — "use this ident and
        # only this ident over Christmas". (2026-12-02)
        excl = self._exclusive_seasonal_ident(step.get("source"))
        if excl:
            step = {**step, "pick": "one", "path": excl, "ident_path": None}
        # `ident_path` is the pre-split field name; normalise_step moves it to
        # `path`, but an ad-hoc Control Desk run can still post the old shape.
        want = step.get("path") if step.get("pick") != "random" else None
        for cand in (want, step.get("ident_path")):
            if cand and self._safe_exists(cand):
                f = cand
                break
        if not f:
            src = step.get("source")
            if src and src != "idents":
                # A step that names its own source draws from that one — this
                # is how a channel points at its own idents folder.
                item = self._pick_from_source(src, content_kind="idents")
                f = (item or {}).get("path")
                if f and not self._safe_exists(f):
                    f = None
            if not f:
                f = self._ident_file()
        if not f:
            if step.get("pick") != "random" and (step.get("path") or step.get("ident_path")):
                # Same reasoning as the library-step warning below: a missing
                # file that logs nothing is a step that vanishes off air with
                # nothing to show for it.
                logger.warning("Ident step's file is missing (%s) and no ident could be "
                               "drawn instead. Nothing airs for this step.",
                               step.get("path") or step.get("ident_path"))
            return []
        # A blank voiceover speaks the default line — unless the step is silent.
        if self._step_voice(step) == "default":
            from playout.continuity_script import ident_vo_line
            # The title the junction itself is handing over to — see
            # _junction_incoming_title, which also owns the (now
            # incoming-slot-aware) wall-clock fallback for an ident built
            # outside a programme junction.
            nxt = self._junction_incoming_title()
            # A background-primed line (see _prime_ident_vo_async) only
            # saves the slow part (LLM text + TTS synth) — the ident FILE
            # itself is always the one chosen just above (may be overridden
            # per-step), never cached. `nxt` is CLEANED here to match the key
            # _prime_ident_vo_async stores (it primes off _next_programme_title,
            # which cleans): comparing the raw slot title against a cleaned key
            # meant the prime almost never matched and the step paid a cold
            # 40-90s TTS synth on the junction's critical path instead.
            cached = self._ident_vo
            if cached.get("key") == nxt and cached.get("text"):
                text = cached["text"]
                self._log_prime_use("ident_vo", True, nxt)
            else:
                # Last chance before a cold synthesis ON AIR: the overnight
                # pass may already have decided (and built) this exact line.
                text = self._planned_line("ident_vo", nxt) or ident_vo_line(nxt)
                self._log_prime_use("ident_vo", False, nxt)
            self._log_vo("ident_vo", text)
            f = self._clip_with_voiceover(f, text, ident=True) or f
        return [f]

    def _card_with_default_vo(self, f: str, step: dict) -> str:
        """A producer card with the default continuity voice-over spoken over it
        — "Now on <station>, it's <programme>" for the programme being tuned into
        — UNLESS the step is muted or carries its own `voiceover` (the
        _build_sequence_step wrapper applies an explicit one). Skipped when no
        programme is actually starting (a closedown clock card, a gap), so a
        sign-off clock stays silent. Returns the (possibly VO'd) clip; never
        raises — a card must survive a VO failure."""
        if self._step_voice(step) != "default":
            return f
        # Some cards are not announcements and must never be spoken over. A
        # clock, a test card, the start-up caption, a holder — they are
        # furniture, and "Now on ETV, it's The Dick Emery Show" over a
        # closedown clock is exactly the wrong thing (reported on air
        # 2026-08-05). The weather kinds have their own commentary from the
        # weather step and must not get the generic line either.
        aid = step.get("asset_id")
        for kind in ("clock", "testcard", "startup", "holder",
                     "weather", "weather_map", "weather_5day"):
            if self._producer_template_has_kind(aid, kind):
                return f
        # A card carrying a clock face is a clock whether or not anyone tagged
        # it — which matters, because the closedown clock that got announced
        # over had no kind at all. Detected from its content rather than its
        # label, so it works on a card the operator simply drew.
        try:
            import producer as _p
            tpl = next((x for x in _p._load_registry() if x.get("id") == aid), None)
            if tpl and _p._template_is_time_sensitive(tpl):
                return f
        except Exception:  # noqa: BLE001 — never let this stop a card airing
            pass
        try:
            from playout.continuity_script import ident_vo_line
            from title_utils import clean_title
            # At a programme junction the card is the LAST thing before the new
            # programme, so it must name the INCOMING one. It used to read
            # whichever slot the wall clock was sitting in — which, during a
            # junction, is still the OUTGOING programme: on air 2026-07-27
            # 22:29:50 the closing card announced "Now on Example Television, it's
            # Mickey Mouse - Mickey's Garden" seconds before Madagascar began.
            # It also meant the line could never match the one
            # _prime_ident_vo_async had already primed (and TTS-cached) for the
            # incoming programme, so the card paid a cold 40-90s synth right on
            # the junction's critical path.
            title = self._pinned_junction_title()
            if title:
                return self._clip_with_voiceover(f, self._junction_card_vo_text(title)) or f
            slots, idx = self._todays_slots_now_idx()
            cur = slots[idx] if 0 <= idx < len(slots) else None
            if not (cur and cur.get("type") in self._PROG_TYPES and cur.get("title")):
                return f   # not a programme junction — nothing to announce
            return self._clip_with_voiceover(f, ident_vo_line(clean_title(cur.get("title")))) or f
        except Exception:  # noqa: BLE001
            logger.exception("Card default VO failed")
            return f

    def _junction_card_vo_text(self, title: str) -> str:
        """The spoken line announcing the incoming programme `title` over a
        junction closing card — reuses the background-primed/TTS-cached line
        when it matches (see _prime_ident_vo_async) instead of a cold LLM+TTS
        synth. Shared by _card_with_default_vo (live build) and
        _prime_junction_card_async (background pre-build) so both produce the
        identical text/cache key."""
        from playout.continuity_script import ident_vo_line
        primed = self._ident_vo
        hit = bool(primed.get("key") == title and primed.get("text"))
        self._log_prime_use("junction_card", hit, title)
        if hit:
            return primed["text"]
        # Same last chance as _build_ident_vo_step's: a planned line is already
        # in cache/tts, a fresh random one is 45-90s of synthesis with a holder
        # on screen.
        return self._planned_line("ident_vo", title) or ident_vo_line(title)

    # How long a background card prime may wait for the ident-vo prime it is
    # supposed to share a line with. Comfortably longer than one synthesis
    # (45-90s on this box) because the whole point is to let that synthesis
    # finish, and bounded because a prime that never lands must not park the
    # thread for the life of the process — the same shape of bound as
    # transcode_queue._BUSY_YIELD_MAX_SECS, for the same reason.
    _IDENT_VO_PRIME_WAIT_SECS = 150.0

    def _await_ident_vo_prime(self, title: Optional[str]) -> None:
        """Block (on a BACKGROUND thread only) until the ident-vo prime for
        `title` has landed, so whatever is built next speaks that same line
        rather than inventing a second one. Returns early if no prime is in
        flight for this title, if it lands, or if the station is stopping."""
        if not title:
            return
        waited = 0.0
        while waited < self._IDENT_VO_PRIME_WAIT_SECS:
            if self._stop.is_set():
                return
            if self._ident_vo.get("key") == title and self._ident_vo.get("text"):
                return
            if self._ident_vo_priming != title:
                return      # nobody is making one — don't wait for a ghost
            time.sleep(2.0)
            waited += 2.0

    def _prime_junction_card_async(self, next_title: Optional[str]):
        """Pre-render the programme_junction sequence's closing Producer
        card(s) as FINISHED FILES ahead of time, while the previous programme
        plays — see _junction_card. A sequence that's nothing but a closing
        card (no fade/bumper/ad-break before it — e.g. this station's "Into
        next programme") never takes the split/pre-build path in
        _play_programme_junction_inner (that requires a non-empty body), so
        without this the card's ffmpeg mux runs live on the junction's
        critical path, right when room is tightest — the 2026-07-29 23:00
        junction spent 25 of its 31s gap this way. Only handles the
        default-VO case (no custom `voiceover`, not muted) — anything else is
        applied by the _build_sequence_step wrapper at play time and isn't
        primeable here. Skipped when there's no next programme to name: the
        live fallback then reads whichever slot the wall clock is in at play
        time (see _card_with_default_vo), which a background build ahead of
        time can't reliably reproduce."""
        if not next_title:
            return
        if self._junction_card.get("key") == next_title or self._junction_card_priming == next_title:
            return
        self._junction_card_priming = next_title

        gen = self._channel_gen     # a line for a channel since left is dropped
        def _work():
            try:
                import saved_sequences
                seq = saved_sequences.sequence_for_moment("programme_junction")
                steps = (seq or {}).get("steps") or []
                _, tail = self._split_junction_tail(steps)
                files: Dict[str, str] = {}
                # The ident-vo prime is started just before this one and takes
                # 45-90s, so without waiting this always loses the race, finds
                # nothing primed, and invents its own phrasing instead — a
                # second line saying the same thing about the same programme,
                # at a second cold synthesis. Measured 2026-11-19 13:47-13:50:
                # "Now on Channel A, it's Foghorn Leghorn" (49.7s) and "You're
                # watching Channel A. Next, Foghorn Leghorn" (57.6s), two minutes of
                # the serial synthesiser for one junction's worth of card.
                self._await_ident_vo_prime(next_title)
                # ONE line for the whole junction, decided before the loop.
                # Three closing cards announcing the same incoming programme in
                # three different phrasings is not variety — it is three cold
                # syntheses where the junction needs one, and only one of the
                # three cards actually plays.
                vo_text = self._junction_card_vo_text(next_title)
                for step in tail:
                    if step.get("type") not in ("promo", "card"):
                        continue
                    if self._step_voice(step) != "default":
                        continue
                    # A step that draws at RANDOM has no card to prime — which
                    # one it plays is not decided until it airs, and priming a
                    # guess would either miss or quietly fix the draw.
                    if step.get("pick") == "random":
                        continue
                    aid = step.get("asset_id")
                    if not aid:
                        continue
                    # A clock card plays out of its reel (_prime_clock_reel_async),
                    # and is never spoken over: priming it here baked the minute
                    # of the prime into it, with the junction line on top.
                    if self._is_clock_card(step):
                        continue
                    f = self._render_producer_card_file(step)
                    if not f:
                        continue
                    built = self._clip_with_voiceover(f, vo_text)
                    if built:
                        files[aid] = built
                if files:
                    if self._channel_gen != gen:
                        return
                    self._junction_card = {"key": next_title, "files": files}
                    logger.info("Junction card primed for %r (%d)", next_title, len(files))
            except Exception:  # noqa: BLE001
                logger.exception("Junction card prime failed")
            finally:
                self._junction_card_priming = None

        threading.Thread(target=_work, daemon=True, name="prime-junction-card").start()

    def _prime_ident_vo_async(self, next_title: Optional[str]):
        """Pre-generate the ident-vo line for the upcoming programme ahead
        of time — mirrors _prime_vo_async. Only the line + its TTS synth are
        primed (never a whole built file — see _build_ident_vo_step)."""
        if self._ident_vo.get("key") == next_title or self._ident_vo_priming == next_title:
            return
        self._ident_vo_priming = next_title

        gen = self._channel_gen     # a line for a channel since left is dropped
        def _work():
            try:
                from playout import llm_script
                from playout.continuity_script import ident_vo_line, brand_line
                import voiceover_config
                text = self._planned_line("ident_vo", next_title) if next_title else None
                if not text:
                    # Without the programme's details: an ident only names it, and given
                    # them the model took a film's genres, Family and Fantasy, for a broadcaster.
                    llm_line = llm_script.generate_line("ident_vo", {"title": next_title}) if next_title else None
                    starts = self._time_for_title(next_title)
                    text = brand_line(llm_line) if llm_line else ident_vo_line(
                        next_title, hour=int(starts[:2]) if starts else None)
                voiceover_config.resolve_voice_audio(text, "sequence")  # warm the TTS cache
                if self._channel_gen != gen:
                    return
                self._ident_vo = {"key": next_title, "text": text}
            except Exception:  # noqa: BLE001
                logger.exception("Ident VO prime failed")
            finally:
                self._ident_vo_priming = None

        threading.Thread(target=_work, daemon=True, name="prime-ident-vo").start()

    # How a sequence's `when` (or a weather template's kind) names one segment.
    # Shared by the primer and the builder so they cannot drift apart — if they
    # named segments differently the prime would warm one line and the junction
    # ask for another, which is exactly the failure this priming exists to stop.
    @staticmethod
    def _weather_segment_key(when: Any) -> str:
        # Accepts BOTH a sequence's `when` spelling and the Producer kind name,
        # because the builder has a kind in hand and the primer has a `when`.
        # Missing "weather_5day" here made the outlook card look up TODAY's
        # primed line and speak the wrong forecast over it — caught in test,
        # and it would have been a very confusing thing to hear on air.
        w = str(when or "today").strip().lower()
        if w in ("map", "chart", "weather_map"):
            return "map"
        if w in ("five_day", "fiveday", "outlook", "week", "weather_5day"):
            return "five_day"
        return "tomorrow" if w == "tomorrow" else "today"

    # ------------------------------------------------------------------
    # Which of a sequence's weather cards air at THIS junction.
    #
    # The junction sequence carries the whole forecast run — today, the map,
    # the outlook — as optional steps, and with a few minutes to fill, every
    # one of them aired at every junction: three weather cards back to back
    # every half hour. Reported 2026-11-16 ("they all come up together. its
    # not always necessary"). A station gave the full forecast a handful of
    # times a day and otherwise, at most, a single card of it between
    # programmes.
    #
    # So: the first junction into each forecast hour airs the full run, in
    # sequence order; every other junction airs ONE of the weather cards,
    # taking each in turn, so an evening's viewing still sees all of them.
    # Decided once per junction (keyed by its boundary) so the junction's
    # timing estimate, its split and its playback all agree on the same cards.
    # A sequence can opt out with "weather_rotation": "all", and set its own
    # hours with "weather_full_hours": [7, 13, 18, 22].
    # ------------------------------------------------------------------
    _WEATHER_FULL_FORECAST_HOURS = (7, 13, 18, 22)

    def _weather_step_segment(self, step: dict) -> Optional[str]:
        """The weather segment a sequence step airs, or None if it isn't one
        single weather card (a multi-segment weather step is its own run and
        is left alone)."""
        stype = step.get("type")
        if stype == "weather":
            when = step.get("when") or "today"
            return self._weather_segment_key(when) if isinstance(when, str) else None
        if stype in ("promo", "card") and step.get("pick") != "random":
            aid = step.get("asset_id")
            if not aid:
                return None
            for kind, seg in (("weather_map", "map"), ("weather_5day", "five_day"),
                              ("weather", "today")):
                if self._producer_template_has_kind(aid, kind):
                    return self._weather_segment_key(step.get("when") or seg)
        return None

    def _apply_weather_rotation(self, steps: List[dict], seq: Optional[dict],
                                moment: str, boundary: Optional[int]) -> List[dict]:
        try:
            mode = str((seq or {}).get("weather_rotation") or "rotate").strip().lower()
            if mode in ("all", "off", "none", "false"):
                return steps
            weather = [(i, seg) for i, s in enumerate(steps)
                       if (seg := self._weather_step_segment(s))]
            if len(weather) < 2:
                return steps
            st = getattr(self, "_weather_rotation", None)
            if st is None:
                st = self._weather_rotation = {"plans": {}, "next": 0, "full": set()}
            today = datetime.now().strftime("%Y-%m-%d")
            b = int(boundary if boundary is not None else _now_secs())
            key = (moment, today, b, tuple(i for i, _ in weather))
            keep = st["plans"].get(key)
            if keep is None:
                hours = (seq or {}).get("weather_full_hours")
                if not isinstance(hours, (list, tuple)):
                    hours = self._WEATHER_FULL_FORECAST_HOURS
                hour = (b % 86400) // 3600
                full_key = (today, hour)
                if hour in hours and full_key not in st["full"]:
                    st["full"].add(full_key)
                    keep = {i for i, _ in weather}
                    why = f"full forecast for the {hour:02d}:00 hour"
                else:
                    i, _seg = weather[st["next"] % len(weather)]
                    st["next"] += 1
                    keep = {i}
                    why = "rotating, one card per junction"
                st["plans"][key] = keep
                if len(st["plans"]) > 40:
                    for k in list(st["plans"])[:-20]:
                        st["plans"].pop(k, None)
                if len(st["full"]) > 40:
                    st["full"] = {k for k in st["full"] if k[0] == today}
                logger.info("Weather at this junction: %s (%s)",
                            ", ".join(seg for i, seg in weather if i in keep), why)
            drop = {i for i, _ in weather if i not in keep}
            return [s for i, s in enumerate(steps) if i not in drop]
        except Exception:  # noqa: BLE001 — a plan failure airs the sequence as built
            logger.exception("Weather rotation failed — airing every weather card")
            return steps

    def _choose_outlook_range(self) -> None:
        """Pick this airing's outlook range (now / today & tonight / three /
        five days) from the outlook design's Producer options. Card and
        voice-over both read it, so they always agree."""
        try:
            import producer
            import weather_report
            r = weather_report.choose_outlook_range(
                (producer.options_for_kind("weather_5day") or {}).get("outlook"))
            logger.info("Outlook card: %s", weather_report.OUTLOOK_RANGES.get(r, r))
        except Exception:  # noqa: BLE001
            logger.debug("Could not choose the outlook range", exc_info=True)

    def _weather_segments_in_use(self) -> List[str]:
        """Which weather segments the saved sequences actually ask for.

        Priming all of them unconditionally would put three or four cold
        syntheses — a couple of minutes of Kokoro — behind every programme on a
        station that may not show a forecast at all. Only what is really placed
        gets primed."""
        segs: List[str] = []
        try:
            import saved_sequences
            for seq in saved_sequences.list_sequences() or []:
                for step in seq.get("steps") or []:
                    stype = step.get("type")
                    if stype == "weather":
                        when = step.get("when") or "today"
                        for w in ([when] if isinstance(when, str) else list(when)):
                            k = self._weather_segment_key(w)
                            if k not in segs:
                                segs.append(k)
                    elif stype in ("promo", "card"):
                        aid = step.get("asset_id")
                        for kind, seg in (("weather_map", "map"), ("weather_5day", "five_day"),
                                          ("weather", "today")):
                            if self._producer_template_has_kind(aid, kind):
                                k = self._weather_segment_key(step.get("when") or seg)
                                if k not in segs:
                                    segs.append(k)
                                break
        except Exception:  # noqa: BLE001 — priming is best-effort by design
            logger.exception("Could not work out which weather segments are in use")
        return segs

    # A primed forecast older than this is not worth reusing — the figures have
    # moved on and the viewer would be told yesterday's weather. Comfortably
    # longer than a programme, so the normal case is always a hit.
    _WEATHER_VO_MAX_AGE = 2700.0

    def _prime_weather_async(self):
        """Pre-generate and pre-synthesise the forecast lines, so a weather card
        at the next junction is a cache hit rather than cold TTS on the critical
        path.

        Weather was the ONE continuity line with no primer. Every other kind
        has had one for weeks (see the calls beside this one), and the reason it
        matters more now than it did: an on-air line that isn't already cached
        is refused rather than waited for (see _voiceover_deadline), so an
        unprimed forecast is not a slow forecast, it is a silent one.

        The TEXT is stored, not just warmed. weather_report caches for 15
        minutes, so a line generated at the junction can differ from one primed
        at the start of a 40-minute programme — same forecast, different
        wording of the figures — and a different string is a different cache
        key, which would miss and be dropped. The builder reuses this exact
        text, so what was synthesised is what gets spoken."""
        segments = self._weather_segments_in_use()
        if not segments or getattr(self, "_weather_vo_priming", False):
            return
        primed = getattr(self, "_weather_vo", None) or {}
        if (primed.get("lines") and set(primed["lines"]) >= set(segments)
                and time.time() - primed.get("ts", 0) < self._WEATHER_VO_MAX_AGE / 2):
            return          # still fresh enough — don't re-synthesise it
        self._weather_vo_priming = True

        gen = self._channel_gen     # a line for a channel since left is dropped
        def _work():
            try:
                import weather_report
                import voiceover_config
                lines: Dict[str, str] = {}
                files: Dict[str, str] = {}
                for seg in segments:
                    if self._stop.is_set():
                        return
                    try:
                        if seg == "five_day":
                            self._choose_outlook_range()
                            text = weather_report.spoken_five_day()
                        elif seg == "map":
                            # The map is spoken as the REGION, from the towns
                            # it shows — see weather_report.spoken_map.
                            text = weather_report.spoken_map()
                        else:
                            text = weather_report.spoken_forecast(seg, None)
                    except Exception:  # noqa: BLE001 — one bad segment isn't the rest
                        logger.exception("Weather prime: could not build the %r line", seg)
                        continue
                    if not text:
                        continue
                    # Build it out of pre-recorded fragments if the library can
                    # speak it — see weather_fragments. That writes the audio
                    # under the very cache key resolve_voice_audio is about to
                    # look up, so the synthesis below becomes a cache hit and
                    # the forecast costs nothing. Weather was 20% of all the
                    # synthesiser's time and cannot be primed overnight (the
                    # figures would be a day stale), so this is the one kind of
                    # line that had no answer until now. Returns None on a
                    # half-built library or a reworded phrase, and then the
                    # synthesis below happens exactly as it always did.
                    try:
                        import weather_fragments
                        weather_fragments.ensure_audio(text, slot="sequence")
                    except Exception:  # noqa: BLE001 — never the reason a forecast is silent
                        logger.debug("Weather fragments unavailable", exc_info=True)
                    # Warm the TTS cache at BACKGROUND priority (the default) —
                    # this must never queue ahead of something already on air.
                    voiceover_config.resolve_voice_audio(text, "sequence")
                    lines[seg] = text
                    # ...and the PICTURE. Warming the line alone was not
                    # enough: measured on air 2026-08-05 12:39, the three
                    # weather cards each took 20-31s to appear with a blank
                    # screen throughout, because the line was a cache hit and
                    # the card render was not. A forecast card is a Producer
                    # render plus an ffmpeg mux with the voice laid over it,
                    # and none of that had been done ahead.
                    try:
                        files[seg] = self._build_weather_card_file(seg, text) or ""
                    except Exception:  # noqa: BLE001
                        logger.exception("Weather prime: could not render the %r card", seg)
                    if not files.get(seg):
                        files.pop(seg, None)
                if lines:
                    if self._channel_gen != gen:
                        return
                    self._weather_vo = {"lines": lines, "files": files, "ts": time.time()}
                    logger.info("Weather primed: %s (%d card%s ready to air as-is)",
                                ", ".join(sorted(lines)), len(files), "" if len(files) == 1 else "s")
            except Exception:  # noqa: BLE001
                logger.exception("Weather VO prime failed")
            finally:
                self._weather_vo_priming = False

        threading.Thread(target=_work, daemon=True, name="weather-vo-prime").start()

    # The kind of Producer template each segment is drawn from.
    _WEATHER_SEG_KINDS = {"map": "weather_map", "five_day": "weather_5day"}
    _WEATHER_SEG_HEADINGS = {"map": "Weather", "five_day": "The Outlook",
                             "tomorrow": "Tomorrow", "today": "Today"}

    def _build_weather_card_file(self, seg_key: str, line: str) -> Optional[str]:
        """One finished weather card — the render, plus the voice laid over it.

        Deliberately built with the SAME arguments the single-segment play path
        uses (default hold, fades on), because that is the only shape the
        result can be handed straight to. A step that overrides the hold, or a
        multi-segment weather step whose cards cut to one another without
        fades, wants a different clip and builds its own — see the guard in the
        weather branch."""
        import producer
        kind = self._WEATHER_SEG_KINDS.get(seg_key, "weather")
        seg = seg_key if seg_key in ("today", "tomorrow") else seg_key
        m = producer.render_for_context(
            kind, {"segment": seg, "heading": self._WEATHER_SEG_HEADINGS.get(seg_key, "Weather")},
            _RENDER_CACHE_DIR, hold_seconds=self._JUNCTION_CARD_HOLD_SECONDS, fades=True)
        f = self._manifest_to_file(m) if m else None
        if not f:
            return None
        return self._clip_with_voiceover(f, line) if line else f

    def _primed_weather_line(self, seg_key: str) -> Optional[str]:
        """The primed line for `seg_key`, if one was made recently enough."""
        primed = getattr(self, "_weather_vo", None) or {}
        stale = time.time() - primed.get("ts", 0) > self._WEATHER_VO_MAX_AGE
        line = None if stale else (primed.get("lines") or {}).get(seg_key)
        self._log_prime_use("weather_line", bool(line),
                            f"{seg_key}{' (stale)' if stale and primed else ''}")
        return line

    def _primed_weather_card(self, seg_key: str) -> Optional[str]:
        """The finished, voiced card for `seg_key` — ready to air with no
        render at all — if one was primed recently and is still on disk."""
        primed = getattr(self, "_weather_vo", None) or {}
        stale = time.time() - primed.get("ts", 0) > self._WEATHER_VO_MAX_AGE
        f = None if stale else (primed.get("files") or {}).get(seg_key)
        f = f if f and self._safe_exists(f) else None
        self._log_prime_use("weather_card", bool(f),
                            f"{seg_key}{' (stale)' if stale and primed else ''}")
        return f

    def _prime_evening_promo_async(self, slots: List[dict], idx: int):
        """Build the NEXT break's multi-slide voiced evening promo in a
        background thread, keyed by that break's time, so it's ready without
        ever freezing the run loop. Primes once per break."""
        try:
            rules = _load_advert_rules()
            if not rules.get("evening_promo_enabled", True):
                return
            now = _now_secs()
            start = _slot_secs({"time": rules.get("evening_promo_start", "17:00")})
            end = _slot_secs({"time": rules.get("evening_promo_end", "21:30")})
            in_window = (start <= now < end) if start <= end else (now >= start or now < end)
            if not in_window:
                return
            nb = next(((i, s) for i, s in enumerate(slots[idx + 1:], start=idx + 1)
                       if s.get("type") in ("adverts", "advert")), None)
            if not nb:
                return
            nb_idx, nb_slot = nb
            key = nb_slot.get("time")
            ep = getattr(self, "_evening_promo", None) or {"key": None, "files": []}
            if ep.get("key") == key or getattr(self, "_evening_promo_priming", None) == key:
                return
            count = max(2, min(4, int(rules.get("evening_promo_count", 3))))
            upcoming = self._upcoming_programme_slots(slots, nb_idx, count)
            if len(upcoming) < 2:
                return
            self._evening_promo_priming = key

            gen = self._channel_gen     # a line for a channel since left is dropped
            def _work():
                try:
                    planned = self._planned_line("evening_promo", key)
                    files = self._build_evening_promo_slides(
                        upcoming, planned if isinstance(planned, list) else None)
                    if files:
                        if self._channel_gen != gen:
                            return
                        self._evening_promo = {"key": key, "files": files}
                        logger.info("Evening promo primed for break %s: %d slide(s)", key, len(files))
                except Exception:  # noqa: BLE001
                    logger.exception("Evening promo prime failed")
                finally:
                    self._evening_promo_priming = None
            threading.Thread(target=_work, daemon=True, name="prime-evening-promo").start()
        except Exception:  # noqa: BLE001
            logger.exception("Evening promo prime scheduling failed")

    def _prime_closedown_async(self, slots: List[dict], idx: int):
        """Pre-generate the closedown sign-off line + its resolved audio in
        the background, keyed by today's day-name — mirrors
        _prime_evening_promo_async's forward scan, but only for the spoken
        line (see build_closedown's `precomputed_closedown` param): the
        ident/testcard/anthem/teletext selection stays exactly as
        synchronous as it is today."""
        closing = next((s for s in slots[idx + 1:idx + 3] if s.get("type") == "closedown"), None)
        if not closing:
            return
        # The day it is SAID, which after midnight is the day the station opens
        # again: worked out from now, a channel closing at 00:04 kept it under
        # the evening before and named the wrong programme.
        said = datetime.fromtimestamp(self._sign_off_epoch(closing))
        day_name = said.strftime("%A").lower()
        if self._closedown.get("key") == day_name or self._closedown_priming == day_name:
            return
        self._closedown_priming = day_name

        gen = self._channel_gen     # a line for a channel since left is dropped
        def _work():
            try:
                from playout.continuity_script import closedown_line, brand_line, spoken_title
                import voiceover_config
                from playout import llm_script
                opens = self._live_day_slots(self._tomorrow_day(said))
                first = (self._upcoming_programme_slots(opens, -1, 1) or [{}])[0]
                next_title, next_time = first.get("title"), first.get("time")
                text = self._planned_line("closedown", day_name)
                if not text or (next_title and spoken_title(next_title) not in text):
                    llm_line = None
                    if next_title and next_time:
                        llm_line = llm_script.generate_line(
                            "closedown", {"title": next_title, "time_str": next_time})
                    text = (brand_line(llm_line) if llm_line
                            else closedown_line(next_title, next_time))
                audio = voiceover_config.resolve_voice_audio(text, "closedown")
                if audio:
                    if self._channel_gen != gen:
                        return
                    self._closedown = {"key": day_name, "text": text, "audio": audio}
            except Exception:  # noqa: BLE001
                logger.exception("Closedown prime failed")
            finally:
                self._closedown_priming = None

        threading.Thread(target=_work, daemon=True, name="prime-closedown").start()

    @staticmethod
    def _sign_off_epoch(closing: dict) -> float:
        """When a closedown slot of the day now running begins (epoch)."""
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        at = midnight.timestamp() + _slot_secs(closing)
        return at + 86400 if at < time.time() - 3600 else at

    def _goodnight_vo(self) -> Optional[dict]:
        """The primed goodnight for the closedown's clock, {"audio", "secs"}.
        Said once: coming back to the channel later in the night is not another
        end of the day."""
        have = getattr(self, "_closedown", None) or {}
        if (have.get("said") or have.get("key") != datetime.now().strftime("%A").lower()
                or not self._safe_exists(have.get("audio") or "")):
            return None
        secs = duration_cache.get_duration(str(have["audio"]))
        if not secs:
            return None
        have["said"] = True
        self._log_vo("closedown", have.get("text"))
        logger.info("Goodnight over the clock: %s", have.get("text"))
        return {"audio": str(have["audio"]), "secs": float(secs)}

    def _evening_promo_files(self, slots: List[dict], idx: int) -> List[str]:
        """The primed multi-slide evening promo for THIS break, if it's ready —
        consumed so it shows once, never repeats. Empty if not primed (nothing
        blocks; no black screen)."""
        key = slots[idx].get("time") if 0 <= idx < len(slots) else None
        ep = getattr(self, "_evening_promo", None) or {"key": None, "files": []}
        if key and ep.get("key") == key and ep.get("files"):
            self._evening_promo = {"key": None, "files": []}   # consume regardless
            # Skip if a slack-fill evening card just showed (no back-to-back).
            if time.time() - self._last_evening_promo_at < self._EVENING_PROMO_MIN_GAP_SECS:
                return []
            self._last_evening_promo_at = time.time()
            logger.info("Evening promo: %d slide(s) for break %s", len(ep["files"]), key)
            return list(ep["files"])
        return []

    def _prime_transition_async(self, title: Optional[str]):
        """Pre-generate the "we continue with..." break-return line for the
        CURRENT programme, as soon as its title is known (well before its
        first break), AND pre-render it baked over a real bumper via
        _clip_with_voiceover — the same safe, self-contained mux every other
        VO card already uses (sized to the VO's own length, so it can never
        be cut off — see _clip_with_voiceover's own docs). Consumed by
        _play_break, which re-primes immediately after each use so a
        programme with several breaks gets a different line each time
        rather than repeating one.

        Deliberately NOT live-mixed over a playing bumper (mpv audio-add +
        lavfi-complex + pause/rewind) — that path caused two separate real
        incidents live (VO clipped at the start/end, then a stuck-paused
        freeze from an attempted fix) before being retired in favour of
        this pre-render approach."""
        if not title or self._transition.get("title") == title or self._transition_priming == title:
            return
        self._transition_priming = title

        gen = self._channel_gen     # a line for a channel since left is dropped
        def _work():
            try:
                from playout.continuity_script import transition_line, brand_line
                from playout import llm_script
                llm_line = llm_script.generate_line(
                    "transition", {"title": title, "path": self._path_for_title(title)})
                text = brand_line(llm_line) if llm_line else transition_line(title)
                bumper = self._bumper_file()
                if not bumper:
                    return
                clip = self._clip_with_voiceover(bumper, text)
                if clip:
                    if self._channel_gen != gen:
                        return
                    self._transition = {"title": title, "path": clip}
                    self._log_vo("transition", text)
            except Exception:  # noqa: BLE001
                logger.exception("Transition prime failed")
            finally:
                self._transition_priming = None

        threading.Thread(target=_work, daemon=True, name="prime-transition").start()

    def _prime_vo_async(self, title: Optional[str]):
        """Generate the 'coming up next on <station>, <title>' line for an
        upcoming programme in the background, AND pre-render it baked over
        a real ident via _clip_with_voiceover (see _prime_transition_async's
        docstring for why this replaced live-mixing the VO over a playing
        ident at junction time)."""
        if not title or self._vo.get("title") == title or self._vo_priming == title:
            return
        self._vo_priming = title

        gen = self._channel_gen     # a line for a channel since left is dropped
        def _work():
            try:
                made = self._coming_up_clip(title)
                if made:
                    if self._channel_gen != gen:
                        return
                    self._vo = {"title": title, "path": made[0]}
                    logger.info("Continuity VO ready: %s", made[1][:70])
                    self._log_vo("coming_up_next", made[1])
            except Exception:  # noqa: BLE001
                logger.exception("VO generation failed")
            finally:
                self._vo_priming = None

        threading.Thread(target=_work, daemon=True, name="prime-vo").start()

    def _coming_up_clip(self, title: str) -> Optional[Tuple[str, str]]:
        """(an ident with the line for what is next over it, the line), or None."""
        from playout.continuity_script import coming_up_next_line, brand_line
        from playout import llm_script
        text = self._planned_line("coming_up_next", title)
        if not text:
            text = llm_script.generate_line(
                "coming_up_next", {"title": title, "path": self._path_for_title(title)})
            text = brand_line(text) if text else coming_up_next_line(
                title, time_str=self._time_for_title(title))
        ident = self._ident_file()
        clip = self._clip_with_voiceover(ident, text, ident=True) if ident else None
        return (clip, text) if clip else None

    @staticmethod
    def _junction_slides_key(slots: List[dict], idx: int) -> Optional[str]:
        """Identity of the programme_junction INTO slot `idx` — the key that ties
        a pre-primed slide set (built during the previous programme) to the
        junction that should consume it. The coming_up slides depend only on
        which programme the junction introduces (it computes 'upcoming after
        idx'), so that slot's time+title identifies the set."""
        if 0 <= idx < len(slots):
            s = slots[idx]
            return f"{s.get('time')}|{s.get('title')}"
        return None

    def _prime_junction_slides_async(self, slots: List[dict], idx: int):
        """#2 (pre-build): while the CURRENT programme (slot `idx`) plays, build
        the NEXT programme_junction's "coming up" slides in the background and
        STORE them, so that junction consumes the finished clips instead of
        running 4+ cold Kokoro TTS builds on the critical path.

        Store-and-consume (not just cache-warm) because the continuity lines are
        randomly phrased per call — rebuilding at the junction would generate
        DIFFERENT text and miss any cache. `_build_coming_up_step` consumes the
        stored set when its key matches. Best-effort: if the prime hasn't landed
        (short previous programme, schedule changed), the junction builds fresh,
        still overlapped with the cheap clips by _play_junction_sequence."""
        try:
            if not self._junction_seq_assigned("programme_junction"):
                return
            import saved_sequences
            seq = saved_sequences.sequence_for_moment("programme_junction") or {}
            cu = next((s for s in seq.get("steps", []) if s.get("type") == "coming_up"), None)
            if not cu:
                return
            # The junction fires INTO the next programme slot; prime from that
            # slot's index (its coming_up computes 'upcoming after' it).
            j = next((i for i in range(idx + 1, len(slots))
                      if slots[i].get("type") in self._PROG_TYPES
                      and (slots[i].get("media") or slots[i].get("path"))), None)
            if j is None:
                return
            key = self._junction_slides_key(slots, j)
            if not key:
                return
            primed = getattr(self, "_junction_slides", None)
            if (primed and primed.get("key") == key) \
                    or getattr(self, "_slides_priming_key", None) == key:
                return
            self._slides_priming_key = key
            count = int(cu.get("count") or 3)
            built_for = self._channel_number

            def _work():
                try:
                    files = self._coming_up_slides(list(slots), j, count)
                    if files:
                        # Stamped with the channel these were built FOR. The
                        # slot is one box-wide field and the key only describes
                        # the schedule, so a set primed against another
                        # station's listings could satisfy it — on 2026-08-12 a
                        # Channel A break announced "All tomorrow, here on Channel B",
                        # and another named a programme that exists only on
                        # Channel B's schedule. Whatever route built them, a set
                        # that was not made for the channel about to air it must
                        # not be used by it.
                        # ...the channel when the build STARTED: it can outlive
                        # a channel change.
                        if built_for != self._channel_number:
                            return
                        self._junction_slides = {"key": key, "files": files,
                                                 "channel": built_for}
                        logger.info("Primed junction slides for %s (%d slide(s))",
                                    slots[j].get("title"), len(files))
                except Exception:  # noqa: BLE001
                    logger.exception("Junction slide priming failed")
                finally:
                    self._slides_priming_key = None

            threading.Thread(target=_work, daemon=True, name="prime-junction-slides").start()
        except Exception:  # noqa: BLE001 — priming must never disturb playout
            logger.debug("Could not start junction slide priming", exc_info=True)

    # Includes the fullwidth vertical line "｜" (U+FF5C) — common in
    # YouTube-sourced filenames (used in place of "|", which isn't legal in
    # a Windows filename) and, unlike a plain "|", easy to miss when eyeballing
    # a title.
    _BRAND_SPLIT_RE = re.compile(r"\s*[|｜\-\[\(]\s*")
    # A decade/format label with no brand in it ("80's UK TV Advert",
    # "1980s UK TV Advert", "BBC Public Information Film") — real filenames
    # in this library commonly lead with one of these before the actual
    # brand ("80's UK TV Advert - Old Spice - For Christmas.mp4"). Taking
    # the first split segment blindly would group 19+ unrelated brands
    # under that one generic label; skip past it to find the real one.
    _GENERIC_ADVERT_PREFIX_RE = re.compile(
        r"^(?:(?:19|20)?\d{2}'?S?\s+)?(?:UK\s+)?(?:BBC\s+)?(?:TV\s+)?"
        r"(?:ADVERTS?|ADVERTISEMENTS?|COMMERCIALS?|PUBLIC\s+INFORMATION\s+FILMS?)$",
        re.IGNORECASE,
    )

    @classmethod
    def _advert_brand(cls, path: str) -> str:
        """Best-effort brand/series key from an advert's filename, so a break
        doesn't repeat the same brand even across different cuts of it (e.g.
        two different PG Tips ads). Splits on '|', ' - ', '(', '[' and takes
        the first segment that isn't just a generic decade/format label."""
        stem = Path(path).stem
        segments = [s.strip() for s in cls._BRAND_SPLIT_RE.split(stem) if s.strip()]
        for seg in segments:
            if not cls._GENERIC_ADVERT_PREFIX_RE.match(seg):
                return seg.upper()
        return (segments[0] if segments else stem).strip().upper()

    def _draw_advert(self) -> Optional[Dict[str, Any]]:
        """One advert, drawn from a shuffled bag of every eligible advert —
        the bag empties before anything repeats, then reshuffles, so the
        whole library gets a fair turn instead of a uniform-random pick
        letting an over-represented brand dominate. While a season is active
        (see seasons.py), the bag is refilled from the seasonally-boosted
        pool, so a Christmas-tagged advert is simply overrepresented in the
        fair shuffle — still varied, just skewed, not forced every draw."""
        # Narrowed to this channel's advert folder, if it has one — the bag
        # is per-channel and cleared on a switch (see _apply_channel), so a
        # channel with its own ad reel never draws the other's.
        if not self._advert_bag:
            bag = self._build_advert_bag()
            if not bag:
                return None
            self._advert_bag = bag
        elif len(self._advert_bag) < self._ADVERT_BAG_LOW_WATER:
            self._top_up_advert_bag_async()
        return self._advert_bag.pop()

    # -- seasonal pooling ---------------------------------------------------
    # At strength 1.0 seasonal adverts make up roughly this share of airings;
    # scaled by the season's strength (0.85 -> ~25%). A MIX, never only them:
    # a handful of Christmas spots can't carry every break on their own.
    _SEASONAL_ADVERT_SHARE = 0.3
    _ADVERT_BAG_LOW_WATER = 25

    def _seasonal_pool(self, source_name: str, content_kind: str):
        """(pool, preferred, strength) for a draw from `source_name`.

        `pool` is everything this channel may air from that source PLUS every
        other source of the same type whose own tags match an active season
        (the "Christmas Adverts" / "Christmas Ident" folders) — those were
        separate sources that no draw ever reached, so seasonal items never
        aired. Out of season it is exactly the source's own eligible list.
        `preferred` is the season-tagged part of `pool`. (2026-12-02)"""
        sc = self._scanner
        pool = [i for i in (sc.get_eligible(source_name) or [])
                if i.get("path") and self._channel_allows(i.get("path"))]
        try:
            import seasons
            tags, strength = seasons.boost_tags_for(content_kind)
        except Exception:  # noqa: BLE001
            return pool, [], 0.0
        if not tags or strength <= 0:
            return pool, [], 0.0
        wanted = set(tags)
        sources = getattr(sc, "sources", {}) or {}
        stype = (sources.get(source_name) or {}).get("type")
        preferred = [i for i in pool if wanted & sc._item_tags(source_name, i)]
        seen = {i.get("path") for i in pool}
        for name, src in sources.items():
            if name == source_name or not stype or src.get("type") != stype:
                continue
            if not (wanted & set(src.get("tags") or [])):
                continue
            for it in sc.get_eligible(name) or []:
                p = it.get("path")
                if p and p not in seen and self._channel_allows(p):
                    seen.add(p)
                    it2 = {**it, "source": name}
                    pool.append(it2)
                    preferred.append(it2)
        return pool, preferred, strength

    def _build_advert_bag(self) -> List[dict]:
        t0 = time.monotonic()
        pool, preferred, strength = self._seasonal_pool("adverts", "adverts")
        if not pool:
            return []
        bag = list(pool)
        # Kept only when there are few: see for_a_small_library.
        self._few_adverts = bag[:] if len(bag) <= 150 else []
        n_s = len(preferred)
        n_o = len(pool) - n_s
        extra = 0
        if n_s and n_o and strength > 0:
            share = min(0.6, self._SEASONAL_ADVERT_SHARE * strength)
            extra = int(round(share * n_o / (1.0 - share) / n_s)) - 1
            if extra > 0:
                bag.extend(preferred * extra)
        random.shuffle(bag)
        logger.info("Advert rotation refilled: %d spot(s), %d seasonal x%d, in %.1fs",
                    len(bag), n_s, (max(0, extra) + 1) if n_s else 0, time.monotonic() - t0)
        return bag

    def _top_up_advert_bag_async(self) -> None:
        """Refill the rotation BEFORE it runs dry, off the junction's path:
        new spots go underneath (pop() takes from the end), so the order
        already drawn up is untouched."""
        if getattr(self, "_advert_topup_running", False):
            return
        self._advert_topup_running = True
        ch = getattr(self, "_channel_number", None)

        def _work():
            try:
                bag = self._build_advert_bag()
                # A channel switch clears the bag; don't refill it with the
                # channel we've just left.
                if bag and getattr(self, "_channel_number", None) == ch:
                    self._advert_bag[:0] = bag
            except Exception:  # noqa: BLE001
                logger.debug("Advert rotation top-up failed", exc_info=True)
            finally:
                self._advert_topup_running = False
        threading.Thread(target=_work, daemon=True, name="advert-topup").start()

    def _exclusive_seasonal_ident(self, source_name: Optional[str]) -> Optional[str]:
        """While an `exclusive` idents season is active: one of ITS idents
        for this channel, else None (no such season, or nothing for this
        channel in it — then the usual idents carry on)."""
        try:
            import seasons
            if not seasons.exclusive_tags_for("idents"):
                return None
            _pool, preferred, _s = self._seasonal_pool(source_name or "idents", "idents")
            preferred = [i for i in preferred if self._safe_exists(i.get("path"))]
            if preferred:
                return random.choice(preferred)["path"]
        except Exception:  # noqa: BLE001
            logger.debug("Exclusive seasonal ident lookup failed", exc_info=True)
        return None

    def _estimate_seq_step_seconds(self, step: dict) -> float:
        """Rough, cheap estimate of how long one sequence step will occupy —
        used only to reserve room for it against a dynamic advert_break
        ceiling (see _run_junction_steps), never to size anything precisely.
        Deliberately generous rather than exact: the wall-clock boundary
        check every clip already makes is what actually prevents an overrun,
        so the worst case of a rough estimate is a slightly smaller ad break,
        never a longer sequence than the junction has room for."""
        stype = step.get("type")
        if stype == "fade":
            try:
                return max(0.2, float(step.get("seconds") or 0.5))
            except (TypeError, ValueError):
                return 0.5
        if stype == "promo_reel":
            return (duration_cache.get_duration(step.get("path")) or 50.0) + self._CLIP_CHANGEOVER_SECS
        if stype in ("bumper", "programme", "film", "advert"):
            path = step.get("path")
            return (duration_cache.get_duration(path) if path else None) or 12.0
        if stype == "ident":
            # A random pick has no file yet, so there is nothing to measure.
            path = step.get("path") if step.get("pick") != "random" else None
            base = (duration_cache.get_duration(path) if path else None) or 12.0
            # A VOICED ident is held for as long as the line takes, which is
            # longer than the clip — the ident_vo step this replaced reserved a
            # flat 10s for exactly that, so never estimate below it.
            return base if self._step_voice(step) == "off" else max(base, 10.0)
        if stype in ("coming_up", "on_tomorrow", "now_next") and step.get("possibility"):
            # MEASURED, not guessed. The flat guesses held 66s for two promos
            # that run 16, and an advert break pays for every second held: on
            # 2026-12-09 20:59 that threw out 4 of 5 booked adverts. One that
            # isn't ready will not air (see the builder), so it holds nothing.
            return self._ready_step_seconds(step) or 0.0
        if stype == "coming_up":
            return 18.0 * int(step.get("count") or 3)
        if stype == "on_tomorrow":
            return 15.0 * int(step.get("count") or 3)
        if stype in ("ident_vo", "now_next"):
            return 10.0
        if stype in ("promo", "card"):
            # A weather card that is already made has a real length. The flat
            # figure held 45s for three that ran 24, out of the advert break.
            try:
                seg = self._weather_step_segment(step)
                made = ((getattr(self, "_weather_vo", None) or {}).get("files") or {}).get(seg) if seg else None
                secs = duration_cache.get_duration(made) if made else None
                if secs:
                    return float(secs) + self._CLIP_CHANGEOVER_SECS
            except Exception:  # noqa: BLE001 — an estimate only
                pass
            # A producer-card hold is hostage to _MAX_HELD_CLIP_SECS whenever
            # the source clip is that long or longer (a static placeholder
            # like "Static 1992"), which is the common case — see
            # _clip_with_voiceover.
            return self._MAX_HELD_CLIP_SECS
        if stype == "clock":
            # A junction clock now speaks its own line, and is held for it.
            try:
                secs = float(step.get("seconds") or 6.0)
            except (TypeError, ValueError):
                secs = 6.0
            return secs if self._step_voice(step) == "off" else max(secs, 10.0)
        if stype == "advert_break":
            return 0.0   # never reserve room for a second ad break in the same run
        if stype == "saved":
            return 20.0   # nested sequence — coarse guess, rare in practice
        return 5.0   # clock/teletext/testcard/startup_caption/standby/break_end_card/etc.

    def _ready_step_seconds(self, step: dict) -> Optional[float]:
        """Airtime of an optional promo step that is already built, or None if
        it isn't."""
        if self._possibility_step_is_cold(step):
            return None
        box = {"coming_up": "_junction_slides", "on_tomorrow": "_tomorrow",
               "now_next": "_now_next"}.get(step.get("type"))
        files = (getattr(self, box or "", None) or {}).get("files") or []
        if isinstance(files, str):
            files = [files]
        return sum((duration_cache.get_duration(f) or 9.0) + 0.7 for f in files) or None

    @staticmethod
    def _with_bumper_roles(steps: List[dict]) -> List[dict]:
        """`steps` with each bumper marked "open" (leads into an advert break)
        or "close" (comes back out of one). Both are only right around adverts
        that really air: with none between them they went out back to back, 61
        times in a month of logs."""
        out, seen_break = [], False
        for i, s in enumerate(steps):
            if s.get("type") == "bumper" and not s.get("bumper_role"):
                nxt = next((x for x in steps[i + 1:] if x.get("type") != "fade"), None)
                if nxt is not None and nxt.get("type") == "advert_break":
                    s = {**s, "bumper_role": "open"}
                elif seen_break:
                    s = {**s, "bumper_role": "close"}
            elif s.get("type") == "advert_break":
                seen_break = True
            out.append(s)
        return out

    def _note_spot(self, path: str) -> None:
        self._junction_spots += 1
        self._junction_spots_aired.add(str(path))
        self._charge_hour(path)

    # -- what has really aired, for the live draw ---------------------------
    # The schedule books each clock hour up to its allowance, but a live draw
    # (an unbooked junction, a gap) knew nothing of it: 18:00 on 2026-12-22
    # carried fourteen minutes. Booked spots are counted, never refused.

    # Public information films. Not advertising, so the hour's allowance does not
    # apply to them: they are what a gap gets once its adverts are used up, as
    # the ITV regions and Channel 4 did. Any source tagged "PIF" counts.
    _PIF_MAX_PLAYS_PER_DAY = 2
    _PIF_POOL_SECS = 600.0

    def _pif_paths(self) -> List[str]:
        now, ch = time.monotonic(), getattr(self, "_channel_number", None)
        at, of, paths = getattr(self, "_pif_pool", (None, None, []))
        if at is not None and of == ch and now - at < self._PIF_POOL_SECS:
            return paths
        paths = []
        try:
            sc = self._scanner
            for name, src in (getattr(sc, "sources", {}) or {}).items():
                if "pif" in {str(t).strip().lower() for t in (src.get("tags") or [])}:
                    paths += [i["path"] for i in (sc.get_eligible(name) or [])
                              if i.get("path") and self._channel_allows(i["path"])]
        except Exception:  # noqa: BLE001 - a gap filler must never stop playout
            logger.warning("Could not list the public information films", exc_info=True)
        self._pif_pool = (now, ch, paths)
        return paths

    def _spot_limit(self, path: Optional[str], max_spot_secs: float) -> float:
        """The longest this spot may be: information films have their own limit."""
        from playout.advert_planner import spot_limit
        return spot_limit(max_spot_secs, bool(path) and str(path) in self._pif_paths())

    def _pick_pifs(self, room: float, limit: int = 3) -> List[str]:
        """Up to `limit` public information films that fit in `room` seconds,
        the least played today first."""
        pool = [p for p in self._pif_paths() if self._plays_today(p) < self._PIF_MAX_PLAYS_PER_DAY]
        random.shuffle(pool)
        pool.sort(key=self._plays_today)
        picks: List[str] = []
        for p in pool:
            secs = duration_cache.get_duration(p) or 0.0
            if secs and secs + self._CLIP_CHANGEOVER_SECS <= room and self._safe_exists(p):
                picks.append(p)
                room -= secs + self._CLIP_CHANGEOVER_SECS
                if len(picks) >= limit:
                    break
        return picks

    # Starting the next programme this early beats another information film.
    _ROLL_EARLY_SECS = 180.0

    def _pifs_among(self, paths) -> int:
        known = set(self._pif_paths()) if paths else ()
        return sum(str(p) in known for p in paths or ())

    def _spare_advert_room(self, rules: dict, slots: List[dict], idx: int) -> float:
        """Advert seconds this gap may add to what was booked for it: what the
        clock hour has left once everything still booked in it is counted. A long
        break is capped as any run is. The booking counts information films as
        advertising and the hour does not, so there is often a minute or two."""
        if not rules.get("enabled", True):
            return 0.0
        now = datetime.now()
        known = set(self._pif_paths())
        ads = lambda run: self._spots_seconds([p for p in run or [] if str(p) not in known])
        room = self._hour_advert_room(rules)
        for j in range(idx + 1, len(slots)):
            s = slots[j]
            if str(s.get("time") or "")[:2] != f"{now.hour:02d}":
                break
            runs = list(s.get("banded_adverts") or []) + [b.get("adverts") for b in s.get("break_plan") or []]
            # The next slot's own are this break, and count here only if they
            # are still to come.
            if j > idx + 1 or not getattr(self, "_junction_spots_aired", None):
                runs += [s.get("junction_adverts"), s.get("gap_fill_adverts")]
            room -= sum(ads(r) for r in runs)
        return max(0.0, min(room, 3600.0 - now.minute * 60 - now.second,
                            self._SLACK_AD_RUN_MAX_SECS - ads(getattr(self, "_junction_spots_aired", None))))

    def _gap_adverts(self, rules: dict, slots: List[dict], idx: int, pifs_in: int) -> List[str]:
        """A run drawn live for a gap with nothing booked, leaving the hour what
        the breaks still booked in it need."""
        if not rules.get("max_advert_seconds_per_hour") or not rules.get("enabled", True):
            return self._pick_break_adverts(rules, pifs_in=pifs_in)
        room = min(float(rules.get("break_target_seconds") or 150), self._spare_advert_room(rules, slots, idx))
        return self._pick_break_adverts(rules, room, pifs_in=pifs_in) if room >= 10.0 else []

    def _more_pifs(self, deadline: float, aired: int, next_slot_secs: float, limit: int) -> List[str]:
        """Information films for a gap with no adverts to give it, `aired` having
        gone out in it already. After `limit` the next programme starts early
        instead: on 2026-12-24 a channel filled eight minutes with nothing else. Not
        more than _ROLL_EARLY_SECS early, though, and never over nine o'clock,
        where what comes next may not be fit for anything sooner."""
        now = _now_secs()
        left = limit - aired
        if left <= 0:
            if next_slot_secs - now <= self._ROLL_EARLY_SECS and not now < 21 * 3600 <= next_slot_secs:
                return []
            left = 1
        return self._pick_pifs(deadline - now, limit=min(3, left))

    def _ad_ledger(self) -> dict:
        led = getattr(self, "_ad_ledger_state", None)
        if led is None:
            led = self._ad_ledger_state = {"hours": {}, "plays": {}}
        return led

    def _recall_adverts(self) -> None:
        """Count what went out before a restart. Forgotten, the hour began again
        at nothing: eight minutes of adverts between 18:00 and 19:00 on
        2026-12-28, and a spot could have its three plays a day all over again."""
        try:
            import playout_log
            now = datetime.now()
            day = (now - timedelta(hours=5)).replace(hour=5, minute=0, second=0, microsecond=0)
            on_now, count = getattr(self, "_channel_number", None), 0
            for e in playout_log.events_between(day.timestamp(), now.timestamp()):
                if e.get("kind") != "advert" or not e.get("path") or e.get("channel") is None:
                    continue
                ran = float(e.get("aired") or e.get("duration") or 0.0) + self._CLIP_CHANGEOVER_SECS
                self._charge_hour(e["path"], min(now, datetime.fromtimestamp(e["ts"] + ran)), e["channel"])
                count += 1
            logger.info("Adverts already out today: %d, and %.0fs of them this hour", count,
                        sum(v for (ch, h), v in self._ad_ledger()["hours"].items()
                            if ch == on_now and h == now.replace(minute=0, second=0, microsecond=0)))
        except Exception:  # noqa: BLE001 - only a count
            logger.warning("Could not count the adverts already out today", exc_info=True)

    def _charge_hour(self, path: str, ended: Optional[datetime] = None, channel: Optional[int] = None) -> None:
        """Count one spot that has just finished, split across the clock hour
        if it straddled one."""
        from datetime import timedelta
        led = self._ad_ledger()
        ch = channel if channel is not None else getattr(self, "_channel_number", None)
        end = ended or datetime.now()
        left = (duration_cache.get_duration(path) or 0.0) + self._CLIP_CHANGEOVER_SECS
        if str(path) in self._pif_paths():
            left = 0.0                          # counted as a play, not as advertising
        while left > 0.01:
            hour = end.replace(minute=0, second=0, microsecond=0)
            if end == hour:
                hour -= timedelta(hours=1)
            chunk = min(left, (end - hour).total_seconds())
            key = (ch, hour)
            led["hours"][key] = led["hours"].get(key, 0.0) + chunk
            left -= chunk
            end = hour
        # A broadcast day runs past midnight; count plays by that day.
        day = ((ended or datetime.now()) - timedelta(hours=5)).date()
        pkey = (ch, day, str(path))
        led["plays"][pkey] = led["plays"].get(pkey, 0) + 1
        oldest = datetime.now() - timedelta(hours=3)
        for k in [k for k in led["hours"] if k[1] < oldest]:
            del led["hours"][k]
        for k in [k for k in led["plays"] if k[1] < day - timedelta(days=1)]:
            del led["plays"][k]

    def _hour_advert_room(self, rules: dict, at: Optional[datetime] = None) -> float:
        """Advert seconds this clock hour still allows (inf = no limit set)."""
        cap = float(rules.get("max_advert_seconds_per_hour") or 0.0)
        if cap <= 0:
            return float("inf")
        hour = (at or datetime.now()).replace(minute=0, second=0, microsecond=0)
        used = self._ad_ledger()["hours"].get((getattr(self, "_channel_number", None), hour), 0.0)
        return max(0.0, cap - used)

    def _plays_today(self, path: str) -> int:
        from datetime import timedelta
        day = (datetime.now() - timedelta(hours=5)).date()
        return self._ad_ledger()["plays"].get(
            (getattr(self, "_channel_number", None), day, str(path)), 0)

    def _booked_spots(self, junction: Optional[List[str]], nxt_slot: Optional[dict],
                      room: float) -> Optional[List[str]]:
        """Every advert the schedule booked before `nxt_slot`, as ONE run: the
        junction's own and the gap fill's. Kept apart, a junction booked with
        none played its bumpers round nothing and the gap's adverts outside
        them. [] = no adverts here, None = draw them live."""
        slot = nxt_slot or {}
        run = list(junction or [])
        run += [p for p in (slot.get("gap_fill_adverts") or []) if p and p not in run]
        if run:
            return run
        if junction is None:
            return None
        return None if room >= 25 and not slot.get("gap_ads_capped") else []

    def _spots_seconds(self, spots: Optional[List[str]]) -> float:
        return sum((duration_cache.get_duration(p) or 0.0) + self._CLIP_CHANGEOVER_SECS
                   for p in (spots or []))

    def _fit_optional(self, steps: List[dict], room: float) -> List[dict]:
        """`steps` less the optional promos that aren't built or don't fit in
        `room` seconds, last ones dropped first."""
        keep = [s for s in steps if not self._possibility_step_is_cold(s)]
        while sum(self._estimate_seq_step_seconds(s) for s in keep) > room:
            i = next((i for i in range(len(keep) - 1, -1, -1)
                      if keep[i].get("possibility") and keep[i].get("type") != "bumper"), None)
            if i is None:
                break
            keep.pop(i)
        return keep

    def _no_room_for_optional(self, f: str, later: List[dict], boundary: int) -> bool:
        """Would optional clip `f` push this junction's required steps past the
        boundary? Judged on real lengths; it used to be a flat 30 seconds."""
        need = duration_cache.get_duration(f, probe=False) or 10.0
        need += sum(self._estimate_seq_step_seconds(s) for s in later if not s.get("possibility"))
        return _now_secs() + need > boundary + 1

    def _possibility_step_is_cold(self, step: dict) -> bool:
        """True when `step` is an OPTIONAL (`possibility`) sequence step whose
        content has NOT been pre-primed, so building it here would run cold
        Kokoro TTS on the junction's critical path — minutes, with the holder
        ident looping on screen for the whole of it.

        Only `coming_up` / `on_tomorrow` / `now_next` are judged: their
        continuity lines are randomly phrased per call (see
        _prime_junction_slides_async's docstring), so an unprimed rebuild can
        never be a cache hit — "not primed" IS "cold" for exactly these.

        This is the COLD-RESTART case. run() already fires every _prime_*_async
        the moment it tunes into a slot, so the normal path has a whole
        programme of lead time; but a restart that lands 32 seconds before that
        slot's junction gives the primers no lead at all. On 2026-07-29 an
        HDMI-watchdog restart at 09:52:25 tuned into a programme with 32s left,
        and the 09:52:57 junction then paid ~4 minutes of serial cold synths
        (waits of 40s and 27s logged, holder looping throughout) for two steps
        the operator had explicitly marked OPTIONAL. Dropping an optional step
        rather than blocking the junction on it is exactly what `possibility`
        means; the REQUIRED steps are never touched by this."""
        if not step.get("possibility"):
            return False
        stype = step.get("type")
        try:
            if stype == "coming_up":
                primed = getattr(self, "_junction_slides", None) or {}
                if not primed.get("files"):
                    return True
                if primed.get("channel") not in (None, self._channel_number):
                    return True          # another station's; it will be discarded
                slots, idx = self._todays_slots_now_idx()
                return primed.get("key") not in self._junction_slides_keys(slots, idx)
            if stype == "on_tomorrow":
                from datetime import timedelta
                day = self._tomorrow_day()
                key = (day, max(2, min(4, int(step.get("count") or 3))))
                cached = getattr(self, "_tomorrow", None) or {}
                return not (cached.get("key") == key and cached.get("files"))
            if stype == "now_next":
                slots, idx = self._todays_slots_now_idx()
                upcoming = self._upcoming_programme_slots(slots, idx, 1)
                if not upcoming:
                    return False
                cur = self._current_programme_slot(slots, idx)
                key = (cur.get("title") if cur else None, upcoming[0].get("title"))
                cached = getattr(self, "_now_next", None) or {}
                return not (cached.get("key") == key and cached.get("files"))
        except Exception:  # noqa: BLE001 — this check must never cost us a step
            logger.debug("Could not tell whether the '%s' step is primed", stype, exc_info=True)
        return False

    # Tolerance for float/probe rounding only — NOT a "go over by a bit"
    # allowance. A break's advert total must never exceed its ceiling; this
    # just keeps a spot that's a few frames over (probe imprecision) from
    # being rejected for no real reason.
    _CEILING_PROBE_FUZZ_SECS = 0.75
    # What each advert takes beyond its own length: the sound buffer playing
    # out, then the next file opening. Measured 1.3-2.0s on 2026-12-09.
    _CLIP_CHANGEOVER_SECS = 1.7

    def _pick_break_adverts(self, rules: dict, ceiling: Optional[float] = None,
                            by_hand: bool = False, pifs_in: int = 0) -> List[str]:
        """A flat list of advert paths for one break, filled as close to
        `ceiling` as what's in the library allows WITHOUT EVER EXCEEDING it
        (falls back to the flat config break_target_seconds when `ceiling`
        isn't given — Control Desk's manual 'force break' and the slack-fill
        gap adverts have no schedule/junction context to size against).
        Rotated via _draw_advert with one-brand-per-break preferred (falls
        back to a repeated brand only if the library runs short of distinct
        ones). Each individual spot is separately capped by max_advert_seconds
        regardless of break length.

        This is a true ceiling, not a soft target: a break can come in UNDER
        it (nothing wrong with that — better than overrunning into the next
        programme) but never over. The one consequence is a break can end up
        with zero adverts if literally nothing in the library is short enough
        to fit (vanishingly rare in practice, and still correct — the
        alternative is airing over the junction boundary).

        Bounded as well by what this clock hour has left, unless the operator
        asked for the break (`by_hand`), and by the information films a break may
        have, `pifs_in` of them gone out in it already."""
        cap = float(ceiling) if ceiling is not None else float(rules.get("break_target_seconds", 150))
        max_spot_secs = rules.get("max_advert_seconds") or 0
        min_spot_secs = float(rules.get("min_advert_seconds") or 0)
        from playout.advert_planner import for_a_small_library, pif_limit
        max_plays = int(for_a_small_library(rules, getattr(self, "_few_adverts", [])).get("max_advert_plays_per_day") or 0)
        pifs_left = pif_limit(rules) - pifs_in
        known_pifs = set(self._pif_paths())
        if not by_hand:
            room = self._hour_advert_room(rules)
            if room < cap:
                logger.info("Live advert draw limited to %.0fs: this hour's allowance", room)
                cap = room
            if cap < max(min_spot_secs, 1.0):
                return []
        picks: List[str] = []
        used_brands: set = set()
        deferred: List[str] = []
        acc, last = 0.0, None
        for _ in range(_BREAK_DRAW_MAX_ITERS):
            if acc >= cap - self._CEILING_PROBE_FUZZ_SECS:
                break
            item = self._draw_advert()
            if not item:
                break
            p = item.get("path")
            if not p or p == last or not self._safe_exists(p):
                continue
            secs = duration_cache.get_duration(p) or 0
            if max_spot_secs and secs > self._spot_limit(p, max_spot_secs):
                continue
            if min_spot_secs and 0 < secs < min_spot_secs:
                continue
            if max_plays and self._plays_today(p) >= max_plays:
                continue
            if str(p) in known_pifs and sum(str(q) in known_pifs for q in picks) >= pifs_left:
                continue
            secs += self._CLIP_CHANGEOVER_SECS if secs else 0
            # Every spot — including the first — must fit what's left of the
            # ceiling; one that doesn't is skipped in favour of a shorter one
            # rather than let it push the break over.
            if secs > (cap - acc) + self._CEILING_PROBE_FUZZ_SECS:
                continue
            brand = self._advert_brand(p)
            if brand in used_brands:
                deferred.append(p)
                continue
            picks.append(p)
            acc += secs
            last = p
            used_brands.add(brand)
        return picks

    def predict_break_offsets(self, media: str, source_path: Optional[str],
                              rules: Optional[dict] = None) -> List[float]:
        """Read-only PREDICTION of where mid-programme breaks will land for a
        NATURAL-length slot (no explicit break_plan from slot-fill sizing) —
        mirrors _play_programme_with_breaks's own real_points/breaks_for_
        duration/choose_break_times call exactly, so a slot with no plan (the
        common case for films) still gets an accurate "next break" estimate
        instead of the Control Desk countdown skipping straight to the next
        junction. Read-only: never mutates playout state."""
        total = duration_cache.get_duration(media) if media else None
        if not total:
            return []
        rules = rules or _load_advert_rules()
        if not (rules.get("enabled") and rules.get("within_programme_breaks")):
            return []
        from playout.advert_planner import choose_break_times
        real_points = self._real_break_points(source_path) if source_path else []
        n_breaks = _breaks_for_duration(total / 60, rules)
        if n_breaks <= 0:
            return []
        min_part_sec = rules.get("min_part_minutes", 5) * 60
        times = choose_break_times(real_points, n_breaks, total, min_part_sec)
        # The same move playout makes onto any inserted break's position.
        import inserted_breaks
        inserted = inserted_breaks.content_map(source_path or media).interior_positions(
            duration_cache.get_duration(media, probe=False, raw=True) or 0.0)
        if inserted and times:
            times = [u for u, _t, _a in self._breaks_onto_inserted(
                [(t, None, None) for t in times], inserted, total, None)]
        return times

    def preview_next_break_adverts(self, target_seconds: float, rules: Optional[dict] = None) -> List[dict]:
        """Read-only PREVIEW of which adverts would likely fill the very next
        upcoming break — mirrors _pick_break_adverts's selection logic, but
        works on a COPY of the live shuffled bag with an independent RNG, so
        it never mutates real rotation state (self._advert_bag / _draw_advert
        are untouched). Deliberately only meaningful for a break about to air
        soon: the real bag keeps moving underneath any break further out, so
        the Rundown tab only calls this for the very next one, not the
        whole day."""
        from title_utils import clean_title
        rules = rules or _load_advert_rules()
        rng = random.Random()
        bag = list(self._advert_bag)
        if not bag:
            bag = list(self._scanner.get_eligible("adverts") or [])
        rng.shuffle(bag)

        max_spot_secs = rules.get("max_advert_seconds") or 0

        out: List[dict] = []
        used_brands: set = set()
        acc = 0.0
        for item in bag:
            if out and acc >= target_seconds:
                break
            p = item.get("path")
            if not p or not self._safe_exists(p):
                continue
            dur = duration_cache.get_duration(p) or 0
            if max_spot_secs and dur > self._spot_limit(p, max_spot_secs):
                continue
            if out and dur > (target_seconds - acc) + _SPOT_FIT_SLACK_SECS:
                continue
            brand = self._advert_brand(p)
            if brand in used_brands:
                continue
            out.append({"title": clean_title(Path(p).stem), "duration": round(dur, 1)})
            used_brands.add(brand)
            acc += dur
        return out

    def _safe_exists(self, path: str) -> bool:
        """Path.exists() but tolerant of a stalled/dead NAS mount: CIFS/NFS
        going away mid-stat raises OSError (e.g. EHOSTDOWN/ENOTCONN) rather
        than the FileNotFoundError-shaped case Path.exists() is documented to
        swallow. On 2026-07-29 that OSError came straight out of here (via
        Path(media).exists()) and killed the run thread for six hours — see
        run()'s docstring. Treat any stat failure as "not available" so the
        caller falls back to something else instead of crashing; logged once
        per path (not once per call) so a share that's down for hours doesn't
        spam the log on every slot resolution attempt."""
        try:
            return Path(path).exists()
        except OSError as e:
            if path not in self._stalled_path_warned:
                self._stalled_path_warned.add(path)
                logger.warning("Treating '%s' as unavailable — stat failed: %s", path, e)
            self._maybe_recover_mount(path)
            return False

    # How long a single source root may take to answer before it counts as
    # gone. A live CIFS stat is sub-millisecond; a dead one can block for as
    # long as the mount's own timeouts, which is the thing we must not inherit
    # here — this check runs on the playout thread.
    _ROOT_PROBE_TIMEOUT = 4.0
    # How often to re-test while the caption is up. Long enough not to hammer a
    # share that is still booting, short enough to come back promptly.
    _OFFLINE_RECHECK_SECS = 20.0

    def _prebuild_offline_card(self) -> None:
        """Render the apology caption ahead of needing it. Cached by content,
        so this is a no-op on every start after the first — and re-renders by
        itself if the station is ever renamed."""
        try:
            from playout.offline_card import ensure_offline_card
            ensure_offline_card()
        except Exception:  # noqa: BLE001 — a caption is not worth a crash
            logger.exception("Could not pre-build the library-unavailable caption")

    def _reachable_source_roots(self) -> Tuple[List[str], List[str]]:
        """(reachable, unreachable) roots of the ENABLED media sources.

        Bounded per root: `os.path.exists` on a dead CIFS mount does not fail
        fast, it blocks, and this is called from the playout thread. Anything
        that doesn't answer inside the timeout counts as unreachable, which is
        the right answer for our purposes either way — a share too slow to
        stat is a share too slow to play from."""
        import concurrent.futures
        roots: List[str] = []
        try:
            # This channel's sources only. If the one share a channel programmes
            # from is down, that channel genuinely has nothing to air and should
            # say so — checking every source would report the library healthy and
            # then fail to resolve a single slot.
            for name, source in self._channel_sources().items():
                if not source.get("enabled", True):
                    continue
                root = source.get("path")
                if root and root not in roots:
                    roots.append(root)
        except Exception:  # noqa: BLE001
            logger.exception("Could not read the media sources to test them")
            return [], []
        up: List[str] = []
        down: List[str] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(roots)))) as pool:
            futures = {pool.submit(os.path.exists, r): r for r in roots}
            for fut, root in futures.items():
                try:
                    (up if fut.result(timeout=self._ROOT_PROBE_TIMEOUT) else down).append(root)
                except Exception:  # noqa: BLE001 — timeout or OSError, both mean "gone"
                    down.append(root)
        return up, down

    def _library_is_gone(self) -> Tuple[bool, List[str]]:
        """Whether there is NOTHING playable reachable at all, and which roots
        are missing.

        Deliberately "every enabled root is down", not "any". A station with
        its adverts share missing can still run programmes — badly, but a
        viewer would rather have the film than an apology caption. It is the
        total outage, the one a power cut produces, that has nothing to put on
        screen and used to sit there re-tuning."""
        up, down = self._reachable_source_roots()
        return (bool(down) and not up), down

    def _air_library_unavailable(self) -> None:
        """Put the apology caption up, looped, until the library comes back.

        Bounded by the same escapes as every other wait in playout — stop, and
        a Control Desk hold taking over — so the operator can always cut to
        something by hand."""
        from playout.offline_card import ensure_offline_card
        _, down = self._reachable_source_roots()
        # ONE caption, always the same wording, so the pre-built file is always
        # the file we want. Naming the missing share on screen was the first
        # version and it was a trap: different text is a different card, so it
        # rendered from scratch — 23 seconds, measured — at the exact moment
        # the station had nothing to show. Which share is missing goes in the
        # log below, where it is just as useful and costs nothing.
        card = ensure_offline_card()
        logger.warning("Library unavailable — %d source root(s) unreachable (%s). Airing the "
                       "service-interrupted caption until they return.",
                       len(down), ", ".join(down[:4]) + ("…" if len(down) > 4 else ""))
        if card:
            try:
                self.mpv.loadfile(card)
                self.mpv.command("set_property", "loop-file", "inf")
            except Exception:  # noqa: BLE001
                logger.exception("Could not put the offline caption on screen")
        else:
            logger.error("No offline caption available — the screen will stay as it is")
        waited = 0.0
        while not self._stop.is_set() and self._hold_files is None:
            if self._stop.wait(self._OFFLINE_RECHECK_SECS):
                break
            waited += self._OFFLINE_RECHECK_SECS
            gone, _ = self._library_is_gone()
            if not gone:
                logger.info("Library is back after %.0fs — returning to the schedule", waited)
                break
            if waited % 300 < self._OFFLINE_RECHECK_SECS:
                logger.warning("Library still unavailable after %.0f min", waited / 60.0)
        # Drop the loop so the caption can't leak into whatever plays next.
        try:
            self.mpv.command("set_property", "loop-file", "no")
        except Exception:  # noqa: BLE001
            pass

    def _resolve_slot_files(self, slot: dict) -> List[str]:
        """The source files to play for one slot — pinned programme/film, or a
        handful of real adverts for a break (wall-clock cuts us to the next
        programme). Synthetic slots (idents/closedown) are skipped for now.

        Break slots may have a single pinned `media` (e.g. a sponsor ad) that
        is much shorter than the slot's scheduled duration — if we only played
        that one file the break would end early and drag the next programme's
        start time forward with it, so pinned or not we keep topping the break
        up with adverts (rotated fairly, one brand per break where possible);
        the wall-clock cutoff in _play_slot still cuts cleanly to the next
        programme at its scheduled time.

        A slot with a pre-resolved `adverts` list (schedule_generator picked
        these once at day-build time — see _resolve_day_adverts) is played
        back EXACTLY as planned, no live drawing at all: this is what lets a
        previously-unlisted inter-programme gap be fully decided ahead of
        time instead of improvised live."""
        self._ensure_deps()
        media = slot.get("media") or slot.get("path")
        is_break = slot.get("type") in ("adverts", "advert")
        if media and self._safe_exists(media) and not is_break:
            return [media]
        if is_break:
            resolved = [p for p in (slot.get("adverts") or []) if p and self._safe_exists(p)]
            if resolved:
                return resolved
            max_spot_secs = _load_advert_rules().get("max_advert_seconds") or 0
            out: List[str] = []
            last = None
            used_brands = set()
            if media and self._safe_exists(media):
                out.append(media)
                last = media
                used_brands.add(self._advert_brand(media))
            # first pass: fill the break avoiding any repeated brand
            deferred: List[str] = []
            for _ in range(30):
                item = self._draw_advert()
                if not item:
                    break
                p = item.get("path")
                if not (p and p != last and self._safe_exists(p)):
                    continue
                if max_spot_secs and (duration_cache.get_duration(p) or 0) > self._spot_limit(p, max_spot_secs):
                    continue
                brand = self._advert_brand(p)
                if brand in used_brands:
                    deferred.append(p)   # keep as filler only if we end up short
                    continue
                out.append(p)
                last = p
                used_brands.add(brand)
            # _play_slot cuts this list off at the wall clock regardless of
            # length, so there's normally no need to touch `deferred` at all
            # — it's only a safety net for a very small/skewed library where
            # the first pass couldn't scrape together a handful of distinct
            # brands. Add at most a few, not the whole leftover pile.
            MIN_ADVERTS = 4
            while len(out) < MIN_ADVERTS and deferred:
                p = deferred.pop(0)
                if p == last:
                    continue
                out.append(p)
                last = p
            return out
        return []

    # How long DirectPlayout has to believe something should be on screen
    # while mpv actually reports idle/dead before that's treated as stuck
    # rather than a normal brief gap (a loadfile, a hold-generation switch —
    # see _watch_playback_health). Slow legit builds are covered separately by
    # _fill_rendering_since/_RENDER_GRACE_SECONDS; this is just the floor for
    # ordinary transitions, kept a touch above the worst-case loadfile+seek on a
    # busy Pi so a momentary idle isn't mistaken for a hang.
    _STUCK_GRACE_SECONDS = 30
    # How long a loaded, supposedly-playing clip may sit at the same position
    # before the player is treated as wedged. Comfortably longer than any
    # legitimate stutter or seek, short enough that a viewer sees a blip
    # rather than an outage — the 2026-08-04 freeze ran to three and a half
    # minutes before it was cleared by hand, and had no way to end itself.
    _STALL_GRACE_SECONDS = 25
    # How long the HDMI connector must READ not-connected before a subsequent
    # "connected" is believed to be a genuine standby->on reconnect worth
    # restarting mpv for. The Pi's vc4 HDMI momentarily reports "unknown"/
    # "disconnected" for a single poll during EDID re-probes and TV CEC/power
    # blips WHILE mpv keeps playing fine; the old code restarted on any
    # not-connected->connected edge, so those sub-poll flaps kicked off a
    # mid-programme restart (6x in 2 days — replayed junctions, held ident for
    # minutes). A real TV standby lasts far longer than this window; a transient
    # flap clears within one 5s poll and never reaches it.
    _HDMI_LOST_CONFIRM_SECS = 20.0
    # A SHORT drop that comes back is not harmless after all: switching on the
    # soundbar (on the TV's ARC) makes the TV pulse hot-plug for ~4s
    # (2026-12-08: 20:50:51, two polls disconnected), and afterwards the set
    # plays a second of what it had buffered and then nothing — it wants the
    # source to redo the HDMI audio handshake, which only a full mpv restart
    # does (see _AUDIO_STALL_SECS). So once a blip has settled — connected for
    # this long with no further drop, since a soundbar can pulse more than
    # once — restart the player. _health_restart's rate limit still applies.
    # Off with "resync_audio_on_hdmi_blip": false in hdmi_config.json.
    _HDMI_BLIP_SETTLE_SECS = 4.0
    # Shorter than this is a re-probe flicker, not a device joining the chain.
    _HDMI_BLIP_MIN_SECS = 0.5
    # How long mpv may report NO video output (vo-configured false) while a TV
    # is connected before that is treated as a lost display. mpv runs with
    # --force-window, so a healthy player has a configured VO at every moment,
    # idle or not; only a launch or restart passes through false, for about a
    # second. Live 2026-11-09: mpv had been up 12 days, vo-configured false,
    # idle with a queued file it would not play, the TV showing the Pi's login
    # console — and the station logging adverts going to air on the clock.
    _VO_LOST_SECS = 20.0
    # "Mostly idle" over a window, for the case the 30s continuous-idle check
    # cannot see: a player refusing every file while the run loop keeps feeding
    # it. Each loadfile makes mpv look busy for a moment, and one busy poll
    # used to reset the stuck timer, so a dead player fed a clip every few
    # seconds never reached 30s. A healthy player is idle in almost no polls;
    # this wants at least 16 polls (80s+) of which three quarters were idle.
    _IDLE_WINDOW_SECS = 90.0
    _IDLE_WINDOW_MIN_SAMPLES = 16
    _IDLE_WINDOW_FRACTION = 0.75
    # How long the AUDIO clock may stand still while the picture is still
    # advancing before the audio output is treated as failed to start.
    #
    # This is the real cause of "playback crawling to a stop", diagnosed live 2026-08-10 01:35 and previously mis-attributed to a
    # wedged NAS handle. mpv syncs video to the AUDIO clock, so when ALSA never
    # starts on a newly loaded file the picture does not stop — it CRAWLS,
    # measured at a steady 0.09x real time with audio-pts frozen at 0.02s and
    # avsync sliding past -20s. Nothing else notices: the cache was 100% full,
    # decode was trivial (a 480x326 H.264 file), speed was 1.0, no dropped
    # frames, and time-pos WAS moving, so the wedged-player check below never
    # fires. Killing the station recovered it only because that restarts mpv.
    #
    # 12s is comfortably longer than any legitimate gap before audio starts on
    # a loadfile+seek, and short enough that a viewer sees a blip.
    #
    # The recovery is a full restart_player, NOT an in-place reinit of the audio
    # output, and that is a corrected decision rather than the obvious one.
    # Deselecting and reselecting the audio track IS enough to restart the clock
    # — measured live, 0.09x and avsync -24.9 back to 1.00x and -0.009 without
    # the picture leaving the screen — but the television stayed SILENT. ALSA
    # read RUNNING, hw_ptr advancing, 48kHz stereo IEC958 into a connected
    # Panasonic, mpv unmuted at volume 100, and no sound came out: the set never
    # re-locked to a stream that stopped and restarted underneath it. Operator
    # reported it as "i seem to have lost audio" a few minutes later.
    #
    # So the cheap fix trades a visible fault for an inaudible one, which is the
    # worse of the two. Only a full mpv restart re-does the DRM modeset and the
    # HDMI handshake the TV needs, which is also why §3b's "kill the station"
    # worked. Restarting is expensive here — a re-tune and a cold junction — so
    # it is worth being sure, hence a grace period rather than a hair trigger.
    _AUDIO_STALL_SECS = 12.0
    # Cap on watchdog-triggered restarts within _HEALTH_BACKOFF_WINDOW — a
    # persistently broken cause (not a transient glitch) shouldn't
    # restart-storm forever; past this it logs and leaves the system alone
    # rather than compounding the earlier "rapid restarts destabilized the
    # vc4 driver" incident with an automated version of the same thing.
    _HEALTH_MAX_RESTARTS = 3
    _HEALTH_BACKOFF_WINDOW = 600.0

    def _health_restart(self, reason: str) -> bool:
        """restart_player(), but rate-limited. If an in-process restart can't
        bring playout back — the run thread is wedged mid-build (a slow TTS /
        render) so it won't die and start() won't double-start it — we DON'T
        leave the TV dead: we exit the process so systemd (Restart=always) brings
        up a clean one, which always recovers. Same for a restart-storm (the
        cause isn't transient): a fresh process beats sitting black for hours."""
        # Capture what every thread was doing BEFORE recovering, because the
        # recovery destroys it. Both of 2026-08-04's faults were diagnosed
        # from the log and a bit of luck; the CPU spinner never was, because
        # by the time anyone looked it had stopped. A watchdog restart is the
        # moment the process knows something is wrong AND is still in the
        # broken state — the only moment the stacks are worth anything.
        try:
            import stack_dump
            stack_dump.dump(f"playback watchdog: {reason}")
        except Exception:  # noqa: BLE001 — never let the diagnostic block recovery
            logger.exception("Could not capture stacks before the watchdog restart")
        now = time.time()
        self._health_restart_times = [t for t in self._health_restart_times
                                      if now - t < self._HEALTH_BACKOFF_WINDOW]
        if len(self._health_restart_times) >= self._HEALTH_MAX_RESTARTS:
            logger.error("Playback watchdog: %s, but already restarted %d times in the last "
                        "%.0fs — exiting for a clean systemd restart",
                        reason, len(self._health_restart_times), self._HEALTH_BACKOFF_WINDOW)
            self._exit_for_clean_restart()
            return False
        logger.warning("Playback watchdog: %s — restarting", reason)
        self._health_restart_times.append(now)
        try:
            self.restart_player()
        except Exception:  # noqa: BLE001
            logger.exception("Playback watchdog restart failed")
        # Confirm it actually came back. A fresh run() sets _running within a
        # second or two of relaunching mpv; if it's still down after 15s the
        # in-process restart no-op'd against a wedged thread — exit for a clean
        # systemd restart rather than sit black indefinitely (the fault that
        # blacked the TV for over half an hour, repeatedly).
        for _ in range(30):
            if self._running:
                return True
            time.sleep(0.5)
        logger.error("Playback watchdog: restart did not recover in 15s — "
                     "exiting for a clean systemd restart")
        self._exit_for_clean_restart()
        return True

    def _exit_for_clean_restart(self):
        """Hard-exit so the systemd unit (Restart=always) relaunches a clean
        process. os._exit (not sys.exit) because the run thread may be wedged in
        native code — we can't rely on a graceful shutdown here."""
        try:
            self.mpv.stop()   # best-effort: don't leave an orphaned mpv holding the display
        except Exception:  # noqa: BLE001
            pass
        os._exit(1)

    def _wait_watching_hdmi(self, secs: float, read_status) -> Tuple[bool, float]:
        """Wait `secs`, sampling the HDMI connector 4x a second. Returns
        (stop requested, longest drop that began AND ended in the wait). A drop
        still open at the end returns 0 — the caller's own check picks it up."""
        end = time.monotonic() + secs
        prev = read_status()
        lost_at: Optional[float] = None     # only drops whose start we SAW
        longest = 0.0
        while time.monotonic() < end:
            if self._stop.wait(0.25):
                return True, longest
            cur = read_status()
            if cur != prev:
                logger.info("HDMI connector: %s -> %s", prev, cur)
                if prev == "connected":
                    lost_at = time.monotonic()
                elif cur == "connected" and lost_at is not None:
                    longest = max(longest, time.monotonic() - lost_at)
                    lost_at = None
                prev = cur
        return False, longest

    def _watch_playback_health(self):
        """Two independent checks, one shared recovery path (restart_player,
        stop -> join -> start — never poke self.mpv directly from here; see
        the incident this replaced, below):

        1. HDMI reconnect: mpv doesn't recover on its own when the TV goes
           to standby and comes back (keeps failing "No primary DRM device
           could be picked" until relaunched) — polls sysfs for exactly
           that disconnected -> connected transition.

        2. General mismatch between what THIS OBJECT believes should be
           happening (self._running, i.e. not intentionally stopped) and
           what mpv is ACTUALLY doing (process alive? anything loaded?) —
           catches every OTHER way playback can silently die that isn't
           specifically the HDMI case, including future ones neither of us
           has thought of yet, not just that one symptom.

        These two used to be separate threads/mechanisms; merged into one
        so they can't race each other into a double-restart, and so a
        second failure mode didn't need a second copy of the same
        stop-the-world recovery dance.

        This whole mechanism exists because an earlier version of the HDMI
        check called self.mpv.stop()/start() directly from its own thread
        while run()'s main loop was concurrently mid-command() on that same
        connection — an unsynchronized swap out from under it. Symptom seen
        live: the DOG overlay stayed on screen (last thing successfully
        drawn before the swap) but nothing ever played again, because the
        main loop was left polling an orphaned connection with nothing
        watching to notice. restart_player() avoids the race (properly
        joins the old run() thread before starting a fresh one) AND is
        exactly the general recovery check 2 needed anyway."""
        hdmi_lost_since: Optional[float] = None
        # Set when a short HDMI blip ends: restart once it has stayed connected
        # until then. See _HDMI_BLIP_SETTLE_SECS.
        blip_resync_at: Optional[float] = None
        blip_lost_for: float = 0.0
        stuck_since: Optional[float] = None
        # Last playback position seen, and when it last actually changed — the
        # wedged-player check below is "this has not moved in a long time".
        last_pos: Optional[float] = None
        pos_moved_at: float = time.time()
        # The same, for the AUDIO clock — see _AUDIO_STALL_SECS. Tracked apart
        # from the video position because the fault this catches leaves the
        # picture advancing (slowly) while audio-pts never moves at all.
        last_apts: Optional[float] = None
        apts_moved_at: float = time.time()
        # When mpv was first seen with no video output while a TV is connected.
        vo_lost_since: Optional[float] = None
        # (time, idle) samples for the mostly-idle check.
        idle_samples: List[Tuple[float, bool]] = []
        while not self._stop.is_set():
            try:
                cfg = json.loads(_HDMI_CFG.read_text())
            except Exception:  # noqa: BLE001
                cfg = {}
            connector = (cfg.get("connector") or "").strip()
            # "auto" (the default) used to skip this check altogether, so on a
            # default install a TV standby left mpv without a display for good.
            auto = not connector or connector == "auto"
            status = _any_hdmi_status() if auto else _connector_status(connector)
            now = time.time()
            if status == "connected":
                # Only a genuine reconnect if the display was CONFIRMED lost
                # for a sustained window (debounce) — not a single-poll sysfs
                # flap while mpv was playing fine. See _HDMI_LOST_CONFIRM_SECS.
                if (hdmi_lost_since is not None
                        and now - hdmi_lost_since >= self._HDMI_LOST_CONFIRM_SECS):
                    if self._health_restart(f"HDMI {connector or 'auto'} reconnected "
                                             f"(display lost {now - hdmi_lost_since:.0f}s)"):
                        return  # restart_player() starts a fresh run() + watchdog
                elif hdmi_lost_since is not None and cfg.get("resync_audio_on_hdmi_blip", True):
                    blip_lost_for = now - hdmi_lost_since
                    blip_resync_at = now + self._HDMI_BLIP_SETTLE_SECS
                hdmi_lost_since = None
                if blip_resync_at is not None and now >= blip_resync_at:
                    blip_resync_at = None
                    if self._running and self._health_restart(
                            f"HDMI {connector or 'auto'} blipped (~{blip_lost_for:.0f}s, "
                            f"e.g. soundbar switched on) — restarting to redo the "
                            f"HDMI audio handshake"):
                        return
            elif status in ("disconnected", "unknown"):
                if hdmi_lost_since is None:
                    hdmi_lost_since = now
                blip_resync_at = None  # still flapping: wait for it to settle
            # status is None (connector vanished) → leave the timer as-is.

            # Third check, independent of mpv's state: is the run() thread
            # itself still alive? run() retries any exception inside its own
            # loop (see its docstring — the 2026-07-29 stalled-NAS incident
            # this replaced) so this should be unreachable in normal
            # operation; it's a backstop for whatever that retry can't catch
            # (e.g. an exception escaping before the try, or a non-Exception
            # BaseException). Needed because a dead thread can leave mpv
            # holding a frozen last frame via --keep-open — that reads as
            # "playing" (proc alive, not idle) to the checks below, not stuck,
            # so nothing else here would ever notice.
            if self._running and self._thread is not None and not self._thread.is_alive():
                if self._health_restart("playout run thread died"):
                    return

            if self._running:
                proc_alive = self.mpv.proc is not None and self.mpv.proc.poll() is None
                # NB since --keep-open=yes (see _mpv_args) mpv no longer goes
                # idle merely because a clip ended — it holds the last frame. So
                # "idle" here now means what it says: nothing loaded at all (mpv
                # died, or a loadfile failed, e.g. a file missing off the NAS).
                # A run-loop that stops advancing while a clip IS loaded now
                # shows a frozen frame rather than black and won't trip this;
                # eof-reached deliberately is NOT used as a stuck signal, because
                # several holds (a frozen ident under an announcement, standby,
                # _play_step_clip) sit at eof for minutes entirely legitimately.
                idle = self.mpv.get("idle-active") if proc_alive else None
                rendering_since = getattr(self, "_fill_rendering_since", None)
                rendering = (proc_alive and idle and rendering_since is not None
                             and time.time() - rendering_since < self._RENDER_GRACE_SECONDS)

                # LOST DISPLAY. mpv alive, a TV connected, and no video output.
                # Only with a TV connected: with none, there is nothing a
                # restart could open, and the reconnect check above restarts
                # mpv once one comes back. Only a definite False counts — None
                # is an IPC hiccup, not an answer.
                if proc_alive and status == "connected" and self.mpv.get("vo-configured") is False:
                    if vo_lost_since is None:
                        vo_lost_since = time.time()
                    elif time.time() - vo_lost_since >= self._VO_LOST_SECS:
                        if self._health_restart(
                                f"mpv has had no video output for "
                                f">{self._VO_LOST_SECS:.0f}s with a TV connected — "
                                f"the screen is showing the console, not the station"):
                            return
                        vo_lost_since = None
                else:
                    vo_lost_since = None

                # MOSTLY IDLE. See _IDLE_WINDOW_SECS. Not while the TV is
                # disconnected: a player with no display to open may well
                # refuse files, and restarting it every 90s until the TV comes
                # back is the restart storm that once upset the vc4 driver.
                now_t = time.time()
                if proc_alive and not rendering and status != "disconnected":
                    idle_samples.append((now_t, bool(idle)))
                idle_samples = [x for x in idle_samples if now_t - x[0] <= self._IDLE_WINDOW_SECS]
                if (len(idle_samples) >= self._IDLE_WINDOW_MIN_SAMPLES
                        and sum(1 for _, i in idle_samples if i)
                        >= self._IDLE_WINDOW_FRACTION * len(idle_samples)):
                    n_idle = sum(1 for _, i in idle_samples if i)
                    if self._health_restart(
                            f"mpv idle in {n_idle} of {len(idle_samples)} checks over "
                            f"{self._IDLE_WINDOW_SECS:.0f}s — it is refusing what it is given"):
                        return
                    idle_samples = []
                # A player that is WEDGED — a clip loaded, mpv insisting it is
                # playing, and the clock not moving — is the blind spot in the
                # checks either side of this. It isn't idle (something is
                # loaded) and the process is alive, so nothing above sees it;
                # the note about eof is why that was the right call for eof and
                # the wrong one for this. Live 2026-08-04 21:09, after the HDMI
                # link had been flapping for hours: an END OF PART card froze at
                # time-pos 0.02 with pause/core-idle/eof all False, and stayed
                # there. Nothing here would ever have recovered it — killing mpv
                # by hand did.
                #
                # The four properties together are what make this safe to act
                # on. A legitimately held frame (an ident under an announcement,
                # a standby card) sits at eof-reached TRUE; a paused clip has
                # pause TRUE; a clip starved by a slow NAS has core-idle TRUE.
                # Only a genuinely stuck player has all three false while
                # time-pos refuses to move.
                if proc_alive and not idle:
                    pos = self.mpv.get("time-pos")
                    playing = (self.mpv.get("pause") is False
                               and self.mpv.get("core-idle") is False
                               and self.mpv.get("eof-reached") is False)
                    if not playing or pos is None or pos != last_pos:
                        last_pos, pos_moved_at = pos, time.time()
                    elif time.time() - pos_moved_at >= self._STALL_GRACE_SECONDS:
                        if self._health_restart(
                                f"mpv says it is playing but the clock has not moved off "
                                f"{pos:.2f}s for >{self._STALL_GRACE_SECONDS:.0f}s — player wedged"):
                            return
                        last_pos, pos_moved_at = None, time.time()
                    # The AUDIO clock standing still while the picture is still
                    # advancing — see _AUDIO_STALL_SECS for the measurements and
                    # for why the recovery is a full restart.
                    #
                    # A separate check from the wedged-player test above, not a
                    # clause added to it: this fault leaves time-pos MOVING, so
                    # that test is satisfied and can never see it. The picture
                    # is simply moving at a ninth of the speed it should.
                    apts = self.mpv.get("audio-pts") if playing else None
                    has_audio = bool(self.mpv.get("aid"))
                    if not playing or not has_audio or apts is None or apts != last_apts:
                        last_apts, apts_moved_at = apts, time.time()
                    elif time.time() - apts_moved_at >= self._AUDIO_STALL_SECS:
                        avsync = self.mpv.get("avsync")
                        if self._health_restart(
                                f"audio clock stuck at {apts:.2f}s for "
                                f">{self._AUDIO_STALL_SECS:.0f}s while the picture is still "
                                f"advancing (avsync {avsync if isinstance(avsync, (int, float)) else 0.0:.1f}s)"
                                f" — the audio output never started, so playback is crawling"):
                            return
                        last_apts, apts_moved_at = None, time.time()
                else:
                    last_pos, pos_moved_at = None, time.time()
                    last_apts, apts_moved_at = None, time.time()
                if rendering:
                    # A slack card is mid-render — mpv idle is expected here, not
                    # a hang. Don't restart into the render (that blanked the TV).
                    stuck_since = None
                elif not proc_alive or idle:
                    if stuck_since is None:
                        stuck_since = time.time()
                    elif time.time() - stuck_since >= self._STUCK_GRACE_SECONDS:
                        why = "mpv process died" if not proc_alive else "mpv idle with nothing loaded"
                        if self._health_restart(f"expected something on screen but {why} "
                                                f"for >{self._STUCK_GRACE_SECONDS:.0f}s"):
                            return
                        stuck_since = None  # gave up for now — don't immediately re-trigger next lap
                else:
                    stuck_since = None

            # Watch the connector THROUGH the 5s wait, not just at each end of it:
            # a drop shorter than one lap used to come and go unseen, so the
            # soundbar resync above never ran. See _wait_watching_hdmi.
            stopped, drop = self._wait_watching_hdmi(
                5.0, lambda: _any_hdmi_status() if auto else _connector_status(connector))
            if stopped:
                return
            if drop >= self._HDMI_BLIP_MIN_SECS and cfg.get("resync_audio_on_hdmi_blip", True):
                blip_lost_for = drop
                blip_resync_at = time.time() + self._HDMI_BLIP_SETTLE_SECS

    def _overrunning_yesterday_slot(self) -> Optional[Tuple[dict, int, int]]:
        """YESTERDAY's last programme slot, if its SCHEDULED airtime still covers
        `now` — a late film/drama that began before midnight and, by the
        listings, hasn't finished. Returns (slot, wall-clock secs elapsed since
        the slot started, the slot's scheduled end on TODAY's clock), else None.

        The ONE answer to "is yesterday still on air?", shared by every path that
        decides what should be playing: a cold start, the midnight day-rollover,
        and a Control Desk return to schedule. They used to disagree — only the
        cold start looked at yesterday at all, so a hold/return (teletext, the
        local remote, On/Off Air) any time between midnight and a late film's
        scheduled end dropped the film and cut to today's slot 1 (2026-07-29,
        00:44: 'returned to schedule' -> 'Tuning in at 00:00 (slot 1/34):
        Closedown' while To Wong Foo's 22:30 slot was still listed until 00:47).

        Deliberately narrow: it only answers True for a slot that genuinely
        spans past yesterday's own midnight AND still covers now, so on a normal
        day (and on every daytime pass of the run loop) it is a cheap no-op."""
        from datetime import timedelta
        now = _now_secs()
        yday = (datetime.now() - timedelta(days=1)).strftime("%A").lower()
        prog = None
        # Yesterday's last programme BEFORE MIDNIGHT — the only kind that can
        # still be running now. Taking the last in broadcast order instead
        # picked something out of yesterday's after-midnight TAIL (Sunday's
        # 02:03 Saltwater), whose start+duration can never reach past its own
        # midnight, so this returned None and the overrun was never resumed.
        # Live consequence on 2026-08-10: Earth to Echo (23:26 +101min, due
        # until 01:07) was dropped and the 01:07 programme went to air at
        # 00:50, seventeen minutes early.
        head, _tail = _split_broadcast_day(
            [s for s in (self._scheduler.get_day_schedule(
                yday, on=(datetime.now() - timedelta(days=1)).date()) or [])
             if not s.get("disabled")])
        for s in sorted(head, key=_slot_secs):
            if s.get("type") in self._PROG_TYPES:
                prog = s       # yesterday's LAST pre-midnight programme
        if not prog:
            return None
        start = _slot_secs(prog)                  # secs since yesterday 00:00
        dur = int(prog.get("duration", 0)) * 60
        now_from_yday = now + 24 * 3600           # now, on yesterday's timeline
        # Still airing? (and actually a cross-midnight overrun, not a normal
        # daytime slot — start+dur must reach past midnight).
        if not (start <= now_from_yday < start + dur) or start + dur <= 24 * 3600:
            return None
        return prog, int(now_from_yday - start), (start + dur) - 24 * 3600

    def _resume_overnight_overrun(self) -> bool:
        """If YESTERDAY's last programme is still within its scheduled airtime
        (see _overrunning_yesterday_slot), resume it at the right point and play
        it out. Returns True if it played something (the run loop then comes
        round again and falls through into today's schedule), False if there's
        nothing to resume.

        Called on EVERY pass of run()'s outer loop, not just the first — a cold
        start, the day rolling over at midnight and a Control Desk return to
        schedule all land here, and all three must give the same answer. Also
        maintains _overrun_cover_until for _fill_slack_to.

        The resume goes through the normal _play_programme_slot, so it gets the
        same wall-clock -> content-position mapping and the same remaining ad
        breaks as any other mid-slot tune-in (_play_programme_with_breaks). The
        old code seeked the file to the raw wall-clock offset, which on any slot
        whose breaks had already eaten wall time asked mpv to seek past EOF and
        silently gave up on the film — see [[slot-duration-vs-real-content-drift]]."""
        try:
            found = self._overrunning_yesterday_slot()
            if not found:
                self._overrun_cover_until = 0
                self._overrun_spent_key = None
                return False
            prog, offset, end_today = found
            # Whatever we can or can't play below, today's leading 00:00
            # "closedown" row up to end_today exists only to cover this overrun
            # (schedule_generator's `min_start_min` leading closedown) — record
            # that so _fill_slack_to doesn't sign the channel off inside it.
            self._overrun_cover_until = end_today
            key = (prog.get("time"), prog.get("title"), end_today)
            if self._overrun_spent_key == key:
                # Already played this one to its end earlier in the same window;
                # the minutes left in its slot are break/junction budget, not
                # film. Returning False lets the caller fill them normally
                # instead of us looping on a file with nothing left in it.
                return False
            files = self._resolve_slot_files(prog)
            if not files:
                return False
            title = prog.get("title") or Path(files[-1]).stem
            logger.info("Resuming yesterday's overrunning programme '%s' at +%ds "
                        "(began %s, still due until %02d:%02d)",
                        title, offset, prog.get("time"), end_today // 3600, (end_today % 3600) // 60)
            self._now = {"title": title, "type": prog.get("type")}
            self._current_programme = {"title": title, "type": prog.get("type")}
            began = time.time()
            # No junction/ident in front of it — this is a resume, not a fresh
            # start, same as any mid-file tune-in.
            self._play_programme_slot([files[-1]], offset, end_today,
                                      title=prog.get("title"),
                                      source_path=prog.get("media") or prog.get("path"),
                                      no_breaks=bool(prog.get("no_breaks")),
                                      break_plan=prog.get("break_plan"),
                                      banded_adverts=prog.get("banded_adverts"))
            if (time.time() - began < 5.0 and self._hold_files is None
                    and not self._stop.is_set() and _now_secs() < end_today):
                # It came straight back: the media is played out even though the
                # slot is still listed as running. Latch it so the next pass of
                # the outer loop doesn't try again (and again) for the rest of
                # the window — it falls through to today's schedule instead,
                # where the leftover minutes become an ordinary gap fill.
                self._overrun_spent_key = key
                # We have been playing YESTERDAY's programme, not today's
                # schedule — but each pass of the resume set last_tuned_day to
                # TODAY, which makes the fall-through below read as "already
                # tuned into today, resume the current slot mid-file". It then
                # joined whatever slot the wall clock happened to be sitting in,
                # 37 minutes deep (live 2026-08-01 00:56: Sarah Millican's slot
                # ended and the viewer got the last three minutes of Paranormal
                # Witness). Today has NOT been tuned into yet, so say so, and let
                # the fresh-day branch skip the slots the overrun ate.
                self._overrun_needs_clean_tune = True
                logger.info("Yesterday's '%s' has played out with %ds of its slot left — "
                            "filling to %02d:%02d rather than replaying it",
                            title, max(0, end_today - _now_secs()),
                            end_today // 3600, (end_today % 3600) // 60)
                return False
            return True
        except Exception:  # noqa: BLE001 — never let this optional resume sink startup
            logger.exception("Overnight-overrun resume failed; proceeding with today's schedule")
            return False

    def run(self):
        """Thread entry point. mpv and the playback watchdog start once, here;
        the scheduling loop itself is RETRIED, because it must never be allowed
        to die.

        On 2026-07-29 at 03:04 the NAS went away mid-slot and
        `Path(media).exists()` raised OSError(112, 'Host is down') straight out
        of _resolve_slot_files. Nothing caught it, this thread unwound, and the
        channel was off air for SIX HOURS — until an unrelated HDMI reconnect
        made the playback watchdog restart everything at 09:52:24. That restart
        landed 32 seconds before a programme junction with nothing primed, which
        is the whole reason that junction then held a looping ident through four
        minutes of cold TTS. A transient NAS/IO failure must cost one slot, not
        the day."""
        self.mpv.start()
        logger.info("Direct playout started (direct file playback, no transcoding)")
        threading.Thread(target=self._recall_adverts, daemon=True, name="recall-adverts").start()
        self._running = True
        # Build the slack-fill programme pool NOW, in the background, rather
        # than on the first gap that asks for it. That walk takes about a
        # minute, and the first gap after a restart used to find the pool empty,
        # fall back to random draws from a library of mostly 25-50 minute
        # programmes, find nothing short enough and start the next programme
        # early instead. Live 2026-12-10 16:22, Channel B: a 7.5-minute gap
        # before Going For Gold with the hour's adverts already spent went
        # unfilled, and the pool (1,017 programmes) landed 21 seconds later.
        # _slack_candidates only starts the build thread; it never blocks.
        try:
            self._slack_candidates()
        except Exception:  # noqa: BLE001 — a warm-up is never worth going on air late
            logger.debug("Could not start the slack-fill pool build at startup", exc_info=True)
        # Mute is sticky across restarts too (mpv is launched with --mute=yes
        # from the stored state — see _read_volume_state), so a station that
        # went down muted comes back up silent. Arm the indicator for that
        # case: a restart is EXACTLY when you have forgotten you muted it, and
        # a silent set with nothing on screen saying why is the self-inflicted
        # fault this indicator exists to stop you hunting.
        try:
            if bool(self.mpv.get("mute")):
                self._mute_osd_up = True
                logger.info("Started muted — showing the MUTE indicator so the silence is explained")
        except Exception:  # noqa: BLE001 — never hold up going on air for this
            logger.debug("Could not read mute state at startup", exc_info=True)
        # Off Air is sticky across restarts, so restore the blackout BEFORE the
        # schedule loop below gets its first iteration — otherwise a station the
        # operator had switched off comes back up playing to a dark room, and
        # the UI toggle (which reads is_offair) disagrees with the screen.
        # _run_schedule_loop plays a hold ahead of anything else, so setting it
        # here is enough; nothing scheduled reaches the TV.
        if self._offair:
            black = _ensure_blackout_clip(2.0)
            if black:
                logger.info("Restoring OFF AIR from the last session — holding on black")
                self.hold([black], label="Off air", freeze=True)
            else:
                # Couldn't build the black clip, so we cannot honour it. Say so
                # and go on air rather than leaving the flag lying about a
                # screen that is showing the schedule.
                logger.warning("Off air was set, but the blackout clip could not be built — "
                               "coming up ON AIR instead")
                self._set_offair(False)
        threading.Thread(target=self._watch_playback_health, daemon=True).start()
        # Held off the cold tune-in, which is the busiest the box gets; breaks
        # are ~17 min apart, so this is still well ahead of the first one.
        self.prewarm_silent_audio(delay=45.0)
        # Build the library-unavailable caption NOW, in the background, so it
        # is on disk before anything needs it. It takes ~23s to render on this
        # Pi, and the moment it is wanted — a power cut, the shares not back —
        # is the worst possible moment to spend that. Touches nothing on the
        # network, so it builds fine during exactly the outage it is for.
        self._make_holder()
        threading.Thread(target=self._prebuild_offline_card, daemon=True,
                         name="offline-card").start()
        # Warm the guide's caches — fonts, the schedule parse — off to one
        # side. The FIRST render pays for loading five typefaces and parsing
        # every channel's schedule, which is most of the three quarters of a
        # second between pressing Guide and it reaching the screen; and that
        # wait is what makes an operator press again and toggle it away.
        threading.Thread(target=self._prewarm_guide, daemon=True,
                         name="guide-prewarm").start()
        if not getattr(self, "_reminder_thread_up", False):
            self._reminder_thread_up = True
            threading.Thread(target=self._reminder_loop, daemon=True,
                             name="reminders").start()
        if not getattr(self, "_handover_thread_up", False):
            self._handover_thread_up = True
            threading.Thread(target=self._handover_loop, daemon=True, name="handover").start()
        # Fill the advert rotation now, not at the first break: drawing it
        # cold was a ~7s blank hold after the fade (2026-12-02).
        self._top_up_advert_bag_async()
        # And the Library's "switched off" sets, which take ~35s to build
        # cold over the network; see media_scanner.invalidate_disabled.
        try:
            self._scanner.warm_disabled_async()
        except Exception:  # noqa: BLE001
            pass
        while not self._stop.is_set():
            try:
                self._run_schedule_loop()
                return              # loop returned on its own — stop requested
            except Exception:       # noqa: BLE001 — a dead run thread is dead air
                logger.exception("Playout scheduling loop CRASHED — restarting it in 5s. Nothing is "
                                 "lost but this pass's position, which is recomputed from the wall "
                                 "clock; if this repeats, the underlying fault (commonly the NAS "
                                 "share going away mid-slot) is what needs fixing.")
                if self._stop.wait(5):
                    return

    def _run_schedule_loop(self):
        # Tracks the day we last tuned in on, so the outer loop can tell a
        # genuine date change apart from re-entering for any OTHER reason
        # (a Control Desk hold returning to schedule also lands back here,
        # same day — that must still resume mid-file like a normal restart,
        # not treat "returned from a hold" as if a day had rolled over).
        # A real day change happens because the previous day's last slot
        # has no scheduled cutoff (see _play_slot) and plays to its own
        # natural end — on a back-to-back 24h schedule that can run well
        # past midnight, and tuning into the new day via "resume mid-slot"
        # would silently skip into whatever slot the overrun left us in the
        # middle of, with no ident, no clean start. Only in THAT case do we
        # tune in at the next slot that hasn't started yet instead.
        last_tuned_day: Optional[str] = None
        while not self._stop.is_set():
            if self._hold_files is not None:
                self._hold_reached = self._hold_gen     # see _wait_old_channel_out
                self._play_hold()
                continue
            if self._hand_over_now():           # another station's turn on this number
                last_tuned_day = None
                continue
            if self._pending_junction is not None:
                # A break/programme_junction sequence that a Control Desk hold
                # cut short (teletext, a remote button, anything) — finish
                # airing whatever it hadn't got to yet (the ad break, the
                # coming-up slides, the ident+VO) now that the hold's cleared,
                # rather than silently treating the truncated run as done. If
                # the hold sat up so long the junction's own boundary has since
                # passed, drop it rather than force it in late over whatever's
                # now on air.
                pj = self._pending_junction
                self._pending_junction = None
                if _now_secs() < pj["boundary"]:
                    # A "break" moment's break_end_card/break_resume_card/
                    # pre-resolved adverts need self._break_ctx — normally set
                    # by _play_break for its own call, but a resume goes
                    # through _run_junction_steps directly, so restore the
                    # snapshot _play_break stashed alongside this pending
                    # junction (see there) for just this call.
                    break_ctx = pj.get("break_ctx")
                    if break_ctx is not None:
                        self._break_ctx = break_ctx
                    try:
                        self._run_junction_steps(pj["moment"], pj["steps"], pj["boundary"],
                                                 pj.get("seq_name"), pj.get("break_budget_seconds"),
                                                 pj.get("pre_resolved_adverts"),
                                                 pj.get("resume_files"), pj.get("resume_step"))
                    finally:
                        # A second hold mid-resume stashes ANOTHER pending
                        # junction (this call doesn't go through _play_break,
                        # so it can't do this itself) — carry the same
                        # break_ctx forward so a third resume isn't the one
                        # that finally loses it.
                        if break_ctx is not None and self._pending_junction is not None:
                            self._pending_junction["break_ctx"] = break_ctx
                        self._break_ctx = None
                continue
            # How long this pass takes to get a picture up. Reported 2026-08-10
            # after stepping CH+ then CH-: "it took a long time to come back on
            # channel 1" — measured from the log at 26.7s between the interlude
            # clearing and the tune-in, against 1.6s for the channel that had
            # nothing scheduled. Nothing here logs its own cost, so there was no
            # way to tell a slow schedule read from a slow file probe from the
            # box simply being flat out. Now there is.
            _pass_began = time.time()
            _phase: Dict[str, float] = {}

            def _timed(label, fn, *a, **kw):
                t = time.time()
                try:
                    return fn(*a, **kw)
                finally:
                    _phase[label] = time.time() - t

            _timed("deps", self._ensure_deps)
            # Nothing playable reachable at all — the power-cut case, where the
            # Pi is up in seconds and the shares are not. Put an apology
            # caption up rather than re-tune a slot whose file isn't there,
            # which is what this loop used to do, every couple of seconds, with
            # nothing worth watching on screen (2026-08-04 23:44).
            gone, _ = _timed("library-probe", self._library_is_gone)
            if gone:
                self._air_library_unavailable()
                continue
            day = datetime.now().strftime("%A").lower()
            # The BROADCAST day's running order, not the calendar day's array —
            # before the day's open we are still in yesterday's broadcast day,
            # and its after-midnight tail is what should be on air.
            #
            # The proof that the tail belongs to the night of its OWN day, not
            # to that day's early hours, is in the schedule itself: on every one
            # of the seven days the last pre-midnight programme's END lands
            # within a minute of the first tail entry's START (Saturday, China
            # Syndrome 22:12+131 -> 00:23, tail starts 00:23; Sunday, Earth to
            # Echo 23:26+101 -> 01:07, tail starts 01:07). They are written as a
            # continuous run and have to be played as one. See _running_order.
            slots = _timed("running-order", self._running_order)
            tuned_date = datetime.now().date()
            tuned_channel = self._tuned_gen = self._channel_gen
            if not slots:
                # A channel with nothing scheduled — usually one just added,
                # since a new channel starts with an empty schedule on purpose.
                # Put the TEST CARD up rather than leaving the screen on
                # whatever the last channel happened to be showing, or on
                # nothing at all: tuning to a channel and getting black reads
                # as a fault, where a test card reads as a station that simply
                # is not broadcasting yet. Looped, so it cannot EOF to black
                # while we wait for a schedule to appear.
                card = self._testcard_file()
                # That call can be SLOW the first time a channel needs a card —
                # it renders and normalizes a clip, measured at 28s. The channel
                # can change while it runs, and this pass's `slots` belong to the
                # channel we started on. Seen live 2026-08-10: a switch away from
                # the empty channel mid-render put ITS test card up over channel
                # 1, which was mid-programme, and logged "Channel 1 has nothing
                # scheduled" about a channel with twenty slots. Re-loop instead.
                if self._channel_gen != tuned_channel:
                    continue
                if card and self.mpv.get("path") != card and self._hold_files is None:
                    logger.warning("Channel %s has nothing scheduled for %s — test card up "
                                   "until it has a schedule", self._channel_number, day)
                    self._now = {"title": "No schedule", "type": "testcard"}
                    self.mpv.loadfile(card)
                    self.mpv.command("set_property", "loop-file", "inf")
                elif not card:
                    logger.warning("No schedule for %s — retrying in 30s", day)
                # INTERRUPTIBLE. A plain _stop.wait(30) parked the playout thread
                # for half a minute where nothing but shutdown could reach it,
                # and both symptoms the operator reported on 2026-08-10 came out
                # of this one line:
                #
                #   * "the static appears when CH+ is pressed, but not when
                #     channel - is" — stepping AWAY from a channel with no
                #     schedule set the interlude hold and the landing thread
                #     cleared it 1.2s later, all while this thread slept. It
                #     never ran _play_hold, so the static never reached screen.
                #   * "it took a long time to come back on channel 1" — measured
                #     at 24s, which was simply the remainder of this sleep: the
                #     test card went up at 02:33:46.9 and the re-tune landed at
                #     02:34:16.9, exactly 30s later.
                #
                # Waking on a hold or a channel change costs one dict read every
                # quarter second and makes both instant. Same bug class as the
                # three uninterruptible waits found on 2026-08-04 — this is the
                # fourth, and it is worth assuming there is a fifth.
                gen = self._channel_gen
                waited = 0.0
                while waited < 30.0:
                    if self._stop.wait(0.25):
                        return
                    waited += 0.25
                    if self._hold_files is not None or self._channel_gen != gen:
                        break
                continue
            now = _now_secs()
            # Landing in the small hours, a programme that began before midnight
            # may still be within its scheduled airtime — a late film/drama that
            # hasn't finished. TODAY's schedule has no record of it (it lives in
            # YESTERDAY's), so without this we abandon it and cut to the overnight
            # closedown (reported: a restart after midnight dropped Chernobyl
            # mid-episode for closedown). Resume it at the right point, then fall
            # through into today's schedule.
            #
            # Checked on EVERY pass, not just the first. There are three ways to
            # arrive here — a cold start, the day rolling over at midnight, and a
            # Control Desk hold returning to schedule — and all three have to give
            # the same answer. Gating it to `last_tuned_day is None` meant only the
            # cold start ever looked at yesterday at all, so a hold+return after
            # midnight (teletext, the local remote, On/Off Air) silently dropped a
            # still-running late film for today's slot 1 (2026-07-29 00:44:18:
            # "Control Desk: returned to schedule" -> "Tuning in at 00:00 (slot
            # 1/34): Closedown", with To Wong Foo's 22:30 slot listed until 00:47).
            # The check inside is narrow enough to be a cheap no-op on every other
            # pass of every other day — see _overrunning_yesterday_slot. It also
            # keeps _overrun_cover_until current for _fill_slack_to below.
            if _timed("overrun-check", self._resume_overnight_overrun):
                last_tuned_day = day
                continue
            resume_mid_file = last_tuned_day is None or day == last_tuned_day
            if getattr(self, "_overrun_needs_clean_tune", False):
                # Yesterday's overrun has just finished. Never join a slot
                # mid-way off the back of it — start clean at the next unstarted
                # one and let the leftover minutes fill as an ordinary gap.
                self._overrun_needs_clean_tune = False
                resume_mid_file = False
            if resume_mid_file and slots and _slot_secs(slots[0]) > now:
                # Nothing has started yet today (a fresh tune-in before the
                # day's first scheduled slot). The loop below defaults to
                # idx=0 when no slot's start <= now, which would air slot 0
                # early rather than waiting for it — normally caught by each
                # day's own leading closedown slot (see schedule_generator.py),
                # kept here as a safety net for schedules that don't have one
                # (2026-07-25, user report: TV switched on at 02:20 for a
                # Saturday opening at 03:00, got the 03:00 film already
                # playing instead of closedown).
                resume_mid_file = False
            if resume_mid_file:
                # find the slot the wall-clock is currently in, and resume
                # it mid-file
                idx = 0
                for i, s in enumerate(slots):
                    if _slot_secs(s) <= now:
                        idx = i
            else:
                # A fresh day (the calendar day just rolled over at midnight).
                # The slot the wall-clock is currently INSIDE:
                cur_idx = 0
                for i, s in enumerate(slots):
                    if _slot_secs(s) <= now:
                        cur_idx = i
                cur = slots[cur_idx]
                cur_end = _slot_secs(slots[cur_idx + 1]) if cur_idx + 1 < len(slots) else 24 * 3600
                if cur.get("type") == "closedown" and _slot_secs(cur) <= now < cur_end:
                    # The overnight CLOSEDOWN (00:00 -> the day's open) is still
                    # running: tune into it and HOLD to its end. It must NOT be
                    # treated as "already passed" — doing so aired the day's first
                    # programme at midnight, six hours early, and abandoned any
                    # film still running (the "films/day stop dead at midnight"
                    # fault: a film finishes to EOF, then this closedown holds
                    # until the morning open, then the day proper begins).
                    idx = cur_idx
                else:
                    # Otherwise skip anything already in the past (eaten by
                    # yesterday's overrun) and start clean at the next unstarted slot.
                    idx = next((i for i, s in enumerate(slots) if _slot_secs(s) >= now), len(slots))
                    # ...but a slot is only "already passed" once it has ENDED.
                    # This skipped on START time alone, so a programme still ON
                    # AIR counted as past. Live 2026-08-20 15:02, Channel B: slot
                    # 18 (Harry Hill, 13:46, 131 min) had 54 minutes left and was
                    # skipped for slot 19 at 15:56, which then "is not due until"
                    # opened a 3206s hole and filled it with adverts. The
                    # operator's own guide press fixed it by doing exactly what
                    # this branch refused to do — join slot 18 at +4625s, which
                    # played perfectly.
                    #
                    # Only override when skipping would leave a HOLE. That is
                    # what separates this from the case the branch exists for: a
                    # genuine overnight overrun ends with the next slot due NOW
                    # (yesterday's film ran to 00:47, today's 00:47 slot is
                    # waiting), so it still starts clean, with an ident, and the
                    # 2026-08-01 fault — joining a slot 37 minutes deep and
                    # airing the last three minutes of Paranormal Witness —
                    # stays fixed. `_overrun_needs_clean_tune` above is
                    # untouched and still forces a clean start where it applies.
                    #
                    # The current slot's end is its OWN listed end, not the next
                    # slot's start: for the day's LAST slot the latter is 86400,
                    # which would make a spent slot look "still running" all
                    # evening and re-join it on every pass.
                    cur_secs = _slot_secs(cur)
                    cur_mins = int(cur.get("duration") or 0) * 60
                    cur_ends = min(cur_end, cur_secs + cur_mins) if cur_mins else cur_end
                    if (cur_secs <= now < cur_ends
                            and (idx >= len(slots) or _slot_secs(slots[idx]) > now)):
                        logger.info("Slot %d/%d ('%s') is still on air with %ds to run — joining it "
                                    "mid-way rather than skipping to %s and filling the gap",
                                    cur_idx + 1, len(slots),
                                    (cur.get("title") or cur.get("type") or "")[:40],
                                    cur_ends - now,
                                    slots[idx].get("time") if idx < len(slots) else "?")
                        idx = cur_idx
                    elif idx >= len(slots):
                        logger.warning("Previous day's overrun ate all of %s's schedule — "
                                       "waiting for the day to roll over again", day)
                        # Interruptible, for the same reason as the no-schedule
                        # wait above: a channel change or a Control Desk hold
                        # must not have to sit out the retry. This is the fifth
                        # of the class, found by looking for it rather than by
                        # it being reported.
                        gen = self._channel_gen
                        waited = 0.0
                        while waited < 30.0:
                            if self._stop.wait(0.25):
                                return
                            waited += 0.25
                            if self._hold_files is not None or self._channel_gen != gen:
                                break
                        continue
                    elif idx > 0:
                        logger.info("Previous day's programming overran into %s — skipping %d slot(s) "
                                    "already passed rather than joining one mid-way",
                                    datetime.now().strftime("%H:%M"), idx)
            last_tuned_day = day
            self._archive_today()
            # NEVER put a slot to air before its listed time. The day's leading
            # closedown row normally covers the small hours so this could not
            # arise, but a running order can legitimately begin with a slot that
            # has not come round yet — yesterday's after-midnight tail starts at
            # 01:07, and between midnight and then the previous evening's film
            # is still running or the gap is ordinary slack. Without this guard
            # run() tuned straight into the first slot on any restart in that
            # window: Golden Girls went to air at 00:50 for a 01:07 slot on
            # 2026-08-10. Fill the gap instead and come round again.
            start_at = _slot_secs(slots[idx])
            if start_at > _now_secs():
                logger.info("Slot %d/%d ('%s') is not due until %s — holding rather than "
                            "starting it %ds early",
                            idx + 1, len(slots),
                            (slots[idx].get("title") or slots[idx].get("type") or "")[:40],
                            slots[idx].get("time"), start_at - _now_secs())
                # Before the day's first slot that is -1, and "the next one" is
                # the first; it was taken for the second, whose adverts were
                # used and whose hour was counted (00:34 on 2026-12-28).
                self._fill_slack_to(start_at, slots, idx - 1)
                early = start_at - _now_secs()
                if (self._stop.is_set() or self._hold_files is not None
                        or self._channel_gen != tuned_channel
                        or not 0 < early <= self._EARLY_START_MAX_SECS):
                    # Time left and nothing that fits it: try again, but not
                    # hundreds of times a second.
                    if early > 0 and self._hold_files is None:
                        self._stop.wait(min(2.0, early))
                    continue
                # A few seconds that nothing fits. The filler gives them back,
                # and coming round again only met the same seconds: 427 times
                # in six on 26 December 2026, on an advert's last frame.
                logger.info("Starting %ds early: nothing is short enough to fill it", early)
            # A re-tune that takes seconds is a screen sitting on a frozen
            # interlude, so say so and say WHERE it went. The phases only add up
            # to the total when the thread was actually running; a large
            # unaccounted remainder means it was not — i.e. the box was too busy
            # to schedule it, which is the shape a cold continuity re-prime
            # after a channel change makes.
            _elapsed = time.time() - _pass_began
            if _elapsed >= 3.0:
                _named = sum(_phase.values())
                logger.warning("Slow re-tune: %.1fs to get a picture up (%s; unaccounted %.1fs "
                               "— that part is the box being too busy to run this thread)",
                               _elapsed,
                               ", ".join(f"{k} {v:.1f}s" for k, v in _phase.items()),
                               max(0.0, _elapsed - _named))
            logger.info("Tuning in at %s (slot %d/%d): %s",
                        slots[idx].get("time"), idx + 1, len(slots),
                        (slots[idx].get("title") or slots[idx].get("type") or "")[:50])
            # `initial` (below) governs the inner loop's very first slot: True
            # means "resume mid-file, no ident/junction" (a genuine restart);
            # False means "play this slot fresh from its own start, with its
            # normal ident/bumper junction" — which a clean day-rollover
            # start should always get, same as any other slot transition.
            intro_handled = self._came_in_on(slots[idx])
            initial = resume_mid_file and not intro_handled
            # True when the PRECEDING iteration already played THIS slot's own
            # introduction (junction or ident) at its own TAIL — see the
            # tail-attribution block at the end of the loop below. Reset per
            # fresh tune-in: a genuine restart/day-open always gets its head
            # junction the old way (nobody's tail could have covered it).
            # (Nor a programme that a change of station has just brought on.)
            while idx < len(slots) and not self._stop.is_set():
                if self._hold_files is not None:
                    break  # Control Desk override — drop to the outer loop's hold-check
                if self._hand_over_now():
                    last_tuned_day = None
                    break
                if self._channel_gen != tuned_channel:
                    # Tuned to another channel. Normally the interlude hold has
                    # already broken us out well before here; this is the belt
                    # and braces for a switch that could not put the static up
                    # (missing clip, mpv unhappy) — without it the change would
                    # wait for the current programme to end.
                    logger.info("Channel changed mid-slot — re-tuning")
                    break
                if datetime.now().date() != tuned_date:
                    # Midnight passed while this running order was playing, so
                    # every remaining `time` in it is on yesterday's clock and
                    # `nxt`'s midnight fallback below is now in the PAST. Go
                    # back to the outer loop and recompose. Checked between
                    # slots, never inside one, so a film crossing midnight is
                    # still played out whole.
                    logger.info("Midnight — recomposing the running order for %s",
                                datetime.now().strftime("%A"))
                    break
                slot = self._latest_news(slots[idx])
                slot_t0 = time.monotonic()   # see the pacing guard at the loop's foot
                nxt = _slot_secs(slots[idx + 1]) if idx + 1 < len(slots) else 24 * 3600
                is_prog = slot.get("type") in self._PROG_TYPES
                is_break = slot.get("type") in ("adverts", "advert")
                listed = slots              # what a gap after this one is filled for
                if is_prog:
                    self._handed_into = None    # once only
                else:
                    sooner = self._shut_until(nxt)
                    if sooner < nxt:        # another station's turn comes first
                        nxt, listed = sooner, slots[:idx + 1]
                files = self._resolve_slot_files(slot)
                # `initial` means "we arrived here by RE-TUNING", which is not
                # the same thing as "we are joining this programme part-way
                # through" — and it is the second one the junction cares about.
                # A slot whose listed time is essentially now is starting
                # FRESH, whatever route the loop took to reach it.
                #
                # Reported 2026-08-14 00:04: an overnight overrun finished at
                # 00:01:39, the leftover 141s filled with adverts, the loop came
                # round again and tuned into slot 1 AT ITS LISTED TIME of
                # 00:04 — and because that pass had initial=True, both the
                # junction sequence and the plain ident lead-in were suppressed.
                # The film cut straight in off the back of an advert with no
                # ident between them. (_overrun_needs_clean_tune exists for
                # exactly this shape but had already been consumed by the pass
                # that did the filling.)
                mid_file = (max(0, _now_secs() - _slot_secs(slot))
                            if initial else 0) > self._FRESH_START_GRACE_SECS
                self._joined_late = mid_file
                # A programme_junction SEQUENCE (Presentation › Junctions),
                # if assigned, replaces the default ident lead-in — it plays
                # once, below, right before the fresh programme. NOT for a
                # no_breaks slot (a short junction-gap filler — see
                # _resolve_slot_files/schedule_generator._programme_slot_minutes):
                # its slot was budgeted assuming just the plain ident lead-in
                # (a few seconds), never the full sequence (fade+bumper+its own
                # ad break+promo+card, ~3-4 min) — playing the full sequence
                # before EVERY filler in a back-to-back run would blow well past
                # what the gap was sized to hold and drift the rest of the day.
                # Also skipped when `intro_handled` — the PRECEDING slot's tail
                # already played it (see below); playing it again here would be
                # a second, redundant junction/ident.
                # Rolling news goes straight from one half hour to the next: each
                # opens with its own titles.
                if slot.get("news"):
                    intro_handled = True
                use_prog_junction = (bool(files) and is_prog and not mid_file and not intro_handled
                                     and not slot.get("no_breaks")
                                     and self._junction_seq_assigned("programme_junction"))
                # junction before a fresh programme (not the mid-show tune-in):
                # a station ident, with the continuity VO (primed while the last
                # show played) spoken over it.
                if files and is_prog and not mid_file and not intro_handled and not use_prog_junction:
                    if self._vo.get("title") == slot.get("title") and self._vo.get("path"):
                        # Pre-rendered ident+VO clip (see _prime_vo_async) —
                        # already has the continuity line baked in, no live
                        # audio mixing needed at play time.
                        self._log_prime_use("coming_up_next", True, slot.get("title"))
                        files = [self._vo["path"]] + files
                    else:
                        self._log_prime_use("coming_up_next", False, slot.get("title"))
                        ident = self._ident_file()
                        if ident:
                            files = [ident] + files
                # junction into a break (not the mid-break tune-in): a short
                # "break bumper" cueing the ad break, before the adverts —
                # and, ahead of that (real UK-TV practice: a trailer before
                # the break, not after), an evening "coming up later" round-up
                # card when the time/upcoming-schedule call for one.
                elif files and is_break and not initial:
                    bumper = self._bumper_file()
                    if bumper:
                        files = [bumper] + files
                    # The evening "coming up later" round-up: a multi-slide,
                    # voiced, Producer-templated line-up, primed in the
                    # background during the previous programme (see
                    # _prime_evening_promo_async) so it never blocks the run
                    # loop. Shown once, ahead of the bumper+adverts.
                    files = self._evening_promo_files(slots, idx) + files
                # prime the VO for the NEXT programme + the next break's evening
                # promo — both generate in the background during THIS slot, ready
                # for their junction (kept OFF the run thread: a synchronous
                # build once froze playout black — see the 2026-07-12 incident).
                # (Between two half hours of news there is none of that to make.)
                rolling = bool(slot.get("news") and idx + 1 < len(slots) and slots[idx + 1].get("news"))
                next_title = None if rolling else self._next_programme_title(slots, idx)
                self._pending_next_title = next_title   # for the coming-up aston
                self._note_next_programme(slots, idx)   # "before programmes tagged…"
                if not rolling:
                    self._once_tuned(lambda slots=slots, idx=idx, title=next_title:
                                     self._prime_next(slots, idx, title), "prime-next")
                if files:
                    self._now = {"title": slot.get("title") or slot.get("type"),
                                 "type": slot.get("type")}
                    offset = max(0, _now_secs() - _slot_secs(slot)) if initial else 0
                    if use_prog_junction:
                        # NOTHING is on air as a programme during the junction:
                        # the last one has ended and the next has not begun —
                        # what is on screen is adverts, an ident, a coming-up
                        # card. `programme_context` used to be set to the
                        # INCOMING programme before this ran, so the "On Air
                        # Now" card announced a show for the whole multi-minute
                        # ad run before it started. Reported 2026-08-10 00:47:
                        # adverts on screen, the card naming a programme still
                        # twenty minutes away. Cleared here and set below, when
                        # the programme actually starts; with it None the UI
                        # falls back to current_program, which correctly reads
                        # "Into next programme".
                        self._current_programme = None
                        # THIS programme is the one being introduced. Left to
                        # the clock, a long junction named the one after it
                        # ("It's time for Beadle's About" before Hercules, 28
                        # December 2026).
                        from title_utils import clean_title
                        self._junction_next_title = clean_title(slot.get("title"))
                        self._junction_boundary_epoch = None
                        try:
                            self._play_junction_sequence("programme_junction", nxt, loop=False,
                                                         pre_resolved_adverts=slot.get("junction_adverts"))
                        finally:
                            self._junction_next_title = None
                    if is_prog:
                        self._current_programme = {"title": slot.get("title") or slot.get("type"),
                                                   "type": slot.get("type")}
                        # media_start/media_end mark ONE EPISODE inside a longer
                        # recording (see episode_markers). Absent on every
                        # ordinary slot, which is every slot until a file is
                        # marked up, so this changes nothing for them.
                        #
                        # With no episode window, media_start doubles as the
                        # LEADER TRIM — the same "start this file N seconds in"
                        # plumbing, which already rebases the break points and
                        # the mid-slot join correctly. 0.0 unless the facility
                        # switch is on and this file's boundary was confirmed by
                        # hand, so an ordinary slot is untouched. An episode
                        # window wins: its start was reviewed against the file's
                        # own timeline and already excludes anything at the head.
                        prog_media = slot.get("media") or slot.get("path")
                        self._play_programme_slot(files, offset, nxt,
                                                  title=slot.get("title"),
                                                  source_path=prog_media,
                                                  no_breaks=bool(slot.get("no_breaks")),
                                                  break_plan=slot.get("break_plan"),
                                                  banded_adverts=slot.get("banded_adverts"),
                                                  media_start=(slot.get("media_start")
                                                               or self._leader_trim(prog_media)),
                                                  media_end=slot.get("media_end"))
                    else:
                        self._play_slot(files, offset, nxt)
                self._clear_aston()   # drop the coming-up band before the junction

                # The schedule may have been SAVED since this running order was
                # composed — a week rebuild accepted, a slot moved, a day
                # regenerated. Pick it up here, between programmes and before
                # the junction names what's next, instead of airing the old
                # list until the next re-tune. Live 2026-12-14: a rebuild
                # accepted at 15:10 put Emu's World at 15:43; playout kept to
                # the list it had tuned in with (Yosemite Sam at 15:46, Tom
                # and Jerry next) while the guide showed the new one.
                if (datetime.now().date() == tuned_date and not self._stop.is_set()
                        and self._hold_files is None):
                    change = self._changed_running_order(slots, idx)
                    if change is not None:
                        how, new_slots, j = change
                        if how == "retune":
                            logger.info("Today's schedule changed since tune-in — re-tuning by the "
                                        "clock (the next unstarted programme is %s away)",
                                        f"{_slot_secs(new_slots[j]) - _now_secs()}s"
                                        if j < len(new_slots) else "not today")
                            break
                        logger.info("Today's schedule changed since tune-in — continuing with the "
                                    "new running order: next is '%s' at %s",
                                    (new_slots[j].get("title") or new_slots[j].get("type") or "")[:50],
                                    new_slots[j].get("time"))
                        slots = new_slots
                        idx = j - 1
                        nxt = _slot_secs(slots[j])

                if is_prog and self._hold_files is None and self._hand_over_after(slots, idx):
                    last_tuned_day = None
                    break

                # Tail-attribute the NEXT programme's own introduction to HERE,
                # at the end of THIS slot, instead of leaving it to play at the
                # head of the next iteration. Reported live: every programme
                # started ~3-3.5 min after its listed time, every single hour —
                # traced to the junction (fade+bumper+its own ad break+promo+
                # card) always playing at the FRONT of the fresh programme's own
                # slot, delaying its real content. But the schedule's own sizing
                # (schedule_generator._plan_programme_slot/_programme_slot_minutes)
                # already reserves exactly that many seconds beyond what the
                # content+its mid-show breaks actually consume — the file/break
                # machinery has no idea a junction exists, so it always finishes
                # `lead` seconds SHORT of `nxt` on its own. That slack was simply
                # being spent on generic filler here instead of the specific
                # junction, which then had to eat into the FOLLOWING slot's own
                # front. Playing it HERE instead means the next programme's
                # content genuinely starts bang on its listed time.
                #
                # Only when THIS slot is itself a programme (real content whose
                # timing is what reserves the slack) transitioning into another
                # one — a closedown/anchor-gap/etc. reserves no such slack, so
                # the slot after one of those still gets its head junction as
                # before (intro_handled starts False for exactly this reason).
                intro_handled = False
                self._closing_ident_aired = False
                if (is_prog and idx + 1 < len(slots) and not self._stop.is_set()
                        and self._hold_files is None):
                    nxt_slot = slots[idx + 1]
                    if nxt_slot.get("news"):
                        intro_handled = True
                    elif nxt_slot.get("type") in self._PROG_TYPES:
                        if self._junction_already_aired_for(nxt):
                            # This junction has ALREADY aired (typically: a
                            # Control Desk hold cut it short, the outer loop
                            # finished it from _pending_junction, and re-tuning
                            # dropped us back into the last seconds of the
                            # outgoing programme). Playing it again replays its
                            # pre-resolved adverts from the top and puts a
                            # second closing ident to air — see
                            # self._junction_aired_for. Hold the remaining time
                            # with the normal slack fill instead.
                            logger.info("Junction into '%s' (%s) has already been to air this pass "
                                        "— not playing it a second time; holding the remaining %ds "
                                        "with the normal slack fill instead.",
                                        (nxt_slot.get("title") or nxt_slot.get("type") or "")[:50],
                                        nxt_slot.get("time"), max(0, nxt - _now_secs()))
                            intro_handled = True
                        elif (not nxt_slot.get("no_breaks")
                                and self._junction_seq_assigned("programme_junction")):
                            # Closing ident LAST: any gap the sequence can't fill
                            # itself is filled before the ident, not after it.
                            self._mark_junction_aired_for(nxt)
                            if self._play_programme_junction(
                                    nxt, slots, idx,
                                    pre_resolved_adverts=nxt_slot.get("junction_adverts")):
                                intro_handled = True
                            elif self._pending_junction is None:
                                # Nothing aired and nothing stashed to resume —
                                # the junction never happened, so don't let the
                                # mark suppress a later attempt at it.
                                self._junction_aired_for = None
                                if initial and _now_secs() >= nxt:
                                    # Tuned in just before it, and its time has gone: the
                                    # programme, not a second try at the junction (33
                                    # seconds of holding card, 1 January 2027, 23:00).
                                    logger.info("Tuned in too late for the junction into '%s': on "
                                                "with the programme", (nxt_slot.get("title") or "")[:50])
                                    intro_handled = True
                        else:
                            # This branch gets no tail budget of its own — it
                            # simply plays whatever room the outgoing programme
                            # left, so a VO ident is cut whenever that room is
                            # shorter than the clip (live 2026-08-07 16:51:53:
                            # an 8.4s ident with 7.1s to the 16:52 boundary, the
                            # last words gone). Give the closing ident its
                            # overrun grace.
                            if self._vo.get("title") == nxt_slot.get("title") and self._vo.get("path"):
                                self._log_prime_use("coming_up_next", True, nxt_slot.get("title"))
                                self._play_slot([self._vo["path"]], 0, nxt,
                                                overrun_seconds=self._closing_overrun_secs())
                                intro_handled = True
                                self._closing_ident_aired = True
                            else:
                                self._log_prime_use("coming_up_next", False, nxt_slot.get("title"))
                                ident = self._ident_file()
                                if ident:
                                    self._play_slot([ident], 0, nxt,
                                                    overrun_seconds=self._closing_overrun_secs())
                                    intro_handled = True
                                    self._closing_ident_aired = True

                # Hold to the next slot's scheduled start — for a slot that ended
                # early (nothing is truncated: the schedule budgets a hair over
                # real airtime) OR one with NO playable content of its own (a
                # closedown gap, a missing file). Without this, an empty slot is
                # skipped instantly and the NEXT programme starts ahead of its
                # listing — e.g. the 00:00 closedown resolving to nothing let the
                # 06:00 programme air at 05:48 when the TV was switched on. The
                # slack becomes a test card (closedown) or a continuity trailer.
                # The day's LAST slot is included, and that is the whole point.
                # It used to be skipped, on the reasoning that there was "no
                # boundary to hold to" — but `nxt` is already midnight for it
                # (see where nxt is set), so there always was one. On a station
                # whose day ends with a closedown, that slot resolves to no
                # files, returned instantly, and run() re-tuned into it about
                # twice a second with nothing on screen: live 2026-08-05,
                # 23:26 until midnight, seventeen service restarts and half an
                # hour of black. It fixed itself only because the next day's
                # closedown is slot 1 of N and therefore had a slot after it.
                #
                # Both index uses inside _fill_slack_to are already bounds
                # checked, so the last slot is safe to pass.
                # (A no-op in the common case now: the tail-attributed intro
                # above already consumes the slack up to `nxt`.)
                #
                # ...and NEVER after the closing ident. The tail-attribution
                # above ends on the ident announcing the next programme; filling
                # here as well put a continuity holding card on air BETWEEN that
                # ident and the programme it had just announced, every junction
                # (live 2026-08-03: an 18s card at 16:29:42, 15:49:42, 14:09:42,
                # 10:19:42 — the same 18s each time, being the difference
                # between the tail's budgeted 30s and its real 12s). Whatever
                # slack is left at this point belongs BEFORE the ident, which is
                # where _play_programme_junction now spends it; anything still
                # over rolls straight into the programme instead of holding.
                if datetime.now().date() != tuned_date:
                    # Midnight passed while this slot played. For the day's LAST
                    # slot `nxt` is its own midnight, which is now behind us, so
                    # there is no slack here to fill — the outer loop is about to
                    # recompose. Filling anyway is precisely what logged "Large
                    # 85320s slack gap before ?" at 00:18 on 2026-08-09 and put a
                    # night of unscheduled programmes to air after the 22:12 film.
                    pass
                elif not self._closing_ident_aired:
                    self._fill_slack_to(nxt, listed, idx)
                    if slot.get("type") == "closedown" and self._junction_already_aired_for(nxt):
                        intro_handled = True        # the opening introduced it
                elif self._closing_ident_aired and _now_secs() < nxt - self._SLACK_FILL_MIN_SECS:
                    logger.info("Closing ident has aired — starting '%s' %ds early rather than "
                                "putting anything between the ident and the programme",
                                (slots[idx + 1].get("title") or "")[:50] if idx + 1 < len(slots) else "",
                                nxt - _now_secs())
                # Rolling straight on instead of holding is deliberate (see
                # _fill_slack_to), but a run of slots that resolve to NOTHING
                # must not spin this loop through a whole day in milliseconds —
                # any real clip takes longer than a second to play.
                if time.monotonic() - slot_t0 < 1.0 and self._stop.wait(2):
                    break
                initial = False
                idx += 1
            # day's slots exhausted (e.g. rolled past midnight) — recompute
        self._running = False
        self.mpv.stop()

    def _prime_next(self, slots: List[dict], idx: int, next_title: Optional[str]) -> None:
        """Start making what the junction after slot `idx` will need."""
        self._prime_vo_async(next_title)
        self._prime_evening_promo_async(slots, idx)
        # #2: pre-build the NEXT programme_junction's "coming up" slides
        # now, while this programme plays, so that junction's build is a
        # set of cache hits rather than cold TTS on the critical path.
        self._prime_junction_slides_async(slots, idx)
        # Same background-priming treatment for the other junction
        # step types that can appear in a sequence (now-next,
        # tomorrow, ident-vo, closedown) — each falls back to
        # building synchronously, exactly as before, if its prime
        # hasn't finished in time.
        self._prime_now_next_async(slots, idx)
        self._prime_tomorrow_async()
        self._prime_ident_vo_async(next_title)
        self._prime_junction_card_async(next_title)
        self._prime_clock_reel_async(slots, idx)
        self._prime_closedown_async(slots, idx)
        self._prime_closedown_clock_async(slots, idx)
        # Weather was the one continuity line with no primer, so a
        # forecast card was always cold TTS at the junction — which,
        # now that a late line is dropped rather than waited for, meant
        # a silent forecast (reported 2026-08-05).
        self._prime_weather_async()

    def _play_hold(self):
        """Loop the current Control Desk hold until it's replaced by another
        action or cleared by return_to_schedule. Keyed on _hold_gen (not just
        "_hold_files is still non-None") so switching from one hold straight
        to a DIFFERENT one — e.g. clock -> commercial break — cuts over
        immediately too, rather than only noticing once whatever clip the
        first hold happened to be mid-file on reaches its own eof.

        `_hold_freeze` (a lone ident): don't re-loop on eof — hold on the last
        frame (keep-open pauses mpv there) until the operator does something
        else, the real-TV "ident frozen under the announcement" look (#17)."""
        gen = self._hold_gen
        self._hold_changed.clear()
        freeze = self._hold_freeze
        # Consume the "play from here" scrub once: seek the first file to it, then
        # zero it so a subsequent loop of this hold restarts from the top.
        start_seconds = self._hold_start_seconds
        self._hold_start_seconds = 0.0
        # A TAPE plays its segments in and out at the points the recording
        # actually covers, and STOPS at the end instead of looping — a tape that
        # went round again for ever would be the one thing no video recorder
        # ever did. See _tape_segments_for and play_tape.
        segments = list(self._hold_segments) if self._hold_segments else None
        seg_index = int(getattr(self, "_hold_segment_index", 0) or 0)
        then = getattr(self, "_hold_then", "loop")
        files_now, catchup = list(self._hold_files or []), getattr(self, "_hold_catchup", None)
        self._now = {"title": self._hold_label or "Control Desk", "type": "hold"}
        if getattr(self, "_hold_keep", False):
            while self._hold_files is not None and self._hold_gen == gen and not self._stop.is_set():
                self._hold_changed.wait(0.3)
            self._clear_hold_playback_state()   # nothing of the old clip's for the next one
            return
        try:
            if segments is not None:
                self._play_tape_segments(segments, gen, index=seg_index,
                                         enter_at=getattr(self, "_hold_segment_enter", None))
                return
            # A HOLD TAKES OVER THE PLAYER, so start it from a known state
            # instead of inheriting whatever the last owner left set. mpv's
            # loop-file/pause/keep-open belong to the PLAYER and survive a
            # loadfile, and _ensure_junction_holder deliberately leaves
            # `loop-file inf` behind — its holding card is meant to loop until
            # the sequence is ready, and nothing clears it when a Control Desk
            # hold interrupts instead.
            #
            # Live 2026-08-21: the closedown junction put its test card up at
            # 08:22:33 ("holding on test card (looped)"), and the catch-up at
            # 08:23:07 inherited the loop. Its FIRST file — the replay ident —
            # looped for ever, never reached eof, so the wait loop below never
            # broke and never advanced to the second file, the programme. The
            # operator saw "the Channel A replay card, continually" on three
            # programmes in a row and gave up.
            #
            # The 08:57 attempt worked for exactly one reason: the closedown was
            # in its live-teletext step instead, and _sustain_teletext_live has
            # a `finally` that puts loop-file back. Same hold, same code path,
            # opposite outcome — which is what makes the leak, not the hold,
            # the fault. _play_tape_segments above already resets for the same
            # reason; this is the branch that was missed.
            self._clear_hold_playback_state()
            if then == "guide" and not freeze:
                if self._play_catchup(files_now, gen, start_seconds, catchup):
                    self._finish_hold(then)
                return
            while self._hold_files is not None and self._hold_gen == gen and not self._stop.is_set():
                files = list(self._hold_files)
                for path in files:
                    if self._hold_files is None or self._hold_gen != gen or self._stop.is_set():
                        return
                    self.mpv.loadfile(path)
                    self._log_step_air(path, {"type": "hold"}, time.time(), "control desk",
                                       finished=False)
                    if freeze:
                        # Hold the final frame at eof instead of unloading.
                        # Redundant since --keep-open=yes became the launch
                        # default (see _mpv_args), but kept explicit so the
                        # intent of this hold is readable where it happens.
                        self.mpv.command("set_property", "keep-open", "yes")
                    self._wait_playing()
                    if start_seconds > 1:
                        self.mpv.seek_abs(start_seconds)
                        start_seconds = 0.0   # first file only
                    self._set_dog()
                    while not self._stop.is_set() and self._hold_files is not None and self._hold_gen == gen:
                        eof = self.mpv.get("eof-reached")
                        if self.mpv.get("path") is None:
                            break
                        if eof:
                            if freeze:
                                # Frozen on the last frame — just idle here; a
                                # new hold/return bumps _hold_gen and drops us out.
                                self._hold_changed.wait(0.3)
                                continue
                            break
                        self._hold_changed.wait(0.3)
                    if freeze:
                        # Leaving this hold — back to the LAUNCH DEFAULT, which
                        # is keep-open=yes (it holds the audio device open across
                        # clips; see _mpv_args). Not "no": that would re-introduce
                        # the per-clip audio-device teardown. Nothing gets stuck,
                        # because --keep-open-pause=no means eof doesn't pause.
                        self.mpv.command("set_property", "keep-open", "yes")
                        self.mpv.command("set_property", "pause", "no")
                # One pass done. A Control Desk hold loops (a card with nothing
                # after it is worse than a repeat), but CATCH-UP is a programme
                # somebody chose to watch — and when it finishes, starting it
                # again is the one thing they did not ask for. So it hands back
                # to the guide, where the next thing gets chosen.
                if then != "loop" and self._hold_gen == gen and not self._stop.is_set():
                    self._finish_hold(then)
                    return
        finally:
            if freeze:
                self.mpv.command("set_property", "keep-open", "yes")
                self.mpv.command("set_property", "pause", "no")

    def _finish_hold(self, then: str) -> None:
        """What happens when a one-shot hold has played out.

        Called from the playout thread when a tape or a catch-up programme runs
        out, and from the request thread when STOP is pressed. Both are safe:
        every branch here ends in an ordinary hold() or return_to_schedule(),
        which is how every remote key already reaches the picture from a thread
        that is not the playout one.

        The rule, across both: when the thing you chose to watch finishes, you
        go back to WHERE YOU CHOSE IT — the guide for catch-up, the shelf for a
        tape. Starting it again is the one thing nobody asked for."""
        if then == "shelf":
            try:
                st = getattr(self, "_tapes_state", None) or {}
                logger.info("Tape finished — back to the shelf")
                # Same cursor position, so the tape just watched is still under
                # it and the next one is one press away.
                self.show_tapes(index=int(st.get("index", 0)))
                return
            except Exception:  # noqa: BLE001
                logger.warning("Could not open the shelf after the tape — "
                               "back to the schedule", exc_info=True)
                self.return_to_schedule()
                return
        if then == "guide":
            try:
                import guide_config
                if guide_config.enabled():
                    logger.info("Catch-up finished — back to the guide")
                    self.show_epg(page=0, scroll_minutes=0)
                    return
            except Exception:  # noqa: BLE001
                logger.debug("Could not open the guide after catch-up", exc_info=True)
        logger.info("Catch-up finished — back to the schedule")
        self.return_to_schedule()

    # How far past a segment's in-point a rewind has to run before it counts as
    # having wound off the front of it and into the previous recording. Wide
    # enough that an ordinary seek-back at the start of a segment settles rather
    # than jumping tapes.
    _TAPE_REWIND_SLACK = 1.5

    def _play_tape_segments(self, segments: List[dict], gen: int,
                            index: int = 0, enter_at: Optional[float] = None) -> None:
        """Play a tape — each segment entered at its in-point and left at its
        out-point, in order, and then STOP.

        A tape is not a loop. Everything else this engine holds on repeats until
        somebody acts, because a card or an ident with nothing after it is worse
        than a repeat; a tape that reached its end and started again would be
        the one behaviour no video recorder ever had. So the end of the last
        segment returns the television to the schedule, which is what pressing
        stop on a machine did.

        Winding backwards off the front of a segment steps into the END of the
        previous one, so a tape with an evening's programmes on it winds through
        as one recording rather than as separate files — see _tape_shuttle.
        """
        i = max(0, min(int(index), len(segments) - 1))
        while (not self._stop.is_set() and self._hold_gen == gen
               and self._hold_files is not None):
            seg = segments[i]
            path = seg.get("media")
            offset = max(0.0, float(seg.get("offset") or 0.0))
            length = max(0.0, float(seg.get("seconds") or 0.0))
            end_at = offset + length if length > 0 else None
            start_at = offset
            if enter_at is not None:
                start_at = max(offset, min(float(enter_at), (end_at or float(enter_at)) - 2))
            enter_at = None
            if not path or not self._safe_exists(path):
                logger.warning("Tape: segment %d has no playable file (%s)", i + 1, path)
                i += 1
                if i >= len(segments):
                    break
                continue
            logger.info("Tape: %d/%d ▶ %s (from +%.0fs%s)", i + 1, len(segments),
                        Path(path).name, start_at,
                        f", {length:.0f}s recorded" if length else "")
            self._tape_segment = i
            self.mpv.loadfile(path)
            self._log_step_air(path, {"type": "tape"}, time.time(), "tape", finished=False)
            self._wait_playing()
            if start_at > 1:
                self.mpv.seek_abs(start_at)
            self._set_dog()
            step = 1
            last_saved = time.time()
            while (not self._stop.is_set() and self._hold_gen == gen
                   and self._hold_files is not None):
                if self.mpv.get("path") is None or self.mpv.get("eof-reached"):
                    break
                pos = self.mpv.get("time-pos")
                if isinstance(pos, (int, float)):
                    if end_at is not None and pos >= end_at:
                        break                      # the recording stopped here
                    if pos < offset - self._TAPE_REWIND_SLACK:
                        step = -1                  # wound off the front
                        break
                    # The counter, kept as this loop goes round. Anything that
                    # wants to READ where the tape is — the status poll every
                    # open remote holds, the web UI — reads this rather than
                    # asking mpv, which would put that traffic on the lock
                    # playout drives the picture through.
                    self._tape_counter = self._tape_counter_at(segments, i, float(pos))
                    # Where the tape is, written through every so often, so a
                    # power cut costs seconds rather than the whole evening.
                    # Leaving the tape by any route saves it exactly — see
                    # _tape_remember_position.
                    if time.time() - last_saved >= self._TAPE_SAVE_SECONDS:
                        last_saved = time.time()
                        self._tape_save_position(
                            (getattr(self, "_tape_playing", None) or {}).get("id"),
                            self._tape_counter)
                # Short poll: the shuttle keys move the position quickly and an
                # out-point overshot by a third of a second is a third of a
                # second of a programme that was never on the tape.
                self._hold_changed.wait(0.2)
            if self._hold_gen != gen or self._hold_files is None or self._stop.is_set():
                return
            if step < 0:
                if i == 0:
                    self.mpv.seek_abs(offset)      # start of the tape: settle here
                    continue
                i -= 1
                prev = segments[i]
                p_off = max(0.0, float(prev.get("offset") or 0.0))
                p_len = max(0.0, float(prev.get("seconds") or 0.0))
                enter_at = max(p_off, p_off + p_len - 5)
                continue
            i += 1
            if i >= len(segments):
                break
        if self._hold_gen == gen and self._hold_files is not None and not self._stop.is_set():
            # AUTO-REWIND. The machine winds a finished tape back to the start,
            # so the counter reads zero and OK on the shelf plays it from the
            # beginning rather than from the end it just reached. Written
            # BEFORE the shelf goes up, or the shelf would draw the old
            # reading; and before _finish_hold, whose hold() would otherwise
            # save the position this is replacing.
            logger.info("Tape: reached the end — rewound")
            self._tape_shuttle_stop()
            self._tape_save_position(
                (getattr(self, "_tape_playing", None) or {}).get("id"), 0.0)
            self._tape_playing = None      # nothing left to remember on the way out
            self._finish_hold("shelf")

    def _play_slot(self, files: List[str], first_offset: int, next_slot_secs: int,
                   overrun_seconds: int = 0, programme: bool = False):
        """Play a slot's files in sequence; seek the first into the live point;
        advance on end-of-file, and cut out when the wall-clock reaches the next
        slot's scheduled start (so the next programme starts on time). Any
        continuity VO for the lead file is already baked into it by the
        caller (see _prime_vo_async/_clip_with_voiceover) — nothing here
        needs to know a VO is even involved.

        `overrun_seconds` pushes that cut-out point back, for the one case where
        finishing matters more than starting on the second: a closing ident
        whose spoken line is still running (see _closing_overrun_secs)."""
        next_slot_secs = int(next_slot_secs) + max(0, int(overrun_seconds))
        for i, path in enumerate(files):
            if self._stop.is_set():
                return
            logger.info("▶ %s%s%s", Path(path).name,
                        f" (seek +{first_offset}s)" if i == 0 and first_offset > 1 else "",
                        self._vo_clip_note(path))
            if i == 0 and first_offset > 1:
                self._open_at(path, first_offset)
            else:
                self._first_file()
                self.mpv.loadfile(path)
            self._set_dog(programme)   # (re)apply the corner logo over this file
            # hold on this file until it ends, or it's time for the next slot
            while not self._stop.is_set():
                if (_now_secs() >= next_slot_secs or self._hold_files is not None):
                    return
                self._aston_tick()   # no-op unless a programme armed the aston
                if self.mpv.get("eof-reached") or self.mpv.get("path") is None:
                    break  # this file finished → next file in the slot
                time.sleep(0.5)

    def _subtitle_prefs(self, media_path: Optional[str]) -> Tuple[bool, float]:
        """(always-on, saved delay seconds) for this file, from the Library.

        `subtitles: "always"` — for foreign-language films the audio track
        cannot be swapped (the rip carries one), so the only way to make them
        watchable is to put the subtitles up automatically rather than
        remembering to press 888.

        `subtitle_delay` — a downloaded .srt is often cut against a different
        release and runs a fixed amount early or late against THIS file. That
        offset belongs to the title, not to the evening, so it is saved beside
        it (Library → Edit) and re-applied on every play. Left at 0 the
        behaviour is exactly as before.

        ONE read for both: this reaches the sidecar over whatever share the
        media lives on, and a programme must never be held up by it. Two
        separate reads would have been two chances to pay that. Best-effort
        throughout — any failure means "no preference", never an exception."""
        if not media_path:
            return False, 0.0
        try:
            from metadata_store import MetadataStore, find_source_for_path
            found = find_source_for_path(getattr(self._scanner, "sources", {}), media_path)
            if not found:
                return False, 0.0
            source_name, source_root = found
            meta = MetadataStore().load(source_name, source_root, media_path) or {}
            # The per-file audio track choice rides along on this same read;
            # every reload after a break consults it (_select_audio_track_for).
            try:
                key = os.path.abspath(media_path)
                if int(meta.get("audio_track") or 0) > 0:
                    _AUDIO_AID_OVERRIDE[key] = int(meta["audio_track"])
                else:
                    _AUDIO_AID_OVERRIDE.pop(key, None)
            except (TypeError, ValueError):
                pass
            always = str(meta.get("subtitles") or "").lower() == "always"
            try:
                delay = float(meta.get("subtitle_delay") or 0.0)
            except (TypeError, ValueError):
                delay = 0.0
            return always, delay
        except Exception:  # noqa: BLE001
            logger.debug("Could not read subtitle preference for %s", media_path, exc_info=True)
            return False, 0.0

    def _play_programme_slot(self, files: List[str], first_offset: int, next_slot_secs: int,
                             title: Optional[str], source_path: Optional[str],
                             no_breaks: bool = False, break_plan: Optional[list] = None,
                             banded_adverts: Optional[list] = None,
                             media_start: float = 0.0, media_end: Optional[float] = None):
        """Like _play_slot, but the FINAL file (the programme/film itself —
        `files` is at most [ident, media], never more) may get mid-show ad
        breaks spliced in, per advert_rules.json. Any leading ident plays
        straight through exactly as _play_slot would — any continuity VO for
        it is already baked in by the caller (see _prime_vo_async).

        `no_breaks` (set for junction gap-fillers, whose slot budget covers the
        file + ident only) forces the programme to play straight through with no
        break — splicing one in would overrun the short gap it was sized to fill
        and get the tail of it cut off at the wall-clock boundary."""
        # Prime this programme's break "we continue with..." line now — it's
        # known for the whole programme, well before its first break.
        self._prime_transition_async(title)
        *lead, media = files
        for path in lead:
            if self._stop.is_set() or (_now_secs() >= next_slot_secs or self._hold_files is not None):
                return
            logger.info("▶ %s%s", Path(path).name, self._vo_clip_note(path))
            self.mpv.loadfile(path)
            self._set_dog()
            # Ended only by mpv SAYING so, or by the clip's own length running
            # out. An unanswered property read (None) is not "nothing loaded":
            # mpv was simply slow to reply, and treating it as the end cut the
            # slot's opening ident off after 4-5 seconds, before its
            # voice-over (live 2026-12-13: 11:49, 16:12, 19:13, 20:42, 20:46).
            clip_secs = float(duration_cache.get_duration(path) or 0.0)
            started = time.monotonic()
            while not self._stop.is_set():
                if (_now_secs() >= next_slot_secs or self._hold_files is not None):
                    return
                ran = time.monotonic() - started
                if clip_secs and ran >= clip_secs + 2.0:
                    break
                if ran >= 1.0 and self.mpv.get("eof-reached") is True:
                    break
                if not clip_secs and ran >= 1.0 and self.mpv.get("idle-active") is True:
                    break
                time.sleep(0.5)
            ran = time.monotonic() - started
            if clip_secs and ran < clip_secs - 1.5:
                logger.warning("Opening clip %s ended after %.1fs of %.1fs",
                               Path(path).name, ran, clip_secs)
        if self._stop.is_set() or (_now_secs() >= next_slot_secs or self._hold_files is not None):
            return
        # NB "joining at", not "seek": nothing is sought here. `first_offset` is
        # a WALL-CLOCK offset into the slot, and _play_programme_with_breaks
        # below converts it to a CONTENT position — subtracting the breaks that
        # have already aired — before the one real seek happens. Logging it as a
        # seek produced two "seek +N" lines a few hundred seconds apart for a
        # single seek (+6397 then +5882 resuming Sarah Millican; +6200 then
        # +6028 after a Pirates break, the delta being exactly the break just
        # aired), which read as playout seeking twice and cost a session's
        # investigation. The pair is one seek, and only the second line is it.
        logger.info("▶ %s%s", Path(media).name,
                    f" (joining at +{first_offset}s of slot)" if first_offset > 1 else "")
        self._log_air("program", media)
        # A new programme: the operator's 888 choice from the LAST one stops
        # applying here, then this programme's own preference is honoured.
        self.mpv.clear_subtitle_override()
        self.mpv.release_forced_subtitles()
        always_subs, sub_delay = self._subtitle_prefs(media)
        # Arm the saved offset BEFORE anything decides to show subtitles, so
        # the very first line is already in sync rather than snapping into
        # place a moment later.
        self.mpv.set_subtitle_baseline(media, sub_delay)
        if sub_delay:
            logger.info("Subtitle delay %+.1fs applied: %s has a saved offset",
                        sub_delay, Path(media).name)
        if always_subs:
            logger.info("Subtitles forced on: %s is tagged subtitles=always", Path(media).name)
            self.mpv.apply_subtitle_preference(True)
        self._play_programme_with_breaks(media, first_offset, next_slot_secs, title, source_path,
                                         no_breaks=no_breaks, break_plan=break_plan,
                                         banded_adverts=banded_adverts,
                                         media_start=media_start, media_end=media_end)

    # How far past the end of everything a slot had to play the clock must be
    # before a mid-file join is REFUSED rather than clamped to the last second.
    # The walk in _play_programme_with_breaks can only run off the end when the
    # slot outlasts its own media, but a container's probed duration can be a
    # few seconds out — and the two ways of being wrong here are nothing like
    # equally bad. Joining a file that has just finished costs a second of its
    # closing frames; refusing one that still had content in it drops a
    # programme off air. So the margin sits far wider than any probe error, and
    # everything inside it keeps the behaviour it has always had.
    # Was 120: a channel change up to two minutes after a programme had finished
    # flashed its last second on screen before the break (2026-12-09 20:58).
    _SPENT_MEDIA_MARGIN_SECS = 15.0
    # ...and below this a probed duration is not trusted as a real programme
    # length at all (an unreadable file can probe as a second or two), so the
    # join is left alone whatever the arithmetic says.
    _SPENT_MEDIA_MIN_TOTAL_SECS = 60.0

    def _media_replaced(self, path: str, baseline: Optional[tuple],
                        title: Optional[str] = None) -> bool:
        """Has `path` been swapped for a different file since we started
        playing it?

        The Library can trim a programme and replace it under its own name
        while that programme is ON AIR, and on this station's shares the swap
        succeeds: the open handle keeps reading the OLD file, so the picture
        never falters and the part on screen plays out normally. What does not
        survive is the RELOAD at the next break — mid-programme breaks work by
        loading the same path again and seeking to resume (see the module note
        above _play_break), and that seek is computed against the length the
        file had when the break plan was made. Against a shorter file it lands
        somewhere else entirely, or past the end.

        So the swap is allowed and the AIRING is what gets guarded: the caller
        hands back to run(), which closes the programme early through the
        normal junction rather than resuming into the wrong content.

        Deliberately silent when it CANNOT tell — no baseline, or a stat that
        timed out on a sleeping mount. The asymmetry is the same one
        _SPENT_MEDIA_MARGIN_SECS reasons about: a missed swap costs one
        mis-seek that the existing 'landed at' warning already reports, while a
        false positive drops a programme off air for nothing."""
        if not baseline:
            return False
        current = duration_cache.file_fingerprint(path)
        if current is None or current == baseline:
            return False
        logger.warning(
            "'%s' was REPLACED on disk while it was on air (%s -> %s). The break "
            "plan was worked out against the old file, so resuming would seek "
            "into the wrong content — ending this programme here and handing "
            "back to the schedule. The new file airs from its next showing.",
            title or Path(path).name, baseline, current)
        return True

    def _play_programme_with_breaks(self, path: str, first_offset: int, next_slot_secs: int,
                                    title: Optional[str], source_path: Optional[str],
                                    no_breaks: bool = False, break_plan: Optional[list] = None,
                                    banded_adverts: Optional[list] = None,
                                    media_start: float = 0.0,
                                    media_end: Optional[float] = None):
        """Play `path`, splicing in mid-programme ad breaks. Two modes:

        * `break_plan` (from the scheduler's slot-fill sizing) — an explicit
          list of {at, target} seconds that STRETCHES the show to fill its
          :00/:30 slot (break at each `at`, the last one at content end = the
          closing break before the junction ident). This is the normal path.
        * otherwise the legacy length-banded breaks (real detected points, or
          an even split by breaks_by_duration) — used for films / natural-mode
          slots that carry no plan.

        Tuning in mid-file (first_offset > 1 — a service restart, or a
        Control Desk hold returning to schedule) no longer forfeits this
        showing's breaks. The full break plan is computed exactly as it
        would be from a cold start; whichever breaks fall at-or-before
        first_offset are then treated as already behind us and dropped, so
        only the genuinely still-ahead ones get spliced in, with the first
        played segment starting at first_offset instead of 0. Their
        'END OF PART N' numbering stays keyed to the FULL plan (see
        start_idx below), so resuming after part 1 reads 'PART 2', not a
        renumbered 'PART 1'. Previously ANY mid-file resume dropped every
        remaining break for the rest of that showing — the schedule's own
        slot-fill sizing budgets exactly enough break time to land the next
        programme on time, so silently skipping breaks here is what forced
        the generic slack-filler to make up the difference afterwards."""
        self._arm_aston(path, source_path)   # coming-up-next lower-third over this show's tail
        rules = _load_advert_rules()
        # EPISODE COORDINATES. When this is one episode inside a longer
        # recording, everything below works in episode-relative seconds — 0 is
        # the start of THIS episode, `total` is its length — and media_start is
        # added back only at the two points that touch mpv (the seek, and the
        # play-until). Rebasing here rather than threading an offset through
        # the break maths keeps that maths exactly as it was, which matters:
        # it is the part that was hard to get right and is now correct.
        #
        # A media_start with NO media_end is the other user of these
        # coordinates: a confirmed LEADER TRIM (see _leader_trim), where the
        # "episode" is simply the whole file minus the VT clock on the front.
        # The rebasing of the detected break points below is the reason it goes
        # through here rather than being a bare seek — those points are
        # positions in the WHOLE file and would otherwise cut a trimmed
        # programme a few seconds late at every break.
        media_start = max(0.0, float(media_start or 0.0))
        file_total = duration_cache.get_duration(path, raw=True) or 0
        # What this file looked like when the break maths below was worked out.
        # A Library trim can REPLACE it while it is on air; see _media_replaced.
        media_fingerprint = duration_cache.file_fingerprint(path)
        # PROGRAMME TIME. A recording can carry another channel's breaks
        # (inserted_breaks — Blockbusters off Challenge), and accepted ones are
        # never played. Everything below works in programme time, the file with
        # those blocks taken out; fpos() turns a programme position into a file
        # position at the points that touch mpv. With no accepted blocks it is
        # exactly the old arithmetic: programme time is file time less
        # media_start.
        import inserted_breaks
        cmap = inserted_breaks.content_map(source_path or path)
        c_start = cmap.from_file(media_start)
        c_end = cmap.from_file(float(media_end) if media_end else file_total)
        total = max(0.0, c_end - c_start)

        def fpos(c: float, side: str = "resume") -> float:
            return cmap.to_file(c + c_start, side)
        windowed = bool(media_start or media_end or cmap)
        abs_end = fpos(total, "until") if windowed else None
        real_points = self._real_break_points(source_path) if source_path else []
        if windowed:
            # Break points are positions in the WHOLE programme. Only the
            # ones inside this window are ours, and they have to be rebased or
            # they would cut this episode at the previous one's timings.
            real_points = [p - c_start for p in real_points
                           if c_start + 1 < p < c_start + total - 1]
        inserted_at = [p - c_start for p in cmap.interior_positions(file_total)
                       if c_start + 1 < p < c_start + total - 1] if cmap else []

        # break_points: (play-until-secs or None-for-EOF, target-break-secs or
        # None-for-default, pre-resolved adverts or None-for-live-draw)
        break_points: List[Tuple[Optional[float], Optional[float], Optional[List[str]]]] = []
        min_part_sec = rules.get("min_part_minutes", 5) * 60
        if not no_breaks:
            if break_plan is not None:
                # The scheduler already decided the count + break lengths (and,
                # if this day's build has run _resolve_day_adverts, the actual
                # advert FILES too — see "adverts" below); snap the cut
                # positions onto real detected break points where we can (keeps
                # the slot timing — only WHERE the content is cut moves).
                from playout.advert_planner import snap_plan_to_points
                plan = snap_plan_to_points(list(break_plan or []), real_points, total, min_part_sec)
                for b in plan:
                    at = float(b.get("at", 0))
                    until = None if (total and at >= total - 0.5) else at
                    break_points.append((until, b.get("target"), b.get("adverts")))
            elif rules.get("enabled") and rules.get("within_programme_breaks") and total:
                # No slot-fill plan (films / natural slots): the length band decides
                # HOW MANY breaks; detected points only place them. NOT one break per
                # detected point — choose_break_times caps to the banded count and
                # snaps those onto real cuts where available, else spaces them evenly.
                from playout.advert_planner import choose_break_times
                n_breaks = _breaks_for_duration(total / 60, rules)
                bnds = choose_break_times(real_points, n_breaks, total, min_part_sec)
                # `banded_adverts` (schedule_generator._resolve_day_adverts) is
                # this slot's pre-picked spots, one list per cut, produced from
                # the SAME choose_break_times call against the same detected
                # points — so index i here is break i there. Play those back
                # exactly as a break_plan entry's are; a missing/short list (a
                # schedule built before this existed) leaves None, which
                # _play_break already treats as "draw live", the old behaviour.
                planned = list(banded_adverts or [])
                break_points = [(b, None, planned[i] if i < len(planned) else None)
                                for i, b in enumerate(bnds)]

        # Booked with no adverts means the programme does not take that break: it
        # plays on, with no END OF PART card, bumper or resume card around
        # nothing. None is different: never booked, so drawn live.
        break_points = [b for b in break_points if b[2] is None or b[2]]

        if inserted_at and break_points:
            break_points = self._breaks_onto_inserted(break_points, inserted_at, total, title)

        # Resume: turn WALL-CLOCK elapsed into a real CONTENT position.
        #
        # first_offset is how long ago this slot started, but the breaks eat
        # wall time WITHOUT advancing the film — so after four 6-minute breaks
        # the content is 24 minutes behind the clock. This used to be treated
        # as a content position directly, which on an over-long slot asked mpv
        # to seek PAST THE END ("Seek to +5632s didn't land (at 4973.1s)"),
        # skipped every remaining break, and dumped the rest of the slot into
        # gap-fill — the live 2026-07-27 "stuck in an advert loop", where the
        # Rundown correctly said part 5 of 5 while playout had given up on the
        # file entirely. Walk the parts instead and land where the viewer
        # actually would be. See [[slot-duration-vs-real-content-drift]].
        total_breaks = len(break_points)
        default_break = float(rules.get("break_target_seconds", 150))
        segments = []            # (content_start, content_end, break_secs_after)
        prev_end = 0.0
        for until, target, _a in break_points:
            end = float(until) if until is not None else total
            segments.append((prev_end, end, float(target) if target else default_break))
            prev_end = end
        if prev_end < total:
            segments.append((prev_end, total, 0.0))

        content_pos, start_idx, wall = 0.0, total_breaks, 0.0
        want, spent_by = float(first_offset), 0.0
        for i, (cs, ce, brk) in enumerate(segments):
            seg = max(0.0, ce - cs)
            if want < wall + seg:                 # mid-part
                content_pos, start_idx = cs + (want - wall), i
                break
            wall += seg
            if want < wall + brk:                 # mid-break -> resume at the next part
                content_pos, start_idx = ce, i + 1
                break
            wall += brk
        else:
            # Ran off the end. `wall` is now EVERYTHING this slot had to play,
            # content and breaks together, and the clock is past all of it.
            content_pos, start_idx = total, len(segments)
            spent_by = want - wall

        # SPENT MEDIA — a slot can be listed longer than the film in it, and
        # when it is, this is where the clock ends up. content_pos is `total`,
        # the clamp below turns that into total-1, and the viewer returning to
        # live TV gets a second of the CLOSING FRAMES of something that
        # finished ten minutes ago: the ending of a film they were about to
        # watch, spoiled by the set. Only reachable on a join (a restart, a
        # Control Desk return, a channel change) — offset is 0 on every
        # ordinary slot transition, so nothing about a normal day comes here.
        #
        # Refusing it hands straight back to run(), which is already the right
        # place to be: the closing junction plays and _fill_slack_to covers the
        # rest of the slot, so the next programme still starts on its listed
        # time. The overnight-overrun resume (_resume_overnight_overrun) reads
        # a fast return as "the media is played out" and latches
        # _overrun_spent_key, which is exactly what this is.
        #
        # Deliberately conservative — see _SPENT_MEDIA_MARGIN_SECS. Inside the
        # margin, or with no trustworthy duration to measure against, the old
        # clamp still runs and behaves as it always did.
        if (spent_by > self._SPENT_MEDIA_MARGIN_SECS
                and total >= self._SPENT_MEDIA_MIN_TOTAL_SECS):
            logger.info("Not joining '%s' at +%.0f min: its %.0f min of content and breaks "
                        "ran out %.0f min ago. Going to the junction rather than putting "
                        "its closing frames on air.",
                        title or Path(path).name, want / 60, wall / 60, spent_by / 60)
            return

        break_points = break_points[start_idx:]

        if not break_points:
            # Past the last break: play whatever tail is left, from the CONTENT
            # position (never past EOF — that's what caused the seek failure).
            start_at = min(content_pos, max(0.0, total - 1))
            if windowed:
                # An episode must stop where it ends, not at EOF — otherwise it
                # runs straight on into the next episode in the same file.
                # Named for which of the two it actually is (media_end is set
                # for an episode window and never for a leader trim): logging a
                # trim as an "episode window" is the kind of line that costs a
                # session's investigation later.
                logger.info("▶ %s (%s %.0f-%.0fs, from +%.0fs)", Path(path).name,
                            "episode window" if media_end else
                            "inserted breaks left out, playing" if cmap.spans else
                            "leader trimmed, playing" if media_start else "playing",
                            fpos(0), abs_end, start_at)
                self._log_air("program", path)
                f_cur = fpos(start_at)
                self._open_at(path, f_cur)
                self._set_dog(programme=True)
                self._play_hopping(path, f_cur, abs_end, next_slot_secs, title, cmap, part=False)
                return
            self._play_slot([path], int(start_at), next_slot_secs, programme=True)
            return

        logger.info("'%s' (%.0f min) -> %d break(s)%s%s", title or Path(path).name, total / 60,
                    len(break_points), " [slot-fill]" if break_plan is not None else "",
                    (f" (resuming at {content_pos / 60:.1f} min in, part {start_idx + 1}"
                     f" — {first_offset / 60:.1f} min of wall clock)" if start_idx else ""))
        self._warm_poster(path, title, source_path, total_breaks)
        cursor = content_pos if content_pos > 1 else 0.0
        # What "on air now" goes back to saying once each break finishes. The
        # junction sets self._now to the break's OWN name and nothing ever put
        # it back, so /api/system-status's current_program stuck at "Mid
        # Programme Break" for the remainder of the programme — measured
        # 2026-08-09: the 02:15 break ended at 02:17:48 and it still read as a
        # break at 02:26. That is the same fault the slack-fill naming had,
        # from the other end, and it makes current_program useless as a "is a
        # break on air" signal (use /api/next-break's kind == "now" for that).
        # Snapshotted rather than rebuilt, so it matches whatever the caller
        # decided this slot was called.
        resume_now = dict(self._now)
        for i, (until, target, adverts) in enumerate(break_points, start=start_idx + 1):
            if self._stop.is_set() or (_now_secs() >= next_slot_secs or self._hold_files is not None):
                return
            # Checked before every reload, not once up front: a trim can land at
            # any point during a two-hour film, and this is the only moment the
            # old file stops being the one on screen.
            if self._media_replaced(path, media_fingerprint, title):
                return
            # Time the RETURN FROM BREAK. Nothing recorded this: the junction
            # logs its own clips and then falls silent, so the operator's
            # "there's a gap at the start of part 5" could not be measured at
            # all — the next playout line after a break completing was minutes
            # later. This is the whole of what the viewer waits through once
            # the resume card has gone: reopening the file over the share and
            # seeking back to where the part left off.
            _resume_t0 = time.time()
            f_cur = fpos(cursor)
            self._open_at(path, f_cur)
            _resume_secs = time.time() - _resume_t0
            # Logged only when it is slow enough to see, so an ordinary resume
            # stays quiet. 2s is about where a cut stops reading as a cut.
            if i > start_idx + 1 and _resume_secs >= 2.0:
                logger.info("Return from break: part %d of %r was back on screen "
                            "%.1fs after the break ended (reopen + seek to %.0fs)",
                            i, title or Path(path).name, _resume_secs, f_cur)
            self._set_dog(programme=True)
            # Where the resume ACTUALLY landed, against where it was asked to.
            # A part that ends far from its target is the shape of fault that
            # ended Coronation Street about fifty minutes of content early on
            # 2026-08-14 and left an hour of the slot to the gap filler: the
            # schedule and the break maths were both right, the content simply
            # was not where the engine believed it was. Nothing in the log said
            # so at the time, which is why this is here.
            _landed = self.mpv.get("time-pos")
            _want = f_cur
            if _landed is not None and abs(float(_landed) - _want) > 30:
                logger.warning("Part %d of '%s': asked to resume at %.0fs but landed at %.0fs "
                               "(%.0fs out) — the content is not where the break maths thinks",
                               i, title or Path(path).name, _want, float(_landed),
                               float(_landed) - _want)
            # `until` is in programme time; mpv's clock is not.
            _target = fpos(until, "until") if until is not None else abs_end
            if not self._play_hopping(path, f_cur, _target, next_slot_secs, title, cmap):
                return
            # ...and where it finished, against where it was meant to. Together
            # these two say whether a part was cut short, and on which side.
            _ended = self.mpv.get("time-pos")
            if _ended is not None and _target:
                _short = float(_target) - float(_ended)
                if _short > 30:
                    logger.warning("Part %d of '%s' ended at %.0fs, %.0fs short of its %.0fs "
                                   "cut (eof=%s) — the rest of that part did not air",
                                   i, title or Path(path).name, float(_ended), _short,
                                   float(_target), self.mpv.get("eof-reached"))
            if self._stop.is_set() or (_now_secs() >= next_slot_secs or self._hold_files is not None):
                return
            self._play_break(i, total_breaks, title, rules, next_slot_secs, source_path,
                             target_seconds=target, adverts=adverts)
            # Back to the programme — see resume_now above.
            self._now = dict(resume_now)
            cursor = until if until is not None else total
        # Legacy breaks are all interior, so the tail still plays to EOF; the
        # slot-fill plan's last break IS the closing one (until=None), so its
        # last content chunk already ran to EOF above — nothing left here.
        if break_points[-1][0] is not None:
            if self._stop.is_set() or (_now_secs() >= next_slot_secs or self._hold_files is not None):
                return
            if self._media_replaced(path, media_fingerprint, title):
                return
            self.mpv.loadfile(path)
            # Same two conversions as the loop above: the cursor is
            # programme time, and "play to EOF" is wrong for an episode —
            # EOF is the end of the whole recording, several episodes later.
            f_cur = fpos(cursor)
            if f_cur > 0.5:
                self._seek_when_ready(f_cur)
            else:
                self._wait_playing()
            self._set_dog(programme=True)
            self._play_hopping(path, f_cur, abs_end, next_slot_secs, title, cmap, part=False)

    def _breaks_onto_inserted(self, break_points: list, inserted_at: List[float],
                              total: float, title: Optional[str]) -> list:
        """Move the station's own breaks onto the places another channel's
        breaks were cut from (inserted_breaks), so the programme pauses where
        it originally paused rather than jumping straight from one side of the
        cut to the other. Only interior breaks move, each onto at most one
        block, and never past a neighbour; the count and lengths are kept, so
        the slot still ends on time. A block left with no break of ours near
        it is jumped over in place (_play_hopping)."""
        out = list(break_points)
        used = set()
        for m in sorted(inserted_at):
            best = None
            for i, (until, _t, _a) in enumerate(out):
                if until is None or i in used or until >= total - 1:
                    continue
                lo = out[i - 1][0] if i > 0 and out[i - 1][0] is not None else 0.0
                hi = next((u for u, _x, _y in out[i + 1:] if u is not None), total)
                if not (lo + 60 < m < hi - 60):
                    continue
                if best is None or abs(until - m) < abs(out[best][0] - m):
                    best = i
            if best is None:
                logger.info("Inserted break at %.0fs of '%s': no break of ours to put there "
                            "— it will be jumped over", m, title or "?")
                continue
            until, t, a = out[best]
            if abs(until - m) > 0.5:
                logger.info("'%s': break %d moved %.0fs -> %.0fs, onto where an inserted break "
                            "was cut out", title or "?", best + 1, until, m)
            out[best] = (round(m, 2), t, a)
            used.add(best)
        return out

    def _play_hopping(self, path: str, f_from: float, f_to: Optional[float], next_slot_secs: int,
                      title: Optional[str], cmap, part: bool = True) -> bool:
        """Play from file position f_from to f_to (None = the end), jumping
        over any accepted inserted break in between so another channel's
        adverts never reach the screen. With no blocks in the way this is
        exactly _play_part (or _play_until for a tail)."""
        for s, e in (cmap.hops_between(f_from, f_to) if cmap else []):
            if part:
                if not self._play_part(path, s, next_slot_secs, title):
                    return False
            else:
                self._play_until(s, next_slot_secs)
            if self._stop.is_set() or self._hold_files is not None or _now_secs() >= next_slot_secs:
                return True
            pos = self.mpv.get("time-pos")
            if pos is None or float(pos) < s - 2:
                return True      # it ended early; the caller deals with that as before
            logger.info("Leaving out an inserted break in '%s': %.0f-%.0fs (%.0fs)",
                        title or Path(path).name, s, e, e - s)
            self.mpv.command("set_property", "file-local-options/end", "none")      # _play_until stopped it there
            self.mpv.seek_abs(e)
            time.sleep(0.2)
        if part:
            return self._play_part(path, f_to, next_slot_secs, title)
        self._play_until(f_to, next_slot_secs)
        return True

    def _play_part(self, path: str, target_pos: Optional[float], next_slot_secs: int,
                   title: Optional[str]) -> bool:
        """_play_until, but a part that STOPS is not a part that has finished.

        Anything that unloaded the file used to read as "end of part": on
        2026-12-09 20:33 Roseanne was stopped 24 seconds in, got its whole
        mid-programme break there and came back 11 minutes further on. Pick it
        up where it stopped instead. False = taken off for good."""
        for attempt in range(4):
            self._prog_pos = None
            self._play_until(target_pos, next_slot_secs)
            if (self._stop.is_set() or self._hold_files is not None
                    or _now_secs() >= next_slot_secs):
                return True
            if self._overload_skip == path:
                self._overload_skip = None
                return False
            if self.mpv.get("path") is not None:
                return True               # reached its cut, or the file's end
            pos = self._prog_pos
            if pos is None or attempt == 3 or (target_pos and pos >= target_pos - 2):
                return True
            logger.warning("'%s' stopped at %.0fs with more to play - picking it up from there "
                           "rather than going to a break", title or Path(path).name, pos)
            self.mpv.loadfile(path)
            self._seek_when_ready(max(0.0, pos - 1))
            self._set_dog(programme=True)
        return True

    def _play_until(self, target_pos: Optional[float], next_slot_secs: int):
        """Hold on the current file until it reaches `target_pos` seconds in
        (if given), or it hits EOF naturally, or the wall-clock reaches the
        next slot's scheduled start.

        mpv itself stops at the target, on that very frame, and holds it. Only asking every
        half second where it was, the next report had begun before the adverts came: a second
        or two of it, every time, while the break's first clip was made ready (1 January 2027)."""
        told = False
        while not self._stop.is_set():
            if (_now_secs() >= next_slot_secs or self._hold_files is not None):
                return
            self._aston_tick()
            pos, wait = self.mpv.get("time-pos"), 0.5
            if pos is not None:
                self._prog_pos = float(pos)
                if target_pos is not None:
                    left = target_pos - pos
                    if left <= 0.02:
                        return
                    if left < 4:
                        if not told:                # for this file only: the next one plays to its own end
                            self.mpv.command("set_property", "file-local-options/end", f"{target_pos:.3f}")
                            told = True
                        wait = min(0.5, max(0.05, left))
            if self.mpv.get("eof-reached") or self.mpv.get("path") is None:
                return
            time.sleep(wait)

    # Half a second in and out of every junction clip, which is what the
    # operator asked for and where the noise actually is: an advert's hiss is
    # audible at its EDGES, where there is no programme material to mask it.
    # Faded rather than levelled-down, because levelling is a whole-clip
    # control — lowering dynaudnorm's ceiling was tried on air and measured as
    # a flat 2.7dB cut across the entire advert, which is a quieter station
    # rather than a quieter edge. 0 disables it.
    _CLIP_FADE_SECONDS = 0.5

    def _clip_fade_af(self, path: str) -> Optional[str]:
        """The audio filter chain for ONE junction clip: the station's usual
        levelling, plus a fade in and out at this clip's own edges. None when
        there is nothing to add.

        The out-fade needs the clip's DURATION, and this runs on the thread
        that is about to put the clip on air, so it only ever uses an already
        cached duration — never a probe. Without one it still fades IN, which
        is half the fault and costs nothing to be sure of."""
        try:
            fade = float(getattr(self, "_CLIP_FADE_SECONDS", 0.0) or 0.0)
            if fade <= 0:
                return None
            base = getattr(self.mpv, "base_af", "") or ""
            parts = []
            if base.startswith("lavfi=[") and base.endswith("]"):
                parts.append(base[len("lavfi=["):-1])     # unwrap to chain in one graph
            parts.append(f"afade=t=in:st=0:d={fade:.2f}")
            dur = duration_cache.get_duration(path, probe=False) or 0.0
            if dur > fade * 3:
                # Start the out-fade so it FINISHES at the end of the clip.
                parts.append(f"afade=t=out:st={dur - fade:.3f}:d={fade:.2f}")
            return "lavfi=[" + ",".join(parts) + "]"
        except Exception:  # noqa: BLE001 — a fade must never cost the clip
            logger.debug("Could not build the clip fade chain for %s", path, exc_info=True)
            return None

    def _set_af(self, chain: Optional[str]) -> None:
        """Set mpv's audio filter chain, or put the launch one back."""
        try:
            self.mpv.command("set_property", "af",
                             chain if chain else (getattr(self.mpv, "base_af", "") or ""))
        except Exception:  # noqa: BLE001
            logger.debug("Could not set the audio filter chain", exc_info=True)

    def _load_and_hold(self, path: str, next_slot_secs: int,
                       card_text: Optional[str] = None, max_seconds: float = 120.0):
        """Play one break-junction clip (bumper/advert/blackout) start to
        finish — used by _play_break, which builds up a whole break out of
        these one file at a time (no transcoding: every clip here is played
        as-is, never stitched into a combined file). Three independent
        escapes so a single stuck clip can never freeze the channel: the
        wall-clock reaching the next slot (matches _play_slot/_play_until),
        a per-clip hard cap (max_seconds — no ad/bumper is ever that long),
        and mpv reporting eof/no-path itself. Any continuity VO for the
        bumper is already baked into it by the caller (see
        _prime_transition_async/_clip_with_voiceover)."""
        if self._stop.is_set():
            return
        # This plays a clip ONCE, start to finish — so make sure no leftover
        # loop-file (e.g. from a junction holding ident that was looping while a
        # build caught up) makes it repeat instead. keep-open stays at the launch
        # default YES: the clip still ends on time (the loop below breaks on
        # eof-reached, which fires exactly as before) and the audio device is not
        # torn down and re-opened between clips. This is the advert/bumper path,
        # i.e. the one the clipped-audio reports were loudest about.
        self.mpv.command("set_property", "loop-file", "no")
        self.mpv.command("set_property", "keep-open", "yes")
        # Fade this clip in and out at its own edges — see _clip_fade_af. Set
        # BEFORE the loadfile so the fade-in is in place for the first frames
        # rather than snapping on part way through them, and put back in the
        # `finally` below so the next thing to play (a programme, a hold, a
        # card) gets the station's ordinary chain whatever route it takes out
        # of here.
        self._set_af(self._clip_fade_af(path))
        try:
            self.mpv.loadfile(path)
            self._wait_playing()
            self._set_dog()
            self._hold_clip_body(path, next_slot_secs, card_text, max_seconds)
        finally:
            self._set_af(None)

    def _hold_clip_body(self, path: str, next_slot_secs: int,
                        card_text: Optional[str], max_seconds: float) -> None:
        """The wait loop of _load_and_hold, split out so the audio filter can be
        restored in one place however this exits."""
        if card_text:
            self.mpv.command("osd-overlay", 2, "ass-events", self._card_ass(card_text), 1280, 720)
        deadline = time.time() + max_seconds
        self._clip_gone_since = None
        while not self._stop.is_set():
            if (_now_secs() >= next_slot_secs or self._hold_files is not None) or time.time() >= deadline:
                break
            if self._clip_over(path):
                break
            time.sleep(0.3)
        if card_text:
            self.mpv.command("osd-overlay", 2, "none", "")

    # mpv has no "path" for a moment while it swaps files. Only an absence this
    # long means there is really nothing loaded.
    _CLIP_GONE_SECS = 2.0

    def _clip_over(self, path: str) -> bool:
        """Has THIS clip finished (or failed to open)?

        loadfile returns before mpv has let go of the previous file, so a check
        straight after it can see the old file's state, or no file at all. That
        read as "finished" and put an END OF PART card on air for 0.1s of its
        3.5 (2026-12-08 23:45:01). So: the end only counts when it is this
        file's end, and "nothing loaded" only when it lasts."""
        cur = self.mpv.get("path")
        if cur is None:
            now = time.monotonic()
            if self._clip_gone_since is None:
                self._clip_gone_since = now
            return now - self._clip_gone_since >= self._CLIP_GONE_SECS
        self._clip_gone_since = None
        return (os.path.abspath(str(cur)) == os.path.abspath(str(path))
                and bool(self.mpv.get("eof-reached")))

    # Slack over a clip's own length before we call it stuck: enough for a
    # cold NAS read and mpv's start-up, not enough to sit through an outage.
    _CLIP_OVERRUN_GRACE_SECS = 15.0
    # Never trust a probed duration so far that a bad number ends the clip
    # early, and never wait longer than this when there is no duration at all.
    _CLIP_HOLD_MIN_SECS = 30.0
    _CLIP_HOLD_MAX_SECS = 600.0

    def _clip_hold_cap(self, path: str) -> float:
        """How long to wait for one clip to play itself out before giving up on
        it — the clip's own duration plus grace, rather than a flat ceiling.

        Every caller used to pass 600s. That is a sane bound for the longest
        thing this path ever plays and an absurd one for the 3.5-second cards
        it mostly plays: when mpv wedged on an END OF PART card (2026-08-04
        21:09, after the HDMI link had been flapping) the channel sat on a
        frozen card, and would have sat there for ten minutes had it not been
        killed by hand. The advert break behind it never reached air.

        Sized off the duration cache, so the common case costs nothing — and
        an unknown duration keeps exactly the old ceiling rather than guessing
        a shorter one and cutting something off."""
        secs = None
        try:
            secs = duration_cache.get_duration(path, probe=False)
        except Exception:  # noqa: BLE001 — a bound must never be the thing that raises
            secs = None
        if not secs or secs <= 0:
            return self._CLIP_HOLD_MAX_SECS
        return max(self._CLIP_HOLD_MIN_SECS,
                   min(self._CLIP_HOLD_MAX_SECS, float(secs) + self._CLIP_OVERRUN_GRACE_SECS))

    def _break_card_file(self, heading: str, title: Optional[str], source_path: Optional[str]) -> Optional[str]:
        """A RENDERED 'END OF PART N' / 'PART N+1' break card — the user's
        Producer 'break_cap' template if one is designated (filled with this
        heading/title and the programme's still), else the built-in title card
        with the thumbnail. Same card the HLS path uses (advert_planner.
        _build_break_card). None → the caller falls back to plain OSD text on
        black. Cached by content, so only the first break of a given programme
        pays a render."""
        try:
            from playout.advert_planner import _build_break_card
            thumb = self._thumbnail_for(source_path) if source_path else ""
            m = _build_break_card(_RENDER_CACHE_DIR, heading, title or "", thumb or None)
            return self._manifest_to_file(m) if m else None
        except Exception:  # noqa: BLE001 — never lose the break to a card render
            logger.exception("Break card render failed; using plain caption")
            return None

    def _play_break(self, part_no: int, total_breaks: int, title: Optional[str], rules: dict,
                    next_slot_secs: int, source_path: Optional[str] = None,
                    target_seconds: Optional[float] = None,
                    adverts: Optional[List[str]] = None):
        """One mid-programme ad break: [END OF PART N card] -> bumper (with a
        spoken "we continue after this break" line, real UK-TV convention) ->
        adverts (cut to black between each) -> [PART N+1 card] -> caller resumes
        the programme. The END/PART cards use the branded break card (Producer
        'break_cap' or the title card with the programme still); only if that
        can't be built do they fall back to plain white text on black.
        Deliberately never shows the station ident — that marks a genuine change
        of programme (see run()), not just the next part of the one playing.

        If a time-scheduled break SEQUENCE is active now (Presentation ›
        Junctions, use_at "break"), it replaces this built-in flow — it should
        include a dynamic `advert_break` step to keep real, varied adverts (a
        fixed clip list would repeat the same spots every break), and can
        include `break_end_card` / `break_resume_card` steps for the
        "END OF PART N" / "PART N+1" cards (they read the break context set
        just below to fill in the part number + programme still).

        `adverts`: this break's pre-picked advert files, if the day's build
        has already resolved them (see schedule_generator._resolve_day_adverts)
        — played back exactly as planned instead of drawn live. None falls
        back to the live draw, for a schedule generated before this existed
        or a break with no schedule/break_plan context at all."""
        if self._junction_seq_assigned("break"):
            # Break context for break_end_card / break_resume_card steps built
            # inside the sequence (part number + programme still vary per break,
            # so they can't be baked into a saved sequence — resolved live here).
            self._break_ctx = {"part_no": part_no, "total": total_breaks,
                               "title": title, "source_path": source_path,
                               "adverts": adverts}
            try:
                # Same dynamic sizing the built-in flow below uses (line ~3410):
                # the slot-fill plan's per-break target when there is one, else
                # the flat config default — passed through so the sequence's
                # own advert_break step sizes to it too, instead of always
                # aiming for the flat default regardless of scheduling need.
                budget = float(target_seconds) if target_seconds else rules.get("break_target_seconds", 150)
                self._play_junction_sequence("break", next_slot_secs, loop=False,
                                             break_budget_seconds=budget)
                # A hold cut it short mid-sequence: _play_junction_sequence just
                # stashed self._pending_junction for run() to resume later, via
                # _run_junction_steps directly — NOT through this method again,
                # so break_end_card/break_resume_card/the pre-resolved advert
                # list would read a cleared _break_ctx on resume (wrong part
                # number, live-drawn adverts instead of the planned ones).
                # Carry a copy along in the stash so run()'s resume can restore
                # it for exactly that call, then drop it again.
                if self._pending_junction is not None:
                    self._pending_junction["break_ctx"] = dict(self._break_ctx)
            finally:
                self._break_ctx = None
            return
        # Everything a break puts on screen costs wall-clock — the END/PART cards
        # (~3.5s each), the bumper, the blackout beat between spots — not just the
        # adverts. Sizing reserves `target` for the break as a WHOLE (see
        # schedule_generator._programme_slot_minutes' break_target + 25s furniture
        # allowance, and plan_slot_breaks), so time the break from here and spend
        # against real elapsed seconds rather than summing advert durations alone.
        break_started = time.monotonic()
        blackout = (_ensure_blackout_clip(rules.get("blackout_seconds", 0.5))
                   if rules.get("blackout_enabled", True) else None)

        # The bumper is a pre-rendered bumper+VO clip when primed (see
        # _prime_transition_async/_clip_with_voiceover — no live audio
        # mixing at play time); the else branch below is the synchronous
        # fallback for when priming hasn't finished in time (a bounded
        # ffmpeg mux, not the old live-mpv mixing that caused real
        # clipping/freeze incidents).
        bumper_clip = None
        drawn_bumper = None
        if rules.get("voiceover_enabled", True):
            try:
                cached = self._transition
                if cached.get("title") == title and cached.get("path"):
                    bumper_clip = cached["path"]
                    # Consumed — clear and re-prime so a LATER break in this
                    # same programme gets a freshly-generated line instead
                    # of repeating this exact one.
                    self._transition = {"title": None, "path": None}
                    self._prime_transition_async(title)
                else:
                    from playout.continuity_script import transition_line
                    text = transition_line(title)
                    self._log_vo("transition", text)
                    drawn_bumper = self._bumper_file()
                    if drawn_bumper:
                        bumper_clip = self._clip_with_voiceover(drawn_bumper, text)
            except Exception:  # noqa: BLE001
                logger.exception("Transition VO failed")

        end_card = self._break_card_file(f"END OF PART {part_no}", title, source_path)
        if end_card:
            t0 = time.time()
            self._load_and_hold(end_card, next_slot_secs)
            self._log_step_air(end_card, {"type": "card", "title": f"End of part {part_no}"}, t0, "break")
        elif blackout:
            self._load_and_hold(blackout, next_slot_secs, card_text=f"END OF PART {part_no}")
        bumper = bumper_clip or drawn_bumper or self._bumper_file()
        if bumper:
            t0 = time.time()
            self._load_and_hold(bumper, next_slot_secs)
            self._log_step_air(bumper, {"type": "bumper"}, t0, "break")

        # `target_seconds` (from a slot-fill plan) sizes THIS break to whatever
        # it takes to land the show on its :00/:30 boundary; without one, the
        # config's default break length applies.
        target = float(target_seconds) if target_seconds else rules.get("break_target_seconds", 150)
        max_spot_secs = rules.get("max_advert_seconds") or 0
        # Room to leave for the closing PART N+1 card, so it lands inside the
        # break's reservation rather than pushing past it.
        card_reserve = _BREAK_CARD_RESERVE_SECS

        def _left() -> float:
            """Break budget still unspent, measured against real airtime."""
            return target - (time.monotonic() - break_started) - card_reserve

        acc, n, last = 0.0, 0, None
        used_brands: set = set()
        resolved = [p for p in (adverts or []) if p and self._safe_exists(p)]
        if adverts is not None and not adverts:
            # RESOLVED TO NOTHING, deliberately: this break's clock hour had no
            # advertising allowance left (schedule_generator._trim_to_hour_
            # ceiling). Air the break's furniture — the END OF PART card, the
            # bumper, the resume card — and no spots. Falling through to the
            # live draw below would hand back every second the ceiling just
            # took, and the hour would go out over the limit anyway.
            # `adverts is None` still means "never resolved" and still draws.
            logger.info("Break %d: no adverts — the clock hour's allowance is spent", part_no)
        elif resolved:
            # Pre-picked at schedule-build time — play back exactly as
            # planned rather than drawing live. Still bounded by the same
            # wall-clock/hold escapes as everything else in a break.
            for p in resolved:
                if self._stop.is_set() or (_now_secs() >= next_slot_secs or self._hold_files is not None):
                    break
                if n > 0 and blackout:
                    self._load_and_hold(blackout, next_slot_secs)
                self._log_air("advert", p, context="break")
                self._load_and_hold(p, next_slot_secs)
                acc += duration_cache.get_duration(p) or 0
                last, n = p, n + 1
        else:
            for _ in range(_BREAK_DRAW_MAX_ITERS):
                if self._stop.is_set() or (_now_secs() >= next_slot_secs or self._hold_files is not None):
                    break
                # Stop once the budget's spent — but never before the first spot,
                # so a break is never silently empty. (The old test, `acc >=
                # target` with adverts only, always ran one whole spot past the
                # line and never charged the furniture (cards/bumper/blackouts)
                # at all — together ~100s of overrun per film here, which the
                # wall-clock guillotine in _play_until/_load_and_hold then took
                # out of the programme's tail instead.)
                if n > 0 and _left() <= 0:
                    break
                item = self._draw_advert()
                if not item:
                    break
                p = item.get("path")
                if not p or p == last or not self._safe_exists(p):
                    continue
                secs = duration_cache.get_duration(p) or 0
                # Compilation reels ("Ultimate Weetabix ... Complete UK TV Spots",
                # "Scottish TV adverts from 1985") get filed in the adverts source
                # but run 4-12 minutes. Airing one as a single spot blows the whole
                # break reservation in one draw — the p90/worst-case overrun. Never
                # take one; the Library is where they should be split or re-tagged.
                if max_spot_secs and secs > self._spot_limit(p, max_spot_secs):
                    logger.debug("Skipping over-long advert (%.0fs > %ds cap): %s",
                                 secs, max_spot_secs, Path(p).name)
                    continue
                # The first spot is always taken (never a silent break); every
                # spot after that must still FIT what's left — landing a break a
                # few seconds short is invisible, landing it long costs the end
                # of the programme.
                if n > 0 and secs > _left() + _SPOT_FIT_SLACK_SECS:
                    continue
                brand = self._advert_brand(p)
                if brand in used_brands:
                    continue
                if n > 0 and blackout:
                    self._load_and_hold(blackout, next_slot_secs)
                self._log_air("advert", p, context="break")
                self._load_and_hold(p, next_slot_secs)
                acc += secs
                last, n = p, n + 1
                used_brands.add(brand)

        resume_card = self._break_card_file(f"PART {part_no + 1}", title, source_path)
        if resume_card:
            t0 = time.time()
            self._load_and_hold(resume_card, next_slot_secs)
            self._log_step_air(resume_card, {"type": "card", "title": f"Part {part_no + 1}"}, t0, "break")
        elif blackout:
            self._load_and_hold(blackout, next_slot_secs, card_text=f"PART {part_no + 1}")
        logger.info("Break %d/%d: %d advert(s), ~%.0fs", part_no, total_breaks, n, acc)

    # Slack smaller than this is left as a brief hold-on-last-frame beat rather
    # than mounting a whole card for it — comfortably within the "gaps ≤ 2s"
    # intent once you allow the poll interval.
    _SLACK_FILL_MIN_SECS = 3
    # The most a tuned-in programme may start before its listed time, when
    # nothing fits what is left. Longer than this is still filled, never jumped.
    _EARLY_START_MAX_SECS = 15
    # How long before the day opens everything it needs is made ready.
    _OPENING_READY_SECS = 180

    def _ready_for_opening(self, opens_at: int, slots: List[dict], idx: int,
                           lead: Optional[float] = None, then: Any = None) -> None:
        """Have the voice model loaded and the first junction's files awake a
        few minutes BEFORE the day opens, not in its first seconds on air.
        `lead`: how many seconds before; `then` is run once all is ready (the
        opening sequence is made there)."""
        if idx + 1 >= len(slots) or opens_at >= 24 * 3600:
            return
        key = (datetime.now().date(), int(opens_at), self._channel_gen, then is not None and id(slots[idx + 1]))
        if getattr(self, "_opening_readied", None) == key:
            return
        self._opening_readied = key
        first = slots[idx + 1]
        gen = self._channel_gen

        def work() -> None:
            ready_at = time.monotonic() + max(0, opens_at - _now_secs() - (lead or self._OPENING_READY_SECS))
            while time.monotonic() < ready_at:
                if self._stop.wait(min(5.0, max(0.1, ready_at - time.monotonic()))):
                    return
                if self._channel_gen != gen:
                    return
            began = time.time()
            left = opens_at - _now_secs()
            try:
                import enrichment
                enrichment.set_turbo(False)
            except Exception:  # noqa: BLE001
                logger.debug("Opening: could not rest enrichment", exc_info=True)
            voice = False
            try:
                import continuity_tts
                import voiceover_config
                if (voiceover_config.load_voiceover_config().get("provider") or "kokoro") == "kokoro":
                    voice = continuity_tts.ready_for_opening(max(0, left))
            except Exception:  # noqa: BLE001
                logger.exception("Opening: could not load the voice")
            files = [p for p in (first.get("junction_adverts") or []) if p]
            files += [p for p in (first.get("media") or first.get("path"),) if p]
            awake = 0
            try:
                self._planned_switched_off(files)
                for p in files:
                    if self._stop.is_set():
                        return
                    try:
                        with open(p, "rb") as fh:
                            fh.read(65536)
                        duration_cache.get_duration(p)
                        awake += 1
                    except OSError as e:
                        logger.warning("Opening: %s cannot be read: %s", Path(p).name, e)
            except Exception:  # noqa: BLE001
                logger.exception("Opening: could not check the first files")
            logger.info("Opening at %02d:%02d made ready in %.0fs: %d of %d file(s) read, voice %s",
                        opens_at // 3600, (opens_at % 3600) // 60, time.time() - began,
                        awake, len(files), "loaded" if voice else "not loaded")
            if then is not None:
                then()

        threading.Thread(target=work, name="opening-ready", daemon=True).start()

    # How far past a slot's listed time a re-tune may land and still count as
    # STARTING that programme rather than joining it. Inside this, the junction
    # and its ident play as they would at any ordinary slot change; beyond it,
    # the programme is already under way and an ident announcing it would be a
    # lie. Deliberately small: a junction plays at the HEAD here rather than
    # being tail-attributed to the previous slot, so every second of it delays
    # the programme, and the case this exists for lands within a second or two
    # of the listed time anyway.
    _FRESH_START_GRACE_SECS = 30
    # One slack card is rendered this long and looped only if the gap is bigger
    # (rare — a single slot's slack is at most its own rounding + break-reserve
    # cushion, well under a minute). A fixed length keeps the render cached by
    # title so re-showing the same upcoming programme is instant, and avoids the
    # once-per-loop reload glitch a short-and-looped clip would cause.
    _SLACK_CARD_SECONDS = 60.0
    # A slack gap at least this long is filled with a proper advert run (an
    # "advertising routine") rather than a static continuity card sitting on
    # screen — see _fill_slack_to. Below it, the brief coming-up card covers it.
    _SLACK_ROUTINE_MIN_SECS = 90
    # A slack gap bigger than this almost certainly means a hole in the schedule
    # (not just a programme finishing a little early) — still filled + bounded,
    # but log-warned so it's visible rather than silently sat through.
    _SLACK_GAP_WARN_SECS = 900
    # No single advert run in a slack fill may exceed this — a break of ads is
    # capped here, then REAL content (a short programme, promo, or ident) breaks
    # it up before the next run. User: adverts never longer than 6 min at a
    # time, and never a test card, in a between-programmes gap.
    _SLACK_AD_RUN_MAX_SECS = 360

    # Most a gap-filling advert run will pad BETWEEN spots to soak up seconds no
    # advert can fill. Deliberately small: a beat of black between spots is
    # period-correct and unnoticeable, a long one is dead air. It exists so a
    # sliver never becomes an unscheduled station ident.
    _SPOT_SPACING_MAX_SECS = 3.0
    # ...and up to this much when 3s a beat still wouldn't absorb the leftover.
    # Every second spread between spots is a second the next programme does NOT
    # start early, so a slightly longer beat buys back schedule accuracy — the
    # operator's own trade (2026-08-03): "occasionally run to 4 seconds of
    # black, but preferably run to 3 max". A gap only reaches 4s when its
    # residue is big enough that 3s a beat leaves some over, which is why 3
    # stays the working figure and 4 is the exception rather than the rule.
    _SPOT_SPACING_HARD_MAX_SECS = 4.0
    # A sequence step flagged `possibility` (optional) is played only when at
    # least this much time remains before the junction boundary — otherwise it's
    # skipped. Lets a sequence carry "play this promo IF there's room" content.
    _POSSIBILITY_MIN_SECS = 30
    # Closedown: how often the sustained final step (the pre-encoded teletext
    # loop, the fallback path) is rebuilt so its pages/clock stay current
    # rather than freezing on the first build (see _sustain_step_to).
    _SUSTAIN_REFRESH_SECS = 900
    # Live-teletext closedown: how long each page is held before the next is
    # rendered and composited (see _sustain_teletext_live).
    _TELETEXT_PAGE_SECS = 8

    def _slack_evening_slides(self, slots: List[dict], idx: int) -> List[str]:
        """The NEW voiced multi-slide "coming up later this evening" line-up for
        a slack gap — the PRE-PRIMED slides only (built off the run loop by
        _prime_evening_promo_async), never a synchronous TTS build here (that
        froze playout black on 2026-07-12). Empty when nothing's primed or the
        window/gap guard says no, so the caller just carries on with adverts +
        a card. Consumes the primed set and stamps _last_evening_promo_at so the
        upcoming break doesn't replay the same round-up straight after."""
        try:
            rules = _load_advert_rules()
            if not rules.get("evening_promo_enabled", True):
                return []
            now = _now_secs()
            start = _slot_secs({"time": rules.get("evening_promo_start", "17:00")})
            end = _slot_secs({"time": rules.get("evening_promo_end", "21:30")})
            in_window = (start <= now < end) if start <= end else (now >= start or now < end)
            if not in_window:
                return []
            if time.time() - self._last_evening_promo_at < self._EVENING_PROMO_MIN_GAP_SECS:
                return []
            ep = getattr(self, "_evening_promo", None) or {"key": None, "files": []}
            files = [f for f in (ep.get("files") or []) if f and self._safe_exists(f)]
            if not files:
                return []
            self._evening_promo = {"key": None, "files": []}   # consume — show once
            self._last_evening_promo_at = time.time()
            logger.info("Slack fill: %d voiced evening slide(s)", len(files))
            return files
        except Exception:  # noqa: BLE001
            logger.exception("Slack evening line-up failed")
            return []

    # How long a poster lookup may take before the card is rendered without
    # one. Same reasoning as _ROOT_PROBE_TIMEOUT above: a warm lookup is
    # sub-millisecond, so this is only ever paid on a sick mount, and it runs
    # on a thread that has a junction waiting on it.
    _POSTER_TIMEOUT = 4.0

    def _thumbnail_for(self, source_path: Optional[str]) -> str:
        """The Library thumbnail for a programme file, for the coming-up card's
        poster — reuses schedule_builder's resolver. Empty string if none.

        BOUNDED, because this reaches the share the media lives on and runs on
        the junction BUILDER thread. The resolver calls Path.resolve() on the
        media path and then writes its metadata sidecar (metadata_store
        .ensure_thumbnail updates the sidecar even when the thumbnail already
        exists), and on a stalled CIFS/NFS mount either can block for as long
        as the mount's own timeouts — which is exactly the thing that must not
        get onto the playout path.

        2026-08-08 22:52: the mid-programme break in The China Syndrome sat
        here for 49s. The film is on a network share, which had
        already timed a stat out on that same file at 05:36 that morning. Step
        1/5 (break_end_card) never built, the junction was abandoned, and the
        whole break — adverts included — was lost. A card with no still is a
        far smaller thing than a break that never airs, so give up quickly and
        let the render carry on without it."""
        if not source_path:
            return ""
        # Already made: it is on the local disk, so the share is not involved.
        own, sibling = self._local_posters(source_path)
        if own:
            return own
        if source_path in self._poster_lookup_stalled:
            return sibling
        box: Dict[str, Any] = {}
        done = threading.Event()
        # Marked for as long as the lookup runs, so a slow one is never started
        # twice; cleared when it ends. It used to stay marked until a restart,
        # so a picture finished a second late was never shown (2026-12-09,
        # "POSTER" on every Game of Thrones break card).
        self._poster_lookup_stalled.add(source_path)

        def _lookup() -> None:
            try:
                os.stat(source_path)
                box["reached"] = True
                from playout.schedule_builder import _thumbnail_for
                box["thumb"] = _thumbnail_for(self._scanner, source_path) or ""
            except Exception:  # noqa: BLE001
                box["thumb"] = ""
            finally:
                self._poster_lookup_stalled.discard(source_path)
                done.set()

        # A DAEMON thread we are prepared to ABANDON. A stat blocked on a dead
        # mount cannot be cancelled or interrupted, so the only way not to
        # inherit the mount's own timeout is to walk away and leave the thread
        # to finish (or not) on its own. Daemon matters for the same reason a
        # concurrent.futures pool was wrong here: the executor joins its workers
        # at interpreter exit, so one abandoned lookup would have hung the
        # station's shutdown for as long as the share stayed dead.
        threading.Thread(target=_lookup, daemon=True, name="poster-lookup").start()
        if not done.wait(self._POSTER_TIMEOUT):
            if box.get("reached"):
                # The share answered; making the picture is just slow. Not a
                # reason to go reconnecting the NAS under a running programme.
                logger.info("Picture for '%s' is still being made — this card goes without "
                            "it, the next will have it", source_path)
            else:
                logger.warning("Poster lookup for '%s' timed out after %.0fs (stalled mount?) — "
                               "rendering the card without its own still",
                               source_path, self._POSTER_TIMEOUT)
                self._maybe_recover_mount(source_path)
            return sibling
        return box.get("thumb") or sibling

    def _local_posters(self, source_path: str) -> tuple:
        """(this file's picture, another episode's) from the local thumbnails
        folder, "" for either that isn't there. Never touches the share."""
        try:
            from thumbnails import THUMBNAIL_ROOT
            best = None
            for name, cfg in (getattr(self._scanner, "sources", None) or {}).items():
                root = str(cfg.get("path") or "").rstrip("/")
                if root and source_path.startswith(root + "/") and (best is None or len(root) > len(best[1])):
                    best = (name, root, str(cfg.get("type") or ""))
            if not best:
                return "", ""
            rel = Path(source_path[len(best[1]) + 1:])
            own = THUMBNAIL_ROOT / best[0] / rel.with_suffix(".jpg")
            if own.exists():
                return str(own), ""
            # Same show only: never from a folder that holds a mixture.
            import channels as _ch
            split = _ch.split_folders()
            show = [p for p in rel.parts[:-1] if p.strip().lower() not in split]
            if not show or not best[2].startswith("program") or not own.parent.is_dir():
                return "", ""
            for p in sorted(own.parent.glob("*.jpg")):
                if not re.search(r"\.(cand\d+|leader-\w+|tmp)$", p.stem):
                    return "", str(p)
        except Exception:  # noqa: BLE001 — a picture is never worth a break
            logger.debug("Local poster lookup failed", exc_info=True)
        return "", ""

    def _warm_poster(self, path: str, title: Optional[str] = None,
                     source_path: Optional[str] = None, breaks: int = 0) -> None:
        """Have a programme's picture, and the part cards that use it, made well
        before its first break. Made at the break itself, the first card kept
        the screen waiting 11s (2026-12-09 21:41)."""
        number = self._channel_number

        def _run() -> None:
            src = source_path or path
            if not self._thumbnail_for(src):
                time.sleep(20)          # still being made; the card wants it
            for part in range(1, min(int(breaks or 0), 8) + 1):
                for heading in (f"END OF PART {part}", f"PART {part + 1}"):
                    if self._stop.is_set() or self._channel_number != number:
                        return
                    self._break_card_file(heading, title, src)
        t = threading.Timer(60.0, _run)
        t.daemon = True
        t.start()

    # A "coming up next" card that hasn't been rendered before takes ~20-30s to
    # build on this Pi. While it builds, mpv sits idle — which the health
    # watchdog would otherwise mistake for a hung player and restart, blanking
    # the TV mid-render (the 23:10 incident). `_fill_rendering_since` flags that
    # window so the watchdog holds off, bounded by this grace so a render that
    # genuinely wedges still recovers. Generous because a junction sequence can
    # build SEVERAL continuity voice-overs back to back and a single kokoro TTS
    # run alone measured ~76s on this Pi — 50s tripped the watchdog mid-build.
    # A truly wedged build is still caught, now by the process-restart safety
    # net in _health_restart rather than this timer.
    _RENDER_GRACE_SECONDS = 240

    def _testcard_file(self) -> Optional[str]:
        """The cached 'Please Stand By' test card as a playable file — rendered
        once then instant. Used as an immediate on-screen holder while a nicer
        card renders, and as the slack fallback.

        Named for THIS channel, and only using a Producer template this channel
        actually owns. Both matter, and neither was true: a new channel showed
        the Channel A card (reported 2026-08-10). The generated bars burn the caption
        into the video and were cached in one shared file, so whichever channel
        rendered first named every other one; and the Producer template reached
        channel 2 through the ordinary shared-config fallback. Inheriting a
        setting is the point of that fallback, but a test card is station
        IDENTITY — another station's card is just the wrong picture.

        The name comes from the channel REGISTRY rather than station_identity,
        which resolves through the same fallback and would have answered "Channel A"
        for every channel that has not overridden its branding."""
        try:
            from playout.testcard import ensure_testcard
            name, owns_templates = None, True
            try:
                import channels
                chan = channels.get(self._channel_number)
                if chan:
                    name = chan.get("name")
                owns_templates = (channels.is_default(self._channel_number)
                                  or channels.owns("producer_templates.json",
                                                   self._channel_number))
            except Exception:  # noqa: BLE001 — fall back to the old behaviour
                pass
            m = ensure_testcard(_RENDER_CACHE_DIR, channel_name=name,
                                allow_custom=owns_templates)
            return self._manifest_to_file(m) if m else None
        except Exception:  # noqa: BLE001
            logger.exception("Test card render failed")
            return None

    def _junction_seq_assigned(self, moment: str) -> bool:
        """Whether a time-scheduled sequence is active right now for this
        junction `moment` (break / programme_junction / closedown)."""
        try:
            import saved_sequences
            return saved_sequences.sequence_for_moment(moment) is not None
        except Exception:  # noqa: BLE001
            return False

    def _clear_hold_playback_state(self) -> None:
        """Drop the holding clip's loop/pause so none of it leaks into the next
        real clip (a lingering loop-file would loop it; a leftover pause would
        freeze on black). keep-open goes back to the LAUNCH DEFAULT of yes, not
        no — see _mpv_args: "no" is what tore the audio device down at every
        clip boundary. With --keep-open-pause=no it can't freeze anything."""
        for prop, val in (("loop-file", "no"), ("keep-open", "yes"), ("pause", "no")):
            try:
                self.mpv.command("set_property", prop, val)
            except Exception:  # noqa: BLE001
                pass

    _holders: Dict[int, str] = {}       # {channel: its holder card, made}
    _holder_jobs: Dict[int, threading.Thread] = {}
    _HOLDER_WAIT_SECONDS = 1.5

    def _make_holder(self, wait: float = 0.0) -> Optional[str]:
        """This channel's designated holder card, if it is made or can be had in `wait` seconds.

        It is what covers a wait, so it must never be waited for itself. Drawn where it
        was needed, Nightwave's took 35 seconds of black (1 January 2027, 22:59). Made in
        the background instead, at each change of channel; what was made last is used
        while a card that has been changed since is drawn again."""
        number = getattr(self, "_channel_number", 0)
        job = self._holder_jobs.get(number)
        if job is None or not job.is_alive():
            def work():
                try:
                    import channels
                    import producer
                    with channels.scoped(number or None):
                        m = producer.render_for_context("holder", {}, _RENDER_CACHE_DIR)
                        f = self._manifest_to_file(m) if m else None
                    self._holders = {**self._holders, number: f}
                except Exception:  # noqa: BLE001 — a holder render must never sink the junction
                    logger.exception("Holder card render failed; falling back to a blank screen")
            job = threading.Thread(target=work, daemon=True, name="holder-card")
            self._holder_jobs = {**self._holder_jobs, number: job}
            job.start()
        if wait:
            job.join(wait)
        f = self._holders.get(number)
        return f if f and self._safe_exists(f) else None

    def _holder_file(self, moment: str, wait: float = _HOLDER_WAIT_SECONDS) -> Tuple[Optional[str], str]:
        """The holding picture shown while a junction sequence builds (and during
        any mid-sequence wait). Order of preference:
          1. the user's designated Producer 'holder' card (Producer → tick
             "Holder" on a template) — rendered once, then cached/instant;
          2. a BLANK screen.

        It used to fall back to a station ident, and that was wrong. A holder
        is shown when the station is not ready, and it can be on screen for a
        long time — 141s on 2026-08-05, and minutes on 04/08. An ident is not a
        neutral picture: it announces a change of programme, so looping one
        says something untrue, repeatedly, and reads as a fault. Black says
        nothing, which is the honest thing to say while nothing is ready.
        Operator's rule, 2026-08-05.

        A station that wants something there designs it: tick "Holder" on a
        Producer template and it takes precedence over the blank.

        The blank is a real clip with a SILENT AUDIO TRACK, not an absence of
        one — mpv closes the ALSA device on a stream with no audio, and the TV
        then loses the first second or two of whatever plays next while it
        re-acquires HDMI lock (the advert-silence fault of 2026-08-04).

        Closedown keeps the test card: that is a sign-off, the one place a test
        card belongs, and it is the same picture the closedown sequence is
        about to show anyway — going black first would be a step backwards.

        Returns (file, description) so the caller can say what went up.
        """
        f = self._make_holder(wait)
        if f:
            return f, "designated Producer holder card"
        if moment != "closedown":
            # Ten seconds is plenty: the caller loops it, and a longer clip is
            # only a bigger file to seek around in.
            f = _ensure_blackout_clip(10.0)
            if f:
                return f, "a blank screen"
            logger.warning("Junction holder for '%s': could not build the blank screen — "
                           "falling back to the test card", moment)
        f = self._testcard_file()
        if f:
            if moment == "closedown":
                # The ONE moment where a test card is the correct holder — the
                # overnight sign-off is exactly where a test card belongs, so the
                # warning below (which says so itself) contradicts itself here.
                # It fired twice on 2026-07-29 for a closedown that should never
                # have been running at all (see _fill_slack_to's overrun-cover
                # check); with that fixed, the remaining signal worth having is
                # how long the card sits there, because a long hold means the
                # sign-off SEQUENCE is slow to build (the teletext-loop encode
                # took from 00:39:12 to 00:54:03) and the viewer just sees a
                # static card for the whole of it.
                logger.info("Junction holder for 'closedown': the test card (no Producer 'holder' "
                            "template is tagged) — correct for a sign-off, but it stays on screen "
                            "until the closedown sequence has finished building.")
                return f, "test card"
            logger.warning("Junction holder for '%s' fell through to the TEST CARD — no Producer "
                           "'holder' template is tagged AND the blank screen could not be built "
                           "(check graphics/ is writable). A test card should never be on air "
                           "outside closedown; this is the source of any test-card glimpse at "
                           "this junction.", moment)
            return f, "TEST CARD (fallback)"
        logger.warning("Junction holder for '%s': nothing available to hold on at all "
                       "(no holder card, no ident, no test card) — screen may go black", moment)
        return None, "nothing"

    def _reset_junction_holder(self) -> None:
        """Forget the holding picture the LAST junction settled on, so the next
        junction picks its own. Called once at the start of each junction — see
        _sticky_holder_file for why the pick has to be sticky within one."""
        self._holder_pick = None

    def _sticky_holder_file(self, moment: str):
        """_holder_file, but the SAME picture for the whole of ONE junction.

        This mattered more than it does now. _holder_file used to pick a RANDOM
        station ident on every call, and the junction play loop calls it once
        per build-wait (plus _play_prebuilt_tail for the closing step), so a
        junction that waited three times showed three DIFFERENT idents, each
        looped for the length of its own wait — the "played two different ident
        files several times over" report of 2026-07-29 (09:55:32
        ETV-Version2-1987 through a 40s wait, then 09:56:26 ETV-Version1-1987
        through a 27s wait).

        The holder is now a blank screen, or one designated card, so there is
        nothing random left to flicker between. Kept anyway: it costs one
        attribute, it keeps the guarantee explicit rather than incidental to
        whatever _holder_file happens to return, and a future holder that DOES
        vary (a rotating set of caption cards, say) would reintroduce exactly
        the old fault without it."""
        pick = self._holder_pick
        if pick and pick[0] == moment and pick[1] and self._safe_exists(pick[1]):
            return pick[1], pick[2]
        f, what = self._holder_file(moment)
        # (A blank shown only until the card is made is not kept to.)
        making = self._holder_jobs.get(getattr(self, "_channel_number", 0))
        self._holder_pick = (moment, f, what) if f and not (
            "blank" in what and making is not None and making.is_alive()) else None
        return f, what

    def _ensure_junction_holder(self, moment: str, reason: str = "waiting for the next step to build") -> None:
        """Put a looping holding picture up while the play loop waits for the
        background builder to finish the next step, so a mid-sequence wait never
        shows black. Uses the designated holder card (see _holder_file).

        NOTE the holder loops (`loop-file inf`) — a 10s ident held over a
        90s build replays itself nine times, with nothing in the log to say
        so. That is exactly what the ident-repeating reports were, so each
        load is now logged with the reason (rate-limited to one line per
        wait rather than one per poll)."""
        try:
            if self._stop.is_set() or self._hold_files is not None:
                return
            already = bool(self._holder_pick)
            holder, what = self._sticky_holder_file(moment)
            if holder:
                # Already ON SCREEN and looping? Leave it exactly where it is.
                # loadfile() RESTARTS a clip from frame 0, so re-asserting the
                # holder at every build-wait made ONE looping ident read on air
                # as another ident STARTING. That is what "three ETV idents in a
                # row" (2026-07-29 22:59) actually was: the holder went up at
                # 22:59:29, a bumper played over it, and the next wait re-loaded
                # the SAME ident at 22:59:33 — restarting it — after which it
                # looped for the 25s the closing card took to build. Sticky
                # picks (see _sticky_holder_file) stopped the channel flicking
                # between DIFFERENT idents; this stops it restarting the SAME
                # one. Only the loop flag is re-asserted, so a holder that
                # somehow lost it still can't EOF to black.
                if self.mpv.get("path") == holder:
                    self.mpv.command("set_property", "loop-file", "inf")
                    return
                now = time.time()
                if now - self._holder_logged_at > 5.0:
                    logger.info("Junction '%s': holding on %s (looped)%s — %s", moment, what,
                                " AGAIN (same picture as this junction's earlier wait)"
                                if already else "", reason)
                    self._log_step_air(holder, {"type": "ident", "title": f"Holding: {what}"},
                                       now, "holding (" + reason + ")", finished=False)
                self._holder_logged_at = now
                self.mpv.loadfile(holder)
                self.mpv.command("set_property", "loop-file", "inf")
        except Exception:  # noqa: BLE001
            logger.exception("Junction holder refresh failed")

    # How far an advert may run past the end of its break to finish. Each
    # changeover costs about half a second that the break's sums leave out, so
    # the LAST spot of a full break met the boundary with a few seconds to go
    # and was chopped (2026-12-09 15:32, Terry's, 4.3s early) - with 12s of
    # slack fill straight after it.
    _ADVERT_FINISH_GRACE_SECS = 6

    def _advert_boundary(self, f: str, boundary: int) -> Optional[int]:
        """The boundary to play advert `f` against: moved by up to the grace if
        that lets it finish, None if it can't finish even so (better not to
        start it than to show part of it)."""
        secs = duration_cache.get_duration(f, probe=False) or 0.0
        if secs <= 0:
            return boundary
        over = _now_secs() + secs + 1.0 - boundary
        if over <= 0:
            return boundary
        if over > self._ADVERT_FINISH_GRACE_SECS + 1:
            logger.info("Advert %s (%.0fs) can't finish in the %ds left - not starting it",
                        Path(f).name, secs, boundary - _now_secs())
            return None
        return boundary + int(over) + 1

    def _play_seq_part(self, f: str, hold: Any, step: dict, boundary: int,
                       live_teletext: bool = False, moment: Optional[str] = None) -> bool:
        """Play one built sequence part (clip + its step semantics). Returns
        False if playout was interrupted (stop / Control Desk hold / boundary)
        so the caller can bail out of the sequence.

        `live_teletext` opts a teletext step into the live overlay instead of
        its pre-encoded page clips — the sign-off only, see
        _play_teletext_step_live."""
        if self._stop.is_set() or self._hold_files is not None or _now_secs() >= boundary:
            return False
        typ = step.get("type")
        context = {"programme_junction": "junction", "break": "break",
                   "closedown": "closedown"}.get(moment or "", moment or "junction")
        if typ == "teletext" and live_teletext and step is self._seq_step_toured_live:
            # Another page of a step the live tour has already shown: nothing
            # goes out, so nothing is logged. Logging all 37 took half a minute
            # with the screen empty, every night (to 26 December 2026).
            return True
        try:
            from playout import clock_reel
            out = clock_reel.seconds_out(f)
        except Exception:  # noqa: BLE001
            out = 0.0
        if out > self._CLOCK_MAX_OUT_SECS:
            logger.warning("Leaving out the clock: it would show a time %.0fs out", out)
            return True
        started = time.time()
        if typ == "fade":
            self._play_fade(step.get("seconds"), boundary)
        elif typ == "standby":
            self._play_standby(step, f, boundary, hold)
            self._log_step_air(f, step, started, context)
        elif typ == "teletext" and live_teletext and self._play_teletext_step_live(step, boundary):
            self._log_step_air(f, step, started, context)   # the live overlay served the step's whole hold
        else:
            if typ == "advert_break" and hold is None:
                fitted = self._advert_boundary(f, boundary)
                if fitted is None:
                    return True
                boundary = fitted
            # A teletext step keeps cycling its pages for the hold (loop) rather
            # than freezing on one page like a card.
            if typ == "bumper" and moment == "break":
                from playout.advert_planner import bumper_gain
                self.mpv.next_gain = bumper_gain()
                try:
                    self._play_step_clip(f, boundary, hold)
                finally:
                    self.mpv.next_gain = 0.0        # it was for this clip and no other
            else:
                self._play_step_clip(f, boundary, hold, loop_held=(typ == "teletext"))
            if typ == "advert_break":
                self._note_spot(f)
            self._log_step_air(f, step, started, context)
        return True

    def _play_teletext_step_live(self, step: dict, boundary: int) -> bool:
        """Serve a whole teletext step with the LIVE overlay — pages rendered
        fresh over ONE looping music track — instead of its pre-encoded page
        clips. True if it ran (and consumed the step's hold).

        A teletext step expands to one clip per page, and every one of those
        parts carries the same step dict, so this is called once per page. Only
        the FIRST call tours; the rest see the marker and report the step as
        already served, which is what collapses twelve parts into one unbroken
        tour. The clips stay built and are still the fallback when there's no
        music to carry the overlay (_sustain_teletext_live returns False).

        Why it is worth the detour: the pre-encoded route bakes the backing
        music into each 30s page clip, so it restarts at every page, and the
        step's hold applies per clip — live 2026-08-06, page 301 held for its
        full 7200s with the music restarting every 30 seconds ("stuck on the
        first news item... the music stops and restarts")."""
        if step is self._seq_step_toured_live:
            return True
        try:
            h = float(step.get("hold") or 0)
        except (TypeError, ValueError):
            h = 0.0
        # hold 0/absent means "to the junction boundary", as everywhere else.
        target = boundary if h <= 0 else min(boundary, _now_secs() + int(h))
        if not self._sustain_teletext_live(step, target):
            return False
        self._seq_step_toured_live = step
        return True

    def _build_sequence_parts(self, steps: List[dict]) -> List[Tuple[str, Any, dict]]:
        """Synchronously build every step into (file, hold, step) parts — used by
        the closedown path (loop=True), which needs the whole list up front to
        sustain the final step. Play-once junctions build in the background (see
        _play_junction_sequence) so cheap clips can cover the slow builds."""
        parts: List[Tuple[str, Any, dict]] = []
        for step in steps:
            # Stop early if a Control Desk hold / stop has arrived — the caller
            # has bailed to play the override, so building the rest is wasted work.
            if self._stop.is_set() or self._hold_files is not None:
                break
            hold = step.get("hold")
            try:
                files = list(self._build_sequence_step(step))
            except Exception:  # noqa: BLE001
                logger.exception("Junction sequence step failed: %r", step)
                files = []
            # A step that expands into SEVERAL clips (a teletext carousel builds
            # one per page) has to share its hold between them. Giving each the
            # whole of it meant the closedown's 7200s teletext step held page
            # 301 for two hours and would have taken a day to reach page 312 —
            # so the standby step after it never ran at all (live 2026-08-06).
            if len(files) > 1 and isinstance(hold, (int, float)) \
                    and not isinstance(hold, bool) and hold > 0:
                hold = hold / len(files)
            for f in files:
                parts.append((f, hold, step))
            self._fill_rendering_since = time.time()   # progress — extend the grace
        return parts

    # Step types that act as the junction's closing "and now, the programme"
    # announcement — the ident / promo card that must be the LAST thing on
    # screen before the programme starts.
    # A clock too (2026-12-13): a sequence can now END on one ("ident OR
    # clock"), and as a body step it aired before the slack fill, leaving
    # filler between the clock and the programme it had just announced.
    _JUNCTION_TAIL_TYPES = ("card", "promo", "ident_vo", "ident", "producer", "clock")

    def _split_junction_tail(self, steps: List[dict]) -> tuple:
        """(body, tail) — `tail` is the trailing run of closing ident/card steps
        (see _JUNCTION_TAIL_TYPES), `body` everything before it. Either can be
        empty. Used to keep the ident last even when the gap needs extra
        filling: a sequence whose ad break can't stretch to the boundary used
        to play its ident and THEN drop back into more adverts to fill the
        remaining minutes (reported live 2026-07-26: "played 2 feature cards,
        and then the ident and voice over - and then went straight back into
        adverts"), which reads as a mistake on air."""
        cut = len(steps)
        while cut > 0 and steps[cut - 1].get("type") in self._JUNCTION_TAIL_TYPES:
            cut -= 1
        return steps[:cut], steps[cut:]

    def _junction_already_aired_for(self, start_secs: int) -> bool:
        """True when the programme_junction introducing the programme that starts
        at `start_secs` TODAY has already been put to air. See
        self._junction_aired_for for the hold/resume/re-tune path that made the
        same junction (and the same pre-resolved advert list) run twice."""
        mark = self._junction_aired_for
        return bool(mark and mark == (datetime.now().strftime("%Y-%m-%d"), int(start_secs)))

    def _mark_junction_aired_for(self, start_secs: int) -> None:
        """Record that the junction into the programme starting at `start_secs`
        has been handed to air. Set BEFORE the junction plays, so a Control Desk
        hold that cuts it short (and resumes it via _pending_junction) still
        counts as aired — resuming the remainder is right, replaying the whole
        thing is not."""
        self._junction_aired_for = (datetime.now().strftime("%Y-%m-%d"), int(start_secs))

    def _play_programme_junction(self, boundary: int, slots: List[dict], idx: int,
                                 pre_resolved_adverts: Optional[List[str]] = None) -> bool:
        """The programme_junction sequence, arranged so its closing ident/card is
        genuinely the last thing before the programme.

        Plays the sequence BODY (fade / bumper / ad break / coming-up) against a
        boundary held back by the closing ident's own length, fills whatever gap
        is still left with the normal capped-ad-run + real-content routine
        (_fill_slack_to), and only then plays the closing ident, landing on the
        programme's start time.

        Falls back to the plain whole-sequence play when there's no closing
        ident to defer, when the sequence would fill the gap on its own anyway,
        or on any error — so this can only ever improve on the old ordering,
        never break a junction that was already fine."""
        # Name the programme this junction hands over to, for the whole of it —
        # every path below, split or not, builds cards/idents whose default
        # voice-over must announce the INCOMING programme (see
        # _card_with_default_vo) and can then reuse the already-primed,
        # already-TTS-cached line for it.
        # NB cleaned, to match the key _prime_ident_vo_async stores (it primes
        # off _next_programme_title, which cleans) — otherwise the primed,
        # already-TTS-cached line is never recognised and the card pays a cold
        # synth even though the audio is sitting in cache/tts.
        try:
            from title_utils import clean_title
            nxt_slot = slots[idx + 1] if 0 <= idx + 1 < len(slots) else None
            self._junction_next_title = clean_title((nxt_slot or {}).get("title"))
            self._note_next_programme(slots, idx)
        except Exception:  # noqa: BLE001
            self._junction_next_title = None
        try:
            try:
                plan = self._filler_plan(boundary, slots, idx, pre_resolved_adverts)
            except Exception:  # noqa: BLE001 — without a plan, the junction as before
                logger.exception("Filler programme plan failed")
                plan = None
            if plan:
                return self._junction_with_filler(boundary, slots, idx, pre_resolved_adverts, plan)
            return self._play_programme_junction_inner(boundary, slots, idx, pre_resolved_adverts)
        finally:
            self._junction_next_title = None

    # A filler programme is a PROGRAMME (operator, 2026-12-13): the junction
    # template runs in full and hands over to it, it airs, and then the junction
    # into the scheduled programme runs as normal — or, if there is not room for
    # a break, just the ident. Below this much spare time nothing is gained.
    _FILLER_JUNCTION_ADS_GUESS = 180.0    # a live-drawn break, for planning
    _FILLER_MIN_BREAK_SECS = 60.0         # adverts worth a second break at all

    def _junction_steps_secs(self) -> float:
        """Rough running time of the junction template, its advert break left
        out (that is sized separately)."""
        import saved_sequences
        seq = saved_sequences.sequence_for_moment("programme_junction") or {}
        steps = self._with_bumper_roles(list(seq.get("steps") or []))
        return sum(self._estimate_seq_step_seconds(s) for s in steps)

    def _ident_secs_guess(self) -> float:
        f = self._ident_file()
        return float((duration_cache.get_duration(f) if f else None) or 12.0) + 2.0

    def _filler_plan(self, boundary: int, slots: List[dict], idx: int,
                     pre_resolved_adverts: Optional[List[str]]) -> Optional[dict]:
        """Whether this junction's gap is big enough for a filler programme,
        and which: {path, secs, second} where `second` is "junction" when a
        normal break still fits after it, else "ident". None = no filler — the
        spare time becomes adverts added to the break, as before."""
        room = boundary - _now_secs()
        steps = self._junction_steps_secs()
        nxt_slot = slots[idx + 1] if 0 <= idx + 1 < len(slots) else None
        import promo_reels
        room -= promo_reels.seconds(nxt_slot)       # booked for the evening's reel
        booked = self._booked_spots(pre_resolved_adverts, nxt_slot, room)
        first = steps + (self._spots_seconds(booked) if booked
                         else self._FILLER_JUNCTION_ADS_GUESS if booked is None else 0.0)
        second = steps + self._FILLER_JUNCTION_ADS_GUESS
        for kind, after in (("junction", second), ("ident", self._ident_secs_guess())):
            if kind == "junction" and room - first - after < self._FILLER_SECOND_BREAK_SECS:
                continue
            p, secs = self._slack_programme_for(room - first - after)
            if p and kind == "junction" and secs < self._FILLER_SECOND_BREAK_SECS:
                kind = "ident"
            if p:
                return {"path": p, "secs": secs, "second": kind}
        # Nearly: a short programme is worth more than the information films
        # booked into the break, so they give it their time.
        less = [s for s in booked or [] if not self._pifs_among([s])]
        if booked and len(less) < len(booked):
            p, secs = self._slack_programme_for(
                room - steps - self._spots_seconds(less) - self._ident_secs_guess())
            if p:
                return {"path": p, "secs": secs, "second": "ident", "no_pifs": True}
        return None

    def _junction_with_filler(self, boundary: int, slots: List[dict], idx: int,
                              pre_resolved_adverts: Optional[List[str]], plan: dict) -> bool:
        """Junction -> filler programme -> junction (or ident) -> the programme."""
        from title_utils import clean_title
        path, secs = plan["path"], float(plan["secs"])
        incoming = self._junction_next_title
        after = (self._junction_steps_secs() + self._FILLER_JUNCTION_ADS_GUESS
                 if plan["second"] == "junction" else self._ident_secs_guess())
        filler_at = int(boundary - secs - after)
        try:
            from subtitle_fetch import _guess_title
            ftitle = clean_title(_guess_title(path)) or Path(path).stem
        except Exception:  # noqa: BLE001
            ftitle = Path(path).stem
        logger.info("Filler programme '%s' (%.1f min) as a programme of its own: junction to "
                    "%02d:%02d:%02d, then it, then %s into '%s'",
                    ftitle, secs / 60, (filler_at // 3600) % 24, (filler_at % 3600) // 60,
                    filler_at % 60, "a junction" if plan["second"] == "junction" else "the ident",
                    incoming)
        # The first junction announces the FILLER (its ident's voice-over, a
        # clock's line); everything about it is otherwise the template as set.
        self._junction_next_title = ftitle
        self._junction_no_pifs = bool(plan.get("no_pifs"))
        try:
            played = self._play_programme_junction_inner(filler_at, slots, idx, pre_resolved_adverts,
                                                         no_filler=True)
        finally:
            self._junction_no_pifs = False
        if self._pending_junction is not None or self._hold_files is not None or self._stop.is_set():
            return played
        self._air_slack_programme(path, boundary)
        if self._hold_files is not None or self._stop.is_set():
            return True
        self._junction_next_title = incoming
        self._current_programme = None
        left = boundary - _now_secs()
        if (plan["second"] == "junction"
                and left >= self._junction_steps_secs() + self._FILLER_MIN_BREAK_SECS):
            # A normal break: adverts drawn live (the booked ones aired in the
            # first junction), then the template to the programme.
            self._closing_ident_aired = False
            self._filler_carry_spots = set(self._junction_spots_aired)
            self._play_programme_junction_inner(boundary, slots, idx, None, no_filler=True,
                                                draw_live=True)
            return True
        ident = None
        if incoming and self._vo.get("title") and clean_title(self._vo.get("title")) == incoming:
            ident = self._vo.get("path")
        ident = ident or self._ident_file()
        if ident and left > 2:
            logger.info("Filler programme over with %ds to go — just the ident into '%s'",
                        left, incoming)
            self._play_slot([ident], 0, boundary, overrun_seconds=self._closing_overrun_secs())
            self._closing_ident_aired = True
        return True

    def _with_promo_reel(self, body: List[dict], slots: List[dict], idx: int) -> List[dict]:
        """The junction's body with the evening's promo reel in it, when one is
        booked before the next programme and is made and still true: after the
        break and the bumper that closes it, in place of the plain "coming up"
        cards, which would list the same evening again."""
        try:
            import promo_reels
            f = promo_reels.ready_for(self._channel_number, slots, idx + 1)
        except Exception:  # noqa: BLE001 - never lose a junction to its promo
            logger.exception("Promo reel check failed")
            f = None
        if not f:
            return body
        at = max([i + 1 for i, s in enumerate(body) if s.get("type") == "advert_break"
                  or s.get("bumper_role") == "close"] or [0])
        # Optional, so a junction running late drops it rather than the ident.
        reel = {"type": "promo_reel", "path": f, "possibility": True}
        return body[:at] + [reel] + [s for s in body[at:] if s.get("type") != "coming_up"]

    def _play_programme_junction_inner(self, boundary: int, slots: List[dict], idx: int,
                                       pre_resolved_adverts: Optional[List[str]] = None,
                                       no_filler: bool = False, draw_live: bool = False) -> bool:
        """The body of _play_programme_junction — see its docstring.

        `no_filler`: either half of a junction around a filler programme (see
        _junction_with_filler) — any spare time is adverts added to the break,
        never another programme. `draw_live`: its adverts are drawn on the
        spot — the second half, whose booked adverts went in the first."""
        # For a clock card's reel (_clock_reel_clip): when the closing steps land.
        try:
            midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            self._junction_boundary_epoch = midnight.timestamp() + boundary
            if self._junction_boundary_epoch < time.time() - 3600:
                self._junction_boundary_epoch += 86400
        except Exception:  # noqa: BLE001
            self._junction_boundary_epoch = None
        # One holding picture for the whole of this junction (body waits, slack
        # fill and the closing step's wait alike) — see _sticky_holder_file.
        self._reset_junction_holder()
        try:
            import saved_sequences
            seq = saved_sequences.sequence_for_moment("programme_junction")
            steps = (seq or {}).get("steps") or []
            steps = self._apply_weather_rotation(steps, seq, "programme_junction", boundary)
            steps = self._with_bumper_roles(steps)
            body, tail = self._split_junction_tail(steps)
            # Once: with a filler programme in the gap there are two junctions,
            # and the first is the one that always happens.
            if body and tail and not draw_live:
                body = self._with_promo_reel(body, slots, idx)
        except Exception:  # noqa: BLE001
            logger.exception("Junction tail split failed — playing the sequence as-is")
            body, tail = [], []
        self._junction_spots = 0
        self._junction_spots_aired = set()
        if draw_live:
            pre_resolved_adverts = None
            # ...and none of the first half's adverts again, booked or drawn.
            self._junction_spots_aired |= set(getattr(self, "_filler_carry_spots", None) or ())
        else:
            pre_resolved_adverts = self._booked_spots(
                pre_resolved_adverts, slots[idx + 1] if 0 <= idx + 1 < len(slots) else None,
                boundary - _now_secs() - sum(self._estimate_seq_step_seconds(s) for s in tail))
            if pre_resolved_adverts and getattr(self, "_junction_no_pifs", False):
                pre_resolved_adverts = [p for p in pre_resolved_adverts if not self._pifs_among([p])]
        if not body or not tail:
            # Nothing to reorder (no closing ident, or nothing but idents).
            played = self._play_junction_sequence("programme_junction", boundary, loop=False,
                                                  pre_resolved_adverts=pre_resolved_adverts)
            # The sequence ends on its own closing card/ident, so the same rule
            # applies: nothing goes between it and the programme.
            self._closing_ident_aired = bool(played) and bool(tail)
            return played
        tail_secs = sum(self._estimate_seq_step_seconds(s) for s in tail)
        body_secs = sum(self._estimate_seq_step_seconds(s) for s in body)
        room = max(0.0, boundary - _now_secs())
        # Only worth splitting when the sequence genuinely CAN'T reach the
        # boundary on its own — otherwise the old single pass is both simpler
        # and exactly right (and a split would insert a pointless fill step).
        # (With a promo reel, always split: only this path knows about it.)
        reel = any(s.get("type") == "promo_reel" for s in body)
        if not reel and body_secs + tail_secs >= room - self._SLACK_FILL_MIN_SECS:
            played = self._play_junction_sequence("programme_junction", boundary, loop=False,
                                                  pre_resolved_adverts=pre_resolved_adverts)
            self._closing_ident_aired = bool(played)
            return played
        tail_start = int(boundary - tail_secs)
        seq_name = (seq or {}).get("name")
        logger.info("Junction split to keep the ident last: body -> %ds, fill, then %d closing "
                    "step(s) (%.0fs) to %ds (now %ds, %ds of room)",
                    tail_start, len(tail), tail_secs, boundary, _now_secs(), int(room))
        # Build the CLOSING step(s) NOW, on a background thread, while the body
        # and the slack fill play out — the single most important fix here.
        #
        # tail_secs only budgets how long the closing card takes to PLAY (10s
        # for a card). Its BUILD — a producer render, a TTS synth for the
        # spoken line, an ffmpeg mux — was not started until tail_start, i.e.
        # those same 10 seconds. A cold Kokoro synth is 40-90s, so the build
        # reliably finished PAST the boundary; _run_junction_steps then threw
        # the whole tail away ("produced nothing playable") and the programme
        # started up to 70s late, while the junction holder (a station ident,
        # looped with loop-file inf) sat on screen replaying itself over and
        # over for the whole build. That is the "the ident played several
        # times over in succession" reported for 2026-07-27 — it happened four
        # times that afternoon/evening (15:58, 17:53, 21:23, 22:22). Starting
        # the build at the split gives it the body + the fill (minutes, not
        # seconds) to finish in.
        tail_box: Dict[str, Any] = {}
        tail_done = threading.Event()

        tail_incoming_title = self._junction_next_title

        def _build_tail() -> None:
            # Same reason as the step builder's stamp in _run_junction_steps:
            # this thread builds the closing ident/card and must name the
            # programme THIS junction is handing over to, whatever the wall
            # clock has moved on to by the time the build lands.
            self._junction_build_local.title = tail_incoming_title
            t0 = time.time()
            try:
                # On-air priority, due when the tail is: a closing line that
                # can't be voiced by then airs as a silent ident/card instead
                # of leaving the holder on screen. See _voiceover_due_by.
                with self._voiceover_due_by(tail_start - self._TAIL_VO_MUX_MARGIN_SECS):
                    tail_box["parts"] = self._build_sequence_parts(tail)
            except Exception:  # noqa: BLE001
                logger.exception("Junction closing-step pre-build failed")
                tail_box["parts"] = []
            finally:
                # _build_sequence_parts extends the watchdog's render grace per
                # step but never clears it; the body builder clears it in its
                # own finally, so whichever of the two finishes LAST has to put
                # it back or the grace would stay latched on for ever and the
                # playback watchdog could never fire again. (The body builder
                # re-sets it after every step, so clearing here while it is
                # still going costs at most one step's worth of grace.)
                self._fill_rendering_since = None
                tail_box["secs"] = time.time() - t0
                tail_done.set()

        threading.Thread(target=_build_tail, daemon=True, name="junction-tail-build").start()
        # Split the body AGAIN, at the end of its advert break: the slack fill
        # (itself mostly capped ad runs) belongs inside the break, not after
        # the promos. Live 2026-11-10 23:30, out of Better Call Saul: the
        # booked break aired (Oxo…Esso), then the two on-tomorrow promos, then
        # the 83s fill put FOUR MORE adverts (Del Monte…) to air before the
        # weather cards — operator: "the adverts should be together, promo
        # cards, weather then ident". So: pre (fade/bumper/break) -> fill ->
        # mid (end-of-break bumper, coming-up, promos) -> tail (cards/ident).
        # A sequence with no advert_break keeps the old shape (body, fill,
        # tail) — with no break to join, the fill has nowhere better to be.
        break_cut = 0
        for _i, _s in enumerate(body):
            if _s.get("type") == "advert_break":
                break_cut = _i + 1
        # The bumper that CLOSES the break belongs to the break. It used to fall
        # into `mid`, which airs after the slack fill, so on air the adverts
        # ended, a filler ran, and then the end-of-break bumper came up looking
        # like a second break starting (live 2026-12-11 18:27, Channel A: Datapost,
        # a 65s filler, then the break bumper again, then Coming up). Anything
        # tied to the ident (Channel B's clock, the promo cards) stays in mid.
        ads_end = break_cut
        while break_cut:
            j = break_cut
            while j < len(body) and body[j].get("type") == "fade":
                j += 1
            if j < len(body) and body[j].get("bumper_role") == "close":
                break_cut = j + 1
            else:
                break
        pre, mid_all = (body[:break_cut], body[break_cut:]) if break_cut else (body, [])
        # The break's own closing bumper (and fades before it), when it has one.
        # Extra adverts for the gap are BOLTED ON to the break, before this, so
        # the sequence airs exactly as set — each bumper once, in its place.
        # They used to run after it, which read as the bumper starting a second
        # break (live 2026-12-13 19:20:58 on Channel A: the closing bumper, then 8
        # minutes more adverts). A filler programme goes after the bumper.
        closing = pre[ads_end:] if break_cut > ads_end else []
        if closing:
            pre = pre[:ads_end]
        closing_secs = sum(self._estimate_seq_step_seconds(s) for s in closing)
        # Booked adverts first; the promos get what they leave.
        mid = self._fit_optional(mid_all, tail_start - _now_secs()
                                 - sum(self._estimate_seq_step_seconds(s) for s in pre)
                                 - closing_secs
                                 - self._spots_seconds(pre_resolved_adverts))
        mid_secs = sum(self._estimate_seq_step_seconds(s) for s in mid)
        played_body = self._run_junction_steps("programme_junction", pre,
                                               int(tail_start - mid_secs - closing_secs),
                                               seq_name=seq_name,
                                               pre_resolved_adverts=pre_resolved_adverts)
        # A Control Desk hold mid-body stashed its own resume state; don't then
        # bolt the closing ident on top of a junction that's been suspended.
        if self._pending_junction is not None or self._hold_files is not None or self._stop.is_set():
            return played_body
        # `tail_start` came off _estimate_seq_step_seconds, which is deliberately
        # GENEROUS — a `card` step is budgeted at _MAX_HELD_CLIP_SECS whatever it
        # actually turns out to be. This station's closing pair of cards is
        # budgeted 30s and runs 12, so the tail finished 18s SHORT of the
        # boundary at every junction, and the run loop's own fill then put a
        # continuity holding card to air in those 18s — directly after the ident
        # announcing the programme it was delaying (live 2026-08-03: 16:29:42,
        # 15:49:42, 14:09:42, 10:19:42, all the same 18s). The build has been
        # running since the split, so by now we usually know the parts' REAL
        # length: re-time the tail to land ON the boundary and hand the
        # difference to the fill BEFORE the ident, where filling belongs, as ONE
        # window rather than two (an advert that fits 48s fits neither 30 nor 18).
        tail_target = self._retimed_tail_start(tail_box, tail_done, boundary, tail_start, seq_name)
        # Look again now the adverts are done: a promo may have been finished
        # meanwhile, or there may be less room than planned.
        mid = self._fit_optional(mid_all, tail_target - _now_secs() - closing_secs)
        mid_secs = sum(self._estimate_seq_step_seconds(s) for s in mid)
        self._prebuild_mid_clock(mid, int(tail_target - mid_secs))
        if break_cut:
            # The sequence has an advert break: every extra advert joins it,
            # straight after its own spots (and before its closing bumper, if
            # it has one). Nothing else in the junction moves.
            fill_to = int(tail_target - mid_secs - closing_secs)
            prog, prog_secs = ((None, 0.0) if no_filler
                               else self._slack_programme_for(fill_to - _now_secs()))
            # Adverts to the break's end, less the filler programme's length.
            self._fill_slack_to(int(fill_to - prog_secs), slots, idx, adverts_only=True)
            if self._hold_files is not None or self._stop.is_set():
                return played_body
            if closing:
                played_close = self._run_junction_steps("programme_junction", closing,
                                                        int(tail_target - mid_secs - prog_secs),
                                                        seq_name=seq_name)
                played_body = played_body or played_close
            if self._pending_junction is not None or self._hold_files is not None or self._stop.is_set():
                return played_body
            if prog:
                self._air_slack_programme(prog, int(tail_target - mid_secs))
        else:
            # No advert break in this sequence, so nowhere an advert belongs:
            # the gap gets a programme or promos, never adverts.
            self._fill_slack_to(int(tail_target - mid_secs), slots, idx, no_adverts=True)
        if self._hold_files is not None or self._stop.is_set():
            return played_body
        if mid:
            # The rest of the body (end-of-break bumper, coming-up, promos),
            # aimed at the tail's start. mid_secs is a GENEROUS estimate, so
            # these usually finish a little early; the junction holder covers
            # the residue — a station picture between the promos and the
            # weather reads as continuity, where another stray advert run
            # there is exactly what the operator reported as wrong.
            played_mid = self._run_junction_steps("programme_junction", mid, tail_target,
                                                  seq_name=seq_name)
            played_body = played_body or played_mid
            if self._pending_junction is not None or self._hold_files is not None or self._stop.is_set():
                return played_body
        else:
            # Second look, for the build that only landed while that fill ran.
            # Only in the no-break shape: with promos already aired, topping
            # the gap up with adverts would re-create the misorder this split
            # exists to prevent.
            retimed = self._retimed_tail_start(tail_box, tail_done, boundary, tail_target, seq_name)
            if retimed > tail_target and not break_cut:
                self._fill_slack_to(retimed, slots, idx, no_adverts=True)
                if self._hold_files is not None or self._stop.is_set():
                    return played_body
        played_tail = self._play_prebuilt_tail(tail, tail_box, tail_done, boundary, seq_name)
        if played_tail:
            self._closing_ident_aired = True
        return played_body or played_tail

    # Junction clocks play out of a REEL built ahead of time — see
    # playout/clock_reel.py. A prime covers this much either side of the
    # predicted airtime: early, because a junction whose fill runs dry plays its
    # closing steps at once (live 2026-12-11 21:27, 106s ahead of plan); late,
    # for an ident that turns out longer than estimated.
    _CLOCK_REEL_EARLY_SECS = 150.0
    _CLOCK_REEL_LATE_SECS = 60.0
    # Longer holds (a closedown clock held for minutes) keep the old build.
    _CLOCK_REEL_MAX_HOLD = 90.0
    # A clock further out than this is left out. Within it, the hands still
    # look right; beyond it they are a minute wrong.
    _CLOCK_MAX_OUT_SECS = 30.0
    # The closing ident after a clock card, for placing the card's airtime.
    _CLOCK_REEL_IDENT_GUESS = 15.0

    def _is_clock_card(self, step: dict) -> bool:
        """A card step whose design is a CLOCK — tagged "clock" in Producer, or
        with a clock face drawn on it — played as a ticking clock reel rather
        than a still card. One goodnight clock carries no tag: it was a
        still picture, made on air behind 53 seconds of test card (to 29
        December 2026)."""
        aid = step.get("asset_id")
        if not aid or step.get("pick") == "random":
            return False
        if self._producer_template_has_kind(aid, "clock"):
            return True
        try:
            import producer
            tpl = next((t for t in producer._load_registry() if t.get("id") == aid), None)
            return bool(tpl and producer._template_is_time_sensitive(tpl))
        except Exception:  # noqa: BLE001 - then it airs as the card it was
            logger.debug("Could not look for a clock on %r", aid, exc_info=True)
            return False

    def _clock_face(self, step: dict, template_id: Optional[str] = None) -> tuple:
        """(channel, design id or None, branded, show_seconds) for a clock step.
        A channel's own clock design (Producer, tagged "clock") replaces the
        built-in face. The second hand is ON unless the step turns it off: a
        reel shows the real time to the second, which a clip built at the step
        never could."""
        if template_id is None:
            try:
                import producer
                template_id = producer.clock_template_id()
            except Exception:  # noqa: BLE001
                template_id = None
        branded = step.get("branded")
        if branded is None:
            branded = self._graphics_config().get("clock_style") == "branded"
        show = step.get("show_seconds")
        show = True if show is None else bool(show)
        return self._channel_number, template_id, bool(branded), show

    def _clock_step_hold(self, step: dict, card: bool) -> float:
        raw = step.get("seconds")
        if raw in (None, ""):
            raw = step.get("hold")
        try:
            hold = float(raw) if raw not in (None, "") else 0.0
        except (TypeError, ValueError):
            hold = 0.0
        if hold <= 0:
            hold = self._JUNCTION_CARD_HOLD_SECONDS if card else 6.0
        return hold

    def _clock_reel_for(self, face: tuple, start: float, end: float) -> Optional[dict]:
        from playout import clock_reel
        key = clock_reel.face_key(*face)
        if not getattr(self, "_clock_reels_loaded", False):
            self._clock_reels_loaded = True
            self._clock_reels = (getattr(self, "_clock_reels", None) or []) + clock_reel.saved_reels()
        for reel in (getattr(self, "_clock_reels", None) or []):
            if clock_reel.covers(reel, key, start, end):
                return reel
        return None

    def _build_clock_reel(self, face: tuple, start: float, end: float) -> Optional[dict]:
        """Build (blocking) a reel of `face` covering `start`..`end` (epoch),
        sharing one already being built for the same span."""
        from playout import clock_reel
        lock = self.__dict__.setdefault("_clock_reel_lock", threading.Lock())
        with lock:
            found = self._clock_reel_for(face, start, end)
            if found:
                return found
            reel = clock_reel.build_reel(start, int(math.ceil(end - start)), *face)
            if reel:
                reels = [r for r in (getattr(self, "_clock_reels", None) or [])
                         if os.path.exists(r.get("path") or "")]
                self._clock_reels = (reels + [reel])[-3:]
            return reel

    def _clock_vo(self, title: Optional[str], boundary: Optional[float],
                  synth: bool) -> Optional[dict]:
        """The clock's own line for the programme `title` starting at `boundary`
        (epoch) — "With the time coming up to half past nine, it's time for
        Roseanne" — as {"audio", "secs"}. Made once per junction, normally by
        _prime_clock_reel_async while the programme before plays. `synth`
        False (the clock is being built ON AIR) returns only a primed one:
        a cold synthesis is 40-90s here, and the clock goes silent instead."""
        if not title or not boundary:
            return None
        gen = self._channel_gen
        key = (title, int(boundary // 60))
        have = getattr(self, "_clock_vo_cache", None)
        if have and have.get("key") == key and self._safe_exists(have.get("audio") or ""):
            return have
        if not synth:
            return None
        try:
            from playout.continuity_script import clock_vo_line
            import voiceover_config
            text = clock_vo_line(time.strftime("%H:%M", time.localtime(boundary)), title)
            audio = voiceover_config.resolve_voice_audio(text, "clock")
            secs = duration_cache.get_duration(str(audio)) if audio else None
            if not audio or not secs:
                return None
            if self._channel_gen != gen:
                return None         # the channel changed while it was being spoken
            self._clock_vo_cache = {"key": key, "audio": str(audio), "secs": float(secs), "text": text}
            logger.info("Clock voice-over ready: %s", text)
            return self._clock_vo_cache
        except Exception:  # noqa: BLE001 — the clock airs silent
            logger.exception("Clock voice-over failed")
            return None

    def _clock_reel_clip(self, step: dict, template_id: Optional[str] = None,
                         card: bool = False) -> Optional[str]:
        """The clip for a junction clock step: an EDL into a reel covering its
        airtime, so it starts ticking at the right second with nothing built on
        air. None to fall back to the old one-off build (a long hold)."""
        from playout import clock_reel
        hold = self._clock_step_hold(step, card)
        # A spoken line is mixed into the clip's own audio afterwards
        # (_build_sequence_step), which needs a real file, not an EDL.
        if hold > self._CLOCK_REEL_MAX_HOLD or (step.get("voiceover") or "").strip():
            return None
        face = self._clock_face(step, template_id)
        now = time.time()
        boundary = getattr(self, "_junction_boundary_epoch", None)
        # Its own line, not the ident's: the time, and the programme. Held long
        # enough to say it.
        vo = None
        if getattr(self._junction_build_local, "signing_off", False):
            vo = self._goodnight_vo() if self._step_voice(step) != "off" else None
            if vo:
                hold = max(hold, self._VO_LEAD_SECONDS + vo["secs"] + 1.0)
        elif self._step_voice(step) != "off":
            # Unprimed, a closing card (built in the background) may still make
            # the line if there are two minutes for the synthesis; anything
            # later, and any clock built on air, goes without.
            vo = self._clock_vo(self._pinned_junction_title(), boundary,
                                synth=bool(boundary and boundary - now > 120))
            if vo:
                hold = max(hold, self._VO_LEAD_SECONDS + vo["secs"] + 1.0)
        # Built well ahead of the boundary, it is a closing step (built with
        # the tail, minutes early): it airs at the end of the junction, just
        # before — or instead of — the ident. Built close to air, it airs now.
        airs = now
        if boundary and boundary - now > hold + 30:
            airs = max(now, boundary - hold - self._CLOCK_REEL_IDENT_GUESS)
        early, late = 45.0, 20.0 if airs > now + 5 else 4.0
        # In a junction being played as it is built, its turn comes when what
        # is ahead of it has played (_run_junction_steps). That holds at the
        # opening and past the boundary too, where the clock used to be made
        # for "now" and came out minutes slow (to 27 December 2026).
        queued = getattr(self._junction_build_local, "airs", None)
        if queued is not None:
            airs = max(now, queued)
            # Cover as much either side as can be ready in time: a build still
            # running when its turn comes leaves the screen empty.
            spare = max(0.0, min(90.0, airs - now - 12.0) - hold - 4.0)
            early, late = min(45.0, spare / 2), 4.0 + min(40.0, spare / 2)
        # A reel made ahead need only cover the airing, give or take.
        reel = self._clock_reel_for(face, max(now + 1, airs - 30) if airs > now + 5 else now + 1,
                                    airs + hold + 2)
        if reel is None:
            # Not primed (just restarted, or the sequence changed): build one
            # now, aimed so its first tick is when it will be ready.
            end = airs + hold + late
            start = max(now + clock_reel.build_eta(hold + early + late), airs - early)
            start = min(start, airs) if airs > now + 5 else now + clock_reel.build_eta(hold + late)
            end = max(end, start + hold + late)
            logger.info("Junction clock: no reel built ahead for %s — building one now",
                        time.strftime("%H:%M:%S", time.localtime(airs)))
            reel = self._build_clock_reel(face, start, end)
            if reel is None:
                return None
        voice = clock_reel.voice_track(vo["audio"], self._VO_LEAD_SECONDS, hold) if vo else None
        return clock_reel.make_edl(reel, hold, voice)

    def _prime_clock_reel_async(self, slots: List[dict], idx: int) -> None:
        """While a programme plays, build the reel for the clock in the junction
        that follows it — see playout/clock_reel.py."""
        try:
            import saved_sequences
            seq = saved_sequences.sequence_for_moment("programme_junction")
            steps = (seq or {}).get("steps") or []
            k = next((i for i, st in enumerate(steps)
                      if st.get("type") == "clock" or (st.get("type") == "card"
                                                       and self._is_clock_card(st))), None)
            if k is None:
                return
            step = steps[k]
            card = step.get("type") == "card"
            hold = self._clock_step_hold(step, card)
            if hold > self._CLOCK_REEL_MAX_HOLD:
                return
            # Only when the junction sequence will actually run: the next slot
            # is a programme that takes breaks. A no-breaks filler (a short
            # cartoon) gets a plain ident in front instead — a reel built for it
            # was wasted (2026-12-13 16:39).
            if idx + 1 >= len(slots):
                return
            nxt = slots[idx + 1]
            if nxt.get("type") not in self._PROG_TYPES or nxt.get("no_breaks"):
                return
            j = idx + 1
            midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            boundary = midnight.timestamp() + _slot_secs(slots[j])
            if boundary < time.time() - 3600:
                boundary += 86400
            after = sum(self._estimate_seq_step_seconds(st) for st in steps[k + 1:]
                        if st.get("type") != "advert_break")
            title = self._next_programme_title(slots, idx) if self._step_voice(step) != "off" else None
            # Room for the clock's line (made in the thread below).
            hold = max(hold, 9.0) if title else hold
            pred = boundary - after - hold
            face = self._clock_face(step, step.get("asset_id") if card else None)
            start = pred - self._CLOCK_REEL_EARLY_SECS
            end = pred + hold + self._CLOCK_REEL_LATE_SECS
            need_reel = not self._clock_reel_for(face, start, end)
            from playout import clock_reel
            start = max(start, time.time() + clock_reel.build_eta(end - time.time()))
            if end - start < hold + 10:
                need_reel = False
        except Exception:  # noqa: BLE001 — the step still builds at the junction
            logger.exception("Clock reel prime failed")
            return
        if need_reel:
            logger.info("Clock reel: building %s-%s for the %s junction clock",
                        time.strftime("%H:%M:%S", time.localtime(start)),
                        time.strftime("%H:%M:%S", time.localtime(end)),
                        time.strftime("%H:%M", time.localtime(boundary)))

        def _work():
            if title:
                self._clock_vo(title, boundary, synth=True)
            if need_reel:
                self._build_clock_reel(face, start, end)
        threading.Thread(target=_work, daemon=True, name="clock-reel-prime").start()

    # A last programme that overruns still finds its goodnight clock made.
    _CLOSEDOWN_CLOCK_LATE_SECS = 150.0

    def _prime_closedown_clock_async(self, slots: List[dict], idx: int) -> None:
        """While the day's last programme plays, build the reel for the clock
        the closedown starts with."""
        try:
            if idx + 1 >= len(slots) or slots[idx + 1].get("type") != "closedown":
                return
            import saved_sequences
            boundary = self._sign_off_epoch(slots[idx + 1])
            seq = saved_sequences.sequence_for_moment("closedown", datetime.fromtimestamp(boundary))
            airs = boundary
            for step in (seq or {}).get("steps") or []:
                card = step.get("type") == "card"
                if step.get("type") == "clock" or (card and self._is_clock_card(step)):
                    break
                if step.get("type") != "fade":
                    return          # something longer first: made while that is on
                airs += self._estimate_seq_step_seconds(step)
            else:
                return
            hold = self._clock_step_hold(step, card)
            if hold > self._CLOCK_REEL_MAX_HOLD:
                return
            face = self._clock_face(step, step.get("asset_id") if card else None)
            start, end = airs - 30.0, airs + hold + self._CLOSEDOWN_CLOCK_LATE_SECS
            from playout import clock_reel
            start = max(start, time.time() + clock_reel.build_eta(end - time.time()))
            if end - start < hold + 10 or self._clock_reel_for(face, start, end):
                return
        except Exception:  # noqa: BLE001 - it is made when its turn comes
            logger.exception("Closedown clock prime failed")
            return
        logger.info("Clock reel: building %s-%s for the closedown clock",
                    time.strftime("%H:%M:%S", time.localtime(start)),
                    time.strftime("%H:%M:%S", time.localtime(end)))
        threading.Thread(target=self._build_clock_reel, args=(face, start, end),
                         daemon=True, name="closedown-clock-prime").start()

    def _prebuild_mid_clock(self, mid: List[dict], mid_start_secs: int) -> None:
        """Second chance for the junction's clock step, once its airtime is
        known closely (the slack fill is about to run): if no reel covers it —
        the programme was joined after a restart, say — build one now, in the
        background, while the fill plays."""
        offset = 0.0
        target = None
        for st in mid or []:
            if st.get("type") == "clock":
                target = st
                break
            offset += self._estimate_seq_step_seconds(st)
        if target is None:
            return
        hold = self._clock_step_hold(target, False)
        if hold > self._CLOCK_REEL_MAX_HOLD:
            return
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        airs = midnight.timestamp() + mid_start_secs + offset
        face = self._clock_face(target)
        start, end = airs - 30.0, airs + hold + 30.0
        if self._clock_reel_for(face, start, end):
            return
        from playout import clock_reel
        start = max(start, time.time() + clock_reel.build_eta(end - time.time()))
        if end - start < hold + 5:
            return
        threading.Thread(target=self._build_clock_reel, args=(face, start, end),
                         daemon=True, name="junction-clock-build").start()

    def _retimed_tail_start(self, box: Dict[str, Any], done: threading.Event, boundary: int,
                            planned_start: int, seq_name: Optional[str]) -> int:
        """When the junction's closing step(s) should ACTUALLY start so they
        finish ON `boundary` — measured from the clips that were built, rather
        than estimated from the step types.

        Returns `planned_start` unchanged when there is nothing to measure (the
        background build hasn't landed yet), when a step holds to the boundary
        by itself, or when the real thing is LONGER than budgeted — starting a
        long tail later would only get it cut off at the boundary."""
        if not done.is_set():
            return planned_start
        parts = box.get("parts") or []
        if not parts:
            return planned_start
        try:
            real = 0.0
            for f, hold, _step in parts:
                if hold is None:
                    real += duration_cache.get_duration(f) or 0.0
                    continue
                h = float(hold)
                if h <= 0:
                    return planned_start   # "hold to the boundary" — it fills itself
                real += h
        except (TypeError, ValueError):
            return planned_start
        if real <= 0:
            return planned_start
        # Changing from clip to clip is airtime too. Left out, a four-clip tail
        # ran 4-5s over and the ident paid for all of it (2026-12-09 22:07).
        real += len(parts) * self._CLIP_CHANGEOVER_SECS
        start = int(boundary - math.ceil(real))
        if start <= planned_start:
            return planned_start
        logger.info("Junction closing step(s) for '%s' measure %.1fs against the %ds budgeted — "
                    "starting them at %ds so they land ON the boundary, and giving the extra %ds "
                    "to the fill BEFORE the ident rather than after it",
                    seq_name, real, boundary - planned_start, start, start - planned_start)
        return start

    # A closing ident to fall back on has to be a real ident: already on disk,
    # short, needing no build at all. Anything longer than this is not one,
    # whatever the source is called, and is left alone.
    _SILENT_IDENT_MAX_SECS = 30.0
    # What to assume a station ident runs to when its duration has never been
    # probed. NOT probed here: this path is only ever taken because something
    # was already too slow, and a cold probe on a sleeping share is exactly the
    # kind of wait that has no business on the playout thread (a warm stat is
    # 0.1ms, a cold one on this box measured ~400-500ms and can be far worse).
    # Deliberately a little generous, because the two errors are not
    # symmetrical: an ident that ends EARLY hands the programme over a second
    # or two before its listed time, which the run loop already prefers to
    # putting anything between the ident and the programme; one that ends LATE
    # gets cut mid-jingle. This station's three idents are 8.1, 8.2 and 10.1s.
    _SILENT_IDENT_ASSUMED_SECS = 12.0

    def _silent_closing_ident(self) -> Optional[Tuple[str, float]]:
        """(clip, seconds) for a plain station ident to close a junction with
        when its BUILT announcement hasn't arrived in time — or None when
        there's nothing usable to fall back to.

        The slow part of a closing ident is never the picture. It is the Kokoro
        synth for the spoken line and the mux behind it (45-60s here, and this
        station's junction sequence has four voiced steps to get through); the
        ident clip itself is sitting on disk, already made. So when the build
        overruns there is still a perfectly good ident to play, and dropping
        the closing step wholesale throws away the part that was ready."""
        try:
            f = self._ident_file()
            if not f:
                return None
            secs = duration_cache.get_duration(f, probe=False) or self._SILENT_IDENT_ASSUMED_SECS
            if secs <= 0 or secs > self._SILENT_IDENT_MAX_SECS:
                return None
            return f, float(secs)
        except Exception:  # noqa: BLE001 — a fallback must never be the thing that raises
            logger.debug("No silent closing ident available", exc_info=True)
            return None

    def _play_silent_closing_ident(self, pick: Tuple[str, float], boundary: int,
                                   seq_name: Optional[str], why: str) -> bool:
        """Put a plain, unvoiced station ident to air as the junction's closing
        step. True if it actually reached the screen."""
        f, secs = pick
        logger.warning("Junction closing step(s) for '%s' %s — falling back to the plain ident %s "
                       "(%.0fs, no spoken line) so the junction still closes ON an ident, rather "
                       "than cutting from the looping holder straight into the programme.",
                       seq_name, why, Path(f).name, secs)
        # The holder has been looping on `loop-file inf`; without clearing that
        # the ident would loop too, which is the very fault the holder rules
        # exist to prevent. See _clear_hold_playback_state.
        self._clear_hold_playback_state()
        started = time.time()
        self._play_step_clip(f, boundary + self._closing_overrun_secs(), None)
        self._log_step_air(f, {"type": "ident"}, started, "junction")
        if self._stop.is_set() or self._hold_files is not None:
            return False
        return True

    def _play_prebuilt_tail(self, tail: List[dict], box: Dict[str, Any], done: threading.Event,
                            boundary: int, seq_name: Optional[str]) -> bool:
        """Play the junction's closing ident/card from the parts pre-built by
        _play_programme_junction, waiting for that build only if it somehow
        hasn't finished — and NEVER past the boundary, so a slow build can no
        longer push the programme minutes past its listed start.

        Everything here is logged with the real numbers, because working out
        what went wrong on 2026-07-27 meant reverse-engineering it from generic
        INFO lines."""
        if not done.is_set():
            waited_from = _now_secs()
            # One holder load (looping) to cover the wait — deliberately not
            # inside the poll loop, which would reload it every pass.
            self._ensure_junction_holder("programme_junction", reason="closing step still building")
            # Stop waiting one plain ident's length BEFORE the boundary, not at
            # it. Waiting to the boundary and only then giving up is what left
            # nothing to play: by that point there is no room for anything, so
            # the junction cut from a holder that had been looping for 79-88s
            # straight into the programme with no announcement at all (three
            # times in ten days of logs: 2026-08-09 21:38, 08-10 16:10, 08-12
            # 18:37, all of them 'Into next programme'). Giving up early enough
            # to fit an ident costs the build those few seconds and buys a
            # junction that still closes properly. With no ident to fall back
            # on, this is `boundary` and the old behaviour is exactly restored.
            silent = self._silent_closing_ident()
            give_up_at = int(boundary - math.ceil(silent[1])) if silent else boundary
            if silent:
                # Don't sit on black for the spoken version when the plain
                # ident is ready; the programme just starts a little early.
                give_up_at = min(give_up_at, waited_from + 3)
            while not done.is_set():
                if self._stop.is_set() or self._hold_files is not None:
                    return False
                if _now_secs() >= give_up_at:
                    break
                done.wait(0.3)
            if not done.is_set():
                late = _now_secs() - waited_from
                if silent and self._play_silent_closing_ident(
                        silent, boundary, seq_name,
                        f"STILL building {late}s after they were due (boundary {boundary}s)"):
                    return True
                logger.warning("Junction closing step(s) for '%s' STILL building %ds after they "
                               "were due (boundary %ds) — dropping them so the programme starts "
                               "on time. The holder has been looping on screen since %ds; if you "
                               "saw the ident repeat, this is why.",
                               seq_name, late, boundary, waited_from)
                return False
            logger.warning("Junction closing step(s) for '%s' were not pre-built in time — waited a "
                           "further %ds (build took %.0fs); holder was looping meanwhile",
                           seq_name, _now_secs() - waited_from, box.get("secs") or 0.0)
        else:
            logger.info("Junction closing step(s) for '%s' pre-built in %.0fs, ready %ds before the "
                        "boundary", seq_name, box.get("secs") or 0.0, boundary - _now_secs())
        parts = box.get("parts") or []
        if not parts:
            logger.warning("Junction closing step(s) for '%s' built nothing playable from %d step(s) "
                           "%r — no closing ident this junction", seq_name, len(tail),
                           [s.get("type") for s in tail])
            return False
        # tail_start was set from _estimate_seq_step_seconds' flat 10s guess for
        # a card, but the card is actually sized to whatever the spoken line
        # needs (see _clip_with_voiceover). When the real thing outruns the
        # budget the announcement is cut mid-sentence at the boundary — so lend
        # it up to `closing_ident_overrun_seconds` of grace and start the
        # programme that much late instead (live 2026-08-06 11:04: 29.5s of
        # closing clip against 24.0s of budget, "the last ~5.5s will be cut").
        # Only ever as much as this tail actually needs, and never more than the
        # operator's setting allows; 0 restores the old cut-on-the-boundary
        # behaviour. Measured either way, since the sizing gap itself is worth
        # seeing rather than inferring from a clipped ident on screen.
        play_limit = boundary
        try:
            real = sum((duration_cache.get_duration(f) or 0.0) + self._CLIP_CHANGEOVER_SECS
                       for f, _h, _s in parts)
            budget = boundary - _now_secs()
            if real > budget + 0.5:
                grace = min(real - budget, float(self._closing_overrun_secs()))
                play_limit = boundary + int(math.ceil(grace))
                logger.warning("Junction closing step(s) for '%s' are %.1fs of clip but only %.1fs "
                               "of budget remains to the %ds boundary — running %ds past it so the "
                               "announcement finishes%s. The junction's tail budget "
                               "(_estimate_seq_step_seconds) is under-sizing this step.",
                               seq_name, real, budget, boundary, play_limit - boundary,
                               "" if play_limit - boundary >= real - budget
                               else f" (still ~{real - budget - (play_limit - boundary):.1f}s short "
                                    f"of it — raise closing_ident_overrun_seconds)")
        except Exception:  # noqa: BLE001 — a measurement must never cost us the card
            play_limit = boundary
        self._clear_hold_playback_state()
        played = 0
        for pos, (f, hold, step) in enumerate(parts):
            if self._stop.is_set() or _now_secs() >= play_limit:
                break
            if self._hold_files is not None:
                # Control Desk cut in mid-closing-step: stash the exact unplayed
                # remainder so it resumes rather than silently vanishing, the
                # same contract _run_junction_steps offers.
                leftover = [p[0] for p in parts[pos:] if p[2] is step]
                tail_ids = [id(s) for s in tail]
                here = tail_ids.index(id(step)) if id(step) in tail_ids else len(tail) - 1
                after = tail[here + 1:]
                self._pending_junction = {"moment": "programme_junction", "steps": after,
                                          "resume_files": leftover, "resume_step": step,
                                          "boundary": boundary, "seq_name": seq_name,
                                          "break_budget_seconds": None,
                                          "pre_resolved_adverts": None}
                logger.info("Junction closing step(s) for '%s' cut short by a Control Desk hold "
                            "(%d clip(s) left) — will resume once it clears", seq_name, len(leftover))
                break
            # Name each closing clip AS IT AIRS, as _run_junction_steps does for
            # the rest of the junction. Without this the tail logged only its
            # total ("closing step(s) ... (2 clip(s))"), and the tail is where the
            # CLOSING IDENT lives — the "Now on ETV, <programme>" announcement,
            # i.e. the one voice-over a viewer is most likely to call wrong.
            if pos == len(parts) - 1:
                # The last one is the ident: judge it on the time there really
                # is now, so a slow start earlier on doesn't clip its ending.
                try:
                    end = _now_secs() + (duration_cache.get_duration(f) or 0.0) + self._CLIP_CHANGEOVER_SECS
                    if end > play_limit:
                        play_limit = max(play_limit, int(min(math.ceil(end),
                                                             boundary + self._closing_overrun_secs())))
                except Exception:  # noqa: BLE001
                    pass
            logger.info("Junction closing clip %d/%d (%s) -> %s%s", pos + 1, len(parts),
                        step.get("type"), Path(str(f)).name, self._vo_clip_note(str(f)))
            if not self._play_seq_part(f, hold, step, play_limit, moment="programme_junction"):
                break   # stop / hold / boundary arrived — nothing more goes out
            played += 1
        self._clear_hold_playback_state()
        if played == 0:
            logger.warning("Junction closing step(s) for '%s' played nothing (now %ds, boundary %ds, "
                           "%d part(s) ready)", seq_name, _now_secs(), boundary, len(parts))
            return False
        logger.info("Junction 'programme_junction' -> closing step(s) of '%s' (%d clip(s))",
                    seq_name, played)
        return True

    def _play_junction_sequence(self, moment: str, boundary_secs: Optional[int] = None,
                                loop: bool = False,
                                break_budget_seconds: Optional[float] = None,
                                pre_resolved_adverts: Optional[List[str]] = None) -> bool:
        """Play the time-scheduled sequence for this junction `moment`, if one is
        active now (built in Presentation › Junctions, with a use_at/active
        window). `loop` fills to `boundary_secs` (closedown overnight); otherwise
        the sequence plays once, still hard-cut at `boundary_secs` (a break can't
        overrun the next programme). Returns True if a sequence handled it, False
        if none matches — the caller then does its built-in behaviour. Steps
        build via the same _build_sequence_step the Control Desk uses, so any
        step type (clock, a chosen ident/card, a dynamic advert_break, nested
        sequences…) is available.

        A play-once junction builds its steps on a BACKGROUND thread and plays
        each as soon as it's ready, so the cheap early clips (fade / bumper / a
        whole advert break) play immediately and COVER the slow later builds (the
        "coming up" slides' cold Kokoro TTS) instead of a holder sitting static
        through the whole build. Closedown (loop) still builds synchronously —
        it's rare and its last step is sustained indefinitely anyway."""
        # THE MOMENT OF NEED. A junction is where this engine is busiest and
        # least able to wait: it is building continuity, rendering cards, often
        # synthesising a line, and it has a hard wall-clock boundary to hit or
        # the next programme starts late. Any asset render already in flight is
        # for something LATER, so it stands aside for the duration.
        #
        # One-way and self-limiting: those encodes stay at 19 until they finish,
        # and the next one spawns at the ordinary background level again (see
        # asset_pipeline._ENCODE_NICE). Nothing to put back, so nothing to leak
        # if this junction is interrupted.
        try:
            from playout.asset_pipeline import renice_active
            renice_active(19)
        except Exception:  # noqa: BLE001 — never let a priority tweak cost a junction
            logger.debug("Could not stand the asset renders down", exc_info=True)
        try:
            import saved_sequences
            seq = saved_sequences.sequence_for_moment(moment)
        except Exception:  # noqa: BLE001
            seq = None
        if not seq:
            return False
        # Flag the whole junction-handling window (holding-card load + the slow
        # multi-clip/TTS build below) as a legit render so the watchdog doesn't
        # mistake the idle mpv for a hang. Refreshed per step during the build.
        self._fill_rendering_since = time.time()
        # One holding picture for the whole of THIS junction — see
        # _sticky_holder_file.
        self._reset_junction_holder()
        self._seq_step_toured_live = None   # per junction — see _play_teletext_step_live
        self._junction_spots = 0
        self._junction_spots_aired = set()
        # Get a holding picture up IMMEDIATELY, before the (SLOW) build below.
        # Building the sequence's clips — renders, TTS voice-overs, teletext
        # normalize — can take well over the playback watchdog's "nothing on
        # screen" limit; without a picture up first, mpv sits idle through it and
        # the watchdog restarts mpv mid-build, which livelocks and blacks the TV.
        #
        # The old guard only loaded a holder when mpv was ALREADY idle at entry.
        # That missed the common (and reported "black at every junction") case:
        # at a programme_junction the OUTGOING programme is often still nominally
        # loaded at entry, so the guard skipped the holder — then that file EOFs
        # partway through the build and mpv goes black with nothing covering it.
        # At a programme_junction the outgoing slot is already OVER (run() held
        # slack to this slot's published start before entering here), so putting a
        # holder up unconditionally is correct — whatever's left on screen is an
        # overrun. A CLOSEDOWN is a sign-off, so likewise cover it unconditionally:
        # whatever's on screen should stop (this is also the case where returning
        # to schedule FROM a Control Desk hold used to leave the held programme
        # playing through the whole closedown build — mpv wasn't idle, so no
        # holder loaded). For a mid-programme break the paused programme frame is
        # the right thing to hold on (an ident would wrongly signal a change of
        # programme), so that one only covers a real idle, as before.
        try:
            need_holder = (moment in ("programme_junction", "closedown")
                           or self.mpv.get("path") is None)
            if need_holder and not self._stop.is_set() and self._hold_files is None:
                # The designated Producer 'holder' card if the user set one, else
                # a branded ident (programme_junction) / test card (idle cover) —
                # see _holder_file. Looped so a live picture stays up through a
                # multi-minute build (a short card would otherwise EOF and go idle
                # mid-build) and gives the first "fade to black" step something to
                # actually fade from. Looping (not keep-open) avoids the
                # pause-at-eof that used to leak into the first clip.
                holder, what = self._sticky_holder_file(moment)
                if holder:
                    logger.info("Junction '%s': holding on %s (looped) — covering the sequence build",
                                moment, what)
                    self._log_step_air(holder, {"type": "ident", "title": f"Holding: {what}"},
                                       time.time(), "holding (sequence building)", finished=False)
                    self._holder_logged_at = time.time()
                    self._first_file()
                    self.mpv.loadfile(holder)
                    self.mpv.command("set_property", "loop-file", "inf")
        except Exception:  # noqa: BLE001 — never let the holding-frame cost us the sequence
            logger.exception("Junction holding-frame load failed")
        self._now = {"title": seq.get("name") or moment, "type": moment}
        boundary = boundary_secs or _now_secs() + 3600
        steps = list(seq.get("steps", []))
        if not loop:
            steps = self._apply_weather_rotation(steps, seq, moment, boundary)

        # Closedown (loop): the sign-off once, its last step held to the open.
        # One that was already on at midnight has said goodnight.
        if loop and getattr(self, "_closedown_carried", False):
            pages = next((i for i, s in enumerate(steps) if s.get("type") == "teletext"), None)
            steps = steps[pages:] if pages is not None else steps
        elif loop:
            steps = self._sign_off_left(steps)
        if loop:
            self._play_sign_off(steps, boundary, seq.get("name"), moment)
            return self._sign_off_aired

        # Play-once junction (programme_junction / break): build+play the
        # steps in the background/foreground split handled by _run_junction_steps
        # (also used to resume a sequence a Control Desk hold cut short — see
        # the pending-junction check near the top of run()).
        return self._run_junction_steps(moment, steps, boundary, seq.get("name"),
                                        break_budget_seconds, pre_resolved_adverts)

    # {channel: (day, the closedown's listed time, when its goodnight really began)}
    _signed_off: Dict[int, tuple] = {}
    _closedown_slot: Optional[dict] = None
    _joined_late = False        # the slot on now was tuned into part-way through

    def _sign_off_left(self, steps: List[dict]) -> List[dict]:
        """The closedown's steps still to come. Somebody tuning in gets what would be
        on by now: the whole goodnight began again each time the channel was come
        back to, from teletext or another channel (Whizzbang, 31 December 2026)."""
        slot, now = self._closedown_slot or {}, time.time()
        number, today = getattr(self, "_channel_number", 0), datetime.now().date()
        key = (today, slot.get("time"))
        if not self._joined_late:
            self._signed_off = {**self._signed_off, number: (*key, now)}
            return steps
        seen = self._signed_off.get(number)
        gone = now - seen[2] if seen and seen[:2] == key else _now_secs() - _slot_secs(slot)
        for i, step in enumerate(steps):
            if i == len(steps) - 1:
                break
            hold = step.get("hold")
            lasts = float(hold) if isinstance(hold, (int, float)) and not isinstance(hold, bool) and hold > 0 else 0.0
            if step.get("type") == "teletext":
                if not lasts:                       # to the end of the night
                    return steps[i:]
                if gone < lasts - 5:
                    return [{**step, "hold": lasts - max(0.0, gone)}, *steps[i + 1:]]
            else:
                lasts = lasts or self._estimate_seq_step_seconds(step)
                if gone < lasts / 2:                # hardly begun: from its beginning
                    return steps[i:]
            gone -= lasts
        return steps[-1:]

    def _play_sign_off(self, steps: List[dict], boundary: int, name: Optional[str],
                       moment: str = "closedown") -> None:
        """Play the closedown's steps, each as soon as it is made, and hold the
        last to `boundary`. Sets _sign_off_aired: False if nothing could be made.

        Made in the background, so a Control Desk hold can cut in while a slow
        step renders; the holding card covers any wait.

        Teletext pages are drawn live as they are shown, so no clips are made of
        them unless that cannot run. Making them first held the test card on
        screen for 23 minutes every night (40 clips, all thrown away: 28
        December 2026)."""
        import queue
        made: "queue.Queue" = queue.Queue()
        self._sign_off_aired = True
        # 24:00 is a time the clock never shows: past it the next day's listing
        # carries the closedown on (_running_order).
        ends = time.monotonic() + max(0, boundary - _now_secs())

        def build() -> None:
            self._junction_build_local.signing_off = True
            plays_until = time.time()
            try:
                for step in steps:
                    if self._stop.is_set() or self._hold_files is not None:
                        return
                    if step.get("type") == "teletext":
                        self._warm_teletext(step)
                        made.put([(None, step.get("hold"), step)])
                    else:
                        # A clock is made for when its turn comes, not for the
                        # end of the night.
                        self._junction_build_local.airs = plays_until = max(plays_until, time.time())
                        parts = self._build_sequence_parts([step])
                        plays_until = max(plays_until, time.time())
                        for f, hold, _step in parts:
                            timed = isinstance(hold, (int, float)) and not isinstance(hold, bool) and hold > 0
                            plays_until += hold if timed else duration_cache.get_duration(str(f)) or 0.0
                        made.put(parts)
                    self._fill_rendering_since = time.time()
            except Exception:  # noqa: BLE001
                logger.exception("Closedown build failed")
            finally:
                self._fill_rendering_since = None
                made.put(None)

        def next_parts() -> Any:
            """The next step's parts; None when there are no more, or the screen
            has been taken over."""
            while not self._stop.is_set() and self._hold_files is None:
                try:
                    return made.get(timeout=0.3)
                except queue.Empty:
                    if self.mpv.get("path") is None:
                        self._ensure_junction_holder(moment)
            return None

        threading.Thread(target=build, daemon=True, name="closedown-build").start()
        began = time.time()
        waiting: List[tuple] = []       # one part is kept back: the last is held
        aired = 0
        while True:
            parts = next_parts()
            if self._stop.is_set() or self._hold_files is not None:
                return
            if parts is None:
                break
            waiting += parts
            while len(waiting) > 1:
                if time.monotonic() >= ends:
                    return
                if not aired:
                    logger.info("Junction '%s' -> sequence '%s': first item ready in %.0fs",
                                moment, name, time.time() - began)
                    self._clear_hold_playback_state()
                aired += 1
                if not self._play_sign_off_part(*waiting.pop(0), boundary, moment):
                    return
        if not waiting:
            logger.warning("Junction sequence '%s' for %s produced nothing playable", name, moment)
            self._sign_off_aired = bool(aired)
            return
        if time.monotonic() >= ends:
            return
        f, _hold, step = waiting[0]
        if not aired:
            self._clear_hold_playback_state()
        if f is None:                   # teletext to the end of the night
            self._play_sign_off_part(None, 0, step, boundary, moment)
        else:
            self._sustain_step_to(f, step, boundary)

    def _warm_teletext(self, step: dict) -> None:
        """Fetch the pages a teletext step will show while the item before it is
        still up. Fetched when their turn came, the screen was black for eight
        seconds."""
        try:
            import teletext
            import teletext_config
            for pn, sp in self._live_teletext_specs(step, teletext_config.load_teletext_config())[:3]:
                teletext.resolve_page(pn, sp, scheduler=self._scheduler)
        except Exception:  # noqa: BLE001 - they are asked for again when shown
            logger.debug("Closedown: could not fetch the pages ahead", exc_info=True)

    def _play_sign_off_part(self, f: Optional[str], hold: Any, step: dict, boundary: int,
                            moment: str) -> bool:
        """One item of the sign-off. False if playout was interrupted."""
        if step.get("possibility") and _now_secs() >= boundary - self._POSSIBILITY_MIN_SECS:
            return True
        if f is not None:
            return self._play_seq_part(f, hold, step, boundary, live_teletext=True, moment=moment)
        started = time.time()
        if self._play_teletext_step_live({**step, "hold": hold}, boundary):
            self._log_step_air("teletext", {**step, "title": f"Teletext {step.get('page') or ''}".strip()},
                               started, "closedown")
            return not (self._stop.is_set() or self._hold_files is not None or _now_secs() >= boundary)
        # No music to carry the live pages: clips of them after all.
        logger.info("Closedown: teletext cannot be drawn live, so its pages are being made")
        box: Dict[str, Any] = {}

        def make() -> None:
            try:
                box["parts"] = self._build_sequence_parts([step])
            finally:
                self._fill_rendering_since = None
        t = threading.Thread(target=make, daemon=True, name="closedown-teletext")
        t.start()
        while t.is_alive():
            if self._stop.is_set() or self._hold_files is not None or _now_secs() >= boundary:
                return False
            self._ensure_junction_holder(moment)
            t.join(0.5)
        parts = box.get("parts") or []
        # Held to the opening, they go round until it.
        while parts:
            for pf, ph, pstep in parts:
                if not self._play_seq_part(pf, ph if hold else None, pstep, boundary, moment=moment):
                    return False
            if hold:
                break
        return True

    def _run_junction_steps(self, moment: str, steps: List[dict], boundary: int,
                            seq_name: Optional[str] = None,
                            break_budget_seconds: Optional[float] = None,
                            pre_resolved_adverts: Optional[List[str]] = None,
                            resume_files: Optional[List[str]] = None,
                            resume_step: Optional[dict] = None) -> bool:
        """Build+play `steps` (a junction sequence's step list, or the tail of
        one a Control Desk hold cut short) one at a time: build on a background
        thread, play each step as soon as it's ready. If the play loop ever
        catches up to the builder mid-sequence, _ensure_junction_holder puts a
        picture back up so the wait never shows black. The builder owns
        _fill_rendering_since (watchdog grace) — it extends it per step and
        clears it when the build finishes.

        If a Control Desk hold interrupts partway through a STEP that hadn't
        started building yet, the remaining step definitions (rebuilt fresh
        on resume) are stashed on self._pending_junction. If it interrupts
        MID-STEP — partway through a multi-file step's already-built `files`
        (an advert_break's spot list, coming_up's slides) — the UNPLAYED
        remainder of those exact files is stashed instead, as `resume_files`/
        `resume_step` here, and played back directly on resume (no rebuild).
        This matters now that adverts can be pre-resolved and FIXED for the
        day (see pre_resolved_adverts below): rebuilding an interrupted
        advert_break step used to just redraw a live, varied set, so
        replaying it from the top was harmless — with a fixed pre-resolved
        list, redoing the WHOLE step instead replayed already-aired adverts
        from the beginning (reported live 2026-07-26: "the same advert
        started playing" after a teletext hold). Either way, run()'s outer
        loop resumes via this same method once the hold clears, rather than
        the content silently vanishing.

        Any `advert_break` step in `steps` prefers `pre_resolved_adverts` —
        the actual advert files schedule_generator already picked at
        day-build time for the programme this junction introduces (see
        _resolve_day_adverts) — playing them back exactly as planned. Only
        when that's absent (a schedule built before this existed, or no
        schedule context at all) does it fall back to sizing dynamically,
        right before the step is built, to whatever room is actually
        available: for a mid-programme break, `break_budget_seconds` (the
        schedule's own slot-fill sizing for THIS break, from _play_break);
        for a programme junction, the live time left until `boundary`. Either
        way the live-draw fallback is capped at the configured
        break_target_seconds (a true ceiling — never exceeded) and shrunk
        further to leave room for whatever furniture steps still come after
        it in this sequence (an ident, coming-up slides…) — see
        _estimate_seq_step_seconds."""
        played = 0
        steps = self._with_bumper_roles(steps)

        # Finish an interrupted step's unplayed remainder FIRST — already
        # built, no rebuild — before the builder even starts on whatever
        # sequence steps still follow. See the docstring above for why this
        # matters now that adverts can be pre-resolved/fixed for the day.
        if resume_files:
            interrupted_resume = False
            resume_leftover: Optional[List[str]] = None
            for ridx, f in enumerate(resume_files):
                if self._stop.is_set() or self._hold_files is not None or _now_secs() >= boundary:
                    interrupted_resume = True
                    if self._hold_files is not None and not self._stop.is_set() and _now_secs() < boundary:
                        resume_leftover = resume_files[ridx:]
                    break
                if (resume_step and resume_step.get("possibility")
                        and self._no_room_for_optional(f, steps, boundary)):
                    continue
                if played == 0:
                    self._clear_hold_playback_state()
                self._play_seq_part(f, (resume_step or {}).get("hold"), resume_step or {}, boundary,
                                    moment=moment)
                played += 1
            if interrupted_resume:
                if resume_leftover:
                    self._pending_junction = {"moment": moment, "steps": steps,
                                              "resume_files": resume_leftover, "resume_step": resume_step,
                                              "boundary": boundary, "seq_name": seq_name,
                                              "break_budget_seconds": break_budget_seconds,
                                              "pre_resolved_adverts": pre_resolved_adverts}
                    logger.info("Junction '%s' sequence '%s' cut short by a Control Desk hold again "
                                "mid-resume — will resume once it clears", moment, seq_name)
                self._clear_hold_playback_state()
                if played == 0:
                    return False
                logger.info("Junction '%s' -> sequence '%s' (%d clips, partial resume)",
                            moment, seq_name, played)
                return True
            # Fully consumed — fall through to `steps` (whatever follows) normally.

        import queue as _queue
        q: "_queue.Queue" = _queue.Queue()
        _DONE = object()

        # The incoming programme's title, pinned for the whole life of the
        # builder thread below. Captured HERE, on the playout thread, while
        # _play_programme_junction's scope is still open — the builder outlives
        # it (see _junction_build_local).
        incoming_title = self._junction_next_title

        def _builder() -> None:
            self._junction_build_local.title = incoming_title
            # When everything built so far will have played: a clock is made
            # while the adverts before it are on, minutes ahead of its turn.
            plays_until = time.time()

            def _count(files: List[str], hold: Any) -> None:
                nonlocal plays_until
                plays_until = max(plays_until, time.time())
                for f in files:
                    secs = hold if isinstance(hold, (int, float)) and not isinstance(hold, bool) \
                        and hold > 0 else duration_cache.get_duration(str(f)) or 0.0
                    plays_until += secs + self._CLIP_CHANGEOVER_SECS

            # The opening bumper waits here until its adverts are known.
            held: List[tuple] = []
            try:
                for i, step in enumerate(steps):
                    if self._stop.is_set() or self._hold_files is not None:
                        break
                    # ...and stop at the boundary, like the play loop does. The
                    # play loop re-checks `boundary` before every item AND
                    # every file it takes off this queue, so once it is past
                    # NOTHING built from here on can ever reach air — building
                    # it anyway spends the serial synthesiser and an ffmpeg mux
                    # on a clip that is thrown away, in the minute when the
                    # programme that just started needs the box. Measured at
                    # the 13:45 junction on 2026-11-19: three weather cards and
                    # the closing ident were all built AFTER the 13:45:00
                    # boundary, costing four voice-over requests (all dropped)
                    # for nothing.
                    if _now_secs() >= boundary:
                        break
                    # An OPTIONAL step that isn't pre-built would block this
                    # serial builder on cold TTS while the holder loops on air —
                    # see _possibility_step_is_cold. Drop it instead; that is
                    # what marking it `possibility` asked for.
                    if self._possibility_step_is_cold(step):
                        # Building it here, even silent, was measured at 16-44s of
                        # blank screen a card (2026-12-09 20:59). It goes out at the
                        # next junction, by when the primer has finished it.
                        logger.info("Junction '%s': leaving out OPTIONAL step %d/%d (%s) - not "
                                    "ready in time", moment, i + 1, len(steps), step.get("type"))
                        q.put((i, step, []))
                        self._fill_rendering_since = time.time()
                        continue
                    is_ad_break = step.get("type") == "advert_break"
                    if is_ad_break:
                        self._junction_pre_resolved_adverts = pre_resolved_adverts
                        configured_max = float(_load_advert_rules().get("break_target_seconds", 150))
                        available = (float(break_budget_seconds) if (moment == "break"
                                     and break_budget_seconds is not None)
                                     else max(0.0, boundary - _now_secs()))
                        rest = steps[i + 1:]
                        required = sum(self._estimate_seq_step_seconds(s) for s in rest
                                       if not s.get("possibility"))
                        optional = sum(self._estimate_seq_step_seconds(s) for s in rest
                                       if s.get("possibility"))
                        # The REQUIRED steps BEFORE this one (fade, bumper) are
                        # built by the time we get here but have not necessarily
                        # AIRED yet — the builder runs ahead of the play loop —
                        # so their airtime still has to come out of `available`
                        # or the last advert can be guillotined mid-flow at the
                        # boundary. Charging them twice when they have already
                        # played costs a couple of seconds, in the safe
                        # direction.
                        before_required = sum(self._estimate_seq_step_seconds(s) for s in steps[:i]
                                              if not s.get("possibility"))
                        if pre_resolved_adverts:
                            # A PRE-RESOLVED list was already sized, at
                            # schedule-build time, against this junction's REAL
                            # room AND the configured break target — see
                            # schedule_generator._resolve_day_adverts, which
                            # sizes to `min(break_target_seconds, room -
                            # _junction_furniture_seconds)` and whose furniture
                            # figure deliberately EXCLUDES `possibility` steps.
                            # Re-applying break_target_seconds here, and then
                            # charging the plan for OPTIONAL furniture on top,
                            # made the planned list structurally unplayable at
                            # every junction: on 2026-07-29 the 10:00 junction
                            # was planned 13 spots / 354s into 413s of real room
                            # and this line handed the step a 282s ceiling
                            # (360 target - 78s of optional-step estimates), so
                            # 4 listed spots were dropped — silently — and the
                            # room they would have filled came back as generic
                            # gap-fill adverts from _fill_slack_to. Reserve only
                            # for what MUST still air; `available` (the live
                            # boundary) remains a hard cap, so this can never
                            # overrun the next programme.
                            self._advert_break_ceiling = max(0.0, available - required
                                                             - before_required)
                        else:
                            # Live draw: unchanged — required + optional is the
                            # same total the old single `reserve` sum produced.
                            self._advert_break_ceiling = max(0.0, min(available, configured_max)
                                                             - required - optional)
                    try:
                        # This step is on air the moment it is built, with the
                        # holder looping until it is — so its voice-over gets
                        # priority on the synthesiser, and is dropped rather
                        # than allowed to push the programme late.
                        self._junction_build_local.airs = plays_until
                        with self._voiceover_deadline(boundary):
                            files = self._build_sequence_step(step)
                        _count(files or [], step.get("hold"))
                    except Exception:  # noqa: BLE001
                        logger.exception("Junction sequence step failed: %r", step)
                        files = []
                    finally:
                        self._junction_build_local.airs = None
                        if is_ad_break:
                            self._advert_break_ceiling = None
                            self._junction_pre_resolved_adverts = None
                    if step.get("bumper_role") == "open" or (held and step.get("type") == "fade"):
                        held.append((i, step, files))
                        continue
                    for hi, hstep, hfiles in held:
                        q.put((hi, hstep, hfiles if files else []))
                    if held and not files:
                        logger.info("Junction '%s': no adverts to play - leaving out the bumper "
                                    "into them", moment)
                    held = []
                    if not files:
                        # A step that builds nothing contributes no airtime and
                        # used to do so in total silence — the sequence just
                        # came up short and the gap became slack fill. Name it.
                        logger.warning("Junction '%s' sequence step %d/%d (%s) built NOTHING — it "
                                       "airs nothing and its time becomes slack fill.%s",
                                       moment, i + 1, len(steps), step.get("type"),
                                       (" Its file is missing: %s" % step.get("path"))
                                       if step.get("path") else "")
                    q.put((i, step, files))
                    self._fill_rendering_since = time.time()   # progress — extend grace
            finally:
                self._fill_rendering_since = None
                q.put(_DONE)

        threading.Thread(target=_builder, daemon=True, name="junction-build").start()

        # Index (into `steps`) of the step currently being handled — tracked so
        # that if a Control Desk hold cuts this sequence short, whatever from
        # this point on hasn't fully aired can be picked back up once the hold
        # clears (see the pending-junction check near the top of run()),
        # instead of just vanishing — a hold used to leave the ad break/
        # coming-up/ident permanently unplayed with nothing in the log to show
        # for it (an interrupted run logged identically to a complete one).
        cut_short_from = None
        cut_short_display_step = None   # 1-indexed, for the log message only
        cut_short_resume_files: Optional[List[str]] = None
        cut_short_resume_step: Optional[dict] = None
        last_idx = -1                   # last step index taken off the queue
        while True:
            try:
                item = q.get(timeout=0.4)
            except _queue.Empty:
                # Caught up to the builder — keep a live picture up over the wait,
                # then wait for the next built step. NOTE the holder LOOPS, so a
                # long wait here shows the same ident/card over and over; the
                # wait is timed and logged so that is never invisible again.
                waited_from = time.time()
                # SAME RULE as the holder at entry (see _play_junction_sequence):
                # a mid-programme break covers only a genuine idle, because what
                # is already on screen is the programme itself, still running.
                # Cutting that to the holder is not a neutral act — the holder is
                # a blank screen (see _holder_file), so this line turned "the
                # film is a few seconds late into the break" into "the film
                # stopped dead and the screen went black".
                #
                # 2026-08-08 22:52 is exactly that: step 1/5 of the break stalled
                # on a poster lookup against a sick NAS, this blanked The China
                # Syndrome mid-scene, and it looped black for 49s until the
                # operator cut to Off air to get out of it — which abandoned the
                # junction and lost the whole break. Reported from the sofa as
                # "paused mid flow but no adverts".
                #
                # Letting the programme run a few seconds long instead is both
                # less visible and more honest: it says "we are still in the
                # film", which is true. It is also what already happens on every
                # healthy break — the good 23:34 break that night ran 0.35s over
                # this same wait.
                #
                # ...but that reasoning only holds WHILE THE PROGRAMME IS STILL
                # ON SCREEN. Once this sequence has aired a clip of its own
                # (`played > 0`) the film is already gone — what is up is the
                # last junction clip, and _play_step_clip leaves it FROZEN on
                # its final frame (keep-open). There is then nothing to protect,
                # and skipping the holder does not keep the film on air; it just
                # leaves a still frame up for as long as the build takes.
                #
                # Live 2026-08-21 09:12:32: a break played its bumper, then
                # waited 101s for the advert step to build. The bumper is
                # SILENT, so the operator got a blank, soundless screen and
                # asked whether a commercial was meant to be on. The log even
                # claimed "with the holder looping on screen throughout" — there
                # was no holder, by this rule. Earlier waits were 12-19s, short
                # enough that the frozen frame was never noticed.
                if (moment != "break" or played > 0
                        or self.mpv.get("path") is None):
                    self._ensure_junction_holder(moment, reason="the next step is still building")
                # BOUNDED, re-checking the same three escapes as every other
                # wait in playout. This was a bare q.get(): it blocks until the
                # builder produces, so a builder that is starved, wedged or
                # simply slower than the junction is long parked the play loop
                # here with the holder looping on air and NOTHING able to
                # interrupt it — not the boundary, not a Control Desk hold, not
                # the operator. That is precisely what an "ident loop" is from
                # the sofa. On 2026-08-04 the 09:42 junction sat on one ident
                # from 09:42:43 until the station was restarted at 09:47:40, and
                # the operator's own Off-air hold at 09:43:32 went unheard for
                # all of it — because this line never came back to look.
                #
                # Past the boundary the programme is already due, so the rest of
                # the junction is abandoned and run() gets on with it. A junction
                # that can't build in time should cost the viewer its trimmings,
                # not the programme.
                item = None
                while item is None:
                    if (self._stop.is_set() or self._hold_files is not None
                            or _now_secs() >= boundary):
                        break
                    try:
                        item = q.get(timeout=1.0)
                    except _queue.Empty:
                        if self._holder_pick is None and (moment != "break" or played > 0):
                            self._ensure_junction_holder(moment, reason="the card for it is made now")
                        continue
                waited = time.time() - waited_from
                if item is None:
                    resume_at = last_idx + 1
                    if (self._hold_files is not None and not self._stop.is_set()
                            and resume_at < len(steps)):
                        cut_short_from = resume_at
                        cut_short_display_step = resume_at + 1
                    logger.warning(
                        "Junction '%s' sequence '%s': gave up waiting for step %d/%d after %.0fs "
                        "with the holder looping on air — %s. Abandoning the rest of the sequence.",
                        moment, seq_name, resume_at + 1, len(steps), waited,
                        "playout is stopping" if self._stop.is_set()
                        else "a Control Desk hold took over" if self._hold_files is not None
                        else "the boundary passed and the programme is due")
                    break
                if waited >= 8.0:
                    over = _now_secs() - boundary
                    tail_note = (" — and that ran %ds PAST the %ds boundary" % (over, boundary)
                                 if over >= 0 else "")
                    (logger.warning if over >= 0 else logger.info)(
                        "Junction '%s' sequence '%s': waited %.0fs for a step to build, with the "
                        "holder looping on screen throughout%s", moment, seq_name, waited, tail_note)
            if item is _DONE:
                break
            if self._stop.is_set() or self._hold_files is not None or _now_secs() >= boundary:
                if self._hold_files is not None and not self._stop.is_set():
                    cut_short_from = item[0]
                    cut_short_display_step = item[0] + 1
                break
            idx, step, files = item
            last_idx = idx
            interrupted = False
            files_played_this_step = 0
            for f in files:
                if self._stop.is_set() or self._hold_files is not None or _now_secs() >= boundary:
                    interrupted = True
                    break
                if (step.get("possibility")
                        and self._no_room_for_optional(f, steps[idx + 1:], boundary)):
                    continue
                if step.get("bumper_role") == "close" and not self._junction_spots:
                    logger.info("Junction '%s': no adverts aired - leaving out the bumper that "
                                "closes them", moment)
                    continue
                if played == 0:
                    # First real clip: drop the holder's loop/keep-open/pause so
                    # its state can't leak into the clip. The holder keeps showing
                    # until this clip's own loadfile replaces it.
                    self._clear_hold_playback_state()
                # Name every clip AS IT AIRS. The sequence-level "(N clips)"
                # line only lands after the whole junction is over, so working
                # out what a viewer actually saw (2026-07-29 22:59: "three ETV
                # idents in a row, then the static 92 ident and half a voice
                # over") meant inferring it from step numbers, file durations
                # and cache mtimes. One line per clip makes the junction
                # readable straight off the log.
                logger.info("Junction '%s' clip %d: step %d/%d (%s) -> %s%s", moment, played + 1,
                            idx + 1, len(steps), step.get("type"), Path(str(f)).name,
                            self._vo_clip_note(str(f)))
                self._play_seq_part(f, step.get("hold"), step, boundary, moment=moment)
                played += 1
                files_played_this_step += 1
            if interrupted:
                # A genuine Control Desk hold (not app shutdown, not simply out
                # of time before the boundary) mid-step: resume THIS step from
                # its unplayed files (files_played_this_step already aired —
                # see docstring for why exact-remainder matters now), then
                # whatever sequence steps still follow, rebuilt fresh as usual.
                if self._hold_files is not None and not self._stop.is_set() and _now_secs() < boundary:
                    cut_short_from = idx + 1
                    cut_short_display_step = idx + 1
                    leftover = files[files_played_this_step:]
                    if leftover:
                        cut_short_resume_files = leftover
                        cut_short_resume_step = step
                break

        if cut_short_from is not None:
            self._pending_junction = {"moment": moment, "steps": steps[cut_short_from:],
                                      "resume_files": cut_short_resume_files,
                                      "resume_step": cut_short_resume_step,
                                      "boundary": boundary, "seq_name": seq_name,
                                      "break_budget_seconds": break_budget_seconds,
                                      "pre_resolved_adverts": pre_resolved_adverts}
            logger.info("Junction '%s' sequence '%s' cut short by a Control Desk hold at "
                        "step %d/%d — will resume once it clears", moment, seq_name,
                        cut_short_display_step, len(steps))

        # Safety net: never leave the holder's loop-file/keep-open/pause set on
        # the way out (e.g. we broke right after _ensure_junction_holder, or
        # nothing played) — a lingering loop-file would make the NEXT programme
        # loop forever. A played clip already cleared it via _play_step_clip, so
        # this is a no-op in the common case.
        self._clear_hold_playback_state()
        if played == 0:
            # Say WHY. This used to be a bare one-liner and reconstructing the
            # cause on 2026-07-28 meant correlating unrelated INFO lines by
            # hand. Almost always it is the third case: the boundary passed
            # while the steps were still building.
            over = _now_secs() - boundary
            # Report the interruption BEFORE reading anything into the clock.
            # Both remaining cases are inferences from `over`, and inside the
            # window the inference is "every step built empty" — which on
            # 2026-08-08 22:53 sent the diagnosis after missing advert files for
            # a break that was actually cut short mid-build by an Off-air hold.
            # A cause we KNOW beats one we deduce.
            if self._stop.is_set():
                why = "playout is stopping"
            elif self._hold_files is not None:
                why = ("a Control Desk hold took over before any step could air — "
                       "nothing here says the steps themselves are wrong")
            elif over >= 0:
                why = f"boundary already {over}s past — the build ran out of time"
            else:
                why = ("still inside the window — every step built empty "
                       "(missing files? empty media source?)")
            logger.warning("Junction sequence '%s' for %s produced nothing playable — %d step(s) %r, "
                           "now %ds vs boundary %ds (%s). Nothing was put to air for this junction.",
                           seq_name, moment, len(steps), [s.get("type") for s in steps],
                           _now_secs(), boundary, why)
            return False
        logger.info("Junction '%s' -> sequence '%s' (%d clips)", moment, seq_name, played)
        return True

    def _sustain_step_to(self, path: str, step: dict, boundary_secs: int) -> None:
        """Hold the final closedown step on screen, unbroken, until the day
        opens. Bounded by the same three escapes as the rest of playout: stop,
        a Control Desk hold taking over, and the wall clock reaching the day's
        open.

        For the fixed night-pages teletext loop the preferred path is
        _sustain_teletext_live: pages rendered fresh (live clock) as an overlay
        while ONE music track loops as the audio underneath, so the music never
        restarts between pages. If that can't run (no music source / teletext
        unresolvable) we fall back here to looping the pre-encoded clip
        seamlessly via mpv's own loop-file (music baked in, so it turns over
        with the clip) and rebuilding it every _SUSTAIN_REFRESH_SECS so the
        pages don't freeze at the first build."""
        if self._stop.is_set() or self._hold_files is not None:
            return
        # A standby last step (the "illusion of TV off" that hands the cores to
        # enrichment) holds black/static to the boundary with turbo enrichment.
        if bool(step) and step.get("type") == "standby":
            self._play_standby(step, path, boundary_secs, 0)
            return
        # Only the fixed night-pages teletext loop is worth the live overlay
        # treatment / periodic rebuild; a specific held page, testcard or clock
        # step is static.
        refreshable = bool(step) and step.get("type") == "teletext" and not step.get("page")
        if refreshable and self._sustain_teletext_live(step, boundary_secs):
            return
        self.mpv.loadfile(path)
        self._log_step_air(path, step or {"type": "card"}, time.time(), "closedown", finished=False)
        self.mpv.command("set_property", "loop-file", "inf")
        self._wait_playing()
        self._set_dog()
        next_refresh = _now_secs() + self._SUSTAIN_REFRESH_SECS
        sustain_ends_at = time.monotonic() + max(0, boundary_secs - _now_secs())
        try:
            while not self._stop.is_set() and self._hold_files is None:
                # Monotonic backstop, same reasoning as _fill_slack_to (cf62ecb):
                # `_now_secs()` is wall-clock only and resets to 0 at midnight,
                # so a boundary this side of it stops being reachable and the
                # hold runs into the next day with a dead picture up. Sits
                # alongside the wall-clock test, so it can only ever end a hold
                # earlier — and a boundary already on the new day's clock fails
                # the wall-clock test on the first pass either way.
                if (time.monotonic() >= sustain_ends_at
                        or _now_secs() >= boundary_secs or self.mpv.get("path") is None):
                    break
                if refreshable and _now_secs() >= next_refresh:
                    try:
                        fresh = next(iter(self._build_sequence_step(step)), None)
                    except Exception:  # noqa: BLE001 — never lose the picture to a rebuild
                        fresh = None
                    if fresh and fresh != path and self._safe_exists(fresh):
                        path = fresh
                        self.mpv.loadfile(path)
                        self.mpv.command("set_property", "loop-file", "inf")
                        self._wait_playing()
                        self._set_dog()
                    next_refresh = _now_secs() + self._SUSTAIN_REFRESH_SECS
                time.sleep(0.5)
        finally:
            self.mpv.command("set_property", "loop-file", "no")

    def _sustain_teletext_live(self, step: dict, boundary_secs: int) -> bool:
        """Closedown teletext, done LIVE. One backing-music track is loaded and
        looped as the audio (mpv loop-file on a single entry — never reloaded,
        so it never restarts between pages, only turns over at the track's own
        end), while the teletext pages are rendered fresh each time they come
        round and composited as a full-screen bitmap overlay (the same
        overlay-add/BGRA mechanism the DOG uses). So the header clock and page
        content stay current all night and the music runs unbroken underneath —
        rather than a pre-encoded clip whose baked-in audio restarts every loop.

        Returns False if it can't start (no night page resolves) — the caller then falls back to the
        pre-encoded loop clip. Once running it owns the screen until stop, a
        Control Desk hold, or the day's open, then always tears the overlay down
        (else it would sit over the first morning programme)."""
        try:
            import teletext, teletext_config
        except Exception:  # noqa: BLE001
            return False
        cfg = teletext_config.load_teletext_config()
        if not teletext_config.enabled(cfg):
            return False
        specs = self._live_teletext_specs(step, cfg)
        if not specs:
            return False
        # _pick_from_source, not get_random_from_source: the music under the text
        # service is this CHANNEL's music. The raw scanner call draws from the whole
        # box and would put the other station's backing track under this one's pages.
        tpath = teletext_config.music(cfg, self._pick_from_source if self._scanner is not None else lambda _s: None)
        quiet = not tpath or not self._safe_exists(tpath)
        if quiet:
            # A channel with no music of its own: the pages need something playing
            # under them, so it is silence. Clips of them held the "one moment" card
            # for a quarter of an hour, and took the memory the station needed.
            tpath = _silence()
            if not tpath:
                return False
        # Pre-flight the first page that RESOLVES, then tour the rest lazily.
        # The guarantee being kept is the original one — never cut to a
        # music-only black screen when teletext is unavailable — but the old
        # code bought it by resolving every page up front, which for a carousel
        # step is exactly the lag _start_teletext_carousel already warns about:
        # up to a dozen page builds, several of them a network fetch, sitting
        # between the fade and the first picture. One resolve proves teletext
        # is alive; a page that fails later in the tour simply leaves the
        # previous one on screen for another dwell.
        start = None
        for i, (pn, sp) in enumerate(specs):
            try:
                if teletext.resolve_page(pn, sp, scheduler=self._scheduler):
                    start = i
                    break
            except Exception:  # noqa: BLE001
                logger.exception("Live-teletext: page %s did not resolve", pn)
        if start is None:
            return False
        if self._stop.is_set() or self._hold_files is not None:
            return True
        logger.info("Closedown: live teletext (%d pages, from p%d) over looping '%s'",
                    len(specs), specs[start][0], Path(tpath).name)
        self._now = {"title": "Closedown", "type": "closedown"}
        # Music is the audio carrier; its own file has no useful picture, so the
        # DOG comes off and the full-screen page overlay covers everything.
        self._clear_dog()
        self.mpv.loadfile(tpath)
        # One track after another, all night, and round again: a single song
        # used to repeat until morning.
        source = str(cfg.get("music_source") or "").strip()
        more = ([] if quiet else self._other_tracks(source, tpath) if source
                else [t for t in teletext_config.our_music() if t != tpath])
        for t in more:
            self.mpv.command("loadfile", t, "append")
        self.mpv.command("set_property", "loop-playlist", "inf" if more else "no")
        self.mpv.command("set_property", "loop-file", "no" if more else "inf")
        # The backing track is a music VIDEO and we want only its sound. Its
        # own picture was on screen for the moment between this load and the
        # first page overlay — "it shows the start of the video for ceefax
        # music before showing our teletext... it only needs the audio from
        # that video" (live 2026-08-06). With no video track there is nothing
        # to show, so the gap is black rather than someone else's programme.
        self.mpv.command("set_property", "vid", "no")
        self._wait_playing()
        self._reacquire_audio()
        sw = int(self.mpv.get("osd-width") or 1920)
        sh = int(self.mpv.get("osd-height") or 1080)
        ovid = 1   # DOG uses overlay id 0; keep the page on its own id
        # Per-page dwell from the step's "seconds per page" (default _TELETEXT_PAGE_SECS).
        try:
            dwell = float(step.get("seconds")) if step and step.get("seconds") else self._TELETEXT_PAGE_SECS
        except (TypeError, ValueError):
            dwell = self._TELETEXT_PAGE_SECS
        dwell = max(1.0, dwell)
        carousel_ends_at = time.monotonic() + max(0, boundary_secs - _now_secs())
        try:
            idx = start
            while not self._stop.is_set() and self._hold_files is None:
                # Monotonic backstop, same reasoning as _fill_slack_to (cf62ecb):
                # `_now_secs()` is wall-clock only and resets to 0 at midnight,
                # so a boundary this side of it stops being reachable and the
                # hold runs into the next day with a dead picture up. Sits
                # alongside the wall-clock test, so it can only ever end a hold
                # earlier — and a boundary already on the new day's clock fails
                # the wall-clock test on the first pass either way.
                if (time.monotonic() >= carousel_ends_at
                        or _now_secs() >= boundary_secs or self._music_gone(more)):
                    break
                # Rebuild the rotation each time round. The list is derived from
                # the news feed — how many stories there are and how many
                # subpages each runs to — and it was being computed ONCE, at the
                # moment the sign-off started. Build it while the feed is still
                # cold (every service restart, which is when a closedown
                # typically re-enters) and every story reports a single subpage,
                # so the night tours 301, 302, 303 one page each and never shows
                # the rest of any article. Re-expanding per cycle costs one pass
                # over cached feed data and also picks up stories that arrive
                # overnight. Keeps the old list if the rebuild comes back empty.
                if idx and idx % len(specs) == 0:
                    try:
                        fresh = self._live_teletext_specs(step, cfg)
                        if fresh and fresh != specs:
                            logger.info("Live teletext: rotation refreshed, %d -> %d page(s)",
                                        len(specs), len(fresh))
                            specs = fresh
                            idx = 0
                    except Exception:  # noqa: BLE001 — never lose the overlay to this
                        logger.debug("Live teletext: could not refresh the rotation", exc_info=True)
                pn, sp = specs[idx % len(specs)]
                idx += 1
                bgra = self._teletext_page_bgra(pn, sp, sw, sh)
                if bgra:
                    raw = self._overlay_bytes("/tmp/tvstation-teletext.bgra", bgra)
                    self.mpv.command("overlay-remove", ovid)
                    self.mpv.command("overlay-add", ovid, 0, 0, raw, 0, "bgra", sw, sh, sw * 4)
                # Monotonic too: a page up at midnight never came down.
                end = min(time.monotonic() + dwell, carousel_ends_at)
                while not self._stop.is_set() and self._hold_files is None:
                    if time.monotonic() >= end or _now_secs() >= boundary_secs or self._music_gone(more):
                        break
                    time.sleep(0.3)
            return True
        finally:
            self.mpv.command("overlay-remove", ovid)   # never leave it over the next programme
            self.mpv.command("set_property", "loop-file", "no")
            if more:        # nor the rest of the music after it
                self.mpv.command("set_property", "loop-playlist", "no")
                self.mpv.command("playlist-clear")
            # ...and never leave the video track off: the day opens on a real
            # programme, and it would play as sound over a black screen.
            self.mpv.command("set_property", "vid", "auto")

    def _other_tracks(self, source: str, first: str) -> List[str]:
        """The source's other tracks this channel may use, in a new order."""
        try:
            found = {i["path"] for i in self._scanner.get_eligible(source) or []
                     if i.get("path") and self._channel_allows(i["path"])}
            rest = sorted(p for p in found - {first} if self._safe_exists(p))
            random.shuffle(rest)
            return rest[:100]
        except Exception:  # noqa: BLE001 - the one track will do
            logger.debug("Live teletext: no more tracks from %r", source, exc_info=True)
            return []

    def _music_gone(self, more: List[str]) -> bool:
        """Nothing is playing any more. Between two tracks that is so for a
        moment, and is not the end of the music."""
        if self.mpv.get("path") is not None:
            return False
        if more:
            time.sleep(1.0)
            return self.mpv.get("path") is None
        return True

    def _reacquire_audio(self) -> None:
        """Close and reopen mpv's audio chain so ALSA/HDMI re-locks.

        Coming off the sign-off's MUTED fade straight onto the backing track,
        mpv reported a healthy 48kHz stereo stream to the right HDMI device,
        with the audio clock advancing — and the TV played nothing ("theres no
        audio", live 2026-08-06). Cycling the track restored it instantly, so
        the stream was fine and the DEVICE had not come back up. Same HDMI
        re-acquire the silent-remux work of 2026-08-04 was about, approached
        from the other side.

        Never raises: silence is bad, but losing the sign-off is worse."""
        try:
            aid = self.mpv.get("aid")
            if not isinstance(aid, int) or aid < 1:
                aid = 1
            self.mpv.command("set_property", "aid", "no")
            time.sleep(0.3)
            self.mpv.command("set_property", "aid", aid)
        except Exception:  # noqa: BLE001
            logger.exception("Could not re-acquire the audio device")

    def _live_teletext_specs(self, step: dict, cfg: dict) -> List[Tuple[int, int]]:
        """The (page, subpage) pairs _sustain_teletext_live tours, in order.

        A step that names a page wins: the carousel page means there what it
        means on the keypad and in _build_sequence_step — tour that range —
        and any other page is simply itself. Otherwise it is teletext_config's
        night_pages, expanded exactly as the pre-encoded closedown clip
        expands them (_expand_night_specs: the news index followed by every
        current story and each of its subpages, 200/400 per subpage). The live
        overlay used to tour the RAW night_pages, four entries against the
        clip's twenty-odd, which is what "the carousel isn't advancing"
        looked like on screen.

        Never raises. The caller reads an empty list as "can't run" and falls
        back to the pre-encoded clip, which is the safe direction to fail."""
        import teletext_config
        page = self._step_page(step)
        if page:
            try:
                span = self._carousel_range_for(int(page))
            except (TypeError, ValueError):
                span = None
            if span:
                # Every page that exists in the range, each followed by ALL of
                # its subpages, under the same caps as the sequence-step tour --
                # see _carousel_tour_specs.
                first, last = span
                return self._carousel_tour_specs(first, last)
            try:
                return [(int(page), int(step.get("subpage") or 1))]
            except (TypeError, ValueError):
                logger.warning("Live-teletext: step page %r subpage %r is not a page number",
                               page, step.get("subpage"))
                return []
        specs = teletext_config.night_pages(cfg)
        if not specs:
            return []
        try:
            from playout.teletext_video import _expand_night_specs
            return _expand_night_specs(specs, self._scheduler) or specs
        except Exception:  # noqa: BLE001
            # A feed that won't answer must not cost us the overlay entirely —
            # the unexpanded list is still a perfectly good night's rotation.
            logger.exception("Live-teletext: could not expand the night pages")
            return specs

    def _step_page(self, step: Any) -> Optional[int]:
        """The page a sequence's teletext step names, or None to go round the
        channel's overnight pages: also when the page it names is not in this
        channel's service. A sequence that says 399 was made when every channel
        had headlines at 300, and they are one a channel can now do without."""
        try:
            page = int((step or {}).get("page") or 0)
        except (AttributeError, TypeError, ValueError):
            return None
        if not page or self._carousel_range_for(page):
            return page or None
        try:
            import teletext
            if teletext.resolve_page(page, 1, scheduler=self._scheduler):
                return page
        except Exception:  # noqa: BLE001 — as if it had resolved: the caller copes
            return page
        logger.info("Teletext step: this channel has no page %s, so its overnight pages go round instead", page)
        return None

    def _carousel_tour_specs(self, first: int, last: int) -> List[Tuple[int, int]]:
        """Every (page, subpage) the rolling news carousel tours over
        `first`-`last`: each page that RESOLVES, followed by all of its
        subpages, under the same caps the pre-encoded sequence step applies
        (_SEQ_CAROUSEL_MAX_PAGES pages, _SEQ_CAROUSEL_MAX_CLIPS subpages in
        all, and never starting an article it can't finish) so the live tour
        and its fallback clip stand for the same thing.

        Operator, 2026-11-16: "ensure it rotates both through the pages, but
        also each pages sub pages". The live closedown toured
        [(p, 1) for p in 301..312]: the first subpage of each story only, and
        the first twelve NUMBERS whether or not a story was there (a missing
        one just left the previous page up for another dwell). Logged as
        "live teletext (12 pages, from p301)" every night, while the clip
        version of the same step logged 37-40 clips including subpages."""
        import teletext
        out: List[Tuple[int, int]] = []
        pages = 0
        for p in range(first, last + 1):
            if pages >= self._SEQ_CAROUSEL_MAX_PAGES or len(out) >= self._SEQ_CAROUSEL_MAX_CLIPS:
                break
            try:
                data = teletext.resolve_page(p, 1, scheduler=self._scheduler)
            except Exception:  # noqa: BLE001 — one bad page costs only that page
                logger.debug("Carousel: page %s did not resolve", p, exc_info=True)
                data = None
            if not data:
                continue
            try:
                total = max(1, int(data.get("total_subpages") or 1))
            except (TypeError, ValueError):
                total = 1
            # Same rule as the clip builder: don't start an article the cap
            # won't let us finish (unless nothing is in yet).
            if out and len(out) + total > self._SEQ_CAROUSEL_MAX_CLIPS:
                break
            out.extend((p, s) for s in range(1, min(total, self._SEQ_CAROUSEL_MAX_CLIPS) + 1))
            pages += 1
        return out

    def _teletext_page_bgra(self, page_num: int, subpage: int, sw: int, sh: int) -> Optional[bytes]:
        """Render one teletext page fresh (current clock/content) and return it
        as full-screen BGRA bytes: the page scaled to fit sw×sh, centred on
        black, in the byte order mpv's overlay-add wants (same as the DOG)."""
        try:
            import teletext
            data = teletext.resolve_page(page_num, subpage, scheduler=self._scheduler)
            if not data:
                return None
            from PIL import Image
            # reveal=False: concealed text stays concealed on air. render_page
            # defaults to True, which suits the EDITOR (you need to see what you
            # are writing) but is exactly wrong for broadcast — the point of
            # {conceal} is that the answer is hidden until a viewer presses
            # Reveal, and rendering it revealed gives away every quiz answer.
            img = teletext.render_page(page_num, data["title"], data["rows"], subpage=subpage,
                                       total_subpages=data["total_subpages"],
                                       fastext=data["fastext"],
                                       fastext_labels=data.get("fastext_labels"),
                                       reveal=False).convert("RGB")
            iw, ih = img.size
            scale = min(sw / iw, sh / ih)
            nw, nh = max(1, int(iw * scale)), max(1, int(ih * scale))
            canvas = Image.new("RGB", (sw, sh), (0, 0, 0))
            canvas.paste(img.resize((nw, nh)), ((sw - nw) // 2, (sh - nh) // 2))
            r, g, b = canvas.split()
            a = Image.new("L", (sw, sh), 255)
            return Image.merge("RGBA", (b, g, r, a)).tobytes()
        except Exception:  # noqa: BLE001
            logger.exception("Live teletext page %s render failed", page_num)
            return None

    def _play_fade(self, seconds: Any, boundary_secs: int) -> None:
        """A real fade-to-BLACK transition. The step used to just hard-cut to a
        black clip (which reads as a cut, not a fade); instead ramp mpv's
        brightness down on whatever picture is currently on screen (the previous
        step, or the holding card), then land on a genuine black clip and
        restore brightness so the next step plays normally. If mpv is idle (no
        picture to fade) it's just a brief black. Brightness is always restored
        (finally) so an interrupted fade can't leave the channel dimmed."""
        try:
            secs = max(0.2, float(seconds))
        except (TypeError, ValueError):
            secs = 0.5
        try:
            if self.mpv.get("path") is not None and not self._stop.is_set() and self._hold_files is None:
                self.mpv.command("set_property", "pause", "yes")   # hold the frame while we dim it
                n = max(6, int(secs / 0.06))
                for i in range(1, n + 1):
                    if self._stop.is_set() or self._hold_files is not None or _now_secs() >= boundary_secs:
                        break
                    self.mpv.command("set_property", "brightness", round(-100 * i / n))
                    time.sleep(secs / n)
            black = _ensure_blackout_clip(0.5)
            if black:
                self.mpv.loadfile(black)
                self._wait_playing()
        finally:
            self.mpv.command("set_property", "brightness", 0)
            self.mpv.command("set_property", "pause", "no")

    def _play_standby(self, step: dict, path: str, boundary_secs: int, hold: Any) -> None:
        """A low-power STANDBY step: hold a black screen (frozen frame — near
        zero decode) or looping TV static on output while signalling enrichment
        to use every core (set_turbo) — the "illusion of TV off / dead channel"
        that turns idle overnight time into housekeeping (break scans,
        classification). Held to its hold/boundary like any step (hold None or 0
        = fill to the boundary, which is the usual standby placement). Turbo is
        ALWAYS cleared on the way out, so real programming resuming reclaims the
        CPU. No DOG on a dead channel."""
        mode = (step.get("mode") or "black").lower()
        try:
            h = float(hold) if hold is not None else 0.0
        except (TypeError, ValueError):
            h = 0.0
        target = boundary_secs if h <= 0 else min(boundary_secs, _now_secs() + h)
        standby_ends_at = time.monotonic() + max(0, target - _now_secs())
        try:
            import enrichment
            enrichment.set_turbo(True)
        except Exception:  # noqa: BLE001
            logger.exception("Standby: could not enable enrichment turbo")
        logger.info("Standby (%s) on screen — enrichment turbo, held to boundary", mode)
        try:
            self.mpv.loadfile(path)
            if mode == "static":
                self.mpv.command("set_property", "loop-file", "inf")   # loop the snow
            else:
                self.mpv.command("set_property", "keep-open", "yes")   # freeze one black frame
            self._wait_playing()
            self._clear_dog()
            while not self._stop.is_set() and self._hold_files is None:
                # Monotonic backstop, same reasoning as _fill_slack_to (cf62ecb):
                # `_now_secs()` is wall-clock only and resets to 0 at midnight,
                # so a boundary this side of it stops being reachable and the
                # hold runs into the next day with a dead picture up. Sits
                # alongside the wall-clock test, so it can only ever end a hold
                # earlier — and a boundary already on the new day's clock fails
                # the wall-clock test on the first pass either way.
                if (time.monotonic() >= standby_ends_at
                        or _now_secs() >= target or self.mpv.get("path") is None):
                    break
                time.sleep(0.5)
        finally:
            try:
                import enrichment
                enrichment.set_turbo(False)
            except Exception:  # noqa: BLE001
                pass
            self.mpv.command("set_property", "loop-file", "no")
            self.mpv.command("set_property", "keep-open", "yes")

    def _play_step_clip(self, path: str, boundary_secs: int, hold: Any,
                        loop_held: bool = False, start: float = 0.0) -> None:
        """Play one sequence-step clip for its hold, from `start` seconds in. `hold`: None = the clip's
        natural length (play once to eof); a positive number = hold that many
        seconds; 0 = hold to the junction boundary. When the hold OUTLASTS the
        clip: `loop_held` True re-plays it (a teletext clip keeps CYCLING its
        pages for the whole hold); otherwise the last frame is frozen (mpv
        keep-open) — the real-TV "card/ident held under the announcement" look
        (#17). Always bounded by the junction boundary, so a step can't overrun
        the next programme."""
        if hold is None:
            self._load_and_hold(path, boundary_secs, max_seconds=self._clip_hold_cap(path))
            return
        try:
            h = float(hold)
        except (TypeError, ValueError):
            self._load_and_hold(path, boundary_secs, max_seconds=self._clip_hold_cap(path))
            return
        target = boundary_secs if h <= 0 else min(boundary_secs, _now_secs() + h)
        clip_ends_at = time.monotonic() + max(0, target - _now_secs())
        self._clip_gone_since = None
        self.mpv.loadfile(path)
        # loop_held: keep cycling the clip (teletext pages) for the hold; else
        # freeze the last frame at eof.
        self.mpv.command("set_property", "loop-file" if loop_held else "keep-open",
                         "inf" if loop_held else "yes")
        self._wait_playing()
        if start > 0:
            self.mpv.command("seek", start, "absolute")
        self._set_dog()
        try:
            while not self._stop.is_set() and self._hold_files is None:
                # Monotonic backstop, same reasoning as _fill_slack_to (cf62ecb):
                # `_now_secs()` is wall-clock only and resets to 0 at midnight,
                # so a boundary this side of it stops being reachable and the
                # hold runs into the next day with a dead picture up. Sits
                # alongside the wall-clock test, so it can only ever end a hold
                # earlier — and a boundary already on the new day's clock fails
                # the wall-clock test on the first pass either way.
                if (time.monotonic() >= clip_ends_at
                        or _now_secs() >= target):
                    break
                if self.mpv.get("path") is not None:
                    self._clip_gone_since = None
                elif self._clip_over(path):
                    break
                time.sleep(0.3)
        finally:
            self.mpv.command("set_property", "keep-open", "yes")
            self.mpv.command("set_property", "loop-file", "no")
            self.mpv.command("set_property", "pause", "no")

    # A sign-off takes up to a minute to make. Begun with less than this left, it
    # was still going when the day should have opened (Coast, 2026-12-31 09:00).
    _CLOSEDOWN_LEAST_SECS = 90

    _tuned_gen: Optional[int] = None

    def _channel_left(self) -> bool:
        """Has the channel been changed since the run loop tuned in? A hold says so
        too, but is gone in seconds: making an opening's clock took longer, and the
        old channel's closedown went out on the new one (1 January 2027, 03:03)."""
        return self._tuned_gen is not None and self._tuned_gen != self._channel_gen

    def _hold_closedown(self, until: int) -> None:
        """Closed down, to `until`: the closedown sequence (Producer > Junction
        sequences) if one is set, else the test card. This is the one place a
        test card is right."""
        if self._channel_left():
            return
        self._closing_down = True
        try:
            if self._graphics_config().get("dog_hide_closedown"):
                self._set_dog()             # the last programme's may still be up
            self._closed_until(until)
        finally:
            self._closing_down = False

    def _closed_until(self, until: int) -> None:
        # "24:00" is a time the clock never shows: a closedown begun before
        # midnight held the test card through the next day as well.
        ends = time.monotonic() + max(0, until - _now_secs())
        if (until - _now_secs() >= self._CLOSEDOWN_LEAST_SECS
                and self._play_junction_sequence("closedown", until, loop=True)):
            return
        holder = self._testcard_file()
        if holder and not self._stop.is_set() and self._hold_files is None:
            self.mpv.loadfile(holder)
            self._log_step_air(holder, {"type": "testcard", "title": "Test card"}, time.time(),
                               "closedown", finished=False)
            self._set_dog()
        self._now = {"title": "Closedown", "type": "closedown"}
        while (holder and not self._stop.is_set() and self._hold_files is None and _now_secs() < until
               and time.monotonic() < ends):
            self._load_and_hold(holder, until,
                                max_seconds=min(self._SLACK_CARD_SECONDS + 5, ends - time.monotonic() + 1))

    def _fill_slack_to(self, next_slot_secs: int, slots: List[dict], idx: int,
                       adverts_only: bool = False, no_adverts: bool = False):
        """Hold a between-programmes card until the next slot's scheduled start.
        Called after a slot's own content has finished; if it finished early
        this keeps the channel on its published times (no cumulative early
        drift) and turns the spare time into a proper trailer rather than
        starting the next programme ahead of its listing. Bounded by the same
        three escapes as the rest of playout: stop, a Control Desk hold taking
        over, and the wall clock reaching the boundary."""
        if self._stop.is_set() or self._hold_files is not None:
            return
        if _now_secs() >= next_slot_secs - self._SLACK_FILL_MIN_SECS:
            return
        # A closedown slot (the overnight gap before the day opens) holds the
        # test card, not a "coming up next" trailer for a programme that's still
        # hours away.
        is_closedown = (slots[idx].get("type") == "closedown") if 0 <= idx < len(slots) else False
        # Another station's turn that is over (channel_share.py) is not a closedown.
        if is_closedown and slots[idx].get("away") and _now_secs() // 60 >= slots[idx]["away"]["to"]:
            is_closedown = False
        # ...but a leading 00:00 "closedown" row that exists ONLY to cover
        # YESTERDAY's overrunning last programme is not a sign-off at all — the
        # day opens the moment it ends (schedule_generator's `min_start_min`
        # leading closedown: Tue's 22:30 film ran to 00:47, so Wed's listing
        # begins "00:00 closedown 47 min, 00:47 programme"). Once the overrun
        # has actually finished, treating the leftover minutes as a real
        # closedown fired a whole sign-off — including the multi-minute
        # teletext-loop build — in the middle of the night's programming: live
        # 2026-07-29, the film ended 00:39:12, the closedown build then held a
        # TEST CARD until 00:54:03 and the 00:47 slot started 7 minutes late.
        # Fill those minutes as an ordinary between-programmes gap instead.
        if is_closedown and self._overrun_cover_until and next_slot_secs <= self._overrun_cover_until:
            logger.info("The 00:00 closedown row only covers yesterday's overrun (to %02d:%02d) — "
                        "filling the %ds left as a normal gap, not signing off",
                        self._overrun_cover_until // 3600, (self._overrun_cover_until % 3600) // 60,
                        max(0, next_slot_secs - _now_secs()))
            is_closedown = False
        if is_closedown:
            # Past the overrun-cover exclusion above, this is a REAL sign-off:
            # no programme is on air any more, so the channel has no programme
            # context. `_current_programme` is only ever rewritten by a
            # PROGRAMME slot (the `is_prog` guard in the slot loop) and was
            # never cleared by anything, so the last film's name stayed in
            # /api/system-status's `programme_context` — which is exactly what
            # the UI puts in "on air now" — for the whole overnight. Live
            # 2026-08-06: the banner read "Contac" (finished 02:20) over a
            # closedown that had been to air for two hours, with the small
            # "🌙 Closedown" sub-banner underneath contradicting it.
            self._current_programme = None
            self._closedown_carried = bool(slots[idx].get("carried"))
            self._closedown_slot = slots[idx]
            opening = self._opening_for(next_slot_secs, slots, idx)
            if self._channel_left():
                return
            if opening:
                # The closedown ends early by the opening's length.
                self._prepare_opening(opening, slots, idx)
                if _now_secs() < opening["starts"] - self._SLACK_FILL_MIN_SECS:
                    self._hold_closedown(opening["starts"])
                if self._channel_left() or self._play_opening(opening) or self._stop.is_set() or self._hold_files is not None:
                    return
                if next_slot_secs - _now_secs() < self._CLOSEDOWN_LEAST_SECS:
                    # Joined too late for it to be made. The ordinary junction
                    # would have to be made as well, and the programme wait.
                    logger.warning("Opening: joined too late for it, so the day opens on its first programme")
                    self._mark_junction_aired_for(next_slot_secs)
                    self._opening_card_until(opening, next_slot_secs)
                    self.mpv.command("set_property", "loop-file", "no")
                    return
                logger.warning("Opening: nothing to put out, so the day opens on the ordinary junction")
            else:
                self._ready_for_opening(next_slot_secs, slots, idx)
            self._hold_closedown(next_slot_secs)
            return
        gap = int(next_slot_secs - _now_secs())
        if gap > self._SLACK_GAP_WARN_SECS:
            nxt_t = slots[idx + 1].get("time") if idx + 1 < len(slots) else "?"
            logger.warning("Large %ds slack gap before %s — filling with a continuity routine "
                           "(check the schedule for a hole)", gap, nxt_t)
        # A between-programmes gap: alternate a CAPPED advert run (<= 6 min) with
        # REAL content (a short programme that fits, else a promo/coming-up card,
        # else a station ident) until the boundary. An advert run is never longer
        # than 6 minutes and a test card is NEVER shown here (user requirement).
        self._now = {"title": "Coming up next", "type": "continuity"}
        if not adverts_only and self._fill_as_chosen(next_slot_secs):
            return
        logger.info("Filling %ds to the next slot (capped ad runs + real infill)", gap)
        rules = _load_advert_rules()
        # The schedule may have already resolved this exact gap's adverts at
        # build time (schedule_generator._pad_to_nice_start's "gap_fill_adverts"
        # on the NEXT slot) — consumed once, on the first ad run below, instead
        # of drawing fresh; only a gap bigger than one capped run (rare) falls
        # through to a live draw for its later rounds.
        resolved_gap_adverts: List[str] = []
        # Set by the build when this gap's advertising was cut short to keep the
        # clock hour inside its ceiling (schedule_generator._HourAdvertBudget).
        # Without honouring it, the live draw below would immediately give back
        # every second the ceiling took — the hour would go out over the limit
        # anyway, and the schedule would be lying about what aired.
        gap_ads_capped = False
        if idx + 1 < len(slots):
            resolved_gap_adverts = [p for p in (slots[idx + 1].get("gap_fill_adverts") or [])
                                    if p and p not in self._junction_spots_aired
                                    and self._safe_exists(p)]
            gap_ads_capped = bool(slots[idx + 1].get("gap_ads_capped"))
        # THE FILL MUST NOT OUTLIVE THE DAY IT WAS SIZED FOR. Every loop below
        # compares `_now_secs()` against `next_slot_secs`, and `_now_secs()` is
        # wall-clock only (seconds since midnight, no date), so it RESETS TO 0 at
        # midnight while the target stays where it was. For the day's last slot
        # that target is its own midnight — 86400 — and the tests then read
        # `0 < 86400`, true for all but the last seconds of the following day.
        #
        # Live 2026-08-19/20, Channel B: the running order ran out at 21:05
        # ("Large 10442s slack gap before ?" — 75958 + 10442 = 86400 exactly),
        # the fill worked normally for two hours, then midnight passed during an
        # advert run and it kept going for FIFTEEN HOURS — 1,886 spots, 12.5
        # hours of advert airtime, no programme at all, Kellogg's Corn Flakes 47
        # times. It stopped only because the operator changed channel, which
        # trips the `_hold_files` exit by luck rather than by design.
        #
        # A MONOTONIC deadline, fixed once here, is the backstop: it cannot wrap,
        # go backwards, or be moved by an NTP step. It sits ALONGSIDE the
        # existing wall-clock tests rather than replacing them, so nothing about
        # an ordinary same-day gap changes — this can only ever end a fill
        # earlier, never later. Guarding the outer loop alone is NOT enough and
        # was measured failing: `ad_deadline` is itself derived from
        # next_slot_secs, so the INNER advert loop traps first and the outer
        # condition never gets re-evaluated.
        #
        # Breaking out is the whole fix. The run loop recomposes on its next
        # pass, and at midnight there is a new day's running order to recompose
        # from. (The caller at the end-of-slot fill has a related check — see
        # `datetime.now().date() != tuned_date` there, citing the same "Large
        # 85320s slack gap before ?" from 2026-08-09 — but it can only ask
        # whether midnight passed BEFORE the fill began, not during it.)
        from playout.advert_planner import pif_limit
        had = list(getattr(self, "_junction_spots_aired", None) or ()) if adverts_only else []
        pif_max, pifs_run = pif_limit(rules), self._pifs_among(had)
        # A break that has already had its adverts takes information films next.
        break_done = adverts_only and self._spots_seconds(had) >= float(
            rules.get("break_target_seconds") or 150)

        def _pifs_then_adverts() -> List[str]:
            """Information films up to the setting, then any adverts the hour
            still has room for, then what _more_pifs says."""
            room = ad_deadline - _now_secs()
            got = self._pick_pifs(room, limit=min(3, pif_max - pifs_run)) if pifs_run < pif_max else []
            if not got:
                spare = min(room, self._spare_advert_room(rules, slots, idx))
                got = self._pick_break_adverts(rules, spare, pifs_in=pif_max) if spare >= 10.0 else []
            return got or self._more_pifs(ad_deadline, pifs_run, next_slot_secs, pif_max)

        fill_ends_at = time.monotonic() + max(0, next_slot_secs - _now_secs())
        ident_fallbacks = 0    # see the note by _play_slack_infill's call below
        # PROGRAMME FIRST. An ad run first meant a
        # six-minute run straight after the junction's own break, and by the
        # time a programme was looked for only a couple of minutes were left —
        # too short for anything: live 2026-12-13 19:21 on Channel A, Surprise
        # Surprise ran 4 minutes of a 15-minute slot and the 8.4 minutes left
        # (12 with the break) were all adverts. The longest thing that fits the
        # whole gap goes first; adverts cover what is left after it.
        #
        # Booked adverts are KEPT: the programme is sized to the gap less their
        # running time, and they air after it — the Rundown's own order (the gap
        # row, then the gap's adverts, then the junction).
        def _booked_secs() -> float:
            return sum((duration_cache.get_duration(p) or 0) + self._CLIP_CHANGEOVER_SECS
                       for p in resolved_gap_adverts)
        if not adverts_only and next_slot_secs - _now_secs() - 5 - _booked_secs() >= self._SLACK_MIN_SECS:
            self._play_slack_infill(next_slot_secs, slots, idx, programme_only=True,
                                    reserve_secs=_booked_secs())
        while not self._stop.is_set() and self._hold_files is None \
                and time.monotonic() < fill_ends_at - self._SLACK_FILL_MIN_SECS \
                and _now_secs() < next_slot_secs - self._SLACK_FILL_MIN_SECS:
            # 1) A capped advert run.
            ad_deadline = min(next_slot_secs, _now_secs() + self._SLACK_AD_RUN_MAX_SECS)
            if no_adverts:
                ad_deadline = _now_secs()       # see the junction: no break, no adverts
            ran_something = False
            while not self._stop.is_set() and self._hold_files is None \
                    and time.monotonic() < fill_ends_at and _now_secs() < ad_deadline:
                # The booked list is struck off SPOT BY SPOT as each one airs,
                # not handed over whole. It used to be swapped out in one go and
                # the remainder dropped, so an ad run hitting its 6-minute cap
                # abandoned everything it hadn't reached and the rest of the gap
                # fell back to a live draw — and, when the bag had nothing that
                # fit, to a last-resort ident. Live 2026-07-30 16:56: a 468s gap
                # (longer than one capped run by design) put an ident to air
                # despite the whole gap having been booked at build time.
                # Anything skipped for not fitting THIS run stays booked, since
                # the next run gets a fresh window it may well fit.
                booked_run = bool(resolved_gap_adverts)
                if booked_run:
                    picks = list(resolved_gap_adverts)
                elif gap_ads_capped:
                    # The hour is spent. Fall through to the real-content infill
                    # below rather than drawing more spots — this is the one
                    # case where having nothing booked is the plan, not a hole.
                    # Public information films are not adverts, so they may go.
                    # So may adverts the hour turns out to have room for.
                    picks = _pifs_then_adverts()
                else:
                    picks = ((self._pick_pifs(ad_deadline - _now_secs(), limit=min(3, pif_max - pifs_run))
                              if break_done and pifs_run < pif_max else [])
                             or self._gap_adverts(rules, slots, idx, pifs_run)
                             or self._more_pifs(ad_deadline, pifs_run, next_slot_secs, pif_max))
                # Spare seconds this run's spots can't use get spread BETWEEN
                # them as short black beats rather than pooling into one lump at
                # the end — that leftover is what used to reach for an
                # unscheduled ident. Capped per gap (operator preference: "no
                # more than a couple of extra seconds in between adverts"), and
                # rounded to half a second so _ensure_blackout_clip's cache stays
                # to a handful of files rather than one per arbitrary length.
                spacing = 0.0
                if picks:
                    window = min(next_slot_secs, _now_secs() + self._SLACK_AD_RUN_MAX_SECS) - _now_secs()
                    fits = [d for d in (duration_cache.get_duration(p) or 0 for p in picks)
                            if 0 < d <= window]
                    if fits and window - sum(fits) > 0:
                        share = (window - sum(fits)) / len(fits)
                        # Prefer the 3s beat; stretch to 4 only when 3 would
                        # leave some of the residue unabsorbed (see the
                        # constants) — that leftover is what starts the next
                        # programme early.
                        cap = (self._SPOT_SPACING_HARD_MAX_SECS
                               if share > self._SPOT_SPACING_MAX_SECS
                               else self._SPOT_SPACING_MAX_SECS)
                        spacing = round(min(cap, share) * 2) / 2.0
                if not picks:
                    break
                played_this_batch = False
                for p in picks:
                    if (self._stop.is_set() or self._hold_files is not None
                            or time.monotonic() >= fill_ends_at or _now_secs() >= ad_deadline):
                        break
                    # Don't START a spot that can't FINISH before the boundary —
                    # reported live: an advert got cut off mid-flow exactly at a
                    # programme's start time. This loop only checked the boundary
                    # BEFORE loading each spot, never whether the spot's OWN
                    # length would actually fit in what's left, so a spot loaded
                    # with (say) 20s remaining just played until _load_and_hold's
                    # own boundary chopped it. Skip it instead — the OUTER
                    # while-loop's own boundary check (or the real-content-infill
                    # step right after) takes over; a brief static beat is far
                    # less jarring than a truncated ad.
                    remaining = ad_deadline - _now_secs()
                    p_secs = duration_cache.get_duration(p) or 0
                    # Two limits, and only one of them may be overshot. The ad
                    # run's own cap can give a few seconds; the next slot can't.
                    # This used to allow the slack against both, so a spot up to
                    # 6s too long was started and then chopped at the boundary.
                    needs = p_secs + self._CLIP_CHANGEOVER_SECS
                    if p_secs and (needs > remaining + _SPOT_FIT_SLACK_SECS
                                   or needs > next_slot_secs - _now_secs() + 1):
                        continue
                    self._log_air("advert", p, context="gap fill")
                    # +2: the sums are in whole seconds; don't clip the last word.
                    self._load_and_hold(p, next_slot_secs + 2 if p_secs else ad_deadline,
                                        max_seconds=self._clip_hold_cap(p))
                    self._note_spot(p)
                    pifs_run += self._pifs_among([p])
                    if booked_run:
                        try:
                            resolved_gap_adverts.remove(p)
                        except ValueError:
                            pass
                    ran_something = True
                    played_this_batch = True
                    if spacing >= 0.5 and _now_secs() < ad_deadline - spacing:
                        beat = _ensure_blackout_clip(spacing)
                        if beat:
                            self._load_and_hold(beat, ad_deadline, max_seconds=int(spacing) + 2)
                if not played_this_batch:
                    # Nothing in this whole batch fit what's left — stop trying
                    # rather than hot-loop re-drawing batches every pass with no
                    # sleep in between (the remaining gap is too small for any
                    # advert in the library).
                    break
            # 2) Real content between ad runs (never a test card).
            if _now_secs() >= next_slot_secs - self._SLACK_FILL_MIN_SECS:
                break
            if adverts_only:
                # Inside a break: more adverts or nothing. A run that played
                # goes round again; one that found nothing that fits ends it.
                if not ran_something:
                    return
                continue
            # The station ident is _play_slack_infill's LAST resort. In a short
            # gap where no advert is short enough to fit and nothing real is
            # either, every pass of this loop fell through to that ident — so
            # the same 10s ident went out three or four times back to back
            # ("when the ETV ident played, it did so several times over in
            # succession", 2026-07-27). Allow it once per gap; after that the
            # loop below just holds on the last frame for the remainder, which
            # is what _SLACK_FILL_MIN_SECS's "brief hold-on-last-frame beat"
            # always intended.
            if self._play_slack_infill(next_slot_secs, slots, idx,
                                       allow_ident=(ident_fallbacks == 0),
                                       reserve_secs=_booked_secs()):
                ran_something = True
                if self._slack_used_ident:
                    ident_fallbacks += 1
            if not ran_something:
                # Neither an advert nor any real content fits what's left, and
                # there is no card to fall back on any more. Don't sit here
                # holding the last frame until the boundary — GIVE THE TIME
                # BACK and let the run loop start the next programme early
                # (operator, 2026-08-03: "if you cant make up the time by
                # filling with adverts as its currently set to do, there should
                # be no holding in between programmes"). The seconds saved
                # accumulate across the day and are absorbed by the overnight
                # closedown, which is where the teletext card lives.
                logger.info("Slack fill: %ds still to run to %02d:%02d and nothing left that fits "
                            "(advert allowance spent, no short programme small enough) — rolling "
                            "straight into the next programme rather than holding",
                            max(0, next_slot_secs - _now_secs()),
                            (next_slot_secs // 3600) % 24, (next_slot_secs % 3600) // 60)
                return

    # Programme-ish sources slack-fill may draw real content from, best first.
    # NOT adverts/idents/bumpers/music — those aren't programming.
    _SLACK_CONTENT_TYPES = ("programme", "program", "programs", "film", "films")
    # Nothing under two minutes is a programme. Live 2026-12-11 18:27, Channel A
    # filled a 90s gap with "7e9r1l1ZdT4 - You've Been Framed.mp4": a 65s
    # religious commentary uploaded to YouTube under that title, filed into the
    # show's folder by an old download batch. A stray short in a programme
    # folder is far more likely to be a mislabelled clip, trailer or titles
    # sequence than real content; the shortest genuine items (cartoons) run
    # about six minutes.
    #
    # Raised from two minutes to four: the library holds two to four items
    # between three and four minutes long, so every gap of that size put the
    # same one out (Happy Birthday Donald Duck, 16 times in 13 days). Public
    # information films cover those.
    _SLACK_MIN_SECS = 240.0
    _FILLER_REST_SECS = 3 * 86400.0       # a filler stays off this long if anything else fits
    _FILLER_REPEAT_SECS = 12 * 3600.0     # and never comes back sooner than this
    # A filler shorter than this goes into the next programme on its ident. A
    # full break either side of a cartoon was more advert than cartoon.
    _FILLER_SECOND_BREAK_SECS = 900.0
    # Release samples and disc extras are not programmes. Film folders carry
    # them ("...Sample.mkv", "Sample/", "Featurettes/"), and once the pool was
    # warm from startup a short gap took the longest one that fitted: live
    # 2026-12-10 19:55, Channel B aired "The Many Meanings of Fuck!" (a
    # Featurettes extra from The Family, before the watershed) and then a
    # one-minute release sample that froze on its last frame until 20:00.
    _SLACK_JUNK_RE = re.compile(
        r"/(?:samples?|featurettes?|extras|behind the scenes|deleted scenes|"
        r"trailers?|interviews|bonus|other)/"
        r"|[-._ ]sample\.[a-z0-9]+$", re.IGNORECASE)

    @classmethod
    def _slack_junk(cls, path: str) -> bool:
        return bool(cls._SLACK_JUNK_RE.search(path or ""))
    _SLACK_POOL_TTL = 900.0     # rebuild the eligible-programme pool every 15 min

    def _slack_candidates(self) -> List[tuple]:
        """(duration, path) for every enabled, watershed-clear programme/film the
        slack filler may use, longest first.

        Walking every source's item list takes ~55s on this library, so it is
        NEVER done on the playout thread — this returns whatever pool was last
        built (possibly empty) and kicks off a background rebuild when it's
        stale. _pick_slack_short falls back to cheap random draws until the
        first pool lands, so a cold start still fills the gap, just less well.
        Same "slow work belongs on a background thread" rule that the junction
        builder and VO priming follow; a minute-long freeze here would black
        the output."""
        now = time.time()
        pool = getattr(self, "_slack_pool", None) or []
        built_at = getattr(self, "_slack_pool_at", 0.0)
        if now - built_at >= self._SLACK_POOL_TTL and not getattr(self, "_slack_pool_building", False):
            self._slack_pool_building = True
            threading.Thread(target=self._build_slack_pool, daemon=True,
                             name="slack-pool").start()
        return pool

    def _build_slack_pool(self) -> None:
        """The slow walk, off the playout thread. See _slack_candidates."""
        pool: List[tuple] = []
        self._load_filler_history()
        try:
            # Content an "only at this time" rule keeps to its own daypart (the
            # local news) is never gap-fill: the pool is built once and reused
            # for an hour, so it can't be judged against the time it airs.
            try:
                import rules_engine
                excl = rules_engine.exclusive_tags()
            except Exception:  # noqa: BLE001
                excl = set()
            for name, source in self._channel_sources().items():
                if not source.get("enabled", True):
                    continue
                if (source.get("type") or "").lower() not in self._SLACK_CONTENT_TYPES:
                    continue
                # "background music" is typed `program` on this station but is
                # backing audio, not programming - never put it out as filler.
                if "music" in (name or "").lower():
                    continue
                for item in self._scanner.get_items_with_metadata(name) or []:
                    path = item.get("path")
                    meta = item.get("metadata") or {}
                    if not path or meta.get("disabled") or self._slack_junk(path):
                        continue
                    if meta.get("no_filler"):
                        continue          # Library > Edit > On air: never a gap filler
                    if excl and any(str(t).strip().lower() in excl for t in (meta.get("tags") or [])):
                        continue
                    if not self._channel_allows(path):
                        continue
                    if not self._watershed_ok_now(meta):
                        continue
                    # Gap fill plays a file straight through, which would air
                    # an inserted break that a scheduled showing leaves out.
                    if inserted_breaks.accepted_spans(path):
                        continue
                    d = duration_cache.get_duration(path, probe=False)
                    if d and d >= self._SLACK_MIN_SECS:
                        pool.append((d, path))
            pool.sort(reverse=True)
            self._slack_pool = pool
            self._slack_pool_at = time.time()
            logger.info("Slack-fill pool rebuilt: %d eligible programme(s)", len(pool))
        except Exception:  # noqa: BLE001
            logger.exception("Slack-fill candidate scan failed")
        finally:
            self._slack_pool_building = False

    @staticmethod
    def _watershed_ok_now(meta: dict) -> bool:
        """Is this item allowed on air right now? Delegates to the project's own
        rules_engine.watershed_ok, which knows the real vocabulary
        (after_21 / before_19 / any_time) AND applies the rating rules from
        Rules & Dayparts - so an 18-rated title is blocked pre-watershed even
        when its own watershed field is unset. Filler is real programming going
        out on air, so it must clear the same bar the scheduler uses; before
        this the picker offered an 18-rated title as daytime gap-fill (caught
        while testing 2026-07-27)."""
        try:
            import rules_engine
            now = datetime.now()
            mins = now.hour * 60 + now.minute
            return (rules_engine.watershed_reason(meta, mins) is None
                    and not rules_engine.childrens_too_late(meta, mins))
        except Exception:  # noqa: BLE001
            return False   # can't prove it's safe -> don't air it as filler

    def _pick_slack_short(self, max_secs: int) -> Optional[str]:
        """The longest real library programme that still fits in `max_secs` —
        REAL content to break up a slack-fill ad run.

        This used to take 10 RANDOM draws from a single source ("cartoons" if
        that source exists, else "programs"). On this station there is no
        cartoons source, so it drew at random from the main programme library
        where most items are 25-50 minutes; as the gap shrank almost nothing
        fitted, the draws came up empty, and _play_slack_infill fell all the way
        through to a ~20s ident. On air that was a 6-minute ad run, 20 seconds
        of ident, another 6-minute ad run — the reported "stuck in an advert
        loop" (2026-07-27). See [[slot-duration-vs-real-content-drift]].

        Now it picks from a cached, watershed-filtered pool (_slack_candidates)
        and prefers the longest thing that fits, so a big hole is filled with
        programming rather than repeated ad runs. Recently used paths are
        skipped so a long gap doesn't replay the same short twice."""
        if max_secs < self._SLACK_MIN_SECS:
            return None
        import gap_fill
        way = gap_fill.load()["with"]
        if way != "library":
            fits = [x for x in (gap_fill.pieces() if way == "only" else []) if x[0] <= max_secs]
            return max(fits)[1] if fits else None
        recent = getattr(self, "_slack_recent", None)
        if recent is None:
            recent = self._slack_recent = []
        last = self._filler_history()
        now = time.time()
        pool = self._slack_candidates()
        fits = [(d, p) for (d, p) in pool
                if d <= max_secs and p not in recent
                and now - last.get(p, 0.0) >= self._FILLER_REPEAT_SECS]
        if not fits:
            # Pool not built yet (first gap after a restart) - fall back to the
            # cheap random sampling this used to do, so a cold start still puts
            # SOMETHING real up instead of dropping straight to an ident.
            return None if pool else self._pick_slack_short_sampled(max_secs, recent)
        import random as _r
        rested = [f for f in fits if now - last.get(f[1], 0.0) >= self._FILLER_REST_SECS]
        if rested:
            # Anything nearly as long as the best fit, not only the top five.
            best = max(d for d, _p in rested)
            d, path = _r.choice([f for f in rested if f[0] >= best * 0.8])
        else:
            d, path = min(fits, key=lambda f: last.get(f[1], 0.0))      # longest off air
        if not self._safe_exists(path):
            return None
        recent.append(path)
        del recent[:-12]
        logger.info("Slack fill: real programme %s (%.1f min, gap allows %.1f min)",
                    Path(path).name, d / 60, max_secs / 60)
        return path

    def _filler_history(self) -> Dict[str, float]:
        """When each programme last went out, on either channel, from the as-run
        log: the running player's own memory was twelve picks long and gone at
        every restart. Read by the pool builder, never on the playout thread."""
        return getattr(self, "_filler_last_aired", None) or {}

    def _load_filler_history(self) -> None:
        import json as _json
        import playout_log
        last: Dict[str, float] = {}
        try:
            with open(playout_log._LOG_PATH, errors="replace") as f:
                for line in f:
                    if '"program"' not in line:
                        continue
                    try:
                        e = _json.loads(line)
                    except ValueError:
                        continue
                    if e.get("kind") == "program" and e.get("path"):
                        last[e["path"]] = max(last.get(e["path"], 0.0), float(e.get("ts") or 0.0))
        except OSError:
            return
        for p, t in self._filler_history().items():
            last[p] = max(last.get(p, 0.0), t)
        self._filler_last_aired = last

    def _pick_slack_short_sampled(self, max_secs: int, recent: list) -> Optional[str]:
        """Cheap best-effort pick used only while the proper pool is still
        building: a handful of random draws from the programme sources, cached
        durations only. Deliberately cheap rather than thorough - it runs on the
        playout thread."""
        import random as _r
        names = [n for n, s in self._channel_sources().items()
                 if s.get("enabled", True)
                 and (s.get("type") or "").lower() in self._SLACK_CONTENT_TYPES
                 and "music" not in (n or "").lower()]
        if not names:
            return None
        for _ in range(12):
            drawn_from = _r.choice(names)
            try:
                item = self._scanner.get_random_from_source(drawn_from)
            except Exception:  # noqa: BLE001
                return None
            path = (item or {}).get("path")
            meta = (item or {}).get("metadata") or {}
            if not path or path in recent or meta.get("disabled") or self._slack_junk(path):
                continue
            try:
                import rules_engine
                if rules_engine.exclusive_violation(meta.get("tags"), datetime.now().strftime("%A").lower(),
                                                    _now_secs() // 60):
                    continue
            except Exception:  # noqa: BLE001
                pass
            if not self._channel_allows(path):
                continue
            if not self._watershed_ok_now(meta):
                continue
            if inserted_breaks.accepted_spans(path):
                continue      # see the other gap-fill picker: played straight through
            d = duration_cache.get_duration(path, probe=False)
            if d and self._SLACK_MIN_SECS <= d <= max_secs and self._safe_exists(path):
                recent.append(path)
                del recent[:-12]
                # The SOURCE is named, not just the file. "Channel B is filling
                # with programming it shouldn't have" was reported 2026-08-13
                # and turned out to be a line-up question — `local news` is in
                # that channel's sources whole, and every file in it is the
                # other station's regional news. The log said which FILE and so
                # answered none of that; naming the source it was drawn from
                # makes the next one self-evident.
                logger.info("Slack fill (sampled): %s from %r (%.1f min)",
                            Path(path).name, drawn_from, d / 60)
                return path
        return None

    def _fill_as_chosen(self, next_slot_secs: int) -> bool:
        """Fill with nothing but what the channel's own setting says (gap_fill.py), round and
        round until the next slot. False if it has no such setting, or nothing there to play."""
        import gap_fill
        way = gap_fill.load()["with"]
        if way not in ("only", "cards"):
            return False
        last = self._chosen_last = getattr(self, "_chosen_last", None) or {}
        have, played = gap_fill.pieces(), False
        ends = time.monotonic() + max(0, next_slot_secs - _now_secs())      # as in _fill_slack_to: the clock goes back to nought
        while (not self._stop.is_set() and self._hold_files is None
               and time.monotonic() < ends - self._SLACK_FILL_MIN_SECS and _now_secs() < next_slot_secs - self._SLACK_FILL_MIN_SECS):
            left = next_slot_secs - _now_secs()
            got = gap_fill.choose([x for x in have if self._safe_exists(x[1])], left, last)
            if not got:
                return played
            secs, p = got
            began = last[p] = time.time()
            self._now = {"title": gap_fill.station_name() if way == "cards" else Path(p).stem, "type": "program", "unscheduled": True}
            self._current_programme = dict(self._now)
            logger.info("Filling as the channel is set to: %s (%.0fs of %ds)", Path(p).name, min(secs, left), left)
            self._log_step_air(p, {"type": "programme"}, began, "gap fill", finished=False)
            self._load_and_hold(p, next_slot_secs, max_seconds=int(min(secs, left)) + 5)
            played = True
            if time.time() - began < 1.0:               # it would not play: not round and round on that
                have = [x for x in have if x[1] != p]
        return played

    def _slack_programme_for(self, secs: float) -> Tuple[Optional[str], float]:
        """A filler programme for `secs` of gap, and its length — picked AHEAD,
        so a break can be topped up with adverts to exactly what it leaves
        (see _play_programme_junction_inner). (None, 0) when nothing fits."""
        if secs - 5 < self._SLACK_MIN_SECS:
            return None, 0.0
        p = self._pick_slack_short(int(secs - 5))
        if not p:
            return None, 0.0
        return p, float(duration_cache.get_duration(p) or 0.0) + self._CLIP_CHANGEOVER_SECS

    def _air_slack_programme(self, p: str, next_slot_secs: int) -> None:
        """Put a filler programme to air, held no later than `next_slot_secs`."""
        remaining = max(0, next_slot_secs - _now_secs())
        self._filler_last_aired = {**self._filler_history(), p: time.time()}
        # Own up to what is actually on screen. `_current_programme` is
        # otherwise only ever rewritten by a scheduled PROGRAMME slot, so an
        # unscheduled fill left the LAST real programme's name sitting in
        # /api/system-status's programme_context — which is what the "On Air
        # Now" card reads. Live 2026-08-09: the card said "The China
        # Syndrome" for the hour of Titanic that followed it, the film
        # having finished at 00:21. Exactly the fault the closedown clear
        # fixed on 2026-08-06, from the other direction — that one had
        # nothing to put there, this one does.
        #
        # `unscheduled` marks it as fill: it is genuinely on air, but no
        # listing planned it, and the UI should not imply one did.
        # _guess_title strips release-scene junk ("Titanic.1997.HDTV.1080p
        # .x264.YIFY" -> "Titanic"); neither title_utils.clean_title nor the
        # UI's own cleanTitle does, and this name goes straight on the card.
        # Pure string work, no I/O — safe on the playout thread.
        try:
            from subtitle_fetch import _guess_title
            from title_utils import clean_title
            fill_title = clean_title(_guess_title(p)) or Path(p).stem
        except Exception:  # noqa: BLE001 — a label is never worth the gap
            fill_title = Path(p).stem
        self._now = {"title": fill_title, "type": "program", "unscheduled": True}
        self._current_programme = {"title": fill_title, "type": "program",
                                   "unscheduled": True}
        # Written as it STARTS, like a scheduled programme: logged at the
        # end, a five-minute filler was missing from the as-run log for the
        # whole time it was on air (live 2026-12-13 19:54, Channel B).
        self._log_step_air(p, {"type": "programme"}, time.time(), "gap fill",
                           finished=False)
        self._load_and_hold(p, next_slot_secs, max_seconds=remaining + 5)

    def _play_slack_infill(self, next_slot_secs: int, slots: List[dict], idx: int,
                           allow_ident: bool = True, programme_only: bool = False,
                           reserve_secs: float = 0.0) -> bool:
        """One piece of REAL content between slack-fill ad runs: a short
        programme that fits, else a promo/coming-up slide, else a station ident.
        NEVER a test card. Returns whether something was played.

        `allow_ident=False` withholds the last-resort ident so a gap that has
        already used one doesn't put the same ident out again and again — see
        the caller. Sets `self._slack_used_ident` so the caller can tell which
        fallback actually ran."""
        self._slack_used_ident = False
        remaining = next_slot_secs - _now_secs()
        if remaining < self._SLACK_FILL_MIN_SECS:
            return False
        # `reserve_secs` is airtime already promised to booked adverts that have
        # still to air in this gap: the programme is sized to fit around them.
        p = self._pick_slack_short(int(remaining - 5 - max(0.0, reserve_secs)))
        if p:
            self._air_slack_programme(p, next_slot_secs)
            return True
        if programme_only:
            return False
        try:
            for f in (self._slack_evening_slides(slots, idx) or []):
                if self._stop.is_set() or self._hold_files is not None or _now_secs() >= next_slot_secs:
                    break
                t0 = time.time()
                self._load_and_hold(f, next_slot_secs, max_seconds=self._clip_hold_cap(f))
                self._log_step_air(f, {"type": "card"}, t0, "gap fill")
                return True
        except Exception:  # noqa: BLE001
            logger.exception("Slack promo infill failed")
        # Nothing real fits. There is deliberately NO fallback below this line.
        #
        # An ident is a SCHEDULED thing — it marks a real change of programme,
        # placed by the sequence builder. Reaching for one here to plug a few
        # spare seconds put idents on air that nothing had planned (operator
        # preference 2026-07-30: "I'd rather only the one plays when it's
        # scheduled to").
        #
        # A continuity CARD used to cover the remainder instead (2026-08-02:
        # "the most important is that there ARE NO BLACK GAPS"). It stopped the
        # black, but it replaced it with the other thing the operator doesn't
        # want to see — a caption sitting on screen mid-afternoon, sometimes for
        # minutes, sometimes immediately after the ident for the programme it
        # was delaying. The rule now (operator, 2026-08-03) is that a gap the
        # ADVERTS can't make up isn't held at all: "there should be no holding
        # in between programmes". Returning False tells _fill_slack_to it has
        # run out of things to air, and it rolls straight into the next
        # programme. The time that saves accumulates through the day and lands
        # in the overnight closedown, which is teletext, which is where the
        # operator wants it.
        return False

    def _wait_playing(self, timeout: float = 8.0) -> bool:
        """Block until mpv reports it's actually got something loaded
        (time-pos becomes available), or `timeout` elapses. Returns whether
        it did — a caller about to seek needs to know, since a seek fired
        before mpv's opened the file is silently dropped rather than queued
        for once it's ready (confirmed live: mpv replies "error running
        command" and playback just starts from 0)."""
        deadline = time.time() + timeout
        while time.time() < deadline and not self._stop.is_set():
            if self.mpv.get("time-pos") is not None:
                return True
            time.sleep(0.1)
        return False

    def _first_file(self) -> bool:
        """Whether the file about to be loaded is the first of a channel just changed to.
        If it is, the last channel's logo comes off here: the new one is not put up until
        it is drawn, and TVS's has 31 frames (1 January 2027: Nightwave's stayed on it)."""
        joining, self._joining = getattr(self, "_joining", False), False
        if joining:
            self._clear_dog()
        return joining

    def _open_at(self, path: str, at: float) -> None:
        """Load `path` and have it playing from `at`.

        A new channel's first file is opened AT the place, because the old
        channel may still be on screen: opened at the beginning and then moved,
        it showed the start of the programme for a moment first."""
        joining = self._first_file()
        self.mpv.loadfile(path, **({"start": at} if joining and at > 0.5 else {}))
        if at > 0.5:
            self._seek_when_ready(at, opened_there=joining)
        else:
            self._wait_playing()

    def _seek_when_ready(self, seconds: float, max_wait: float = 60.0, opened_there: bool = False) -> None:
        """Seek to `seconds` once mpv's actually opened the current file,
        not on the normal ~8s _wait_playing schedule — a stalled NAS mount
        can make opening a file take far longer than that (confirmed live:
        several minutes during a real CIFS reconnect), and a scheduled
        resume mid-programme is exactly the case that can't afford to
        silently fall back to playing from the start when that happens.
        Also verifies the seek actually landed and retries once if not,
        since an early-but-not-early-enough seek has failed silently
        before even after mpv reports a live position."""
        if not seconds or seconds <= 0.5:
            return
        if not self._wait_playing(timeout=max_wait):
            logger.warning("Still nothing loaded after %.0fs — can't seek +%.0fs in; "
                           "file may be stuck opening over a stalled mount", max_wait, seconds)
            return
        if opened_there and abs(float(self.mpv.get("time-pos") or 0.0) - seconds) < 10:
            return
        self.mpv.seek_abs(seconds)
        time.sleep(0.3)
        pos = self.mpv.get("time-pos")
        if pos is not None and pos < seconds - 5:
            logger.warning("Seek to +%.0fs didn't land (at %.1fs) — retrying once", seconds, pos)
            self.mpv.seek_abs(seconds)

    def stop(self):
        self._stop.set()
        self._running = False
        self.mpv.stop()

    def set_sound_device(self, device: str) -> bool:
        """Move the sound to another socket while the programme carries on. True
        if the player took it; False means it needs a restart to pick it up.

        The soundtrack is taken off and put back around the move. The volume
        levelling filter (dynaudnorm) works about 15 seconds ahead; changing
        the device alone throws that away, and mpv then plays SILENCE until
        the picture has caught up. Measured 26 Dec 2026: 16.6s without sound,
        0.6s this way, for under a second's pause in the picture."""
        device = device or "auto"
        if self.mpv.get("audio-device") == device:
            return True
        aid = self.mpv.get("aid")
        cycle = isinstance(aid, int) and not isinstance(aid, bool) and aid > 0
        if cycle:
            self.mpv.command("set_property", "aid", "no")
        try:
            r = self.mpv.command("set_property", "audio-device", device)
        finally:
            if cycle:
                self.mpv.command("set_property", "aid", aid)
        return bool(r) and r.get("error") == "success"

    def restart_player(self):
        """Stop and restart the loop so mpv relaunches with updated display
        settings; it re-tunes to the current wall-clock position (~2-5s blip)."""
        self.stop()
        if self._thread:
            self._thread.join(timeout=6)
        self.start()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    dp = DirectPlayout()
    try:
        dp.run()
    except KeyboardInterrupt:
        dp.stop()
