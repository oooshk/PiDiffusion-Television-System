"""Configurable voice-over system: which TTS voice speaks continuity lines.

Also the single place that knows how to resolve a line of continuity text
down to a playable audio file, so every call site (continuity_voice.py,
advert_planner.py, evening_promo.py) shares one code path.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path("config/voiceover_config.json")

def _resolved_config_path() -> Path:
    """Voice-over settings for this channel, falling back to the shared file.

    Resolved per CALL, not cached at import: a channel change moves the file,
    and a constant captured at startup would pin the station to whichever
    channel happened to boot first. See channels.config_path."""
    try:
        import channels
        return Path(channels.config_path("voiceover_config.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _CONFIG_PATH


def _write_config_path() -> Path:
    """Where a SAVE goes. Reads fall back to the shared file; a write must not,
    or editing one channel would overwrite another's. See
    channels.config_write_path."""
    try:
        import channels
        return Path(channels.config_write_path("voiceover_config.json"))
    except Exception:  # noqa: BLE001
        return _CONFIG_PATH

_TTS_MODELS_DIR = Path("tts_models")

_DEFAULTS = {
    "provider": "kokoro",
    "voice": "bm_george",
    "speaking_rate": 1.0,
    # Mix the spoken line onto an ident/promo's own audio (ducked) instead of
    # showing it as a separate caption card — see asset_pipeline.normalize_asset's
    # voiceover_audio param and advert_planner.py's build_break/build_closedown.
    "overlay_enabled": True,
    "overlay_duck_db": -18.0,
    # SHORT IDENTS. A line laid one beat into a short ident ducks its music for
    # almost all of it (the 6.3s Channel A Christmas ident). For a short ident:
    #   "after"       the jingle plays out at full level, then the voice comes
    #                 in over its held final frame;
    #   "last_second" the voice comes in for the jingle's last second only, so
    #                 the music ducks only then;
    #   "off"         as every other ident: voice one beat in, music ducked.
    # Short = the ident runs under short_ident_seconds, or the line would leave
    # under 2s of its music in the clear. See playout/vo_timing.py.
    "short_ident_vo": "after",
    "short_ident_seconds": 7.0,
    # Presenter SHIFT ROTA — a different announcer voice takes over at set times,
    # like a real studio changeover. Each entry: {from:"HH:MM", to:"HH:MM",
    # voice:"<id>", days:["monday",...]|null, speaking_rate:<float>|absent}.
    # The first matching shift for "now" wins; outside every shift the default
    # `voice` above is used. Empty = one voice all day (the classic
    # single-announcer behaviour). A shift's speaking_rate is its presenter's
    # own delivery pace; absent means "use the global speaking_rate".
    "vo_shifts": [],
    # HOW EACH ANNOUNCER SOUNDS: {"<voice id>": {pitch, jumpy, echo}}, see
    # voice_style.py. Kept by voice, so it goes with them round the rota.
    "voice_styles": {},
    # LATE ANNOUNCER LINES. Synthesis is serial and costs 45-60s a line on this
    # box, so a junction that needs a line nobody primed can be left holding a
    # looping ident while it waits (measured 2026-08-05: 141s). With this on,
    # the junction's own line jumps the synthesis queue ahead of speculative
    # priming, and any line that still can't be ready in time is abandoned —
    # the card airs without the announcer instead of the picture stalling.
    # Every drop is recorded on the Analysis page's violations table.
    # Turn it OFF to get the old behaviour back: the junction waits, however
    # long that takes, and always gets its line.
    "drop_late_voiceovers": True,
    # Hard cap on how long ONE on-air step may wait for the synthesiser, even
    # when the junction's own boundary is further out. The boundary is the real
    # deadline; this is the operator's patience.
    "voiceover_max_wait_seconds": 20.0,
    # CLOSING IDENT OVERRUN. The ident/card that announces the next programme is
    # timed to land ON its start, and anything still running at that moment is
    # cut — which lands mid-sentence when the spoken line runs longer than the
    # junction budgeted for it (live 2026-08-06 11:04: "the last ~5.5s will be
    # cut"; 2026-08-07 16:51: an 8.4s ident with 7.1s of room). The ident's
    # picture already stretches itself to fit the voice — see
    # asset_pipeline.normalize_asset's freeze_extend — so what's missing is
    # permission to finish, not length. This many seconds of grace are allowed
    # PAST the programme's start so the announcer gets his last words out; the
    # programme then begins that much later. Applies only to the closing
    # ident/card, never to the body of a junction. 0 = off (cut on the boundary,
    # exactly as before).
    "closing_ident_overrun_seconds": 4.0,
    # Optional LLM-written lines for the "coming up next" and evening promo
    # slots (the two already built ahead-of-time on a background thread — see
    # playout/llm_script.py). Off by default; base_url is never hardcoded to
    # one machine so any local Ollama-compatible server can be pointed at.
    "script_generation": {
        "enabled": False,
        "base_url": "http://localhost:11434",
        # A second server may be set for the whole station (script_writers.py).
        # Which this channel asks first, and whether the other one is asked when
        # that one cannot be reached or writes a line that will not do.
        "prefer": "main",
        "fallback": True,
        "model": "qwen2.5:1.5b",
        # Generous: Ollama unloads an idle model after ~10min (OLLAMA_KEEP_ALIVE)
        # and reloading it on a Pi can itself take ~10s before inference even
        # starts — since this only ever runs on a background priming thread
        # (never blocking playout), there's no cost to waiting it out rather
        # than discarding a cold start as a spurious fallback.
        # Measured on a real station: a warm generation takes 2-10s and a cold
        # one adds ~10s of model load on top, so the old 12s cut off perfectly
        # good replies. Nothing waits on this — it runs on a priming thread well
        # ahead of air — so a generous ceiling costs nothing and a mean one
        # silently swaps the written line for a stock phrase.
        "timeout_s": 30.0,
        "temperature": 0.8,
        # Empty = use playout.llm_script.DEFAULT_SYSTEM_PROMPT. Editable in
        # the UI so the operator can change tone/persona/delivery (e.g. ask
        # for punchier, more excited phrasing) — this REPLACES the default
        # wholesale rather than being appended to it, so what's shown in the
        # UI is always exactly what's sent to the model.
        "system_prompt": "",
    },
}

# Kokoro voice ids encode accent in the prefix (bf/bm British, af/am
# American female/male). British voices listed first — this is ETV.
_KOKORO_VOICES = [
    {"id": "bm_george", "label": "George (British, male — classic announcer)"},
    {"id": "bm_lewis", "label": "Lewis (British, male)"},
    {"id": "bm_daniel", "label": "Daniel (British, male)"},
    {"id": "bm_fable", "label": "Fable (British, male)"},
    {"id": "bf_emma", "label": "Emma (British, female)"},
    {"id": "bf_isabella", "label": "Isabella (British, female)"},
    {"id": "bf_alice", "label": "Alice (British, female)"},
    {"id": "bf_lily", "label": "Lily (British, female)"},
]

_CLOUD_VOICES = {
    "google": [
        {"id": "en-GB-Neural2-C", "label": "Neural2-C (British, female)"},
        {"id": "en-GB-Neural2-B", "label": "Neural2-B (British, male)"},
        {"id": "en-GB-News-K", "label": "News-K (British, female newsreader)"},
    ],
    "azure": [
        {"id": "en-GB-RyanNeural", "label": "Ryan (British, male)"},
        {"id": "en-GB-SoniaNeural", "label": "Sonia (British, female)"},
        {"id": "en-GB-LibbyNeural", "label": "Libby (British, female)"},
    ],
}


# One set of AI writing settings for every channel, if the owner wants that: {on, settings}.
# Each channel's own stay in its own file untouched, for when it is turned off again.
_SHARED = "script_generation_shared.json"


def _shared_path() -> Path:
    return _CONFIG_PATH.with_name(_SHARED)


def _shared() -> dict:
    try:
        got = json.loads(_shared_path().read_text())
        return got if isinstance(got, dict) and isinstance(got.get("settings"), dict) else {}
    except (OSError, ValueError):
        return {}


def _keep_shared(on: bool, settings: dict) -> None:
    path = _shared_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"on": on, "settings": settings}, indent=2))
    tmp.replace(path)


def same_for_all() -> bool:
    """Is every channel using the one set of AI writing settings?"""
    return bool(_shared().get("on"))


def share_writing(on: bool) -> None:
    """Give every channel the same AI writing settings, or each its own again. The first time,
    they are this channel's; if it does not use AI, those of one that does, so that turning
    this on from a channel without it can't turn it off everywhere. After that, as last left."""
    kept = _shared().get("settings")
    if on and not kept:
        import channels
        kept = _own()["script_generation"]
        for c in [] if kept.get("enabled") else channels.list_channels():
            with channels.scoped(c["number"]):
                theirs = _own()["script_generation"]
            if theirs.get("enabled"):
                kept = theirs
                break
    if kept:
        _keep_shared(bool(on), kept)


