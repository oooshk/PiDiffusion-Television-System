"""The news desk: a channel's news settings, and the stories it has in hand.

Every story comes from a feed (RSS), or from the owner. What is read out is written by the
station's AI writer where there is one, from the feed's own summary and the article, and
is checked against them: a figure or a name that is not in the source is not read out.
Without a writer the summary is read as it came."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import looks

logger = logging.getLogger(__name__)

CONFIG = "news_config.json"
HOME = Path("cache/news")
# How old a story may be, in the news and in the sport: most sports are not played every day.
_NEW = {looks.NEWS: 12 * 3600, looks.SPORT: 24 * 3600}      # older, it is only on if the half hour can't be filled without
_RESTS = {looks.NEWS: 12 * 3600, looks.SPORT: 24 * 3600}    # when it is on for the last time, if its feed no longer has it
_OLDEST = {looks.NEWS: 24 * 3600, looks.SPORT: 60 * 3600}   # older than this it is dropped
_LIGHT = 7 * 86400                  # the lighter ones keep: there are only a few a day, and none at a weekend
_lock = threading.RLock()


def _feed(name: str) -> Dict[str, str]:
    import teletext_sections
    return dict(teletext_sections._FEED[name])


def is_old(story: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    """Is it yesterday's news, and not today's? The owner's own are not, and the lighter ones
    have a week. A feed may list a story for two days: 14 of the 29 reports at midnight were
    from the morning or the day before, one told 19 times (1 January 2027)."""
    if str(story.get("id", "")).startswith("own-") or not story.get("at"):
        return False
    return time.time() - story["at"] > (_LIGHT if story.get("section") == FINALLY else _NEW[looks.of(cfg)])


FINALLY = "finally"                         # the section of lighter stories: two of them end each half hour, and none is a headline


# How much of a section is asked for: what share of the time it has beside the others, and the
# most reports of it in a half hour. 0 is none: the section is off.
NORMAL = 3
SHARE = {1: (0.25, 1), 2: (0.5, 2), 3: (1.0, 99), 4: (2.0, 99)}


def _running(sec: Dict[str, Any]) -> int:
    """How many of its stories to have written and read: no more than will be heard."""
    return {1: min(2, sec["stories"]), 2: min(4, sec["stories"]), 4: min(12, round(sec["stories"] * 1.5))}.get(sec["amount"], sec["stories"])


_BBC = "https://feeds.bbci.co.uk/sport/"


def sports() -> List[Dict[str, Any]]:
    """What a new sports channel begins with."""
    def one(key, title, stories, *feeds, **more):
        return {"id": key, "title": title, "feeds": [{"name": "BBC Sport", "url": f"{_BBC}{f}rss.xml"} if not f.startswith("http") else {"name": "Sky Sports", "url": f} for f in feeds],
                "stories": stories, "amount": NORMAL, "skip": [], "on": True, **more}
    return [one("top", "TOP STORIES", 6, "", "https://www.skysports.com/rss/12040"),
            one("football", "FOOTBALL", 7, "football/"),
            one("cricket", "CRICKET", 4, "cricket/"),
            one("rugby", "RUGBY", 4, "rugby-union/", "rugby-league/"),
            one("motor", "MOTOR SPORT", 4, "formula1/", "motorsport/"),
            one("tennis", "TENNIS", 3, "tennis/"),
            one("golf", "GOLF", 3, "golf/"),
            one("boxing", "THE RING", 3, "boxing/", "mixed-martial-arts/"),
            one("athletics", "TRACK AND ROAD", 4, "athletics/", "cycling/"),
            one("indoors", "DARTS AND SNOOKER", 4, "darts/", "snooker/"),
            one("racing", "HORSE RACING", 3, "horse-racing/"),
            one(FINALLY, "ALSO IN SPORT", 6, "american-football/", "basketball/", "netball/", "winter-sports/", "swimming/", "disability-sport/")]


def sections() -> List[Dict[str, Any]]:
    """What a new news channel begins with."""
    def one(key, title, feeds, stories, **more):
        return {"id": key, "title": title, "feeds": feeds, "stories": stories, "amount": NORMAL, "skip": [], "on": True, **more}
    return [one("home", "HOME NEWS", [{"name": "BBC News", "url": "https://feeds.bbci.co.uk/news/uk/rss.xml"}, _feed("Sky News UK")], 10),
            one("world", "THE WORLD", [_feed("BBC World")], 8),
            one("business", "BUSINESS", [_feed("BBC Business")], 6),
            one("sport", "SPORT", [_feed("BBC Sport")], 6),
            one("science", "SCIENCE", [_feed("BBC Science"), _feed("BBC Technology")], 5),
            one("arts", "ENTERTAINMENT", [_feed("BBC Entertainment")], 5),
            one(FINALLY, "AND FINALLY", [{"name": "Smithsonian", "url": "https://www.smithsonianmag.com/rss/smart-news/"}, {"name": "BBC Travel", "url": "https://www.bbc.com/travel/feed.rss"}], 6,
                skip=["quiz", "Here Are", "Horoscope"])]


# The towns on the weather map to begin with: all over Britain, for a map of it.
TOWNS = [("Inverness", 57.48, -4.22), ("Edinburgh", 55.95, -3.19), ("Belfast", 54.60, -5.93), ("Newcastle", 54.97, -1.61),
         ("Manchester", 53.48, -2.24), ("Norwich", 52.63, 1.30), ("Birmingham", 52.48, -1.89), ("Cardiff", 51.48, -3.18),
         ("London", 51.51, -0.13), ("Plymouth", 50.37, -4.14)]


LATE = ("repeat", "once", "cards")          # when the next half hour is not ready: the last one again, until it is or once, or the cards


FRESH = ("hour", "half")                    # new news on the hour, and the same again at half past; or new every half hour


def defaults(look: str = looks.NEWS) -> Dict[str, Any]:
    """A news channel's settings to begin with; a sports channel's have sport in every section,
    one person to read it, and no weather."""
    sport = look == looks.SPORT
    return {"look": looks.SPORT if sport else looks.NEWS, "enabled": False, "minutes": 30, "refresh_minutes": 30, "headlines": 4, "breaks": 2, "break_seconds": 100,
            "voices": [], "together": not sport, "presenters": True, "clips": True, "rate": 1.0, "writer": True, "writing": "", "strip": True, "clock": True, "late": "repeat", "fresh": "hour", "always": False, "share": True,
            "sections": sports() if sport else sections(), "skip": ["Watch:", "Listen:", "In pictures", "Quiz", "The papers", "Live:", "Newscast", "The BBC's", "looks at some", "Your pictures", *(["Gossip", "How to watch", "How to follow", "Sign up", "Fantasy", "Podcast", "Predictions", "Scorecard", "schedule and results", "fixtures and results", "Preview:", "Full draw", "pundits'", "Have your say", "Pick your", "Vote for", "Who makes"] if sport else [])],
            "weather": {"on": not sport, "towns": [{"name": n, "lat": a, "lon": o} for n, a, o in TOWNS]},
            "reports": {"on": True, "every_hours": 3, "minute": 30, "folder": "", "items": []},
            "own": [], "hidden": [], "top": []}


# ------------------------------------------------------------------- settings
def load(number: Optional[int] = None) -> Dict[str, Any]:
    import channels
    try:
        have = json.loads(Path(channels.config_path(CONFIG, number)).read_text())
    except (OSError, ValueError):
        return defaults()
    out = defaults(looks.of(have) if isinstance(have, dict) else looks.NEWS)
    for k, v in have.items() if isinstance(have, dict) else ():
        if k in ("weather", "reports") and isinstance(v, dict):
            out[k].update(v)
        elif k in out:
            out[k] = v
    for sec in out["sections"]:
        sec.setdefault("amount", NORMAL)        # saved before there was a say in it
    return out


def look(number: Optional[int] = None) -> str:
    """Whether its news is PDNN's or, for sport, PDSN's."""
    return looks.of(load(number))


def sister(number: int) -> Optional[int]:
    """The news channel that a sports channel has its stories of sport in common with, if there is
    one and it shares them (its own setting: see `share`)."""
    import channels
    if look(number) != looks.SPORT:
        return None
    return next((c["number"] for c in channels.list_channels() if c["number"] != number and on(c["number"]) and look(c["number"]) == looks.NEWS and load(c["number"])["share"]), None)


def newsroom_of_news() -> Optional[Dict[str, Any]]:
    """The settings of the station's channel of news that is not of sport alone, if it has one."""
    import channels
    return next((load(c["number"]) for c in channels.list_channels() if on(c["number"]) and look(c["number"]) == looks.NEWS), None)


