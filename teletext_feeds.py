"""Headlines and weather for the teletext pages.

Headlines: any RSS feeds a section names (teletext_sections.py), no keys
needed. Weather: Open-Meteo (free, no key) for a place of the channel's own
choosing, and for the towns on its map. Both are kept in memory for a while:
the viewer asks for its page every few seconds to keep the clock right, and
that must not become a storm of requests.
"""

from __future__ import annotations

import html
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET

from typing import Any, Dict, List, Optional

import requests

import teletext_config

logger = logging.getLogger(__name__)

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"

_NEWS_CACHE_SECONDS = 600     # 10 min — headlines don't need to be more current
_WEATHER_CACHE_SECONDS = 900  # 15 min
_ARTICLE_CACHE_SECONDS = 1800  # 30 min — full story bodies change rarely

# Stories cached as {title, description, source, link} dicts; index/story rows
# are built per-call from the cached items (cheap — pure string work). The full
# story BODY is fetched separately and lazily (only when a story page is
# actually viewed) from the item's link, and cached per-URL.
_ARTICLE_MAX_CHARS = 2600      # cap a fetched body so one story can't run to dozens of pages
_news_cache: Dict[str, Any] = {}                # feeds and what to leave out -> (time, stories)
_forecasts: Dict[Any, Any] = {}                 # (lat, lon) -> (time, forecast)
_article_cache: Dict[str, Dict[str, Any]] = {}  # link -> {ts, paras}

# Boilerplate that leaks in when scraping <p> tags from a news page — nav,
# cookie/consent lines, share prompts, photo credits, footers. Dropped so the
# story body reads as the story, not the furniture around it.
_BOILERPLATE = (
    "skip to content", "bbc homepage", "accessibility help", "sign up", "newsletter",
    "follow us", "follow bbc", "related topics", "more on this story", "copyright",
    "getty images", "this video can", "advertisement", "cookies", "privacy policy",
    "all rights reserved", "share this", "read more", "sign in", "your account",
)

# WMO weather codes (the standard Open-Meteo reports in) -> plain text.
_WMO_TEXT = {
    0: "CLEAR SKY", 1: "MAINLY CLEAR", 2: "PARTLY CLOUDY", 3: "OVERCAST",
    45: "FOG", 48: "FOG",
    51: "LIGHT DRIZZLE", 53: "DRIZZLE", 55: "HEAVY DRIZZLE",
    61: "LIGHT RAIN", 63: "RAIN", 65: "HEAVY RAIN",
    71: "LIGHT SNOW", 73: "SNOW", 75: "HEAVY SNOW",
    80: "RAIN SHOWERS", 81: "RAIN SHOWERS", 82: "VIOLENT SHOWERS",
    85: "SNOW SHOWERS", 86: "SNOW SHOWERS",
    95: "THUNDERSTORM", 96: "THUNDERSTORM", 99: "SEVERE THUNDERSTORM",
}
# Short colour cue per condition, for the map's temperature numbers.
_WMO_COLOR = {
    0: "yellow", 1: "yellow", 2: "white", 3: "white",
    45: "cyan", 48: "cyan",
    51: "cyan", 53: "cyan", 55: "cyan",
    61: "blue", 63: "blue", 65: "blue",
    71: "magenta", 73: "magenta", 75: "magenta",
    80: "blue", 81: "blue", 82: "blue",
    85: "magenta", 86: "magenta",
    95: "red", 96: "red", 99: "red",
}


def _wmo_text(code: Optional[int]) -> str:
    return _WMO_TEXT.get(code, "UNSETTLED")


def _wmo_color(code: Optional[int]) -> str:
    return _WMO_COLOR.get(code, "white")


def _plain(text: Optional[str]) -> str:
    """A feed's text without its markup: some send their summaries as web pages."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(text or ""))).split())


_MEDIA = "{http://search.yahoo.com/mrss/}"


def _picture(item: ET.Element) -> str:
    """The address of a story's picture, the largest its feed gives, or ""."""
    got = []
    for e in item.iter():
        if e.tag in (_MEDIA + "thumbnail", _MEDIA + "content") or (e.tag == "enclosure" and str(e.get("type")).startswith("image")):
            url, wide = str(e.get("url") or ""), str(e.get("width") or "0")
            if re.match(r"https?://", url) and not str(e.get("type") or "image").startswith(("video", "audio")):
                got.append((int(wide) if wide.isdigit() else 0, url))
    if not got:
        return ""
    # The BBC's feeds give a stamp of a picture that it has at full size as well.
    return re.sub(r"(//ichef\.bbci\.co\.uk/(?:[\w-]+/)*?)(\d{2,3})(?=/)", r"\g<1>976", max(got, key=lambda g: g[0])[1])


