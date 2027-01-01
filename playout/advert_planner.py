"""Advert-break planning — UK-style, configurable.

Inserts commercial breaks *within* programmes/films (and builds the breaks for
explicit advert slots) according to `config/advert_rules.json`, sequenced per
the junction template the rules engine resolves for the time of day (see
the built-in default break shape):

    end of programme part -> bumper -> ad break (mostly adverts, some promo
    trailers) -> next part of the SAME programme (build_break)

The junction between two DIFFERENT programmes (build_programme_junction) is
treated exactly like that same commercial break, with one addition: it closes
on the return ident, spoken over with the "coming up next..." line, since an
actual new show is starting rather than just the next part of the current one:

    end of programme -> bumper -> ad break -> return ident (+ "coming up
    next..." voiceover, fading in/out) -> next programme

A break is inserted by SPLITTING an already-normalized programme at a segment
boundary and stitching: part 1 -> [break] -> part 2. No re-encoding: a "part"
is just a view onto a slice of the programme's existing .ts segments, so this is
near-instant.
"""

from __future__ import annotations

import bisect
import json
import logging
import math
import random
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional

import re

import duration_cache
import station_identity
from .asset_pipeline import COLOR_ARGS, AssetManifest, normalize_asset, fade_edge, render_seamless
from .continuity_script import transition_line, closedown_line, coming_up_next_line
from .title_card import build_title_card
from voiceover_config import load_voiceover_config, resolve_voice_audio

logger = logging.getLogger(__name__)

_RULES_PATH = Path("config/advert_rules.json")

def _rules_path() -> Path:
    """The advert rules for this channel.

    Resolved per CHANNEL, falling back to the shared file — see
    channels.config_path. A station with one channel, or a channel that has not
    overridden this, lands on exactly the file it always used.

    Resolved per CALL rather than cached at import: a channel change moves the
    file, and a module-level constant captured at startup would keep the
    station on the config of whichever channel happened to boot first."""
    try:
        import channels
        return Path(channels.config_path("advert_rules.json"))
    except Exception:  # noqa: BLE001 — an unconfigured station has one channel
        return _RULES_PATH



# How long an END OF PART / PART N card is held. Matches title_card's own
# default, so the built-in layout and a Producer template behave the same and
# the Rundown's furniture rows (schedule_generator._BREAK_CARD_SECONDS) stay
# honest about it.
_BREAK_CARD_HOLD_SECONDS = 3.5


def _written_line(kind: str, ctx: dict, fallback):
    """An LLM-written line for `kind` if one has ALREADY been written for this
    programme, else `fallback()`.

    Deliberately a cache read, not a request. These builders run on the critical
    path — a break or a promo card can be built live at a junction — and a
    generation costs 3-9s here, far longer on a cold model. A builder that waited
    would spend that time before air and, measured, usually fall back anyway; a
    5s budget failed most attempts while still costing the full 5s. So the
    background priming threads do the asking and this reads what they wrote,
    which costs nothing. First airing of a programme gets the fixed phrasing;
    later ones get the written line."""
    try:
        from playout import llm_script
        from .continuity_script import brand_line
        line = llm_script.cached_line(kind, ctx.get("title"))
        if line:
            return brand_line(line)
    except Exception:  # noqa: BLE001 — a written line must never cost us the card
        logger.exception("Cached LLM line lookup failed for %s; using fixed phrasing", kind)
    return fallback()


def _build_break_card(cache_root: Path, heading: str, title: str, image_path: Optional[str],
                      part: Optional[int] = None, next_part: Optional[int] = None,
                      parts_total: Optional[int] = None):
    """"END OF PART N" / "PART N+1" junction card. Tries a user-designated
    Producer "break_cap" template first (see producer.render_for_context) —
    its {heading}/{title} tokens and any "poster"-sourced image zone get
    filled with this call's own values — and falls back to the built-in
    title_card.py layout when nothing's been designated.

    The part numbers go through as values of their own, not just baked into
    `heading`, so a template can word it however it likes ("Part 2 in a
    moment", "1 of 5") instead of being stuck with ours — see producer.TOKENS'
    {part} / {next_part} / {parts_total} / {part_phrase}."""
    import producer
    # Pass the hold EXPLICITLY. A Producer template left at hold_seconds=0 means
    # "hold indefinitely" — right for a Control Desk card the operator cuts away
    # from, but it renders a 60s clip (producer._INDEFINITE_CLIP_SECONDS), and an
    # END OF PART card is not something anyone cuts away from: it sits in the
    # middle of a break and has to get out of the way. Reported live 2026-07-30:
    # the card "stays on screen quite a long time". The template's own value is
    # deliberately not consulted here, so designing a card can't accidentally
    # park a minute of caption in every break.
    custom = producer.render_for_context(
        "break_cap", {"heading": heading, "title": title, "subheading": title,
                      "image_path": image_path, "part": part, "next_part": next_part,
                      "parts_total": parts_total},
        cache_root, hold_seconds=_BREAK_CARD_HOLD_SECONDS)
    if custom:
        return custom
    return build_title_card("intermission", cache_root, heading, title[:50], image_path=image_path or None)

_DEFAULTS = {
    "enabled": True,
    "within_programme_breaks": True,
    # How loud the bumpers into and out of a break sound beside everything else,
    # in per cent: 50 is heard as half as loud. See bumper_gain().
    "break_bumper_volume": 100,
    "break_target_seconds": 180,
    "min_part_minutes": 5,
    # Adverts longer than this are never selected for a break — some
    # YouTube-sourced items are actually multi-minute compilation reels, not
    # single spots. 0/None disables the cap.
    "max_advert_seconds": 150,
    # Nor anything shorter: a 3-second sting fits every leftover, so it became
    # the padding for the whole station (59 airings in six days, 2026-12).
    "min_advert_seconds": 8,
    # One advert's airings per channel per day. 0/None = no limit.
    "max_advert_plays_per_day": 3,
    # Public information films in one break, those booked and those put in to
    # fill a gap together (28 Dec 2026: five went out in a row).
    "max_pifs_per_break": 2,
    # Slot-filling ad breaks (see plan_slot_breaks): rather than a fixed count
    # by length, a programme's breaks are sized to STRETCH it to the next
    # :00/:30 — a 20-min show becomes a 30-min slot (break at 10 + closing
    # break) instead of leaving a gap for the test card. Reserves 20s for the
    # junction ident at the end. Only when the gap is fillable within these
    # bounds; a bigger gap uses a filler programme (old behaviour) instead.
    "junction_ident_seconds": 20,
    "break_fill_enabled": True,
    "break_fill_max_seconds": 720,     # >12 min of gap -> filler programme, not ads
    "break_fill_target_seconds": 300,  # aim ~5-min breaks when filling a slot
    "break_min_seconds": 120,
    "break_max_seconds": 360,
    "break_min_part_minutes": 8,       # never break more often than every 8 min of content
    # The regulator's actual unit. Every control above is per-slot or
    # per-programme, and no combination of them can hold a limit expressed per
    # CLOCK HOUR: an hour carrying two junctions already spends ~2x
    # break_target_seconds before a single mid-programme break exists. Measured
    # on a real week, per-slot tuning alone still left 47 hours of 7 breaching
    # the IBA ceiling. This is the budget the schedule build spends down
    # (schedule_generator._HourAdvertBudget) — when an hour is out of room the
    # time goes to a filler programme or to the programme itself, never to a
    # card or a blank. 0/None = uncapped (the old behaviour).
    "max_advert_seconds_per_hour": 420,   # 7 min — the IBA one-hour ceiling
    # Programme starts land on this grid. Was effectively 30 (:00/:30 only),
    # which is what made slot-stretching so expensive in advertising — see
    # _plan_programme_slot.
    "slot_grid_minutes": 10,
    # Old UK-TV quirk: a brief cut to black between a programme and its break,
    # and between individual spots within a break, before the next item comes
    # up. Adjustable / can be turned off entirely.
    "blackout_enabled": True,
    "blackout_seconds": 0.5,
    # Overnight closedown alternates the plain test card with a short loop of
    # real teletext pages (index/listings/news/weather) — real ETV
    # stations showed rotating Oracle/teletext pages overnight rather than
    # just colour bars. Off falls back to the plain test card only.
    "closedown_teletext_enabled": True,
    # Real early-1980s commercial startup: the pre-transmission caption while the
    # transmitter warms up, then the station's own clock ticking the final
    # stretch to the first programme's start, THEN the day's first programme —
    # not a hard cut straight from the overnight test card/teletext loop into
    # breakfast. Reserved off the END of the overnight gap (see
    # build_startup_sequence); if the gap's too short to fit both, the
    # sequence is skipped rather than eating into real programming.
    #
    # `startup_caption_minutes` was `startup_iba_minutes` until 2026-08-07;
    # _startup_caption_minutes reads the old key when the new one is absent, so
    # an advert_rules.json written before the rename keeps its setting.
    "startup_sequence_enabled": True,
    "startup_caption_minutes": 3,
    "startup_clock_minutes": 2,
    "breaks_by_duration": [
        {"max_minutes": 20, "breaks": 0},
        {"max_minutes": 35, "breaks": 1},
        {"max_minutes": 55, "breaks": 2},
        {"max_minutes": 80, "breaks": 3},
        {"max_minutes": 9999, "breaks": 4},
    ],
}

