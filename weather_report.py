"""Live weather for the on-air weather card and its spoken forecast.

The station already pulls Open-Meteo for the teletext weather page
(teletext_feeds.weather_rows) and for the Producer card's weather-map
IMAGE (producer._render_weather_map_image). Neither of those gives you the
numbers as VALUES, so a weather card could show a map but its text and its
voice-over had nothing real to say. This is that missing piece: one cached
fetch, returned as plain figures, plus an announcer's sentence built from them.

Deliberately its own module rather than more of teletext_feeds: the page
renderer wants teletext rows, the card wants tokens, and the announcer wants
prose. They share a fetch, not a format.

Cached for the same 15 minutes the other two use — the card can be built on a
junction's critical path, and nothing on that path may wait on the network for
long. On any failure every value is None and the caller falls back to saying
nothing about the weather, which is always better than saying something wrong.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Tuple, Any, Dict, List, Optional, Sequence

import requests

logger = logging.getLogger(__name__)

_URL = "https://api.open-meteo.com/v1/forecast"
_CACHE_SECONDS = 900
_TIMEOUT_SECONDS = 4          # each try; a dead feed takes several, 10 s in all
_GOOD_FOR = 3 * 3600          # a forecast this old is still worth showing
_cache: Dict[str, Any] = {"ts": 0.0, "data": None}
_fetching = threading.Lock()

# Open-Meteo reports WMO codes. teletext_feeds has its own SHOUTING map for the
# teletext page; an announcer needs a phrase that reads naturally mid-sentence.
_SPOKEN = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "cloudy",
    45: "foggy", 48: "foggy",
    51: "drizzly", 53: "drizzly", 55: "drizzly",
    56: "icy drizzle", 57: "icy drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain",
    66: "freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "showers", 81: "showers", 82: "heavy showers",
    85: "snow showers", 86: "snow showers",
    95: "thundery", 96: "thundery", 99: "thundery",
}


def spoken_condition(code: Optional[int]) -> str:
    if code is None:
        return "unsettled"
    return _SPOKEN.get(int(code), "unsettled")


def _location():
    """The same location the teletext weather page uses, so the card, the page
    and the voice never disagree about which town they're describing."""
    try:
        import teletext_config
        loc = teletext_config.load_teletext_config().get("weather_location") or {}
    except Exception:  # noqa: BLE001
        loc = {}
    # Only reached when no place has been chosen: the same one the settings begin with.
    return (loc.get("lat", 51.5072), loc.get("lon", -0.1276),
            (loc.get("name") or "London").title())


def summary(force: bool = False) -> Dict[str, Any]:
    """Today's and tomorrow's weather as plain figures.

    Shape (every value may be None if the feed failed):
        {"location": "Your Town",
         "now":      {"temp": 17, "condition": "cloudy", "wind": 12},
         "today":    {"high": 19, "low": 11, "condition": "showers", "rain": 40},
         "tomorrow": {"high": 21, "low": 12, "condition": "clear",   "rain": 10}}
    """
    # Whoever asks may be a break that is on air, so only the very first asker
    # waits for the feed. After that the forecast in hand is given at once and
    # renewed behind it: at 19:34 on 25 December 2026 the screen was blank for
    # ten seconds because the feed did not answer. A failure keeps the forecast
    # there is, for as long as it is still today's.
    now = time.time()
    data, age = _cache["data"], now - _cache["ts"]
    if force or data is None:
        with _fetching:
            _renew()
    elif age >= _CACHE_SECONDS and now - _cache.get("tried", 0.0) >= 60 and _fetching.acquire(blocking=False):
        _cache["tried"] = now

        def work() -> None:
            try:
                _renew()
            finally:
                _fetching.release()
        threading.Thread(target=work, name="weather-fetch", daemon=True).start()
    have = dict(_cache)         # one moment's copy: the renewal may land any time
    if have.get("good") and (now - have["ts"] > _GOOD_FOR
                             or time.localtime(now)[:3] != time.localtime(have["ts"])[:3]):
        return _nothing()
    return have["data"]


def _nothing() -> Dict[str, Any]:
    return {
        "location": _location()[2],
        "now": {"temp": None, "condition": None, "wind": None},
        "today": {"high": None, "low": None, "condition": None, "rain": None},
        "tomorrow": {"high": None, "low": None, "condition": None, "rain": None},
        "days": [],
    }