def sports_channel() -> Optional[Dict[str, Any]]:
    """The station's sports channel, if it has one: {number, name}."""
    import channels
    return next((c for c in channels.list_channels() if on(c["number"]) and look(c["number"]) == looks.SPORT), None)


def on(number: Optional[int] = None) -> bool:
    """Is this a news channel?"""
    return bool(load(number)["enabled"])


def _words(what: Any, most: int = 120) -> str:
    return re.sub(r"\s+", " ", str(what or "")).strip()[:most]


def _number(what: Any, lo: float, hi: float, other: float) -> float:
    try:
        v = float(what)
        return min(hi, max(lo, v)) if v == v else other
    except (TypeError, ValueError):
        return other


def clean(asked: Dict[str, Any], have: Dict[str, Any]) -> Dict[str, Any]:
    """`have` with what was asked for put in, each thing within bounds. ValueError says
    what will not do."""
    out = copy.deepcopy(have)
    for k in ("enabled", "writer", "strip", "clock", "always", "together", "presenters", "clips", "share"):
        if k in asked:
            out[k] = bool(asked[k])
    for k, lo, hi in (("refresh_minutes", 10, 240), ("headlines", 2, 6), ("breaks", 0, 3), ("break_seconds", 30, 240)):
        if k in asked:
            out[k] = int(_number(asked[k], lo, hi, have[k]))
    if "writing" in asked:
        out["writing"] = str(asked["writing"] or "").replace("\r", "").strip()[:1000]
    if asked.get("late") in LATE:
        out["late"] = asked["late"]
    if asked.get("fresh") in FRESH:
        out["fresh"] = asked["fresh"]
    if "rate" in asked:
        out["rate"] = round(_number(asked["rate"], 0.7, 1.5, have["rate"]), 2)
    if "voices" in asked:
        out["voices"] = [_words(v, 60) for v in asked["voices"] or [] if v][:3]
    if "skip" in asked:
        out["skip"] = [_words(w, 60) for w in asked["skip"] or [] if _words(w)][:60]
    for k in ("hidden", "top"):
        if k in asked:
            out[k] = [_words(i, 20) for i in asked[k] or []][-300:]
    if "sections" in asked:
        out["sections"] = [_section(s, i) for i, s in enumerate(asked["sections"] or []) if isinstance(s, dict)][:12]
        if not out["sections"]:
            raise ValueError("The news needs at least one section.")
        if len({s["id"] for s in out["sections"]}) < len(out["sections"]):
            raise ValueError("Two sections have the same name.")
    if isinstance(asked.get("weather"), dict):
        w = asked["weather"]
        out["weather"]["on"] = bool(w.get("on", out["weather"]["on"]))
        if "towns" in w:
            out["weather"]["towns"] = [{"name": _words(t.get("name"), 16).title(), "lat": round(_number(t.get("lat"), -90, 90, 0), 4), "lon": round(_number(t.get("lon"), -180, 180, 0), 4)}
                                       for t in w["towns"] or [] if isinstance(t, dict) and _words(t.get("name"))][:12]
    if isinstance(asked.get("reports"), dict):
        r, now = asked["reports"], out["reports"]
        now["on"] = bool(r.get("on", now["on"]))
        now["every_hours"] = int(_number(r.get("every_hours", now["every_hours"]), 1, 12, 3))
        now["minute"] = 30 if int(_number(r.get("minute", now["minute"]), 0, 59, 30)) >= 30 else 0
        if "folder" in r:
            now["folder"] = str(r["folder"] or "").strip()[:400]
        if "items" in r:
            now["items"] = [{"path": str(i["path"]), "title": _words(i.get("title"), 80) or Path(str(i["path"])).stem, "until": _date(i.get("until"))}
                            for i in r["items"] or [] if isinstance(i, dict) and i.get("path")][:60]
    return out


