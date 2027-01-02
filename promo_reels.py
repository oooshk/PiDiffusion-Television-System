"""Promo reels: "Later on this evening, at half past seven..." over real clips.

A reel is one clip of about three quarters of a minute: an announcer's line, a
few seconds of the programme, a line about it, the next programme, and a mix to
the evening's line-up. Making one takes the Pi five minutes or so (speech is
most of it), so nothing here is ever done at a junction:

1. The SCHEDULE decides. book() marks up to `promo_reels_per_evening` programmes
   with `promo_reel` = seconds; the generator pays for that time like any other
   part of the junction, and the Rundown lists it. The settings (settings(), on
   Presentation > Announcer) are the channel's own; saving them puts the days
   already built right as well (rebook()).
2. The NIGHT makes them, or the page's button, which stands aside for the
   picture whenever it needs the machine (picture_guard). start_worker() waits for the overnight voice pass to
   finish (tts_prime_queue; same window, same settings), then makes each booked
   reel for the coming day, one at a time at the lowest priority, every channel.
3. The JUNCTION plays it, if ready_for() says it is still TRUE: every programme
   it names must still be in the running order at the time it names. A reel for a
   line-up that has since changed is never aired; the junction goes on without.

What may be shown: a clip obeys the watershed for the time the REEL airs, not the
time of its programme, so a 15 at ten o'clock is listed by name at half past
seven but not seen. Clips come from the first half of a programme.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import advert_subtitles

logger = logging.getLogger(__name__)

REEL_DIR = Path("cache/promo_reels")
# Airtime the schedule keeps for one, unless the channel says otherwise. make()
# holds a reel to whatever its junction booked.
RESERVE_SECS = 50
_PROGRAMMES = ("programs", "program", "programme", "films", "film")
_MIN_MINUTES = 20            # shorter than this is filler, not worth a trail
_TEASED = 3                  # programmes seen, at most, unless the channel says otherwise
_LISTED = 5                  # programmes on the closing line-up, at most
_FULL_SECS = 5.0             # each clip at full sound, between the two lines
_MIX_SECS = 0.6
_LAST_LISTED_MIN = 24 * 60
_KEEP_DAYS = 2
_CHECK_SECS = 15 * 60


def _mins(hhmm: Any) -> int:
    try:
        h, m = str(hhmm or "").split(":")[:2]
        return int(h) * 60 + int(m)
    except ValueError:
        return -1


def rules() -> Dict[str, Any]:
    from direct_playout import _load_advert_rules
    return _load_advert_rules() or {}


_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
# What the page may ask for: key -> (rule it is stored as, least, most).
LIMITS = {"per_evening": ("promo_reels_per_evening", 1, 4), "programmes": ("promo_reels_programmes", 1, 3),
          "seconds": ("promo_reels_seconds", 25, 75)}


def settings(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """This channel's trailer settings, whatever is or is not in its rules. The
    hours fall back to the evening line-up cards' own (`evening_promo_*`)."""
    cfg = rules() if cfg is None else cfg
    out: Dict[str, Any] = {"enabled": bool(cfg.get("promo_reels_enabled", True))}
    for key, normal in (("per_evening", 2), ("programmes", _TEASED), ("seconds", RESERVE_SECS)):
        rule, least, most = LIMITS[key]
        try:
            got = int(cfg.get(rule, normal))
        except (TypeError, ValueError):
            got = normal
        if key == "per_evening" and got <= 0:           # none a night is another way to say off
            out["enabled"], got = False, normal
        out[key] = max(least, min(most, got))
    from playout.promo_looks import MIX, PLAIN, every
    looks = every()
    out["look"] = cfg.get("promo_reels_look") if cfg.get("promo_reels_look") in (*looks, MIX) else PLAIN
    kept = cfg.get("promo_reels_mix")
    out["mix"] = [k for k in looks if k in (kept if isinstance(kept, list) else [])]
    if out["look"] == MIX and not out["mix"]:
        out["look"] = PLAIN
    out["voice"] = str(cfg.get("promo_reels_voice") or "")      # none: whoever is on the rota
    for key, normal in (("start", "17:00"), ("end", "21:30")):
        got = str(cfg.get(f"promo_reels_{key}") or cfg.get(f"evening_promo_{key}") or normal)
        out[key] = got if _HHMM.fullmatch(got) else normal
    return out


def voices() -> List[Dict[str, str]]:
    """The voices this channel's announcer can speak in: [{id, label}]."""
    import voiceover_config
    return voiceover_config.list_available_voices().get(voiceover_config.load_voiceover_config().get("provider")) or []


def as_rules(asked: Dict[str, Any]) -> Dict[str, Any]:
    """What the page sent, as rules to store. ValueError, in words, if it will not do."""
    out: Dict[str, Any] = {}
    if "enabled" in asked:
        out["promo_reels_enabled"] = bool(asked["enabled"])
    for key, (rule, least, most) in LIMITS.items():
        if key in asked:
            try:
                got = int(asked[key])
            except (TypeError, ValueError):
                raise ValueError(f"{key.replace('_', ' ')} must be a number") from None
            if not least <= got <= most:
                raise ValueError(f"{key.replace('_', ' ')} must be between {least} and {most}")
            out[rule] = got
    if "look" in asked:
        from playout.promo_looks import MIX, every
        if asked["look"] not in (*every(), MIX):
            raise ValueError("there is no such look")
        out["promo_reels_look"] = asked["look"]
    if "mix" in asked:
        from playout.promo_looks import every
        looks = every()
        if not isinstance(asked["mix"], list) or any(k not in looks for k in asked["mix"]):
            raise ValueError("there is no such look")
        out["promo_reels_mix"] = [k for k in looks if k in asked["mix"]]
    if asked.get("look") == "mix" and len(out.get("promo_reels_mix") or []) < 2:
        raise ValueError("tick at least two looks to mix")
    if "voice" in asked:
        if asked["voice"] and asked["voice"] not in [v["id"] for v in voices()]:
            raise ValueError("the station does not have that voice")
        out["promo_reels_voice"] = asked["voice"] or ""
    for key in ("start", "end"):
        if key in asked:
            if not _HHMM.fullmatch(str(asked[key])):
                raise ValueError("the times must look like 17:00")
            out[f"promo_reels_{key}"] = str(asked[key])
    if "start" in asked and "end" in asked and _mins(asked["start"]) >= _mins(asked["end"]):
        raise ValueError("the first time must be before the last")
    return out


# --------------------------------------------------------------- what to trail
def _meta(path: Optional[str]) -> Dict[str, Any]:
    from playout.llm_script import sidecar
    return sidecar(path)