def _renew() -> None:
    """Ask the feed. The cache is replaced only by an answer, or when it is empty."""
    now = time.time()
    lat, lon, name = _location()
    out: Dict[str, Any] = {
        "location": name,
        "now": {"temp": None, "condition": None, "wind": None},
        "today": {"high": None, "low": None, "condition": None, "rain": None},
        "tomorrow": {"high": None, "low": None, "condition": None, "rain": None},
        "days": [],
    }
    try:
        resp = requests.get(_URL, params={
            "latitude": lat, "longitude": lon,
            "current": "temperature_2m,weather_code,wind_speed_10m",
            "daily": "temperature_2m_max,temperature_2m_min,weather_code,"
                     "precipitation_probability_max,wind_speed_10m_max",
            # Five days, because a five-day card is a card people expect and
            # the extra three cost nothing — same request, same cache.
            "timezone": "Europe/London", "forecast_days": 5,
            "wind_speed_unit": "mph",
        }, timeout=_TIMEOUT_SECONDS)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        if _cache.get("good"):
            logger.warning("Weather feed unavailable: %s — keeping the last forecast", e)
        else:
            logger.warning("Weather feed unavailable: %s — the card will omit it", e)
            _cache.update({"ts": now, "data": out, "good": False})
        return

    cur = data.get("current") or {}
    if cur.get("temperature_2m") is not None:
        out["now"]["temp"] = round(cur["temperature_2m"])
    out["now"]["condition"] = spoken_condition(cur.get("weather_code"))
    if cur.get("wind_speed_10m") is not None:
        out["now"]["wind"] = round(cur["wind_speed_10m"])

    daily = data.get("daily") or {}

    # The whole run, for a five-day card. today/tomorrow below stay exactly as
    # they were so every existing caller and token is untouched.
    def _day(i):
        def at(field):
            vals = daily.get(field) or []
            return vals[i] if i < len(vals) else None
        hi, lo = at("temperature_2m_max"), at("temperature_2m_min")
        wind = at("wind_speed_10m_max")
        return {
            "date": (daily.get("time") or [None] * (i + 1))[i] if i < len(daily.get("time") or []) else None,
            "high": round(hi) if hi is not None else None,
            "low": round(lo) if lo is not None else None,
            "rain": round(at("precipitation_probability_max")) if at("precipitation_probability_max") is not None else None,
            "wind": round(wind) if wind is not None else None,
            "condition": spoken_condition(at("weather_code")),
            "code": at("weather_code"),
        }

    out["days"] = [_day(i) for i in range(len(daily.get("time") or []))]
    for i, key in ((0, "today"), (1, "tomorrow")):
        def at(field):
            vals = daily.get(field) or []
            return vals[i] if i < len(vals) else None
        hi, lo = at("temperature_2m_max"), at("temperature_2m_min")
        rain, code = at("precipitation_probability_max"), at("weather_code")
        out[key]["high"] = round(hi) if hi is not None else None
        out[key]["low"] = round(lo) if lo is not None else None
        out[key]["rain"] = round(rain) if rain is not None else None
        out[key]["condition"] = spoken_condition(code)
        # _severe_note reads these. Without them the "warning" part of every
        # line was silently empty — thunder or a gale in the forecast and
        # nothing said about it.
        out[key]["code"] = code
        wind = at("wind_speed_10m_max")
        out[key]["wind"] = round(wind) if wind is not None else None

    _cache.update({"ts": now, "data": out, "good": True})


# ---------------------------------------------------------------------------
# The OUTLOOK card's range (2026-12-03). The same card can show a short look —
# now and later today, or today and tonight — or a three or five day outlook.
# The range is chosen once per airing (choose_outlook_range, from the options
# set on the outlook design in Producer) and then both the card's rows
# (tokens) and the announcer's words (spoken_five_day) follow it, so what is
# on screen and what is said always agree.
# ---------------------------------------------------------------------------
OUTLOOK_RANGES = {
    "now": "Now & later today",
    "today_tonight": "Today & tonight",
    "three": "Three days",
    "five": "Five days",
}
_OUTLOOK_HEADINGS = {
    "now": "THE WEATHER NOW",
    "today_tonight": "TODAY & TONIGHT",
    "three": "THE NEXT FEW DAYS",
    "five": "THE OUTLOOK",
}
_OUTLOOK = {"range": "five"}


def set_outlook_range(r: str) -> str:
    _OUTLOOK["range"] = r if r in OUTLOOK_RANGES else "five"
    return _OUTLOOK["range"]


def choose_outlook_range(options: Optional[dict] = None) -> str:
    """Pick this airing's range from the design's options:
    {"ranges": [...ticked...], "mode": "vary" | "fixed"}. Nothing set is the
    classic five-day outlook, so an untouched design behaves as before."""
    opts = options or {}
    ranges = [r for r in (opts.get("ranges") or []) if r in OUTLOOK_RANGES] or ["five"]
    r = random.choice(ranges) if str(opts.get("mode") or "vary") == "vary" else ranges[0]
    return set_outlook_range(r)


_PERIOD_CACHE: Dict[str, Any] = {}


def _period(when: str):
    """(temperature, weather code) for the home town at a named part of the
    day ("afternoon", "evening", "night", ...), cached for 15 minutes."""
    import time as _t
    hit = _PERIOD_CACHE.get(when)
    # A miss is asked again after a minute: the fetch may have landed since.
    if hit and _t.time() - hit[0] < (_CACHE_SECONDS if hit[1][0] is not None else 60):
        return hit[1]
    val = (None, None)
    try:
        import teletext_config
        import teletext_feeds
        loc = teletext_config.load_teletext_config().get("weather_location") or {}
        city = {"name": "HOME", "lat": loc.get("lat"), "lon": loc.get("lon")}
        d = (teletext_feeds._fetch_map_at_hour([city], when) or {}).get("HOME") or {}
        t = d.get("temperature_2m")
        val = (round(t) if t is not None else None, d.get("weather_code"))
    except Exception:  # noqa: BLE001
        pass
    _PERIOD_CACHE[when] = (_t.time(), val)
    return val