_PROGRAMME_KINDS = ("programme", "program", "film")


# Ready-made advert profiles, each shaped like a real broadcaster's rules. The
# UI offers them as a dropdown that fills the form in — nothing is saved until
# the operator presses Save, so a preset is a starting point they can adjust,
# not a hidden mode.
#
# `adverts_per_hour` is what this station measured for that shape on a real
# day's schedule, so the choice can be made on the number rather than the
# theory. It's descriptive, not a control.
ADVERT_PRESETS = [
    {
        "id": "uk_1980s",
        "name": "UK — 1980s commercial (IBA code)",
        "desc": "Six minutes an hour averaged over the day, seven at most in any one hour. "
                "Short breaks, one centre break in a half-hour show. Gaps are closed with "
                "continuity rather than more spots.",
        "adverts_per_hour": "~6",
        "rules": {
            "break_target_seconds": 140, "max_advert_seconds": 45,
            "max_advert_seconds_per_hour": 420,
            "break_min_seconds": 90, "break_max_seconds": 180,
            "break_fill_target_seconds": 140,
            "gap_advert_max_seconds": 60, "blackout_enabled": True, "blackout_seconds": 0.5,
            "breaks_by_duration": [
                {"breaks": 0, "max_minutes": 15}, {"breaks": 1, "max_minutes": 40},
                {"breaks": 2, "max_minutes": 70}, {"breaks": 3, "max_minutes": 110},
                {"breaks": 4, "max_minutes": 9999}],
        },
    },
    {
        "id": "uk_modern",
        "name": "UK — modern commercial (Ofcom)",
        "desc": "Twelve minutes at most in any clock hour, averaging seven. Longer breaks and "
                "more of them than the 1980s allowed.",
        "adverts_per_hour": "~11",
        "rules": {
            "break_target_seconds": 210, "max_advert_seconds": 60,
            "max_advert_seconds_per_hour": 720,
            "break_min_seconds": 120, "break_max_seconds": 260,
            "break_fill_target_seconds": 210,
            "gap_advert_max_seconds": 180, "blackout_enabled": False, "blackout_seconds": 0.3,
            "breaks_by_duration": [
                {"breaks": 0, "max_minutes": 12}, {"breaks": 2, "max_minutes": 35},
                {"breaks": 3, "max_minutes": 65}, {"breaks": 4, "max_minutes": 100},
                {"breaks": 5, "max_minutes": 9999}],
        },
    },
    {
        "id": "us_network",
        "name": "US — network television",
        "desc": "Heavier and more frequent than anything UK rules permitted: breaks every few "
                "minutes and mostly 30-second spots.",
        "adverts_per_hour": "~14",
        "rules": {
            "break_target_seconds": 180, "max_advert_seconds": 35,
            "max_advert_seconds_per_hour": 900,
            "break_min_seconds": 120, "break_max_seconds": 300,
            "break_fill_target_seconds": 180,
            "gap_advert_max_seconds": 180, "blackout_enabled": False, "blackout_seconds": 0.2,
            "breaks_by_duration": [
                {"breaks": 0, "max_minutes": 8}, {"breaks": 2, "max_minutes": 22},
                {"breaks": 4, "max_minutes": 40}, {"breaks": 6, "max_minutes": 70},
                {"breaks": 8, "max_minutes": 9999}],
        },
    },
    {
        "id": "sparse",
        "name": "Sparse — a break between programmes only",
        "desc": "Nothing interrupts a programme. Advertising appears only at the junction "
                "between one and the next.",
        "adverts_per_hour": "~3",
        "rules": {
            "break_target_seconds": 120, "max_advert_seconds": 45,
            "max_advert_seconds_per_hour": 240,
            "break_min_seconds": 60, "break_max_seconds": 120,
            "break_fill_target_seconds": 120,
            "gap_advert_max_seconds": 60, "within_programme_breaks": False,
            "blackout_enabled": True, "blackout_seconds": 0.5,
            "breaks_by_duration": [{"breaks": 0, "max_minutes": 9999}],
        },
    },
    {
        "id": "none",
        "name": "None — no advertising at all",
        "desc": "A public-service channel. Junctions still carry idents and continuity.",
        "adverts_per_hour": "0",
        "rules": {
            "enabled": False, "within_programme_breaks": False,
            "gap_advert_max_seconds": 0, "max_advert_seconds_per_hour": 0,
            "breaks_by_duration": [{"breaks": 0, "max_minutes": 9999}],
        },
    },
]


def load_advert_rules() -> dict:
    rules = dict(_DEFAULTS)
    try:
        data = json.loads(_rules_path().read_text())
        rules.update({k: data[k] for k in data})
    except Exception:  # noqa: BLE001
        pass
    return rules


def bumper_gain(rules: dict | None = None) -> float:
    """The break bumpers' own trim in dB, 0 for none. By ear: ten down is half as
    loud. Turning the FILE down does nothing, as the player evens files out."""
    import math
    try:
        v = float((load_advert_rules() if rules is None else rules).get("break_bumper_volume", 100))
    except (TypeError, ValueError):
        return 0.0
    return round(10 * math.log2(min(100.0, max(10.0, v)) / 100), 1) if v == v else 0.0


_BLACKOUT_RAW_DIR = Path("graphics")


def ensure_blackout(cache_root: Path, seconds: float) -> AssetManifest | None:
    """A brief black+silent filler clip, generated once per duration and
    cached/normalized like any other asset. Used as the little "cut to black"
    beat old UK stations had between a programme and its break, and between
    individual spots within a break."""
    from .asset_pipeline import WIDTH, HEIGHT, FPS
    import subprocess

    seconds = max(0.1, float(seconds))
    raw = _BLACKOUT_RAW_DIR / f"blackout_{seconds:.2f}s.mp4"
    if not raw.exists():
        raw.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=black:size={WIDTH}x{HEIGHT}:rate={FPS}:duration={seconds}",
            "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo",
            "-t", str(seconds),
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", *COLOR_ARGS,
            "-c:a", "aac", "-b:a", "128k",
            str(raw),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            logger.error("Blackout clip generation failed: %s", result.stderr.strip())
            return None
    return normalize_asset(raw, "blackout", cache_root, title="")


def _interleave(pieces: List[AssetManifest], filler: AssetManifest | None) -> List[AssetManifest]:
    """Insert `filler` between every consecutive pair in `pieces`."""
    if not filler or len(pieces) < 2:
        return pieces
    out = [pieces[0]]
    for p in pieces[1:]:
        out.append(filler)
        out.append(p)
    return out


def _collapse_seamless(pieces: List[AssetManifest], cache_root: Path,
                       rules: dict, label: str) -> List[AssetManifest]:
    """Collapse a break's run of separately-stitched clips into ONE continuous
    asset (see asset_pipeline.render_seamless) so the player never hits a
    discontinuity — and its per-clip audio-decoder re-init glitch — between
    adverts. Controlled by `seamless_breaks_enabled` (default on); if the
    render fails for any reason the original list is returned untouched, so a
    break is never lost to this optimisation."""
    if not rules.get("seamless_breaks_enabled", True) or len(pieces) < 2:
        return pieces
    merged = render_seamless(pieces, "advert", label, cache_root)
    if merged is None:
        logger.warning("Seamless collapse failed for %s; using un-merged pieces", label)
        return pieces
    return [merged]