def later(slots: List[dict], idx: int) -> List[dict]:
    """The evening's main programmes after the one at `idx`, which the junction
    itself is about to announce. One of each show, up to midnight."""
    from title_utils import clean_title
    first = _mins(slots[idx].get("time"))
    out, seen = [], {(clean_title(slots[idx].get("title")) or "").lower()}
    for s in slots[idx + 1:]:
        at = _mins(s.get("time"))
        if at <= first or at >= _LAST_LISTED_MIN or s.get("type") == "closedown":
            break
        title = (clean_title(s.get("title")) or "").strip()
        if (s.get("type") not in _PROGRAMMES or s.get("no_breaks") or s.get("disabled")
                or not (s.get("media") or s.get("path")) or not title
                or float(s.get("duration") or 0) < _MIN_MINUTES
                or title.lower() in seen or title.lower() == "programme"):
            continue
        seen.add(title.lower())
        out.append(s)
    return out


def _may_show(s: dict, at_min: int) -> bool:
    """Whether a clip of `s` may be seen at `at_min`. On top of the watershed:
    something the schedule keeps until nine that nobody has rated is not shown
    before nine, only named."""
    from rules_engine import watershed_reason
    meta = _meta(s.get("media") or s.get("path"))
    if watershed_reason(meta, at_min) is not None:
        return False
    return bool(meta.get("rating") or at_min >= 21 * 60 or _mins(s.get("time")) < 21 * 60
                or meta.get("watershed") == "before_19")


def _spread(items: List[Any], n: int) -> List[Any]:
    """`n` of `items` in order, the last always among them: the late film is
    what a trail is for."""
    if len(items) <= n:
        return list(items)
    if n <= 1:
        return items[-1:]
    return [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)]


def book(slots: List[dict], cfg: Dict[str, Any], clears: bool = True) -> List[int]:
    """Mark the programmes whose junction carries a reel. The first is as early
    in the evening window as there is one, the rest spread over what is left."""
    if clears:
        for s in slots:
            s.pop("promo_reel", None)
    want = settings(cfg)
    if not want["enabled"]:
        return []
    n, start, end = want["per_evening"], _mins(want["start"]), _mins(want["end"])
    fit = [i for i, s in enumerate(slots)
           if start <= _mins(s.get("time")) < end and i > 0
           and s.get("type") in _PROGRAMMES and not s.get("no_breaks")
           and slots[i - 1].get("type") in _PROGRAMMES
           and len(later(slots, i)) >= 2]
    booked: List[int] = []
    for k in range(n):
        from_min = start + (end - start) * k / n
        i = next((i for i in fit if _mins(slots[i].get("time")) >= from_min
                  and (not booked or _mins(slots[i]["time"]) - _mins(slots[booked[-1]]["time"]) >= 60)), None)
        if i is not None and i not in booked:
            slots[i]["promo_reel"] = want["seconds"]
            booked.append(i)
    return booked


def rebook(slots: List[dict], cfg: Dict[str, Any], generator: Any, after: int = -1) -> Dict[str, List[str]]:
    """Put a day that is already built in line with the settings, without building
    it again. Changes `slots`; junctions at or before minute `after` have been and
    gone. Dropping or shortening a reel is always possible: playout fills the time.
    A new or longer one needs room, so it takes the junction's spare time and then
    its last adverts, never leaving less than a proper break; where that is not
    enough the junction is left alone until its day is next built."""
    plan = [dict(s) for s in slots]
    book(plan, cfg)
    out: Dict[str, List[str]] = {"added": [], "removed": [], "changed": [], "no_room": []}
    evening = True
    for i, (s, p) in enumerate(zip(slots, plan)):
        at, had, want = _mins(s.get("time")), seconds(s), seconds(p)
        evening = evening and (i == 0 or at >= _mins(slots[i - 1].get("time")))
        if want == had or (evening and at <= after):
            continue
        if want > had and not _make_room(slots, i, want - had, cfg, generator):
            out["no_room"].append(s["time"])
            continue
        if want:
            s["promo_reel"] = p["promo_reel"]
        else:
            s.pop("promo_reel", None)
        out["changed" if had and want else "added" if want else "removed"].append(s["time"])
    return out


def _make_room(slots: List[dict], i: int, need: float, cfg: Dict[str, Any], generator: Any) -> bool:
    """`need` more seconds in the junction into slots[i], or nothing touched."""
    room = generator._actual_tail_room_seconds(slots, i)
    if room is None:                    # a programme whose length nobody knows
        return False
    s = slots[i]
    runs = {k: list(s[k]) for k in ("gap_fill_adverts", "junction_adverts") if s.get(k)}
    air = generator._booked_advert_seconds
    spare = (room - generator._junction_furniture_seconds(s.get("time")) - seconds(s)
             - sum(air(r) for r in runs.values()))
    while spare < need:
        run = next((r for r in runs.values() if r), None)   # the gap's adverts go first
        if not run:
            return False
        spare += air([run.pop()])
    left = [a for r in runs.values() for a in r]
    if runs and len(left) < sum(len(s[k]) for k in runs) and not generator._proper_break(left, cfg):
        return False
    for k, r in runs.items():
        s[k] = r
    return True


def seconds(slot: Optional[dict]) -> float:
    """Airtime booked for a reel in the junction before `slot`."""
    try:
        return float((slot or {}).get("promo_reel") or 0)
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------- made and still true
def _stem(channel: int, day: str, hhmm: str) -> Path:
    return REEL_DIR / f"ch{channel}" / f"{day}_{hhmm.replace(':', '')}"


def show_name(title: Optional[str]) -> str:
    """The name of the show, for a card and for the announcer. Much of the
    library is named by whoever uploaded it: "Soap | Episode #7 | FULL EPISODE |
    S1EP7 | Classic TV Rewind" was read out in full (rehearsed 2026-12-24)."""
    from title_utils import clean_title
    from playout.continuity_script import spoken_title
    whole = (clean_title(title) or "").strip()
    name = next((p.strip() for p in re.split(r"[|\uff5c\u2022]", whole) if p.strip(" :-")), whole)
    name = re.sub(r"\b(full episodes?|directors?'?s? cut)\b", " ", name, flags=re.I)
    name = re.sub(r"\s+-\s+(channel 4|itv|bbc|tvs|thames|lwt)\b.*$", "", name, flags=re.I)
    name = re.sub(r"\bs\d{1,2}\b(?=\s*(ep\b|$))", " ", name, flags=re.I)
    name = re.sub(r"\s{2,}", " ", spoken_title(name) or "").strip(" :-,")
    return name or whole


def _entry(s: dict) -> Dict[str, Any]:
    return {"time": s.get("time"), "title": show_name(s.get("title")),
            "media": s.get("media") or s.get("path")}