def load_voiceover_config() -> dict:
    """This channel's settings; the AI writing ones are everybody's if they are shared."""
    cfg = _own()
    shared = _shared()
    if shared.get("on"):
        cfg["script_generation"] = dict(shared["settings"])
    return cfg


def _own() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        data = json.loads(_resolved_config_path().read_text())
        for k in _DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except Exception:  # noqa: BLE001
        pass
    return cfg


def save_voiceover_config(patch: dict) -> dict:
    cfg = _own()
    shared = _shared()
    for k, v in patch.items():
        if k == "script_generation" and isinstance(v, dict) and shared.get("on"):
            _keep_shared(True, {**shared["settings"], **v})
        elif k == "script_generation" and isinstance(v, dict):
            # Changed, not replaced: the page does not send every setting in here,
            # and losing `api` left the server asked in the wrong language.
            cfg[k] = {**(cfg.get(k) or {}), **v}
        elif k == "voice_styles":
            import voice_style
            told = {str(who): voice_style.clean(s) for who, s in (v if isinstance(v, dict) else {}).items()}
            cfg[k] = {who: s for who, s in {**(cfg.get(k) or {}), **told}.items() if s}
        elif k in _DEFAULTS:
            cfg[k] = v
    _write_config_path().parent.mkdir(parents=True, exist_ok=True)
    _write_config_path().write_text(json.dumps(cfg, indent=2))
    return load_voiceover_config()