def _later_today() -> Optional[Tuple[str, str]]:
    from datetime import datetime as _dt
    h = _dt.now().hour
    if h < 12:
        return ("This afternoon", "afternoon")
    if h < 17:
        return ("This evening", "evening")
    return None


def outlook_rows(range_: Optional[str] = None) -> List[Dict[str, Any]]:
    """The outlook card's rows for a range, in five_day_lines' shape."""
    r = range_ or _OUTLOOK["range"]
    if r in ("five", "three"):
        return five_day_lines()[: (5 if r == "five" else 3)]
    s = summary()
    rows: List[Dict[str, Any]] = []
    if r == "now":
        rows.append({"label": "Now", "condition": s["now"]["condition"],
                     "high": s["now"]["temp"], "low": None, "rain": None})
        later = _later_today()
        if later:
            t, code = _period(later[1])
            rows.append({"label": later[0], "condition": spoken_condition(code) if code is not None
                         else s["today"].get("condition"), "high": t, "low": None, "rain": None})
        t, code = _period("night")
        rows.append({"label": "Tonight", "condition": spoken_condition(code) if code is not None else "",
                     "high": None, "low": t, "rain": None})
    else:   # today_tonight
        rows.append({"label": "Today", "condition": s["today"].get("condition"),
                     "high": s["today"].get("high"), "low": None, "rain": s["today"].get("rain")})
        t, code = _period("night")
        rows.append({"label": "Tonight", "condition": spoken_condition(code) if code is not None else "",
                     "high": None, "low": t if t is not None else s["today"].get("low"), "rain": None})
        rows.append({"label": "Tomorrow", "condition": s["tomorrow"].get("condition"),
                     "high": s["tomorrow"].get("high"), "low": s["tomorrow"].get("low"),
                     "rain": s["tomorrow"].get("rain")})
    return rows


def spoken_outlook_short(range_: str) -> str:
    """The announcer's words for the short ranges, matching outlook_rows."""
    s = summary()
    where = s.get("location") or "the region"
    rows = outlook_rows(range_)
    sents: List[str] = []
    if range_ == "now":
        now = rows[0]
        if now.get("high") is not None:
            sents.append(_pick("short_now_open", [
                f"Right now in {where} it's {now['high']} degrees" + (f", and {now['condition']}" if now.get("condition") else ""),
                f"A quick look at the weather: it's {now['high']} degrees in {where} at the moment",
                f"The weather in {where} just now: {now['high']} degrees" + (f", {now['condition']}" if now.get("condition") else ""),
            ]))
        for row in rows[1:]:
            temp = row.get("high") if row.get("high") is not None else row.get("low")
            cond = row.get("condition") or ""
            if row["label"] == "Tonight":
                if temp is not None:
                    sents.append(_pick("short_tonight", [
                        f"Tonight, {cond}, with a low of {temp}" if cond else f"Tonight, a low of {temp}",
                        f"Overnight it falls to around {temp} degrees",
                        f"Tonight, temperatures dropping to {temp}"]))
            elif temp is not None:
                sents.append(f"{row['label']}, {cond}, around {temp} degrees" if cond
                             else f"{row['label']}, around {temp} degrees")
    else:
        today, tonight, tomorrow = (rows + [{}, {}, {}])[:3]
        sents.append(_pick("short_tt_open", [
            f"Here's today and tonight for {where}",
            f"The weather for {where}, today and tonight",
            f"A look at today and tonight in {where}"]))
        if today.get("high") is not None:
            sents.append(f"Today, {today['condition']}, with a high of {today['high']}"
                         if today.get("condition") else f"Today, a high of {today['high']}")
        if tonight.get("low") is not None:
            sents.append(f"Tonight, {tonight['condition']}, falling to {tonight['low']}"
                         if tonight.get("condition") else f"Tonight, falling to {tonight['low']}")
        if tomorrow.get("high") is not None:
            sents.append(_pick("short_tt_tomorrow", [
                f"And tomorrow, {tomorrow.get('condition') or 'mixed'}, reaching {tomorrow['high']}",
                f"Tomorrow looks {tomorrow.get('condition') or 'mixed'}, with a high of {tomorrow['high']}"]))
    return " ".join(_sentence(x) for x in sents if x).strip()