def _same(items: List[dict], listed: List[dict]) -> bool:
    return [(i["time"], i["media"]) for i in items] == [(i["time"], i["media"]) for i in listed]


def look_for(channel: int, day: datetime, slots: List[dict], idx: int, want: Dict[str, Any]) -> str:
    """The look of the reel into slots[idx]. Mixed, the day's order is drawn by
    lot but always comes out the same, so a finished reel is known for the right
    one; no two of an evening are alike until every look has been used."""
    from playout.promo_looks import MIX
    if want["look"] != MIX:
        return want["look"]
    order = list(want["mix"])
    random.Random(f"{channel}|{day:%Y-%m-%d}").shuffle(order)
    nth = sum(1 for s in slots[:idx] if seconds(s))
    return order[nth % len(order)]


def _current(rec: Optional[dict], listed: List[dict], room: float, most: int, look: str,
             voice: str = "", mark: str = "") -> bool:
    """Whether a finished reel is the one this junction would get if it were made now.
    One from before the logo was noted is taken to have the right one."""
    from playout.promo_looks import PLAIN
    return bool(rec and _same(rec.get("listed") or [], listed)
                and (rec.get("room", RESERVE_SECS), rec.get("programmes", _TEASED), rec.get("look", PLAIN),
                     rec.get("voice", ""), rec.get("logo", mark)) == (room, most, look, voice, mark))


def _load(stem: Path) -> Optional[Dict[str, Any]]:
    try:
        rec = json.loads(stem.with_suffix(".json").read_text())
        return rec if stem.with_suffix(".mp4").exists() else None
    except (OSError, ValueError):
        return None


def ready_for(channel: int, slots: List[dict], idx: int,
              now: Optional[datetime] = None) -> Optional[str]:
    """The finished reel for the junction into slots[idx], or None: nothing was
    booked, it is not made, or something in it is no longer true."""
    if not (0 <= idx < len(slots)) or not seconds(slots[idx]):
        return None
    import channels
    with channels.scoped(channel):
        if not settings()["enabled"]:
            return None
    now = now or datetime.now()
    stem = _stem(channel, now.strftime("%Y-%m-%d"), str(slots[idx].get("time")))
    rec = _load(stem)
    if rec is None:
        logger.info("Promo reel for %s is not made; leaving it out", slots[idx].get("time"))
        return None
    if float(rec.get("seconds") or 0) > seconds(slots[idx]) + 2:
        logger.info("Promo reel for %s runs %.0fs and only %.0fs is booked; leaving it out",
                    slots[idx].get("time"), rec["seconds"], seconds(slots[idx]))
        return None
    here = {(s.get("time"), s.get("media") or s.get("path")) for s in slots[idx + 1:]
            if not s.get("disabled")}
    wrong = [i for i in rec.get("listed") or [] if (i.get("time"), i.get("media")) not in here]
    if wrong or not rec.get("listed"):
        logger.info("Promo reel for %s names '%s' at %s, which has changed; leaving it out",
                    slots[idx].get("time"), (wrong or [{}])[0].get("title"), (wrong or [{}])[0].get("time"))
        return None
    if _mins(rec["listed"][0]["time"]) <= now.hour * 60 + now.minute:
        return None
    return str(stem.with_suffix(".mp4").resolve())


# --------------------------------------------------------------------- the words
def _good_line(line: Optional[str], title: str) -> bool:
    """A written line is used only if it names the programme and is short."""
    if not line or len(line.split()) > 24:
        return False
    # The whole name: half of it let "French Fields" be sold as "Fresh Fields".
    def plain(t: str) -> str:
        return " ".join(re.findall(r"[a-z0-9]+", t.lower().replace("'", "").replace("\u2019", "")))
    return bool(plain(title)) and f" {plain(title)} " in f" {plain(line)} "


def _written(s: dict, name: str) -> Optional[str]:
    """The model's line about a programme, given three goes at naming it."""
    from playout import llm_script
    if not llm_script.programme_context(s["media"]):
        return None
    for _ in range(3):
        line = llm_script.generate_line("promo_reel_tease", {"title": s["title"], "path": s["media"]})
        if line is None:
            return None             # the endpoint, not the wording
        if _good_line(line, name):
            return line
    return None


def script(teased: List[dict], listed: List[dict], most: int = _TEASED) -> Tuple[List[str], str]:
    """([when, what, when, what...], closing line). The times are ours; only
    the line about the programme is written by the model, from its description.
    Programmes listed but not seen are named over the line-up, up to `most` in all."""
    from playout.continuity_script import brand_line, natural_time_phrase, spoken_title
    import station_identity
    out: List[str] = []
    for i, s in enumerate(teased):
        when = natural_time_phrase(s["time"])
        out.append(f"Later on this evening, at {when}." if i == 0 else
                   f"And at {when}." if i == len(teased) - 1 else f"Then, at {when}.")
        name = spoken_title(s["title"])
        line = _written(s, name)
        out.append(brand_line(line) if line else f"{name}.")
    close = f"that's all still to come, here on {station_identity.name()} this evening."
    unseen = _spread([i for i in listed if i not in teased], max(0, most - len(teased)))
    if not unseen:
        return out, f"And {close}"
    named = ", and ".join(f"at {natural_time_phrase(i['time'])}, {spoken_title(i['title'])}" for i in unseen)
    return out, f"Also this evening, {named}. {close[0].upper()}{close[1:]}"


def _presenter(cfg: Dict[str, Any], when: datetime, voice: str = "") -> Tuple[Optional[str], Optional[float]]:
    """(voice, speaking rate): the trailers' own voice, at the pace the rota gives
    it if it is on there; with none chosen, or one the station no longer has,
    whoever is on shift at `when`."""
    import voiceover_config
    if voice and voice in [v["id"] for v in voices()]:
        own = next((s for s in cfg.get("vo_shifts") or [] if s.get("voice") == voice and s.get("speaking_rate")), {})
        return voice, float(own.get("speaking_rate") or cfg.get("speaking_rate") or 1.0)
    if voice:
        logger.warning("Promo trailers: no voice '%s' here; using the rota", voice)
    return voiceover_config.active_voice(cfg, when), voiceover_config.active_speaking_rate(cfg, when)


def _speak(text: str, when: datetime, voice: str = "") -> Optional[Path]:
    """The line in the trailers' voice, else that of whoever is on shift when the
    reel AIRS, at background priority (see tts_prime_queue._synthesise, whose
    rules these are)."""
    import voiceover_config
    from continuity_tts import ContinuityTTS, PRIORITY_BACKGROUND, synthesis_priority, voice_slot
    cfg = voiceover_config.load_voiceover_config()
    who, rate = _presenter(cfg, when, voice)
    tts = ContinuityTTS(tts_provider=cfg.get("provider", "kokoro"), voice=who, speaking_rate=rate,
                        style=voiceover_config.style_of(cfg, who))
    with synthesis_priority(PRIORITY_BACKGROUND), voice_slot("promo_reel"):
        got = tts.generate_from_text(text)
    return Path(got) if got else None


