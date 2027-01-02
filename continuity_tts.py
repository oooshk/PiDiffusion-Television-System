import contextlib
import heapq
import itertools
import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional, Dict, Any  # noqa: F401 (Any used by the Piper voice cache)
import hashlib
import json

import station_identity
import voice_style

logger = logging.getLogger(__name__)

# --- Who gets the synthesiser next -----------------------------------------
# Synthesis is process-wide serial (see _generate_from_text for why it HAS to
# be). Serial alone is not enough: the queue used to be first-come, so the one
# caller whose line is on air RIGHT NOW waited behind however many speculative
# priming threads happened to ask first.
#
# Measured live 2026-08-05 10:13 — the stack dump caught six threads in TTS at
# once: one synthesising and five parked on the lock, one of which was the
# junction's own step builder. Each kokoro synthesis on this Pi takes 45-60s,
# so the junction spent 141s with a holder ident looping on screen, waiting for
# a line five speculative ones were ahead of. That is what an "ident loop"
# looks like from the sofa.
#
# So the gate is a PRIORITY queue: lower number served first, ties broken by
# arrival order (a heap of (priority, sequence) tickets).
PRIORITY_ON_AIR = 0      # a junction step being built right now, holder looping
PRIORITY_ASKED = 5        # someone pressed a button and is waiting to hear it
PRIORITY_NEWS = 8         # the newsroom, with a quick voice: seconds a sentence, and dozens of them to a half hour
PRIORITY_BACKGROUND = 10  # priming, previews, anything with lead time

_SYNTH_COND = threading.Condition()
_synth_busy = False
_synth_queue: list = []                 # heap of (priority, seq) tickets
_synth_seq = itertools.count()

# What one cold synthesis actually costs, as an exponentially-weighted mean of
# the ones we've measured. Seeded from the 2026-08-05 observation (45-60s on
# this Pi 4) so the very first decision after a restart is made against a real
# figure rather than an optimistic zero. Used to answer "can this line still be
# ready in time?" BEFORE starting it — winning the queue 5s before the picture
# is due is no use if the synth then takes 50s.
_synth_cost_estimate = 45.0
_SYNTH_COST_ALPHA = 0.3

# Per-thread deadline/priority, set by whoever is on the critical path (see
# `synthesis_priority`). A thread-local rather than a parameter because the
# call reaching TTS goes direct_playout -> voiceover_config -> ContinuityTTS
# through several layers that have no business knowing about air deadlines.
_local = threading.local()


def _current_request() -> tuple:
    """(priority, deadline_monotonic_or_None) for the calling thread."""
    return (getattr(_local, "priority", PRIORITY_BACKGROUND),
            getattr(_local, "deadline", None))


@contextlib.contextmanager
def synthesis_priority(priority: int, deadline: Optional[float] = None):
    """Mark work on THIS thread as needing the synthesiser at `priority`, and
    optionally give it a hard `deadline` (a time.monotonic() value) after which
    the line is worth less than the picture it is holding up.

    Nesting restores the previous setting, so a priming thread that happens to
    call through a helper the on-air path also uses doesn't inherit its urgency."""
    prev_p = getattr(_local, "priority", None)
    prev_d = getattr(_local, "deadline", None)
    _local.priority = priority
    _local.deadline = deadline
    try:
        yield
    finally:
        _local.priority = prev_p if prev_p is not None else PRIORITY_BACKGROUND
        _local.deadline = prev_d


class NotWanted(BaseException):
    """The line being waited for is for a channel since left. Not an Exception: nothing
    between here and while_wanted should take it for a failure and go on without."""


@contextlib.contextmanager
def while_wanted(wanted):
    """Lines asked for on THIS thread are given up, before they are begun, once
    `wanted()` is False; the work that asked for them ends here. Going round the
    channels left 26 of them queued, a minute each (2 January 2027)."""
    _local.wanted = wanted
    try:
        yield
    except NotWanted:
        logger.debug("Lines given up: the channel was left")
    finally:
        _local.wanted = None


def look_again() -> None:
    """Have everything that is waiting ask whether it is still wanted."""
    with _SYNTH_COND:
        _SYNTH_COND.notify_all()


@contextlib.contextmanager
def voice_slot(slot_key: str):
    """Name the KIND of line this thread is about to resolve ("closedown",
    "evening_promo", ...), for the instrumentation in tts_metrics.

    A thread-local for the same reason the priority above is one: the slot is
    known at the call site (voiceover_config.resolve_voice_audio) and needed
    several layers down, through code that has no business carrying it."""
    prev = getattr(_local, "slot", None)
    _local.slot = slot_key
    try:
        yield
    finally:
        _local.slot = prev


def synthesis_cost_estimate() -> float:
    """Current estimate of one cold synthesis, in seconds."""
    return _synth_cost_estimate


def _note_synth_cost(seconds: float) -> None:
    global _synth_cost_estimate
    with _SYNTH_COND:
        _synth_cost_estimate = ((1 - _SYNTH_COST_ALPHA) * _synth_cost_estimate
                                + _SYNTH_COST_ALPHA * float(seconds))


