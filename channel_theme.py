"""A channel about something: "the 1980s", "pop music", "history".

The operator types a theme. The library's own labels (from OMDb and TVmaze) and
years say what fits it; an AI writer, if there is one, is only asked what a
doubtful title IS, never whether it belongs. In a trial (December 2026) the AI
picking by itself put sitcoms on the history channel, and made up reasons when
asked for them. What comes out is a list, and the operator ticks it: nothing is
on a channel's theme that was not ticked.

The theme is then a filter on what the planner may draw for that channel
(TVScheduleGenerator._on_theme): nothing else about building a week changes.
Playout does not look at it, so a day that is already planned plays as planned.
Clips under a quarter of an hour are left alone, or there would be nothing but
adverts to close a gap with.

channel_theme.json, one per channel:
  {"on": true, "text": "1980s", "years": [1980, 1989], "shows": {"<key>": "<name>"},
   "from": "19:00", "to": "23:00", "days": ["friday"],      these three optional
   "own_folder": true}      and whatever is in the channel's own folder (wish_list.py)
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import same_content
from tag_taxonomy import CATEGORIES, normalize_tags

logger = logging.getLogger(__name__)

FILENAME = "channel_theme.json"
_YEARS_PATH = Path("cache/show_years.json")
_KINDS_PATH = Path("cache/show_kinds.json")
SHORT_SECS = 15 * 60
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_PROGRAMMES = {"program", "programs", "programme", "programmes", "film", "films"}
_lock = threading.Lock()
_files = threading.Lock()

# ------------------------------------------------------------ what was asked for

# What people call things -> the library's labels. The labels' own names and
# spellings (tag_taxonomy) are added to this.
_SAYS: Dict[str, Tuple[str, ...]] = {
    "music": ("pop", "pop music", "rock", "rock and roll", "disco", "punk", "jazz", "soul", "charts", "chart",
              "concerts", "songs", "musicals", "bands", "music videos"),
    "history": ("the past", "true stories", "real events", "historic", "biographies"),
    "war": ("wartime", "world war", "world war two", "wars", "army"),
    "crime": ("detectives", "murder", "murders", "gangsters", "cops", "police"),
    "kids": ("childrens tv", "kids tv", "children's"),
    "sci-fi": ("space", "aliens", "robots", "science-fiction"),
    "horror": ("scary", "halloween", "ghosts", "monsters"),
    "comedy": ("funny", "laughs"),
    "nature": ("animals", "natural history"),
    "western": ("cowboys", "wild west"),
    "quiz": ("game shows", "quiz shows", "gameshows"),
    "chat-show": ("chat shows", "talk shows"),
    "soap": ("soap operas",),
    "film": ("films", "movies", "cinema", "pictures"),
    "sport": ("football", "snooker", "wrestling"),
}
# A theme of history takes in wars. Nothing else is widened by itself.
_ALSO = {"history": {"war"}}
# Never belongs under these, whatever a database calls it: a hymn programme is
# "music" to one, and a quiz about songs is a quiz.
_UNFIT = {"music": ("quiz", "game show", "cartoon", "children", "religious", "other film", "sitcom", "drama",
                    "lifestyle"),
          "history": ("sitcom", "quiz", "game show", "cartoon", "children", "sketch", "talent")}
_DECADES = {"twenties": 1920, "thirties": 1930, "forties": 1940, "fifties": 1950, "sixties": 1960,
            "seventies": 1970, "eighties": 1980, "nineties": 1990, "noughties": 2000}
_EMPTY = set("a an and the of for from to in on with or channel tv television station programme programmes program "
             "programs show shows series classic classics best old only all any british uk about things stuff some "
             "decade era early late mid years year night nights hits".split())


def _labels_of() -> Dict[str, str]:
    out = {}
    for label, names in CATEGORIES.items():
        for n in (label, *names, *_SAYS.get(label, ())):
            out[_plain(n)] = label
    return out


def _plain(text: Any) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(text or "").lower().replace("'", "").replace("’", "")).split())


def understand(text: str) -> Dict[str, Any]:
    """{"labels": [...], "years": [a, b] or None, "words": [...]} for a typed theme.

    Kinds joined by "and", "or" or a comma are alternatives, listed again under
    "either": "sci-fi and history" is a channel of both, not of programmes that
    are both at once. Side by side ("comedy films") they still all have to fit."""
    t = " " + _plain(re.sub(r"[,&/+]", " and ", str(text or ""))) + " "
    years: List[Tuple[int, int]] = []

    def take(pattern: str, span) -> None:
        nonlocal t
        for m in re.finditer(pattern, t):
            a, b = span(m)
            if 1920 <= a <= b <= 2049:
                years.append((a, b))
        t = re.sub(pattern, " ", t)
    take(r" ((?:19|20)\d\d) (?:to |until |and )?((?:19|20)\d\d) ", lambda m: (int(m[1]), int(m[2])))
    part = {"early": (0, 3), "mid": (4, 6), "late": (7, 9)}

    def decade(m) -> Tuple[int, int]:
        n = int(m[2]) if m[2].isdigit() else _DECADES[m[2]]
        n = n if n > 1000 else (1900 if n >= 20 else 2000) + n
        lo, hi = part.get(m[1] or "", (0, 9))
        return n + lo, n + hi
    # "the 80s", "1980s", "early eighties"
    take(r"(?<= )(?:(early|mid|late) )?((?:19|20)?\d0)(?= ?s )(?: ?s)", decade)
    take(r"(?<= )(?:(early|mid|late) )?(" + "|".join(_DECADES) + r")(?= )", decade)
    take(r"(?<= )((?:19|20)\d\d)(?= )", lambda m: (int(m[1]), int(m[1])))
    labels: List[str] = []
    names = _labels_of()
    for n in sorted(names, key=lambda n: -len(n)):
        if f" {n} " in t:
            if names[n] not in labels:
                labels.append(names[n])
            t = t.replace(f" {n} ", f" @{labels.index(names[n])} ")
    run = re.search(r"@\d+(?: (?:(?:and|or) )+@\d+)+", t)
    either = sorted({int(i) for i in re.findall(r"@(\d+)", run[0])}) if run else []
    t = re.sub(r"@\d+", " ", t)
    words = [w for w in t.split() if w not in _EMPTY and len(w) > 2]
    want = {"labels": labels, "words": words,
            "years": [min(a for a, _ in years), max(b for _, b in years)] if years else None}
    if len(either) > 1:
        want["either"] = [labels[i] for i in either]
    return want


# ------------------------------------------------------------------ the library

def show_of(meta: Dict[str, Any], filename: str = "") -> str:
    """The programme or film a file belongs to, by name."""
    series = str(meta.get("series") or "").strip()
    title = " ".join(str(meta.get("title") or filename or "").split())
    return series or re.split(r": | - ", title)[0].strip() or title


def key_of(meta: Dict[str, Any], filename: str = "") -> str:
    name = show_of(meta, filename)
    return re.sub(r"[^a-z0-9]", "", name.lower()) or name


def _read(path: Path) -> Dict[str, Any]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def shows(scanner, number: Optional[int] = None) -> List[Dict[str, Any]]:
    """Every programme and film this channel may show, one entry each."""
    import channels
    import duration_cache
    found: Dict[str, Dict[str, Any]] = {}
    looked_up = _read(_YEARS_PATH)
    for name, src in channels.filter_sources(scanner.sources, number).items():
        if not src.get("enabled", True) or (src.get("type") or "").lower() not in _PROGRAMMES or src.get("tags"):
            continue
        film = (src.get("type") or "").lower().startswith("film")
        for it in channels.filter_items(scanner.get_items_with_metadata(name) or [], scanner.sources, number):
            meta = it.get("metadata") or {}
            if meta.get("disabled"):
                continue
            k = key_of(meta, it.get("filename", ""))
            g = found.setdefault(k, {"key": k, "name": show_of(meta, it.get("filename", "")), "files": 0, "secs": 0.0,
                                     "film": film, "tags": Counter(), "years": Counter(), "plot": "", "titles": [],
                                     "sample": (it, meta)})
            g["files"] += 1
            g["secs"] += duration_cache.get_duration(it["path"], probe=False) or 0
            g["tags"].update(normalize_tags(meta.get("tags") or []))
            y = same_content._year(it["path"])
            if y:
                g["years"][int(y)] += 1
            g["plot"] = g["plot"] or str(meta.get("plot") or "")
            if len(g["titles"]) < 400:
                g["titles"].append(str(meta.get("title") or it.get("filename") or ""))
    for k, g in found.items():
        run = looked_up.get(k)
        g["run"] = run if isinstance(run, list) and len(run) == 2 and all(run) else None
    return sorted(found.values(), key=lambda g: g["name"].lower())


def _judge_label(g: Dict[str, Any], label: str, kinds: Optional[Dict[str, str]]) -> Optional[Tuple[bool, List[str]]]:
    """(sure, why) if the programme is of this kind, else None."""
    n = max((g["tags"][t] for t in {label} | _ALSO.get(label, set())), default=0)
    if label == "film" and g["film"]:
        n = g["files"]
    if not n:
        return None
    sure = n * 2 >= g["files"]
    said = [label if sure else f"{label} on {n} of {g['files']} files"]
    kind = (kinds or {}).get(g["key"], "")
    if any(u in kind for u in _UNFIT.get(label, ())):
        sure = False
        said.append("but looks like " + ("an ordinary film" if kind == "other film" else kind))
    return sure, said


def judge(g: Dict[str, Any], want: Dict[str, Any], kinds: Optional[Dict[str, str]] = None) -> Tuple[str, str]:
    """("yes" | "maybe" | "no", why) for one programme. Everything that was asked
    for has to be there ("1980s comedy" is both), except that one of the kinds
    in want["either"] will do."""
    said: List[str] = []
    sure = True
    if want["years"]:
        a, b = want["years"]
        inside = sorted(y for y in g["years"] if a <= y <= b)
        if inside and len(inside) == len(g["years"]):
            said.append(f"{inside[0]}" if len(inside) == 1 else f"{inside[0]} to {inside[-1]}")
        elif inside:
            said.append(f"only its episodes from {a} to {b}")
        elif g["years"]:
            return "no", f"{min(g['years'])}"
        elif g["run"]:
            c, d = g["run"]
            if a <= c and d <= b:
                said.append(f"made {c}" + (f" to {d}" if d != c else ""))
            elif c <= b and a <= d:
                sure = False
                said.append(f"made {c} to {d}, and no year on the files")
            else:
                return "no", f"made {c}"
        else:
            return "no", "no year known"
    either = want.get("either") or []
    for group in ([either] if either else []) + [[x] for x in want["labels"] if x not in either]:
        fits = [f for f in (_judge_label(g, label, kinds) for label in group) if f]
        if not fits:
            return "no", ""
        good = [f for f in fits if f[0]]
        sure = sure and bool(good)
        for _, why in good or fits:
            said += why
    for w in want["words"]:
        stem = re.escape(w[:-1] if len(w) > 4 and w.endswith("s") else w)
        hit = re.compile(rf"\b{stem}", re.I)
        in_title = sum(bool(hit.search(_plain(t))) for t in g["titles"])
        if hit.search(_plain(g["name"])) or in_title * 2 >= g["files"]:
            said.append(f"“{w}” in the title")
        elif in_title:
            sure = False
            said.append(f"“{w}” in {in_title} of its titles")
        elif hit.search(_plain(g["plot"])) or any(hit.search(t) for t in g["tags"]):
            sure = False
            said.append(f"“{w}” in its description")
        else:
            return "no", ""
    if not said:
        return "no", ""
    return ("yes" if sure else "maybe"), ", ".join(said)


def suggest(scanner, text: str, number: Optional[int] = None) -> Dict[str, Any]:
    """The whole library against a theme, for the page's list."""
    want = understand(text)
    if not (want["labels"] or want["years"] or want["words"]):
        return {"error": "That does not say what the channel is about. Try “1980s”, “pop music” or “history”."}
    import wish_list
    kinds = _read(_KINDS_PATH)
    out, undated = [], 0
    own = {"own_path": wish_list.base_of(number)}
    for g in shows(scanner, number):
        if g["secs"] < 60:
            continue
        verdict, why = judge(g, want, kinds)
        undated += why == "no year known"
        out.append({"key": g["key"], "name": g["name"], "files": g["files"], "hours": round(g["secs"] / 3600, 2),
                    "film": g["film"], "short": g["secs"] / g["files"] < SHORT_SECS, "verdict": verdict, "why": why,
                    "own": in_own_folder(own, g["sample"][0])})
    return {"want": want, "shows": out, "undated": undated, "week": week_hours(number),
            "own_folder": own["own_path"]}