# ------------------------------------------------------------------ the pictures
def _run(cmd: List[str], timeout: float = 90) -> subprocess.CompletedProcess:
    import picture_guard
    return picture_guard.run(picture_guard.pinned(["nice", "-n", "19"] + cmd, 2), timeout, what="the promo trailer", on_hold=_note_hold)


def _length(path: Any) -> float:
    r = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def _loudness(path: Any, start: Optional[float] = None, secs: Optional[float] = None) -> float:
    r = _run(["ffmpeg", "-hide_banner", "-nostdin"] + (["-ss", f"{start:.2f}"] if start is not None else [])
             + (["-t", f"{secs:.2f}"] if secs else [])
             + ["-i", str(path), "-vn", "-af", "volumedetect", "-f", "null", "-"])
    m = re.search(r"mean_volume: (-?[\d.]+)", r.stderr)
    return float(m.group(1)) if m else -91.0


def _unclean(path: Any, start: float, secs: float) -> bool:
    """A fade to black or a still caption within 15 s: the end of a part, titles."""
    r = _run(["ffmpeg", "-hide_banner", "-nostdin", "-ss", f"{max(0.0, start - 15):.2f}", "-t", f"{secs + 30:.2f}",
              "-i", str(path), "-an", "-vf",
              "fps=5,scale=160:-2,blackdetect=d=0.2:pix_th=0.12,freezedetect=n=-45dB:d=1.6", "-f", "null", "-"])
    return r.returncode != 0 or "black_start" in r.stderr or "freeze_start" in r.stderr


def pick_clip(slot: dict, secs: float) -> Optional[Tuple[float, float]]:
    """(start in the file, its loudness) of a clean, lively stretch in the first
    half of the programme, or None."""
    import inserted_breaks
    path = slot.get("media") or slot.get("path")
    total = _length(path)
    lo = float(slot.get("media_start") or 0.0)
    hi = float(slot.get("media_end") or total)
    if hi - lo < 8 * 60:
        return None
    foreign = inserted_breaks.accepted_spans(path)
    found = []
    for part in (0.18, 0.24, 0.30, 0.36, 0.42, 0.48):
        at = lo + (hi - lo) * part
        if any(a - 15 < at + secs and at < b + 15 for a, b in foreign):
            continue
        found.append((_loudness(path, at, secs), at))
    for loud, at in sorted(found, reverse=True):
        if loud > -50 and not _unclean(path, at, secs):
            return at, loud
    return None


_FONT = "fonts/clearfacegothic-bold.ttf"


def _text(text: str, x: float, y: float, w: float, h: float, size: int, color: str = "#f5f0e1",
          align: str = "left") -> dict:
    return {"type": "text", "text": text, "x_frac": x, "y_frac": y, "w_frac": w, "h_frac": h,
            "font_file": _FONT, "font_size": size, "color": color, "align": align, "valign": "middle"}


def _box(x: float, y: float, w: float, h: float, color: str, opacity: float = 1.0) -> dict:
    return {"type": "rect", "x_frac": x, "y_frac": y, "w_frac": w, "h_frac": h,
            "fill_color": color, "opacity": opacity}


def designs(style: str = "blue", logo: str = "") -> Dict[str, dict]:
    """The two house designs, as Producer templates: the strap that names each
    programme over its clip, and the line-up. A channel with designs of these
    kinds in its Producer uses those; these are what one without gets."""
    bars = style == "bars"
    blocks = ("#ffd100", "#1ea2df", "#e2001a", "#2ea336", "#c08bbf")
    time_col = "#ffd100"
    mark = {"type": "logo", "fit": "contain", "image_path": logo}
    if bars:
        strap = [_box(0, 0.80, 1, 0.13, "#0b0f16", 0.86)]
        strap += [_box(0.2 * i, 0.795, 0.2, 0.008, c) for i, c in enumerate(blocks)]
        ground = {"type": "color", "color1": "#0b0f16", "color2": "#1d2633", "direction": "diagonal", "frame": False}
        lineup = [{**_box(0.07, 0.30 + 0.115 * i, 0.012, 0.075, c), "only_with": f"promo{i + 1}_title"}
                  for i, c in enumerate(blocks)]
        lineup += [{**mark, "x_frac": 0.82, "y_frac": 0.06, "w_frac": 0.12, "h_frac": 0.20}]
        head = _text("{when} on {station_name}", 0.07, 0.09, 0.7, 0.13, 58)
    else:
        strap = [_box(0, 0.80, 1, 0.13, "#071a4d", 0.84), _box(0, 0.795, 1, 0.006, "#6fb4ff")]
        ground = {"type": "color", "color1": "#0b2f86", "color2": "#2379e1", "direction": "diagonal", "frame": False}
        lineup = [_box(0.07, 0.245, 0.86, 0.005, "#6fb4ff"),
                  {**mark, "x_frac": 0.80, "y_frac": 0.06, "w_frac": 0.14, "h_frac": 0.15}]
        head = _text("{when} on {station_name}", 0.07, 0.09, 0.7, 0.13, 58)
    strap += [_text("{title}", 0.07, 0.80, 0.60, 0.13, 40),
              _text("{time_12h}", 0.66, 0.80, 0.16, 0.13, 40, time_col, "right"),
              {**mark, "x_frac": 0.85, "y_frac": 0.815, "w_frac": 0.09, "h_frac": 0.10}]
    # The still behind the names, faded in from the right as on the break card.
    lineup.insert(0, {"type": "image", "source": "poster", "image_path": "", "fit": "cover", "x_frac": 0.42,
                      "y_frac": 0.0, "w_frac": 0.58, "h_frac": 1.0, "fade_edge": "left", "fade_amount": 0.7})
    lineup.insert(1, _box(0.0, 0.0, 1.0, 1.0, "#0b0f16" if bars else "#071a4d", 0.45))
    lineup.append(head)
    for i in range(1, _LISTED + 1):
        y = 0.30 + 0.115 * (i - 1)
        lineup += [_text(f"{{promo{i}_time}}", 0.10, y, 0.13, 0.075, 42, time_col),
                   _text(f"{{promo{i}_title}}", 0.24, y, 0.68, 0.075, 42)]
    return {"promo_strap": {"background": {"type": "transparent"}, "elements": strap},
            "promo_lineup": {"background": ground, "elements": lineup}}


