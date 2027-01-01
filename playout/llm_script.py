"""Optional LLM-written continuity lines.

An alternative source of text for the handful of continuity slots that are
already generated ahead-of-time on a background thread (see direct_playout.py's
_prime_vo_async / _prime_evening_promo_async) — instead of picking a sentence
from continuity_script.py's fixed phrase pools, ask a local LLM (Ollama or
anything speaking the same /api/generate shape) to write a fresh one.

Deliberately conservative: disabled by default, config-driven endpoint (never
hardcoded to one machine), a hard request timeout, and every failure mode
(unreachable host, timeout, bad JSON, empty/oversized reply) degrades to
returning None so the caller falls back to the existing template pool. This
must never be called from the live playout thread — only from the background
threads that already prime these two slots ahead of time (see the 2026-07-12
incident where a synchronous script/TTS build froze playout black).
"""

from __future__ import annotations

import logging
import random
import re
import threading
import time
from pathlib import Path
from typing import Optional

import requests

import script_writers
import station_identity
import voiceover_config

logger = logging.getLogger(__name__)

# One request to the LLM at a time. Ollama serialises them ANYWAY — it runs one
# generation at a time per model — so firing several at once didn't make them
# finish sooner, it just meant everyone after the first spent their timeout
# sitting in Ollama's queue and was cut off before it ever got served. Playout
# primes several lines together around a junction (see direct_playout's
# _prime_now_next_async / _prime_tomorrow_async / _prime_ident_vo_async /
# _prime_vo_async), so this is the normal case, not an edge one.
#
# Measured on this station's own Ollama: five concurrent calls returned after
# 9s, 19s, 28s, 39s and 50s, so four of the five blew a 14s timeout and fell
# back to a stock phrase — matching the 242 fallbacks against 88 successes in
# the log. Queueing locally instead means each request's timeout covers only its
# OWN generation (~9s), and they all land.
_LLM_LOCK = threading.Lock()

# Lines already written, keyed by (kind, title). The background priming threads
# fill this as they work; the ASSET BUILDERS read from it and never call out
# themselves. Measured on this station: a generation takes 3-9s and a cold model
# far longer, so a builder that waited — even briefly — would spend that time on
# the critical path and usually fall back anyway, which is precisely the delay
# that has bitten junctions here before. Reading a line someone else already
# paid for costs nothing, and the fixed phrasing covers the first airing.
_LINE_CACHE: "dict[tuple, str]" = {}
_LINE_CACHE_MAX = 200

# A CIRCUIT BREAKER on the endpoint. Nothing here is ever on the critical path
# — every caller is a background priming thread — but a host that is down still
# costs the picture, indirectly and expensively:
#
# every attempt holds _LLM_LOCK for the FULL timeout (30s on Channel B, 60s on
# Channel A), and playout primes several lines together around a junction, so one
# dead host serialises the whole priming batch behind it. The window that was
# meant to write the lines AND synthesise them is spent waiting instead, so the
# junction arrives with nothing primed and the TTS has to run live — competing
# for the Pi's cores with the very build it is holding up. That is the chain
# that ended in a 101s advert-step build and a frozen, silent screen on
# 2026-08-21; the log had 27 timeouts that day against this one host.
#
# So once the endpoint has failed repeatedly, stop asking for a while and let
# every caller take its fixed phrasing immediately. A stock line now is worth
# more than a written one after the programme has started.
#
# Keyed by base_url because channels configure their own endpoint, and counted
# only for AVAILABILITY failures — a refused connection, a timeout, an HTTP
# error. A reply that arrives and is merely unusable (bad JSON, empty, invented
# time) says the model is answering, and those cost milliseconds, so they must
# not trip a breaker whose whole purpose is to stop paying long timeouts.
_BREAKER_LOCK = threading.Lock()
_BREAKER: "dict[str, dict]" = {}
_BREAKER_FAILS = 3       # consecutive availability failures before opening
_BREAKER_COOLDOWN = 300.0  # seconds to stay open before a single probe


def _breaker_is_open(base_url: str, fails: int, cooldown: float) -> bool:
    """True if we should skip the endpoint entirely and use the template.

    Half-open: once the cooldown has passed, ONE caller is let through to probe.
    If it succeeds the breaker closes; if it fails the cooldown starts again, so
    a host that stays down costs one timeout per cooldown instead of one per
    line."""
    with _BREAKER_LOCK:
        st = _BREAKER.get(base_url)
        if not st or st["streak"] < fails:
            return False
        if time.monotonic() >= st["open_until"]:
            # Probe window: reopen the cooldown now so only this caller goes.
            st["open_until"] = time.monotonic() + cooldown
            logger.info("LLM script: probing %s after %.0fs quiet", base_url, cooldown)
            return False
        return True