def breaks_for_duration(minutes: float, rules: dict) -> int:
    """How many ad breaks a programme of this length should carry."""
    for band in sorted(rules.get("breaks_by_duration", []), key=lambda b: b["max_minutes"]):
        if minutes <= band["max_minutes"]:
            return int(band["breaks"])
    return 0


def plan_slot_breaks(content_secs: float, slot_secs: float, rules: dict,
                     lead_secs: Optional[float] = None):
    """Break plan that STRETCHES `content_secs` of programme to exactly fill a
    `slot_secs` slot (the next :00/:30) — real UK-TV practice: a 20-min show in
    a 30-min slot gets a break at the 10-min mark + a closing break before the
    junction, not a trailing test card.

    `lead_secs` is the airtime reserved for the junction that INTRODUCES this
    programme (the assigned programme_junction sequence — bumper/adverts/card —
    or just the plain ident if none). It's part of the slot too, so it's
    subtracted from the fillable gap; pass None to fall back to the plain
    junction_ident_seconds (old behaviour). Getting this right is what stops the
    junction sequence eating the programme's tail.

    Returns a list of {"at": content-second-to-break, "target":
    break-length-secs}. The breaks are spaced WITHIN the content (none at the
    very end): the programme plays out to its finish and the single
    between-programme junction that follows carries the closing ad break, so a
    show doesn't get its own closing break immediately followed by the junction's
    break (that "two ad breaks back to back at the boundary" is what a
    content-end break caused once the junction became a full advert sequence
    rather than a 10s ident). Or:
      * [] when the slot barely exceeds the content (< one break's worth) — a
        brief continuity card covers the sliver;
      * None when the gap is too big to fill with ad breaks alone
        (> break_fill_max_seconds, or the breaks would each exceed
        break_max_seconds) — the caller should use a filler programme instead.
    The break lengths are chosen so content + breaks + the junction reserve ==
    the slot exactly, so the next programme starts on its published time."""
    ident = float(rules.get("junction_ident_seconds", 20)) if lead_secs is None else float(lead_secs)
    fill = slot_secs - content_secs - ident
    min_break = float(rules.get("break_min_seconds", 120))
    max_break = float(rules.get("break_max_seconds", 360))
    target = float(rules.get("break_fill_target_seconds", 300))
    min_part = float(rules.get("break_min_part_minutes", 8)) * 60.0
    max_fill = float(rules.get("break_fill_max_seconds", 720))
    if fill < min_break:
        return []                     # sliver — a short card covers it
    if fill > max_fill:
        return None                   # too big — use a real filler programme
    n_by_fill = max(1, round(fill / target))
    n_by_content = max(1, int(content_secs // min_part))
    n = min(n_by_fill, n_by_content)
    per = fill / n
    # If each break would be too long, add more breaks (up to how often the
    # content can bear one) rather than giving up on filling with ads.
    while per > max_break and n < n_by_content:
        n += 1
        per = fill / n
    if per > max_break:
        return None                   # even max breaks too long — filler instead
    # Space the breaks evenly THROUGH the content (i/(n+1), so the last one is
    # at n/(n+1) of the way in, NOT at content end) — the programme finishes and
    # the junction after it is the between-programme break. Matches how the
    # length-banded path (choose_break_times) already places its breaks.
    return [{"at": round(content_secs * i / (n + 1), 1), "target": round(per, 1)}
            for i in range(1, n + 1)]


def choose_break_times(points, n: int, total: float, min_gap: float) -> List[float]:
    """Decide WHERE `n` mid-programme ad breaks go — the SCHEDULER/rules pick the
    count `n`, the detected `points` only inform placement.

    Returns exactly `n` (or fewer, only if the content genuinely can't hold that
    many `min_gap`-spaced breaks) cut times: each break starts from its evenly
    spaced ideal position and, if a real detected break point sits within half a
    part-length of that ideal (and keeps `min_gap` from its neighbours and the
    ends), snaps to it so the cut lands on an actual scene boundary; otherwise it
    stays at the even position. This is deliberately NOT "one break per detected
    point" — a film with a dozen black/silence dips still gets only the `n`
    breaks its length band calls for, just placed on real cuts."""
    if n <= 0 or total <= 0:
        return []
    valid = sorted(float(p) for p in (points or []) if min_gap <= p <= total - min_gap)
    part = total / (n + 1)
    window = part / 2.0
    times: List[float] = []
    last = 0.0
    for i in range(1, n + 1):
        ideal = part * i
        lo = last + min_gap                    # keep clear of the previous break
        hi = total - min_gap * (n - i + 1)     # leave room for the breaks still to come + the end
        if lo > hi:
            break
        near = [p for p in valid if lo <= p <= hi and p > last and abs(p - ideal) <= window]
        t = min(near, key=lambda p: abs(p - ideal)) if near else min(max(ideal, lo), hi)
        times.append(round(t, 1))
        last = t
    return times


# How far a slot-fill break may be nudged to land on a real scene cut. The
# window used to be half the distance to the neighbouring boundary, which for a
# ONE-break plan is half the film: a Pirates of the Caribbean break planned at
# 66.8 min snapped to 96.1 min, +29.3 minutes, onto the only detected point in
# the file. Air then disagreed with both the Rundown and the schedule's own
# clock-hour advert budget by half an hour (live 2026-08-01, reported as
# "we had adverts but it wasn't listed at that time"). Snapping is meant to
# tidy a cut onto a scene boundary, not to re-time the break.
_MAX_SNAP_SHIFT_SECONDS = 120.0


def snap_plan_to_points(plan, points, total: float, min_gap: float,
                        max_shift: float = _MAX_SNAP_SHIFT_SECONDS):
    """Nudge a slot-fill break plan's cut positions onto nearby real break points
    WITHOUT changing the break count or the break lengths (`target`) — so a
    slot-stretched show keeps its exact slot timing but still cuts on scene
    boundaries. A break sitting at/near content end (a legacy closing break) is
    left in place; the mid-content breaks plan_slot_breaks now produces all snap."""
    if not plan or not points:
        return plan
    valid = sorted(float(p) for p in points if min_gap <= p <= total - min_gap)
    if not valid:
        return plan
    out = []
    prev = 0.0
    for i, b in enumerate(plan):
        at = float(b.get("at", 0))
        is_last = (i == len(plan) - 1)
        nxt = float(plan[i + 1].get("at", total)) if not is_last else total
        if at >= total - min_gap:   # a break at content end (legacy) — leave it
            out.append(b)
            prev = at
            continue
        window = min((at - prev) / 2.0, (nxt - at) / 2.0, float(max_shift))
        near = [p for p in valid if prev + min_gap <= p <= nxt - min_gap and abs(p - at) <= window]
        nb = dict(b)
        if near:
            nb["at"] = round(min(near, key=lambda p: abs(p - at)), 1)
        out.append(nb)
        prev = float(nb["at"])
    return out


# --- Build-time advert picking (schedule generation) -----------------------
# direct_playout.py has its OWN runtime picker (_pick_break_adverts /
# _draw_advert / _advert_brand) for anything with no pre-resolved plan to
# read from (a Control Desk "force break", or a schedule generated before
# this existed). This is the schedule-BUILD-time equivalent: adverts are
# decided once, here, when a day's schedule is generated, and persisted into
# it (break_plan's "adverts", a slot's "junction_adverts", and the resolved
# inter-programme gap) — so playout just plays back a fixed plan instead of
# drawing fresh every time a break airs. See roadmap-codebase-dedup-audit
# memory: this and direct_playout's brand-matching should eventually share
# one implementation rather than two independently-written copies.

_BRAND_SPLIT_RE = re.compile(r"\s*[|｜\-\[\(]\s*")
# A decade/format label with no brand in it ("80's UK TV Advert") that
# commonly leads a filename before the actual brand — skip past it rather
# than group every such advert under one generic "brand".
_GENERIC_ADVERT_PREFIX_RE = re.compile(
    r"^(?:(?:19|20)?\d{2}'?S?\s+)?(?:UK\s+)?(?:BBC\s+)?(?:TV\s+)?"
    r"(?:ADVERTS?|ADVERTISEMENTS?|COMMERCIALS?|PUBLIC\s+INFORMATION\s+FILMS?)$",
    re.IGNORECASE,
)


def advert_brand(path: str) -> str:
    """Best-effort brand/series key from an advert's filename (mirrors
    direct_playout.DirectPlayout._advert_brand), so a break doesn't repeat
    the same brand even across different cuts of it."""
    stem = Path(path).stem
    segments = [s.strip() for s in _BRAND_SPLIT_RE.split(stem) if s.strip()]
    for seg in segments:
        if not _GENERIC_ADVERT_PREFIX_RE.match(seg):
            return seg.upper()
    return (segments[0] if segments else stem).strip().upper()


class AdvertBag:
    """A shuffled bag of eligible adverts, scoped to ONE schedule day-build —
    draws down to empty (then reshuffles) before anything repeats, the same
    fairness rule direct_playout._draw_advert applies at runtime across its
    whole engine lifetime, just scoped to a single generate_day_schedule call
    so a day's adverts are fair across every break that day, not just within
    one break. Kept around after the bag itself empties (see `all`) so
    pick_adverts can still fall back to reusing an earlier-today advert
    rather than leave a break short — see pick_adverts."""

    def __init__(self, eligible: List[dict], pifs=()):
        self.all = list(eligible)
        self.pifs = set(pifs)                # public information films: own length limit
        self._shuffled: List[dict] = []
        self.plays: Dict[str, int] = {}      # path -> times booked this day

    def draw(self) -> Optional[dict]:
        if not self._shuffled:
            if not self.all:
                return None
            self._shuffled = list(self.all)
            random.shuffle(self._shuffled)
        return self._shuffled.pop()


# Each candidate used to cost two stat() calls on the NAS (exists + the
# duration cache's freshness check), and a break draws up to 240 of them plus a
# pass over the whole pool. Once the PiNAS programmes were actually in use a
# weekly rebuild books several hundred breaks, and it spent its time here
# (2026-11-16: ~4-5 min a day). An advert's existence and length don't change
# within a build, so they're remembered for a few minutes.
_SPOT_CACHE: Dict[str, tuple] = {}
_SPOT_TTL = 300.0


def _spot_secs(p: str) -> Optional[float]:
    """Length of an advert file in seconds (0.0 if unknown), None if it's gone."""
    import time as _time
    now = _time.monotonic()
    hit = _SPOT_CACHE.get(p)
    if hit is not None and now - hit[0] < _SPOT_TTL:
        return hit[1]
    secs = (duration_cache.get_duration(p) or 0.0) if Path(p).exists() else None
    if len(_SPOT_CACHE) > 20000:
        _SPOT_CACHE.clear()
    _SPOT_CACHE[p] = (now, secs)
    return secs


# What a spot occupies beyond its own length on air (the player's changeover;
# see direct_playout._CLIP_CHANGEOVER_SECS).
SPOT_CHANGEOVER_SECS = 1.7
# A break this close to its ceiling is full: chasing the last few seconds is
# what put the same very short spots into break after break.
_SHORT_BREAK_OK_SECS = 10.0


# A public information film is an extended spot: it goes in breaks like an advert
# but runs a minute or more, over the "longest advert" setting (45 s, say, which
# shut out 24 of the 35).
PIF_MAX_SECS = 120.0


def spot_limit(max_spot_secs: float, is_pif: bool) -> float:
    """The longest this spot may be; 0 means no limit."""
    return max(max_spot_secs, PIF_MAX_SECS) if max_spot_secs and is_pif else max_spot_secs


def pif_limit(rules: dict) -> int:
    """The most public information films one break may have."""
    try:
        return max(0, min(10, int(rules.get("max_pifs_per_break", _DEFAULTS["max_pifs_per_break"]))))
    except (TypeError, ValueError):
        return _DEFAULTS["max_pifs_per_break"]


def pif_paths(scanner) -> set:
    """Every public information film: adverts from a source tagged PIF."""
    out = set()
    for name, src in (getattr(scanner, "sources", None) or {}).items():
        if src.get("type") == "advert" and "pif" in {str(t).strip().lower() for t in src.get("tags") or []}:
            out |= {i["path"] for i in scanner.get_eligible(name) or [] if i.get("path")}
    return out


# The most airings a day can ask for: a long day at the hour's full allowance.
_LONG_DAY_HOURS = 18
_ENOUGH_ADVERTS = 150       # more than this many never needs the sums below


def for_a_small_library(rules: dict, adverts: List[dict]) -> dict:
    """`rules`, eased for a library with too few adverts to keep to them.

    An advert goes out at most max_advert_plays_per_day times, and a break has a
    least number of adverts and a least length. Those suit a library of hundreds.
    With thirty adverts the day ran out of airings by the afternoon, and with one or
    two hardly a break was long enough, so breaks went out empty, and nothing on the
    page said why. An advert seen again is better than an empty break: with few of
    them each goes out as often as the day needs, shared evenly, and a break may be
    as short as one showing of everything there is. Never twice in the same break."""
    if not adverts or len(adverts) > _ENOUGH_ADVERTS:
        return rules
    longest, shortest = float(rules.get("max_advert_seconds") or 0), float(rules.get("min_advert_seconds") or 0)
    secs = [s for s in (_spot_secs(a.get("path")) for a in adverts if a.get("path"))
            if s and s >= shortest and (not longest or s <= longest)]
    if not secs:
        return rules
    airtime = sum(secs) + SPOT_CHANGEOVER_SECS * len(secs)
    out = dict(rules)
    if rules.get("max_advert_plays_per_day"):
        a_day = _LONG_DAY_HOURS * float(rules.get("max_advert_seconds_per_hour") or 420) / (airtime / len(secs))
        out["max_advert_plays_per_day"] = max(int(rules["max_advert_plays_per_day"]), math.ceil(a_day / len(secs)))
    if rules.get("min_adverts_per_break"):
        out["min_adverts_per_break"] = min(int(rules["min_adverts_per_break"]), len(secs))
    if rules.get("break_min_seconds"):
        out["break_min_seconds"] = min(float(rules["break_min_seconds"]), airtime)
    return out


def pick_adverts(bag: AdvertBag, ceiling: float, max_spot_secs: float = 0,
                 probe_fuzz: float = 0.75, max_iters: int = 240,
                 min_spot_secs: float = 0, max_plays: int = 0,
                 max_pifs: Optional[int] = None, beside=()) -> List[str]:
    """Fill as close to `ceiling` seconds as the library allows WITHOUT EVER
    EXCEEDING it (a true ceiling — a break may come in under it, never over),
    each spot separately capped by `max_spot_secs`, one-brand-per-break
    preferred. Mirrors direct_playout._pick_break_adverts's ceiling logic
    exactly, but draws from a day-scoped `bag` (see AdvertBag) instead of a
    per-engine one.

    Dead air always beats fairness: if the bag runs dry (or nothing left in
    it fits what's still needed) before `ceiling` is reached, this falls back
    to reusing something already shown earlier in the day rather than leave
    the break/gap short — first a same-brand repeat the bag already turned
    up, then anything at all from the full eligible pool. The ONE rule that
    always holds is no advert repeats within this single call's own result, nor
    any of `beside`: what the same break has already."""
    picks: List[str] = []
    used_paths: set = set(beside or ())   # never repeat within THIS pick
    used_brands: set = set()
    deferred: List[str] = []  # same-brand repeats surfaced by the bag, tried before the full-pool fallback
    acc = 0.0
    pifs = getattr(bag, "pifs", ())

    def _fits(p: Optional[str]) -> Optional[float]:
        if not p or p in used_paths:
            return None
        if max_pifs is not None and p in pifs and sum(q in pifs for q in picks) >= max_pifs:
            return None
        secs = _spot_secs(p)
        if secs is None:
            return None
        if max_spot_secs and secs > spot_limit(max_spot_secs, p in pifs):
            return None
        if min_spot_secs and 0 < secs < min_spot_secs:
            return None
        if max_plays and bag.plays.get(p, 0) >= max_plays:
            return None
        secs += SPOT_CHANGEOVER_SECS if secs else 0.0
        if secs > (ceiling - acc) + probe_fuzz:
            return None
        return secs

    # Pass 1: the day-scoped fair bag, one-brand-per-break preferred.
    for _ in range(max_iters):
        if acc >= ceiling - probe_fuzz:
            break
        item = bag.draw()
        if not item:
            break
        p = item.get("path")
        secs = _fits(p)
        if secs is None:
            continue
        brand = advert_brand(p)
        if brand in used_brands:
            deferred.append(p)
            continue
        picks.append(p)
        used_paths.add(p)
        used_brands.add(brand)
        acc += secs

    # Pass 2: same-brand repeats the bag already turned up, before falling
    # further back to reusing anything at all.
    while acc < ceiling - probe_fuzz and deferred:
        p = deferred.pop(0)
        secs = _fits(p)
        if secs is None:
            continue
        picks.append(p)
        used_paths.add(p)
        acc += secs

    # Pass 3: dead air beats fairness — reuse from the WHOLE eligible pool,
    # including adverts already shown earlier today, rather than leave this
    # break/gap short. Still bound by used_paths (no repeat within this pick).
    if acc < ceiling - _SHORT_BREAK_OK_SECS and bag.all:
        pool = list(bag.all)
        random.shuffle(pool)
        for item in pool:
            if acc >= ceiling - _SHORT_BREAK_OK_SECS:
                break
            p = item.get("path")
            secs = _fits(p)
            if secs is None:
                continue
            picks.append(p)
            used_paths.add(p)
            acc += secs

    for p in picks:
        bag.plays[p] = bag.plays.get(p, 0) + 1
    return picks


def _parts_from_cut_indices(programme: AssetManifest, cut_indices: List[int]) -> List[AssetManifest]:
    """Given decided segment-boundary cut indices, build the final part list."""
    segs = programme.segments
    bounds = [0] + cut_indices + [len(segs)]
    parts: List[AssetManifest] = []
    for p, (a, b) in enumerate(zip(bounds, bounds[1:]), start=1):
        sl = segs[a:b]
        if not sl:
            continue
        parts.append(replace(
            programme,
            title=f"{programme.title} (Part {p})",
            segments=sl,
            total_duration=round(sum(d for _, d in sl), 3),
        ))
    return parts if len(parts) > 1 else [programme]


def split_manifest_into_parts(programme: AssetManifest, n_breaks: int,
                              min_part_sec: float) -> List[AssetManifest]:
    """Slice a programme's segments into n_breaks+1 EVENLY-SIZED contiguous
    parts at segment boundaries — the fallback used when no real break points
    are known for this file. Keeps each part at least `min_part_sec` long
    where possible."""
    segs = programme.segments
    total = programme.total_duration
    n_parts = n_breaks + 1
    if n_parts <= 1 or total < min_part_sec * 2 or len(segs) < n_parts:
        return [programme]

    part_len = total / n_parts
    if part_len < min_part_sec:
        n_parts = max(1, int(total // min_part_sec))
        if n_parts <= 1:
            return [programme]
        part_len = total / n_parts

    cum, s = [], 0.0
    for _, dur in segs:
        s += dur
        cum.append(s)

    cut_indices: List[int] = []
    for i in range(1, n_parts):
        target = part_len * i
        idx = bisect.bisect_left(cum, target)
        idx = min(max(idx, 1), len(segs) - 1)
        if not cut_indices or idx > cut_indices[-1]:
            cut_indices.append(idx)

    return _parts_from_cut_indices(programme, cut_indices)


def split_manifest_at_times(programme: AssetManifest, break_times: List[float],
                            min_part_sec: float) -> List[AssetManifest]:
    """Slice a programme at REAL break times (seconds — from detection or
    hand-entered in the Library), snapping each to the nearest segment
    boundary. This is authentic: it puts the break where the original
    broadcast actually cut, rather than an evenly-paced guess. Points too
    close to the very start/end (within `min_part_sec`) are dropped so we
    don't create a near-empty sliver part."""
    segs = programme.segments
    total = programme.total_duration
    if not break_times or len(segs) < 2:
        return [programme]

    cum, s = [], 0.0
    for _, dur in segs:
        s += dur
        cum.append(s)

    cut_indices: List[int] = []
    for t in sorted(break_times):
        if t < min_part_sec or t > total - min_part_sec:
            continue
        idx = bisect.bisect_left(cum, t)
        idx = min(max(idx, 1), len(segs) - 1)
        if not cut_indices or idx > cut_indices[-1]:
            cut_indices.append(idx)

    if not cut_indices:
        return [programme]
    return _parts_from_cut_indices(programme, cut_indices)


def _adverts_segment(scanner, cache_root: Path, rules: dict, junction: dict,
                     overlay_audio: Optional[Path] = None,
                     overlay_duck_db: float = -18.0) -> tuple[List[AssetManifest], bool]:
    """The 'adverts' step of a junction sequence: a run of spots sized to the
    target break length, with some fraction swapped for promo trailers (falls
    back to plain adverts if no 'promos' source is configured).

    If `overlay_audio` is given (a continuity line queued by the 'continuity'
    step later in this same junction), it's mixed onto the FIRST promo trailer
    picked here rather than aired as its own separate clip afterwards — real
    UK TV convention is a continuity announcer talking over a trailer, not a
    silence-then-caption-card. Returns whether it was actually consumed (no
    promo may get picked at all, e.g. no 'promos' source configured) so the
    caller knows whether it still needs to build a standalone clip."""
    target = rules.get("break_target_seconds", 180)
    min_ads = rules.get("min_adverts_per_break", 2)
    max_ads = rules.get("max_adverts_per_break", 8)
    promo_ratio = float(junction.get("promo_ratio", 0.0))
    has_promos = "promos" in getattr(scanner, "sources", {})

    out: List[AssetManifest] = []
    consumed = False
    acc, n, n_promo = 0.0, 0, 0
    while n < max_ads and (n < min_ads or acc < target):
        use_promo = has_promos and promo_ratio > 0 and random.random() < promo_ratio
        source = "promos" if use_promo else "adverts"
        item = scanner.get_random_from_source(source)
        if not item and use_promo:
            item, use_promo = scanner.get_random_from_source("adverts"), False
        if not item:
            break
        apply_vo = use_promo and overlay_audio and not consumed
        m = normalize_asset(Path(item["path"]), "promo" if use_promo else "advert",
                            cache_root, title=Path(item["filename"]).stem,
                            voiceover_audio=overlay_audio if apply_vo else None,
                            voiceover_duck_db=overlay_duck_db,
                            voiceover_start_offset=_voiceover_cue(scanner, item["path"]) if apply_vo else 0.0)
        if not m:
            continue
        if apply_vo:
            consumed = True
        out.append(m)
        acc += m.total_duration
        n += 1
        n_promo += 1 if use_promo else 0
    logger.debug("Ad break: %d spots (%d promo), %.0fs, voiceover overlaid=%s",
                n, n_promo, acc, consumed)
    return out, consumed


def build_break(scanner, cache_root: Path, rules: dict, part_no: int,
                day_name: str = None, now_min: int = None,
                programme_title: str = None) -> List[AssetManifest]:
    """Build one junction sequence (per config/junctions.json) for the
    daypart/time it's happening in — typically: bumper -> adverts (some
    promo).

    This is ONLY ever called for a break WITHIN a single programme (splitting
    it into parts — see plan_with_breaks, its one caller); it deliberately
    never shows the station ident, regardless of what the junction template's
    sequence says. Idents mark a genuine change of programme (a fresh show
    getting its own ident is real UK TV convention) — a mid-show ad break
    isn't that, it cuts straight back into the next part. The junction
    between two DIFFERENT programmes — same shape, but WITH the ident — is
    build_programme_junction below, reached via
    schedule_builder.insert_programme_junctions().

    The junction's "continuity" step is a spoken "We continue with..." line
    mixed over a promo trailer within the break where possible; if no
    trailer gets picked it's simply dropped — it never airs standalone, and
    the resume card after the break stays silent (user preference)."""
    junction = {"name": "standard_break", "sequence": ["bumper", "adverts", "continuity"],
                "promo_ratio": 0.0}
    steps = junction.get("sequence", ["bumper", "adverts"])
    if "adverts" not in steps:
        # The daypart-resolved junction isn't shaped like an ad break at all
        # — e.g. the overnight "closedown" template (continuity/ident/clock/
        # anthem/testcard, no adverts step) if this gets called during the
        # small hours. build_break's contract is "produce an ad break";
        # silently returning nothing here is what made the Control Desk's
        # "Go to Commercial Break" button fail with "could not build a
        # break" whenever pressed overnight. Fall back to a real break
        # shape rather than the daypart's non-break template.
        logger.info("Junction '%s' has no adverts step (daypart isn't break-shaped); "
                   "falling back to standard_break", junction.get("name", "?"))
        junction = {"name": "standard_break", "sequence": ["bumper", "adverts", "continuity"],
                   "promo_ratio": junction.get("promo_ratio", 0.0)}
        steps = junction["sequence"]
    out: List[AssetManifest] = []

    vo_cfg = load_voiceover_config()
    continuity_text = None
    if "continuity" in steps and rules.get("voiceover_enabled", True):
        continuity_text = _written_line("transition", {"title": programme_title},
                                        lambda: transition_line(programme_title))
    overlay_audio = None
    if continuity_text:
        try:
            overlay_audio = resolve_voice_audio(continuity_text, "transition")
        except Exception as e:  # noqa: BLE001 — a TTS failure must not cost us the break
            logger.warning("Continuity voiceover failed (%s); break will be silent", e)
    overlay_consumed = False

    for step in steps:
        if step == "bumper" and rules.get("use_bumpers", True):
            b = scanner.get_random_from_source("bumpers")
            if b:
                m = normalize_asset(Path(b["path"]), "bumper", cache_root,
                                    title=f"End of Part {part_no}")
                if m:
                    out.append(m)
        elif step == "adverts":
            ads, overlay_consumed = _adverts_segment(
                scanner, cache_root, rules, junction,
                overlay_audio if vo_cfg.get("overlay_enabled", True) else None,
                vo_cfg.get("overlay_duck_db", -18.0))
            out.extend(ads)
        elif step in ("ident", "continuity"):
            # ident: never mid-programme (see docstring). continuity: spoken
            # over a promo trailer or the resume card, never standalone.
            continue

    if rules.get("blackout_enabled", True):
        blackout = ensure_blackout(cache_root, rules.get("blackout_seconds", 0.5))
        out = _interleave(out, blackout)

    if overlay_audio and not overlay_consumed:
        logger.debug("Break %d continuity line found no promo trailer to ride on; dropped", part_no)
    logger.info("Built break %d via junction '%s': %d pieces",
                part_no, junction.get("name", "?"), len(out))
    return _collapse_seamless(out, cache_root, rules, f"Break {part_no}")


def build_programme_junction(scanner, cache_root: Path, rules: dict, day_name: str = None,
                             now_min: int = None, next_title: str = None,
                             after_title: str = None) -> List[AssetManifest]:
    """The junction from the end of one programme into a genuinely NEW one —
    schedule_builder.insert_programme_junctions hands off to this via the
    'programme_junction' plan marker. Treated exactly like a mid-programme
    commercial break (same bumper -> ad-run shape, same cut-to-black beats as
    build_break), with one difference: it closes on the return ident, spoken
    over with the "coming up next..." line, since an actual new show is
    starting — not just the next part of the current one, which is exactly
    when build_break deliberately withholds the ident (see its docstring).

    Sequence: cut to black -> end bumper -> cut to black -> advert run (each
    spot separated by its own cut to black, same as build_break) -> cut to
    black -> return ident (+ "coming up next..." voiceover, fading in/out,
    cued past the ident's own music intro) -> the new programme."""
    junction = {"name": "standard_break", "sequence": ["bumper", "adverts", "continuity"],
                "promo_ratio": 0.0}
    steps = junction.get("sequence", ["bumper", "adverts"])
    if "adverts" not in steps:
        # Same non-break-shaped-daypart fallback as build_break (e.g. the
        # junction resolves to the overnight "closedown" template right at
        # the edge of the closedown daypart) — a programme junction always
        # needs a real ad-break shape to build.
        logger.info("Junction '%s' has no adverts step (daypart isn't break-shaped); "
                   "falling back to standard_break", junction.get("name", "?"))
        junction = {"name": "standard_break", "sequence": ["bumper", "adverts", "continuity"],
                   "promo_ratio": junction.get("promo_ratio", 0.0)}
        steps = junction["sequence"]

    vo_cfg = load_voiceover_config()
    continuity_text = None
    if next_title and rules.get("coming_up_next_enabled", True) and rules.get("voiceover_enabled", True):
        continuity_text = _written_line("coming_up_next", {"title": next_title},
                                        lambda: coming_up_next_line(next_title, after_title))
    overlay_audio = None
    if continuity_text:
        try:
            overlay_audio = resolve_voice_audio(continuity_text, "coming_up_next")
        except Exception as e:  # noqa: BLE001 — a TTS failure must not cost us the junction
            logger.warning("Coming-up-next voiceover failed (%s); ident will be silent", e)

    body: List[AssetManifest] = []
    for step in steps:
        if step == "bumper" and rules.get("use_bumpers", True):
            b = scanner.get_random_from_source("bumpers")
            if b:
                m = normalize_asset(Path(b["path"]), "bumper", cache_root, title="End of Programme")
                if m:
                    body.append(m)
        elif step == "adverts":
            ads, _ = _adverts_segment(scanner, cache_root, rules, junction)
            body.extend(ads)
        elif step in ("ident", "continuity"):
            # ident: added once below, after the ad run, not per the
            # template. continuity: spoken over the ident itself here, not a
            # trailer within the break.
            continue

    blackout = (ensure_blackout(cache_root, rules.get("blackout_seconds", 0.5))
               if rules.get("blackout_enabled", True) else None)
    if blackout:
        body = _interleave(body, blackout)  # cut to black between the bumper and each spot, same beat as build_break

    out: List[AssetManifest] = []
    if blackout:
        out.append(blackout)  # the cut to black as the previous programme ends
    # Collapse the bumper+advert run into one seamless clip so there's no
    # per-clip audio glitch switching between spots; the ident that follows
    # stays a separate asset (it carries the "coming up next" voice-over).
    out.extend(_collapse_seamless(body, cache_root, rules, "Programme junction"))

    ident = scanner.get_random_from_source("idents")
    if ident:
        apply_vo = bool(overlay_audio)
        m = normalize_asset(Path(ident["path"]), "ident", cache_root, title=station_identity.name(),
                            voiceover_audio=overlay_audio if apply_vo else None,
                            voiceover_duck_db=vo_cfg.get("overlay_duck_db", -18.0),
                            voiceover_start_offset=_voiceover_cue(scanner, ident["path"]) if apply_vo else 0.0)
        if m:
            if blackout:
                out.append(blackout)  # the cut to black as the ad run finishes, before the ident
            out.append(m)
    elif overlay_audio:
        logger.warning("Coming-up-next voiceover had no ident to speak over; dropped "
                       "(voice-overs only ever play over an ident/card, never bare)")

    logger.info("Built programme junction via '%s': %d pieces", junction.get("name", "?"), len(out))
    return out


_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _tomorrows_opener(scheduler, day_name: Optional[str]):
    """(title, time) of tomorrow's first scheduled slot, for a closedown line
    that names what's actually opening the service again — real regional stations
    signed off naming the next morning's first programme, not a generic
    "see you tomorrow". None, None if there's no schedule to look at."""
    if not scheduler or not day_name or day_name not in _DAYS:
        return None, None
    tomorrow = _DAYS[(_DAYS.index(day_name) + 1) % 7]
    try:
        slots = sorted(scheduler.get_day_schedule(tomorrow) or [],
                       key=lambda s: s.get("time", "99:99"))
        # Skip a leading closedown slot (e.g. an overnight loop straight
        # through to breakfast) — that's not a programme worth naming.
        for s in slots:
            if s.get("type") != "closedown" and s.get("title"):
                return s["title"], s.get("time")
    except Exception as e:  # noqa: BLE001
        logger.debug("Could not look up tomorrow's opener: %s", e)
    return None, None


def build_closedown(scanner, cache_root: Path, target_minutes: float,
                    day_name: str = None, now_min: int = None, scheduler=None,
                    precomputed_closedown: tuple = None,
                    include_startup: bool = True,
                    startup_seconds_override: Optional[float] = None) -> List[AssetManifest]:
    """Build the end-of-day sequence per the 'closedown' junction template:
    continuity -> ident -> test card, with the test card repeated (cheap — no
    re-encode, same cached clip reused) to roughly fill the scheduled span.
    The channel loops back to the day's first slot (breakfast) afterwards,
    which is exactly the right behaviour for 'normal service resumes'.

    If closedown_teletext_enabled (config/advert_rules.json), the test card
    alternates with a short teletext-pages loop (index/listings/news/weather)
    — real ETV stations showed rotating Oracle/teletext pages overnight
    rather than just colour bars. `scheduler` (a ScheduleManager) is needed
    to render the listings page; without one that page is simply skipped.

    `precomputed_closedown`, if given, is an already-resolved (text, audio)
    pair for the sign-off line — used by direct_playout.py's background
    priming (_prime_closedown_async) so the (possibly LLM-written) line and
    its TTS synth never happen on the live playout thread. None (the
    default) reproduces today's behaviour exactly: the line is generated and
    resolved right here, synchronously.

    `include_startup` False means the caller is substituting its own startup
    routine (a saved sequence tagged "startup"); pass its measured length as
    `startup_seconds_override` so the overnight loop stops exactly that far
    short of the first programme and the substitute lands on the boundary."""
    from .testcard import ensure_testcard

    junction = {"sequence": ["continuity", "ident", "testcard"]}
    steps = junction.get("sequence", ["continuity", "ident", "testcard"])

    ad_rules = load_advert_rules()
    vo_cfg = load_voiceover_config()
    continuity_wanted = "continuity" in steps and ad_rules.get("voiceover_enabled", True)
    overlay_audio = None
    if precomputed_closedown is not None:
        closedown_text, overlay_audio = precomputed_closedown
    else:
        next_title, next_time = _tomorrows_opener(scheduler, day_name)
        closedown_text = (
            _written_line("closedown", {"title": next_title, "time_str": next_time},
                          lambda: closedown_line(next_title, next_time))
            if next_title and next_time else closedown_line(next_title, next_time))
        if continuity_wanted:
            try:
                overlay_audio = resolve_voice_audio(closedown_text, "closedown")
            except Exception as e:  # noqa: BLE001
                logger.warning("Closedown voiceover failed (%s); sign-off will be silent", e)
    if closedown_text:
        try:
            import playout_log
            playout_log.log_event("vo", "closedown", 0.0, text=closedown_text)
        except Exception:  # noqa: BLE001
            pass
    overlay_consumed = False

    out: List[AssetManifest] = []
    for step in steps:
        if step == "ident":
            i = scanner.get_random_from_source("idents")
            if i:
                apply_vo = bool(overlay_audio) and not overlay_consumed
                m = normalize_asset(Path(i["path"]), "ident", cache_root, title=station_identity.name(),
                                    voiceover_audio=overlay_audio if apply_vo else None,
                                    voiceover_duck_db=vo_cfg.get("overlay_duck_db", -18.0),
                                    voiceover_start_offset=_voiceover_cue(scanner, i["path"]) if apply_vo else 0.0)
                if m:
                    out.append(m)
                    if apply_vo:
                        overlay_consumed = True
        elif step == "clock":
            from .clock_ident import build_clock_ident
            m = build_clock_ident(cache_root)
            if m:
                out.append(m)
        elif step == "anthem":
            a = scanner.get_random_from_source("anthems")
            if a:
                m = normalize_asset(Path(a["path"]), "anthem", cache_root, title="National Anthem")
                if m:
                    out.append(m)
        elif step == "testcard":
            # One cut to black as we drop into the overnight loop, not
            # between every repeat (that would flicker distractingly all
            # night).
            if ad_rules.get("blackout_enabled", True) and out:
                b = ensure_blackout(cache_root, ad_rules.get("blackout_seconds", 0.5))
                if b:
                    out.append(b)

            tt = None
            if ad_rules.get("closedown_teletext_enabled", True):
                from .teletext_video import build_teletext_loop
                tt = build_teletext_loop(cache_root, scheduler=scheduler, media_scanner=scanner)

            # Reserve time off the END of the gap for the startup sequence
            # (caption -> clock -> first programme) — see
            # build_startup_sequence — so the test card/teletext loop fills
            # everything BEFORE it, not the whole gap. This reservation IS how
            # the startup works out when to begin: the loop stops
            # `startup_seconds` short of the first programme's scheduled start,
            # and the startup fills exactly that. A 10-minute sequence in front
            # of a 09:00 programme therefore opens at 08:50.
            #
            # `startup_seconds_override` carries the measured length of a SAVED
            # sequence tagged "startup", which replaces the built-in routine and
            # is whatever length the operator built it. Without it this reserved
            # the built-in's caption+clock minutes no matter what was actually
            # going to play, so a longer saved sequence started late and had its
            # tail cut at the programme boundary.
            startup_seconds = 0.0
            if startup_seconds_override is not None:
                startup_seconds = max(0.0, float(startup_seconds_override))
            elif ad_rules.get("startup_sequence_enabled", True):
                startup_seconds = startup_sequence_seconds(ad_rules)

            already = sum(a.total_duration for a in out if a)
            total_needed = max(0.0, target_minutes * 60 - already)
            # Only reserve the startup sequence if the overnight gap is
            # comfortably longer than it — a short gap (e.g. a brief
            # closedown between a late film and an early-morning repeat)
            # just gets the plain loop right up to the first programme,
            # same as before this feature existed.
            fits_startup = startup_seconds > 0 and total_needed > startup_seconds * 1.5
            needed = (total_needed - startup_seconds) if fits_startup else total_needed

            if tt:
                # Real overnight commercial TV service looped teletext pages, not
                # colour bars — the plain test card is reserved for the
                # `else` branch below (no teletext content available), the
                # "genuine signal fault" case, not the routine sign-off.
                repeats = max(1, -(-int(needed) // int(tt.total_duration)))  # ceil div
                out.extend([tt] * repeats)
            else:
                tc = ensure_testcard(cache_root)
                if tc:
                    repeats = max(1, -(-int(needed) // int(tc.total_duration)))  # ceil div
                    out.extend([tc] * repeats)

            if fits_startup and include_startup:
                out.extend(build_startup_sequence(cache_root, ad_rules))
            # When include_startup is False the caller is substituting its own
            # startup routine (a saved sequence tagged "startup"). The time is
            # still RESERVED above, so the teletext/test-card loop stops short
            # and leaves the same room — the caller fills it.
        elif step == "continuity":
            # The goodnight line is spoken OVER the ident (see the "ident"
            # step above), never as its own caption-on-blank-screen clip.
            continue

    if overlay_audio and not overlay_consumed:
        logger.info("Closedown voiceover had no ident to speak over; skipped")

    logger.info("Built closedown: %d pieces, ~%.0f min", len(out), sum(a.total_duration for a in out) / 60)
    return out


def _startup_caption_minutes(ad_rules: dict) -> float:
    """How long the pre-transmission caption is held. Reads the pre-2026-08-07
    `startup_iba_minutes` key when the current `startup_caption_minutes` is
    absent, so an advert_rules.json written before the rename keeps its
    setting instead of silently reverting to the default."""
    v = ad_rules.get("startup_caption_minutes", ad_rules.get("startup_iba_minutes"))
    try:
        return float(v) if v is not None else 3.0
    except (TypeError, ValueError):
        return 3.0


def startup_sequence_seconds(ad_rules: dict) -> float:
    """How long the BUILT-IN startup sequence runs, and therefore how much room
    build_closedown holds back at the end of the overnight gap so the day's
    first programme still starts on its listed time. 0 when the sequence is
    switched off.

    A SAVED sequence tagged "startup" replaces the built-in routine and is
    almost never these same few minutes long, so its caller measures it and
    passes the real figure as build_closedown's `startup_seconds_override` —
    this function is only ever the built-in's own length."""
    if not ad_rules.get("startup_sequence_enabled", True):
        return 0.0
    try:
        clock = float(ad_rules.get("startup_clock_minutes", 2) or 0)
    except (TypeError, ValueError):
        clock = 2.0
    return (_startup_caption_minutes(ad_rules) + clock) * 60


def build_startup_sequence(cache_root: Path, ad_rules: dict) -> List[AssetManifest]:
    """The real early-1980s ETV pre-transmission routine, tacked onto the
    end of the overnight closedown gap so the day's first programme is led
    into properly rather than cut to cold: the pre-transmission caption while
    the transmitter warms up, held/repeated for `startup_caption_minutes`, then
    the station's ETV clock ticking (in real time, like any other use of
    clock_ident) the final `startup_clock_minutes` up to the first programme's
    start, with a cut-to-black between the two beats and into whatever follows
    (the first programme)."""
    from .startup_caption import ensure_startup_caption
    from .clock_ident import build_clock_ident

    out: List[AssetManifest] = []
    blackout = (ensure_blackout(cache_root, ad_rules.get("blackout_seconds", 0.5))
               if ad_rules.get("blackout_enabled", True) else None)

    caption_minutes = _startup_caption_minutes(ad_rules)
    caption = ensure_startup_caption(cache_root)
    if caption and caption_minutes > 0:
        repeats = max(1, -(-int(caption_minutes * 60) // int(caption.total_duration)))  # ceil div
        out.extend([caption] * repeats)
        if blackout:
            out.append(blackout)

    clock_minutes = float(ad_rules.get("startup_clock_minutes", 2))
    if clock_minutes > 0:
        m = build_clock_ident(cache_root, hold_seconds=clock_minutes * 60)
        if m:
            out.append(m)
            if blackout:
                out.append(blackout)

    logger.info("Built startup sequence: %d pieces, ~%.1f min", len(out),
               sum(a.total_duration for a in out) / 60)
    return out


# Idents rarely open cold on the announcer — a beat of the sting/music plays
# first. Used whenever a specific ident has no voiceover_cue_seconds set of
# its own in the Library (music timing varies clip to clip, so it's also
# hand-editable per file there).
_DEFAULT_VOICEOVER_CUE_SECONDS = 1.5


def _voiceover_cue(scanner, source_path: Optional[str]) -> float:
    """How many seconds into `source_path` a voice-over overlaid onto it
    should start speaking — the Library-editable voiceover_cue_seconds
    metadata field if set, else _DEFAULT_VOICEOVER_CUE_SECONDS."""
    if not source_path:
        return _DEFAULT_VOICEOVER_CUE_SECONDS
    try:
        from metadata_store import MetadataStore, find_source_for_path
        found = find_source_for_path(getattr(scanner, "sources", {}), source_path)
        if not found:
            return _DEFAULT_VOICEOVER_CUE_SECONDS
        source_name, source_root = found
        meta = MetadataStore().load(source_name, source_root, source_path)
        cue = (meta or {}).get("voiceover_cue_seconds")
        return float(cue) if cue is not None else _DEFAULT_VOICEOVER_CUE_SECONDS
    except Exception as e:  # noqa: BLE001
        logger.debug("Could not look up voice-over cue for %s: %s", source_path, e)
        return _DEFAULT_VOICEOVER_CUE_SECONDS


def _real_break_points(scanner, source_path: Optional[str]) -> List[float]:
    """Look up any known real break points (detected or hand-entered in the
    Library) for this file's metadata sidecar. Empty if none are known."""
    if not source_path:
        return []
    try:
        from metadata_store import MetadataStore, find_source_for_path
        found = find_source_for_path(getattr(scanner, "sources", {}), source_path)
        if not found:
            return []
        source_name, source_root = found
        meta = MetadataStore().load(source_name, source_root, source_path)
        return list((meta or {}).get("break_points") or [])
    except Exception as e:  # noqa: BLE001
        logger.debug("Could not look up break points for %s: %s", source_path, e)
        return []


def plan_with_breaks(programme: AssetManifest, scanner, cache_root: Path,
                     rules: dict, day_name: str = None, now_min: int = None,
                     source_path: str = None, no_breaks: bool = False) -> List[AssetManifest]:
    """Expand a programme into [part, break, part, break, ...] per the rules.

    If real break points are known for this file (detected via the analysis
    pipeline, or hand-entered in the Library UI), the programme is split
    exactly there — authentic to where the original broadcast actually cut.
    Otherwise falls back to an evenly-paced split sized by `breaks_by_duration`.

    Returns [programme] unchanged if breaks are disabled or it's too short.
    `day_name`/`now_min` (minutes since midnight when this programme starts)
    let the rules engine pick the right junction template for the daypart.
    `no_breaks` forces a straight-through play (a junction gap-filler whose slot
    budget covers file + ident only — see schedule_generator._pad_to_nice_start
    and direct_playout._play_programme_with_breaks, the live-path counterpart).

    NB: the direct-playback engine (the live station) reads the per-slot
    no_breaks flag directly; this HLS/producer-render path is handed a plain
    AssetManifest and does not yet thread that flag from the slot (build_plan_
    from_slots' 5-tuple plan would need widening), so callers there pass it
    explicitly if they know it. The parameter exists so both paths honour the
    same contract.
    """
    if no_breaks or not (rules.get("enabled") and rules.get("within_programme_breaks")):
        return [programme]
    if programme.kind not in _PROGRAMME_KINDS:
        return [programme]

    min_part_sec = rules.get("min_part_minutes", 5) * 60
    # The length band decides HOW MANY breaks; detected points only place them
    # (choose_break_times snaps the n even positions onto real cuts where it can)
    # — NOT one break per detected point.
    n_breaks = breaks_for_duration(programme.total_duration / 60, rules)
    real_points = _real_break_points(scanner, source_path)
    cut_times = choose_break_times(real_points, n_breaks, programme.total_duration, min_part_sec)
    if cut_times:
        parts = split_manifest_at_times(programme, cut_times, min_part_sec)
        if len(parts) > 1 and real_points:
            logger.info("%d break(s) for '%s', placed on real cut points where available",
                        len(parts) - 1, programme.title)
    else:
        parts = [programme]

    if len(parts) <= 1:
        return [programme]

    blackout = (ensure_blackout(cache_root, rules.get("blackout_seconds", 0.5))
               if rules.get("blackout_enabled", True) else None)
    # Same fade beat as idents/bumpers (asset_pipeline._FADE_DEFAULTS) — a
    # programme part visibly fades at an internal break the same way a
    # junction does, not a hard cut. Only the couple of seconds nearest each
    # cut are ever re-encoded (see fade_edge) — the bulk of the part stays
    # on the fast copy path.
    _EDGE_FADE_SECONDS = 0.4

    # A still from the programme for the END OF PART / PART N cards —
    # resolved once (the same Library thumbnail the promo card uses).
    from .schedule_builder import _thumbnail_for  # lazy: avoid import cycles
    thumb = _thumbnail_for(scanner, source_path) if source_path else ""

    order: List[AssetManifest] = []
    elapsed_min = now_min
    for i, part in enumerate(parts):
        piece = part
        if i > 0:  # this part resumes after a break — fade in from black
            start_edge, piece = fade_edge(piece, "start", cache_root, _EDGE_FADE_SECONDS)
            if start_edge:
                order.append(start_edge)
        if i < len(parts) - 1:  # a break follows this part — fade out to black
            end_edge, piece = fade_edge(piece, "end", cache_root, _EDGE_FADE_SECONDS)
            order.append(piece)
            if end_edge:
                order.append(end_edge)

            # Real regional junction order: part fades -> "END OF PART N"
            # card -> blackout -> bumper -> adverts -> blackout -> "PART N+1"
            # card -> part resumes. Both cards carry a still from the
            # programme itself (its Library thumbnail) when one can be
            # resolved, and play silent with their own fade in/out.
            card = _build_break_card(cache_root, f"END OF PART {i + 1}", programme.title, thumb or None,
                                     part=i + 1, parts_total=len(parts))
            if card:
                order.append(card)
            if blackout:  # the cut to black as the programme ends, before the break
                order.append(blackout)
            pieces = build_break(scanner, cache_root, rules, i + 1, day_name,
                                 elapsed_min, programme_title=programme.title)
            order.extend(pieces)
            if blackout and pieces:  # the cut to black as the adverts finish
                order.append(blackout)
            resume_card = _build_break_card(cache_root, f"PART {i + 2}", programme.title, thumb or None,
                                            part=i + 1, next_part=i + 2, parts_total=len(parts))
            if resume_card:
                order.append(resume_card)
            if elapsed_min is not None:
                elapsed_min += round(part.total_duration / 60)
        else:
            order.append(piece)
    logger.info("Programme '%s' (%.0f min) -> %d parts, %d breaks",
                programme.title, programme.total_duration / 60, len(parts), len(parts) - 1)
    return order