def list_piper_voices() -> list:
    """Every Piper voice model in tts_models/ — drop in another matching
    .onnx + .onnx.json pair to add one, no code change needed."""
    voices = []
    if _TTS_MODELS_DIR.exists():
        for onnx in sorted(_TTS_MODELS_DIR.glob("*.onnx")):
            meta_path = Path(str(onnx) + ".json")
            if not meta_path.exists():
                continue  # not a Piper model (e.g. the Kokoro .onnx lives here too)
            language = ""
            try:
                meta = json.loads(meta_path.read_text())
                language = meta.get("language", {}).get("name_english", "")
            except Exception:  # noqa: BLE001
                pass
            label = onnx.stem.replace("_", " ").replace("-", " – ")
            voices.append({"id": onnx.stem, "label": label, "language": language})
    return voices


def list_kokoro_voices() -> list:
    """Kokoro voices — only offered if the model files are actually present
    under tts_models/ (kokoro-v1.0.int8.onnx + voices-v1.0.bin)."""
    from continuity_tts import ContinuityTTS
    if not (ContinuityTTS.KOKORO_MODEL.exists() and ContinuityTTS.KOKORO_VOICES.exists()):
        return []
    return list(_KOKORO_VOICES)


def list_available_voices() -> dict:
    """Voices grouped by provider, for the UI's voice picker."""
    return {
        "kokoro": list_kokoro_voices(),
        "piper": list_piper_voices(),
        "google": _CLOUD_VOICES["google"],
        "azure": _CLOUD_VOICES["azure"],
        "mock": [{"id": "mock", "label": "Silent (testing only)"}],
    }