def _breaker_note(base_url: str, ok: bool, fails: int, cooldown: float) -> None:
    """Record one AVAILABILITY outcome. Success closes the breaker."""
    with _BREAKER_LOCK:
        st = _BREAKER.setdefault(base_url, {"streak": 0, "open_until": 0.0})
        was_open = st["streak"] >= fails
        if ok:
            if was_open:
                logger.info("LLM script: %s is answering again — back to written lines", base_url)
            st["streak"] = 0
            st["open_until"] = 0.0
            return
        st["streak"] += 1
        if st["streak"] == fails:
            st["open_until"] = time.monotonic() + cooldown
            logger.warning("LLM script: %s has failed %d times running — using template phrasing "
                           "for the next %.0fs rather than paying its timeout every line",
                           base_url, st["streak"], cooldown)


def cached_line(prompt_kind: str, title: Optional[str]) -> Optional[str]:
    """A line already written for this programme, or None. Never calls out, so
    it's safe anywhere — including moments before air."""
    return _LINE_CACHE.get(_line_key(prompt_kind, title))


def _line_key(prompt_kind: str, title: Optional[str]) -> tuple:
    """Per CHANNEL: these lines name the station. Kept by title alone, a
    programme shown on both was introduced on one as being on the other."""
    try:
        import channels
        number = channels.editing_number()
    except Exception:  # noqa: BLE001 - a station with one channel
        number = None
    return (number, prompt_kind, str(title or "").strip().lower())


def _names_another_channel(line: str, title: Optional[str]) -> Optional[str]:
    """The name of one of our OTHER channels, if the line says it and the
    programme's own title does not."""
    try:
        import channels
        here = channels.editing_number()
        others = [str(c.get("name") or "") for c in channels.load()["channels"] if c["number"] != here]
    except Exception:  # noqa: BLE001
        return None
    for name in others:
        said = re.escape(name.strip())
        if name.strip().lower() == "channel 4":
            said = r"channel\s+(?:4|four)"
        if name.strip() and re.search(rf"\b{said}\b", line, re.I) \
                and not re.search(rf"\b{said}\b", title or "", re.I):
            return name
    return None

_MAX_REPLY_CHARS = 200

# How much of a stored synopsis reaches the prompt. A small model's attention is
# finite: a full plot dump crowds out the instructions and it starts summarising
# the plot instead of writing a continuity link.
_MAX_CONTEXT_PLOT_CHARS = 300

def _descriptive_tags(meta: dict) -> list:
    """The tags that actually describe what a programme IS.

    tag_taxonomy is a normalizer, not a whitelist — provenance tags
    ("itv_archive"), the series name, and any hand-written tag all survive
    alongside real genres. Only the canonical categories say something a
    continuity announcer could use, so key off those. Measured on this library,
    the raw list for one sitcom was ["film", "french fields"]: the series name
    echoed back, which tells the model nothing it didn't have from the title."""
    try:
        import tag_taxonomy
    except Exception:  # noqa: BLE001
        return []
    # GENRES, not all of CATEGORIES: "film" and "series" describe the container,
    # not the content, and saying "It is: film" about a sitcom is both wrong and
    # useless to an announcer. Normalised on the way through, so a raw "sitcom"
    # arrives as the "comedy" it folds to.
    seen, out = set(), []
    for t in (meta.get("tags") or []):
        c = tag_taxonomy.normalize(t) if t else ""
        if c in tag_taxonomy.GENRES and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def sidecar(path: Optional[str]) -> dict:
    """The metadata sidecar for `path`, or {} — local disk only, never a
    network call, so it is safe on any thread including a junction's."""
    if not path:
        return {}
    try:
        import metadata_store
        from media_scanner import MediaScanner
        scanner = MediaScanner(Path("config/media_sources.json"))
        found = metadata_store.find_source_for_path(scanner.sources, str(path))
        if not found:
            return {}
        source_name, source_root = found
        return metadata_store.MetadataStore().load(source_name, source_root, str(path)) or {}
    except Exception:  # noqa: BLE001
        logger.debug("Sidecar lookup failed for %r", path, exc_info=True)
        return {}


def programme_context(path: Optional[str]) -> str:
    """A short factual note about the programme at `path` — its genre and a
    line of premise — for grounding a continuity script, or "" if we know
    nothing useful.

    This exists because the LLM was only ever handed a TITLE, and a title alone
    is not enough to know what a programme is: given "French Fields" both models
    tried on this station wrote about French agriculture (it is a 1989 commercial
    sitcom about a family moving to France), and "Sarah Millican: Home Bird"
    became bird-watching. Neither model can look anything up — an Ollama
    /api/generate call has no tools and no network — so the facts have to
    arrive in the prompt. Enrichment stores them (see enrichment._omdb_lookup);
    this reads what it found.

    Reads a metadata sidecar off local disk and never calls out, so it is safe
    on any thread. Returns "" on absolutely any failure: an ungrounded line is
    the status quo, and never worth an exception at a junction.
    """
    meta = sidecar(path)
    if not meta:
        return ""

    bits = []
    tags = _descriptive_tags(meta)
    if tags:
        bits.append("It is: " + ", ".join(tags[:4]) + ".")
    plot = (meta.get("plot") or "").strip()
    if plot:
        bits.append("About it: " + plot[:_MAX_CONTEXT_PLOT_CHARS])
    return " ".join(bits)

