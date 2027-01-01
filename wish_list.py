"""What a channel would like to have: titles to look for, and a folder of its own.

Each title has a type ("Sci-fi"), something to search for and a place to go:
<source>/<channel's folder>/<type>/<title>. Nothing here searches or downloads
by itself, and the folder is only made when the operator asks for it.

wish_list.json, one per channel:
  {"source": "Programming", "folder": "Channel Coast",
   "titles": [{"id": "ufo", "name": "UFO", "type": "Sci-fi", "search": "...",
               "kind": "videos|playlists|both", "note": "",
               "min_mins": 40, "max_mins": 60, "count": 5}]}     these three or null
"""
from __future__ import annotations

import json
import logging
import re
import threading
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

FILENAME = "wish_list.json"
STARTERS = Path(__file__).resolve().parent / "config" / "wish_lists"
KINDS = ("videos", "playlists", "both")
_PROGRAMMES = {"program", "programs", "programme", "programmes"}
_lock = threading.RLock()


# ------------------------------------------------------------------ the setting

def folder_name(text: Any) -> str:
    """A name any share will take as one folder: "Space: 1999" -> "Space 1999"."""
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(text or ""))
    return " ".join(s.split()).strip(" .")[:80].strip(" .")


def _number(raw: Any, top: float) -> Optional[float]:
    """A limit someone typed, or None for no limit."""
    try:
        n = round(float(raw), 1)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 0 < n <= top:            # also what is not a number at all: NaN
        return None
    return int(n) if n == int(n) else n


