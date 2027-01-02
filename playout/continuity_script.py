"""Varied continuity announcer lines.

Real regional stational announcers didn't say the exact same sentence every time —
"Coming up next..." always followed by the same fixed wording reads as a
computer, not a person. This module holds small pools of natural phrasings
for the continuity moments the engine actually speaks (advert_planner.py's
programme-junction "coming up next" line spoken over the return ident, its
post-break "we continue" link, its end-of-day sign-off, and evening_promo.py's
round-up) and picks between them at random, optionally
weaving in the next-but-one programme or tomorrow's opening show when that
information is available — closer to how a real link was written, referring
forward to what's still to come rather than only what's on right now.

Every call site still goes through voiceover_config.resolve_voice_audio,
so a custom human recording uploaded for a slot overrides all of this
exactly as before — the variety only affects the TTS fallback.
"""

from __future__ import annotations

import random
import re
from datetime import datetime
from typing import List, Optional, Tuple

import station_identity


# ---------------------------------------------------------------------------
# How often the station is NAMED. A real announcer says "This is Channel A" over an
# ident and now and then elsewhere — not in every sentence. Lines that carry
# the name are only chosen when the name has not been said for _BRAND_GAP
# seconds, and then only some of the time; otherwise a plain phrasing is used.
# (2026-12-03: "it almost always mentions Channel A ... which is not true to life".)
# ---------------------------------------------------------------------------
import time as _time

_BRAND_GAP = 150.0
_LAST_BRANDED = [0.0]


def _names_station(line: str) -> bool:
    return "{station}" in line or "Example Television" in line


def _pick(pool, chance: float = 0.3) -> str:
    """A phrasing from `pool`, naming the station only now and then."""
    named = [x for x in pool if _names_station(x)]
    plain = [x for x in pool if not _names_station(x)]
    now = _time.time()
    if named and (not plain or (now - _LAST_BRANDED[0] >= _BRAND_GAP
                                and random.random() < chance)):
        _LAST_BRANDED[0] = now
        return random.choice(named)
    return random.choice(plain or pool)


def _brand(line: str) -> str:
    """Swap the fixed "Example Television" written into these phrasings for the
    station's configured name (Branding tab). A no-op while the name is left
    at its default, so nothing changes on-air until the user rebrands."""
    name = station_identity.name()
    if name == station_identity.DEFAULT_NAME:
        return line
    return line.replace(station_identity.DEFAULT_NAME, name)


def brand_line(line: str) -> str:
    """Public wrapper for _brand — for text produced outside this module
    (e.g. llm_script.py) that still needs the station-name substitution
    every template-pool line already gets."""
    return _brand(line)


def _daypart(hour: int) -> str:
    if hour < 6:
        return "through the night"
    if hour < 12:
        return "this morning"
    if hour < 14:
        return "this lunchtime"
    if hour < 17:
        return "this afternoon"
    if hour < 19:
        return "this early evening"
    return "this evening"


def daypart_phrase(hour: Optional[int] = None) -> str:
    """Public wrapper for _daypart — "this morning"/"this afternoon"/"this
    evening"/etc. for the given hour (0-23), defaulting to right now. Used
    anywhere a line needs to say "later ___" and have it match when it's
    actually being spoken — "this evening" doesn't ring true said at 11am."""
    return _daypart(datetime.now().hour if hour is None else hour)


def _hour_from_time_str(time_str: Optional[str]) -> int:
    try:
        return int((time_str or "").split(":")[0])
    except (ValueError, IndexError):
        return datetime.now().hour