_PROMPTS = {
    # Spoken over the end of a clip on a promo reel (promo_reels.py), just after
    # the announcer has given the time.
    "promo_reel_tease": (
        "Write ONE short, lively sentence to be spoken over a clip from a "
        "programme called \"{title}\", telling viewers what to look forward to "
        "in it. Name the programme. Say only what the reference tells you, "
        "never how it ends, and do not mention any time or part of the day."
    ),
    "coming_up_next": (
        "Write ONE short, natural sentence introducing the next programme, "
        "\"{title}\", on {station}."
    ),
    "evening_promo_slide": (
        "Write ONE short, natural sentence previewing a programme called "
        "\"{title}\" airing at {time_str} later this evening on {station}. "
        "This is slide {position} of {total} in a run of previews."
    ),
    "transition": (
        "Write ONE short, natural sentence for returning viewers to a "
        "programme called \"{title}\" on {station}, after a break."
    ),
    "closedown": (
        "Write ONE short, natural end-of-broadcasting-day sign-off for "
        "{station}, mentioning that normal service resumes tomorrow at "
        "{time_str} with a programme called \"{title}\"."
    ),
    # The caller has always passed the real start time here, but this prompt
    # never mentioned it — so the model was told the programme and left to guess
    # the hour, and guessed. Live 2026-07-30 it announced The Golden Girls "at
    # eight o'clock" when it was on at five. Given the time, it can say the right
    # one; _time_is_wrong then holds it to that. _PROMPTS_NO_TIME covers a slot
    # with no usable time, rather than formatting an empty one into the sentence.
    "now_next": (
        "Write ONE short, natural sentence for a promo card saying what's "
        "coming up next on {station}: a programme called \"{title}\", "
        "which starts at {time_str}. Use that exact time and no other."
    ),
    "tomorrow_slide": (
        "Write ONE short, natural sentence previewing a programme called "
        "\"{title}\" airing at {time_str} tomorrow on {station}."
    ),
    "ident_vo": (
        "Write ONE short, natural station-identification sentence for "
        "{station}, mentioning that a programme called \"{title}\" is "
        "coming up next. Do not mention any time, hour or part of the day."
    ),
}

# Used when a kind's normal prompt wants a time but this particular slot hasn't
# got a usable one — better a sentence with no time in it than one built around
# an empty string.
_PROMPTS_NO_TIME = {
    "now_next": (
        "Write ONE short, natural sentence for a promo card saying what's "
        "coming up next on {station}: a programme called \"{title}\". "
        "Do not mention any time."
    ),
}

# The system prompt's default text — shown pre-filled in the UI's editable
# "System prompt" box (Voice-over -> AI-written scripts) and used whenever
# config/voiceover_config.json's script_generation.system_prompt is empty.
# A user override REPLACES this wholesale (e.g. to ask for punchier, more
# excited delivery) rather than being appended to it, so what's shown in the
# UI is always exactly what's sent — no hidden text the operator can't see
# or override. The one thing kept out of the user's hands is the per-slot
# task line (_PROMPTS below: what info to convey — title/time/station) since
# those are tied to each call site's context dict and would break if edited
# freely; the system prompt is the tone/persona/format contract, and that's
# exactly what's editable here.
DEFAULT_SYSTEM_PROMPT = (
    "You are a continuity announcer for {station}, a fictional British "
    "television station — it is not any real broadcaster, "
    "and it has no other channels or services, so never mention any of "
    "those. Reply with ONLY the single sentence to be spoken aloud — no "
    "quotes, no markdown, no preamble, no alternatives, no episode/series "
    "numbers, under 20 words. Write times as words (e.g. \"eight o'clock\"), "
    "never digits — but only state a time if one is given to you below; "
    "don't invent one."
)


# The second writer's own instructions (script_writers.py), so that neither has to
# make do with what suits the other: the first is a very small model that wants
# little said to it, the second a larger one that follows rules and a pattern.
# The page shows this and can change it; {station} is each channel's own name.
SECOND_SYSTEM_PROMPT = """\
You write what the continuity announcer says between programmes on {station}, a British television station in the 1980s. The announcer is warm, calm and unhurried, and never gushes.

Rules:
- Answer with one sentence of no more than 20 words, to be read aloud, and nothing else.
- Follow the pattern you are given. Where it has square brackets, write your own few words in their place, and make the sentence read naturally.
- Name the programme, exactly as it is given. Never describe a programme without naming it.
- Use only what you are told. Never copy the notes word for word, or give away the ending.
- Say nothing about whether it is new, a repeat, or a favourite.
- Say a time only if you are given one, in exactly those words.
- Never address the viewer with "get ready", "join us for some fun", "don't miss" or "enjoy the laughter", and use no exclamation marks.
- Say {station} only if you are asked to."""
SECOND_TEMPERATURE = 0.6