def _date(what: Any) -> str:
    return str(what) if re.fullmatch(r"\d{4}-\d\d-\d\d", str(what or "")) else ""


def _section(s: Dict[str, Any], i: int) -> Dict[str, Any]:
    title = _words(s.get("title"), 20).upper() or f"SECTION {i + 1}"
    feeds = []
    for f in s.get("feeds") or []:
        url = str((f or {}).get("url") or "").strip()
        if url and not re.match(r"https?://[^/\s]+", url, re.I):
            raise ValueError(f"{url[:60]} is not a web address. It should begin with https://")
        if url:
            feeds.append({"name": _words(f.get("name"), 40) or re.sub(r"^https?://(www\.)?|/.*$", "", url), "url": url[:500]})
    return {"id": _words(s.get("id"), 24) or re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-"), "title": title, "feeds": feeds[:6],
            "stories": int(_number(s.get("stories"), 1, 12, 4)), "amount": int(_number(s.get("amount"), 1, 4, NORMAL)), "skip": [_words(w, 60) for w in s.get("skip") or [] if _words(w)][:40], "on": bool(s.get("on", True))}


def save(asked: Dict[str, Any], number: Optional[int] = None) -> Dict[str, Any]:
    import channels
    with _lock:
        new = clean(asked, load(number))
        _write(Path(channels.config_write_path(CONFIG, number)), new)
    return new