def _limits(raw: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """Which videos to tick for a title: how long, and how many at a time."""
    lo, hi = _number(raw.get("min_mins"), 1440), _number(raw.get("max_mins"), 1440)
    if lo and hi and lo > hi:
        lo, hi = hi, lo
    n = _number(raw.get("count"), 500)
    return {"min_mins": lo, "max_mins": hi, "count": max(1, int(n)) if n else None}


def _title(raw: Any, taken: set) -> Optional[Dict[str, str]]:
    raw = raw if isinstance(raw, dict) else {}
    name = " ".join(str(raw.get("name") or "").split())[:120]
    if not folder_name(name):
        return None
    base = re.sub(r"[^a-z0-9]+", "-", str(raw.get("id") or name).lower()).strip("-")[:60] or "title"
    tid, n = base, 2
    while tid in taken:
        tid, n = f"{base}-{n}", n + 1
    taken.add(tid)
    return {"id": tid, "name": name, "type": folder_name(raw.get("type"))[:40] or "Other",
            "search": " ".join(str(raw.get("search") or "").split())[:200] or name,
            "kind": raw.get("kind") if raw.get("kind") in KINDS else "both",
            "note": " ".join(str(raw.get("note") or "").split())[:300], **_limits(raw)}


def tidy(raw: Any) -> Dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    taken: set = set()
    titles = raw.get("titles") if isinstance(raw.get("titles"), list) else []
    return {"source": str(raw.get("source") or ""), "folder": folder_name(raw.get("folder")),
            "titles": [t for t in (_title(x, taken) for x in titles) if t]}


def load(number: Optional[int] = None, strict: bool = False) -> Dict[str, Any]:
    """The channel's list. `strict` is for a change about to be saved: a list that
    is there but can't be read must not be written over with an empty one."""
    import channels
    try:
        return tidy(json.loads(Path(channels.config_path(FILENAME, number)).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return tidy(None)
    except (OSError, ValueError):
        if strict:
            raise
        logger.warning("The wish list could not be read", exc_info=True)
        return tidy(None)


def save(data: Any, number: Optional[int] = None) -> Dict[str, Any]:
    import channels
    kept = tidy(data)
    path = Path(channels.config_write_path(FILENAME, number))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(kept, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return kept


def put(title: Dict[str, Any], number: Optional[int] = None) -> Dict[str, Any]:
    """Add a title, or change the one with its id. {"error": ...} if it can't be."""
    with _lock:
        w = load(number, strict=True)
        new = _title(title, set())
        if new is None:
            return {"error": "It needs a name"}
        same = next((t for t in w["titles"] if _key(t["name"]) == _key(new["name"]) and t["id"] != title.get("id")), None)
        if same:
            return {"error": f"“{same['name']}” is already on the list"}
        at = next((i for i, t in enumerate(w["titles"]) if t["id"] == title.get("id")), None)
        if title.get("id") and at is None:
            return {"error": "That title is no longer on the list"}
        if at is None:
            w["titles"].append(new)
        else:
            w["titles"][at] = new
        return save(w, number)


def drop(tid: str, number: Optional[int] = None) -> Dict[str, Any]:
    """Take a title off the list. Its files stay where they are."""
    with _lock:
        w = load(number, strict=True)
        kept = [t for t in w["titles"] if t["id"] != tid]
        if len(kept) == len(w["titles"]):
            return {"error": "That title is no longer on the list"}
        w["titles"] = kept
        return save(w, number)


def starters() -> List[Dict[str, Any]]:
    out = []
    for p in sorted(STARTERS.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out.append({"id": p.stem, "name": str(d["name"]), "count": len(d["titles"])})
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("Starting list %s could not be read", p.name)
    return out


def add_starter(sid: str, number: Optional[int] = None) -> Dict[str, Any]:
    """Add a ready-made list's titles to this one, leaving out any already there."""
    if sid not in {s["id"] for s in starters()}:
        return {"error": "There is no such list"}
    ready = json.loads((STARTERS / f"{sid}.json").read_text(encoding="utf-8"))["titles"]
    with _lock:
        w = load(number, strict=True)
        there = {_key(t["name"]) for t in w["titles"]}
        w["titles"] += [t for t in ready if _key(t["name"]) not in there]
        return save(w, number)


# ------------------------------------------------------------ the channel's folder

def base(w: Dict[str, Any], sources: Dict[str, Any]) -> Optional[Path]:
    """The channel's own folder, or None if it has not been given one."""
    root = str(((sources or {}).get(w["source"]) or {}).get("path") or "")
    return Path(root) / w["folder"] if root and w["folder"] else None


def base_of(number: Optional[int] = None) -> str:
    """The same as text, for callers with no scanner; "" if there is none."""
    import channels
    w = load(number)
    if not w["folder"]:
        return ""
    cfg = channels._load_media_sources() or {}
    p = base(w, {s.get("name"): s for s in cfg.get("sources") or [] if isinstance(s, dict)})
    return str(p) if p else ""


def folder_for(title: Dict[str, str], w: Dict[str, Any], sources: Dict[str, Any]) -> Optional[Path]:
    b = base(w, sources)
    return b / title["type"] / folder_name(title["name"]) if b else None


def offer(sources: Dict[str, Any], number: Optional[int] = None) -> Dict[str, Any]:
    """Where a channel without a folder could have one: the programme source its
    line-up already uses parts of, and its own name."""
    import channels
    chan = channels.get(number) or {}
    names = [n for n, s in (sources or {}).items()
             if s.get("enabled", True) and s.get("path") and (s.get("type") or "").lower() in _PROGRAMMES]
    used = chan.get("folders") or {}
    allowed = chan.get("sources")
    names.sort(key=lambda n: (n not in used, allowed is not None and n not in allowed))
    return {"folder": folder_name(chan.get("name")),
            "sources": [{"name": n, "path": str(sources[n]["path"])} for n in names]}


def set_up(source: str, folder: str, sources: Dict[str, Any], number: Optional[int] = None) -> Dict[str, Any]:
    """Make the channel's folder and put it in this channel's line-up. Nothing
    already in the library is moved, and no other channel's line-up is changed."""
    import channels
    folder = folder_name(folder)
    src = (sources or {}).get(source)
    if not folder:
        return {"error": "The folder needs a name"}
    if not src or (src.get("type") or "").lower() not in _PROGRAMMES:
        return {"error": "Pick one of the programme sources"}
    root = Path(str(src.get("path") or ""))
    if not src.get("path") or not root.is_dir():       # never on the bare mount point
        return {"error": f"{root} cannot be reached. Is the drive or NAS connected?"}
    with _lock:
        w = load(number, strict=True)
        w.update(source=source, folder=folder)
        try:
            for d in [root / folder] + [root / folder / t for t in sorted({t["type"] for t in w["titles"]})]:
                d.mkdir(exist_ok=True)
        except OSError as e:
            return {"error": f"The folder could not be made: {e.strerror or e}"}
        chan = channels.get(number)
        if chan is None:
            return {"error": "There is no such channel"}
        if not channels._allows_path_for(chan, str(root / folder / "x.mp4"), sources):
            r = channels.set_lineup_folder(chan["number"], source, folder)
            if r.get("error"):
                return r
        saved = save(w, number)
        channels._SPLIT_CACHE.update(at=0.0)
    return saved


def also_on(w: Dict[str, Any], sources: Dict[str, Any], number: Optional[int] = None) -> List[str]:
    """Other channels that would show what is in this channel's folder."""
    import channels
    b, me = base(w, sources), channels.get(number) or {}
    if b is None:
        return []
    return [c["name"] for c in channels.list_channels()
            if c["number"] != me.get("number") and channels._allows_path_for(c, str(b / "x.mp4"), sources)]


def shelves() -> set:
    """Lower-cased names of the channels' own folders and the types inside them.
    They hold many shows and are never one: the planner's daily limit would
    otherwise take all the sci-fi on a channel for a single programme."""
    import channels
    out = set()
    for c in channels.list_channels():
        w = load(c["number"])
        if w["folder"]:
            out |= {w["folder"].lower()} | {t["type"].lower() for t in w["titles"]}
    return out


def label_folder(folder: Any, scanner, number: Optional[int] = None) -> None:
    """Something is on its way into `folder`: if that is a title's on this list,
    see that the folder carries its tag."""
    w = load(number)
    want = str(folder or "").rstrip("/")
    for t in w["titles"]:
        if want and str(folder_for(t, w, scanner.sources) or "") == want:
            label(t, w, scanner)


def label(title: Dict[str, str], w: Dict[str, Any], scanner) -> None:
    """Give a title's folder its type as a tag, which everything filed there
    inherits. Tags it already has are kept."""
    folder = folder_for(title, w, scanner.sources)
    if folder is None or title["type"] == "Other":
        return
    from tag_taxonomy import normalize_tags
    src = scanner.sources[w["source"]]
    own = next((list(e.get("tags") or []) for e in src.get("folder_tags") or []
                if isinstance(e, dict) and str(e.get("path") or "").rstrip("/") == str(folder)), [])
    tag = normalize_tags([title["type"]])
    if tag and not set(tag) <= set(normalize_tags(own)):
        scanner.set_folder_tags(w["source"], str(folder), own + tag)


# --------------------------------------------------------------- what is there now

def _key(text: Any) -> str:
    """Letters and digits only, no accents: "The War Game" is "The Wargame"."""
    s = unicodedata.normalize("NFKD", str(text or "").lower().replace("&", " and "))
    return re.sub(r"[^a-z0-9]", "", s)


def _names(path: str, root: str) -> set:
    """Every name a file could go by: its folders, and its title up to the first
    episode number, year or separator."""
    from series_info import parse_episode_info
    rel = path[len(root):] if root and path.startswith(root) else path
    *folders, last = [x for x in rel.split("/") if x] or [""]
    stem = re.sub(r"\s*\[[^\]]*\]", " ", last.rsplit(".", 1)[0]).replace("_", " ")
    out = {stem, re.split(r"\s*[：:|｜]\s*|\s+[-–]\s+", stem)[0],
           re.split(r"[\s.(-]*(?:\b[Ss]\d{1,2}[\s.]*[Ee]\d|\b\d{1,2}x\d\d)", stem)[0], str((parse_episode_info(last, path) or {}).get("series") or "")}
    out |= set(folders)
    # "Contact (1997)", "Contact.1997.1080p": the name without its year, too.
    out |= {re.split(r"[\s.(\[]+(?:19|20)\d\d\b", n)[0] for n in out}
    return {k for k in map(_key, out) if k}


def owned(w: Dict[str, Any], scanner, number: Optional[int] = None) -> Dict[str, Dict[str, int]]:
    """{title id: {"files": in the library, "here": of those, on this channel}}."""
    import channels
    wanted: Dict[str, List[str]] = {}
    for t in w["titles"]:
        wanted.setdefault(_key(t["name"]), []).append(t["id"])
    out = {t["id"]: {"files": 0, "here": 0} for t in w["titles"]}
    if not wanted:
        return out
    # "Buck Rogers" is also "Buck Rogers in the 25th Century". Short names are not
    # tried this way: "UFO" is not "UFO Hunters".
    long = tuple(k for k in wanted if len(k) >= 10)
    chan = channels.get(number)
    for name, src in scanner.sources.items():
        if (src.get("type") or "").lower() not in _PROGRAMMES | {"film", "films"}:
            continue
        root = str(src.get("path") or "")
        for it in scanner.scan_source(name) or []:
            names = _names(it.get("path") or "", root)
            hit = names & wanted.keys()
            if any(n.startswith(long) for n in names):
                hit |= {k for k in long if any(n.startswith(k) for n in names)}
            ids = [i for k in hit for i in wanted[k]]
            here = bool(ids) and channels._allows_path_for(chan, it["path"], scanner.sources)
            for i in ids:
                out[i]["files"] += 1
                out[i]["here"] += here
    return out