# The job, put to the second writer: what is wanted, and patterns of which each
# line is given one, for variety. Whole example lines did not do: it put their
# made-up people into real programmes. Those with DETAIL need notes to draw on.
_SECOND_TASKS = {
    "promo_reel_tease": ("Say what there is to look forward to in this programme. Do not say when it is on.",
                         ("Coming up, NAME.", "DETAIL, in NAME.", "Look out for DETAIL, in NAME.", "NAME, with DETAIL.")),
    "coming_up_next": ("Introduce this programme, which starts straight after you speak. Do not say when it is on.",
                       ("And now, DETAIL, in NAME.", "Now it's time for NAME, with DETAIL.", "Next, DETAIL, in NAME.",
                        "Now, it's NAME.", "Time now for NAME.")),
    "evening_promo_slide": ("Tell viewers about this programme, which is on later this evening.",
                            ("Later, at TIME, DETAIL, in NAME.", "At TIME, it's NAME, with DETAIL.", "And at TIME, there's NAME.")),
    "transition": ("The adverts are over. Bring viewers back to this programme. Do not say when it is on.",
                   ("Back now to NAME.", "And now, more from NAME.", "We return to NAME.", "Welcome back to NAME, and DETAIL.", "And now, more of DETAIL, in NAME.")),
    "closedown": ("Say goodnight at the end of the day's programmes, and what opens the station tomorrow.",
                  ("That's all from STATION for today. We're back tomorrow at TIME, with NAME. Goodnight.",)),
    "now_next": ("Tell viewers that this programme is next.",
                 ("Next, at TIME, it's NAME.", "NAME follows, at TIME.", "At TIME, DETAIL, in NAME.")),
    "tomorrow_slide": ("Tell viewers that this programme is on tomorrow.",
                       ("Tomorrow at TIME, it's NAME.", "Tomorrow, at TIME, DETAIL, in NAME.", "And NAME is here tomorrow, at TIME.")),
    "ident_vo": ("Introduce this programme, which starts straight after you speak. Do not say when it is on.",
                 ("This is STATION. Next, it's NAME.", "This is STATION, and now, DETAIL, in NAME.", "Now on STATION, NAME.")),
}

# Its kind as one phrase, the most telling first. Handed the tags as a list, the
# announcer promised "some fun with kids, cartoon, and family" (28 Dec 2026).
_KIND_PHRASES = (
    ("local_news", "regional news programme"), ("national_news", "news programme"), ("news", "news programme"),
    ("cartoon", "cartoon"), ("documentary", "documentary"), ("quiz", "quiz show"), ("chat-show", "chat show"),
    ("soap", "serial"), ("sport", "sports programme"), ("nature", "nature programme"), ("music", "music programme"),
    ("variety", "entertainment show"), ("western", "western"), ("horror", "horror story"), ("sci-fi", "science fiction story"),
    ("animation", "animation"), ("crime", "crime drama"), ("thriller", "thriller"), ("comedy", "comedy"), ("war", "war story"),
    ("fantasy", "fantasy"), ("mystery", "mystery"), ("adventure", "adventure"), ("action", "action adventure"),
    ("romance", "romance"), ("drama", "drama"), ("history", "history programme"),
)


def _kind_phrase(tags: list, film: bool = False) -> str:
    if film:    # Sister Act is a comedy, not a music programme; White Christmas is a musical
        tags = [t for t in tags if t not in ("music", "variety", "history")] or (["musical"] if "music" in tags else [])
        if tags == ["musical"]:
            return "musical"
    kind = next((phrase for tag, phrase in _KIND_PHRASES if tag in tags), "")
    if kind == "comedy" and "drama" in tags:
        kind = "comedy drama"
    if "kids" in tags and kind != "cartoon":
        kind = f"children's {kind or 'programme'}"
    return kind