def _fetch_one_feed(feed: Dict[str, str]) -> List[Dict[str, str]]:
    name = feed.get("name") or "NEWS"
    url = feed.get("url") or ""
    if not url:
        return []
    try:
        resp = requests.get(url, timeout=5)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        items = []
        atom = "{http://www.w3.org/2005/Atom}"
        for item in root.findall("./channel/item") or root.findall(f"./{atom}entry"):
            title = _plain(item.findtext("title") or item.findtext(f"{atom}title"))
            desc = _plain(item.findtext("description") or item.findtext(f"{atom}summary"))
            at = item.find(f"{atom}link")
            link = (item.findtext("link") or (at.get("href") if at is not None else "") or "").strip()
            if title:
                items.append({"title": title, "description": desc, "source": name, "link": link, "picture": _picture(item),
                              "at": item.findtext("pubDate") or ""})
        return items
    except Exception as e:  # noqa: BLE001
        logger.warning("News feed %r unavailable: %s", name, e)
        return []


def items(section: Dict[str, Any]) -> List[Dict[str, str]]:
    """The latest stories for one section of headlines, from all of its feeds,
    without the ones that mention a word it leaves out. Kept ten minutes. An
    empty list means there are none, or that no feed is answering."""
    feeds, most, skip = section["feeds"], section["stories"], [w.lower() for w in section["skip"]]
    key = repr((feeds, most, skip))
    have = _news_cache.get(key)
    if have and time.time() - have[0] < _NEWS_CACHE_SECONDS:
        return have[1]
    got = [[i for i in _fetch_one_feed(f) if not any(w in f"{i['title']} {i['description']}".lower() for w in skip)] for f in feeds]
    each = max(1, most // max(1, len(feeds)))
    out = [i for one in got for i in one[:each]]
    out += [i for one in got for i in one[each:]]            # one short of stories leaves room for the rest
    out = out[:most]
    if len(_news_cache) > 40:
        _news_cache.clear()
    # Nothing at all: ask again before long, and show the old ones meanwhile.
    _news_cache[key] = (time.time() - (0 if out else _NEWS_CACHE_SECONDS - 60), out or (have[1] if have else []))
    return _news_cache[key][1]


_PARA_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _extract_paragraphs(html_text: str) -> List[str]:
    """Pull the readable body paragraphs out of a news article's HTML: every
    <p>, stripped of inline tags, HTML-unescaped and whitespace-collapsed, with
    navigation/boilerplate and run-together nav blobs dropped. Deliberately
    stdlib-only (no bs4/readability) so it needs nothing beyond requests. Rough,
    but good enough to turn a page into a few screens of story; falls back to
    the RSS summary when it finds nothing usable."""
    out: List[str] = []
    total = 0
    for raw in _PARA_RE.findall(html_text):
        text = _WS_RE.sub(" ", html.unescape(_TAG_RE.sub("", raw))).strip()
        if len(text) < 40:
            continue
        low = text.lower()
        if any(b in low for b in _BOILERPLATE):
            continue
        # A run of concatenated nav labels ("BBC HomepageSkip to contentAccessibility
        # Help...") shows up as many lower→UPPER joins with no spaces — skip those.
        if len(re.findall(r"[a-z][A-Z]", text)) > 3:
            continue
        out.append(text)
        total += len(text)
        if total >= _ARTICLE_MAX_CHARS:
            break
    return out


_FIGURE_RE = re.compile(r"<figure\b.*?</figure>", re.S | re.I)
_IMG_RE = re.compile(r"<img\b[^>]*>", re.S | re.I)
# A chart or a map has writing on it that nobody could read at the size a picture is shown.
_NOT_A_PHOTO = re.compile(r"\b(?:chart|graph|graphics?|infographic|map|table|diagram|logo|icon|banner|screengrab|screenshot|illustration|byline|headshot|avatar|promo|qr code)\b", re.I)


def _extract_pictures(html_text: str) -> List[str]:
    """The addresses of the photographs in an article, in order: those it puts in figures, as
    nearly all do, which leaves out the ones that go with links to other stories."""
    out: List[str] = []
    for fig in _FIGURE_RE.findall(html_text):
        m = _IMG_RE.search(fig)
        if not m:
            continue
        have = {k.lower(): html.unescape(v) for k, v in re.findall(r'([\w-]+)="([^"]*)"', m.group(0))}
        src = have.get("src") or ""
        sizes = [(int(w), u) for u, w in re.findall(r"(https://\S+)\s+(\d+)w", have.get("srcset") or "")]
        if sizes:
            src = max(sizes)[1]
        name = src.split("?")[0].rsplit("/", 1)[-1]
        if not src.startswith("https://") or re.search(r"\.(?:svg|gif)$", name, re.I) or _NOT_A_PHOTO.search(f"{have.get('alt') or ''} {re.sub(r'[-_]', ' ', name)}"):
            continue
        if "//ichef.bbci.co.uk/" in src:
            src = re.sub(r"(\.(?:jpe?g|png))\.webp$", r"\1", re.sub(r"(//ichef\.bbci\.co\.uk/(?:[\w-]+/)*?)(\d{2,4})(?=/)", r"\g<1>976", src))
        if src not in out:
            out.append(src)
    return out


def article_pictures(link: str) -> List[str]:
    """The photographs in a story's article, from the same reading of it as its words."""
    _fetch_article_text(link)
    return list((_article_cache.get(link) or {}).get("pictures") or [])


def _fetch_article_text(link: str) -> List[str]:
    """Body paragraphs for one story, fetched from its article URL and cached
    per-URL. Network failures/blocks just yield an empty list (the caller then
    falls back to the RSS summary), never an error to the page."""
    if not link:
        return []
    now = time.time()
    cached = _article_cache.get(link)
    if cached and now - cached["ts"] < _ARTICLE_CACHE_SECONDS:
        return cached["paras"]
    paras: List[str] = []
    pictures: List[str] = []
    try:
        resp = requests.get(link, timeout=8, headers={"User-Agent": "Mozilla/5.0 (Teletext)"})
        resp.raise_for_status()
        paras = _extract_paragraphs(resp.text)
        pictures = _extract_pictures(resp.text)
    except Exception as e:  # noqa: BLE001
        logger.warning("Article body fetch failed for %s: %s", link, e)
        paras = []
    _article_cache[link] = {"ts": now, "paras": paras, "pictures": pictures}
    return paras


def _story_paragraphs(item: Dict[str, str]) -> List[str]:
    """The story as an ordered list of paragraphs: the (always-clean) RSS
    summary as the lead, then the fetched article body with any paragraph that
    merely repeats that lead dropped. Just the summary if the body is
    unavailable."""
    def norm(s: str) -> str:
        return re.sub(r"[^a-z0-9]", "", s.lower())[:60]

    desc = re.sub(r"\s*(Continue reading|Read more)\W*$", "", (item.get("description") or "").strip())
    paras: List[str] = [desc] if desc else []
    lead = norm(desc) if desc else ""
    for p in _fetch_article_text(item.get("link", "")):
        if lead and norm(p) == lead:
            continue
        paras.append(p)
    return paras or ["Full story to follow."]


def _down(lk: Dict[str, Any], section: Dict[str, Any]) -> List[Any]:
    if not section["feeds"]:
        return ["", " No feed has been chosen for this page yet."]
    return ["", " There are no headlines just now.", "", {"spans": [{"text": " The feed may not be answering. Try again shortly.", "color": lk["time"]}]}]


def headlines(section: Dict[str, Any], lk: Dict[str, Any], room: int) -> List[List[Any]]:
    """A page (or several) of numbered headlines."""
    import teletext
    W, first = teletext.COLS, section["page"]
    stories = items(section)
    if not stories:
        return [_down(lk, section)]
    names = {i["source"] for i in stories}
    entries: List[List[Any]] = []
    for n, item in enumerate(stories, start=1):
        tag = f"{item['source'][:18]}: " if len(names) > 1 else ""
        lines = teletext.wrap_text(tag + item["title"], width=W - 8)[:2]
        entries.append([{"spans": [{"text": f" {first + n}  ", "color": lk["time"]}, {"text": lines[0], "color": "white"}]}]
                       + [{"spans": [{"text": "      " + line, "color": "white"}]} for line in lines[1:]])
    room -= 2                                       # and a line to say where it is all from
    airy = sum(len(e) + 1 for e in entries) <= room + 1
    pages: List[List[Any]] = [[]]
    for e in entries:
        if len(pages[-1]) + len(e) > room:
            pages.append([])
        pages[-1] += e + ([""] if airy else [])
    credit = {"spans": [{"text": f" From {', '.join(sorted(names))}"[:W - 2], "color": lk["time"]}]}
    return [(p + [""] * (room + 1 - len(p)))[:room + 1] + [credit] for p in pages]


def story(section: Dict[str, Any], number: int, lk: Dict[str, Any], room: int) -> Optional[List[List[Any]]]:
    """One whole story: its headline in big letters, then all of it, in as many
    parts as it takes. None if there is no such story."""
    import teletext
    W = teletext.COLS
    stories = items(section)
    if not 1 <= number <= len(stories):
        return None
    item = stories[number - 1]
    top: List[Any] = []
    import teletext_service
    top += teletext_service.big(item["title"], 2, "yellow")
    top += [{"spans": [{"text": f" {item['source']}", "color": lk["time"]}]}, ""]
    body: List[Any] = []
    for para in _story_paragraphs(item):
        body += [f" {line}" for line in teletext.wrap_text(para, width=W - 3)] + [""]
    while body and body[-1] == "":
        body.pop()
    pages, at = [], 0
    while at < len(body) or not pages:
        head = top if not pages else []
        while at < len(body) and body[at] == "":
            at += 1
        take = room - len(head)
        pages.append(head + body[at:at + take])
        at += take
    # Room left under the last part: the other headlines, rather than nothing.
    spare = room - len(pages[-1])
    others = [(n, i) for n, i in enumerate(stories, start=1) if n != number]
    others = others[number - 1:] + others[:number - 1]
    if spare >= 4 and others:
        pages[-1] += ["", {"spans": [{"text": " ALSO", "color": lk["label_ink"]}]}]
        pages[-1] += [{"spans": [{"text": f" {section['page'] + n}  ", "color": lk["time"]},
                                 {"text": teletext.wrap_text(i["title"], width=W - 8)[0], "color": "white"}]} for n, i in others[:spare - 2]]
    return pages


def story_links(section: Dict[str, Any], number: int) -> Any:
    """The coloured buttons that differ on a page of headlines or a story: back
    to the headlines, and on to the next one."""
    n = len(items(section))
    if not n:
        return None
    if number == 0:
        return {"green": section["page"] + 1}, {"green": "First story"}
    on = section["page"] + number + 1 if number < n else section["page"] + 1
    return {"red": section["page"], "green": on}, {"red": "Headlines", "green": "Next story" if number < n else "First story"}


def forecast(lat: float, lon: float) -> Dict[str, Any]:
    """Five days for a place anywhere, in its own time. {} if there is no answer."""
    now, key = time.time(), (lat, lon)
    have = _forecasts.get(key)
    if have and now - have[0] < _WEATHER_CACHE_SECONDS:
        return have[1]
    try:
        resp = requests.get(WEATHER_URL, params={
            "latitude": lat, "longitude": lon,
            "current": "temperature_2m,weather_code,wind_speed_10m",
            "daily": "temperature_2m_max,temperature_2m_min,weather_code,precipitation_probability_max",
            "timezone": "auto", "forecast_days": 5, "wind_speed_unit": "mph",
        }, timeout=5)
        resp.raise_for_status()
        got = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("Weather feed unavailable: %s", e)
        got = have[1] if have and now - have[0] < _CONDITIONS_KEEP_SECONDS else {}
        _forecasts[key] = (now - _WEATHER_CACHE_SECONDS + 60 if not got else have[0], got)
        return got
    _forecasts[key] = (now, got)
    return got


def weather_rows(lk: Dict[str, Any], map_too: bool = True) -> List[Any]:
    """The forecast for this channel's own place."""
    loc = teletext_config.load_teletext_config().get("weather_location") or {}
    ink, label = lk["time"], lk["label_ink"]
    data = forecast(loc.get("lat", 51.5072), loc.get("lon", -0.1276))
    if not data.get("current"):
        return ["", " The weather is not answering just now. Try again shortly."]
    cur, daily = data["current"], data.get("daily") or {}
    code = cur.get("weather_code")
    rows: List[Any] = [
        {"spans": [{"text": f" {loc.get('name') or 'LONDON'}", "color": ink}], "double_height": True, "double_width": True}, "",
        {"spans": [{"text": f" {round(cur.get('temperature_2m') or 0)}C  ", "color": "white"},
                   {"text": _wmo_text(code).capitalize(), "color": _wmo_color(code)}], "double_height": True, "double_width": True}, "",
        {"spans": [{"text": f" Wind {round(cur.get('wind_speed_10m') or 0)} mph", "color": "white"}]}, ""]
    rows.append({"spans": [{"text": f" {'THE NEXT FIVE DAYS':<29}LOW  HIGH  RAIN", "color": label}]})

    def at(field: str, i: int) -> Any:
        have = daily.get(field) or []
        return have[i] if i < len(have) else None

    for i, day in enumerate((daily.get("time") or [])[:5]):
        try:
            name = "Today" if not i else time.strftime("%A", time.strptime(day, "%Y-%m-%d"))
        except ValueError:
            name = day
        low, high, rain, code = (at(f, i) for f in ("temperature_2m_min", "temperature_2m_max", "precipitation_probability_max", "weather_code"))
        rows += [{"spans": [
            {"text": f" {name:<11}", "color": ink}, {"text": f"{_wmo_text(code).capitalize():<18}"[:18], "color": _wmo_color(code)},
            {"text": f"{'-' if low is None else round(low):>3}C", "color": "white"}, {"text": f"{'-' if high is None else round(high):>4}C", "color": "yellow"},
            {"text": f"{'-' if rain is None else round(rain):>5}%", "color": "cyan"}]}]
    rows += ["", {"spans": [{"text": " The map follows.   " if map_too else " ", "color": label}, {"text": "From Open-Meteo", "color": ink}]}]
    return rows


# ---------------------------------------------------------------------------
# Block-mosaic map — page 400 subpage 2. Real regional teletext weather maps
# were exactly this abstracted: a low-resolution outline (the hardware's
# native mosaic graphics were only 2x3 blocks per character cell) with
# temperatures dotted across it.
#
# The outline and its city pins are user data now (teletext_config's
# "weather_map" — editable from the teletext editor's Weather Map tab: paint
# any outline, place any named lat/lon pin, not just a fixed UK silhouette
# with a fixed preset-town checklist); teletext_config seeds the default UK
# outline/cities as the "reset to default" fallback.
# ---------------------------------------------------------------------------


# The hour each named part of the day is drawn at. A "morning map" showing
# 05:00 would be honest and useless; these are the hours a forecast actually
# means by the words.
MAP_WHEN_HOURS = {"morning": 9, "afternoon": 15, "evening": 20, "night": 23}
MAP_WHEN_LABELS = {"now": "Now", "morning": "This morning", "afternoon": "This afternoon",
                   "evening": "This evening", "night": "Tonight",
                   "tomorrow": "Tomorrow", "tomorrow_morning": "Tomorrow morning",
                   "tomorrow_afternoon": "Tomorrow afternoon"}


# Forecasts already fetched, so nobody on air waits for the feed: key -> (time,
# answer). At 23:25 on 25 December 2026 a break stood on a blank screen for ten
# seconds because its end-of-part card asked for tonight's figures and the feed
# did not answer.
_CONDITIONS: Dict[str, Any] = {}
_CONDITIONS_BUSY: Dict[str, threading.Thread] = {}
_CONDITIONS_LOCK = threading.Lock()
# Each town's last figures, whichever card or page asked for them. The cards ask
# for different sets of towns, and the feed may refuse one and answer the next:
# on 28 December 2026 the map had its figures and the card after it, showing the
# same towns, said WEATHER UNAVAILABLE. (lat, lon) -> (time, figures).
_TOWNS: Dict[Any, Any] = {}
_CONDITIONS_KEEP_SECONDS = 3 * 3600    # an older answer than this is not given
_CONDITIONS_WAIT_SECONDS = 2.5         # the most anyone waits, with nothing in hand


def _without_waiting(key: str, fetch) -> Dict[str, Dict[str, Any]]:
    """The answer in hand, renewed behind the asker once it is 15 minutes old.
    Only with nothing in hand is the feed waited for, and then briefly; the
    fetch carries on, so the next asker has it. A failure keeps what there is."""
    now = time.time()
    with _CONDITIONS_LOCK:
        for old in [k for k, (ts, _d) in _CONDITIONS.items() if now - ts > _CONDITIONS_KEEP_SECONDS]:
            del _CONDITIONS[old]
        have = _CONDITIONS.get(key)
        if have and now - have[0] < _WEATHER_CACHE_SECONDS:
            return have[1]
        worker = _CONDITIONS_BUSY.get(key)
        if worker is None:
            def work() -> None:
                try:
                    got = fetch()
                    if got:
                        with _CONDITIONS_LOCK:
                            _CONDITIONS[key] = (time.time(), got)
                finally:
                    with _CONDITIONS_LOCK:
                        _CONDITIONS_BUSY.pop(key, None)
            worker = threading.Thread(target=work, name="weather-map-fetch", daemon=True)
            _CONDITIONS_BUSY[key] = worker
            worker.start()
    if have:
        return have[1]
    worker.join(_CONDITIONS_WAIT_SECONDS)
    with _CONDITIONS_LOCK:
        have = _CONDITIONS.get(key)
    return have[1] if have else {}


def _places(cities: List[Dict[str, Any]]) -> str:
    return repr([(c["name"], c["lat"], c["lon"]) for c in cities])


def _fetch_map_at_hour(cities: List[Dict[str, Any]], when: str) -> Dict[str, Dict[str, Any]]:
    """Every city's forecast for a named part of the day — "morning",
    "afternoon", "tomorrow_afternoon" and so on — in the same shape
    _fetch_map_temperatures returns, so the chart can draw either without
    caring which it got.

    One batched hourly call, then the row for the wanted hour is picked out
    per city. Falls back to {} so the caller degrades to current conditions
    rather than drawing an empty country."""
    import datetime as _dt
    cities = [c for c in cities if c.get("name") and c.get("lat") is not None and c.get("lon") is not None]
    if not cities:
        return {}
    key = str(when or "").strip().lower()
    day = 1 if key.startswith("tomorrow") else 0
    part = key.replace("tomorrow_", "").replace("tomorrow", "") or "afternoon"
    hour = MAP_WHEN_HOURS.get(part, 15)
    target = (_dt.date.today() + _dt.timedelta(days=day)).isoformat() + f"T{hour:02d}:00"
    return _without_waiting(f"{target} {_places(cities)}", lambda: _ask_for_hour(cities, target))


def _ask_for_hour(cities: List[Dict[str, Any]], target: str) -> Dict[str, Dict[str, Any]]:
    try:
        resp = requests.get(WEATHER_URL, params={
            "latitude": ",".join(str(c["lat"]) for c in cities),
            "longitude": ",".join(str(c["lon"]) for c in cities),
            "hourly": "temperature_2m,weather_code,wind_speed_10m,wind_direction_10m,pressure_msl",
            "timezone": "Europe/London", "forecast_days": 2, "wind_speed_unit": "mph",
        }, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            data = [data]
    except Exception as e:  # noqa: BLE001
        logger.warning("Weather map hourly feed unavailable: %s", e)
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for c, entry in zip(cities, data):
        h = entry.get("hourly") or {}
        times = h.get("time") or []
        try:
            i = times.index(target)
        except ValueError:
            continue
        def at(field):
            vals = h.get(field) or []
            return vals[i] if i < len(vals) else None
        out[c["name"]] = {
            "temperature_2m": at("temperature_2m"),
            "weather_code": at("weather_code"),
            "wind_speed_10m": at("wind_speed_10m"),
            "wind_direction_10m": at("wind_direction_10m"),
            "pressure_msl": at("pressure_msl"),
        }
    return out


def _fetch_map_temperatures(cities: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """One batched Open-Meteo call for every requested city's current
    conditions (the API accepts comma-separated lat/lon lists), keyed by
    name. Empty dict if the feed is unavailable or there are no cities."""
    cities = [c for c in cities if c.get("name") and c.get("lat") is not None and c.get("lon") is not None]
    if not cities:
        return {}
    got = _without_waiting(f"now {_places(cities)}", lambda: _ask_for_now(cities))
    return got or _towns_in_hand(cities)


def _towns_in_hand(cities: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    now, out = time.time(), {}
    with _CONDITIONS_LOCK:
        for c in cities:
            have = _TOWNS.get((c["lat"], c["lon"]))
            if have and now - have[0] <= _CONDITIONS_KEEP_SECONDS:
                out[c["name"]] = have[1]
    return out


def _ask_for_now(cities: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    lats = ",".join(str(c["lat"]) for c in cities)
    lons = ",".join(str(c["lon"]) for c in cities)
    try:
        resp = requests.get(WEATHER_URL, params={
            "latitude": lats, "longitude": lons,
            # Wind comes back in the same call the temperatures already cost —
            # the teletext map ignores it, the broadcast weather chart draws
            # it (see producer._render_weather_chart_image). Asking for it here
            # rather than in a second request keeps it to one hit on the feed.
            "current": ("temperature_2m,weather_code,wind_speed_10m,wind_direction_10m,"
                        "pressure_msl"),
            "timezone": "Europe/London",
        }, timeout=6)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):  # single-city calls return one object, not a list
            data = [data]
        with _CONDITIONS_LOCK:
            for c, entry in zip(cities, data):
                if entry.get("current"):
                    _TOWNS[(c["lat"], c["lon"])] = (time.time(), entry["current"])
        return {c["name"]: entry.get("current", {}) for c, entry in zip(cities, data)}
    except Exception as e:  # noqa: BLE001
        logger.warning("Weather map feed unavailable: %s", e)
        return {}


def build_weather_map_rows(outline: List[str], cities: List[Dict[str, Any]],
                           conditions: Dict[str, Dict[str, Any]]) -> List[Any]:
    """Pure render of the block-mosaic map from an outline + city pins +
    already-fetched conditions — shared by the live page (weather_map) and the editor's unsaved-draft preview (no cache, since it's
    rendering a map that isn't live yet)."""
    import teletext
    from teletext_config import MAP_COLS

    rows: List[Any] = []
    if not conditions:
        return ["", " The weather is not answering just now. Try again shortly."]

    # Build the map row by row, splicing each city's 2-digit temperature (as
    # a coloured span) directly over the outline at its approximate spot —
    # real teletext maps overlaid numbers straight onto the coastline too.
    overlays: Dict[int, List[tuple]] = {}  # row -> [(col, text, color)]
    for city in cities:
        cond = conditions.get(city.get("name"))
        if not cond:
            continue
        temp = cond.get("temperature_2m")
        if temp is None:
            continue
        r, c = city.get("row"), city.get("col")
        if r is None or c is None:
            continue
        label = f"{round(temp):>2}"
        overlays.setdefault(int(r), []).append((int(c) - 1, label, _wmo_color(cond.get("weather_code"))))

    # Land is drawn as solid green background cells (a filled silhouette),
    # the sea stays black; each 2-digit temperature is overlaid as coloured
    # text sitting on the green landmass at its town's approximate spot, the
    # way a real regional weather map dotted numbers over the country.
    # Centre the 32-wide map on the full-width grid rather than hugging the left.
    left_margin = max(0, (teletext.COLS - MAP_COLS) // 2)
    for r, line in enumerate(outline):
        line = line[:MAP_COLS].ljust(MAP_COLS, ".")
        overlay_at = {}
        for col, label, color in sorted(overlays.get(r, [])):
            col = max(0, min(col, MAP_COLS - len(label)))
            for i, ch in enumerate(label):
                overlay_at[col + i] = (ch, color)
        spans: List[Dict[str, Any]] = [{"text": " " * left_margin, "color": "green", "bg": None}] if left_margin else []
        for c in range(MAP_COLS):
            land = line[c] == "X"
            if c in overlay_at:
                ch, color = overlay_at[c]
                spans.append({"text": ch, "color": color, "bg": None})
            else:
                # A space on a green block paints a solid land cell; on black
                # it's open sea.
                spans.append({"text": " ", "color": "green", "bg": "green" if land else None})
        rows.append({"spans": spans})

    return rows


def map_title(title: Optional[str] = None) -> str:
    """The weather map page's heading: the map's own title, else the old
    "UK TEMPERATURES"."""
    t = str(title or "").strip().upper()
    return t[:24] if t else "UK TEMPERATURES"


def preview_weather_map_rows(outline: List[str], cities: List[Dict[str, Any]]) -> List[Any]:
    """Render an unsaved map draft (editor "live preview") — fetches fresh,
    uncached (the whole point is to see YOUR edits, and city counts here are
    small/occasional presses, not the polling live page)."""
    conditions = _fetch_map_temperatures(cities)
    return build_weather_map_rows(outline, cities, conditions)


def weather_map() -> List[Any]:
    """The map of this channel's weather page. The figures are kept by
    _fetch_map_temperatures, so asking again costs nothing."""
    m = teletext_config.load_teletext_config().get("weather_map") or {}
    towns = m.get("cities") or []
    return build_weather_map_rows(m.get("outline") or [], towns, _fetch_map_temperatures(towns))
