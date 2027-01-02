"""What a channel's teletext service is made of.

A service is a list of SECTIONS, in the order they stand on the contents page:
what is on now, the listings, headlines from a feed, the weather, a quiz, a
joke a day. Every channel chooses its own (teletext_config's "sections"), and
each section has its own page number, title and colour, so a children's channel
need carry no news and a film channel no sport. Any number of feeds can stand
side by side, each with its own addresses.

A channel set up before sections existed has none saved: it gets the five fixed
ones it has always had, made from its old settings (`_as_it_was`), until
somebody saves a list. A new one begins from one of the SETS ("set").
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

COLOURS = ("red", "green", "yellow", "blue", "magenta", "cyan", "white")
CONTENTS = 100
MOST_STORIES = 49
MOST_SECTIONS = 24

# `span`: how many page numbers it takes up, from its own.
KINDS: Dict[str, Dict[str, Any]] = {
    "now_next": {"label": "On now and next", "about": "What is on this channel now, and what follows.",
                 "title": "NOW AND NEXT", "page": 101, "span": 1, "colour": "cyan", "many": False},
    "listings": {"label": "Today's listings", "about": "The whole day's programmes, from the schedule.",
                 "title": "TODAY'S TV", "page": 200, "span": 1, "colour": "green", "many": False},
    "highlights": {"label": "Coming up this week", "about": "Films, evening programmes, or titles with words you choose, picked out of the week's schedule.",
                   "title": "THIS WEEK", "page": 210, "span": 1, "colour": "magenta", "many": True},
    "feed": {"label": "Headlines from the internet", "about": "News, sport, films, music or anything else with an RSS feed: a page of headlines and a page for each story.",
             "title": "HEADLINES", "page": 300, "span": MOST_STORIES + 1, "colour": "red", "many": True},
    "weather": {"label": "Weather", "about": "The forecast for a place you choose, and a map.",
                "title": "WEATHER", "page": 400, "span": 1, "colour": "blue", "many": False},
    "quiz": {"label": "Quiz", "about": "Questions answered with the four coloured buttons.",
             "title": "QUIZ", "page": 500, "span": 100, "colour": "magenta", "many": False},
    "daily": {"label": "One a day", "about": "Your own list of jokes, facts or sayings: a different one each day.",
              "title": "ONE A DAY", "page": 600, "span": 1, "colour": "yellow", "many": True},
    "page": {"label": "A page of your own", "about": "A page you have written under Pages, listed on the contents.",
             "title": "", "page": 110, "span": 1, "colour": "white", "many": True},
    "about": {"label": "About this channel", "about": "Its name, number, hours and how to use the service.",
              "title": "ABOUT US", "page": 700, "span": 1, "colour": "cyan", "many": False},
}

# Public feeds to pick from. Any other address can be typed in.
FEEDS: List[Dict[str, str]] = [
    {"name": "BBC News", "url": "https://feeds.bbci.co.uk/news/rss.xml"},
    {"name": "BBC World", "url": "https://feeds.bbci.co.uk/news/world/rss.xml"},
    {"name": "BBC Business", "url": "https://feeds.bbci.co.uk/news/business/rss.xml"},
    {"name": "BBC Science", "url": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml"},
    {"name": "BBC Technology", "url": "https://feeds.bbci.co.uk/news/technology/rss.xml"},
    {"name": "BBC Entertainment", "url": "https://feeds.bbci.co.uk/news/entertainment_and_arts/rss.xml"},
    {"name": "BBC Sport", "url": "https://feeds.bbci.co.uk/sport/rss.xml"},
    {"name": "BBC Football", "url": "https://feeds.bbci.co.uk/sport/football/rss.xml"},
    {"name": "BBC Cricket", "url": "https://feeds.bbci.co.uk/sport/cricket/rss.xml"},
    {"name": "BBC Rugby Union", "url": "https://feeds.bbci.co.uk/sport/rugby-union/rss.xml"},
    {"name": "BBC Tennis", "url": "https://feeds.bbci.co.uk/sport/tennis/rss.xml"},
    {"name": "BBC Formula 1", "url": "https://feeds.bbci.co.uk/sport/formula1/rss.xml"},
    {"name": "Newsround", "url": "https://feeds.bbci.co.uk/newsround/rss.xml"},
    {"name": "Sky News UK", "url": "https://feeds.skynews.com/feeds/rss/uk.xml"},
    {"name": "Evening Standard", "url": "https://www.standard.co.uk/news/rss"},
    {"name": "Evening Standard Sport", "url": "https://www.standard.co.uk/sport/rss"},
    {"name": "Guardian UK", "url": "https://www.theguardian.com/uk-news/rss"},
    {"name": "Guardian World", "url": "https://www.theguardian.com/world/rss"},
    {"name": "Euronews", "url": "https://www.euronews.com/rss"},
    {"name": "Guardian Film", "url": "https://www.theguardian.com/film/rss"},
    {"name": "Guardian Music", "url": "https://www.theguardian.com/music/rss"},
    {"name": "Guardian Culture", "url": "https://www.theguardian.com/uk/culture/rss"},
    {"name": "NPR News (US)", "url": "https://feeds.npr.org/1001/rss.xml"},
    {"name": "CBS News (US)", "url": "https://www.cbsnews.com/latest/rss/main"},
    {"name": "ABC News (Aus)", "url": "https://www.abc.net.au/news/feed/51120/rss.xml"},
    {"name": "NASA", "url": "https://www.nasa.gov/feed/"},
]
_FEED = {f["name"]: f for f in FEEDS}


def _feed(title: str, page: int, *names: str, colour: str = "red", **more: Any) -> Dict[str, Any]:
    return {"kind": "feed", "title": title, "page": page, "colour": colour,
            "feeds": [dict(_FEED[n]) for n in names], "stories": 12, **more}


_JOKES = [
    ["Why did the television cross the road?", "It wanted to be a wide screen."],
    ["What do you call a bear with no teeth?", "A gummy bear."],
    ["Why was six afraid of seven?", "Because seven, eight, nine."],
    ["What is brown and sticky?", "A stick."],
    ["What do you get if you cross a snowman with a dog?", "Frostbite."],
    ["Why can't a bicycle stand up by itself?", "It is two tyred."],
    ["What do you call a fish with no eyes?", "A fsh."],
    ["Where do cows go on a Saturday night?", "To the moo-vies."],
    ["What do elves learn at school?", "The elf-abet."],
    ["Why did the biscuit go to the doctor?", "It was feeling crumbly."],
    ["What has four wheels and flies?", "A dustcart."],
    ["What do you call a sleeping dinosaur?", "A dino-snore."],
    ["How do you make an octopus laugh?", "Ten tickles."],
    ["What did one wall say to the other wall?", "Meet you at the corner."],
]
_FILM_FACTS = [
    "Silent films were hardly ever silent. There was a pianist, an organ or a whole orchestra in the pit.",
    "Sound film settled on 24 pictures a second. British television shows it at 25, so a film runs a little short.",
    "The first feature-length talkie with sung and spoken parts, The Jazz Singer, opened in October 1927.",
    "The first Academy Awards, in May 1929, were over in about a quarter of an hour.",
    "A reel of 35 mm film runs for about eleven minutes at sound speed, or a thousand feet.",
    "The black dots at the top right of an old film told the projectionist to start the next reel.",
    "CinemaScope arrived with The Robe in 1953, to give people a reason to leave the television at home.",
    "Foley artists, who make footsteps and rustles for films, are named after Jack Foley of Universal.",
    "Technicolor's famous three-strip camera ran three films at once, one for each colour.",
    "A clapperboard marks the picture and the sound at the same moment, so that they can be joined up later.",
]
_LATE = [
    "A kettle, a lamp and somebody still up: the night has always been good company.",
    "The night shift keeps the lights on for everybody else. If that is you, this page is yours.",
    "Nothing looks as large in the morning as it does at three.",
    "Somewhere it is lunchtime.",
    "The stars you can see tonight set off a long time ago. There is no hurry.",
    "Radio amateurs used to say that the best signals come after midnight.",
    "Turn the sound down a little. The small hours are listening.",
    "Tomorrow is only today with the washing-up done.",
]
_CHILD_QUIZ = {"title": "QUIZ", "intro": ["Four coloured buttons. Four answers.", "Only one of them is right!", "", "Get it wrong and you can have another go."], "questions": [
    {"question": "How many legs does a spider have?", "answers": ["Six", "Eight", "Ten", "A hundred"], "correct": 1},
    {"question": "What do caterpillars turn into?", "answers": ["Butterflies or moths", "Bees", "Worms", "Beetles"], "correct": 0},
    {"question": "Which is the biggest planet going round the Sun?", "answers": ["Earth", "Mars", "Jupiter", "Saturn"], "correct": 2},
    {"question": "What do you get if you mix yellow and blue?", "answers": ["Orange", "Purple", "Brown", "Green"], "correct": 3},
    {"question": "What is a baby kangaroo called?", "answers": ["A cub", "A joey", "A kid", "A pup"], "correct": 1},
    {"question": "How many sides has a hexagon?", "answers": ["Five", "Six", "Seven", "Eight"], "correct": 1},
]}
_FILM_QUIZ = {"title": "FILM QUIZ", "intro": ["Settle into the one-and-nines.", "", "Every answer is on a coloured button."], "questions": [
    {"question": "Which colour are Dorothy's slippers in the 1939 film of The Wizard of Oz?", "answers": ["Silver", "Ruby red", "Emerald green", "Gold"], "correct": 1},
    {"question": "Who directed Psycho?", "answers": ["Orson Welles", "Billy Wilder", "Alfred Hitchcock", "David Lean"], "correct": 2},
    {"question": "In which city is most of Casablanca set?", "answers": ["Casablanca", "Paris", "Lisbon", "Cairo"], "correct": 0},
    {"question": "How many pictures a second does sound film run at?", "answers": ["16", "18", "24", "30"], "correct": 2},
    {"question": "Who wrote the music for Star Wars?", "answers": ["John Barry", "John Williams", "Ennio Morricone", "Bernard Herrmann"], "correct": 1},
]}

_ALWAYS = [{"kind": "now_next"}, {"kind": "listings"}]
_FILMS = {"kind": "highlights", "title": "FILMS THIS WEEK", "page": 210, "what": "films"}
_TONIGHT = {"kind": "highlights", "title": "EVENINGS THIS WEEK", "page": 220, "colour": "blue", "what": "evenings"}

# Ready-made sets to begin from. Whatever one leaves out can be added, and
# whatever it puts in can be taken away.
SETS: Dict[str, Dict[str, Any]] = {
    "general": {"label": "A bit of everything", "about": "Listings, films, news, sport, weather and a quiz.", "sections": [
        *_ALWAYS, _FILMS, _feed("NEWS", 300, "BBC News"), _feed("SPORT", 350, "BBC Sport", colour="green"),
        {"kind": "weather"}, {"kind": "quiz"}, {"kind": "about"}]},
    "children": {"label": "Children", "about": "Listings, a joke a day and an easy quiz. No news.", "quiz": _CHILD_QUIZ, "sections": [
        *_ALWAYS, {"kind": "daily", "title": "JOKE OF THE DAY", "items": _JOKES},
        {"kind": "quiz", "title": "QUIZ TIME"}, {"kind": "about"}]},
    "films": {"label": "Films", "about": "The week's films, film news, a film fact a day and a film quiz. No sport.", "quiz": _FILM_QUIZ, "sections": [
        *_ALWAYS, _FILMS, _feed("FILM NEWS", 300, "Guardian Film", colour="magenta"),
        {"kind": "daily", "title": "FILM FACT", "items": _FILM_FACTS}, {"kind": "quiz", "title": "FILM QUIZ"}, {"kind": "about"}]},
    "entertainment": {"label": "Entertainment", "about": "The week's evenings, showbusiness news and a quiz.", "sections": [
        *_ALWAYS, _TONIGHT, _feed("SHOWBUSINESS", 300, "BBC Entertainment", colour="magenta"), {"kind": "quiz"}, {"kind": "about"}]},
    "music": {"label": "Music", "about": "Listings, music news and the week's evenings.", "sections": [
        *_ALWAYS, _TONIGHT, _feed("MUSIC NEWS", 300, "Guardian Music", colour="magenta"), {"kind": "about"}]},
    "late": {"label": "Late night", "about": "Listings, films, the weather and a late thought. No news.", "sections": [
        *_ALWAYS, _FILMS, {"kind": "weather"}, {"kind": "daily", "title": "LATE THOUGHT", "colour": "blue", "items": _LATE}, {"kind": "about"}]},
    "seaside": {"label": "Easy-going", "about": "Listings, the weather, the week's films and a quiz. No news or sport.", "sections": [
        *_ALWAYS, {"kind": "weather"}, _FILMS, {"kind": "quiz"}, {"kind": "about"}]},
    "news": {"label": "News", "about": "Four pages of headlines, sport, weather and listings.", "sections": [
        *_ALWAYS, _feed("TOP STORIES", 300, "BBC News"), _feed("WORLD", 350, "BBC World", colour="blue"),
        _feed("BUSINESS", 600, "BBC Business", colour="yellow"), _feed("SPORT", 650, "BBC Sport", colour="green"),
        {"kind": "weather"}, {"kind": "about"}]},
    "sport": {"label": "Sport", "about": "Four pages of sport, from the top stories to motor racing, and listings. No weather.", "sections": [
        *_ALWAYS, _feed("TOP SPORT", 300, "BBC Sport", colour="green"), _feed("FOOTBALL", 350, "BBC Football", colour="green"),
        _feed("CRICKET", 600, "BBC Cricket", colour="yellow"), _feed("FORMULA 1", 650, "BBC Formula 1", colour="red"), {"kind": "about"}]},
    "small": {"label": "Just the listings", "about": "What is on now, and the day's programmes. Nothing from the internet.", "sections": [
        *_ALWAYS, {"kind": "about"}]},
}


def ready_made(set_id: str) -> List[Dict[str, Any]]:
    """The sections of one of the SETS, complete. ValueError if there is none."""
    if set_id not in SETS:
        raise ValueError("there is no such set of pages")
    return [_complete(s, i) for i, s in enumerate(SETS[set_id]["sections"])]


def _colour(value: Any, kind: str) -> str:
    return value if value in COLOURS else KINDS[kind]["colour"]


def _number(value: Any, least: int, most: int, otherwise: int) -> int:
    try:
        return max(least, min(most, int(value)))
    except (TypeError, ValueError):
        return otherwise


def _clean_feeds(raw: Any) -> List[Dict[str, str]]:
    out = []
    for f in raw if isinstance(raw, list) else []:
        url = str((f or {}).get("url") or "").strip() if isinstance(f, dict) else ""
        if url:
            out.append({"name": (str(f.get("name") or "").strip() or "News")[:20], "url": url})
    return out[:8]


def _complete(raw: Dict[str, Any], i: int = 0) -> Dict[str, Any]:
    """One section with every setting its kind has."""
    kind = raw["kind"]
    k = KINDS[kind]
    title = raw.get("title")
    s: Dict[str, Any] = {
        "id": str(raw.get("id") or f"{kind}-{i + 1}"), "kind": kind,
        "page": _number(raw.get("page"), 101, 899, k["page"]),
        "title": (str(title).strip() if title is not None else "")[:30] or k["title"],
        "colour": _colour(raw.get("colour"), kind),
        "on": raw.get("on", True) is not False,
        "listed": raw.get("listed", True) is not False,
    }
    if kind == "feed":
        s["feeds"] = _clean_feeds(raw.get("feeds"))
        s["stories"] = _number(raw.get("stories"), 1, MOST_STORIES, 12)
        s["skip"] = [str(w).strip()[:30] for w in raw.get("skip") or [] if str(w).strip()][:40]
    elif kind == "highlights":
        s["what"] = raw.get("what") if raw.get("what") in ("films", "evenings", "words") else "films"
        s["words"] = [str(w).strip()[:30] for w in raw.get("words") or [] if str(w).strip()][:40]
    elif kind == "daily":
        s["items"] = [_item(x) for x in raw.get("items") or [] if _item(x)[0]][:400]
    elif kind == "about":
        s["text"] = [str(line)[:78] for line in raw.get("text") or []][:14]
    elif kind == "weather":
        s["map"] = raw.get("map", True) is not False
    return s


def _item(raw: Any) -> List[str]:
    """A saying, or a joke and its answer: always [text, answer]."""
    pair = [raw, ""] if isinstance(raw, str) else list(raw or [""]) + [""]
    return [str(pair[0] or "").strip()[:400], str(pair[1] or "").strip()[:200]]


def span(section: Dict[str, Any]) -> Tuple[int, int]:
    """The first and last page numbers it uses."""
    return section["page"], section["page"] + KINDS[section["kind"]]["span"] - 1


def problem(raw: Any) -> Optional[str]:
    """What is wrong with a list of sections about to be saved, or None."""
    if not isinstance(raw, list):
        return "The sections must be a list."
    if len(raw) > MOST_SECTIONS:
        return f"A service can have {MOST_SECTIONS} sections at most."
    done: List[Dict[str, Any]] = []
    for i, r in enumerate(raw):
        if not isinstance(r, dict) or r.get("kind") not in KINDS:
            return f"Section {i + 1} is of no known kind."
        name = str(r.get("title") or KINDS[r["kind"]]["label"]).strip()
        try:
            page = int(r.get("page") or KINDS[r["kind"]]["page"])
        except (TypeError, ValueError):
            return f"{name}: the page number must be a number."
        if not 101 <= page <= 899:
            return f"{name}: the page number must be from 101 to 899 (100 is the contents page)."
        if r["kind"] == "quiz" and page % 100:
            return f"{name}: a quiz takes a whole hundred, so its page must be 200, 300 and so on."
        for f in r.get("feeds") or [] if r["kind"] == "feed" else []:
            url = str((f or {}).get("url") or "").strip() if isinstance(f, dict) else "?"
            if url and not re.match(r"https?://[^/\s]+", url, re.I):
                return f"{name}: a feed's address must begin with http:// or https://."
        s = _complete({**r, "page": page}, i)
        if span(s)[1] > 899:
            return f"{name}: it needs pages {span(s)[0]} to {span(s)[1]}, and 899 is the last there is."
        if not KINDS[s["kind"]]["many"] and any(d["kind"] == s["kind"] for d in done):
            return f"There can only be one “{KINDS[s['kind']]['label']}”."
        for d in done:
            if span(s)[0] <= span(d)[1] and span(d)[0] <= span(s)[1]:
                a, b = span(d)
                return f"{name} and {d['title'] or 'another section'} want the same page numbers ({d['title'] or 'that one'} uses {a if a == b else f'{a} to {b}'})."
        done.append(s)
    return None


def clean(raw: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A list that has passed `problem`, complete, and with ids of their own."""
    out, seen = [], set()
    for i, r in enumerate(raw):
        s = _complete(r, i)
        s["id"] = re.sub(r"[^a-z0-9-]", "", s["id"].lower())[:40] or f"{s['kind']}-{i + 1}"
        while s["id"] in seen:
            s["id"] += "x"
        seen.add(s["id"])
        out.append(s)
    return out