# Real announcers say the programme name, not its episode housekeeping — a
# card can usefully show "Series 2, Episode 1" as on-screen text, but hearing
# it read aloud ("now back to Fawlty Towers Episode 1 Series 2") sounds like
# a computer. This only touches what gets SPOKEN; on-screen titles/cards are
# untouched (they go through schedule_builder.display_title directly).
# Also the codes a filename carries — S03E18, 2x06, "01-02", "Ep 4" — which
# reached the voice as "ess zero three ee eighteen". The word forms alone were
# not enough: most of this library is named in the scene conventions.
_SPOKEN_NOISE_RE = re.compile(
    r"[\s,:\-]*("
    r"\b(episode|series|season|part|ep|pt)\s*\d+\b"
    r"|\bs\d{1,2}\s*e\d{1,3}\b"
    r"|\b\d{1,2}x\d{1,3}\b"
    r"|\b\d{2}-\d{2}\b"
    r")", re.I)


def spoken_title(title: Optional[str]) -> Optional[str]:
    """Strip episode housekeeping out of a title before the announcer reads it.

    The EPISODE NAME stays — "Will & Grace: New Will City" is how a real
    announcer said it. What has to go is the numbering: "Episode 4", "Series 1",
    "S03E18", "2x06". (An earlier attempt here cut the episode name too; the
    operator's actual complaint was only ever the numbering.)"""
    if not title:
        return title
    cleaned = _SPOKEN_NOISE_RE.sub(" ", title)
    cleaned = re.sub(r"\s+([:,;.!?])", r"\1", cleaned)   # "Catchphrase : ETV" -> "Catchphrase: ETV"
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -:,")
    return cleaned or title


# A TTS voice reading a raw "HH:MM" string says something like "twenty zero
# zero" — real announcers say "eight o'clock tonight", "half past three",
# "midday". This turns a clock time into that kind of natural phrase.
_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
_TEENS = ["ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
          "seventeen", "eighteen", "nineteen"]
_TENS = ["twenty", "thirty", "forty", "fifty"]


