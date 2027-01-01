"""Spoken weather built by CONCATENATION, not synthesis.

WHY THIS EXISTS. A cold Kokoro synthesis costs 45-90s on this Pi and the
synthesiser is process-wide serial (see the comment block at the top of
continuity_tts). Weather is the largest single consumer of it and the one kind
of line that CANNOT be recorded overnight by tts_prime_queue, because a
forecast synthesised at 3am is yesterday's forecast by teatime. Measured from
logs/tts_events.jsonl over 6.85 hours on 2026-11-19: the `weather-vo-prime`
thread alone paid 30 cold syntheses costing 2,193s — 20% of ALL the
synthesiser's time, at a median 72.9s a line — and at the 13:44 junction three
of the five dropped voice-overs were weather cards, which is a forecast card
airing in silence.

So the forecast stops being synthesised at all. The three spoken lines are
already assembled out of interchangeable phrasings (weather_report._pick), and
every one of those phrasings is built from the same handful of figures. Split a
line at its commas and its numbers and what is left is a small, BOUNDED
vocabulary:

    "It's currently" | 10 | "degrees in" | London | "and cloudy" |
    "a top temperature of" | 11 | "and a low of" | 7 |
    "a good chance of rain" | "around" | 100 | "percent"

Pre-record that vocabulary once — ~340 phrases, 116 numbers, the map's towns,
the weekday names — and a forecast at air time is a file read and a memcpy.
339 phrase fragments combine into millions of distinct sentences, so the
variety the random phrasing exists for is kept in full.

HOW THE INVENTORY IS DECIDED. Not by copying the phrasing lists out of
weather_report — two copies of 339 strings would drift apart the first time the
operator reworded a line, and the failure would be silent (a line that no
longer matches the library simply goes back to being synthesised). Instead
`harvest()` RUNS the real spoken_forecast/spoken_five_day/spoken_map thousands
of times over synthetic figures chosen to reach every branch, and tokenises
what they actually said. The inventory is therefore a measurement of the live
code, and re-harvesting after a rewording is all that is needed.

PROSODY AT THE JOINS. A fragment synthesised on its own is wrong twice over:
it gets sentence-final falling intonation, and it is over-articulated — "a top
temperature of" spoken alone measures 1.26s against roughly 0.88s of the same
words inside a sentence. Butting those together gives the ransom-note effect.
So each fragment is synthesised inside a CARRIER PHRASE — `"{fragment}, to be
sure."` — and cut out at the comma, which gives it both continuing intonation
and in-context tempo. Measured on bf_emma at rate 1.3:

    fragment              bare tail f0   cut tail f0   cut/bare duration
    a top temperature of     150 Hz        167 Hz           0.70x
    It's currently           150 Hz        174 Hz           0.70x
    a good chance of rain    136 Hz        163 Hz           0.90x

(The whole line's own median is 174 Hz, so the cut fragments end at the pitch
the sentence is actually at, and the bare ones end a fifth below it.) The cut
point is the energy dip at the carrier's comma, chosen against a tail length
CALIBRATED per voice rather than assumed; a fragment whose dip cannot be found
is kept in its bare form and flagged, so a bad cut is never silently shipped.
Fragments that the harvest saw at the END of a line are recorded a second time
with a full stop, because those ones DO want the falling contour.

Mild artefacts at the joins are expected and are not a defect — a speaking
clock and a station's automatic announcement system sounded exactly like this.

WHAT IT IS NOT ALLOWED TO DO. Every lookup can fail: a reworded line, a town
the operator has just added, a half-built library. In all of those cases
`ensure_audio` returns None and the caller synthesises the line the old way.
The library is an optimisation and never a dependency.

STORAGE lives in `tts_fragments/` beside `tts_models/`, deliberately OUTSIDE
`cache/`: these are hours of synthesis that must never be swept. cache_janitor
only sweeps `cache/normalized` and `producer_dynamic` today, but "today" is not
a guarantee to build on.

THE VOICE ROTA IS PART OF THE IDENTITY. This station runs presenter shifts —
Emma 09:31-23:30, George overnight (voiceover_config.vo_shifts) — and the TTS
cache key includes the voice and the speaking rate. So fragments are recorded
PER VOICE, and assembly resolves the shift for the moment the line will AIR,
not for the moment it is assembled. Getting that backwards is how a previous
pass nearly recorded a whole day in the night announcer's voice.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

FRAGMENT_ROOT = Path("tts_fragments")
_CONFIG_PATH = Path("config/weather_fragments_config.json")
_STATUS_PATH = Path("config/weather_fragments_status.json")

# Every integer a forecast can say. Temperatures reach below zero and the map
# reports wind in mph; percentages run to 100. Enumerated rather than harvested
# because a number the harvest happened not to roll is a number that would send
# a live line back to the synthesiser.
_NUM_LOW, _NUM_HIGH = -15, 100

# The carrier the fragment is cut out of. Three short words after the comma:
# long enough that the comma's own dip is unmistakable, short enough that the
# cut leaves most of the carrier's cost on the fragment we actually keep.
_CARRIER_TAIL = "to be sure"

# Joins. Measured against a whole line of the same text: a comma inside a
# spoken sentence is a pause of this order, and two words of one phrase have no
# pause at all, only the overlap of one into the next.
_XFADE_MS = 22.0
_GAP_COMMA_MS = 110.0
_GAP_SENTENCE_MS = 260.0
# Two words of one phrase have NO pause between them — they get a crossfade,
# which is what the 0 means to _join. An earlier version put 18ms of digital
# silence between every word and that is precisely the ransom-note effect the
# carrier phrases exist to avoid.
_GAP_WORD_MS = 0.0
# What a whole synthesised continuity line measures, so an assembled one is not
# noticeably quieter than a spoken one. Median of 39 lines in cache/tts:
# RMS 0.088, peak 0.63.
_TARGET_RMS = 0.088
_PEAK_CEILING = 0.85
# What Kokoro leaves in a pause. Measured across four whole synthesised lines:
# the quietest 20ms of each sits at 3.1e-5 to 4.7e-5 RMS and the 5th percentile
# at 6.6e-5 to 1.1e-4 — very quiet, but never ZERO. The pauses between
# fragments are filled to this level rather than left as true digital silence:
# inaudible either way at -84 dBFS, but this station feeds a soundbar over eARC
# that has a history of muting on digital silence (see the HDMI dropout notes),
# and an assembled line should not be the one thing in the chain that hands it
# a run of exact zeros.
_FLOOR_RMS = 6e-5
# Silence trimmed from each end at this level below the fragment's own peak,
# leaving a few ms so a plosive is not clipped off its own onset.
_TRIM_DB = -45.0
_TRIM_PAD_MS = 6.0

_DEFAULTS = {
    # Off until the operator asks for it, like every other background pass.
    "enabled": False,
    # Recording the library is hours of synthesis, so it is paced exactly like
    # transcode_queue and tts_prime_queue: overnight by default.
    "night_start_hour": 1,
    "night_end_hour": 6,
    "night_only": True,
    "max_load": 1.0,
    # One pass does at most this much work and then stops; the next pass picks
    # up where it left off (the library is resumable by construction — a
    # fragment already on disk is skipped).
    "pass_budget_minutes": 90,
    "stop_before_window_end_minutes": 20,
    "check_interval_minutes": 30,
    # Let synthesis use all four cores while nothing is on air, as the
    # overnight continuity pass does. Restored the moment anything airs.
    "lift_core_cap": True,
    # Which voices to record, in order. Empty = work it out from the shift rota
    # (every voice that can be on air, busiest shift first).
    "voices": [],
}

_worker_lock = threading.Lock()
_wake_event = threading.Event()
_BUSY_YIELD_MAX_SECS = 120.0


# --------------------------------------------------------------- config/status
def _config_path() -> Path:
    """This channel's settings, falling back to the shared file. Resolved per
    CALL, never cached at import — a channel change moves which file is live.
    Same reason as tts_prime_queue._config_path."""
    try:
        import channels
        return Path(channels.config_path("weather_fragments_config.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _CONFIG_PATH


def _write_config_path() -> Path:
    try:
        import channels
        return Path(channels.config_write_path("weather_fragments_config.json"))
    except Exception:  # noqa: BLE001
        return _CONFIG_PATH


def load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        p = _config_path()
        if p.exists():
            cfg.update(json.loads(p.read_text()) or {})
    except Exception:  # noqa: BLE001
        logger.warning("Weather fragments: could not read settings — using defaults",
                       exc_info=True)
    return cfg


def save_config(patch: dict) -> dict:
    cfg = load_config()
    for k, v in (patch or {}).items():
        if k in _DEFAULTS:
            cfg[k] = v
    try:
        p = _write_config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2))
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        logger.exception("Weather fragments: could not save settings")
    _wake_event.set()
    return cfg


def load_status() -> dict:
    try:
        if _STATUS_PATH.exists():
            return json.loads(_STATUS_PATH.read_text()) or {}
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_status(patch: dict) -> dict:
    st = load_status()
    st.update(patch or {})
    try:
        _STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATUS_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(st, indent=2))
        os.replace(tmp, _STATUS_PATH)
    except Exception:  # noqa: BLE001
        logger.debug("Weather fragments: could not save status", exc_info=True)
    return st


# ------------------------------------------------------------------- vocabulary
def _vocab() -> Dict[str, List[str]]:
    """The proper nouns a forecast can contain, as token classes.

    Towns, the region's spoken name and the weekday names are pulled OUT of the
    phrase fragments rather than left inside them: "Taking a look around {town}"
    as one recording would need one per town per phrasing, and the same word
    said on its own serves every phrasing there is.

    Read from the same config the lines themselves read, so the library covers
    exactly the towns the map draws."""
    towns: List[str] = []
    regions: List[str] = ["the region"]
    try:
        import teletext_config
        wmap = teletext_config.load_teletext_config().get("weather_map") or {}
        for c in (wmap.get("cities") or []):
            name = str(c.get("name") or "").strip()
            if name:
                towns.append(name.title())
        region = str(wmap.get("region") or "").strip()
        if region:
            regions.append(region)
    except Exception:  # noqa: BLE001
        logger.debug("Weather fragments: no weather map configured", exc_info=True)
    try:
        import weather_report
        towns.append(weather_report._location()[2])
    except Exception:  # noqa: BLE001
        pass
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
            "Sunday", "Today", "Tomorrow"]
    # Longest first so "Newport" is never matched inside a longer name, and
    # de-duplicated case-insensitively.
    def _uniq(xs):
        seen, out = set(), []
        for x in xs:
            if x.lower() not in seen:
                seen.add(x.lower())
                out.append(x)
        return sorted(out, key=len, reverse=True)
    return {"towns": _uniq(towns), "regions": _uniq(regions), "days": _uniq(days)}


def _vocab_re(words: Sequence[str]):
    if not words:
        return None
    pat = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.compile(r"(?<![A-Za-z])(" + pat + r")(?![A-Za-z])", re.I)


_NUM_RE = re.compile(r"-?\d+")

# Token kinds. `phrase` is everything that is not one of the others.
PHRASE, NUM, TOWN, REGION, DAY = "phrase", "num", "town", "region", "day"


def tokenise(text: str, vocab: Optional[dict] = None) -> List[Tuple[str, str, str]]:
    """A spoken line split into (kind, token text, punctuation that follows it).

    Split at the punctuation first, because that is where a sentence's own
    pauses are and therefore where a join is least audible; then lift the
    proper nouns and the numbers out of each chunk. What is left of a chunk is
    a phrase fragment — maximal, so "and a low of" is one recording rather than
    four words butted together."""
    vocab = vocab or _vocab()
    res = {TOWN: _vocab_re(vocab.get("towns") or []),
           REGION: _vocab_re(vocab.get("regions") or []),
           DAY: _vocab_re(vocab.get("days") or [])}
    out: List[Tuple[str, str, str]] = []
    for chunk in re.finditer(r"[^,.:;!?]+|[,.:;!?]", text or ""):
        s = chunk.group(0)
        if s in ",.:;!?":
            if out:
                out[-1] = (out[-1][0], out[-1][1], s)
            continue
        s = " ".join(s.split())
        if not s:
            continue
        pieces: List[Tuple[str, str]] = [("", s)]
        # Region before town: a region name may well contain a town's.
        for kind in (REGION, TOWN, DAY):
            rx = res.get(kind)
            if rx is None:
                continue
            nxt: List[Tuple[str, str]] = []
            for k, p in pieces:
                if k:
                    nxt.append((k, p))
                    continue
                last = 0
                for m in rx.finditer(p):
                    if m.start() > last:
                        nxt.append(("", p[last:m.start()]))
                    nxt.append((kind, m.group(0)))
                    last = m.end()
                if last < len(p):
                    nxt.append(("", p[last:]))
            pieces = nxt
        nxt = []
        for k, p in pieces:
            if k:
                nxt.append((k, p))
                continue
            last = 0
            for m in _NUM_RE.finditer(p):
                if m.start() > last:
                    nxt.append(("", p[last:m.start()]))
                nxt.append((NUM, m.group(0)))
                last = m.end()
            if last < len(p):
                nxt.append(("", p[last:]))
        for k, p in nxt:
            p = " ".join(p.split())
            if not p:
                continue
            out.append((k or PHRASE, p, ""))
    return out


# -------------------------------------------------------------------- inventory
def _inventory_path() -> Path:
    """Per CHANNEL: the towns and the region come from that channel's teletext
    config, so one channel's inventory does not describe another's map. The
    recorded audio is shared — a town's name sounds the same on every
    channel — so only this list is per-channel."""
    suffix = ""
    try:
        import channels
        n = channels.current_number()
        if n and not channels.is_default(n):
            suffix = f"-ch{n}"
    except Exception:  # noqa: BLE001
        pass
    return FRAGMENT_ROOT / f"inventory{suffix}.json"


def frag_id(kind: str, text: str, final: bool) -> str:
    sig = f"{kind}|{'end' if final else 'mid'}|{text.strip().lower()}"
    return hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16]


def _synth_text(kind: str, text: str) -> str:
    """What is actually handed to the synthesiser for this token.

    Proper nouns are recorded in their display spelling (the map stores them
    SHOUTING, which the phonemiser reads as an abbreviation); everything else
    is recorded exactly as the line will say it."""
    if kind in (TOWN, DAY):
        return text.title()
    return text


def harvest(iterations: int = 60000, seed: int = 20261119) -> dict:
    """Work out the inventory by RUNNING the real lines, not by copying them.

    Drives weather_report's three spoken lines over synthetic figures chosen to
    reach every branch — every weather code, rain either side of the 25% and
    60% thresholds, wind either side of 8/15/25 mph, five-day runs of one to
    five spells, maps of 3 to 12 towns — and tokenises what comes out. The
    result is a measurement of what the live code can say.

    MUST NOT be run inside the station process: it replaces weather_report's
    data sources with synthetic ones, and a junction that read the weather
    mid-harvest would be told a forecast that was never real. `rebuild()` runs
    it in a subprocess for exactly that reason.
    """
    import weather_report as wr

    rng = random.Random(seed)
    vocab = _vocab()
    towns = vocab["towns"] or ["London"]
    days = [d for d in vocab["days"] if d not in ("Today", "Tomorrow")]
    codes = sorted(wr._SPOKEN)
    conds = sorted(set(wr._SPOKEN.values())) + ["unsettled"]
    temps = [-8, -3, 0, 4, 9, 15, 22, 31]
    rains = [0, 10, 24, 25, 40, 59, 60, 70, 100]
    winds = [2, 7, 8, 14, 15, 20, 25, 30, 45, 55]

    def day_row(label):
        return {"label": label, "high": rng.choice(temps), "low": rng.choice(temps),
                "rain": rng.choice(rains), "wind": rng.choice(winds),
                "condition": rng.choice(conds), "code": rng.choice(codes),
                "date": None}

    def make_summary():
        return {"location": rng.choice(towns),
                "now": {"temp": rng.choice(temps),
                        "condition": rng.choice(conds + [None]),
                        "wind": rng.choice(winds + [None])},
                "today": day_row("Today"), "tomorrow": day_row("Tomorrow"),
                "days": []}

    def make_five():
        n = rng.choice([1, 2, 3, 4, 5])
        return [day_row("Today" if i == 0 else
                        ("Tomorrow" if i == 1 else rng.choice(days)))
                for i in range(n)]

    # One WMO code per family, so a scenario can ask for "a cloudy map"
    # rather than rolling until it gets one.
    code_for_family: Dict[str, int] = {}
    for c in codes:
        code_for_family.setdefault(wr._WEATHER_FAMILY.get(wr._SPOKEN[c], "unsettled"), c)
    families = sorted(code_for_family)

    def make_region(dominant: Optional[int] = None, second: Optional[int] = None):
        n = min(len(towns), rng.choice([3, 4, 6, len(towns)]))
        cities = [{"name": t, "lat": 0.0, "lon": 0.0} for t in rng.sample(towns, n)]
        conds_by_town = {}
        for k, c in enumerate(cities):
            if dominant is not None and (second is None or k < max(1, int(n * 0.8))):
                code = dominant
            elif second is not None:
                code = second
            else:
                code = rng.choice(codes)
            conds_by_town[c["name"]] = {
                "temperature_2m": float(rng.choice(temps)), "weather_code": code,
                "wind_speed_10m": rng.choice(winds + [None])}
        return rng.choice(vocab["regions"]), cities, conds_by_town

    def scenarios():
        """Every branch deliberately, then random draws for the combinations.

        The sweep is not an optimisation — it is the difference between a
        covered branch and an uncovered one. spoken_map's "one kind of weather
        dominates" branch needs 75% of the towns to share a family, which a
        random roll over nine families reaches for some families and not
        others: the first version of this harvest missed "rather cloudy for
        most of us" and three of its siblings, and 32 real lines in 600 then
        went back to the synthesiser for want of them. So each family is asked
        for by name, alone and paired with every other."""
        for fam in families:
            code = code_for_family[fam]
            cond = wr._SPOKEN[code]
            s = make_summary()
            s["now"]["condition"] = cond
            s["today"]["condition"] = cond
            s["today"]["code"] = code
            s["tomorrow"]["condition"] = cond
            five = make_five()
            for row in five:            # one unbroken spell, every family
                row["condition"], row["code"] = cond, code
            yield s, five, make_region(dominant=code)
        for fam in families:
            for other in families:
                if fam == other:
                    continue
                a, b = code_for_family[fam], code_for_family[other]
                five = make_five()
                for k, row in enumerate(five):
                    code = a if k < len(five) / 2 else b
                    row["condition"], row["code"] = wr._SPOKEN[code], code
                yield make_summary(), five, make_region(dominant=a, second=b)
        while True:
            yield make_summary(), make_five(), make_region()

    real = (wr.summary, wr.five_day_lines, wr._regional_conditions)
    real_period = wr._period
    items: Dict[Tuple[str, str, bool], Dict[str, Any]] = {}
    lines_seen = 0
    try:
        stall = 0
        i = 0
        gen = scenarios()
        sweep = len(families) + len(families) * (len(families) - 1)
        while (stall < 4000 or i < sweep) and i < iterations:
            i += 1
            before = len(items)
            s, five, region = next(gen)
            wr.summary = lambda force=False, _s=s: _s
            wr.five_day_lines = lambda _r=five: _r
            wr._regional_conditions = lambda _r=region: _r
            # The short outlook ranges read hourly periods; synthetic ones here.
            wr._period = lambda when, _rng=rng: (_rng.randint(-5, 28), _rng.choice(list(wr._SPOKEN)))
            builders = (
                ("today", lambda: wr.spoken_forecast("today")),
                ("tomorrow", lambda: wr.spoken_forecast("tomorrow")),
                ("map", lambda: wr.spoken_map()),
                ("map", lambda: wr.spoken_forecast(
                    "today", ["condition", "wind", "warning"])),
                ("today", lambda: wr.spoken_forecast(
                    "today", rng.sample(list(wr.SPOKEN_PARTS),
                                        rng.randint(1, len(wr.SPOKEN_PARTS))))),
                ("five_day", lambda: wr.spoken_five_day()),
                ("five_day", lambda: wr._spoken_days(3)),
                ("five_day", lambda: wr.spoken_outlook_short("now")),
                ("five_day", lambda: wr.spoken_outlook_short("today_tonight")),
            )
            # During the sweep, ask each line several times over the SAME
            # figures: the phrasing is drawn at random per call, so one draw of
            # a branch that offers four wordings records one of them. That is
            # how "rather cloudy for most of us" was missed twice over — the
            # branch was reached, its first option never came up.
            reps = 8 if i <= sweep else 1
            for seg, build in builders:
                for _ in range(reps):
                    try:
                        text = build()
                    except Exception:  # noqa: BLE001 — one bad roll is not the harvest
                        break
                    if not text:
                        break
                    lines_seen += 1
                    toks = tokenise(text, vocab)
                    for j, (kind, tok, _sep) in enumerate(toks):
                        if kind == NUM:
                            continue        # enumerated below, not harvested
                        final = (j == len(toks) - 1)
                        rec = items.setdefault((kind, tok, final),
                                               {"kind": kind, "text": tok,
                                                "final": final, "count": 0,
                                                "segments": []})
                        rec["count"] += 1
                        if seg not in rec["segments"]:
                            rec["segments"].append(seg)
            stall = 0 if len(items) > before else stall + 1
    finally:
        wr.summary, wr.five_day_lines, wr._regional_conditions = real
        wr._period = real_period

    out = [dict(v) for v in items.values()]
    # Numbers are ENUMERATED, not harvested: one the harvest happened not to
    # roll is one that would send a live line back to the synthesiser. Only the
    # continuing form, though — a number can end a line ("a high of 11.") but
    # only in the branch where the low is unknown, and plan_line already falls
    # back to the continuing recording for a missing closing one. 116 extra
    # recordings per voice is not worth that corner.
    for n in range(_NUM_LOW, _NUM_HIGH + 1):
        out.append({"kind": NUM, "text": str(n), "final": False,
                    "count": 10_000 - abs(n), "segments": ["today", "map", "five_day"]})
    for rec in out:
        rec["id"] = frag_id(rec["kind"], rec["text"], rec["final"])
    return {"built_at": datetime.now().isoformat(timespec="seconds"),
            "iterations": i, "lines_sampled": lines_seen,
            "vocab": vocab, "items": out}


def rebuild(timeout: float = 300.0) -> dict:
    """Re-harvest the inventory in a SUBPROCESS and store it.

    A subprocess because harvest() monkeypatches weather_report's data sources,
    and this is called from the web app — the same process that builds the
    cards that go on air. A forecast read mid-harvest would be invented."""
    path = _inventory_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # The station's own directory, spelled out rather than inherited: this is
    # started from the web app, and a subprocess that guessed its project root
    # from the cwd would be one systemd setting away from importing nothing.
    root = str(Path(__file__).resolve().parent)
    code = ("import json,os,sys;os.chdir(%r);sys.path.insert(0,%r);"
            "import weather_fragments as wf;"
            "json.dump(wf.harvest(), open(%r,'w'), indent=1)"
            % (root, root, str(Path(path).resolve())))
    cmd = ["taskset", "-c", "2,3", "nice", "-n", "15", sys.executable, "-c", code]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "the harvest took too long"}
    except FileNotFoundError:
        # No taskset on this box — run it unpinned rather than not at all.
        r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                           text=True, timeout=timeout)
    if r.returncode != 0:
        logger.error("Weather fragments: harvest failed — %s", (r.stderr or "")[-800:])
        return {"ok": False, "error": "harvest failed — see the server log"}
    inv = inventory(reload=True)
    return {"ok": True, "fragments": len(inv.get("items") or []),
            "lines_sampled": inv.get("lines_sampled")}


_inv_cache: Dict[str, Any] = {"path": None, "mtime": 0.0, "data": None}


def inventory(reload: bool = False) -> dict:
    """The stored inventory, or {} if it has never been harvested."""
    path = _inventory_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    if (not reload and _inv_cache["data"] is not None
            and _inv_cache["path"] == str(path) and _inv_cache["mtime"] == mtime):
        return _inv_cache["data"]
    try:
        data = json.loads(path.read_text()) or {}
    except Exception:  # noqa: BLE001
        logger.warning("Weather fragments: inventory unreadable", exc_info=True)
        return {}
    _inv_cache.update({"path": str(path), "mtime": mtime, "data": data})
    return data


# ------------------------------------------------------------------- the voices
def voice_targets(cfg: Optional[dict] = None) -> List[Tuple[str, str, float]]:
    """(provider, voice, rate) for every announcer that can go on air, busiest
    shift first.

    The rota is the station's identity, not a preference: a fragment recorded
    in the wrong voice is a fragment that will never be used, because the TTS
    cache key the assembly has to land on includes the voice and the rate. The
    default `voice` is included because the rota can have gaps — this station's
    shifts leave 23:30 and 09:30 uncovered — and it is recorded LAST, being
    worth two minutes of the day."""
    cfg = cfg or load_config()
    try:
        import voiceover_config
        vcfg = voiceover_config.load_voiceover_config()
    except Exception:  # noqa: BLE001
        return []
    provider = vcfg.get("provider", "kokoro")
    if provider != "kokoro":
        # Piper is fast enough not to need this, and the cloud providers are
        # ruled out on this station. Nothing to record.
        return []
    base_rate = vcfg.get("speaking_rate")
    out: List[Tuple[str, str, float]] = []

    def add(voice, rate):
        # One whose voice is changed (voice_style.py) speaks whole lines: pieces
        # of them would each leap about on their own.
        if not voice or voiceover_config.style_of(vcfg, voice):
            return
        rate = float(rate if rate not in (None, "") else 1.0)
        if (provider, voice, rate) not in out:
            out.append((provider, voice, rate))

    wanted = [str(v) for v in (cfg.get("voices") or []) if v]
    if wanted:
        for v in wanted:
            add(v, base_rate)
        return out
    shifts = vcfg.get("vo_shifts") or []

    def span(sh):
        f, t = (voiceover_config._hhmm_to_min(sh.get("from")),
                voiceover_config._hhmm_to_min(sh.get("to")))
        if f is None or t is None:
            return 0
        return (t - f) if t >= f else (1440 - f + t)
    for sh in sorted(shifts, key=span, reverse=True):
        add(sh.get("voice"), sh.get("speaking_rate", base_rate))
    add(vcfg.get("voice"), base_rate)
    return out


def library_dir(provider: str, voice: str, rate: float) -> Path:
    """Where one announcer's recordings live. Keyed by the same three things
    the TTS cache key is keyed by, so a change of rate cannot play back a
    library recorded at the old pace."""
    return FRAGMENT_ROOT / f"{provider}-{voice}-{rate:g}"


def _index_path(d: Path) -> Path:
    return d / "index.json"


_lib_cache: Dict[str, Any] = {}


def library_index(d: Path, reload: bool = False) -> dict:
    """{frag_id: {...}} for one voice. Cached against the file's mtime: this is
    read on the junction critical path."""
    p = _index_path(d)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return {}
    ent = _lib_cache.get(str(p))
    if not reload and ent and ent["mtime"] == mtime:
        return ent["data"]
    try:
        data = json.loads(p.read_text()) or {}
    except Exception:  # noqa: BLE001
        return {}
    _lib_cache[str(p)] = {"mtime": mtime, "data": data}
    return data


def _save_library_index(d: Path, index: dict) -> None:
    """Merge-and-write, like the TTS cache index: this file is appended to over
    hours and must not lose entries to a concurrent writer."""
    p = _index_path(d)
    p.parent.mkdir(parents=True, exist_ok=True)
    merged = dict(library_index(d, reload=True))
    merged.update(index)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=1))
    os.replace(tmp, p)
    _lib_cache.pop(str(p), None)


# ---------------------------------------------------------------- audio helpers
def _np():
    import numpy
    return numpy


def _env(a, sr: int, win_ms: float = 5.0):
    np = _np()
    n = max(1, int(sr * win_ms / 1000.0))
    pad = (-len(a)) % n
    b = np.concatenate([a, np.zeros(pad, dtype=a.dtype)]) if pad else a
    return np.sqrt((b.reshape(-1, n).astype("float64") ** 2).mean(axis=1)), n / sr


def trim_silence(a, sr: int, db: float = _TRIM_DB, pad_ms: float = _TRIM_PAD_MS):
    """Drop the lead-in and run-out silence, leaving a small pad.

    Consistency matters more than the exact threshold: the fragments measured
    between 20ms and 100ms of trailing silence, and 13 of those untrimmed add
    well over a second of dead air to one sentence."""
    np = _np()
    if len(a) == 0:
        return a
    e, step = _env(a, sr)
    peak = float(e.max()) if len(e) else 0.0
    if peak <= 0:
        return a
    thr = peak * (10 ** (db / 20.0))
    nz = np.nonzero(e > thr)[0]
    if len(nz) == 0:
        return a
    pad = int(sr * pad_ms / 1000.0)
    start = max(0, int(nz[0] * step * sr) - pad)
    end = min(len(a), int((nz[-1] + 1) * step * sr) + pad)
    return a[start:end]


def _dips(a, sr: int, frac: float = 0.10, min_ms: float = 20.0):
    """[(start, end, width)] in seconds for every quiet stretch inside `a`."""
    e, step = _env(a, sr)
    if not len(e):
        return []
    peak = float(e.max())
    low = e < peak * frac
    out = []
    i = 0
    while i < len(low):
        if low[i]:
            j = i
            while j < len(low) and low[j]:
                j += 1
            w = (j - i) * step
            if w * 1000.0 >= min_ms:
                out.append((i * step, j * step, w))
            i = j
        else:
            i += 1
    return out


# How quiet, and for how long, a stretch has to be to count as the carrier's
# comma. Tried in order and the first that finds a credible dip wins: a short
# fragment like "10" never falls below a tenth of its own peak at the join (the
# nasal runs straight into the tail's /t/), but it does fall below a sixth.
_DIP_LEVELS = ((0.12, 18.0), (0.18, 14.0), (0.25, 10.0))


def _cut_carrier(a, sr: int, tail_secs: float):
    """The fragment, cut off the front of its carrier at the comma.

    The comma is the quiet stretch that leaves about `tail_secs` of carrier
    AFTER IT — measured to the dip's START, not its end, which matters more
    than it sounds: dip widths vary from 20ms to 100ms with the phonemes either
    side, so measuring to the end makes the apparent tail length wander over
    170ms and the right dip stops being identifiable. Measured to the start,
    five different fragments put the tail at 0.675-0.715s, a 40ms spread, and
    the correct dip is then unambiguous even among the spurious ones a looser
    threshold turns up.

    `tail_secs` is CALIBRATED per voice (see _calibrate), never assumed — it is
    the pace that announcer reads at.

    Returns (audio, None), or (None, reason) when no dip is credible, so the
    caller can keep the bare recording and SAY SO rather than shipping a
    fragment cut through the middle of a vowel."""
    total = len(a) / sr
    if total <= tail_secs * 0.6:
        return None, "carrier shorter than its own tail"
    for frac, min_ms in _DIP_LEVELS:
        best, best_err = None, None
        for s, _e, w in _dips(a, sr, frac=frac, min_ms=min_ms):
            if s <= 0.04:
                continue            # the lead-in silence, not a comma
            err = abs((total - s) - tail_secs)
            if err > tail_secs * 0.28:
                continue
            if best_err is None or err < best_err:
                best, best_err = s, err
        if best is None:
            continue
        cut = a[:int(best * sr)]
        if len(cut) < int(sr * 0.08):
            return None, "cut would leave almost nothing"
        return cut, None
    return None, "no dip at the carrier's comma"


def _fade(a, sr: int, ms: float = 8.0):
    np = _np()
    n = min(len(a) // 2, max(1, int(sr * ms / 1000.0)))
    if n <= 1:
        return a
    out = np.array(a, dtype="float32", copy=True)
    ramp = np.linspace(0.0, 1.0, n, dtype="float32")
    out[:n] *= ramp
    out[-n:] *= ramp[::-1]
    return out


def _join(parts: List[Tuple[Any, float]], sr: int):
    """Concatenate (audio, gap-before-this-one-in-seconds) with crossfades.

    A gap of zero is an overlap: the tail of one fragment is crossfaded into
    the head of the next, which is what two words of one phrase sound like.
    Anything with a real pause gets the pause, with short fades either side so
    a join can never click."""
    np = _np()
    xf = max(1, int(sr * _XFADE_MS / 1000.0))
    out = np.zeros(0, dtype="float32")
    for i, (a, gap) in enumerate(parts):
        a = np.asarray(a, dtype="float32")
        if len(a) == 0:
            continue
        if i == 0 or len(out) == 0:
            out = a
            continue
        if gap > 0:
            out = np.concatenate([_tail_fade(out, sr), _room_tone(int(sr * gap), sr),
                                  _head_fade(a, sr)])
            continue
        n = min(xf, len(out), len(a))
        ramp = np.sqrt(np.linspace(0.0, 1.0, n, dtype="float32"))
        head = out[:-n] if len(out) > n else np.zeros(0, dtype="float32")
        mix = out[-n:] * ramp[::-1] + a[:n] * ramp
        out = np.concatenate([head, mix, a[n:]])
    return out


def _room_tone(n: int, sr: int):
    """A pause, at the level a synthesised pause actually sits at.

    Seeded, so assembling the same line twice gives byte-identical audio: the
    result is stored under a content hash, and a cache that could hold two
    different files for one key is a cache with a bug in it."""
    np = _np()
    if n <= 0:
        return np.zeros(0, dtype="float32")
    rng = np.random.default_rng(0x7EA7E2)
    return (rng.standard_normal(n) * _FLOOR_RMS).astype("float32")


def _tail_fade(a, sr: int, ms: float = 8.0):
    np = _np()
    n = min(len(a), max(1, int(sr * ms / 1000.0)))
    out = np.array(a, dtype="float32", copy=True)
    out[-n:] *= np.linspace(1.0, 0.0, n, dtype="float32")
    return out


def _head_fade(a, sr: int, ms: float = 8.0):
    np = _np()
    n = min(len(a), max(1, int(sr * ms / 1000.0)))
    out = np.array(a, dtype="float32", copy=True)
    out[:n] *= np.linspace(0.0, 1.0, n, dtype="float32")
    return out


# -------------------------------------------------------------------- assembly
def _gap_for(sep: str) -> float:
    if sep in (".", "!", "?"):
        return _GAP_SENTENCE_MS / 1000.0
    if sep in (",", ":", ";"):
        return _GAP_COMMA_MS / 1000.0
    return _GAP_WORD_MS / 1000.0


def plan_line(text: str, d: Path, vocab: Optional[dict] = None):
    """(fragment ids and gaps, missing tokens) for one spoken line.

    Pure bookkeeping — no audio is read. Lets the panel say how much of a line
    the library can speak, and lets assembly bail out before touching the disk."""
    index = library_index(d)
    toks = tokenise(text, vocab)
    plan: List[Tuple[str, float, str]] = []
    missing: List[str] = []
    for i, (kind, tok, sep) in enumerate(toks):
        final = (i == len(toks) - 1)
        fid = frag_id(kind, tok, final)
        if fid not in index and final:
            # No closing recording for this one — the continuing form is a
            # smaller fault than no line at all.
            fid = frag_id(kind, tok, False)
        if fid not in index:
            missing.append(f"{kind}:{tok}")
            continue
        gap = 0.0 if i == 0 else _gap_for(toks[i - 1][2])
        plan.append((fid, gap, tok))
    return plan, missing


def assemble(text: str, provider: str, voice: str, rate: float):
    """(audio, sample rate) for a spoken line, or (None, reason).

    Every fragment must be present: a line with one word missing is not a line
    that can be spoken, and half of one is worse than none. The caller
    synthesises instead."""
    d = library_dir(provider, voice, rate)
    plan, missing = plan_line(text, d)
    if missing:
        return None, f"{len(missing)} fragment(s) not recorded: " + ", ".join(missing[:4])
    if not plan:
        return None, "nothing to say"
    np = _np()
    import soundfile as sf
    parts: List[Tuple[Any, float]] = []
    sr = None
    for fid, gap, _tok in plan:
        p = d / f"{fid}.wav"
        try:
            a, s = sf.read(str(p), dtype="float32")
        except Exception:  # noqa: BLE001
            return None, f"recording {fid} is missing or unreadable"
        if a.ndim > 1:
            a = a.mean(axis=1)
        if sr is None:
            sr = int(s)
        elif int(s) != sr:
            return None, "recordings are at different sample rates"
        parts.append((a, gap))
    out = _join(parts, sr)
    if len(out) == 0:
        return None, "assembled to nothing"
    # ONE global gain, to land on the loudness a whole synthesised line has —
    # measured, not guessed (see _TARGET_RMS). Per-fragment normalisation would
    # flatten the very prosody the carrier phrases exist to preserve, so the
    # shape of the line is left alone and only its level is set. Without this
    # an assembled forecast went out 5.4 dB quieter than a spoken one.
    rms = float(np.sqrt((out.astype("float64") ** 2).mean()))
    peak = float(np.abs(out).max())
    if rms > 0 and peak > 0:
        out = out * min(_TARGET_RMS / rms, _PEAK_CEILING / peak)
    return (out.astype("float32"), sr), None


def ensure_audio(text: str, when: Optional[datetime] = None,
                 slot: str = "weather") -> Optional[Path]:
    """Put assembled audio for `text` where the TTS cache would have put it.

    This is the whole integration. Every weather call site already resolves its
    line through voiceover_config.resolve_voice_audio, which looks in cache/tts
    under a key made of provider|voice|rate|text — so writing the assembled wav
    under that exact key turns the synthesis those call sites were about to do
    into a cache hit, with no change to any of them.

    `when` is the moment the line will AIR and decides whose shift it is. The
    default is now, which is right for a line being spoken at this junction;
    the primer passes nothing because the forecast it is priming is for the
    junction a few minutes away, inside the same shift.

    Returns the path, or None — and None is an ordinary outcome: an unharvested
    inventory, a half-built library, a reworded line. The caller carries on and
    synthesises."""
    if not text:
        return None
    try:
        import voiceover_config
        from continuity_tts import ContinuityTTS
        vcfg = voiceover_config.load_voiceover_config()
        provider = vcfg.get("provider", "kokoro")
        voice = voiceover_config.active_voice(vcfg, when)
        rate = voiceover_config.active_speaking_rate(vcfg, when)
        style = voiceover_config.style_of(vcfg, voice)
        tts = ContinuityTTS(tts_provider=provider, voice=voice, speaking_rate=rate, style=style)
        existing = tts._get_cached_file(text)
        if existing:
            return existing            # already spoken, or already assembled
        if style:
            return None
        got, why = assemble(text, provider, voice, float(rate or 1.0))
        if got is None:
            _metric("assemble-miss", key=tts.cache_key_for(text), slot=slot,
                    text=text, why=why)
            logger.info("Weather fragments: not assembling this line — %s", why)
            return None
        audio, sr = got
        import soundfile as sf
        out = tts.cache_dir / f"{tts.cache_key_for(text)}.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".wav.tmp")
        sf.write(str(tmp), audio, sr, format="WAV")
        os.replace(tmp, out)
        tts.cache_index[tts.cache_key_for(text)] = str(out)
        tts._save_cache_index()
        _metric("assembled", key=tts.cache_key_for(text), slot=slot, text=text,
                seconds=round(len(audio) / float(sr), 2))
        logger.info("Weather fragments: assembled %.1fs of %s from recordings "
                    "(no synthesis)", len(audio) / float(sr), voice)
        return out
    except Exception:  # noqa: BLE001 — never let this be why a forecast is silent
        logger.exception("Weather fragments: could not assemble a line")
        return None


def _metric(event: str, **fields) -> None:
    try:
        import tts_metrics
        tts_metrics.record(event, **fields)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ the recorder
def _in_night_window(cfg: dict, now: Optional[datetime] = None) -> bool:
    try:
        import transcode_queue
        return transcode_queue._in_night_window(cfg, now)
    except Exception:  # noqa: BLE001
        now = now or datetime.now()
        s, e = int(cfg.get("night_start_hour", 1)), int(cfg.get("night_end_hour", 6))
        h = now.hour
        return (s <= h < e) if s <= e else (h >= s or h < e)


def _load_average() -> Optional[float]:
    try:
        return os.getloadavg()[0]
    except Exception:  # noqa: BLE001
        return None


def may_run_now(cfg: Optional[dict] = None,
                now: Optional[datetime] = None) -> Tuple[bool, str]:
    cfg = cfg or load_config()
    if not cfg.get("enabled", False):
        return False, "switched off"
    if _in_night_window(cfg, now):
        return True, "overnight window"
    if cfg.get("night_only", True):
        return False, "outside the overnight window"
    la = _load_average()
    cap = float(cfg.get("max_load", 1.0))
    if la is None:
        return True, "load unknown"
    if la <= cap:
        return True, f"load {la:.2f} is under {cap:g}"
    return False, f"load {la:.2f} is over {cap:g}"


def _window_deadline(cfg: dict, now: Optional[datetime] = None) -> Optional[float]:
    """When this pass must stop, as a time.monotonic() value — the earlier of
    the pass budget and the closing of the overnight window."""
    budget = max(1, int(cfg.get("pass_budget_minutes", 90))) * 60
    deadline = time.monotonic() + budget
    if _in_night_window(cfg, now):
        now = now or datetime.now()
        end_h = int(cfg.get("night_end_hour", 6))
        mins_now = now.hour * 60 + now.minute
        end = end_h * 60
        left = (end - mins_now) if end > mins_now else (1440 - mins_now + end)
        left -= max(0, int(cfg.get("stop_before_window_end_minutes", 20)))
        deadline = min(deadline, time.monotonic() + max(0, left) * 60)
    return deadline


def _wait_while_busy(busy_when: Optional[Callable[[], bool]]) -> None:
    """Hold off while a junction is building — the same bounded yield
    tts_prime_queue and transcode_queue take."""
    if not busy_when:
        return
    waited = 0.0
    while waited < _BUSY_YIELD_MAX_SECS:
        try:
            if not busy_when():
                return
        except Exception:  # noqa: BLE001
            return
        time.sleep(2.0)
        waited += 2.0


def _nothing_on_air(player) -> bool:
    try:
        return player is not None and getattr(player, "_current_programme", None) is None
    except Exception:  # noqa: BLE001
        return False


_CALIBRATION = ["a top temperature of", "It's currently", "a good chance of rain",
                "degrees", "100"]


def _calibrate(voice: str, rate: float, provider: str) -> Optional[float]:
    """How long this voice's carrier tail runs, in seconds.

    Every cut is made by finding the dip that leaves the tail behind it, so the
    tail's length has to be known — and it is a property of the VOICE and the
    pace it reads at, not a constant.

    Five carriers, and the MEDIAN of them, because one of the five will have a
    stop consonant inside the fragment that is quieter and longer than the
    comma itself: measured on bf_emma at 1.3 the five gave 0.675, 0.650, 0.545,
    0.695 and 0.715, where 0.545 is "a good chance of rain" mistaking its own
    /tʃ/ for the join. The median ignores it; a mean would not."""
    import continuity_tts
    rests: List[float] = []
    for target in _CALIBRATION:
        got = continuity_tts.synthesise_samples(f"{target}, {_CARRIER_TAIL}.",
                                                voice=voice, rate=rate)
        if got is None:
            return None
        import numpy as np
        a, sr = np.asarray(got[0], dtype="float32"), got[1]
        total = len(a) / sr
        # The widest dip in the zone where the comma has to be: after a
        # quarter of the carrier, and at least 300ms before the end (the tail
        # is three short words, so nothing past that point can be the join).
        cands = [(s, w) for s, e, w in _dips(a, sr, frac=0.12, min_ms=14.0)
                 if total * 0.25 <= s <= total - 0.30]
        if not cands:
            continue
        s, _w = max(cands, key=lambda d: d[1])
        rests.append(total - s)
    if not rests:
        return None
    rests.sort()
    return rests[len(rests) // 2]


def _record_one(item: dict, d: Path, voice: str, rate: float, provider: str,
                tail_secs: float) -> Optional[dict]:
    """Record one fragment. Returns its index entry, or None on failure."""
    import continuity_tts
    import soundfile as sf
    text = _synth_text(item["kind"], item["text"])
    final = bool(item.get("final"))
    if final:
        # A line's last fragment is the one place the falling, finished
        # contour is RIGHT — so this one is recorded plainly, with its own
        # full stop, and needs no cutting.
        got = continuity_tts.synthesise_samples(text + ".", voice=voice, rate=rate)
        if got is None:
            return None
        a, sr = got
        cut, why = a, None
    else:
        got = continuity_tts.synthesise_samples(f"{text}, {_CARRIER_TAIL}.",
                                                voice=voice, rate=rate)
        if got is None:
            return None
        a, sr = got
        cut, why = _cut_carrier(a, sr, tail_secs)
        if cut is None:
            # Keep the bare recording rather than nothing, and record WHY —
            # an over-articulated fragment is audible but a fragment cut
            # through a vowel is worse, and a count of these is the only way
            # to know whether the carrier is working.
            bare = continuity_tts.synthesise_samples(text, voice=voice, rate=rate)
            if bare is None:
                return None
            cut, sr = bare
    cut = trim_silence(cut, sr)
    if len(cut) < int(sr * 0.04):
        return None
    d.mkdir(parents=True, exist_ok=True)
    out = d / f"{item['id']}.wav"
    tmp = out.with_suffix(".wav.tmp")
    # format spelled out: the temporary name ends .tmp, and soundfile takes the
    # container from the extension unless told.
    sf.write(str(tmp), cut, sr, format="WAV")
    os.replace(tmp, out)
    return {"text": item["text"], "kind": item["kind"], "final": final,
            "secs": round(len(cut) / float(sr), 3), "cut": why is None and not final,
            "fallback": why or None}


def run_once(player=None, busy_when: Optional[Callable[[], bool]] = None,
             force: bool = False) -> Dict[str, Any]:
    """Record whatever of the library is still missing, then stop.

    Resumable by construction: a fragment already on disk is skipped, so a pass
    cut short by the budget or by the window closing simply leaves the rest for
    the next one. `force` is the panel's button — it skips the overnight/load
    gate but never the junction yield, never background priority, and never the
    core-cap rule, which stays closedown-only however the pass was started."""
    cfg = load_config()
    if not _worker_lock.acquire(blocking=False):
        return {"ok": False, "reason": "already running"}
    started = time.monotonic()
    boosted = False
    try:
        if not force:
            allowed, why = may_run_now(cfg)
            if not allowed:
                return {"ok": False, "reason": "not now", "detail": why}
        inv = inventory()
        items = list(inv.get("items") or [])
        if not items:
            r = rebuild()
            if not r.get("ok"):
                _save_status({"running": False, "last_error": r.get("error")})
                return {"ok": False, "reason": r.get("error") or "no inventory"}
            items = list(inventory(reload=True).get("items") or [])
        targets = voice_targets(cfg)
        if not targets:
            _save_status({"running": False,
                          "last_error": "no Kokoro voice is configured"})
            return {"ok": False, "reason": "no voices to record"}
        # Numbers first — every line needs them and they are the cheapest
        # thing here — then the commonest phrasings, so a library that is only
        # part-built can already speak the lines that air most often.
        items.sort(key=lambda it: (0 if it["kind"] == NUM else 1, -int(it.get("count") or 0)))
        deadline = _window_deadline(cfg) if not force else (
            time.monotonic() + max(1, int(cfg.get("pass_budget_minutes", 90))) * 60)
        if cfg.get("lift_core_cap", True) and not force and _nothing_on_air(player):
            boosted = _set_core_boost(True)
        _save_status({"running": True, "last_error": None})
        made = failed = 0
        stopped = ""
        for provider, voice, rate in targets:
            d = library_dir(provider, voice, rate)
            index = dict(library_index(d, reload=True))
            todo = [it for it in items if it["id"] not in index]
            if not todo:
                continue
            tail = index.get("_tail_secs")
            if not isinstance(tail, (int, float)) or not tail:
                tail = _calibrate(voice, rate, provider)
                if not tail:
                    logger.warning("Weather fragments: could not calibrate %s — skipping",
                                   voice)
                    continue
                index["_tail_secs"] = round(float(tail), 3)
                _save_library_index(d, {"_tail_secs": index["_tail_secs"]})
                logger.info("Weather fragments: %s's carrier tail measures %.2fs", voice, tail)
            logger.info("Weather fragments: recording %d fragment(s) for %s "
                        "(%d already done)", len(todo), voice,
                        len([k for k in index if not k.startswith("_")]))
            pending: Dict[str, Any] = {}
            for it in todo:
                if time.monotonic() > deadline:
                    stopped = "budget or window"
                    break
                if not force and not load_config().get("enabled", False):
                    stopped = "switched off"
                    break
                if boosted and not _nothing_on_air(player):
                    logger.info("Weather fragments: something is on air — giving the "
                                "cores back and standing down")
                    _set_core_boost(False)
                    boosted = False
                    stopped = "on air again"
                    break
                _wait_while_busy(busy_when)
                try:
                    ent = _record_one(it, d, voice, float(rate), provider, float(tail))
                except Exception:  # noqa: BLE001
                    logger.exception("Weather fragments: %r failed", it.get("text"))
                    ent = None
                if ent is None:
                    failed += 1
                    continue
                pending[it["id"]] = ent
                made += 1
                # Checkpoint often: the index IS the resume point, and a pass
                # killed by a restart must not lose an hour of recordings.
                if len(pending) >= 10:
                    _save_library_index(d, pending)
                    pending = {}
                    _save_status({"running": True, "last_made": made,
                                  "last_voice": voice})
            if pending:
                _save_library_index(d, pending)
            if stopped:
                break
        if boosted:
            _set_core_boost(False)
            boosted = False
        secs = time.monotonic() - started
        _save_status({"running": False, "last_run": datetime.now().isoformat(timespec="seconds"),
                      "last_made": made, "last_failed": failed,
                      "last_seconds": int(secs), "last_stopped": stopped or None,
                      "last_error": None})
        logger.info("Weather fragments: %d recorded, %d failed, in %.0f min%s",
                    made, failed, secs / 60.0, f" (stopped: {stopped})" if stopped else "")
        return {"ok": True, "recorded": made, "failed": failed,
                "minutes": round(secs / 60.0, 1), "stopped": stopped or None}
    finally:
        if boosted:
            _set_core_boost(False)
        _worker_lock.release()


def _set_core_boost(on: bool) -> bool:
    try:
        import continuity_tts
        return continuity_tts.use_all_cores(on)
    except Exception:  # noqa: BLE001
        return False


def coverage() -> Dict[str, Any]:
    """How much of the library exists, per voice — what the panel reports."""
    inv = inventory()
    items = inv.get("items") or []
    total = len(items)
    ids = {it["id"] for it in items}
    out = []
    for provider, voice, rate in voice_targets():
        d = library_dir(provider, voice, rate)
        index = library_index(d)
        have = len([k for k in index if not k.startswith("_") and k in ids])
        uncut = len([1 for k, v in index.items()
                     if not k.startswith("_") and isinstance(v, dict) and v.get("fallback")])
        out.append({"voice": voice, "rate": rate, "have": have, "total": total,
                    "uncut": uncut,
                    "percent": round(100.0 * have / total) if total else 0})
    return {"total": total, "voices": out,
            "built_at": inv.get("built_at"), "lines_sampled": inv.get("lines_sampled")}


def status() -> Dict[str, Any]:
    cfg = load_config()
    allowed, why = may_run_now(cfg)
    la = _load_average()
    return {"config": cfg, "status": load_status(), "coverage": coverage(),
            "may_run_now": allowed, "gate": why,
            "load": round(la, 2) if la is not None else None}


def start_worker(player=None, busy_when: Optional[Callable[[], bool]] = None):
    """Background daemon. All the pacing is in run_once."""
    def loop():
        while True:
            try:
                if load_config().get("enabled", False):
                    run_once(player() if callable(player) else player, busy_when)
            except Exception:  # noqa: BLE001
                logger.exception("Weather fragment worker error")
                _save_status({"running": False,
                              "last_error": "Worker crashed — see server log"})
            cfg = load_config()
            _wake_event.clear()
            _wake_event.wait(max(60, int(cfg.get("check_interval_minutes", 30)) * 60))

    t = threading.Thread(target=loop, daemon=True, name="weather-fragments-worker")
    t.start()
    logger.info("Weather fragment recording %s",
                "enabled" if load_config().get("enabled") else "idle — disabled in settings")
    return t