def _short(title: str, limit: int = 42) -> str:
    """Whole words, so that a long name stays on its own line."""
    if len(title) <= limit:
        return title
    return title[:limit].rsplit(" ", 1)[0].rstrip(" ,:;-&") + "..."


def house_style() -> str:
    """Which house design goes with the look of this channel's trailers."""
    from playout.promo_looks import MIX, about
    now = settings()
    look = now["look"] if now["look"] != MIX else (now["mix"] or [""])[0]
    return about(look).get("house", "blue")


def card(kind: str, context: Dict[str, Any], out: Path) -> Path:
    import producer
    return producer.render_still(kind, context, designs(house_style())[kind], out)


def strap_card(item: dict, out: Path) -> Path:
    import listing_times
    return card("promo_strap", {"title": _short(item["title"], 38),
                                "time": listing_times.round_for_air(item["time"])}, out)


def lineup_card(items: List[dict], still: Optional[Path], at: str, out: Path) -> Path:
    import listing_times
    ctx: Dict[str, Any] = {"time": at, "daypart": "this evening", "when": "This evening",
                           "image_path": str(still) if still and still.exists() else ""}
    for i in range(_LISTED):
        it = items[i] if i < len(items) else None
        ctx[f"promo{i + 1}_time"] = listing_times.round_for_air(it["time"]) if it else ""
        ctx[f"promo{i + 1}_title"] = _short(it["title"]) if it else ""
    return card("promo_lineup", ctx, out)


_VIDEO = ("scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,"
          "setsar=1,fps=25,format=yuv420p,settb=AVTB")
_AUDIO = "aresample=48000,aformat=channel_layouts=stereo"


_WHEN_AT, _CLOSE_AT = 0.5, 0.8     # seconds into a clip, and into the line-up, that its line starts
_CAPTION_SECS = 5.5                # how long a period look's caption stays up


def _timing(whens: List[float], whats: List[float], close: float, full: float,
            moves: Optional[Dict[str, dict]] = None) -> Tuple[List[Dict[str, float]], float]:
    """Where everything falls: for each clip, then the line-up, `at` (its start
    in the reel) and `secs`; for a clip also, from its own start, `when` and
    `what` (its two lines), `up` (its sound comes up) and `strap` (its caption).
    And the length of the reel. A look's opening is over the start of the first
    clip, so it costs only what its line does not already fill."""
    opening, wipe = (moves or {}).get("open"), (moves or {}).get("wipe")
    out, at = [], 0.0
    for i, (when, what) in enumerate(zip(whens, whats)):
        first = i == 0 and opening is not None
        said = 1.0 if first else _WHEN_AT
        up = said + when + 0.1
        strap = 0.8
        if first:
            up, strap = max(up, opening["clear"]), opening["clear"]
        elif wipe and i:
            strap = wipe["clear"] - wipe["shut"]
        n = up + full + 0.3 + what + 0.7
        out.append({"at": at, "secs": n, "when": said, "up": up, "what": up + full + 0.3, "strap": strap})
        at += n - _MIX_SECS
    out.append({"at": at, "secs": close + 2.6})
    return out, at + close + 2.6


def _times(clips: List[dict], close: dict, full: float, moves: Optional[Dict[str, dict]]):
    return _timing([c["when"]["secs"] for c in clips], [c["what"]["secs"] for c in clips], close["secs"], full, moves)


def captions(clips: List[dict], close: dict, full: float,
             moves: Optional[Dict[str, dict]] = None) -> List[Tuple[float, float, str]]:
    """The announcer's lines and when each is heard, by the same sums as
    command(): what a viewer with subtitles on reads. Nothing is listened to."""
    times, _total = _times(clips, close, full, moves)
    heard = [(t["at"] + t[k], c[k]) for c, t in zip(clips, times) for k in ("when", "what")]
    heard.append((times[-1]["at"] + _CLOSE_AT, close))
    return [part for start, v in heard for part in advert_subtitles.split(start, start + v["secs"], v["text"])]