# ------------------------------------------------------------- hours in the week

def week_hours(number: Optional[int] = None) -> float:
    """Hours the channel is on in a week."""
    import auto_schedule
    import channels
    with channels.scoped(number if number is not None else channels.editing_number()):
        cfg = auto_schedule.load_auto_generate_config()
    total = 0.0
    for d in DAYS:
        h = (cfg.get("per_day_hours") or {}).get(d) or {"start": cfg["start_hour"], "end": cfg["end_hour"]}
        try:
            n = float(h["end"]) - float(h["start"])
        except (KeyError, TypeError, ValueError):
            n = 17.0
        total += n if n > 0 else n + 24
    return total


# ------------------------------------------------------------------ the setting

def _minutes(text: Any, default: int) -> int:
    m = re.fullmatch(r"(\d{1,2}):(\d\d)", str(text or ""))
    return min(24 * 60, int(m[1]) * 60 + int(m[2])) if m else default


def tidy(raw: Any) -> Dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    out: Dict[str, Any] = {"on": bool(raw.get("on")), "text": str(raw.get("text") or "").strip()[:80], "years": None,
                           "shows": {}, "from": "", "to": "", "days": [], "own_folder": bool(raw.get("own_folder"))}
    y = raw.get("years")
    if isinstance(y, (list, tuple)) and len(y) == 2 and all(isinstance(n, int) and not isinstance(n, bool) for n in y) \
            and 1900 <= y[0] <= y[1] <= 2100:
        out["years"] = [y[0], y[1]]
    if isinstance(raw.get("shows"), dict):
        out["shows"] = {str(k): str(v)[:200] for k, v in raw["shows"].items() if k}
    a, b = _minutes(raw.get("from"), -1), _minutes(raw.get("to"), -1)
    if a >= 0 and b >= 0 and a != b:
        out["from"], out["to"] = str(raw["from"]), str(raw["to"])
    if isinstance(raw.get("days"), list):
        days = [d for d in DAYS if d in raw["days"]]
        out["days"] = [] if len(days) == 7 else days
    out["on"] = out["on"] and bool(out["shows"] or out["own_folder"])
    return out