def tokens() -> Dict[str, str]:
    """Weather values as Producer card text tokens. Missing figures come back
    as "" so a template that references one renders blank rather than "None"."""
    s = summary()
    def fmt(v, suffix=""):
        return "" if v is None else f"{v}{suffix}"
    out = {
        "weather_location": s["location"],
        "weather_now": fmt(s["now"]["temp"], "°C"),
        "weather_condition": s["now"]["condition"] or "",
        "weather_wind": fmt(s["now"]["wind"], " mph"),
        "weather_high": fmt(s["today"]["high"], "°C"),
        "weather_low": fmt(s["today"]["low"], "°C"),
        "weather_rain": fmt(s["today"]["rain"], "%"),
        "weather_tomorrow_high": fmt(s["tomorrow"]["high"], "°C"),
        "weather_tomorrow_low": fmt(s["tomorrow"]["low"], "°C"),
        "weather_tomorrow_rain": fmt(s["tomorrow"]["rain"], "%"),
        "weather_tomorrow_condition": s["tomorrow"]["condition"] or "",
    }
    # Five-day rows as {day1_label} … {day5_rain}, so an outlook card is laid
    # out with ordinary text elements rather than needing its own renderer.
    # Rows follow the outlook range chosen for this airing; rows the range
    # does not use come back blank, so a five-row design shows two or three.
    rows = outlook_rows()
    out["outlook_heading"] = _OUTLOOK_HEADINGS.get(_OUTLOOK["range"], "THE OUTLOOK")
    for i in range(1, 6):
        for f in ("label", "cond", "high", "low", "rain", "wind"):
            out[f"day{i}_{f}"] = ""
    for i, row in enumerate(rows[:5], start=1):
        out[f"day{i}_label"] = row.get("label") or ""
        out[f"day{i}_cond"] = row.get("condition") or ""
        out[f"day{i}_high"] = fmt(row.get("high"), "°")
        out[f"day{i}_low"] = fmt(row.get("low"), "°")
        out[f"day{i}_rain"] = fmt(row.get("rain"), "%")
        out[f"day{i}_wind"] = fmt(row.get("wind"), " mph")
    return out


# What a spoken forecast may mention. The default is everything the old line
# already said, so an existing caller is unchanged; a sequence step can narrow
# it — "just the temperatures", "temperatures and wind" — which is the point.
SPOKEN_PARTS = ("condition", "temperature", "rain", "wind", "warning")


def _sentence(x: str) -> str:
    """One finished sentence: capital first letter, a full stop at the end.
    The forecast is spoken as two or three short sentences rather than one
    long chain of commas, which ran on and sounded stitched together
    (2026-12-03). The full stops also give the fragment voice its natural
    falling end and a breath before the next sentence."""
    x = (x or "").strip().rstrip(",")
    if not x:
        return ""
    x = x[0].upper() + x[1:]
    return x if x[-1] in ".!?" else x + "."


_SEVERE_SENTENCE = {
    "with a risk of thunderstorms": "There's a risk of thunderstorms",
    "with heavy snow possible": "Heavy snow is possible",
    "with heavy rain at times": "There'll be heavy rain at times",
    "and ice is possible": "Watch out for ice",
    "and it will be very windy": "It'll be very windy, too",
}


def _day_word(label: str) -> str:
    """"by Monday" keeps its capital; "by tomorrow"/"by today" do not."""
    return label.lower() if label.lower() in ("today", "tomorrow", "tonight") else label


def _severe_note(day: Dict[str, Any]) -> str:
    """A plain caution derived from the forecast code, or "".

    Not a Met Office warning: this feed does not carry official warnings, and
    inventing an authoritative-sounding one would be worse than saying nothing.
    It is the announcer noticing what the forecast itself says — thunder,
    heavy snow, a gale — in the words a continuity announcer would use."""
    code = day.get("code")
    try:
        code = int(code)
    except (TypeError, ValueError):
        return ""
    if code in (95, 96, 99):
        return "with a risk of thunderstorms"
    if code in (75, 86):
        return "with heavy snow possible"
    if code in (65, 82):
        return "with heavy rain at times"
    if code in (67, 66, 56, 57):
        return "and ice is possible"
    wind = day.get("wind")
    if wind is not None and wind >= 40:
        return "and it will be very windy"
    return ""


def five_day_lines() -> List[Dict[str, Any]]:
    """The five-day run as rows a card can lay out: day name plus figures."""
    import datetime as _dt
    out = []
    for i, d in enumerate(summary().get("days") or []):
        label = "Today" if i == 0 else ("Tomorrow" if i == 1 else "")
        if not label and d.get("date"):
            try:
                label = _dt.date.fromisoformat(d["date"]).strftime("%A")
            except (TypeError, ValueError):
                label = ""
        out.append({**d, "label": label or f"Day {i + 1}"})
    return out


# The broad families a forecaster talks in. Five days read out one by one is a
# list; five days described as "showers early on, brighter later" is a
# forecast, and the difference is grouping the conditions into kinds coarse
# enough to have a trend at all.
_WEATHER_FAMILY = {
    "clear": "fine", "mostly clear": "fine", "partly cloudy": "fine",
    "cloudy": "cloudy", "foggy": "murky",
    "drizzly": "damp", "icy drizzle": "damp",
    "light rain": "wet", "rain": "wet", "heavy rain": "wet",
    "freezing rain": "wintry", "light snow": "wintry", "snow": "wintry",
    "heavy snow": "wintry", "snow grains": "wintry", "snow showers": "wintry",
    "showers": "showery", "heavy showers": "showery", "thundery": "thundery",
}
# How each family is described when it OPENS a spell, and when it ends one.
_FAMILY_PHRASE = {
    "fine": ("fine and bright", "brightening up"),
    "cloudy": ("rather cloudy", "clouding over"),
    "murky": ("misty and murky", "turning murky"),
    "damp": ("damp and drizzly", "turning damp"),
    "wet": ("wet", "turning wet"),
    "showery": ("showery", "turning showery"),
    "wintry": ("cold with wintry showers", "turning wintry"),
    "thundery": ("thundery", "turning thundery"),
    "unsettled": ("unsettled", "turning unsettled"),
}