def command(clips: List[dict], card: Path, close: dict, out: Path, full: float,
            moves: Optional[Dict[str, dict]] = None, words: Optional[Path] = None) -> Tuple[List[str], float]:
    """The one ffmpeg run that makes the reel, and its length. Each clip:
    {path, start, gain, strap, when:{path,secs,gain}, what:{path,secs,gain}}.
    `moves` are a period look's moving parts (playout/promo_looks.py), `words`
    its line-up's names, which come up on the card."""
    from playout import promo_looks
    moves = moves or {}
    times, total = _times(clips, close, full, moves)
    k = len(clips)
    inputs: List[str] = []
    graph: List[str] = []
    lengths = [t["secs"] for t in times]
    for c, n in zip(clips, lengths):
        inputs += ["-ss", f"{c['start']:.2f}", "-t", f"{n:.2f}", "-i", str(c["path"])]
    last = lengths[-1]
    inputs += ["-loop", "1", "-framerate", "25", "-t", f"{last:.2f}", "-i", str(card)]
    for c in clips:
        inputs += ["-i", str(c["when"]["path"]), "-i", str(c["what"]["path"])]
    inputs += ["-i", str(close["path"])]
    for c, n in zip(clips, lengths):
        inputs += ["-loop", "1", "-framerate", "25", "-t", f"{n:.2f}", "-i", str(c["strap"])]
    for i, c in enumerate(clips):
        up, strap = times[i]["up"], times[i]["strap"]
        down = up + full
        # A period caption comes and goes; the plain strap stays for the clip.
        off = f",fade=t=out:st={strap + _CAPTION_SECS:.2f}:d=0.4:alpha=1" if words else ""
        graph += [
            f"[{i}:v:0]{_VIDEO}[b{i}]",
            f"[{3 * k + 2 + i}:v]format=rgba,fade=t=in:st={strap:.2f}:d=0.4:alpha=1{off}[s{i}]",
            f"[b{i}][s{i}]overlay=0:0:eof_action=pass,format=yuv420p,settb=AVTB[v{i}]",
            # The programme's sound sits under each line and comes up between them.
            f"[{i}:a:0]{_AUDIO},volume={c['gain']:.1f}dB,volume='0.16+0.84*clip(min((t-{up:.2f})/0.6\\,"
            f"({down + 0.3:.2f}-t)/0.6)\\,0\\,1)':eval=frame,apad,atrim=0:{lengths[i]:.2f}[c{i}]",
            f"[{k + 1 + 2 * i}:a]{_AUDIO},volume={c['when']['gain']:.1f}dB,adelay={int(times[i]['when'] * 1000)}:all=1[p{i}]",
            f"[{k + 2 + 2 * i}:a]{_AUDIO},volume={c['what']['gain']:.1f}dB,adelay={int(times[i]['what'] * 1000)}:all=1[q{i}]",
            f"[c{i}][p{i}][q{i}]amix=inputs=3:duration=first:normalize=0,alimiter=limit=0.9[a{i}]"]
    n_in = 4 * k + 2
    if words:
        names = moves.get("end", {}).get("words", 0.5)      # once nothing crosses them
        inputs += ["-loop", "1", "-framerate", "25", "-t", f"{last:.2f}", "-i", str(words)]
        graph += [f"[{n_in}:v]format=rgba,fade=t=in:st={names:.2f}:d=0.5:alpha=1[words]",
                  f"[{k}:v]{_VIDEO}[ground]", f"[ground][words]overlay=0:0:eof_action=pass,format=yuv420p,settb=AVTB[v{k}]"]
        n_in += 1
    else:
        graph.append(f"[{k}:v]{_VIDEO}[v{k}]")
    graph += [
              f"[{3 * k + 1}:a]{_AUDIO},volume={close['gain']:.1f}dB,adelay={int(_CLOSE_AT * 1000)}:all=1,apad,atrim=0:{last:.2f}[a{k}]"]
    v, a = "v0", "a0"
    for i in range(1, k + 1):
        at = times[i]["at"]
        graph += [f"[{v}][v{i}]xfade=transition=fade:duration={_MIX_SECS}:offset={at:.2f}[x{i}]",
                  f"[{a}][a{i}]acrossfade=d={_MIX_SECS}[y{i}]"]
        v, a = f"x{i}", f"y{i}"
    over = [("open", 0.0)] if "open" in moves else []
    over += [("wipe", t["at"] - moves["wipe"]["shut"]) for t in times[1:-1] if "wipe" in moves]
    over += [("end", times[-1]["at"] + _MIX_SECS / 2)] if "end" in moves else []
    for j, (part, at) in enumerate(over):
        inputs += ["-i", str(moves[part]["path"])]
        graph += [promo_looks.merge(f"{n_in + j}:v", f"m{j}", at),
                  # What the line-up ends up with stays; the rest have left the screen.
                  f"[{v}][m{j}]overlay=0:0:eof_action={'repeat' if part == 'end' else 'pass'},format=yuv420p,settb=AVTB[o{j}]"]
        v = f"o{j}"
    graph += [f"[{v}]fade=t=in:d=0.4,fade=t=out:st={total - 0.5:.2f}:d=0.5[v]",
              f"[{a}]afade=t=out:st={total - 0.5:.2f}:d=0.5[a]"]
    return (["ionice", "-c3", "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-threads", "2"] + inputs
            + ["-filter_complex_threads", "2", "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]",
               # Said outright: left to itself the encoder took 4:4:4 from the mixes, which
               # VLC plays and no web browser does.
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "21", "-threads", "2", "-c:a", "aac",
               "-ar", "48000", "-b:a", "160k", "-movflags", "+faststart", str(out)], total)


def fit(whens: List[float], whats: List[float], close: float, room: float = RESERVE_SECS,
        moves: Optional[Dict[str, dict]] = None) -> Optional[float]:
    """Seconds each clip runs at full sound so the reel fits its booking, or
    None when even three seconds each is too long (one programme fewer, then)."""
    _t, fixed = _timing(whens, whats, close, 0.0, moves)
    full = min(_FULL_SECS, (room - 1.5 - fixed) / len(whens))
    return full if full >= 3.0 else None


def _dotted(hhmm: str) -> str:
    """7.30, as trails wrote it."""
    import listing_times
    h, m = str(listing_times.round_for_air(hhmm)).split(":")[:2]
    return f"{(int(h) - 1) % 12 + 1}.{m}"


def _logo() -> str:
    """This channel's logo: the one on most of the cards it USES. A channel given
    another ready-made look keeps the old one's cards, put by with no use, and they
    count for nothing: Coast's wave drew level with Limelight's bow tie ten all, and
    went out on its trailers (2026-12-31)."""
    import producer
    cards = producer._load_registry()
    named = [str(e["image_path"]) for t in [t for t in cards if t.get("kinds")] or cards for e in t.get("elements") or []
             if e.get("type") == "logo" and e.get("image_path")]
    return next((p for p in (max(dict.fromkeys(named), key=named.count, default=""), producer._default_logo_path())
                 if p and Path(p).exists()), "")


def _logo_now(look: str) -> str:
    """The logo a trailer in this look would have, and when it was drawn; "" if none
    shows. For one of the channel's own designs, what that is at present as well."""
    import trailer_looks
    from playout import promo_looks
    mark, mine = "" if look == promo_looks.PLAIN else _logo(), trailer_looks.get(look)
    return (f"{mark}@{Path(mark).stat().st_mtime:.0f}" if mark else "") + (f"#{trailer_looks.mark(mine)}" if mine else "")


def _dressing(look: str) -> Tuple[str, str, Dict[str, dict]]:
    """(the look to draw, this channel's logo, its moving parts, made if need
    be). Without the parts the trailer is made in the plain look."""
    import producer
    from playout import promo_looks
    if look == promo_looks.PLAIN:
        return look, "", {}
    import trailer_looks
    mark = (trailer_looks.get(look) or {}).get("logo") or _logo()
    try:
        if not mark:
            raise RuntimeError("the channel has no logo")
        return look, mark, promo_looks.moves(look, mark, _run)
    except Exception as e:  # noqa: BLE001 - a plain trailer rather than none
        logger.warning("Promo trailers: %s; using the plain look", e)
        return promo_looks.PLAIN, "", {}