def _write(path: Path, what: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{threading.get_ident():x}.part")
    tmp.write_text(json.dumps(what, indent=2, ensure_ascii=False))
    os.replace(tmp, path)


def add_own(asked: Dict[str, Any], number: Optional[int] = None) -> Dict[str, Any]:
    """A story of the owner's own, new or changed: {id?, section, title, text, picture, until}."""
    title, text = _words(asked.get("title"), 90), _words(asked.get("text"), 900)
    if not title or not text:
        raise ValueError("A story needs a headline and something to read out.")
    with _lock:
        cfg = load(number)
        known = {s["id"] for s in cfg["sections"]}
        item = {"id": _words(asked.get("id"), 20) or "own-" + _key(title, str(time.time()))[:10], "section": asked.get("section") if asked.get("section") in known else cfg["sections"][0]["id"],
                "title": title, "text": text, "picture": str(asked.get("picture") or "")[:300], "until": _date(asked.get("until")), "at": time.time()}
        cfg["own"] = [o for o in cfg["own"] if o.get("id") != item["id"]] + [item]
        import channels
        _write(Path(channels.config_write_path(CONFIG, number)), cfg)
    return item


def drop_own(story_id: str, number: Optional[int] = None) -> bool:
    import channels
    with _lock:
        cfg = load(number)
        left = [o for o in cfg["own"] if o.get("id") != story_id]
        if len(left) == len(cfg["own"]):
            return False
        cfg["own"] = left
        _write(Path(channels.config_write_path(CONFIG, number)), cfg)
    return True


# --------------------------------------------------------------------- stories
def home(number: int) -> Path:
    return HOME / f"ch{int(number)}"


def _key(*what: str) -> str:
    return hashlib.sha1("\0".join(what).encode()).hexdigest()


def stories(number: int) -> Dict[str, Any]:
    """What was gathered last: {at, items: [story]}."""
    try:
        have = json.loads((home(number) / "stories.json").read_text())
        return have if isinstance(have.get("items"), list) else {"at": 0, "items": []}
    except (OSError, ValueError, AttributeError):
        return {"at": 0, "items": []}


_SMALL = frozenset("a an and are as at be been by for from has have he her his in into is it its of on or over says she that the their they to was were who will with after new".split())


def _gist(title: str) -> frozenset:
    return frozenset(w[:6] for w in re.findall(r"[a-z0-9£$]+", title.lower()) if w not in _SMALL)


def alike(a: str, b: str, more_a: str = "", more_b: str = "") -> bool:
    """Do two headlines tell the same story? With their summaries, when they say it differently."""
    x, y = _gist(a), _gist(b)
    if x and y and len(x & y) / min(len(x), len(y)) >= 0.6 and len(x & y) >= 3:
        return True
    x, y = x | _gist(more_a), y | _gist(more_b)
    return len(x & y) >= 5 and len(x & y) / min(len(x), len(y)) >= 0.36


_VAGUE = frozenset("year years time first more most than could would found make makes what when says said back over just last best ever".split())


def together(a: str, b: str) -> bool:
    """Are two headlines on one subject, if not one story? An hour had energy bills four times."""
    return len({w for w in _gist(a) & _gist(b) if len(w) >= 4} - _VAGUE) >= 2


def _to_watch(story: Dict[str, Any]) -> bool:
    """Is it a film to be watched and not a story? Its page has other films' words on it: a
    meteor shower had been read out with Cuba and the new year's fireworks in it (1 January 2027)."""
    return bool(re.search(r"/(?:videos?|av|iplayer|sounds)/", story.get("link") or ""))


def _live(story: Dict[str, Any]) -> bool:
    """Is it a page that is added to as something happens, and not a story? There is nothing on
    it to read out, and it is old by the time it is read."""
    return bool(re.search(r"/live(?:-?blogs?|-updates?)?/|[-/]live-?blog\b", story.get("link") or "", re.I)
                or re.search(r"\bLIVE(?:!|:| -| –|$)|^LIVE\b|(?i:\blive (?:blog|updates|text|commentary|score)\b|^live:|\bas it happened\b)", story.get("title") or ""))


# What a page says when it has nothing to say: "Sorry, this blog is currently unavailable.
# Please try again later." was read out as the news (1 January 2027).
_NOTHING = re.compile(r"""(?ix) \b(?:this|the|that|our)\s(?:live\s)?(?:blog|page|article|content|video|clip|feed|stream|story|site|website|service)\s(?:is|was|are|has|could|can)\b[^.!?]{0,30}\b(?:unavailable|(?:not|no\slonger)\s(?:be\s)?(?:available|found|supported|played|loaded|displayed)|expired|been\s(?:removed|deleted))
    | \b(?:please\s)?try\sagain\slater\b | \b(?:enable|turn\son|requires?)\s(?:java\s?script|cookies)\b | \bpage\snot\sfound\b | \b(?:your|this)\sbrowser\s(?:is|does|isn't|doesn't)\b""")


def _said_something(text: str) -> str:
    """`text` without the sentences a page has in place of a story."""
    if not _NOTHING.search(text or ""):
        return text
    return " ".join(x for x in re.split(r"(?<=[.!?])\s+", text) if not _NOTHING.search(x))


def _when(text: Optional[str]) -> float:
    try:
        return parsedate_to_datetime(text or "").timestamp()
    except (TypeError, ValueError, IndexError):
        return 0.0


def gather(number: int, cfg: Optional[Dict[str, Any]] = None, fetch=None) -> Dict[str, Any]:
    """Ask every feed, and keep what there is to run. A section whose feeds do not answer
    keeps the stories it had."""
    import teletext_feeds
    cfg = cfg or load(number)
    now, on_ = time.time(), [sec for sec in cfg["sections"] if sec["on"]]
    feeds = [f for sec in on_ for f in sec["feeds"]]
    if fetch:
        answers = [fetch(f) for f in feeds]
    else:
        with ThreadPoolExecutor(4) as some:                 # one that is slow to answer holds up few
            answers = list(some.map(teletext_feeds._fetch_one_feed, feeds))
    # Only now what there is: a story may have been written or filmed while the feeds were asked.
    with _lock:
        return _gathered(number, cfg, on_, answers, now)


def _gathered(number: int, cfg: Dict[str, Any], on_: List[Dict[str, Any]], answers: List[Any], now: float) -> Dict[str, Any]:
    old = stories(number)
    before = {s["id"]: s for s in old["items"]}
    out: List[Dict[str, Any]] = []
    answered, oldest, rests = False, _OLDEST[looks.of(cfg)], _RESTS[looks.of(cfg)]
    for sec in on_:
        skip = [w.lower() for w in (*cfg["skip"], *sec["skip"])]
        got, answers = [a or [] for a in answers[:len(sec["feeds"])]], answers[len(sec["feeds"]):]
        answered = answered or any(got)
        fresh: List[Dict[str, Any]] = []
        for i in range(max([len(g) for g in got] or [0])):          # the first of each feed, then the second
            for g in got:
                if i >= len(g):
                    continue
                it = g[i]
                if _to_watch(it) or _live(it):
                    continue
                title, text = _words(it["title"], 160), _said_something(_words(it.get("description"), 700))
                at = _when(it.get("at"))
                if any(w in f"{title} {text}".lower() for w in skip) or (at and now - at > (_LIGHT if sec["id"] == FINALLY else oldest)) or any(alike(title, s["title"], text, s["text"]) for s in out + fresh):
                    continue
                sid = _key(it.get("link") or title)[:12]
                was = before.get(sid) or {}
                story = {"id": sid, "section": sec["id"], "title": title, "text": text, "source": it.get("source") or "", "link": it.get("link") or "",
                         "picture": it.get("picture") or "", "at": at or was.get("at") or now}
                if (was.get("title"), was.get("text")) == (title, text):
                    story.update({k: was[k] for k in ("script", "film") if was.get(k)})
                fresh.append(story)
        if not any(got):
            fresh = [s for s in old["items"] if s["section"] == sec["id"] and now - s.get("at", 0) < 3 * oldest and not s["id"].startswith("own-")]
        # Some over, for when one is hidden; but the top stories are of everything, and what they
        # have no room for is left for its own section: the tennis had none (1 January 2027).
        fresh = fresh[:sec["stories"] * (1 if sec["id"] == "top" else 2) + (0 if sec["id"] == "top" else 4)]
        # One that has been read and filmed stays for a while after its feed has dropped it, unless the story has moved on.
        ids = {s["id"] for s in out + fresh}
        fresh += [{**s, "past": True} for s in old["items"] if s["section"] == sec["id"] and s["id"] not in ids and s.get("film") and not _to_watch(s) and not _live(s) and now - s.get("at", 0) < rests
                  and not any(w in f"{s['title']} {s['text']}".lower() for w in skip) and not any(alike(s["title"], x["title"], s["text"], x["text"]) for x in out + fresh)]
        out += fresh
    have = {"at": now if answered else old["at"], "tried": now, "items": out}
    _write(home(number) / "stories.json", have)
    return have


def keep(number: int, story: Dict[str, Any]) -> None:
    """A story's words once written, and its film once made."""
    with _lock:
        have = stories(number)
        for s in have["items"]:
            if s["id"] == story["id"] and (s["title"], s["text"]) == (story["title"], story["text"]):
                s.update({k: story[k] for k in ("script", "film") if story.get(k)})
        _write(home(number) / "stories.json", have)


def running_order(number: int, cfg: Optional[Dict[str, Any]] = None, today: str = "") -> List[Dict[str, Any]]:
    """The stories to run, section by section: what the owner put at the top, their own,
    then the feed's order, today's before yesterday's; without the hidden ones."""
    cfg = cfg or load(number)
    today = today or time.strftime("%Y-%m-%d")
    own = [{**o, "source": "", "link": ""} for o in cfg["own"] if not o.get("until") or o["until"] >= today]
    have = [s for s in stories(number)["items"] if s["id"] not in cfg["hidden"] and not s.get("past")]
    top = {i: n for n, i in enumerate(cfg["top"])}
    out = []
    for sec in cfg["sections"]:
        if sec["on"]:
            mine = [s for s in own + have if s.get("section") == sec["id"]]
            mine.sort(key=lambda s: (top.get(s["id"], 999), is_old(s, cfg)))    # the sort keeps the order of the rest
            out += [{**s, "section_title": sec["title"]} for s in mine[:max(_running(sec), sum(s["id"] in top for s in mine))]]
    return out


def pool(number: int, order: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The stories with a film that are not in `order` any more: pushed down by newer ones, or out of their feed."""
    have, titles = {s["id"] for s in order}, {s["id"]: s["title"] for s in cfg["sections"] if s["on"]}
    rests, oldest, now = _RESTS[looks.of(cfg)], _OLDEST[looks.of(cfg)], time.time()
    return [{**s, "section_title": titles[s["section"]]} for s in stories(number)["items"]
            if s.get("film") and s.get("script") and s["id"] not in have and s["id"] not in cfg["hidden"] and s["section"] in titles and now - s.get("at", 0) < (rests if s.get("past") else oldest)]


def shown(number: int, more: Any = None) -> Dict[str, int]:
    """How many half hours each story has been told in; `more` are the ones it has just been told in."""
    f = home(number) / "shown.json"
    try:
        have = {str(k): int(v) for k, v in json.loads(f.read_text()).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        have = {}
    if more:
        there = {s["id"] for s in stories(number)["items"]} | set(more)
        have = {k: v for k, v in have.items() if k in there or k.startswith("own-")}
        for k in more:
            have[k] = have.get(k, 0) + 1
        _write(f, have)
    return have


def others(number: int, order: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """What the feeds had besides the stories of `order`: for the news in brief."""
    have, titles = {s["id"] for s in order}, {s["id"]: s["title"] for s in cfg["sections"] if s["on"] and s["amount"] >= NORMAL}
    return [{**s, "section_title": titles[s["section"]]} for s in stories(number)["items"] if s["id"] not in have and s["id"] not in cfg["hidden"] and not s.get("past") and s["section"] in titles]


def leads(order: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The stories for the headlines: what was put at the top, then the first of each
    section in turn, the first section twice as often, and no two on one subject."""
    top = [s for s in order if s["id"] in cfg["top"]]
    few = {s["id"] for s in cfg.get("sections", ()) if s["amount"] < 2}         # hardly wanted, so never a headline of its own accord
    def turns(old: bool) -> List[List[Dict[str, Any]]]:
        by: Dict[str, List[Dict[str, Any]]] = {}
        for s in order:
            if s["section"] != FINALLY and s["section"] not in few and (old or not is_old(s, cfg)):
                by.setdefault(s["section"], []).append(s)
        rows = list(by.values())
        return (rows[:1] + rows[1:2] + rows[:1] + rows[2:]) * 3
    out = list(top)
    for turn in turns(False) + turns(True):                 # an old one only if there is nothing else
        nxt = next((s for s in turn if s not in out and not any(len(_gist(s["title"]) & _gist(o["title"])) >= 3 for o in out)), None)
        if nxt and len(out) < cfg["headlines"]:
            out.append(nxt)
    return out[:cfg["headlines"]]


# ----------------------------------------------------------------------- words
_MANY = {"k": "thousand", "m": "million", "mn": "million", "bn": "billion", "tn": "trillion"}
_COIN = {"£": "pounds", "$": "dollars", "€": "euros"}


def _oclock(m: "re.Match") -> str:
    """18:30 as it is said: 6 30 pm."""
    h, mins = int(m[1]), m[2]
    if h == 0 or h > 12:
        return f"{h % 12 or 12}{'' if mins == '00' else ' ' + mins} {'am' if h == 0 else 'pm'}"
    return f"{h} o'clock" if mins == "00" else f"{h} {mins}"


def spoken(text: str) -> str:
    """A feed's words as they are said."""
    t = re.sub(r"[\"“”«»]|(?<!\w)['‘]|['’](?!\w)", "", _words(text, 2000)).replace("’", "'")
    t = re.sub(r"([£$€])\s?(\d[\d,]*(?:\.\d+)?)(?:\s?((?i:bn|tn|mn|m|k|thousand|million|billion|trillion))\b)?", lambda m: " ".join(x for x in (m[2].replace(",", ""), _MANY.get((m[3] or "").lower(), (m[3] or "").lower()), _COIN[m[1]]) if x), t)
    t = re.sub(r"(?i)(\b(?:above|below|over|under|within|altitude of|depth of|height of) (?:about |around |the )?\d[\d,.]*)\s?m\b(?! (?:people|households|homes|users|customers))|(\d)\s?m(?= (?:high|deep|long|tall|wide|above|below|away|down|up|off|across|apart|clear|short|cliff|drop|fall|waves?|ravine|slope|pool|sprint|hurdles|relay|race|final|freestyle|butterfly|backstroke|breaststroke)\b)",
               lambda m: f"{m[1] or m[2]} metres", t)
    t = re.sub(r"(\d(?:\.\d+)?)(bn|tn|mn|m|k)\b", lambda m: f"{m[1]} {_MANY[m[2]]}", t)
    t = re.sub(r"\b([01]?\d|2[0-3]):([0-5]\d)\b(?![:.]\d)", _oclock, t)
    t = re.sub(r"\b(?:[A-Z]\.){2,}", lambda m: " ".join(m[0].replace(".", "")), t)
    t = re.sub(r"(\d),(\d{3})", r"\1\2", t)
    for a, b in ((r"(?<![\w.])[-−](?=\d)", "minus "), (r"%", " percent"), (r"(?<=\d)\s?mph\b", " miles per hour"), (r"(?<=\d)\s?mm\b", " millimetres"), (r"(?<=\d)\s?cm\b", " centimetres"), (r"(?<=\d)\s?km\b", " kilometres"), (r"(?<=\d)\s?kg\b", " kilograms"), (r"°C?\b|°|(?<=\d)C\b", " degrees"), (r"\s?&\s?", " and "), (r"\bvs?\.?\s", "versus "),
                 # A voice stumbles at these, or reads the line as two: a score, a range, a time, then every other dash, colon and bracket.
                 (r"(?<=\d)\s?[–—-]\s?(?=\d(?!\d))", " "), (r"(?<=\d)\s?[–—-]\s?(?=\d)", " to "), (r"(?<=\d):(?=\d)", " "),
                 (r"\s[–—-]+\s|[–—]|-{2,}|[:;()\[\]{}|]|…|\.{2,}", ", "), (r"(?<=\w)-(?=\w)", " "), (r"[/*_#~<>\\•]", " "), (r"\bUK's\b", "U K's"), (r"\bUK\b", "U K"), (r"\bUS\b", "U S"), (r"\bEU\b", "E U")):
        t = re.sub(a, b, t)
    t = re.sub(r"\s*,(?:\s*,)+", ",", re.sub(r"\s+", " ", t))
    t = re.sub(r"\s*,\s*([.!?])", r"\1", re.sub(r"([.!?])\s*,", r"\1", re.sub(r"\s+([,.!?])", r"\1", t))).strip(" ,-–—")
    return t if not t or t[-1] in ".!?" else t + "."


def plain(story: Dict[str, Any]) -> Dict[str, Any]:
    """The words when nobody rewrites them: the feed's own summary."""
    title, text = story["title"], story.get("text") or ""
    if _gist(text) <= _gist(title):             # it only says the headline again, and that is read before it
        text = ""
    return {"head": short(title), "facts": [], "read": spoken(text if len(text.split()) >= 9 else f"{title}. {text}".strip()), "by": "feed"}


def in_brief(story: Dict[str, Any]) -> List[str]:
    """What is said with a page of news in brief: its headline, and then the summary. That
    alone made no sense: "The blast, which appears to be accidental" (2 January 2027)."""
    p, text = plain(story), story.get("text") or ""
    if len(text.split()) < 9 or _gist(text) <= _gist(story["title"]):
        return [p["read"]]                      # which begins with the headline
    return [spoken((story.get("script") or p)["head"]), p["read"]]


def light(story: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    """One of the "and finally" stories: to be told, with pictures, and never in brief. (On a
    sports channel that section is the other sports, which will do in brief.)"""
    return story["section"] == FINALLY and looks.of(cfg) == looks.NEWS


def to_film(order: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The order to make the reports in: the headlines', two lighter ones to end on, then one
    from each section in turn. Section by section, the last ones had none for hours after
    the news was cleared out, and were all in the news in brief (2 January 2027)."""
    first = leads(order, cfg)
    first += [s for s in order if s["section"] == FINALLY and s not in first][:2]
    nth: Dict[str, int] = {}
    turns = []
    for s in order:
        if s not in first:
            nth[s["section"]] = nth.get(s["section"], 0) + 1
            turns.append((nth[s["section"]], s))
    return first + [s for _, s in sorted(turns, key=lambda x: x[0])]


def short(title: str, most: int = 84) -> str:
    """A headline that fits: cut at a comma, a dash or a colon if it must be."""
    t = re.sub(r"\s+[-|–]\s+(BBC|Sky|Reuters|AP|Guardian)\b.*$", "", _words(title, 200))
    if len(t) <= most:
        return t
    # Its first sentence, or to where something is added to it. Cut by length alone, one was read
    # out as "parts of UK on New"; at any comma, another was "For the First Time".
    for cut, least in ((r"(?<=[a-z0-9])[.!?]['’]?\s", 18), (r"\s[–—-]\s", 18), (r"[:;]\s", 18), (r",\s", 30)):
        part = re.split(cut, t)[0]
        if least <= len(part) <= most:
            return part + ("'" if part.count(" '") > len(re.findall(r"\w[.,!?]?'(?!\w)", part)) else "")
    for cut in ("as|after|amid|while|when|following|ahead of|thanks to", "by|for|with|from|in|on|between|behind|beneath|near"):
        ends = [m.start() for m in re.finditer(rf"\s(?:{cut})\s", t, re.I) if 30 <= m.start() <= most]
        if ends:
            return t[:ends[-1]]
    return t[:most].rsplit(" ", 1)[0] + "…"


_ASK = """You write the news for a British television channel. Rewrite the story below in your own words, using ONLY facts that are in it. Add nothing, guess nothing, and give no opinion. Write in British English.

Answer with exactly these five lines and nothing else:
HEAD: a headline of at most seven words
FACT: one short fact for the screen, at most eight words
FACT: another short fact, at most eight words
FACT: a third short fact, at most eight words
READ: the news itself, ready to be read out, on one line: {how}

READ is spoken by a machine, so write it for the ear: short, whole sentences that end in full stops. Put a comma wherever a newsreader would take a breath, and between the things and the people in a list. Use no colons, semicolons, dashes, hyphens, brackets, slashes, quotation marks, symbols or lists in it, and no abbreviations but the best known. Say who is speaking before what they said.
"""
_SCORES = "If it is about a match or a race that is over, say who won, and the score or the time, in the first sentence. A score is the one thing that may have a hyphen in it, as in 2-1."
_FULL = "the full story in seven to ten plain sentences, 110 to 150 words. Say what happened first, then the detail, who said what, the background, and what happens next."
_THIN = "one to three plain sentences, no more than {n} words. There is very little in this story: say only that, and stop."
STORY = "\nSTORY\n"
CHECKS = "2"                                # of what comes back: others, and the stories are written again
SOURCE_MOST = 6000                          # letters of a story that the writer is given


def _most(source: str) -> int:
    """How many words can be made of a source without making any of it up."""
    return max(25, min(230, round(len(source.split()) * 0.85)))


def instructions(cfg: Dict[str, Any], source: Optional[str] = None) -> str:
    """What the writer is told: the rules, and after them what the owner asks for. Asked for a
    minute's reading from a summary of two lines, it invented the rest (1 January 2027)."""
    own = str(cfg.get("writing") or "").strip()
    n = 230 if source is None else _most(source)
    ask = _ASK if looks.of(cfg) == looks.NEWS else _ASK.replace("You write the news for", "You write the sports news for").replace("READ is spoken", _SCORES + "\n\nREAD is spoken", 1)
    return ask.replace("{how}", _FULL if n >= 130 else _THIN.replace("{n}", str(n)) if n < 60 else f"the story in plain sentences, no more than {n} words, and fewer if that says it all.") + (f"\nThe station also asks for this, wherever it does not go against the rules above:\n{own}\n" if own else "") + STORY


def _numbers(text: str) -> set:
    return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,.]*", text)}


_SPELT = {w: n for n, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_SPELT.update({w: 10 * n for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)})
_HEDGE = r"at least|at most|more than|fewer than|less than|up to|as many as|about|around|nearly|almost|roughly|approximately|an estimated|over|under"
_FIGURE = r"(?<![\w.,£$€-])([£$€]?)(\d[\d,]*(?:\.\d+)?|" + "|".join(_SPELT) + r")(?![\w,.-]*\w)"


def _value(n: str) -> str:
    return str(_SPELT.get(n.lower(), n.replace(",", "")))


def hedged(words: str, source: str) -> str:
    """`words` with "at least" and its like put back before a figure that never goes without
    it in the source: "At least 60 dead" had come back from the writer as "Sixty dead"."""
    given: Dict[str, Optional[str]] = {}
    for m in re.finditer(rf"(?:\b({_HEDGE})\s+)?{_FIGURE}", source, re.I):
        n, how = m[2] + _value(m[3]), (m[1] or "").lower()
        given[n] = how if how and given.get(n, how) else None

    def put(m: "re.Match") -> str:
        how = given.get(m[1] + _value(m[2]))
        before = words[:m.start()].rstrip()
        if not how or re.search(rf"(?:\b(?:{_HEDGE}|the|all|those|these|its|their|his|her|another|other|first|last|next|aged|number|least|than)|[:/])$", before, re.I):
            return m[0]
        start = not before or before[-1] in ".!?"
        n = m[1] + (m[2].lower() if start and m[2].lower() in _SPELT else m[2])
        return f"{how.capitalize() if start else how} {n}"
    return re.sub(_FIGURE, put, words, flags=re.I)


_COMMON = frozenset("""the a an it its he she they his her their this that these those in on at by for from with after before as and but or if when while
 police officials ministers government one two three four five six seven eight nine ten new more most many some no not there here what who how why mr mrs ms dr
 today tomorrow yesterday tonight monday tuesday wednesday thursday friday saturday sunday january february march april may june july august september october november december
 britain british about according all also an another around both during each every few following further however i it's last later meanwhile now only other over people
 residents since several so still such than then under until up we workers you experts scientists researchers fans families campaigners critics""".split())


def _unaccented(text: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))


def unsupported(words: str, source: str) -> Optional[str]:
    """Something in `words` that is not in `source`: a figure, or a name. None if all of it is."""
    words, source = _unaccented(words), _unaccented(source)
    extra = _numbers(words) - _numbers(source)
    if extra:
        return f"the figure {sorted(extra)[0]}"
    have = source.lower()
    for name in re.findall(r"\b[A-Z][\w'’-]+", words):
        bare = re.sub(r"['’]s?$", "", name).lower()
        if bare not in _COMMON and bare not in have and bare.rstrip("s") not in have:
            # A capital only because it begins a sentence or a line is no name.
            if re.search(r"(?:^|\n|[.!?:] +)" + re.escape(name) + r"\b", words) and not re.search(r"[^.!?:\n ] +" + re.escape(name) + r"\b", words):
                continue
            return f"the name {name}"
    return None


def _borne_out(fact: str, source: str) -> bool:
    """Is a fact for the screen said in one sentence of the source? Made of pieces from two, it
    can be wrong with every word of it right: a law "starts January 2009" when that is a birthday."""
    want = _gist(fact)
    return bool(want) and any(len(want & _gist(s)) / len(want) >= 0.8 and not surer(fact, s) for s in re.split(r"(?<=[.!?])\s+|\n", source))


_DOUBT = re.compile(r"\b(?:could|may|might|if|not|never|no|denie[sd]|deny|alleged(?:ly)?|reportedly|accused|suspected|feared|claims?|close to|nearly|almost|risks?|plans?|predicted|expected)\b|n['’]t\b")


def surer(words: str, source: str) -> bool:
    """Do `words` say outright what the source only says may be so, or says is not? "Could have
    lost sight" had come back from the writer as "lost sight" (1 January 2027)."""
    return bool(_DOUBT.search(source)) and not _DOUBT.search(words[:1].lower() + words[1:])


def _stems(text: str) -> set:
    return {w[:5] for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _SMALL and w not in _COMMON and w not in ("said", "says", "that", "than", "were", "been", "being")}


_RELATION = r"(sisters?|brothers?|mother|father|mum|dad|parents|family|families|sons?|daughters?|wife|husband|partner|widow|widower|children|girlfriend|boyfriend|fianc[eé]e?|friends?|uncle|aunt|grandmother|grandfather)"
_SAYS = re.compile(r"^(?:the )?(?:newsreader|news reader|presenter|narrator|announcer|reader|story|article)\b[^,.]{0,24}?\b(?:says|said|reports|reported|states|tells us)(?: that)?[ ,]+", re.I)


def related(sentence: str, source: str) -> str:
    """`sentence` with "her sisters" and the like made to be whose the source says they are, or
    nothing if it does not say. A victim's sisters had been made the killer's (1 January 2027)."""
    wrong = False

    def whose(m: "re.Match") -> str:
        nonlocal wrong
        if re.search(rf"\b{m[1]}\s+(?:[\w-]+\s+)?{m[3]}\b", source, re.I):
            return m[0]
        owners = set(re.findall(rf"\b([A-Z][\w-]+(?: [A-Z][\w-]+)*['’]s?)\s+(?:[\w-]+\s+)?{m[3]}\b", source))
        if len(owners) != 1:
            wrong = True
            return m[0]
        return f"{owners.pop().replace('’', chr(39))} {m[2] or ''}{m[3]}"
    out = re.sub(rf"\b(his|her|their)\s+([\w-]+\s+)?{_RELATION}\b", whose, sentence, flags=re.I)
    return "" if wrong else out


def titled(head: str, title: str) -> str:
    """The writer's headline, if it is the source's in fewer words; otherwise the source's own."""
    want = _stems(head)
    return head if not surer(head, title) and want and len(want & _stems(title)) / len(want) >= 0.5 else short(title)


def borne_out(read: str, source: str) -> str:
    """`read` without the sentences that hardly share a word with the source: those are the
    writer's own ideas, with no name or figure in them to be caught by."""
    have, kept, told = _stems(source), [], set()
    for s in re.split(r"(?<=[.!?])\s+", read):
        s = _SAYS.sub("", s)
        s = related(s[:1].upper() + s[1:], source) or logger.info("News: left out, as the source does not say whose: %s", s[:120])
        if not s:
            continue
        if re.search(r"\bI\b|\b(?:[Mm]y|[Mm]yself|[Ww]e|[Oo]ur|[Oo]urselves)\b", s) and not re.search(r"\b(?:said|says|told|asked|added|wrote|according)\b.*\b(?:I|my|we|our)\b", s):
            logger.info("News: left out, as it is the reporter's own or nobody is said to say it: %s", s[:120])
            continue
        same = " ".join(re.findall(r"\w+", s.lower()))
        if same in told:                        # it can go round and round: three sentences, four times over
            continue
        told.add(same)
        want = _stems(s)
        if len(want) < 2 or len(want & have) / len(want) >= 0.5:
            kept.append(s)
        else:
            logger.info("News: left out, as the source does not say it: %s", s[:120])
    return " ".join(kept)


_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"


def paused(words: str, source: str) -> str:
    """`words` with the commas of its lists put back where the source has them: "Ireland France
    and Italy" was read out as one long name."""
    for a, b in set(re.findall(r"(?=\b([A-Z0-9][\w'’-]*), ([A-Z0-9][\w'’-]*))", source)):
        words = re.sub(rf"(?<![\w'’-]){re.escape(a)} (?={re.escape(b)}(?![\w'’-]))", f"{a}, ", words)
    for a, b in set(re.findall(r", ([A-Z][\w'’-]*) and ([A-Z][\w'’-]*)", source)):     # and the end of one
        words = re.sub(rf"(?<![\w'’-]){re.escape(a)} (?={re.escape(b)}(?![\w'’-]))", f"{a} and ", words)
    return re.sub(rf"\b((?:{_MONTHS}) \d{{1,2}}|\d{{1,2}} (?:{_MONTHS})) (?=(?:{_MONTHS}) \d|\d{{1,2}} (?:{_MONTHS}))", r"\1, ", words)


def read_back(reply: str, source: str) -> Dict[str, Any]:
    """The writer's answer as a script. ValueError says what is wrong with it."""
    got: Dict[str, List[str]] = {"HEAD": [], "FACT": [], "READ": []}
    last = None
    for row in str(reply or "").splitlines():
        m = re.match(r"\W*(HEAD|FACT|READ)\w*\W*:\s*(.*)", row.strip(), re.I)
        if m:
            last = m[1].upper()
            got[last].append(m[2].strip())
        elif last == "READ" and row.strip():
            got["READ"][-1] += " " + row.strip()
    tidy = lambda t: _words(re.sub(r"[*_#`]+", "", t), 1800).strip(" \"“”")          # noqa: E731
    head, read = tidy((got["HEAD"] or [""])[0]).rstrip("."), tidy((got["READ"] or [""])[0])
    facts = [tidy(f).rstrip(".") for f in got["FACT"] if f][:3]
    head, read, facts = hedged(head, source), hedged(read, source), [hedged(f, source) for f in facts]
    if _NOTHING.search(f"{head}. {read}"):
        raise ValueError("it says that a page is not there, which is not news")
    if not head or not read:
        raise ValueError("it did not answer in the form asked for")
    wrong = unsupported("\n".join((head, *facts, read)), source)
    if wrong:
        raise ValueError(f"it has {wrong}, which is not in the story")
    read = paused(borne_out(read, source), source)
    head, facts = paused(head, source), [paused(f, source) for f in facts]
    if not 14 <= len(read.split()) <= 230 or read[-1] not in ".!?":
        raise ValueError("what it wrote is too long, too short or not finished")
    if len(head) > 70:
        raise ValueError("the headline is too long")
    if len(read.split()) > _most(source) * 1.15:
        raise ValueError("it is longer than the story it is made from")
    return {"head": titled(head, source.split("\n", 1)[0]), "facts": [f for f in facts if 3 <= len(f) <= 60 and _borne_out(f, source)], "read": spoken(read), "by": "writer"}


def write(story: Dict[str, Any], cfg: Dict[str, Any], ask=None, article=None) -> Dict[str, Any]:
    """The story's script: {head, facts, read, by}."""
    if story["id"].startswith("own-"):
        return {"head": short(story["title"], 70), "facts": [], "read": spoken(story["text"]), "by": "you"}
    if cfg["writer"]:
        try:
            import teletext_feeds
            article = article or teletext_feeds._fetch_article_text
            body = [p for p in map(_said_something, article(story.get("link") or "")) if len(p) > 50][:20]
            source = "\n".join([story["title"], story.get("text") or "", *body])[:SOURCE_MOST]
            said = instructions(cfg, source) + source
            try:
                return read_back((ask or _ask)(said), source)
            except ValueError as e:             # there is more to get wrong in a longer one: one more go, told what was
                return read_back((ask or _ask)(f"{said}\n\nYour last answer could not be used: {e}. Write it again without that."), source)
        except ValueError as e:
            logger.info("News: the writer's %r was not used: %s", story["title"][:50], e)
        except _NoWriter:
            pass
        except Exception as e:  # noqa: BLE001 - the feed's own words will do
            logger.warning("News: no script from the writer for %r: %s: %s", story["title"][:50], type(e).__name__, e)
    return plain(story)


class _NoWriter(Exception):
    """There is none, or none that answers."""


def share_writer(number: int) -> Optional[int]:
    """A news channel with no script writer of its own is given the one another channel has.
    That channel's number, or None if it had one already or there is none to share."""
    import channels
    import voiceover_config
    with channels.scoped(number):
        if (voiceover_config.load_voiceover_config().get("script_generation") or {}).get("enabled"):
            return None
    for c in channels.list_channels():
        with channels.scoped(c["number"]):
            theirs = voiceover_config.load_voiceover_config().get("script_generation") or {}
        if c["number"] != number and theirs.get("enabled"):
            with channels.scoped(number):               # how it speaks is its own: only who is asked
                voiceover_config.save_voiceover_config({"script_generation": {k: v for k, v in theirs.items() if k not in ("system_prompt", "temperature")}})
            logger.info("News: channel %s shares channel %s's script writer", number, c["number"])
            return c["number"]
    return None


def _ask(prompt: str) -> str:
    """One answer from the channel's script writers, the preferred one first."""
    import script_writers
    import voiceover_config
    from playout import llm_script
    cfg = voiceover_config.load_voiceover_config().get("script_generation") or {}
    if not cfg.get("enabled"):
        raise _NoWriter()
    fails, rest = llm_script._breaker_limits(cfg)
    for w in script_writers.in_order(cfg):
        if llm_script._breaker_is_open(w["base_url"], fails, rest):
            continue
        try:
            reply = llm_script._ask({**w, "temperature": 0.3}, {"prompt": prompt, "most": 700}, {**cfg, "timeout_s": max(90.0, float(cfg.get("timeout_s") or 0))})
            llm_script._breaker_note(w["base_url"], True, fails, rest)
            return reply
        except Exception as e:  # noqa: BLE001
            logger.warning("News: %s did not answer: %s", w["name"], type(e).__name__)
            llm_script._breaker_note(w["base_url"], False, fails, rest)
    raise _NoWriter()