# Variety. An announcer who opens every forecast with the same eleven words is
# noticed by the second junction — reported 2026-11-16 ("it's the same line
# every time"). Each part of a line now picks from several phrasings, and never
# the one that slot used last time, so back-to-back junctions can't repeat
# themselves. Only the WORDING varies: every phrasing is built from the same
# figures, so nothing a viewer is told depends on which one came up. The primer
# stores the text it picked (see direct_playout._prime_weather_async), so what
# was synthesised is still exactly what is spoken.
_LAST_PICK: Dict[str, str] = {}


def _pick(slot: str, options: Sequence[str]) -> str:
    opts = [o for o in options if o]
    if not opts:
        return ""
    fresh = [o for o in opts if o != _LAST_PICK.get(slot)] or opts
    choice = random.choice(fresh)
    _LAST_PICK[slot] = choice
    return choice


# The condition words in two grammatical shapes, so a phrasing can say "it's
# cloudy" or "with plenty of cloud" without producing "with cloudy". Night-safe
# on purpose: none of these promises sunshine at ten o'clock at night.
_CONDITION_ADJ = {
    "light rain": "damp", "rain": "wet", "heavy rain": "very wet",
    "freezing rain": "icy", "icy drizzle": "icy", "light snow": "snowy",
    "snow": "snowy", "heavy snow": "very snowy", "snow grains": "snowy",
    "showers": "showery", "heavy showers": "showery", "snow showers": "wintry",
}
_CONDITION_NOUN = {
    "clear": "clear skies", "mostly clear": "mostly clear skies",
    "partly cloudy": "some broken cloud", "cloudy": "plenty of cloud",
    "foggy": "fog about", "drizzly": "some drizzle", "icy drizzle": "icy drizzle",
    "light rain": "some light rain", "rain": "rain", "heavy rain": "heavy rain",
    "freezing rain": "freezing rain", "light snow": "a little snow", "snow": "snow",
    "heavy snow": "heavy snow", "snow grains": "a little snow",
    "showers": "a few showers", "heavy showers": "some heavy showers",
    "snow showers": "snow showers", "thundery": "thunder about",
    "unsettled": "mixed weather",
}


def _today_opening(where: str, temp: int, cond: Optional[str]) -> str:
    adj = _CONDITION_ADJ.get(cond, cond) if cond else ""
    noun = _CONDITION_NOUN.get(cond, "") if cond else ""
    with_noun = f", with {noun}" if noun else ""
    options = [
        f"It's currently {temp} degrees in {where}" + (f" and {adj}" if adj else ""),
        f"Right now in {where} it's {temp} degrees{with_noun}",
        f"A quick look at the weather: {temp} degrees in {where} at the moment{with_noun}",
        f"The temperature in {where} just now is {temp} degrees{with_noun}",
    ]
    if adj:
        options.append(f"In {where} at the moment it's {adj} and {temp} degrees")
    if noun:
        options.append(f"Here's the weather. {where} has {noun} at the moment, "
                       f"and it's {temp} degrees")
    return _pick("today_open", options)


def _family(condition: Optional[str]) -> str:
    return _WEATHER_FAMILY.get((condition or "").strip().lower(), "unsettled")


def spoken_five_day() -> str:
    """The outlook card's spoken line, for whichever range this airing has."""
    r = _OUTLOOK["range"]
    if r in ("now", "today_tonight"):
        return spoken_outlook_short(r)
    return _spoken_days(5 if r == "five" else 3)