# The newsroom asks for its next line a moment after it has the last. Without this an
# announcement for tomorrow, a minute's work, went in between every two of them.
NEWS_KEEPS_ITS_TURN = 10.0
_news_until = 0.0
_synth_holder: Optional[int] = None     # the priority of the line being made


def news_turn(seconds: float) -> None:
    """Keep the lines that have days to spare waiting for this long while the news that is
    nearly due is drawn: each takes a minute and every core. 0 lets them go on."""
    global _news_until
    with _SYNTH_COND:
        _news_until = time.monotonic() + seconds
        _SYNTH_COND.notify_all()


def _acquire_synth(priority: int, deadline: Optional[float]) -> bool:
    """Wait for the synthesiser at `priority`. Returns False if `deadline`
    passed first (or would pass mid-synthesis), in which case the caller must
    NOT synthesise — it should fall back to a cached line or to silence."""
    ticket = (priority, next(_synth_seq))
    global _synth_busy, _synth_holder
    wanted = getattr(_local, "wanted", None)
    with _SYNTH_COND:
        heapq.heappush(_synth_queue, ticket)
        try:
            while True:
                if wanted is not None and not wanted():
                    raise NotWanted
                if not _synth_busy and _synth_queue and _synth_queue[0] == ticket:
                    aside = _news_until - time.monotonic() if deadline is None and priority > PRIORITY_NEWS else 0.0
                    if aside > 0:
                        _SYNTH_COND.wait(aside)
                        continue
                    # Our turn — but only worth taking if the synthesis can
                    # still land before the deadline. Starting one we know will
                    # overrun just moves the stall later.
                    if deadline is not None and time.monotonic() + _synth_cost_estimate > deadline:
                        return False
                    heapq.heappop(_synth_queue)
                    _synth_busy, _synth_holder = True, priority
                    ticket = None
                    return True
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    _SYNTH_COND.wait(remaining)
                else:
                    _SYNTH_COND.wait()
        finally:
            if ticket is not None:      # gave up — take our ticket back out
                try:
                    _synth_queue.remove(ticket)
                    heapq.heapify(_synth_queue)
                except ValueError:
                    pass
                _SYNTH_COND.notify_all()


def _release_synth() -> None:
    global _synth_busy, _synth_holder, _news_until
    with _SYNTH_COND:
        if _synth_holder == PRIORITY_NEWS:
            _news_until = time.monotonic() + NEWS_KEEPS_ITS_TURN
        _synth_busy, _synth_holder = False, None
        _SYNTH_COND.notify_all()


# The longest a line with lead time stands aside for the picture.
_ASIDE_MOST = 600.0
_ASIDE_LOOK = 3.0
_aside = 0                              # lines standing aside now


def _wanted_soon(deadline: Optional[float]) -> bool:
    """Is there only just time left to make the lines that are waiting? What is
    primed during a programme is spoken when it ends."""
    need = (len(_synth_queue) + max(1, _aside)) * _synth_cost_estimate * 1.5
    if deadline is not None and deadline - time.monotonic() < need:
        return True
    try:
        import picture_guard
        left = picture_guard.left()
    except Exception:  # noqa: BLE001
        return False
    return left is not None and left < need + 120.0


def _acquire_when_steady(priority: int, deadline: Optional[float], text: str = "") -> bool:
    """_acquire_synth, but a line with lead time does not START while the picture
    is losing frames.

    Making a line takes half the machine for a minute or more and cannot be
    stopped half way. On 29 December 2026 a 1080p film was joined and lost some
    2,900 frames in six minutes while three lines for the next junction were
    made. The trailers stood aside; the lines did not. With them waiting for a
    steady picture only, the film ran clean for forty seconds and lost three
    hundred in the minute after the first line began. So a big film is left
    alone until its next break, when the picture is easy, or until the lines
    are nearly wanted. One wanted on air now never waits, and it overtakes those
    that do, which let go of the gate."""
    if priority < PRIORITY_BACKGROUND:
        return _acquire_synth(priority, deadline)
    global _aside
    since = None
    while True:
        try:
            if not _acquire_synth(priority, deadline):
                break
        except NotWanted:
            if since is not None:
                with _SYNTH_COND:
                    _aside -= 1
            raise
        try:
            import picture_guard
            why = picture_guard.no_room()
        except Exception:  # noqa: BLE001 - never lose the announcer over this
            why = ""
        if (not why or _wanted_soon(deadline)
                or (since is not None and why != picture_guard.BIG and time.monotonic() - since > _ASIDE_MOST)):
            if since is not None:
                with _SYNTH_COND:
                    _aside -= 1
            return True
        _release_synth()
        if since is None:
            since = time.monotonic()
            with _SYNTH_COND:
                _aside += 1
            logger.info("Announcement waits, %s: %s", why, (text or "")[:80])
        time.sleep(_ASIDE_LOOK)
    if since is not None:
        with _SYNTH_COND:
            _aside -= 1
    return False


# Is the playout core reservation currently lifted? See use_all_cores.
_all_cores = False
# No lifting of it before this moment (time.monotonic) - see ready_for_opening.
_no_boost_until = 0.0