def _hhmm_to_min(s) -> Optional[int]:
    try:
        h, m = str(s).split(":")
        return int(h) * 60 + int(m)
    except Exception:  # noqa: BLE001
        return None


def active_shift(cfg: Optional[dict] = None, now=None) -> Optional[dict]:
    """The shift entry on air right now — the FIRST matching one (see
    vo_shifts), or None when no shift covers this moment and the default
    presenter is speaking. Handles overnight shifts (from > to) and the
    optional per-day restriction."""
    cfg = cfg or load_voiceover_config()
    shifts = cfg.get("vo_shifts") or []
    if not shifts:
        return None
    from datetime import datetime
    now = now or datetime.now()
    mins = now.hour * 60 + now.minute
    day = now.strftime("%A").lower()
    for sh in shifts:
        days = sh.get("days")
        if days and day not in days:
            continue
        f, t = _hhmm_to_min(sh.get("from")), _hhmm_to_min(sh.get("to"))
        if f is None or t is None:
            continue
        in_window = (f <= mins < t) if f <= t else (mins >= f or mins < t)
        if in_window:
            return sh
    return None


def active_voice(cfg: Optional[dict] = None, now=None) -> Optional[str]:
    """Which announcer voice is on shift right now, else the default `voice`."""
    cfg = cfg or load_voiceover_config()
    sh = active_shift(cfg, now) or {}
    return sh.get("voice") or cfg.get("voice")


def active_speaking_rate(cfg: Optional[dict] = None, now=None) -> Optional[float]:
    """How fast the presenter on shift right now speaks. A shift may carry its
    own `speaking_rate`, because delivery is part of a presenter's character —
    the classic booming announcer and a brisk breakfast voice don't read at the
    same pace, and one global rate made whichever voice it wasn't tuned for
    sound wrong. Falls back to the global `speaking_rate` when a shift doesn't
    set one (so existing rotas keep behaving exactly as before).

    Resolved from the SAME shift active_voice() picked, deliberately: taking the
    voice from a shift but the rate from the global setting would pair a voice
    with a pace chosen for a different presenter."""
    cfg = cfg or load_voiceover_config()
    sh = active_shift(cfg, now) or {}
    rate = sh.get("speaking_rate")
    try:
        if rate not in (None, ""):
            return float(rate)
    except (TypeError, ValueError):
        pass
    return cfg.get("speaking_rate")


def style_of(cfg: dict, voice: Optional[str]) -> dict:
    """How that announcer sounds on this channel; {} for the voice as recorded."""
    import voice_style
    styles = cfg.get("voice_styles")
    return voice_style.clean(styles.get(voice)) if isinstance(styles, dict) else {}


def resolve_voice_audio(text: str, slot_key: str) -> Optional[Path]:
    """The one path every continuity call site uses to get playable audio for
    a line, via TTS in the configured provider/voice. `slot_key` identifies
    which kind of line this is (e.g. "transition", "closedown"); it does not
    change what is synthesised, but it is recorded against the result so the
    cost of a cold synthesis can be attributed to a kind of line rather than
    just a thread — see tts_metrics."""
    from continuity_tts import ContinuityTTS, voice_slot
    cfg = load_voiceover_config()
    voice = active_voice(cfg)                      # whoever's on shift now
    tts = ContinuityTTS(tts_provider=cfg.get("provider", "piper"), voice=voice,
                        speaking_rate=active_speaking_rate(cfg),   # at THEIR pace
                        style=style_of(cfg, voice))
    # `slot_key` was previously carried for callers and dropped here. It is the
    # only thing that says WHICH kind of line cost a cold synthesis, so it is
    # now handed down the thread for tts_metrics to record.
    with voice_slot(slot_key):
        return tts.generate_from_text(text)