def _spoken_days(days: int = 5) -> str:
    """The week ahead as a forecaster would describe it, not as a list.

    Reading five days out one at a time — "Today, drizzly, 23 degrees,
    Tomorrow, cloudy, 21 degrees, Friday…" — is what the figures say but not
    what a forecast sounds like, and by the third day nobody is listening.
    This looks for the SHAPE instead: what it's like early on, whether it
    changes, and where the temperature is going.

    Falls back to naming the days only when there is genuinely nothing to
    summarise, and returns "" when the feed gave us nothing at all — every
    caller already treats an empty line as "say nothing"."""
    rows = [r for r in five_day_lines()[:days] if r.get("high") is not None]
    if not rows:
        return ""
    where = summary().get("location") or "the region"

    # Group consecutive days sharing a family, so "damp damp cloudy fine fine"
    # becomes three spells rather than five readings.
    spells: List[Dict[str, Any]] = []
    for r in rows:
        fam = _family(r.get("condition"))
        if spells and spells[-1]["family"] == fam:
            spells[-1]["rows"].append(r)
        else:
            spells.append({"family": fam, "rows": [r]})

    def when(spell) -> str:
        """When a spell starts, in the words a forecast uses."""
        first = spell["rows"][0]
        i = rows.index(first)
        if i == 0:
            return "to start with"
        if i == 1:
            return "by tomorrow"
        return f"by {_day_word(first['label'])}" if first.get("label") else "later on"

    opening = _FAMILY_PHRASE.get(spells[0]["family"], _FAMILY_PHRASE["unsettled"])[0]
    if len(spells) == 1:
        shape = f"staying {opening} right through"
    elif len(spells) == 2:
        turn = _FAMILY_PHRASE.get(spells[1]["family"], _FAMILY_PHRASE["unsettled"])[1]
        shape = f"{opening} to start with, {turn} {when(spells[1])}"
    elif spells[0]["family"] == spells[-1]["family"]:
        # Starts and ends the same way with something else in between —
        # "damp at first… turning damp" is what the naive version said, which
        # is both clumsy and slightly untrue. It came BACK.
        #
        # The middle is named from the data rather than called "brighter": a
        # spell that is in fact WETTER than either end would otherwise be
        # announced as an improvement, which is the one thing a forecast may
        # not get wrong.
        middle = _FAMILY_PHRASE.get(spells[1]["family"], _FAMILY_PHRASE["unsettled"])[1]
        shape = (f"{opening} at first, {middle} {when(spells[1])}, "
                 f"then back to it {when(spells[-1])}")
    else:
        # More than one change: name the first, the last, and note the middle
        # is mixed rather than reciting every swing.
        turn = _FAMILY_PHRASE.get(spells[-1]["family"], _FAMILY_PHRASE["unsettled"])[1]
        shape = f"{opening} at first, then rather mixed, {turn} {when(spells[-1])}"

    highs = [r["high"] for r in rows if r.get("high") is not None]
    temps = ""
    if highs:
        lo, hi = min(highs), max(highs)
        if hi - lo <= 1:
            temps = _pick("outlook_temps_steady", [
                f" Temperatures stay steady, around {hi} degrees.",
                f" Expect highs of around {hi} degrees each day."])
        elif highs[-1] > highs[0]:
            temps = _pick("outlook_temps_up", [
                f" Temperatures climb from {highs[0]} to {hi} degrees.",
                f" It's warming up, from {highs[0]} to {hi} degrees.",
                f" Highs rise to {hi} degrees."])
        elif highs[-1] < highs[0]:
            temps = _pick("outlook_temps_down", [
                f" Temperatures slip from {highs[0]} to {highs[-1]} degrees.",
                f" It's turning cooler, with highs dropping from {highs[0]} to {highs[-1]} degrees.",
                f" Highs fall back to {highs[-1]} degrees."])
        else:
            temps = _pick("outlook_temps_mixed", [
                f" Temperatures are between {lo} and {hi} degrees.",
                f" Highs will be between {lo} and {hi} degrees."])

    wettest = max(rows, key=lambda r: r.get("rain") or 0)
    note = ""
    if (wettest.get("rain") or 0) >= 60 and wettest.get("label"):
        label = wettest["label"]
        note = _pick("outlook_note", [
            f" The wettest day looks like {_day_word(label)}.",
            f" {label} looks the wettest day.",
            f" Watch out for {_day_word(label)}, which looks the wettest."])

    # No leading "And": since 2026-11-16 the outlook usually airs on its own
    # (see direct_playout._apply_weather_rotation), and "And the outlook…"
    # opening a junction sounds like the first half went missing.
    opening = _pick("outlook_open", [
        f"The outlook for {where} over the next few days: {shape}.",
        f"Looking ahead for {where}, {shape}.",
        f"Now the outlook. Over the next few days it's {shape}.",
        f"Here's the outlook for the next few days: {shape}.",
    ]) + temps
    return f"{opening}{note}".strip()