def _few_sentences(text: str, most: int = 220) -> str:
    """The start of `text`, ending where a sentence does if one ends in time."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= most:
        return text
    cut = max(text.rfind(end, 0, most) for end in (". ", "! ", "? "))
    return text[:cut + 1] if cut > 40 else text[:most].rsplit(" ", 1)[0] + "..."


def _for_second(prompt_kind: str, ctx: dict, meta: dict, writer: dict) -> dict:
    """{system, prompt} for the second writer."""
    station, time_str = ctx["station"], ctx.get("time_str")
    system = (writer.get("system_prompt") or "").strip() or SECOND_SYSTEM_PROMPT
    tags = _descriptive_tags(meta)
    # A regional news programme is in no film database: what was found under its
    # name belongs to something else (Coast to Coast had a sketch show's notes).
    kind, notes = _kind_phrase(tags, "film" in (meta.get("tags") or [])), "" if "local_news" in tags else _few_sentences(meta.get("plot") or "")
    job, patterns = _SECOND_TASKS[prompt_kind]
    fits = [p for p in patterns if (notes or "DETAIL" not in p) and (time_str or "TIME" not in p)]
    # Mostly the ones that say something of the programme, where there is something to say.
    told = [p for p in fits if "DETAIL" in p]
    pattern = random.choice(told if told and random.random() < 0.7 else fits or ["Next, it's NAME."])
    detailed = "DETAIL" in pattern
    name = re.sub(r" - E[0-9]+(?= |$)", "", ctx.get("title") or "")
    for word, real in (("DETAIL", "[a few words on what it is about]"), ("TIME", time_str or ""),
                       ("STATION", station), ("NAME", name)):
        pattern = pattern.replace(word, real)
    lines = [job, "", f"Programme: {name}"]
    if detailed:
        lines += [f"It is {'an' if kind[0] in 'aeiou' else 'a'} {kind}."] if kind else []
        lines += [f"Notes: {notes}"]
    lines += ["", f"Pattern: {pattern}"]
    return {"system": system.replace("{station}", station), "prompt": "\n".join(lines)}


def _sanitize(reply: str) -> Optional[str]:
    text = (reply or "").strip()
    text = text.strip("\"'` \n\t")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"(?<=[!?])\.$", "", text)          # "...in Hi-De-Hi!."
    if not text or len(text) > _MAX_REPLY_CHARS or re.search(r"[\[\]{}]", text):     # a blank left unfilled
        return None
    return text


# Anything that reads as a clock time when spoken aloud. Kept deliberately
# narrow — a false positive costs a good line, and the fallback phrasing is
# perfectly serviceable, but a false NEGATIVE puts a wrong time on air.
_TIME_ISH = re.compile(
    r"""\b(
        \d{1,2}\s*[:.]\s*\d{2}            # 8:00, 8.00
      | \d{1,2}\s*(?:am|pm)               # 8pm
      | (?:o'?\s*clock)                   # ...o'clock, whatever precedes it
      | half\s+past | quarter\s+(?:past|to)
      | midday | noon | midnight
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)


def _states_a_time(text: str) -> bool:
    return bool(_TIME_ISH.search(text or ""))


def _time_is_wrong(text: str, supplied: Optional[str]) -> bool:
    """True when the line puts a clock time on air that we didn't sanction.

    Small local models don't reliably honour "don't invent one" — live
    2026-07-30 the model announced a programme "at eight o'clock" when it was
    actually on at five, from a prompt (now_next) that mentions no time at all.
    An announcement is one of the few things here a viewer can catch out, so the
    reply is checked rather than trusted: no time given to the model means no
    time allowed in the answer, and when one IS given the answer has to use that
    one."""
    if not _states_a_time(text):
        return False
    if not supplied:
        return True
    # The prompt was given `supplied` already spoken-formatted (see
    # natural_time_phrase), so the line should contain it verbatim.
    return supplied.strip().lower() not in (text or "").lower()


# The model talking about its instructions instead of following them. On
# 2026-12-25 "<station> is a regional channel, not the BBC or ITV, so no time is
# stated here." was recorded to open Christmas Day.
_ABOUT_ITSELF = re.compile(
    r"""\b(?: BBC | ITV | regional\s+(?:british\s+)?(?:channel|(?:television\s+)?station)
          | fictional | language\s+model | as\s+an\s+AI | instructions?
          | no\s+time\s+(?:is|was|has|given|of\s+day)
          | (?:stated|given|provided|specified)\s+(?:here|above|below)
          | (?:the|this|my)\s+(?:reference|synopsis|sentence)
          | I\s+(?:cannot|can\s?not|can['\u2019]t|am\s+unable)
          | here(?:\s+is|['\u2019]s)\s+(?:a|the|your|one)\s+(?:\w+\s+){0,2}(?:sentence|line|announcement)
        )\b""", re.IGNORECASE | re.VERBOSE)

# "Good evening" went out at 13:04, 13:14 and 14:06 on 2026-12-24. These lines are
# written ahead by a model that is not told the hour, so it may not name one.
_PART_OF_DAY = re.compile(
    r"\b(?:tonight(?:['\u2019]s)?|(?:this|good)\s+(?:morning|afternoon|evening)|good\s*night)\b", re.IGNORECASE)


# What kind of programme it is, where a wrong word is plainly wrong. On 2026-12-25
# "the animated fantasy film, Santa Claus: The Movie" was recorded, and Desmond's
# has been "the new animation series". Softer words (comedy, drama) are left alone.
_KINDS = (re.compile(r"\b(?:animat(?:ed|ion)|cartoons?)\b", re.IGNORECASE),
          re.compile(r"\bdocumentar(?:y|ies)\b", re.IGNORECASE),
          re.compile(r"\bhorror\b", re.IGNORECASE))


# With nothing known of a programme, any kind at all is a guess: the regional
# news, Coast to Coast, was "the classic comedy sketch show" on 28 Dec 2026.
_ANY_KIND = re.compile(
    r"\b(?:comed(?:y|ies)|sitcom|sketch(?:es)?|drama|thriller|quiz|game\s?show|chat\s?show|soap|western|musical|"
    r"adventure|mystery|science\s+fiction|sci-fi|romance|laughter|laughs|hilarious)\b", re.IGNORECASE)


def _plain(text: Optional[str]) -> str:
    text = re.sub(r"['\u2019]", "", (text or "").lower()).replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _names_it(line: str, title: str) -> bool:
    """Whether the line says the programme's name: all of it, or the part before
    an episode's own ("Worzel Gummidge: Worzel's Washing Day")."""
    from playout.continuity_script import spoken_title
    said = f" {_plain(line)} "
    for whole in (title, spoken_title(title)):
        head = re.split(r"\s*:\s*|\s+[-\u2013]\s+|-(?=[A-Z][a-z]+ )", whole or "", maxsplit=1)[0]
        for name in (_plain(whole), _plain(head) if len(_plain(head)) >= 4 else ""):
            name = re.sub(r"^(?:the|a|an) (?=.)", "", name)
            if name and f" {name} " in said:
                return True
    return False


def _off_script(prompt_kind: str, line: str, title: Optional[str], timed: bool,
                about: str = "") -> Optional[str]:
    """Why a line that reads well enough must not go out, or None. What the
    programme's own title says is always allowed. `about` is what the model was
    told of the programme (programme_context)."""
    from playout.continuity_script import spoken_title
    names = [_plain(title), _plain(spoken_title(title))] if title else []

    def said(pattern: "re.Pattern") -> Optional[str]:
        return next((m.group(0) for m in pattern.finditer(line)
                     if not any(f" {_plain(m.group(0))} " in f" {n} " for n in names)), None)
    found = said(_ABOUT_ITSELF)
    if found:
        return f"talks about its instructions ({found!r})"
    found = None if timed else said(_PART_OF_DAY)
    if found:
        return f"names a part of the day it wasn't given ({found!r})"
    for kind in _KINDS:
        found = None if kind.search(about or "") else said(kind)
        if found:
            return f"calls it something the library doesn't ({found!r})"
    found = None if about else said(_ANY_KIND)
    if found:
        return f"says what it is, which nobody told it ({found!r})"
    if any(names) and not _names_it(line, title):
        return "does not name the programme"
    return None


class _Busy(Exception):
    """Another line is being written and the caller cannot wait for it."""


def _breaker_limits(cfg: dict) -> tuple:
    try:
        fails = max(1, int(cfg.get("breaker_failures") or _BREAKER_FAILS))
    except (TypeError, ValueError):
        fails = _BREAKER_FAILS
    try:
        cooldown = max(0.0, float(cfg.get("breaker_cooldown_s") or _BREAKER_COOLDOWN))
    except (TypeError, ValueError):
        cooldown = _BREAKER_COOLDOWN
    return fails, cooldown


def _prompt(prompt_kind: str, context: dict, cfg: dict, writer: Optional[dict] = None) -> Optional[dict]:
    """{prompt, time_str, grounding} for one line, or None; `system` too for the
    second writer, which has instructions of its own."""
    template = _PROMPTS.get(prompt_kind)
    if not template:
        logger.error("Unknown LLM script prompt kind: %s", prompt_kind)
        return None

    from playout.continuity_script import spoken_title, natural_time_phrase

    ctx = dict(context)
    grounding = ""
    ctx.setdefault("station", station_identity.name())
    if "title" in ctx:
        ctx["title"] = spoken_title(ctx["title"])
    if "time_str" in ctx:
        ctx["time_str"] = natural_time_phrase(ctx["time_str"])
    if not ctx.get("time_str"):
        # No usable time for this slot — swap to the variant that doesn't ask
        # for one, so the sentence isn't built around a blank.
        ctx.pop("time_str", None)
        template = _PROMPTS_NO_TIME.get(prompt_kind, template)
    try:
        if (writer or {}).get("second"):
            return {**_for_second(prompt_kind, ctx, sidecar(context.get("path")), writer),
                    "time_str": ctx.get("time_str"), "grounding": programme_context(context.get("path"))}
        system_prompt = (cfg.get("system_prompt") or "").strip() or DEFAULT_SYSTEM_PROMPT
        # A user-edited prompt is free text, not a template this code
        # controls — .replace() rather than .format() so a stray "{" in
        # their wording can't raise instead of just being left alone.
        system_prompt = system_prompt.replace("{station}", ctx["station"])
        # Real continuity announcers named the station over the ident and now and
        # then — not in every line. Said regardless of the operator's own system
        # prompt, because the per-line prompts above all mention the station and
        # a small model takes that as a cue to repeat it (2026-12-03).
        system_prompt = (system_prompt or "") + (
            " Do not mention the channel or station name in this line unless the "
            "instruction specifically asks for it; real announcers only said it "
            "occasionally. Never say it twice in one line.")
        prompt = system_prompt + "\n\n" + template.format(**ctx)
        # What the programme actually IS, appended after the instruction so the
        # model treats it as reference rather than as the thing to summarise.
        # Absent (nothing enriched yet) the prompt is exactly what it was, and
        # the model guesses as before — grounding improves lines, it isn't
        # required for one.
        grounding = programme_context(context.get("path"))
        if grounding:
            # Labelled as reference and explicitly NOT the thing to write about.
            # Without the second sentence the model summarises the synopsis back
            # — accurate, but a plot précis rather than a continuity link, and
            # well over the word limit every time.
            prompt += ("\n\nReference (accurate, but do NOT summarise it and do not "
                       "invent anything beyond it):\n" + grounding +
                       "\n\nWrite the announcement itself, not a description of the programme.")
        # LAST, because that is where a small model's instruction-following is
        # strongest. The system prompt already forbids inventing a time and the
        # model does it anyway — 59 otherwise-good lines were discarded by
        # _time_is_wrong in one day, the single biggest cause of fallbacks,
        # ahead of timeouts.
        if not ctx.get("time_str"):
            prompt += "\n\nDo NOT mention any time of day. No time is known."
    except Exception:  # noqa: BLE001
        logger.exception("LLM script prompt formatting failed for %s", prompt_kind)
        return None
    return {"prompt": prompt, "time_str": ctx.get("time_str"), "grounding": grounding}


def _ask(writer: dict, asked: dict, cfg: dict, budget: Optional[float] = None) -> str:
    """What `writer` answers to `asked` (see _prompt). Raises if it does not; _Busy if `budget` seconds
    would not cover the wait for the line being written now. `asked["most"]`: how long an answer may be, in tokens."""
    timeout_s, started = float(cfg.get("timeout_s") or 30.0), time.monotonic()
    temperature = float(writer.get("temperature") or cfg.get("temperature") or 0.8)
    system, prompt = asked.get("system"), asked["prompt"]
    # A budgeted caller must not sit in the queue: if the model is already busy
    # the wait alone can outlast the budget, so the wait is bounded too and what
    # remains becomes the request's own timeout.
    if not _LLM_LOCK.acquire(timeout=-1 if budget is None else max(0.0, budget)):
        raise _Busy()
    try:
        if budget is not None:
            timeout_s = min(timeout_s, max(0.5, budget - (time.monotonic() - started)))
        else:
            timeout_s = max(timeout_s, float(writer.get("timeout_s") or 0))     # one on this machine is slower, and nothing waits
        base_url = writer["base_url"]
        # A machine that is switched off is found out in seconds, not in the
        # whole of the time allowed for writing.
        wait = (min(4.0, timeout_s), timeout_s)
        headers = {"Authorization": f"Bearer {writer['key']}"} if writer.get("key") else {}
        # Two server shapes. "ollama" (the original): POST /api/generate.
        # "openai": any OpenAI-compatible server — llama.cpp's llama-server,
        # LM Studio,
        # vLLM… — POST /v1/chat/completions.
        if writer["api"] == "openai":
            root = base_url[:-3] if base_url.endswith("/v1") else base_url
            resp = requests.post(
                f"{root}/v1/chat/completions",
                json={
                    "model": writer["model"],
                    "messages": ([{"role": "system", "content": system}] if system else [])
                    + [{"role": "user", "content": prompt}],
                    "temperature": temperature,
                    "max_tokens": int(asked.get("most") or cfg.get("max_tokens") or 80),
                    "stream": False,
                    # Qwen3.x thinks out loud by default; a continuity
                    # line has no use for it and it eats the token budget.
                    "chat_template_kwargs": {"enable_thinking": False},
                },
                headers=headers, timeout=wait, allow_redirects=False,
            )
            resp.raise_for_status()
            reply = ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        else:
            resp = requests.post(
                f"{base_url}/api/generate",
                json={
                    "model": writer["model"],
                    "prompt": prompt,
                    **({"system": system} if system else {}),
                    "stream": False,
                    "options": {"temperature": temperature, "num_predict": int(asked.get("most") or 60)},
                },
                headers=headers, timeout=wait, allow_redirects=False,
            )
            resp.raise_for_status()
            reply = resp.json().get("response", "")
    finally:
        _LLM_LOCK.release()
    # Any reasoning block that slipped through is never on-air text.
    reply = re.sub(r"(?s)<think>.*?</think>", "", reply or "")
    return re.sub(r"(?s)^.*</think>", "", reply).strip()


def _usable(prompt_kind: str, reply: str, context: dict, asked: dict) -> tuple:
    """(the line, "") if it may go out, else (None, why not)."""
    line, supplied = _sanitize(reply), asked.get("time_str")
    if not line:
        return None, "was empty, far too long or not finished"
    if _time_is_wrong(line, supplied):
        return None, f"stated a time it wasn't given (had: {supplied or 'no time'})"
    wrong = _names_another_channel(line, context.get("title"))
    if wrong:
        return None, f"named {wrong}, which is not this channel"
    why = _off_script(prompt_kind, line, context.get("title"), bool(supplied), asked["grounding"])
    return (None, why) if why else (line, "")


def generate_line(prompt_kind: str, context: dict,
                  budget_secs: Optional[float] = None) -> Optional[str]:
    """Ask the channel's preferred server to write one continuity line, then the
    other if that one cannot be reached or its line will not do. Returns
    None (never raises) if script generation is disabled, the endpoint is
    unreachable, or the reply doesn't look usable.

    `budget_secs` caps the TOTAL wall time this may cost — the wait for the
    queue included, not just the request. For callers on the critical path (the
    asset builders: a break, a promo card, a closedown, any of which can be
    built live at a junction) that guarantee is the whole point: over budget it
    gives up and the caller uses its fixed phrasing, so a busy or slow model can
    never delay what goes to air. Left None, it waits as long as it takes —
    right for the background priming threads, which have nothing behind them."""
    cfg = voiceover_config.load_voiceover_config().get("script_generation") or {}
    if not cfg.get("enabled"):
        return None

    # Checked BEFORE the prompt is assembled: when every server is known-dead
    # this call should cost nothing measurable, so the caller gets on with its
    # fixed phrasing and the priming window goes to the TTS instead.
    fails, cooldown = _breaker_limits(cfg)
    writers = [w for w in script_writers.in_order(cfg) if not _breaker_is_open(w["base_url"], fails, cooldown)]
    if not writers:
        return None

    started = time.monotonic()
    for w in writers:
        left = None if budget_secs is None else budget_secs - (time.monotonic() - started)
        if left is not None and left < 0.5:
            break
        asked = _prompt(prompt_kind, context, cfg, w)
        if not asked:
            continue
        try:
            reply = _ask(w, asked, cfg, left)
        except _Busy:
            logger.info("LLM script (%s): model busy, not waiting past %.0fs — using template",
                        prompt_kind, budget_secs)
            return None
        except Exception as e:  # noqa: BLE001
            # Say WHY. This used to report a bare "unavailable", which gave no
            # way to tell a timeout from a refused connection or a bad model
            # name — 242 fallbacks in the log with nothing to act on.
            logger.warning("LLM script: %s unavailable (%s): %s: %s",
                           w["name"], prompt_kind, type(e).__name__, e)
            _breaker_note(w["base_url"], False, fails, cooldown)
            continue
        _breaker_note(w["base_url"], True, fails, cooldown)
        line, why = _usable(prompt_kind, reply, context, asked)
        if line is None:
            logger.warning("LLM script (%s) from %s %s; discarded: %r", prompt_kind, w["name"], why, (reply or "")[:90])
            continue
        logger.info("LLM script (%s) by %s: %s", prompt_kind, w["name"], line[:70])
        key = _line_key(prompt_kind, context.get("title"))
        if len(_LINE_CACHE) >= _LINE_CACHE_MAX:
            _LINE_CACHE.clear()          # crude but bounded; these are cheap to refill
        _LINE_CACHE[key] = line
        return line
    return None


def sample(which: str, context: dict) -> dict:
    """For the page's "Try it": one line from one server, kept nowhere and with
    the breaker left alone. {name, line, why, seconds}; `line` is None if the
    station would not have used it, and `why` says so in words."""
    cfg = voiceover_config.load_voiceover_config().get("script_generation") or {}
    w = {"second": script_writers.second, "local": script_writers.local_writer.writer}.get(which, lambda: script_writers.main(cfg))()
    if not w:
        return {"name": "", "line": None, "why": "it is not running yet" if which == "local" else "no second server is set", "seconds": 0}
    asked, started = _prompt("now_next", context, cfg, w), time.monotonic()
    line, why, reply = None, "the request could not be written", ""
    if asked:
        try:
            reply = _ask(w, asked, cfg, 45.0)
            line, why = _usable("now_next", reply, context, asked)
        except _Busy:
            why = "it is busy with other lines; try again in a minute"
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            why = "it did not accept the key" if code in (401, 403) else f"it answered with an error ({code})"
        except requests.Timeout:
            why = "it did not answer in time"
        except requests.ConnectionError:
            why = "it could not be reached"
        except Exception as e:  # noqa: BLE001
            why = f"its answer could not be read ({type(e).__name__})"
    return {"name": w["name"], "line": line, "why": why, "said": (reply or "")[:_MAX_REPLY_CHARS],
            "seconds": round(time.monotonic() - started, 1)}