def ready_for_opening(seconds: float) -> bool:
    """The day opens within `seconds`: put the playout reservation back, keep it,
    and have the voice model loaded before anything is on air.

    Loading it takes eight to ten seconds and stops the whole program, playout
    included, for seconds at a time (3.5 measured on the Pi). The night's work drops the model when it ends, so the first line
    of the day used to load it: on 26 December 2026 a channel opened on ten seconds of
    blank screen. True if the model is ready."""
    global _no_boost_until
    _no_boost_until = time.monotonic() + max(0.0, seconds)
    use_all_cores(False)
    if not _acquire_synth(PRIORITY_BACKGROUND, time.monotonic() + max(0.0, seconds - 20.0)):
        return False
    try:
        return ContinuityTTS._get_kokoro() is not None
    finally:
        _release_synth()


def use_all_cores(enabled: bool) -> bool:
    """Let synthesis use every core, or put the playout reservation back.

    ONLY legitimate while nothing is on air. The reservation exists because an
    uncapped ONNX session took all four cores of this Pi and left MPV 8.5%,
    crawling the picture to 9% of real speed with the audio 26s ahead (on air
    2026-08-03 — see _RESERVED_CORES_FOR_PLAYOUT). None of that applies during
    closedown, where the reservation simply halves the throughput of the one
    job that is running. The overnight priming pass turns this on when it
    starts and off the moment a programme appears or the window closes; it is
    not a setting and nothing else should call it.

    The thread count is fixed when the ONNX session is built, so the cached
    engine is dropped and rebuilt at the new cap on the next synthesis (~10s of
    model load, once per transition). That drop happens while HOLDING the
    synthesis gate, so it can never land under a synthesis in progress.

    Returns True if the cap actually changed."""
    global _all_cores
    if bool(enabled) == _all_cores:
        return False
    if enabled and time.monotonic() < _no_boost_until:
        return False
    # Background priority with a bounded deadline: if the station is busy
    # enough that we cannot get the gate in two minutes, we have no business
    # taking its cores anyway.
    if not _acquire_synth(PRIORITY_BACKGROUND, time.monotonic() + 120.0):
        logger.info("TTS core cap unchanged — the synthesiser is busy")
        return False
    try:
        _all_cores = bool(enabled)
        ContinuityTTS._kokoro_engine = None
        ContinuityTTS._piper_voices.clear()
        logger.info("TTS synthesis may now use %s", "every core (nothing is on air)"
                    if _all_cores else
                    f"{(os.cpu_count() or 4) - ContinuityTTS._RESERVED_CORES_FOR_PLAYOUT} "
                    f"of {os.cpu_count() or 4} cores (playout reservation restored)")
    finally:
        _release_synth()
    return True


def synthesise_samples(text: str, voice: str, rate: Optional[float] = None,
                       priority: int = PRIORITY_BACKGROUND,
                       deadline: Optional[float] = None):
    """Raw (samples, sample_rate) for `text`, or None — no caching at all.

    For the one caller that wants the AUDIO rather than a playable continuity
    line: weather_fragments records each fragment inside a carrier phrase and
    cuts the fragment back out, so what it needs is samples, and caching a
    carrier under its own text would fill cache/tts with phrases that are never
    spoken.

    Goes through the same process-wide gate as everything else, because the
    reason that gate exists is the phonemizer's global state, not the cache —
    see the comment block at the top of this module. Background priority by
    default: this is the most speculative work on the station and a junction
    asking for the synthesiser must always win."""
    if not _acquire_when_steady(priority, deadline, text):
        return None
    try:
        ContinuityTTS._lower_synthesis_priority()
        engine = ContinuityTTS._get_kokoro()
        if engine is None:
            return None
        lang = "en-gb" if (voice or "b").startswith("b") else "en-us"
        samples, sample_rate = engine.create(text, voice=voice, lang=lang,
                                             speed=float(rate or 1.0))
        return samples, int(sample_rate)
    except Exception:  # noqa: BLE001
        logger.exception("Raw synthesis failed for %r", text[:60])
        return None
    finally:
        # Deliberately NOT fed to _note_synth_cost: these are three-word
        # fragments costing 10-20s, and letting them drag the estimate down
        # would have _acquire_synth accept a 60s continuity line it cannot
        # possibly deliver before the junction's deadline.
        _release_synth()


def _metrics(event: str, **fields) -> None:
    """One line in logs/tts_events.jsonl per resolution — see tts_metrics for
    what the records are for. Imported lazily and swallowed whole: a station
    that cannot write its own instrumentation must still make its junction."""
    try:
        import tts_metrics
        tts_metrics.record(event, **fields)
    except Exception:  # noqa: BLE001
        pass


def _note_dropped_voiceover(text: str) -> None:
    """Surface a dropped line on the Analysis page's violations table, not just
    in the log. A junction that quietly loses its announcer is exactly the kind
    of degradation that is invisible from the sofa until someone notices the
    station has gone quiet — it needs to be countable after the fact."""
    try:
        import rules_engine
        line = (text or "").strip()
        if len(line) > 90:
            line = line[:87] + "…"
        rules_engine.log_violation(
            "voiceover dropped",
            f"not synthesised in time (≈{_synth_cost_estimate:.0f}s per line, "
            f"{len(_synth_queue)} queued) — aired without it: \"{line}\"")
    except Exception:  # noqa: BLE001 — reporting must never break playout
        logger.debug("Could not record dropped voice-over", exc_info=True)