def spoken_forecast(when: str = "today", parts: Optional[Sequence[str]] = None) -> str:
    """An announcer's line about the weather, or "" if the feed gave us nothing.

    Built from the figures rather than written by the LLM, deliberately: this
    can be spoken at a junction, and a forecast is the one piece of continuity
    where being wrong is worse than being plain. Temperatures are written as
    digits — the TTS reads "19" correctly, and spelling them out fought the
    "never say digits" rule the continuity prompt uses for TIMES.

    Asking for `parts` by name makes this a FOLLOW-ON line — one card in a
    weather run rather than the whole forecast — and it opens differently
    because of it. The map card asks for condition/wind/warning, and it used to
    open on the same "It's currently 19 degrees in Southampton and cloudy" the
    card before it had just said, then diverge halfway through: an announcer
    reading the same first sentence twice. Reported 2026-08-13. A follow-on sets
    the scene over the map instead and leaves the figures to the card that owns
    them.
    """
    follow_on = parts is not None
    want = set(parts) if parts else set(SPOKEN_PARTS)
    s = summary()
    day = s.get("tomorrow" if when == "tomorrow" else "today") or {}
    if day.get("high") is None and s["now"]["temp"] is None:
        return ""

    where = s.get("location") or "the region"
    sents = []
    if when == "tomorrow":
        cond = day.get("condition")
        options = [f"Tomorrow across {where}" + (f", {cond}" if cond else "")]
        if cond:
            options += [f"For tomorrow in {where}, {cond}",
                        f"Looking at tomorrow, {where} can expect "
                        f"{_CONDITION_NOUN.get(cond, cond)}"]
        sents.append(_pick("tomorrow_open", options))
    elif follow_on:
        lead = random.choice([
            f"Across {where}",
            f"The picture across {where}",
            f"Here's how it looks across {where}",
            f"Around {where} today",
        ])
        if "condition" in want and day.get("condition"):
            lead += f", {day['condition']}"
        sents.append(lead)
    else:
        if s["now"]["temp"] is not None:
            sents.append(_today_opening(where, s["now"]["temp"], s["now"]["condition"]))
        elif day.get("condition"):
            sents.append(f"{where} today, {day['condition']}")

    is_tom = when == "tomorrow"
    if "temperature" in want and day.get("high") is not None and day.get("low") is not None:
        hi, lo = day["high"], day["low"]
        sents.append(_pick("temps", [
            f"{'Tomorrow' if is_tom else 'Today'}'s high is {hi}, with a low of {lo}",
            f"Expect highs of {hi} and lows of {lo}",
            f"Temperatures {'tomorrow' if is_tom else 'today'} range from {lo} to {hi} degrees",
            f"The top temperature is {hi}, falling to {lo} overnight"]))
    elif "temperature" in want and day.get("high") is not None:
        sents.append(f"The high is {day['high']} degrees")

    if "rain" in want and day.get("rain") is not None:
        r = day["rain"]
        if r >= 90:
            sents.append(_pick("rain_high", [
                "Rain looks almost certain, so keep an umbrella handy",
                f"There's a {r} percent chance of rain, so don't forget the umbrella",
                "Rain is all but certain"]))
        elif r >= 60:
            sents.append(_pick("rain_high", [
                f"There's a good chance of rain, around {r} percent",
                f"Rain is likely, with a {r} percent chance",
                "Rain is likely at times"]))
        elif r >= 25:
            sents.append(_pick("rain_mid", [
                f"There's a {r} percent chance of rain",
                "There may be a shower or two",
                f"There's some chance of rain, about {r} percent"]))
        else:
            sents.append(_pick("rain_low", [
                "It should stay mostly dry", "There's little chance of rain",
                "It should stay largely dry"]))

    # Wind only when notable in the default line; always when asked for.
    wind_now = s["now"].get("wind")
    if "wind" in want and when != "tomorrow" and wind_now is not None:
        if parts or wind_now >= 15:
            if wind_now < 8:
                options = ["There's only a light breeze",
                           f"Winds are light, around {wind_now} miles an hour"]
            elif wind_now < 25:
                options = [f"Winds are around {wind_now} miles an hour",
                           f"There's a breeze of about {wind_now} miles an hour"]
            else:
                options = [f"Winds are around {wind_now} miles an hour",
                           f"It's quite blustery, with winds of {wind_now} miles an hour",
                           f"There's a strong wind of around {wind_now} miles an hour"]
            sents.append(_pick("wind", options))

    if "warning" in want:
        note = _severe_note(day)
        if note:
            sents.append(_SEVERE_SENTENCE.get(note, note))

    sents = [_sentence(x) for x in sents if x]
    return " ".join(sents).strip()


# ---------------------------------------------------------------------------
# The weather MAP's own line: the region, described from the towns on the map.
#
# The map card used to be spoken over with the home town's forecast ("Across
# London, cloudy…"), which is a strange thing to say over a map of a whole
# franchise area. This reads the same pins the map draws (teletext_config's
# weather_map, so the words and the picture are the same towns) and says what a
# regional forecaster would: what it's like across the area, where's warmest
# and coolest, where's wet or windy. The area's spoken name is the map's
# "region" ("the South and South East"); unset, it is "the region".
# ---------------------------------------------------------------------------
_REGION_CACHE: Dict[str, Any] = {"ts": 0.0, "key": None, "data": {}}

_WET_FAMILIES = {"wet", "showery", "damp", "thundery", "wintry"}
_WET_WORD = {"wet": "rain", "showery": "showers", "damp": "drizzle",
             "thundery": "thunder", "wintry": "wintry showers"}
# (by day, by night) — "fine and bright" is not something to say at 10pm.
_MAP_SKY = {
    "fine": ("fine and bright", "clear and dry"),
    "cloudy": ("rather cloudy", "rather cloudy"),
    "murky": ("misty and murky", "misty and murky"),
    "damp": ("damp and drizzly", "damp and drizzly"),
    "wet": ("wet", "wet"),
    "showery": ("showery", "showery"),
    "wintry": ("cold and wintry", "cold and wintry"),
    "thundery": ("thundery", "thundery"),
    "unsettled": ("unsettled", "unsettled"),
}


# Roughly when it's light in southern England, by month (local clock hours,
# first light hour, hour it's dark by). Good enough to stop "fine and bright"
# being said over a November map at five o'clock.
_DAYLIGHT = {1: (8, 16), 2: (7, 17), 3: (6, 18), 4: (6, 20), 5: (5, 21), 6: (5, 21),
             7: (5, 21), 8: (6, 20), 9: (7, 19), 10: (7, 18), 11: (7, 16), 12: (8, 16)}