def _num_word(n: int) -> str:
    if n < 10:
        return _ONES[n]
    if n < 20:
        return _TEENS[n - 10]
    tens = _TENS[n // 10 - 2]
    return tens if n % 10 == 0 else f"{tens}-{_ONES[n % 10]}"


def _hour_word(h12: int) -> str:
    return "twelve" if h12 == 12 else _num_word(h12)


def natural_time_phrase(time_str: Optional[str]) -> Optional[str]:
    """"HH:MM" -> a naturally-spoken phrase ("eight o'clock", "half past
    three", "midday", "quarter to nine"). Returns the input unchanged if it
    isn't a recognisable HH:MM string.

    Every spoken time in the station passes through here — the coming-up lines,
    the closedown sign-off, the still-to-come round-up, and the LLM script
    path, which calls this before handing the phrase to the model. So this is
    where on-air rounding belongs: switch it on and "at four fifty-two" becomes
    "at four fifty" everywhere at once, with no call site left saying the exact
    minute out of step with the rest. Off by default; see
    listing_times.on_air_step."""
    if not time_str:
        return time_str
    try:
        import listing_times
        time_str = listing_times.round_for_air(time_str)
    except Exception:  # noqa: BLE001 — never lose an announcement to a setting
        pass
    try:
        h, m = (int(p) for p in time_str.strip().split(":")[:2])
    except (ValueError, AttributeError):
        return time_str
    h12 = h % 12 or 12
    if h == 0 and m == 0:
        return "midnight"
    if h == 12 and m == 0:
        return "midday"
    if m == 0:
        return f"{_hour_word(h12)} o'clock"
    if m == 15:
        return f"quarter past {_hour_word(h12)}"
    if m == 30:
        return f"half past {_hour_word(h12)}"
    if m == 45:
        return f"quarter to {_hour_word((h12 % 12) + 1)}"
    if m < 10:
        return f"{_hour_word(h12)} oh {_num_word(m)}"
    return f"{_hour_word(h12)} {_num_word(m)}"


# ---------------------------------------------------------------------------
# "Coming up next..." — before a new programme, optionally naming what's on
# after it too (a real announcer routinely referred one show ahead).
# ---------------------------------------------------------------------------
_COMING_UP = [
    "Coming up next on Example Television, {title}",
    "Next up{daypart}, {title}",
    "Now on Example Television, {title}",
    "Don't go away — {title} is next",
    "Stay with us for {title}",
    "And now, {title}",
    "Coming up next, {title}",
    "Next, it's {title}",
    "It's time now for {title}",
    "And next{daypart}, {title}",
    "Stay tuned for {title}, which is next",
    "Up next, {title}",
    "Now, settle in for {title}",
    "And so to {title}",
]

_AND_LATER = [
    " And later{daypart_later}, {after}",
    " Then, coming up after that, {after}",
    " And do stay with us for {after}, coming up later",
    " Plus later on, {after}",
    " After that, {after}",
    " And later still, {after}",
    " Then it's {after}",
]


def coming_up_next_line(title: str, after_title: Optional[str] = None,
                        time_str: Optional[str] = None) -> str:
    """The pre-programme announcement — `title` is what's starting next,
    `after_title` (if known) is the programme after that, `time_str` its
    scheduled start time ("HH:MM") for time-of-day framing."""
    hour = _hour_from_time_str(time_str)
    daypart = " " + _daypart(hour) if random.random() < 0.5 else ""
    line = _pick(_COMING_UP).format(title=spoken_title(title), daypart=daypart)
    if after_title and random.random() < 0.5:
        later_hour = min(23, hour + 2)
        daypart_later = " " + _daypart(later_hour) if random.random() < 0.5 else ""
        line += "." + random.choice(_AND_LATER).format(after=spoken_title(after_title), daypart_later=daypart_later)
    return _brand(line + ".")


# ---------------------------------------------------------------------------
# Post-break "we continue with..." link.
# ---------------------------------------------------------------------------
_TRANSITION_WITH_TITLE = [
    "We continue with {title}",
    "And now, back to {title}",
    "Example Television continues with {title}",
    "Let's return to {title}",
    "Back now to {title}",
    "Welcome back to {title}",
    "Now we rejoin {title}",
    "Back to {title}",
    "And so, back to {title}",
    "Let's get back to {title}",
    "Thanks for staying with us. Here's more of {title}",
]

_TRANSITION_NO_TITLE = [
    "Example Television continues",
    "We continue",
    "And now, back to Example Television",
    "Welcome back",
    "Thanks for staying with us",
    "And now, back to our programme",
]


def transition_line(programme_title: Optional[str] = None) -> str:
    if programme_title:
        return _brand(_pick(_TRANSITION_WITH_TITLE).format(title=spoken_title(programme_title)) + ".")
    return _brand(_pick(_TRANSITION_NO_TITLE) + ".")


# ---------------------------------------------------------------------------
# Closedown sign-off — can name tomorrow's opening programme + time when the
# caller has looked one up (see advert_planner.build_closedown), the same way
# a real announcer signed off by naming what would open the service again.
# ---------------------------------------------------------------------------
_CLOSEDOWN_GENERIC = [
    "That's all from Example Television for tonight. Join us again tomorrow.",
    "Well, we've come to the end of another day's broadcasting. Goodnight.",
    "That concludes our programmes for today. We'll be back in the morning.",
    "From all of us at Example Television, goodnight.",
    "Example Television is closing down for the night. Normal service resumes tomorrow.",
]

_CLOSEDOWN_WITH_NEXT = [
    "That's all from Example Television for tonight. Join us again tomorrow, from {time}, with {title}.",
    "Well, we've come to the end of another day's broadcasting. We're back tomorrow from {time} with {title}. Goodnight.",
    "Example Television is closing down for the night. Join us again tomorrow from {time} for {title}.",
    "That concludes our programmes for today. We resume tomorrow at {time} with {title}. Goodnight.",
]


def closedown_line(next_title: Optional[str] = None, next_time: Optional[str] = None) -> str:
    """`next_title`/`next_time` are tomorrow's opening programme and its start
    time ("HH:MM"), if the caller has looked one up — falls back to a generic
    sign-off when there's nothing to name."""
    if next_title and next_time:
        return _brand(random.choice(_CLOSEDOWN_WITH_NEXT).format(
            title=spoken_title(next_title), time=natural_time_phrase(next_time)))
    return _brand(random.choice(_CLOSEDOWN_GENERIC))


# One station handing its channel number to another (playout/handover.py), which then
# says itself what it begins with.
_HANDOVER = [
    "Goodbye from Example Television. Coming up next, {next}.",
    "That's all from Example Television for now. Coming up next, it's {next}.",
    "From all of us at Example Television, goodbye. Next on this channel, {next}.",
    "Time for us to go. Goodbye from Example Television, and coming up next, {next}.",
]


def handover_line(next_station: str) -> str:
    """The last words of a station before another takes the number over."""
    return _brand(random.choice(_HANDOVER)).format(next=next_station) if next_station else ""


# ---------------------------------------------------------------------------
# "Coming up later this evening..." — a round-up of several programmes still
# to come, read out over the evening promo card (schedule_builder.
# insert_evening_promo), not just the very next show (that's coming_up_next
# above).
# ---------------------------------------------------------------------------
def lineup_part(programmes: List[Tuple[str, str]]) -> str:
    """The part of the day a line-up is about: that of the first programme in it.
    Not of this moment, because these are made ahead. Made at 04:22, the one before
    Metal Mickey at eight in the morning said "later through the night"."""
    return daypart_phrase(_hour_from_time_str(programmes[0][1] if programmes else None))


def _roundup_open_pool(part: str) -> List[str]:
    """Intro phrasings for the multi-programme round-up, matched to `part`
    (a _daypart() string) — so it reads naturally whenever it's actually
    spoken, not just in the evening."""
    return [
        f"Coming up later {part} on Example Television:",
        f"Still to come {part}:",
        f"Later {part} on Example Television:",
        f"Don't go away — later {part} we have:",
        f"Coming up later {part}:",
        f"Here's what's still to come {part}:",
        f"Also coming up {part}:",
        f"Coming your way {part}:",
        f"Later on {part}:",
    ]


def evening_promo_line(programmes: List[Tuple[str, str]]) -> str:
    """`programmes` is an ordered list of (title, "HH:MM") pairs — the next
    few scheduled programmes for the rest of the evening. Reads them out as
    a single round-up line, e.g. "Coming up later this evening on Television
    South: The News at 8, at 20:00, then Film Night, at 21:00."""
    parts = [f"{spoken_title(title)}, at {natural_time_phrase(time_str)}" for title, time_str in programmes]
    if len(parts) > 1:
        body = "; then ".join(parts[:-1]) + "; and finally " + parts[-1]
    else:
        body = parts[0]
    return _brand(f"{_pick(_roundup_open_pool(lineup_part(programmes)))} {body}.")


# ---------------------------------------------------------------------------
# "Now and next" — a single promo naming what's on NOW and what follows it.
# ---------------------------------------------------------------------------
_NOW_NEXT = [
    "Now on {station}, {now}. Coming up next, {nxt}{when}.",
    "You're watching {now}, here on {station}. Still to come, {nxt}{when}.",
    "This is {station}. After {now}, we have {nxt}{when}.",
    "{now} continues on {station}. Next{when}, {nxt}.",
    "You're watching {now}. Coming up next, {nxt}{when}.",
    "After {now}, it's {nxt}{when}.",
    "{now} continues. Next{when}, {nxt}.",
    "Still to come after {now}: {nxt}{when}.",
    "Stay with us — after {now}, it's {nxt}{when}.",
]


def now_next_line(now_title: Optional[str], next_title: str,
                  next_time: Optional[str] = None) -> str:
    """A "now and next" promo line — `now_title` is what's currently on,
    `next_title`/`next_time` the programme that follows. Falls back to a plain
    "coming up next" when there's nothing meaningful on now."""
    station = station_identity.name()
    when = f", at {natural_time_phrase(next_time)}" if next_time else ""
    if not now_title:
        return coming_up_next_line(next_title, time_str=next_time)
    return _pick(_NOW_NEXT).format(
        station=station, now=spoken_title(now_title),
        nxt=spoken_title(next_title), when=when)


# ---------------------------------------------------------------------------
# "On tomorrow" — a per-slide preview of tomorrow's opening programmes.
# ---------------------------------------------------------------------------
_TOMORROW_OPEN = [
    "Tomorrow on {station}:",
    "Here's a look at what's on tomorrow:",
    "Join us again tomorrow, when we have:",
    "And tomorrow, here on {station}:",
    "Looking ahead to tomorrow:",
    "Tomorrow, we have:",
    "Coming up tomorrow:",
]
_TOMORROW_CLOSE = [
    " All tomorrow, here on {station}.",
    " Join us then.",
    " We hope you'll join us.",
    " All that and more, tomorrow.",
    "",
    "",
]


def tomorrow_lines(programmes: List[Tuple[str, str]]) -> List[str]:
    """Per-SLIDE narration previewing tomorrow's line-up — one spoken line per
    programme, with a sign-off on the last. Same (title, "HH:MM") shape as
    evening_promo_lines; returns a list the same length as `programmes`."""
    station = station_identity.name()
    lines: List[str] = []
    n = len(programmes)
    for i, (title, time_str) in enumerate(programmes):
        t = spoken_title(title)
        when = natural_time_phrase(time_str)
        if i == 0:
            line = f"{_pick(_TOMORROW_OPEN).format(station=station)} {t}, at {when}."
        elif i == n - 1:
            line = random.choice([f"And {t}, at {when}.", f"And at {when}, {t}."])
        else:
            line = random.choice([f"Then {t}, at {when}.", f"At {when}, {t}.",
                                  f"Followed by {t}, at {when}.", f"After that, {t}, at {when}."])
        if i == n - 1:
            line += _pick(_TOMORROW_CLOSE).format(station=station)
        lines.append(line)
    return lines


# ---------------------------------------------------------------------------
# Ident voiceover — the short line read over a station ID clip ("Now on
# <station>…"), optionally naming the programme it's leading into.
# ---------------------------------------------------------------------------
_IDENT_VO = [
    "Now on {station}.",
    "This is {station}.",
    "You're watching {station}.",
    "{greeting}.",
    "{greeting}, and welcome.",
]
_IDENT_VO_WITH_NEXT = [
    "Now on {station}, it's {title}.",
    "This is {station}. Coming up, {title}.",
    "You're watching {station}. Next, {title}.",
    "And now, {title}.",
    "It's time for {title}.",
    "Next, it's {title}.",
    "Here's {title}.",
    "{greeting}. It's time for {title}.",
    "Now, {title}.",
]


def _greeting(hour: Optional[int] = None) -> str:
    h = datetime.now().hour if hour is None else hour
    return "Good morning" if h < 12 else "Good afternoon" if h < 18 else "Good evening"


_CLOCK_VO_WITH_NEXT = [
    "With the time coming up to {time}, it's time for {title}.",
    "With the time just coming up to {time}, we now hand you over to {title}.",
    "It's coming up to {time}, and time now for {title}.",
    "The time is coming up to {time}. Here on Example Television, it's {title}.",
    "Coming up to {time} here on Example Television, and we hand you over now to {title}.",
    "It's almost {time}, and that means it's time for {title}.",
]
_CLOCK_VO = [
    "The time is coming up to {time}.",
    "With the time coming up to {time}, you're watching Example Television.",
    "It's coming up to {time} here on Example Television.",
]


def clock_vo_line(time_str: str, next_title: Optional[str] = None) -> str:
    """The line spoken over a junction CLOCK: the time it is coming up to (the
    programme's start, "HH:MM") and, when known, the programme it hands over to
    — "With the time coming up to half past nine, it's time for Roseanne."
    Different from the ident's line, which used to be spoken over the clock
    too, so a clock and an ident in one junction said the same thing twice."""
    spoken = natural_time_phrase(time_str) or time_str
    if next_title:
        return _brand(_pick(_CLOCK_VO_WITH_NEXT, chance=0.4).format(
            time=spoken, title=spoken_title(next_title)))
    return _brand(_pick(_CLOCK_VO, chance=0.5).format(time=spoken))


def ident_vo_line(next_title: Optional[str] = None, hour: Optional[int] = None) -> str:
    """The default line spoken over an ident clip — a plain station ID ("Now
    on <station>.") or, when the caller knows the programme it leads into, one
    that names it ("Now on <station>, it's Fawlty Towers.")."""
    station = station_identity.name()
    # The ident is the one moment a real announcer usually DID name the
    # station, so it gets a better chance than other lines — still gated.
    if next_title:
        return _pick(_IDENT_VO_WITH_NEXT, chance=0.6).format(
            station=station, title=spoken_title(next_title), greeting=_greeting(hour))
    return _pick(_IDENT_VO, chance=0.7).format(station=station, greeting=_greeting(hour))


_LINEUP_CLOSE = [
    " And that's the line-up on Example Television {part}.",
    " And that's the line-up {part}.",
    " And that's how {part} shapes up.",
    " That's all to come {part} — we hope you'll stay with us.",
    "",
]


def opening_line(first_title: Optional[str], later: List[Tuple[str, str]], hour: int, rng=random) -> str:
    """The first words of the day, over the first ident: the greeting, the
    station's name, what starts the day and what is worth staying for. `later`
    is (title, "HH:MM"), in the order they go out."""
    greeting = _greeting(hour)
    station = station_identity.name()
    line = rng.choice([f"{greeting}. This is {station}.", f"{greeting}, and welcome to {station}.",
                       f"{greeting}, you're watching {station}."])
    first = spoken_title(first_title)
    if first:
        line += " " + rng.choice([f"We start the day with {first}.", f"We begin in a moment with {first}.",
                                  f"First today, it's {first}."])
    for i, (title, at) in enumerate(later):
        evening = int(at.split(":")[0]) >= 18
        when = "tonight" if evening else "later today"
        t, at = spoken_title(title), natural_time_phrase(at)
        if i == 0:
            line += f" {when.capitalize()} at {at}, {t}."
        else:
            line += f" And {when} at {at}, {t}."
    return line


def evening_promo_lines(programmes: List[Tuple[str, str]], final: bool = False) -> List[str]:
    """Per-SLIDE narration for a multi-card evening line-up — one spoken line
    per programme (spoken while that programme's card is on screen), with the
    sign-off tacked onto the last. Same (title, "HH:MM") list as
    evening_promo_line; returns a list the same length as `programmes`."""
    lines: List[str] = []
    n = len(programmes)
    for i, (title, time_str) in enumerate(programmes):
        t = spoken_title(title)
        when = natural_time_phrase(time_str)
        if i == 0:
            line = f"{_pick(_roundup_open_pool(lineup_part(programmes)))} {t}, at {when}."
        elif i == n - 1 and final:
            line = random.choice([f"And rounding off, {t}, at {when}.",
                                  f"And finally, {t}, at {when}.",
                                  f"And to round things off, {t}, at {when}."])
        elif i == n - 1:
            # More programmes follow the ones on these cards, so nothing here
            # may sound like the end of the evening.
            line = random.choice([f"And at {when}, {t}.", f"Then {t}, at {when}.",
                                  f"Plus {t}, at {when}.", f"And {t}, at {when}."])
        else:
            line = random.choice([f"Followed by {t}, at {when}.", f"Then {t}, at {when}.",
                                  f"After that, {t}, at {when}.", f"At {when}, {t}."])
        if i == n - 1 and final:
            line += _pick(_LINEUP_CLOSE).format(part=lineup_part(programmes))
        lines.append(_brand(line))
    return lines