# Template announcements for continuity
CONTINUITY_TEMPLATES = {
    'program_intro': "Coming up next on Example Television, {program_title}",
    'program_time': "At {time}, {program_title}",
    'after_break': "Back on Example Television with {program_title}",
    'evening_close': "That's all from Example Television for tonight. Join us again tomorrow",
    'morning_open': "Good morning, and welcome to Example Television",
    'transition': "Example Television continues",
}


class ContinuityTTS:
    """Generates text-to-speech continuity announcements."""

    def __init__(self, cache_dir: str = "cache/tts", tts_provider: str = "google",
                voice: str = None, speaking_rate: float = None, style: Optional[dict] = None, pause: float = 0.0):
        """Initialize TTS engine. `voice` is a provider-specific voice id
        (Piper: an .onnx model name under tts_models/, no extension; Google/Azure:
        a voice name); None uses that provider's built-in default. `style` is how
        that announcer sounds (voice_style.py), for the voices made on this box. `pause`
        is the seconds of quiet between one sentence and the next (Piper only)."""
        self.pause = float(pause or 0)
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.tts_provider = tts_provider
        self.voice = voice
        self.speaking_rate = speaking_rate
        self.style = voice_style.clean(style) if tts_provider in ('kokoro', 'piper') else {}
        self.cache_index = self._load_cache_index()

    def _load_cache_index(self) -> Dict[str, str]:
        """Load cache index of generated announcements."""
        index_file = self.cache_dir / 'index.json'
        if index_file.exists():
            try:
                with open(index_file, 'r') as f:
                    return json.load(f)
            except:
                return {}
        return {}

    def _save_cache_index(self) -> bool:
        """Save cache index to file, MERGING with whatever is on disk first.

        Every call site builds its own short-lived ContinuityTTS (see
        voiceover_config.resolve_voice_audio), each of which loaded the index
        at construction and used to write its own copy straight back. Several
        lines are routinely synthesised at once (junction build + the various
        background primers), so the last writer clobbered every entry the
        others had added in the meantime: found live 2026-07-28 with 9 entries
        in index.json against 1,931 .wav files actually on disk — i.e. the
        cache was doing nothing and practically every continuity line was
        being re-synthesised from scratch, at 40-90s a time, even when the
        identical .wav was already sitting in cache/tts. Re-reading and
        merging keeps concurrent writers from losing each other's work.
        """
        try:
            index_file = self.cache_dir / 'index.json'
            merged = self._load_cache_index()
            merged.update(self.cache_index)
            self.cache_index = merged
            tmp = index_file.with_suffix('.json.tmp')
            with open(tmp, 'w') as f:
                json.dump(merged, f, indent=2)
            os.replace(tmp, index_file)
            return True
        except Exception as e:
            logger.error(f"Failed to save cache index: {e}")
            return False

    def _get_cache_key(self, text: str) -> str:
        """Generate cache key for announcement. Provider/voice/rate are part of
        the key so switching voices doesn't play back a stale cached line in
        the old voice."""
        sig = f"{self.tts_provider}|{self.voice or ''}|{self.speaking_rate or ''}|{text}"
        if self.pause:
            sig = f"pause {self.pause}|{sig}"
        if self.style:                  # a voice left as it is keeps the lines it has
            sig = f"{voice_style.key(self.style)}|{sig}"
        return hashlib.md5(sig.encode()).hexdigest()

    def _get_cached_file(self, text: str) -> Optional[Path]:
        """Check if announcement is cached.

        The index is only a shortcut — the real cache is the file on disk,
        named for the content hash by every provider below. So an index miss
        falls back to looking for that file directly and re-adopts it. Without
        this, any entry lost from index.json (see _save_cache_index for how
        that happened wholesale) meant a full re-synthesis of a line whose
        audio was already there — the 40-90s cold Kokoro builds that were
        landing on the junction critical path and pushing programmes minutes
        late (investigated 2026-07-28).
        """
        key = self._get_cache_key(text)
        if key in self.cache_index:
            cached_path = Path(self.cache_index[key])
            if cached_path.exists():
                return cached_path
        for ext in ('.wav', '.mp3'):
            on_disk = self.cache_dir / f"{key}{ext}"
            if on_disk.exists() and on_disk.stat().st_size > 0:
                logger.info("TTS cache: re-adopting %s from disk (index had lost it)", on_disk.name)
                self.cache_index[key] = str(on_disk)
                self._save_cache_index()
                return on_disk
        return None

    def generate_announcement(self, template_key: str, **kwargs) -> Optional[Path]:
        """Generate announcement from template."""
        if template_key not in CONTINUITY_TEMPLATES:
            logger.warning(f"Unknown template: {template_key}")
            return None

        text = CONTINUITY_TEMPLATES[template_key].format(**kwargs)
        # Rebrand the fixed "Example Television" wording to the configured
        # station name (Branding tab); a no-op at the default name.
        if station_identity.name() != station_identity.DEFAULT_NAME:
            text = text.replace(station_identity.DEFAULT_NAME, station_identity.name())
        return self._generate_from_text(text)

    def generate_from_text(self, text: str) -> Optional[Path]:
        """Generate (or fetch cached) audio for arbitrary continuity text —
        for announcements built dynamically rather than from a fixed template."""
        return self._generate_from_text(text)

    def is_made(self, text: str) -> bool:
        """Is this line there already, with nothing to make?"""
        return bool(self._get_cached_file(text))

    def cache_key_for(self, text: str) -> str:
        """Public accessor for the content-hash key used to cache `text`."""
        return self._get_cache_key(text)

    def _generate_from_text(self, text: str) -> Optional[Path]:
        """Generate MP3/WAV from text."""
        # Check cache first — outside the synthesis lock, so a cache hit never
        # waits behind someone else's synthesis.
        key = self._get_cache_key(text)
        slot = getattr(_local, "slot", "") or ""
        cached = self._get_cached_file(text)
        if cached:
            logger.debug(f"Using cached announcement: {text}")
            _metrics("hit", key=key, slot=slot, text=text)
            return cached

        # One synthesis at a time, process-wide. The phonemizer/espeak backend
        # under Kokoro keeps global state and is NOT thread-safe, and playout
        # primes several voice-overs at once on background threads (see
        # direct_playout's _prime_vo_async / _prime_ident_vo_async /
        # _prime_junction_card_async / _prime_closedown_async, which all fire
        # around a junction). Overlapping calls corrupted its line accounting
        # and the synth died with "number of lines in input and output must be
        # equal" — ~11 lines a day, every one of them with 4-6 other
        # generations running in the same 60s window, each taking ~20s. The
        # line was then spoken by the fallback instead of the chosen voice.
        # Serialising is still right — but NOT first-come. The queue is
        # priority-ordered (see PRIORITY_ON_AIR): the original comment here
        # said "these are background priming threads", and on 2026-08-05 that
        # turned out to be untrue — the junction's own on-air step builder
        # queued in this very lock behind five speculative primers and held a
        # looping ident on screen for 141s. Callers on the critical path mark
        # themselves with `synthesis_priority` and get served first.
        priority, deadline = _current_request()
        if not _acquire_when_steady(priority, deadline, text):
            # Out of time. Returning None is not a failure path — every
            # continuity call site already treats "no audio" as "air the card
            # without the announcer", which costs a line rather than the
            # picture. See direct_playout._clip_with_voiceover.
            logger.warning("Voice-over dropped — the synthesiser could not deliver it in time "
                           "(estimated %.0fs per line, %d waiting): %s",
                           _synth_cost_estimate, len(_synth_queue), text)
            _note_dropped_voiceover(text)
            _metrics("drop", key=key, slot=slot, text=text, priority=priority,
                     queued=len(_synth_queue))
            return None
        try:
            # Another thread may have generated this very line while we queued.
            cached = self._get_cached_file(text)
            if cached:
                _metrics("hit", key=key, slot=slot, text=text, priority=priority)
                return cached
            started = time.monotonic()
            out = self._synthesize(text)
            took = time.monotonic() - started
            if out is not None:
                _note_synth_cost(took)
            _metrics("cold" if out is not None else "fail", key=key, slot=slot,
                     text=text, seconds=took, priority=priority,
                     queued=len(_synth_queue))
            return out
        finally:
            _release_synth()

    def _synthesize(self, text: str) -> Optional[Path]:
        logger.info(f"Generating announcement: {text}")

        # Try to generate based on provider
        if self.tts_provider == 'google':
            return self._generate_google_tts(text)
        elif self.tts_provider == 'azure':
            return self._generate_azure_tts(text)
        elif self.tts_provider == 'piper':
            return self._generate_piper_tts(text)
        elif self.tts_provider == 'kokoro':
            return self._generate_kokoro_tts(text)
        elif self.tts_provider == 'mock':
            # For testing without TTS service
            return self._generate_mock_tts(text)
        else:
            logger.error(f"Unknown TTS provider: {self.tts_provider}")
            return None

    def _generate_google_tts(self, text: str) -> Optional[Path]:
        """Generate using Google Cloud TTS."""
        try:
            from google.cloud import texttospeech

            client = texttospeech.TextToSpeechClient()

            input_text = texttospeech.SynthesisInput(text=text)

            voice = texttospeech.VoiceSelectionParams(
                language_code="en-GB",
                name=self.voice or "en-GB-Neural2-C",  # Posh RP accent by default
            )

            audio_config = texttospeech.AudioConfig(
                audio_encoding=texttospeech.AudioEncoding.MP3,
                speaking_rate=self.speaking_rate or 0.85,  # Slower for retro effect
            )

            response = client.synthesize_speech(
                input=input_text,
                voice=voice,
                audio_config=audio_config
            )

            # Cache the generated audio
            cache_key = self._get_cache_key(text)
            output_path = self.cache_dir / f"{cache_key}.mp3"

            with open(output_path, "wb") as out:
                out.write(response.audio_content)

            self.cache_index[cache_key] = str(output_path)
            self._save_cache_index()

            logger.info(f"Generated announcement: {output_path}")
            return output_path

        except ImportError:
            logger.error("Google Cloud TTS library not installed")
            return None
        except Exception as e:
            logger.error(f"Google TTS generation failed: {e}")
            return None

    def _generate_azure_tts(self, text: str) -> Optional[Path]:
        """Generate using Azure Speech Service."""
        try:
            import azure.cognitiveservices.speech as speechsdk
            import os

            speech_config = speechsdk.SpeechConfig(
                subscription=os.environ.get('AZURE_SPEECH_KEY'),
                region=os.environ.get('AZURE_SPEECH_REGION', 'uk-south')
            )

            cache_key = self._get_cache_key(text)
            output_path = self.cache_dir / f"{cache_key}.mp3"

            voice_name = self.voice or "en-GB-RyanNeural"
            rate = self.speaking_rate or 0.85

            audio_config = speechsdk.audio.AudioOutputConfig(filename=str(output_path))
            speech_config.speech_synthesis_voice_name = voice_name

            synthesizer = speechsdk.SpeechSynthesizer(
                speech_config=speech_config,
                audio_config=audio_config
            )

            ssml = f"""<speak version='1.0' xml:lang='en-GB'>
                <voice name='{voice_name}'>
                    <prosody rate='{rate}'>{text}</prosody>
                </voice>
            </speak>"""

            result = synthesizer.speak_ssml(ssml)

            if result.reason == speechsdk.ResultReason.SynthesizingAudioCompleted:
                self.cache_index[cache_key] = str(output_path)
                self._save_cache_index()
                logger.info(f"Generated announcement: {output_path}")
                return output_path
            else:
                logger.error(f"Azure TTS failed: {result.reason}")
                return None

        except ImportError:
            logger.error("Azure Speech SDK not installed")
            return None
        except Exception as e:
            logger.error(f"Azure TTS generation failed: {e}")
            return None

    # Lazily-loaded, keyed by model path and shared across instances (model
    # load is slow) — a dict rather than a single slot so multiple voices can
    # be selected without reloading one over the other every call.
    _piper_voices: Dict[str, Any] = {}

    def _get_piper_voice(self):
        """Load (or reuse) the selected Piper neural TTS voice model."""
        if self.voice:
            model = Path("tts_models") / f"{self.voice}.onnx"
        else:
            model = Path(os.environ.get("PIPER_MODEL", "tts_models/en_GB-cori-medium.onnx"))
        key = str(model)
        if key not in ContinuityTTS._piper_voices:
            from piper import PiperVoice
            if not model.exists():
                logger.error(f"Piper voice model not found: {model}")
                return None
            logger.info(f"Loading Piper voice: {model}")
            while len(ContinuityTTS._piper_voices) >= 2:        # each is over 100 MB, and there are two newsreaders
                ContinuityTTS._piper_voices.pop(next(iter(ContinuityTTS._piper_voices)), None)
            try:
                from piper.config import PiperConfig
                config = PiperConfig.from_dict(json.loads(Path(f"{model}.json").read_text(encoding="utf-8")))
                made = PiperVoice(session=self._capped_session(model), config=config)
            except Exception:  # noqa: BLE001 - a voice at full tilt is better than none
                logger.exception("Could not hold the Piper voice to its share of the cores")
                made = PiperVoice.load(str(model))
            ContinuityTTS._piper_voices[key] = made
        return ContinuityTTS._piper_voices[key]

    @classmethod
    def _capped_session(cls, model: Path):
        """An ONNX session that leaves playout its cores: see _RESERVED_CORES_FOR_PLAYOUT.
        Piper's own takes every one, as its equal: with the news being read for another
        channel the picture stuttered (2 January 2027)."""
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = cls._kokoro_threads()
        # One op at a time: the model is a single chain, so inter-op parallelism buys
        # nothing here but another pool of threads competing with MPV.
        opts.inter_op_num_threads = 1
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        return ort.InferenceSession(str(model), opts, providers=["CPUExecutionProvider"])

    def _with_pauses(self, sentences, wav_file) -> None:
        """Piper sets one sentence hard against the next, some voices with a quarter of a
        second between them. Each is trimmed, and the same rest put after all of them."""
        import numpy as np
        for i, c in enumerate(sentences):
            x, hz = np.asarray(c.audio_float_array, dtype=np.float32), c.sample_rate
            if not i:
                wav_file.setframerate(hz), wav_file.setsampwidth(2), wav_file.setnchannels(1)
            on = np.flatnonzero(np.abs(x) > 0.01)
            if len(on):
                x = np.concatenate([np.zeros(int(self.pause * hz) if i else 0, dtype=np.float32), x[max(0, on[0] - hz // 50):on[-1] + hz // 25]])
                wav_file.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())

    def _generate_piper_tts(self, text: str) -> Optional[Path]:
        """Generate using a local, offline Piper neural TTS voice — no cloud
        credentials needed, runs entirely on-device."""
        import wave
        from piper.config import SynthesisConfig

        # Before the voice is loaded: its workers take after the thread that makes them.
        self._lower_synthesis_priority()
        voice = self._get_piper_voice()
        if voice is None:
            return None

        cache_key = self._get_cache_key(text)
        output_path = self.cache_dir / f"{cache_key}.wav"

        syn_config = None
        if self.speaking_rate or self.style:
            # Piper's length_scale is inverse to speaking rate: >1 speeds up.
            syn_config = SynthesisConfig(length_scale=1.0 / voice_style.engine_speed(self.style, self.speaking_rate))

        try:
            with wave.open(str(output_path), "wb") as wav_file:
                if self.pause:
                    self._with_pauses(voice.synthesize(text, syn_config), wav_file)
                else:
                    voice.synthesize_wav(text, wav_file, syn_config=syn_config)
            voice_style.apply_to_wav(output_path, self.style, text)

            self.cache_index[cache_key] = str(output_path)
            self._save_cache_index()
            logger.info(f"Generated announcement (piper): {output_path}")
            return output_path
        except Exception as e:  # noqa: BLE001
            logger.error(f"Piper TTS generation failed: {e}")
            return None

    # One shared Kokoro engine (the model is ~90MB and slow to load); unlike
    # Piper, every Kokoro voice lives in one voices file, so a single slot
    # suffices no matter which voice is selected.
    _kokoro_engine: Any = None

    KOKORO_MODEL = Path("tts_models/kokoro-v1.0.int8.onnx")
    KOKORO_VOICES = Path("tts_models/voices-v1.0.bin")

    # How many CPU cores Kokoro's ONNX Runtime session may use.
    #
    # ONNX Runtime defaults intra_op_num_threads to 0, meaning "every core on
    # the box". On this 4-core Pi that is exactly what it did, and a synth then
    # ran at ~226% CPU across four threads (one at 98%, three at ~42%) while
    # MPV — which has to decode a video in real time — was left with 8.5%.
    # Playout crawled to 9% of real speed with the audio 26 seconds ahead of
    # the picture and losing another 0.28s every second: reported on air
    # 2026-08-03 as "stuttering and crawling ... very very slow with no audio".
    # It only showed up when several continuity lines were synthesised
    # back-to-back (18:59-19:02 that evening), which is why it looked
    # intermittent.
    #
    # Leave at least two cores for MPV and the run loop. Synthesis gets slower,
    # which costs nothing that matters: every line is cached, and priming
    # starts a whole programme ahead of the junction that needs it (see
    # direct_playout._prime_vo_async). Dead air is the thing worth avoiding,
    # not a slow background render. Override with TVS_TTS_THREADS if the box
    # this runs on has a different core count.
    _RESERVED_CORES_FOR_PLAYOUT = 2

    # How far to lower the SYNTHESIS thread's OS priority. Capping cores limits
    # how MANY threads compete; it does nothing about the fact that the ones
    # that remain compete with the playout loop and MPV as equals, which is
    # what the reservation above was really trying to buy.
    #
    # Measured 2026-08-10: stepping CH+ then CH- left channel 1 on a frozen
    # interlude for 26.7 SECONDS, against 1.6s for a channel with nothing to
    # schedule. Through that whole window the box was at load 5+ with this
    # process at 170% CPU inside ONNX inference, re-priming continuity for the
    # channel just tuned to — while the run loop it was competing with had one
    # job: get a picture up.
    #
    # Niceness is the right tool rather than fewer threads: a background render
    # nobody is waiting on should yield instantly to anything that is, and this
    # costs nothing when the box is idle, which is when synthesis usually runs.
    # Raising niceness never needs privileges.
    _SYNTHESIS_NICE = 10

    # Per-thread "already niced" latch — see _lower_synthesis_priority for why
    # this must not be a plain class attribute.
    _nice_local = threading.local()

    @classmethod
    def _lower_synthesis_priority(cls) -> None:
        """Drop the CALLING thread to background priority, once.

        Linux schedules threads as tasks, so this applies to this thread alone
        and not the whole station — setpriority with a TID is the explicit way
        to say that. ONNX's own worker pool inherits it, provided the session is
        built after this runs, which is why it is called before _get_kokoro.

        Best-effort: an unniceable thread is a slow junction, never a failure.

        The latch is PER THREAD, and that is the whole point. It used to be a
        class attribute, so the FIRST thread to synthesise niced itself, set the
        flag, and every synthesis thread after it returned here immediately —
        still at nice 0. Niceness is a property of a thread, not of a class, so
        one flag for all of them meant exactly one niced thread per process:
        "TTS synthesis thread niced to +10" appears once per start in the log,
        17 times across 17 restarts, never twice.

        That matters more than it looks, because synthesis does not run on a
        dedicated thread — every caller synthesises on its own thread, serialised
        by _acquire_synth. And ONNX runs part of each inference ON THE CALLING
        THREAD (intra_op parallelism, ORT_SEQUENTIAL), so an un-niced caller does
        heavy inference at the same priority as playout. Measured live
        2026-08-21 with the box at load 5.25: one synthesis thread at 100% CPU
        and nice 0, alongside the one correctly-niced thread at 53% and nice 10.
        14 of the process's 18 threads sat at nice 0."""
        if getattr(cls._nice_local, "applied", False):
            return
        try:
            import threading
            tid = threading.get_native_id()
            os.setpriority(os.PRIO_PROCESS, tid, cls._SYNTHESIS_NICE)
            cls._nice_local.applied = True
            # INFO once per process so the log still says the mechanism is
            # alive; DEBUG after that, because there is one of these per
            # synthesising thread and they would otherwise fill the log.
            if not getattr(cls, "_nice_logged", False):
                cls._nice_logged = True
                logger.info("TTS synthesis thread niced to +%d so it yields to playout",
                            cls._SYNTHESIS_NICE)
            else:
                logger.debug("TTS synthesis thread %d niced to +%d", tid, cls._SYNTHESIS_NICE)
        except Exception as e:  # noqa: BLE001
            logger.debug("Could not lower the synthesis thread's priority: %s", e)

    @classmethod
    def _kokoro_threads(cls) -> int:
        try:
            override = int(os.environ.get("TVS_TTS_THREADS") or 0)
        except (TypeError, ValueError):
            override = 0
        if override > 0:
            return override
        cores = os.cpu_count() or 4
        if _all_cores:          # closedown only — see use_all_cores
            return max(1, cores)
        return max(1, cores - cls._RESERVED_CORES_FOR_PLAYOUT)

    @classmethod
    def _get_kokoro(cls):
        if cls._kokoro_engine is None:
            if not cls.KOKORO_MODEL.exists() or not cls.KOKORO_VOICES.exists():
                logger.error("Kokoro model files missing (%s / %s)", cls.KOKORO_MODEL, cls.KOKORO_VOICES)
                return None
            from kokoro_onnx import Kokoro
            threads = cls._kokoro_threads()
            logger.info("Loading Kokoro TTS model: %s (capped at %d of %d cores so synthesis "
                        "can't starve playout)", cls.KOKORO_MODEL, threads, os.cpu_count() or 4)
            try:
                cls._kokoro_engine = Kokoro.from_session(cls._capped_session(cls.KOKORO_MODEL), str(cls.KOKORO_VOICES))
            except Exception:  # noqa: BLE001
                # Never let a thread-capping refinement be the reason the
                # station loses its announcer — fall back to the plain
                # constructor, uncapped, exactly as before.
                logger.exception("Could not build a thread-capped Kokoro session; falling back to "
                                 "the default (uncapped) engine")
                cls._kokoro_engine = Kokoro(str(cls.KOKORO_MODEL), str(cls.KOKORO_VOICES))
        return cls._kokoro_engine

    def _generate_kokoro_tts(self, text: str) -> Optional[Path]:
        """Generate using Kokoro — a local neural TTS far more natural than
        Piper, still fully offline. ~4-5x slower than realtime on the Pi 5,
        which is fine because every line is generated once and cached."""
        # Before _get_kokoro, so the ONNX worker pool is created by an
        # already-niced thread and inherits it — see _lower_synthesis_priority.
        self._lower_synthesis_priority()
        engine = self._get_kokoro()
        if engine is None:
            return None

        voice = self.voice or "bm_george"
        # Kokoro voice ids encode accent in the prefix: b* British, a* American.
        lang = "en-gb" if voice.startswith("b") else "en-us"

        cache_key = self._get_cache_key(text)
        output_path = self.cache_dir / f"{cache_key}.wav"
        try:
            samples, sample_rate = engine.create(text, voice=voice, lang=lang,
                                                 speed=voice_style.engine_speed(self.style, self.speaking_rate))
            samples = voice_style.apply(samples, sample_rate, self.style, text)
            import soundfile as sf
            sf.write(str(output_path), samples, sample_rate)
            self.cache_index[cache_key] = str(output_path)
            self._save_cache_index()
            logger.info(f"Generated announcement (kokoro): {output_path}")
            return output_path
        except Exception as e:  # noqa: BLE001
            logger.error(f"Kokoro TTS generation failed: {e}")
            return None

    def _generate_mock_tts(self, text: str) -> Optional[Path]:
        """Generate mock announcement for testing (silent MP3)."""
        import struct

        cache_key = self._get_cache_key(text)
        output_path = self.cache_dir / f"{cache_key}.mp3"

        # Create minimal MP3 file (1 second of silence)
        # This is a valid but minimal MP3 frame
        mp3_frame = bytes.fromhex(
            'fffb1000' +  # Sync word + MPEG-1 Layer 3 + no error protection
            '00000000' * 32  # Silence frame data (simplified)
        )

        try:
            with open(output_path, 'wb') as f:
                f.write(mp3_frame * 44)  # ~1 second at 44.1kHz

            self.cache_index[cache_key] = str(output_path)
            self._save_cache_index()
            logger.debug(f"Generated mock announcement: {output_path}")
            return output_path
        except Exception as e:
            logger.error(f"Failed to generate mock TTS: {e}")
            return None