def _regional_conditions():
    """(region name, pins, {pin name: current conditions}) for the map."""
    import teletext_config
    import teletext_feeds
    wmap = teletext_config.load_teletext_config().get("weather_map") or {}
    cities = [c for c in (wmap.get("cities") or [])
              if c.get("name") and c.get("lat") is not None and c.get("lon") is not None]
    region = str(wmap.get("region") or "").strip()
    key = repr([(c["name"], c["lat"], c["lon"]) for c in cities])
    now = time.time()
    if (_REGION_CACHE["key"] == key
            and now - _REGION_CACHE["ts"] < (_CACHE_SECONDS if _REGION_CACHE["data"] else 60)):
        return region, cities, _REGION_CACHE["data"]
    data = teletext_feeds._fetch_map_temperatures(cities) if cities else {}
    _REGION_CACHE.update({"ts": now, "key": key, "data": data})
    return region, cities, data


def spoken_map() -> str:
    """The line spoken over the regional weather map, or the old home-town
    follow-on line when the map's towns can't be read."""
    try:
        region, cities, conds = _regional_conditions()
    except Exception:  # noqa: BLE001 — a missing map is a plainer line, not none
        logger.exception("Weather: could not read the regional map's towns")
        region, cities, conds = "", [], {}
    readings = []
    for c in cities:
        cur = conds.get(c["name"]) or {}
        t = cur.get("temperature_2m")
        if t is None:
            continue
        readings.append({"town": str(c["name"]).title(), "temp": round(t),
                         "family": _family(spoken_condition(cur.get("weather_code"))),
                         "wind": cur.get("wind_speed_10m")})
    if len(readings) < 3:
        return spoken_forecast("today", ["condition", "wind", "warning"])

    where = region or "the region"
    lt = time.localtime()
    rise, dusk = _DAYLIGHT.get(lt.tm_mon, (7, 18))
    night = lt.tm_hour >= dusk or lt.tm_hour < rise

    def sky_of(fam: str) -> str:
        return _MAP_SKY.get(fam, _MAP_SKY["unsettled"])[1 if night else 0]

    fams = [r["family"] for r in readings]
    top = max(sorted(set(fams)), key=fams.count)
    wet = [r for r in readings if r["family"] in _WET_FAMILIES]
    bits = []
    if fams.count(top) / len(fams) >= 0.75:
        sky = sky_of(top)
        bits.append(_pick("map_open", [
            f"Across {where}, {sky} for most of us",
            f"Here's the picture across {where}: {sky} pretty much everywhere",
            f"Taking a look around {where}, generally {sky}",
            f"On the map, {sky} across {where}",
        ]))
    elif wet and len(wet) < len(readings):
        dry = [f for f in fams if f not in _WET_FAMILIES]
        dry_sky = sky_of(max(sorted(set(dry)), key=dry.count))
        towns = " and ".join(r["town"] for r in wet[:2])
        word = _WET_WORD.get(wet[0]["family"], "rain")
        bits.append(_pick("map_open", [
            f"Across {where}, mostly {dry_sky}, but with {word} around {towns}",
            f"Here's the picture across {where}: {dry_sky} in most places, "
            f"with {word} near {towns}",
            f"Taking a look around {where}, {dry_sky} for many of us, "
            f"though {towns} {'has' if len(wet[:2]) == 1 else 'have'} {word}",
        ]))
    else:
        # No single kind of weather dominates. Name the two commonest rather
        # than just calling it "mixed", which tells the viewer nothing.
        ranked = sorted(set(fams), key=lambda f: (-fams.count(f), f))
        first, second = sky_of(ranked[0]), sky_of(ranked[1])
        if first == second:
            phrase = f"{first} for most of us"
        else:
            phrase = f"{first} in places, {second} elsewhere"
        bits.append(_pick("map_open", [
            f"Across {where}, {phrase}",
            f"A mixed picture across {where}: {phrase}",
            f"Taking a look around {where}, {phrase}",
        ]))

    warm = max(readings, key=lambda r: r["temp"])
    cold = min(readings, key=lambda r: r["temp"])
    if warm["temp"] - cold["temp"] <= 1:
        bits.append(_pick("map_temps", [
            f"Temperatures are around {warm['temp']} degrees everywhere",
            f"It's a fairly even {warm['temp']} degrees across the area"]))
    else:
        bits.append(_pick("map_temps", [
            f"Temperatures range from {cold['temp']} in {cold['town']} "
            f"to {warm['temp']} in {warm['town']}",
            f"{warm['town']} is the warmest at {warm['temp']} degrees, "
            f"and {cold['town']} the coolest at {cold['temp']}",
            f"It's between {cold['temp']} and {warm['temp']} degrees, "
            f"warmest in {warm['town']}"]))

    # The map feed reports wind in km/h (no unit asked for); spoken in mph
    # like every other line.
    windy = [r for r in readings if r.get("wind") is not None]
    if windy:
        w = max(windy, key=lambda r: r["wind"])
        mph = round(w["wind"] * 0.621)
        if mph >= 30:
            bits.append(f"It's windy around {w['town']}, at {mph} miles an hour")
        elif mph >= 20:
            bits.append(_pick("map_wind", [f"It's breezy around {w['town']}",
                                           f"There's a fresh breeze near {w['town']}"]))
    try:
        note = _severe_note(summary().get("today") or {})
    except Exception:  # noqa: BLE001
        note = ""
    if note:
        bits.append(_SEVERE_SENTENCE.get(note, note))
    return " ".join(_sentence(b) for b in bits if b).strip()