def load(number: Optional[int] = None) -> Dict[str, Any]:
    try:
        import channels
        import wish_list
        theme = tidy(_read(Path(channels.config_path(FILENAME, number))))
        if theme["own_folder"]:
            theme["own_path"] = wish_list.base_of(number)
        return theme
    except Exception:  # noqa: BLE001 — no theme is the normal case
        return tidy(None)


def save(settings: Any, number: Optional[int] = None) -> Dict[str, Any]:
    import channels
    kept = tidy(settings)
    _write(Path(channels.config_write_path(FILENAME, number)), kept)
    return kept


# -------------------------------------------------------------- for the planner

def all_day(theme: Dict[str, Any]) -> bool:
    return theme["on"] and not theme["from"] and not theme["days"]


def applies(theme: Dict[str, Any], day: str, minute: int) -> bool:
    """Whether the theme is on at this time. After midnight is still the evening before."""
    if not theme["on"]:
        return False
    if theme["days"] and str(day).lower() not in theme["days"]:
        return False
    if not theme["from"]:
        return True
    a, b = _minutes(theme["from"], 0), _minutes(theme["to"], 24 * 60)
    if b <= a:
        b += 24 * 60
    return a <= minute < b or a <= minute + 24 * 60 < b


def in_own_folder(theme: Dict[str, Any], item: Dict[str, Any]) -> bool:
    own = theme.get("own_path")
    return bool(own) and str(item.get("path") or "").startswith(own.rstrip("/") + "/")