def make(channel: int, day: datetime, slots: List[dict], idx: int,
         hold: Optional[Callable[[], None]] = None) -> Optional[str]:
    """Make the reel for the junction into slots[idx] on `day`. SLOW: minutes.
    Call inside channels.scoped(channel)."""
    from playout import promo_looks
    hold = hold or (lambda: None)
    hhmm = str(slots[idx].get("time"))
    at_min = _mins(hhmm)
    airs = day.replace(hour=at_min // 60, minute=at_min % 60, second=0, microsecond=0)
    options = later(slots, idx)
    listed = [_entry(s) for s in _spread(options, _LISTED)]
    stem = _stem(channel, day.strftime("%Y-%m-%d"), hhmm)
    want = settings()
    room, most, look = seconds(slots[idx]) or RESERVE_SECS, want["programmes"], look_for(channel, day, slots, idx, want)
    logo = _logo_now(look)
    if _current(_load(stem), listed, room, most, look, want["voice"], logo):
        return str(stem.with_suffix(".mp4"))
    keys = {(i["time"], i["media"]) for i in listed}
    show = [s for s in options if (s.get("time"), s.get("media") or s.get("path")) in keys
            and _may_show(s, at_min)]
    show = _spread(show, most)
    started = time.monotonic()
    chosen: List[Tuple[dict, dict, float, float]] = []
    for s in show:
        hold()
        clip = pick_clip(s, 14.0)
        if clip:
            chosen.append((s, _entry(s), clip[0], clip[1]))
        else:
            logger.info("Promo reel %s: no clean clip in '%s'", hhmm, s.get("title"))
    if not chosen or len(listed) < 2:
        logger.info("Promo reel for channel %s at %s: nothing suitable to show", channel, hhmm)
        return None
    hold()
    drawn, mark, moves = _dressing(look)
    voices: Dict[str, dict] = {}

    def voice(text: str) -> dict:
        if text not in voices:
            hold()
            p = _speak(text, airs, want["voice"])
            if p is None:
                raise RuntimeError(f"no voice for {text!r}")
            voices[text] = {"path": p, "secs": _length(p), "gain": -18.0 - _loudness(p), "text": text}
        return voices[text]

    while True:
        lines, closing = script([e for _s, e, _a, _l in chosen], listed, most)
        said = [voice(t) for t in lines]
        close = voice(closing)
        full = fit([v["secs"] for v in said[::2]], [v["secs"] for v in said[1::2]], close["secs"], room, moves)
        if full is not None:
            break
        if len(chosen) == 1:
            logger.info("Promo reel for %s will not fit %ds", hhmm, room)
            return None
        chosen.pop(-2 if len(chosen) > 2 else 0)      # keep the late one
    stem.parent.mkdir(parents=True, exist_ok=True)
    straps = [stem.with_suffix(f".strap{i}.png") for i in range(len(chosen))]
    clips = [{"path": e["media"], "start": at, "strap": straps[i], "gain": max(-20.0, min(20.0, -22.0 - loud)),
              "when": said[2 * i], "what": said[2 * i + 1]}
             for i, (_s, e, at, loud) in enumerate(chosen)]
    still, listing, part = stem.with_suffix(".still.jpg"), stem.with_suffix(".lineup.png"), stem.with_suffix(".part.mp4")
    words = stem.with_suffix(".words.png")
    try:
        _run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-ss", f"{clips[-1]['start'] + 6:.2f}", "-i",
              str(clips[-1]["path"]), "-frames:v", "1", "-vf", "scale=640:-2", str(still)])
        if moves:
            for (_s, e, _a, _l), f in zip(chosen, straps):
                promo_looks.caption(drawn, _short(e["title"], 38), _dotted(e["time"]), f)
            promo_looks.lineup(drawn, [(_dotted(e["time"]), _short(e["title"])) for e in listed], mark, listing, words)
        else:
            for (_s, e, _a, _l), f in zip(chosen, straps):
                strap_card(e, f)
            lineup_card(listed, still, hhmm, listing)
        cmd, total = command(clips, listing, close, part, full, moves, words if moves else None)
        hold()
        r = _run(cmd, 600)
        if r.returncode != 0 or abs(_length(part) - total) > 1.5:
            logger.warning("Promo reel for %s failed: %s", hhmm, (r.stderr or "wrong length")[-400:])
            return None
        rec = {"channel": channel, "day": day.strftime("%Y-%m-%d"), "slot": hhmm, "listed": listed,
               "teased": [e for _s, e, _a, _l in chosen], "lines": [v["text"] for v in said] + [closing],
               "seconds": round(total, 1), "room": room, "programmes": most, "look": look, "voice": want["voice"], "logo": logo,
               "made_at": datetime.now().isoformat(timespec="seconds"),
               "took": round(time.monotonic() - started)}
        # The picture first: a record without its file reads as "not made".
        stem.with_suffix(".json").unlink(missing_ok=True)
        stem.with_suffix(".srt").unlink(missing_ok=True)
        os.replace(part, stem.with_suffix(".mp4"))
        advert_subtitles.put(advert_subtitles.srt(captions(clips, close, full, moves)), stem.with_suffix(".srt"))
        stem.with_suffix(".json").write_text(json.dumps(rec, indent=2, ensure_ascii=False))
    finally:
        for f in (still, listing, words, part, *straps):
            f.unlink(missing_ok=True)
    logger.info("Promo reel for channel %s at %s: %.0fs, %s, made in %ds", channel, hhmm, total,
                " / ".join(e["title"] for _s, e, _a, _l in chosen), rec["took"])
    return str(stem.with_suffix(".mp4"))


# --------------------------------------------------------------------- overnight
def _tidy(now: datetime) -> None:
    """Drop reels for days gone by. Only names this module writes."""
    oldest = (now - timedelta(days=_KEEP_DAYS)).strftime("%Y-%m-%d")
    for f in REEL_DIR.glob("ch*/*"):
        if re.match(r"\d{4}-\d\d-\d\d_\d{4}\.", f.name) and f.name[:10] < oldest:
            f.unlink(missing_ok=True)


def booked(player: Any, channel: int, day: datetime) -> Tuple[List[dict], List[int]]:
    """A channel's slots on `day` (today .. today+6) and which carry a reel. Call
    inside channels.scoped(channel)."""
    import tts_prime_queue as prime
    slots = prime._player_for(player, channel)._live_day_slots(day.strftime("%A").lower())
    return slots, [i for i, s in enumerate(slots) if seconds(s)]


def overview(player: Any, channel: int, now: Optional[datetime] = None, days: int = 2) -> List[Dict[str, Any]]:
    """The trailers booked from today on, for the page: when, before what, what is
    in them and how far each has got ("made", "aired", "missed", "waiting", or
    "older": made before the settings changed, and shown as it is unless it is
    made again first)."""
    import channels
    now = now or datetime.now()
    out = []
    with channels.scoped(channel):
        cfg = settings()
        for n in range(days):
            day = now + timedelta(days=n)
            slots, marked = booked(player, channel, day)
            for i in marked if cfg["enabled"] else []:
                hhmm, stem = str(slots[i]["time"]), _stem(channel, day.strftime("%Y-%m-%d"), str(slots[i]["time"]))
                rec = _load(stem)
                listed = [_entry(s) for s in _spread(later(slots, i), _LISTED)]
                past = n == 0 and _mins(hhmm) <= now.hour * 60 + now.minute
                look = look_for(channel, day, slots, i, cfg)
                state = "made" if _current(rec, listed, seconds(slots[i]), cfg["programmes"], look, cfg["voice"], _logo_now(look)) else "waiting"
                if state == "waiting" and rec and ready_for(channel, slots, i, day if n == 0 else day.replace(hour=0, minute=0)):
                    state = "older"
                if past:
                    state = "aired" if _aired(channel, day, _mins(hhmm)) else "missed"
                out.append({"date": day.strftime("%Y-%m-%d"), "day": day.strftime("%A"), "time": hhmm,
                            "before": show_name(slots[i].get("title")), "state": state,
                            "titles": [e["title"] for e in (rec or {}).get("teased") or []],
                            "look": (rec or {}).get("look"),
                            "seconds": (rec or {}).get("seconds"), "booked": seconds(slots[i]),
                            "clip": stem.with_suffix(".mp4").name if rec else None})
    return out