def _as_it_was(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The fixed service every channel had before it could choose."""
    import teletext_quiz
    return [_complete(s, i) for i, s in enumerate([
        {"kind": "now_next", "colour": "red"},
        {"kind": "listings"},
        {"kind": "feed", "title": "{station} NEWS", "page": 300, "feeds": cfg.get("news_feeds") or [], "stories": cfg.get("max_news_stories") or 12},
        {"kind": "weather", "title": "{station} WEATHER"},
        {"kind": "quiz", "title": teletext_quiz.load_quiz(cfg).get("title")},
    ])]


def of(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Every section of this channel's service, switched off ones included."""
    if cfg is None:
        import teletext_config
        cfg = teletext_config.load_teletext_config()
    raw = cfg.get("sections")
    if not isinstance(raw, list):
        return ready_made(cfg["set"]) if cfg.get("set") in SETS else _as_it_was(cfg)
    return [_complete(r, i) for i, r in enumerate(raw) if isinstance(r, dict) and r.get("kind") in KINDS]


def showing(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    return [s for s in of(cfg) if s["on"]]


def at(page: int, cfg: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The section a page number belongs to, if it is switched on."""
    return next((s for s in showing(cfg) if span(s)[0] <= page <= span(s)[1]), None)


def reserved(cfg: Optional[Dict[str, Any]] = None) -> List[Tuple[int, int, str]]:
    """Page numbers no page of your own can have, and why."""
    return [(*span(s), s["title"] or KINDS[s["kind"]]["label"]) for s in showing(cfg) if s["kind"] != "page"]


def links(page: int, cfg: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, int], Dict[str, str]]:
    """The four coloured buttons for a page: (pages, words). The channel's own
    choice if it has made one, else the contents and the next three sections."""
    if cfg is None:
        import teletext_config
        cfg = teletext_config.load_teletext_config()
    on = showing(cfg)
    chosen = cfg.get("buttons") if isinstance(cfg.get("buttons"), list) else []
    here = at(page, cfg)
    if any(chosen):
        order = [_number(p, 100, 899, 0) if p else 0 for p in (chosen + [0] * 4)[:4]]
    else:
        listed = [s for s in on if s["listed"]]
        ids = [s["id"] for s in listed]
        start = ids.index(here["id"]) + 1 if here and here["id"] in ids else 0
        after = [s["page"] for s in listed[start:] + listed[:start] if not here or s["id"] != here["id"]]
        order = ([CONTENTS] if page != CONTENTS else []) + after
        order = (order + [0] * 4)[:4]
    pages, words = {}, {}
    for colour, p in zip(("red", "green", "yellow", "blue"), order):
        if not p:
            continue
        s = next((s for s in on if s["page"] == p), None)
        pages[colour] = p
        words[colour] = "Contents" if p == CONTENTS else short(s["title"]) if s else str(p)
    return pages, words


def short(title: str) -> str:
    """A title as it goes on a coloured button."""
    import teletext
    t = teletext.nice(teletext.expand_station(title))
    return t if len(t) <= 18 else t[:17].rsplit(" ", 1)[0]