def picked(theme: Dict[str, Any], item: Dict[str, Any]) -> bool:
    """Chosen for the theme, not merely short enough to be let through."""
    return in_own_folder(theme, item) or key_of(item.get("metadata") or {}, item.get("filename", "")) in theme["shows"]


def allows(theme: Dict[str, Any], item: Dict[str, Any]) -> bool:
    if in_own_folder(theme, item):
        return True
    meta = item.get("metadata") or {}
    if key_of(meta, item.get("filename", "")) in theme["shows"]:
        if not theme["years"]:
            return True
        y = same_content._year(item.get("path") or "")
        return not y or theme["years"][0] <= int(y) <= theme["years"][1]
    import duration_cache
    secs = duration_cache.get_duration(item.get("path"), probe=False)
    return bool(secs) and secs < SHORT_SECS


def filter_items(theme: Dict[str, Any], items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [it for it in items if allows(theme, it)]


# ---------------------------------------------------- filling in what is missing

_job: Dict[str, Any] = {"what": "", "running": False, "done": 0, "of": 0, "said": ""}


def job() -> Dict[str, Any]:
    return dict(_job)


def _start(what: str, work, *args) -> Dict[str, Any]:
    with _lock:
        if _job["running"]:
            return dict(_job, error="It is still busy with the last one")
        _job.update(what=what, running=True, done=0, of=0, said="", stop=False)

    def run():
        try:
            _job["said"] = work(*args) or ""
        except Exception as e:  # noqa: BLE001 — a helper: the list is usable without it
            logger.exception("Theme helper (%s) failed", what)
            _job["said"] = f"It stopped early ({type(e).__name__})."
        finally:
            _job["running"] = False
    threading.Thread(target=run, name=f"theme-{what}", daemon=True).start()
    return job()


def stop() -> Dict[str, Any]:
    _job["stop"] = True
    return job()


def note_years(key: str, years: Any) -> None:
    """When a programme was made, as learnt from a lookup made for something else."""
    try:
        with _files:
            known = _read(_YEARS_PATH)
            if known.get(key) != years:
                known[key] = years
                _write(_YEARS_PATH, known)
    except OSError:
        logger.warning("Could not keep the years of %s", key)


def find_years(scanner, number: Optional[int] = None) -> Dict[str, Any]:
    """Look up when the undated programmes were made: TVmaze for series, OMDb for
    films. Each is asked once; one that nobody is sure of is remembered as such."""
    return _start("years", _find_years, scanner, number)


def _find_years(scanner, number: Optional[int]) -> str:
    import enrichment
    cfg = enrichment.load_config()
    if not cfg.get("online_lookup_enabled"):
        return "Online lookups are switched off, under Library › Processing."
    api_key = (cfg.get("omdb_api_key") or "").strip()
    known = _read(_YEARS_PATH)
    todo = [g for g in shows(scanner, number) if not g["years"] and g["key"] not in known and g["secs"] >= SHORT_SECS]
    _job["of"] = len(todo)
    found, note = 0, ""
    try:
        for g in todo:
            if _job.get("stop"):
                note = " Stopped; it carries on from here next time."
                break
            it, meta = g["sample"]
            if g["film"]:
                if not api_key or enrichment._omdb_blocked(api_key):
                    note = " Films need the film database (OMDb), which has no key or has reached today's limit."
                    _job["done"] += 1
                    continue
                outcome, facts = enrichment._omdb_lookup(g["name"], api_key, kind="movie", minutes=g["secs"] / g["files"] / 60)
                if outcome in ("quota", "badkey"):
                    enrichment._omdb_block_for(api_key, outcome)
            else:
                # TVmaze alone: OMDb's daily allowance is for new arrivals.
                outcome, facts = enrichment._series_lookup(g["name"], None, it, meta, None)
            _job["done"] += 1
            if outcome != "ok":
                continue
            years = (facts or {}).get("years")
            note_years(g["key"], years)
            found += bool(years)
    except Exception:  # noqa: BLE001 — what was found is kept
        logger.exception("Looking up years stopped early")
        note = " It stopped early; what it found is kept."
    return f"Found the year of {found} of {len(todo)}." + note


_KINDS = ("sitcom, sketch comedy, drama series, soap, quiz or game show, chat show, variety show, talent show, cartoon, "
          "children's programme, documentary, factual or lifestyle, news, sport, concert, chart or music show, music video, "
          "musical film, music biopic, other film, religious, other")


def check_kinds(scanner, text: str, number: Optional[int] = None) -> Dict[str, Any]:
    """Ask the channel's writer what the suggested ones really are, so a quiz or a
    cartoon can be told from the rest. It can only take one off the sure list."""
    return _start("kinds", _check_kinds, scanner, text, number)


def _check_kinds(scanner, text: str, number: Optional[int]) -> str:
    import channels
    import script_writers
    import voiceover_config
    from playout import llm_script
    want = understand(text)
    if not any(label in _UNFIT for label in want["labels"]):
        return "Nothing here needs checking."
    with channels.scoped(number if number is not None else channels.editing_number()):
        cfg = voiceover_config.load_voiceover_config().get("script_generation") or {}
    if not cfg.get("enabled"):
        return "No AI writer is switched on, so nothing was checked."
    known = _read(_KINDS_PATH)
    todo = [g for g in shows(scanner, number) if g["key"] not in known and judge(g, want)[0] != "no"]
    _job["of"] = len(todo)
    # The bigger model first, whichever writes this channel's lines.
    writers = list({w["base_url"]: w for w in (script_writers.second(), *script_writers.in_order({**cfg, "fallback": True})) if w}.values())
    for i in range(0, len(todo), 8):
        if _job.get("stop"):
            break
        batch = todo[i:i + 8]
        prompt = ("For each numbered programme or film, say what kind of thing it is, from what you know of the real one "
                  "and from the note.\n\n"
                  + "\n".join(f"{n + 1}. {g['name']}" + (f" | {g['plot'][:140]}" if g["plot"] else "") for n, g in enumerate(batch))
                  + f"\n\nOne line for each and nothing else:\nnumber | kind, one of: {_KINDS}")
        reply = None
        while writers and reply is None:
            try:
                reply = llm_script._ask(dict(writers[0], temperature=0.1), {"prompt": prompt},
                                        {"timeout_s": 60, "max_tokens": 40 + 16 * len(batch)})
            except Exception as e:  # noqa: BLE001
                logger.info("%s did not answer about the theme (%s)", writers[0]["name"], type(e).__name__)
                writers.pop(0)
        if reply is None:
            return "The AI writer did not answer, so the rest is unchecked."
        for line in reply.splitlines():
            m = re.match(r"\W*(\d+)\W+(?:[^|]*\|)?\s*([^|]+?)\W*$", line)
            if m and 1 <= int(m[1]) <= len(batch):
                known[batch[int(m[1]) - 1]["key"]] = m[2].lower()[:40]
        _job["done"] = min(len(todo), i + 8)
        _write(_KINDS_PATH, known)
        time.sleep(0.2)         # the announcer may want a word in
    return f"Checked {_job['done']}."


def regulars_off(theme: Dict[str, Any], scanner, number: Optional[int] = None) -> List[str]:
    """The channel's regular programmes that an all-day theme leaves with nothing to show."""
    if not all_day(theme):
        return []
    import channels
    from schedule_generator import load_recurring_slots
    from series_info import parse_episode_info
    number = number if number is not None else channels.editing_number()
    with channels.scoped(number):
        slots = [s for s in load_recurring_slots() if s.get("series") or s.get("directory")]
    if not slots:
        return []
    paths, series = [], set()
    for name, src in channels.filter_sources(scanner.sources, number).items():
        if src.get("enabled", True) and (src.get("type") or "").lower() in _PROGRAMMES:
            for it in channels.filter_items(scanner.get_items_with_metadata(name) or [], scanner.sources, number):
                if allows(theme, it):
                    paths.append(it["path"])
                    series.add(((parse_episode_info(it.get("filename", ""), it["path"]) or {}).get("series") or "").lower())
    off = []
    for s in slots:
        folders = [str(d).rstrip("/") for d in [s.get("directory"), *(s.get("then") or [])] if d]
        name = s.get("series") or folders[0].split("/")[-1]
        there = str(name).strip().lower() in series if s.get("series") else \
            any(p.startswith(f + "/") for f in folders for p in paths)
        if not there and name not in off:
            off.append(name)
    return off