def _aired(channel: int, day: datetime, at_min: int) -> bool:
    """Whether the as-run log has a reel in the junction that ended at `at_min`."""
    import playout_log
    at = day.replace(hour=at_min // 60, minute=at_min % 60, second=0, microsecond=0).timestamp()
    return any(e.get("title") == "Later this evening" and e.get("channel") == channel
               for e in playout_log.events_between(at - 1200, at + 300))


def clip_file(channel: int, name: str) -> Optional[Path]:
    """A finished reel by the name overview() gave, and nothing else."""
    if not re.fullmatch(r"\d{4}-\d\d-\d\d_\d{4}\.mp4", name or ""):
        return None
    p = REEL_DIR / f"ch{int(channel)}" / name
    return p.resolve() if p.is_file() else None


# One maker at a time: the overnight one, or the page's button.
_making = threading.Lock()


# Whether the one being made is standing aside for the picture (picture_guard).
_held = False


def _note_hold(held: bool) -> None:
    global _held
    _held = held


def making() -> bool:
    return _making.locked()


# Whose are being made: one maker serves every channel, and one channel's page said
# "Being made" of its own while another's were (29 December 2026).
_making_for: Optional[int] = None


def making_for() -> Optional[int]:
    """The channel whose reels are being made now, if any are."""
    return _making_for if _making.locked() else None


def held() -> bool:
    return _held and _making.locked()


def _hold_for(busy_when: Optional[Callable[[], bool]], stop: Optional[Callable[[], bool]] = None) -> Callable[[], None]:
    """What make() calls before each piece of work: not while a junction is being
    built, the picture is losing frames, or a big film is on."""
    import picture_guard
    import tts_prime_queue as prime

    def hold() -> None:
        picture_guard.wait("the promo trailer", light_only=True, stop=stop, on_hold=_note_hold)
        prime._wait_while_busy(busy_when)
    return hold


def make_now(player: Any, channel: int, busy_when: Optional[Callable[[], bool]] = None) -> bool:
    """The button: this channel's reels for the rest of today and for tomorrow, in
    the background. False when some are being made already."""
    if not _making.acquire(blocking=False):
        return False

    def go() -> None:
        try:
            for _ in range(_SETTINGS_TRIES):
                asked = _settings_of(channel)
                now = datetime.now()
                try:
                    for day in (now, now + timedelta(days=1)):
                        _make_channel(player, channel, day, busy_when, again=False)
                except _SettingsChanged:
                    continue            # from today's: they are wanted first
                if _settings_of(channel) == asked:
                    break       # else today's were made before the change
        except Exception:  # noqa: BLE001
            logger.exception("Promo reels: could not make channel %s's", channel)
        finally:
            _making.release()

    threading.Thread(target=go, daemon=True, name="promo-reels-now").start()
    return True


class _SettingsChanged(Exception):
    """The look or the like was changed on the page while a reel was being made."""


_SETTINGS_TRIES = 6


def _settings_of(channel: int) -> Dict[str, Any]:
    import channels
    with channels.scoped(channel):
        return settings()


def _make_channel(player: Any, channel: int, day: datetime, busy_when: Optional[Callable[[], bool]] = None,
                  stop: Optional[Callable[[], bool]] = None, again: bool = True) -> int:
    """This channel's booked reels for `day`; how many are ready. A change of
    settings part-way starts them again: a new look saved 40 seconds into a run
    was not used for any of them (29 December 2026). `again` False leaves that to
    the caller, by _SettingsChanged."""
    import channels
    global _making_for
    done, _making_for = 0, channel
    with channels.scoped(channel):
        for _ in range(_SETTINGS_TRIES):
            asked, done = settings(), 0
            if not asked["enabled"]:
                return 0
            wait = _hold_for(busy_when, stop)

            def hold() -> None:
                wait()
                if settings() != asked:
                    raise _SettingsChanged()

            slots, marked = booked(player, channel, day)
            try:
                for i in marked:
                    now = datetime.now()
                    if stop and stop():
                        return done
                    # Not one whose moment has passed, or will have before it is ready.
                    if day.date() == now.date() and _mins(slots[i].get("time")) <= now.hour * 60 + now.minute + 5:
                        continue
                    done += bool(make(channel, day, slots, i, hold=hold))
            except _SettingsChanged:
                if not again:
                    logger.info("Promo reels for channel %s: the settings were changed, starting again", channel)
                    raise
            if settings() == asked:
                break
            logger.info("Promo reels for channel %s: the settings were changed, starting again", channel)
    return done


def make_day(player: Any, day: datetime, busy_when: Optional[Callable[[], bool]] = None,
             stop: Optional[Callable[[], bool]] = None) -> int:
    """Every channel's booked reels for `day`; how many are ready."""
    import channels
    done = 0
    import internet_tv
    for c in channels.load()["channels"]:
        if internet_tv.on(c["number"]):
            continue
        try:
            done += _make_channel(player, c["number"], day, busy_when, stop)
        except Exception:  # noqa: BLE001 - one channel's trouble is not the other's
            logger.exception("Promo reels: channel %s failed", c.get("number"))
    return done


def _may_run(now: Optional[datetime] = None) -> bool:
    """The overnight voice window, once its own work is done."""
    import tts_prime_queue as prime
    now = now or datetime.now()
    cfg = prime.load_config()
    return (bool(cfg.get("enabled")) and now.hour < 12 and prime._in_night_window(cfg, now)
            and not prime._worker_lock.locked())


def start_worker(player: Callable[[], Any], busy_when: Optional[Callable[[], bool]] = None) -> threading.Thread:
    def loop() -> None:
        while True:
            time.sleep(_CHECK_SECS)
            try:
                if _may_run() and player() is not None:
                    now = datetime.now()
                    _tidy(now)
                    with _making:
                        make_day(player(), now, busy_when, stop=lambda: not _may_run())
            except Exception:  # noqa: BLE001
                logger.exception("Promo reel worker error")

    t = threading.Thread(target=loop, daemon=True, name="promo-reels")
    t.start()
    return t
