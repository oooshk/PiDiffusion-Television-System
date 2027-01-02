"""The studio: has each story read and drawn, once, and puts a half hour together.

Everything is kept under cache/news/ch<number>/: voice/ the recordings, pics/ the stories'
pictures, films/ a piece of news each, editions/ the half hours. A piece is named after
what is in it, so what has not changed is never made twice, and a half hour is a list of
pieces joined without making them again, which takes the Pi seconds."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import wave
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import aloud, clips, desk, looks, weather

logger = logging.getLogger(__name__)

VERSION = 2                                 # of the drawing: a change makes every piece again
TITLES, HIT, CARD = 18.0, 5.6, 2.0
COUNT = (20.0, 60.0)                        # the shortest and longest the countdown to the headlines runs
SPARE = 3.0                                 # an edition runs this much over; the clock ends it
_BRANDS = Path(__file__).resolve().parents[1] / "branding"
READY = _BRANDS / "pdnn/ready/news"         # PDNN's own titles, which would take the Pi a quarter of an hour; PDSN has its own
AGAIN = 7 * 60.0                            # seconds before the headlines and the reports come round again, when there is room for it
_KEEP_EDITIONS, _KEEP_DAYS = 4, 3
_ROOM_TO_START = {"half": 16 * 60, "hour": 29 * 60}     # an edition is begun this long before it is wanted

_state: Dict[int, Dict[str, Any]] = {}


_asked: set = set()                         # channels whose feeds are being asked because someone wants them now
_making: Dict[int, Dict[str, float]] = {}   # the half hour being drawn: {left: seconds of work, by _WORK, since: when the one being drawn was begun}
_WORK = {"heads": 6.0, "weather": 5.0, "brief": 1.0, "story": 2.0}    # seconds to draw a second of it, on a Pi 4 that is showing something
_pace = 1.0                                 # how this machine does against that


def ask(number: int) -> Optional[threading.Thread]:
    """Ask a channel's feeds now, whatever the newsroom is in the middle of: a half hour for
    another channel can be twenty minutes' work, and a feed just added had nothing to show
    for it all that time (1 January 2027)."""
    if number in _asked:
        return None
    _asked.add(number)

    def go() -> None:
        import channels
        try:
            with channels.scoped(number):
                desk.gather(number)
        except Exception:  # noqa: BLE001 - the newsroom asks them again when it is time
            logger.exception("News: the feeds could not be asked")
        finally:
            _asked.discard(number)
    t = threading.Thread(target=go, daemon=True, name="news-feeds")
    t.start()
    return t


def state(number: int) -> Dict[str, Any]:
    return {**(_state.get(number) or {"doing": "", "error": ""}), "asking": number in _asked}


def _say(number: int, doing: str, **more) -> None:
    _state[number] = {**_state.get(number, {"error": ""}), "doing": doing, "at": time.time(), **more}


# --------------------------------------------------------------------- pieces
def _key(what: Any) -> str:
    return hashlib.sha1(json.dumps([VERSION, what], sort_keys=True).encode()).hexdigest()[:20]


def film(number: int, spec: Dict[str, Any]) -> Path:
    """Where the film of `spec` is, or will be."""
    return desk.home(number) / "films" / f"{_key(spec)}.mkv"


def _run(cmd: List[str], timeout: float, first: bool = False):
    """`first` for the channel being watched: before tomorrow's announcements (at 10), which
    otherwise had the machine to themselves, and after the picture."""
    import picture_guard
    return picture_guard.run(picture_guard.pinned(["nice", "-n", "5" if first else "19"] + cmd, 2), timeout, what="the news")


def make(number: int, spec: Dict[str, Any]) -> Path:
    """The film of `spec`, drawn if it has not been."""
    out = film(number, spec)
    if out.exists():
        os.utime(out)                       # still in use: see tidy()
        return out
    from .draw import BLOCK
    out.parent.mkdir(parents=True, exist_ok=True)
    have = _ready(spec)
    if have:
        # The sound made again here, by what makes every other piece: a half hour has
        # one description of its sound, its first piece's, and the titles made elsewhere
        # had shorter blocks. The player refused all that followed (1 January 2027).
        part = out.with_name(".part-" + out.name)
        r = _run(["ffmpeg", "-v", "error", "-y", "-i", str(have), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                  "-c:a", "flac", "-frame_size", str(BLOCK), "-sample_fmt", "s16", str(part)], 120)
        if r.returncode != 0:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"the titles could not be got ready: {(r.stderr or '')[-300:]}")
        part.replace(out)
        return out
    told = out.with_suffix(".json")
    told.write_text(json.dumps(spec))
    import channels
    try:
        r = _run([sys.executable, "-m", "newsroom.draw", str(told), str(out)], 1800, first=channels.current_number() == number)
    finally:
        told.unlink(missing_ok=True)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError(f"a page of the news could not be drawn: {(r.stderr or '')[-300:]}")
    return out


def _ready(spec: Dict[str, Any]) -> Optional[Path]:
    """The film of `spec` that comes with the station: the titles, for a channel that is called PDNN or PDSN."""
    look = looks.of(spec)
    f = (READY if look == looks.NEWS else _BRANDS / look / "ready/news") / f"{spec['kind']}.mkv"
    return f if spec["kind"] in ("titles", "hit", "holding") and spec.get("name") == look.upper() and f.exists() else None


def _public(host: str) -> bool:
    """Is this a machine out on the internet? A feed's address must not reach one at home."""
    try:
        return all(ipaddress.ip_address(a[4][0]).is_global for a in socket.getaddrinfo(host, 443))
    except (OSError, ValueError):
        return False


def picture(number: int, where: str) -> str:
    """A story's picture on this machine, or "" if it can't be had. `where` is an address
    from the feed, or a file of the owner's."""
    import requests
    from urllib.parse import urlparse
    if not where:
        return ""
    if not re.match(r"https?://", where):
        return where if Path(where).is_file() else ""
    out = desk.home(number) / "pics" / (hashlib.sha1(where.encode()).hexdigest()[:20] + ".jpg")
    if out.exists():
        return str(out)
    had = next(desk.HOME.glob(f"ch*/pics/{out.name}"), None)        # another channel's news has it already
    if had:
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            os.link(had, out)
            return str(out)
        except OSError:
            pass
    try:
        if not _public(urlparse(where).hostname or ""):
            return ""
        r = requests.get(where, timeout=15, stream=True, allow_redirects=False)
        r.raise_for_status()
        data = r.raw.read(8_000_001, decode_content=True)
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(data))
        if r.status_code != 200 or len(data) > 8_000_000 or im.width < 200 or im.width * im.height > 40_000_000:
            return ""
        im = im.convert("RGB")
        im.thumbnail((1400, 1400))
        out.parent.mkdir(parents=True, exist_ok=True)
        part = out.with_name(".part-" + out.name)
        im.save(part, "JPEG", quality=88)
        part.replace(out)
        return str(out)
    except Exception as e:  # noqa: BLE001 - the page has one of its own for this
        logger.info("News: no picture from %s: %s", urlparse(where).hostname, type(e).__name__)
        return ""


PICTURES = 5                                # of one story, at most


def pictures(number: int, s: Dict[str, Any]) -> List[str]:
    """Everything there is to show of a story: its feed's picture, and then the others in its article."""
    out = [p for p in [picture(number, s.get("picture") or "")] if p]
    if s["id"].startswith("own-") or not s.get("link"):
        return out
    try:
        import teletext_feeds
        more = teletext_feeds.article_pictures(s["link"])[:PICTURES + 2]
    except Exception:  # noqa: BLE001 - one picture will do
        return out
    seen = [x for x in map(_print, out) if x]
    for where in more:
        if len(out) >= PICTURES:
            break
        p = picture(number, where)
        new = _print(p) if p else None
        if not new or new["graphic"] or new["wide"] < 600 or not 1.1 < new["shape"] < 2.6 or any(float((new["look"] * x["look"]).mean()) > 0.9 for x in seen):
            continue
        out.append(p)
        seen.append(new)
    return out


def _print(path: str) -> Optional[Dict[str, Any]]:
    """What tells one picture from another: two cuttings of a photograph look alike when they are
    tiny, and a chart is mostly one flat colour."""
    import numpy as np
    from PIL import Image
    try:
        im = Image.open(path)
        wide, shape = im.width, im.width / im.height
        im.draft("RGB", (200, 200))
        im = im.convert("RGB")
        tiny = np.asarray(im.convert("L").resize((16, 16), Image.BILINEAR), dtype=float)
        _, n = np.unique(np.asarray(im.resize((96, 96), Image.NEAREST)).reshape(-1, 3) // 8, axis=0, return_counts=True)
        return {"wide": wide, "shape": shape, "look": (tiny - tiny.mean()) / (tiny.std() or 1), "graphic": n.max() / n.sum() > 0.4}
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------- voices
def newsreaders(cfg: Dict[str, Any]) -> List[Dict[str, str]]:
    """Who reads, in turn: [{id, provider}]. Those chosen, of the ones there are; otherwise a
    quick voice, two if they present together, or whoever is announcing if there is none: the
    others take ten times as long as the news lasts to read it, on a Pi."""
    import voiceover_config
    have = {v["id"]: p for p, vs in voiceover_config.list_available_voices().items() if p in ("kokoro", "piper") for v in vs}
    chosen = [v for v in cfg["voices"] if v in have]
    if not chosen and looks.of(cfg) == looks.SPORT:          # the voice its sister reads the sport in, so that what they share is in one voice
        theirs = desk.newsroom_of_news()
        chosen = [v for v in ([newsreaders(theirs)[-1]["id"]] if theirs else []) if v in have]
    if not chosen:
        own = voiceover_config.load_voiceover_config()
        announcer = voiceover_config.active_voice(own)
        quick = [i for i, p in have.items() if p == "piper"]
        quick.sort(key=lambda v: v != announcer)
        chosen = [v for v in (quick[:2 if cfg.get("together") else 1] or [announcer]) if v in have]
    return [{"id": v, "provider": have[v]} for v in dict.fromkeys(chosen)] or [{"id": "", "provider": ""}]


BOARD = 3.0                                 # the board of headlines stays up, with the music, once they are all on it
REST = 1.6                                  # and after a report, with its page still up, before the next one or the adverts
PAUSE = 0.6                                 # seconds between a newsreader's sentences
# What brings each voice to a newsreader's pace, about 170 words a minute: one left as it is
# reads 220, with the sentences run together, and nobody could follow it (1 January 2027).
_PACE = {"en_GB-northern_english_male-medium": 0.72, "en_GB-southern_english_female-low": 0.83, "en_GB-alba-medium": 0.95, "en_GB-jenny_dioco-medium": 0.95}


def _manner(who: Dict[str, str]) -> List[float]:
    return [PAUSE, _PACE.get(who["id"], 1.0)] if who["provider"] == "piper" else []


def _recording(number: int, text: str, who: Dict[str, str], rate: float) -> Path:
    said = aloud.aloud(text)
    return desk.home(number) / "voice" / (_key([said, who, rate, *_manner(who), *(["aloud"] if said != text else [])])[:20] + ".wav")


def length(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def read(number: int, text: str, who: Dict[str, str], rate: float, make_it: bool = True) -> Optional[Path]:
    """`text` read by `who`, tidied: no silence round it, and as loud as all the others."""
    import numpy as np
    out = _recording(number, text, who, rate)
    if out.exists() or not make_it:
        return out if out.exists() else None
    got = _say_it(aloud.aloud(text), who, rate)
    if got is None:
        return None
    x, hz = got
    on = np.flatnonzero(np.abs(x) > 0.012)
    if not len(on):
        return None
    x = x[max(0, on[0] - hz // 20):on[-1] + hz // 10]
    talking = x[np.abs(x) > 0.02]
    x = x * min(0.135 / float(np.sqrt((talking ** 2).mean()) or 1), 0.92 / float(np.abs(x).max()))
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(".part-" + out.name)
    with wave.open(str(part), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(int(hz))
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    part.replace(out)
    return out


def rests(path: Path, least: float = 0.25) -> List[float]:
    """The middle of each rest in a recording, in seconds: between its sentences, mostly."""
    import numpy as np
    from .draw import RATE, read_wav
    n = RATE // 50
    try:
        x = read_wav(str(path))
    except OSError:
        return []
    quiet = [float(np.abs(x[i:i + n]).max()) < 0.012 for i in range(0, len(x), n)]
    out, since = [], None
    for i, q in enumerate(quiet + [False]):
        if q and since is None:
            since = i
        elif not q and since is not None:
            if since and i < len(quiet) and (i - since) / 50 >= least:
                out.append((since + i) / 100)
            since = None
    return out


def _say_it(text: str, who: Dict[str, str], rate: float):
    """(samples, rate) from the station's own announcers, behind anything more urgent."""
    import numpy as np
    import continuity_tts as tts
    if who["provider"] == "kokoro":
        got = tts.synthesise_samples(text, who["id"], rate)
        return None if got is None else (np.asarray(got[0], dtype=np.float64), int(got[1]))
    if who["provider"] != "piper":
        return None
    from .draw import RATE, read_wav
    # Ahead of tomorrow's announcements. Behind them, each sentence of four seconds waited over a
    # minute, and the first half hour of a new channel (1 January 2027) was most of an hour coming.
    with tts.synthesis_priority(tts.PRIORITY_NEWS), tts.voice_slot("news"):
        f = tts.ContinuityTTS(tts_provider="piper", voice=who["id"], speaking_rate=round(rate * _PACE.get(who["id"], 1.0), 3), pause=PAUSE).generate_from_text(text)
    return (read_wav(f), RATE) if f else None


# ------------------------------------------------------------- what is in them
ON = (6.0, 11.0, 15.0)                      # seconds a newsreader is seen for at the start of a report: the least, the best and the most
PAGE = 18.0                                 # and the least its page must then have, for them to be seen again at the end


def _seen(face: str, voices: List[Dict[str, Any]], said: List[List[Any]], secs: float) -> Dict[str, Any]:
    """When the newsreader is at the desk, and when the page is up: {desk, back}. They change
    between two sentences. To begin with it was the headline alone, two and a half seconds of a
    minute (2 January 2027)."""
    frame = lambda t: round(round(t * 25) / 25, 2)          # noqa: E731
    gaps = [voices[1]["at"] + x for x in rests(Path(voices[1]["path"]))]
    headline, end = said[0][1], said[1][1]
    upto = min((g for g in gaps if ON[0] <= g <= ON[2] and secs - g >= 8), key=lambda g: abs(g - ON[1]), default=0)
    lines = [{"who": face, **v} for v in voices]
    if not upto:                                            # a very short one, or nowhere to change
        return {"desk": {"secs": frame(headline + 0.25), "cast": [face], "lines": lines[:1]}}
    out = {"desk": {"secs": frame(upto), "cast": [face], "lines": lines, "until": round(headline + 1.0, 2)}}
    again = max((g for g in gaps if 3.0 <= end - g <= 12.0 and g - upto >= PAGE), default=0)
    if again:
        out["back"] = {"secs": round(secs - frame(again), 2), "cast": [face], "lines": [{"who": face, "path": voices[1]["path"], "at": round(voices[1]["at"] - frame(again), 2)}]}
    return out


def _name(number: int) -> Dict[str, Any]:
    """The station's name as its news gives it, and the small line under it."""
    import channels
    look = desk.look(number)
    own = look.upper()
    name = str((channels.get(number) or {}).get("name") or own)
    return {"name": own if name.upper() == own else name, **({"look": look} if look != looks.NEWS else {})}


def _too(number: int, s: Dict[str, Any]) -> Dict[str, str]:
    """PDNN's sport is made for the sports channel as well, in the colours of both."""
    shares = s["section"] == "sport" and _name(number) == {"name": looks.NEWS.upper()} and desk.load(number)["share"]
    return {"too": looks.SPORT.upper()} if shares else {}


def story_spec(number: int, s: Dict[str, Any], cfg: Dict[str, Any], who: List[Dict[str, str]], make_it: bool = False) -> Optional[Dict[str, Any]]:
    """What a story's film is made from; None while its words are not recorded."""
    script = s.get("script")
    if not script:
        return None
    voices, said, at = [], [], 0.45
    for text, rest in ((desk.spoken(script["head"]), 0.6), (script["read"], REST)):     # the headline again, and then the story
        v = read(number, text, _reader(s, cfg, who), cfg["rate"], make_it)
        if not v:
            return None
        voices.append({"path": str(v), "at": round(at, 2)})
        said.append([round(at, 2), round(at + length(v), 2), text])
        at += length(v) + rest
    secs = math.ceil(at * 25) / 25
    face, seen = _face(s, cfg, who), {}
    if face:
        seen = _seen(face, voices, said, secs)
    pics = pictures(number, s) if make_it else s.get("_pics") or []
    return {"kind": "story", **seen, "secs": secs, "section": s["section_title"], "head": script["head"], "facts": script["facts"],
            "text": "" if script["facts"] else s.get("text", "")[:260], "picture": pics[0] if pics else "", **({"pictures": pics} if len(pics) > 1 else {}),
            "source": s.get("source") or "", "voices": voices, "said": said, **_name(number), **_too(number, s)}


def _face(s: Dict[str, Any], cfg: Dict[str, Any], who: List[Dict[str, str]]) -> str:
    """Who is seen at the desk with this story, or "" if nobody is."""
    if not cfg.get("presenters"):
        return ""
    from . import presenters
    if s["section"] == "sport":
        return presenters.SPORT
    return _cast(cfg, who)[who.index(_reader(s, cfg, who))]


def _cast(cfg: Dict[str, Any], who: List[Dict[str, str]]) -> List[str]:
    """The faces of those who read: on a sports channel, whoever has the sport comes first."""
    from . import presenters
    return presenters.cast([w["id"] for w in who], presenters.SPORT if looks.of(cfg) == looks.SPORT else presenters.WHO[0])


def made(number: int, s: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """{path, secs, said} of a story's film, if it is there."""
    f = s.get("film") or {}
    p = desk.home(number) / "films" / f"{f.get('key')}.mkv"
    return {"path": p, "secs": f["secs"], "said": f["said"]} if f.get("key") and p.exists() else None


def _figures(s: Dict[str, Any]) -> List[Any]:
    """A story with figures in it is read again when how they are said has changed."""
    script = s.get("script") or {}
    words = f"{desk.spoken(script['head'])} {script['read']}" if script else ""
    return ["figures", aloud.VERSION] if aloud.aloud(words) != words else []


def _wanted(s: Dict[str, Any], cfg: Dict[str, Any], who: List[Dict[str, str]], name: Dict[str, Any]) -> str:
    """What a story's film depends on besides the story: when this changes it is made again."""
    return _key(["headline first", *_figures(s), *(["both" if cfg.get("share", True) else "ours"] if s["section"] == "sport" else []), *([_face(s, cfg, who)] if cfg.get("presenters") else []), _reader(s, cfg, who), _manner(_reader(s, cfg, who)), cfg["rate"], cfg["writer"] and _brief_to(cfg), name, s["section_title"], s["title"], s.get("text"), s.get("picture")])


def _brief_to(cfg: Dict[str, Any]) -> str:
    """Which instructions a script was written to: others, and it is written again."""
    return _key(desk.instructions(cfg) + desk.CHECKS)


def film_story(number: int, s: Dict[str, Any], cfg: Dict[str, Any], who: List[Dict[str, str]]) -> bool:
    """Write, read and draw one story. False if there was nothing to do."""
    want = _wanted(s, cfg, who, _name(number))
    if made(number, s) and s["film"].get("of") == want:
        return False
    to = _brief_to(cfg) if cfg["writer"] else ""
    if not s.get("script") or to and s["script"].get("asked") != to:
        s["script"] = {**desk.write(s, cfg), "asked": to}
    if s["script"].get("by") == "writer":                   # one written before this was looked for
        s["script"]["head"] = desk.hedged(s["script"]["head"], f"{s['title']}\n{s.get('text') or ''}")
    spec = story_spec(number, s, cfg, who, make_it=True)
    if not spec:
        raise RuntimeError("the newsreader could not be recorded")
    make(number, spec)
    s["film"] = {"key": _key(spec), "secs": spec["secs"], "of": _wanted(s, cfg, who, _name(number)), **({"turn": s["turn"] % len(who)} if cfg.get("together") and "turn" in s else {}), "said": spec["said"]}
    if s["id"].startswith("own-"):
        _own_films(number, {s["id"]: s["film"]})
    else:
        desk.keep(number, s)
    return True


def borrow(number: int, s: Dict[str, Any], cfg: Dict[str, Any], who: List[Dict[str, str]]) -> bool:
    """A sports channel's story, if the news has it too: the news's report of it is made in the
    colours of both, so it is made once, for the two of them. True if it is here now."""
    there = desk.sister(number)
    if there is None or s["id"].startswith("own-"):
        return False
    import channels
    with channels.scoped(there):
        theirs = desk.load(there)
        reads = newsreaders(theirs)
        running = order(there, theirs)
        # One it has dropped will do as well, if it was made since the two have shared.
        old = [x for x in desk.pool(there, running, theirs) if made(there, x) and x["film"].get("of") == _wanted(x, theirs, reads, _name(there))]
        t = next((x for x in running + old if x["id"] == s["id"] and x["section"] == "sport" and (x["title"], x.get("text")) == (s["title"], s.get("text"))), None)
        if not t or not _too(there, t) or bool(theirs.get("presenters")) != bool(cfg.get("presenters")):
            return False
        film_story(there, t, theirs, reads)
        have = made(there, t)
        if not have:
            return False
    out = desk.home(number) / "films" / have["path"].name
    out.parent.mkdir(parents=True, exist_ok=True)
    if not out.exists():                                    # the same file under another name, so either can be tidied away
        try:
            os.link(have["path"], out)
        except OSError:
            part = out.with_name(".part-" + out.name)
            shutil.copyfile(have["path"], part)
            part.replace(out)
    s["script"] = dict(t["script"])
    s["film"] = {**{k: t["film"][k] for k in ("key", "secs", "said")}, "of": _wanted(s, cfg, who, _name(number)), "shared": there}
    desk.keep(number, s)
    return True


def _own_films(number: int, new: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The films of the owner's own stories, which are not kept with the feeds'."""
    f = desk.home(number) / "own.json"
    try:
        have = json.loads(f.read_text())
    except (OSError, ValueError):
        have = {}
    if new:
        have.update(new)
        desk._write(f, have)
    return have


def order(number: int, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """desk.running_order(), with the films of the owner's stories, and whose turn each is if
    they present together: the other one from the story before, but one that has been filmed
    stays with whoever read it."""
    own, turn, out = _own_films(number), -1, []
    for s in desk.running_order(number, cfg):
        s = {**s, "film": own[s["id"]]} if s["id"] in own else dict(s)
        was = (s.get("film") or {}).get("turn")
        turn = s["turn"] = was if isinstance(was, int) else turn + 1
        out.append(s)
    return out


def _reader(s: Dict[str, Any], cfg: Dict[str, Any], who: List[Dict[str, str]]) -> Dict[str, str]:
    """Who reads a story: turn about if they present together, or a section each."""
    if s["section"] == "sport":                             # one voice for it, as it has one face
        return who[-1]
    if cfg.get("together"):
        return who[s.get("turn", 0) % len(who)]
    return who[[x["id"] for x in cfg["sections"] if x["on"]].index(s["section"]) % len(who)]


def _greeting(when: datetime) -> str:
    return "Good morning." if 4 <= when.hour < 12 else "Good afternoon." if 12 <= when.hour < 18 else "Good evening."


def heads_spec(number: int, stories: List[Dict[str, Any]], cfg: Dict[str, Any], who: List[Dict[str, str]], when: datetime, again: bool = False) -> Optional[Dict[str, Any]]:
    """The headlines over their pictures, read by the first newsreader, or turn about by two who
    present together: the first opens, and the second has the reminder. None if they can't be."""
    pair = who[1:] + who[:1] if again and cfg.get("together") else who
    desk_ = {}
    if cfg.get("presenters"):
        there = (who if cfg.get("together") else who[:1])[:2]
        faces = dict(zip((w["id"] for w in there), _cast(cfg, there)))
    name = _name(number)
    lines = [f"{_greeting(when)} {looks.word('headlines', looks.of(cfg))}" if not again else looks.word("again", looks.of(cfg))]
    lines += [desk.spoken((s.get("script") or desk.plain(s))["head"]) for s in stories]
    at, voices, rows, said = 0.5, [], [], []
    used: set = set()
    for i, text in enumerate(lines):
        v = read(number, text, pair[max(0, i - 1) % len(pair)] if cfg.get("together") else who[0], cfg["rate"])
        if not v:
            return None
        secs = length(v)
        if i:
            s = stories[i - 1]
            rows.append({"head": (s.get("script") or desk.plain(s))["head"], "picture": picture(number, s.get("picture") or ""), "section": s["section_title"], "at": round(at, 2)})
            film_ = "" if again or not cfg.get("clips") else clips.choose(s["title"], used)
            film_ = film_ and clips.ready(film_)
            if film_:
                rows[-1]["clip"] = film_
        voices.append({"path": str(v), "at": round(at, 2)})
        if not i and cfg.get("presenters"):
            one = pair[0] if cfg.get("together") else who[0]
            desk_ = {"desk": {"cast": list(faces.values()), "lines": [{"who": faces.get(one["id"], ""), **voices[0]}]}}
        said.append([round(at, 2), round(at + secs, 2), text])
        at += max(3.5, secs + 0.9) if i else secs + 0.6
    if again:                                               # the board from the start, each coming in as it is read
        up = {"at": round(rows[0]["at"] - 0.9, 2), "ins": [round(r["at"] - 0.3, 2) for r in rows]} if rows else None
    else:                                                   # and when they have all been read, all of them on it
        up = {"at": round(at, 2), "ins": [round(at + 0.4 + 0.45 * i, 2) for i in range(len(rows))]}
        at += 0.4 + 0.45 * len(rows) + BOARD
    with looks.wearing(looks.of(cfg)):
        bar = looks.music.BAR
    secs = math.ceil((at + 0.2) / bar) * bar                # to the end of a bar
    secs = secs if bar == 2.0 else math.ceil(secs * 25) / 25
    return {"kind": "heads", **desk_, **({"board": up} if up else {}), "secs": secs, "stories": rows, "voices": voices, "music": [{"what": "bed", "secs": secs}], "said": said, **name}


def weather_spec(number: int, cfg: Dict[str, Any], who: List[Dict[str, str]], when: datetime) -> Optional[Dict[str, Any]]:
    towns = weather.forecast(cfg["weather"]["towns"]) if cfg["weather"]["on"] else []
    lines = [desk.spoken(x) for x in weather.said(towns)]
    if not lines:
        return None
    at, voices, begins, said = 0.5, [], [], []
    for text in lines:
        v = read(number, text, who[1 % len(who)] if cfg.get("together") else who[0], cfg["rate"])
        if not v:
            return None
        begins.append(round(max(0.0, at - 0.5), 2))
        voices.append({"path": str(v), "at": round(at, 2)})
        said.append([round(at, 2), round(at + length(v), 2), text])
        at += max(5.5, length(v) + 1.0)
    return {"kind": "weather", "secs": math.ceil((at + 0.6) * 25) / 25, "towns": towns, "pages": begins, "days": [when.strftime("%A"), (when + timedelta(days=1)).strftime("%A")],
            "voices": voices, "said": said, **_name(number)}




# ------------------------------------------------------------------- half hours
def _piece(number: int, spec: Dict[str, Any], title: str, strip: float = False) -> Dict[str, Any]:
    """A piece of an edition from what it is to show. Its film is made when the edition is.
    `strip` is whether the latest headlines run under it, or for how many seconds they do."""
    return {"spec": spec, "secs": spec["secs"], "title": title, "strip": strip, "said": spec.get("said") or []}


def _seated(heads: Dict[str, Any]) -> float:
    """How long the newsreaders are seen before the headlines, which have a line of their own."""
    from .pages import seated
    return max(0.0, seated(heads) - 0.7) if heads.get("desk") else 0


def _plain_piece(number: int, what: str) -> Dict[str, Any]:
    name = _name(number)
    with looks.wearing(looks.of(name)):
        secs = looks.film.FILMS[what][1]
    spec = {"kind": what, "secs": secs, "music": [{"what": what}], **name}
    return _piece(number, spec, what.title())


def _card(number: int, title: str, under: str = "") -> Dict[str, Any]:
    return _piece(number, {"kind": "card", "secs": CARD, "title": title, **({"under": under} if under else {}), "music": [{"what": "stab"}], **_name(number)}, title)


def _brief(number: int, stories: List[Dict[str, Any]], room: float, cfg: Dict[str, Any], who: List[Dict[str, str]], first: int = 0, record: bool = True) -> Optional[Dict[str, Any]]:
    """As many of the stories as there is time for in `room` seconds, each on a page while its
    headline and summary are read; None if that is none. A voice that takes minutes over a line does not
    read them, and they are up for as long as it takes to read them oneself."""
    from .pages import held
    rows, voices, said, secs = [], [], [], 0.0
    for i, s in enumerate(stories):
        r = {"section": s["section_title"], "head": (s.get("script") or desk.plain(s))["head"], "text": (s.get("text") or "")[:330]}
        reader = who[(first + i) % len(who)] if cfg.get("together") else who[0]
        lines, at = [], 0.7
        for text in desk.in_brief(s) if reader["provider"] == "piper" else []:
            v = read(number, text, reader, cfg["rate"], record)
            if not v:
                lines = []                              # all of it or none
                break
            lines.append((str(v), at, at + length(v), text))
            at += length(v) + 0.5
        r["secs"] = math.ceil(max(9.0, lines[-1][2] + 1.3) * 25) / 25 if lines else held(r)
        if secs + r["secs"] > room:
            break
        for v, a, b, text in lines:
            voices.append({"path": v, "at": round(secs + a, 2)})
            said.append([round(secs + a, 2), round(secs + b, 2), text])
        rows.append(r)
        secs = round(secs + r["secs"], 2)
    if not rows:
        return None
    return _piece(number, {"kind": "brief", "secs": secs, "stories": rows, "voices": voices, "said": said, "music": [{"what": "bed", "secs": secs}], **_name(number)}, looks.word("brief", looks.of(cfg)).capitalize(), True)


def plan(need: float, opening: List[Dict[str, Any]], sections: List[List[Dict[str, Any]]], closing: List[Dict[str, Any]], recap: Optional[Dict[str, Any]],
         brief: Callable[[float], Optional[Dict[str, Any]]]) -> Tuple[List[Dict[str, Any]], float]:
    """A half hour of `need` seconds: the opening, each section, the closing (the weather), and
    some news in brief. When there are few reports there is more of that, after every other
    section or every one; what is left is filled by going over the headlines and the reports again, with
    never two lots in brief together: there were eight in one half hour, four in a row (2
    January 2027). Only with hardly a report to show is it filled with them.
    Returns it and what is left at the end, for the countdown."""
    out, t = list(opening), sum(p["secs"] for p in opening)
    shortest, longest = COUNT
    kept = sum(p["secs"] for p in closing)

    def room() -> float:
        return need - shortest - t - kept

    def add(pieces: List[Dict[str, Any]]) -> None:
        nonlocal t
        out.extend(pieces)
        t += sum(p["secs"] for p in pieces)

    def report(sec: List[Dict[str, Any]]) -> None:
        some: List[Dict[str, Any]] = []
        for p in sec:                                       # as much of a section as there is room for
            if sum(x["secs"] for x in some) + p["secs"] <= room():
                some.append(p)
        if len(some) > (1 if sec and sec[0]["spec"]["kind"] == "card" else 0):
            add(some)

    def in_brief() -> bool:
        b = brief(room())
        if b and b["secs"] <= room():
            add([b])
            return True
        return False
    have = sum(p["secs"] for sec in sections for p in sec) / max(1.0, room())
    for i, sec in enumerate(sections):
        report(sec)
        if have < 0.3 or have < 0.6 and i % 2:
            in_brief()
    if have >= 0.6 or len(sections) < 2:
        in_brief()
    left, kept = kept, 0.0
    out.extend(closing)
    t += left
    since, due = t - AGAIN / 2, False
    while need - t > longest:
        began = t
        if (t - since < AGAIN if have < SCARCE else due) and in_brief():
            due = False
            continue
        since, due = t, True
        if recap and recap["secs"] <= room():
            add([recap])
        for sec in sections:
            report(sec)
        if t <= began + 1 and not in_brief():
            break
    return out, need - t


SCARCE = 0.12                               # with reports for less of a half hour than this, it is filled with news in brief
_TO_DRAW = 12 * 60                          # kept for drawing it once everything is recorded
_LATEST_REPORT = 15 * 60                    # a headline's report is not begun later than this before the half hour: it takes a Pi three minutes


def choose(room: float, lead: List[Dict[str, Any]], read_out: List[Dict[str, Any]], secs: Dict[str, float], shown: Dict[str, int], amounts: Optional[Dict[str, int]] = None,
           old: Callable[[Dict[str, Any]], bool] = lambda s: False) -> List[Dict[str, Any]]:
    """The stories there are `room` seconds for, in their order: every headline's first, then two
    lighter ones to finish with, then one from each section in turn. What has been told least
    comes first, so new ones go in, and the others take turns. Those that are `old` come after
    all the rest, whatever their section: only if there is room that nothing newer fills. A second
    one on a subject waits until there is nothing else. `amounts` is how much of each section
    the owner asked for: of some there is no more than a report or two, however much room."""
    fresh = sorted(read_out, key=lambda s: (old(s), shown.get(s["id"], 0)))
    light = [s for s in fresh if s["section"] == desk.FINALLY][:2]
    by: Dict[str, List[Dict[str, Any]]] = {}
    for s in fresh:
        if s["section"] != desk.FINALLY and s not in lead:
            by.setdefault(s["section"], []).append(s)
    share = {k: desk.SHARE[(amounts or {}).get(k, desk.NORMAL)] for k in {s["section"] for s in read_out}}
    turns = sorted(((old(s), (i + 1) / share[k][0], n, s) for n, (k, row) in enumerate(by.items()) for i, s in enumerate(row)), key=lambda x: x[:3])
    rest = [x[3] for x in turns]
    took, cards = set(), set()
    count: Dict[str, int] = {}
    first: List[Dict[str, Any]] = []
    for s in (*lead, *light, *rest):
        if s in lead or not any(desk.together(s["title"], x["title"]) for x in first):
            first.append(s)
    for s in sorted((*first, *(s for s in (*light, *rest) if s not in first)), key=lambda s: old(s) and s not in lead):
        cost = secs[s["id"]] + (0 if s["section"] in cards else CARD)
        if s["id"] not in took and cost <= room and count.get(s["section"], 0) < share[s["section"]][1]:
            took.add(s["id"])
            count[s["section"]] = count.get(s["section"], 0) + 1
            cards.add(s["section"])
            room -= cost
    return [s for s in read_out if s["id"] in took]


def breaks_at(pieces: List[Dict[str, Any]], n: int, first: int) -> List[float]:
    """Where to go to the adverts: between two pieces, as near to even as they allow, and not
    before the opening is over or while the last minute is counted."""
    ends, t = [], 0.0
    for i, p in enumerate(pieces):
        t += p["secs"]
        # After a card comes what it announces.
        if i >= first and i < len(pieces) - 2 and p["spec"]["kind"] != "card":
            ends.append(round(t, 2))
    out: List[float] = []
    for i in range(1, n + 1):
        left = [e for e in ends if not out or e > out[-1] + 120]
        if left:
            out.append(min(left, key=lambda e: abs(e - t * i / (n + 1))))
    return out


def edition(number: int, when: datetime, need: float, n_breaks: int, then: Optional[Dict[str, str]] = None, stop: Callable[[], bool] = lambda: False, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Make the half hour that begins at `when` and fills `need` seconds. `then`: what
    follows it, if that is not the headlines: {what, next}. None if there is no news at all."""
    cfg = desk.load(number)
    who, stories = newsreaders(cfg), order(number, cfg)
    if not stories:
        return None
    # Every headline has its report: the top stories not read yet are read now, while there
    # is time to (two of them whatever the time), and only what has been read is a headline.
    for s in desk.leads(stories, cfg):
        if stop():
            return None
        ready = made(number, s) and s["film"].get("of") == _wanted(s, cfg, who, _name(number))
        if not ready and ((when - (now or datetime.now())).total_seconds() > _LATEST_REPORT or sum(bool(made(number, x)) for x in stories) < 2):
            try:
                borrow(number, s, cfg, who) or film_story(number, s, cfg, who)
            except Exception as e:  # noqa: BLE001 - another story has the headline
                logger.warning("News: no report for the headline %r: %s", s["title"][:60], e)
    read_out = [s for s in stories if made(number, s)]
    lead = desk.leads(read_out, cfg)
    read_out += [s for s in desk.pool(number, stories, cfg) if made(number, s)]
    opening = [_plain_piece(number, "titles")]
    heads = heads_spec(number, lead, cfg, who, when) if lead else None
    recap = heads_spec(number, lead, cfg, who, when, again=True) if heads else None
    if heads:
        opening += [_piece(number, heads, "Headlines", _seated(heads)), _plain_piece(number, "hit")]
    forecast = weather_spec(number, cfg, who, when)
    closing = [_card(number, "WEATHER"), _piece(number, forecast, "Weather", True)] if forecast else []
    room = need - COUNT[0] - sum(p["secs"] for p in opening + closing)
    chosen = choose(room, lead, read_out, {s["id"]: made(number, s)["secs"] for s in read_out}, desk.shown(number), {x["id"]: x["amount"] for x in cfg["sections"]}, lambda s: desk.is_old(s, cfg))
    sections = []
    for i, sec in enumerate(sorted((x for x in cfg["sections"] if x["on"]), key=lambda x: x["id"] == desk.FINALLY)):
        films = [{"spec": {"kind": "story"}, "path": str(m["path"]), "secs": m["secs"], "title": s["script"]["head"], "strip": True, "said": m["said"]}
                 for s in chosen if s["section"] == sec["id"] for m in (made(number, s),) if m]
        if films:
            sections.append(([_card(number, sec["title"], _more(number, sec))] if sections or not heads else []) + films)
    # In brief: the stories nobody has read yet, then what there was no room for, and after them the rest.
    told = {s["id"] for s in read_out}
    silent = [s for s in stories + desk.others(number, stories, cfg) if s["id"] not in told] + [s for s in read_out if s not in chosen]
    silent.sort(key=lambda s: desk.is_old(s, cfg))
    silent, at = next(x for x in ([s for s in silent if not desk.light(s, cfg)], [s for s in read_out if not desk.light(s, cfg)], silent, read_out, stories) if x), 0

    def record() -> bool:
        return (when - (now or datetime.now())).total_seconds() > _TO_DRAW

    each = min(5 if sum(f["secs"] for sec in sections for f in sec) < SCARCE * room else 3, len(silent))

    def brief(room: float) -> Optional[Dict[str, Any]]:
        nonlocal at
        b = None if stop() else _brief(number, [silent[(at + i) % len(silent)] for i in range(each)], room, cfg, who, at, record())
        at += len(b["spec"]["stories"]) if b else 0
        return b
    pieces, left = plan(need, opening, sections, closing, _piece(number, recap, "Headlines", _seated(recap)) if recap else None, brief)
    left = round(max(left, 4.0) * 25) / 25
    pieces.append(_end(number, when, need, left, then))
    ed = _join(number, when, pieces, breaks_at(pieces, n_breaks, len(opening)), stop, len(opening))
    if ed:
        desk.shown(number, {s["id"] for s in chosen})
    return ed


def _more(number: int, sec: Dict[str, Any]) -> str:
    """Where there is more of what a section has: the sports channel, when the news comes to the sport."""
    there = desk.sports_channel() if sec["id"] == "sport" and desk.look(number) == looks.NEWS else None
    return f"More on {there['name']}, channel {there['number']}" if there else ""


def _end(number: int, when: datetime, need: float, left: float, then: Optional[Dict[str, str]]) -> Dict[str, Any]:
    """The countdown that ends a half hour, to whatever comes after it."""
    spec = {"kind": "count", "secs": left + SPARE, "of": left, "what": (then or {}).get("what", ""), "next": (then or {}).get("next") or f"at {_clock(when, need)}",
            "music": [{"what": "bed", "secs": left + SPARE}], **_name(number)}
    return _piece(number, spec, "Coming up", True)


def is_repeat(at: datetime, cfg: Dict[str, Any]) -> bool:
    """Is the bulletin at `at` the last hour's news again?"""
    return cfg.get("fresh") == "hour" and at.minute >= 30


def repeat(number: int, ed: Dict[str, Any], when: datetime, need: float, n_breaks: int, then: Optional[Dict[str, str]] = None, stop: Callable[[], bool] = lambda: False) -> Optional[Dict[str, Any]]:
    """The half hour `ed` again at `when`, with an end of its own: that counts down to something
    else, and the adverts of no two half hours are as long. None if it can't be made to fit."""
    pieces, first = [dict(p) for p in ed.get("pieces") or []][:-1], ed.get("opening", 1)
    if not pieces or not all(Path(p["path"]).exists() for p in pieces):
        return None
    left = need - sum(p["secs"] for p in pieces)
    if left < COUNT[0]:                                     # too long: without the one piece that leaves least over
        out = [i for i, p in enumerate(pieces) if i >= first and p["spec"]["kind"] in ("brief", "story", "heads") and left + p["secs"] >= COUNT[0]]
        if not out:
            return None
        left += pieces.pop(min(out, key=lambda i: pieces[i]["secs"]))["secs"]
    if left > 2 * COUNT[1]:
        return None
    pieces.append(_end(number, when, need, round(left * 25) / 25, then))
    return _join(number, when, pieces, breaks_at(pieces, n_breaks, first), stop, first)


def _drawing(number: int, rest: List[Dict[str, Any]]) -> None:
    """Note what is still to be drawn, and learn from the last one how long that takes."""
    global _pace
    now, was = time.time(), _making.get(number)
    films = {film(number, p["spec"]): p["spec"] for p in rest}          # once each: the same page comes round again and again
    left = sum(25 + s["secs"] * _WORK.get(s["kind"], 4.0) for f, s in films.items() if not f.exists() and not _ready(s))
    if was and was["left"] - left >= 20:
        _pace = min(10.0, max(0.05, (_pace + (now - was["since"]) / (was["left"] - left)) / 2))
    _making[number] = {"left": left, "since": now}


def due(number: int, now: datetime, held: Optional[datetime] = None) -> Optional[datetime]:
    """The half hour that there should be news at, for a channel showing its cards; None while
    nobody can say. `held` is what was said last: an earlier one is only promised with three
    minutes in hand, so that it does not go to and fro."""
    from . import wheel
    have, cfg, m, ready = editions(number), desk.load(number), _making.get(number), None
    if m:
        ready = max(now + timedelta(seconds=10), datetime.fromtimestamp(m["since"] + m["left"] * _pace + 15))
    for s in wheel.news_slots(number, now):
        if s["at"] <= now:
            continue
        if have and wheel.edition_for(number, s["at"], now, have, cfg):
            return s["at"]
        if ready and s["at"] >= ready + timedelta(seconds=180 if held and s["at"] < held else 0):
            return s["at"]
    return None


def is_cards(number: int, path: Any) -> bool:
    """Is this file the cards a channel shows when it has no news?"""
    import standby
    f = Path(str(path or ""))
    return standby.is_one(f) or f.name == "cards.mkv" and f.parent.name == desk.home(number).name or f.name == "holding.mkv" and f.parent.name == READY.name


def _clock(when: datetime, need: float) -> str:
    """The half hour after `when`, as it is said: 1.30."""
    nxt = (when + timedelta(seconds=need + 300)).replace(second=0, microsecond=0)
    nxt = nxt.replace(minute=30 if nxt.minute >= 30 else 0)
    return f"{nxt.hour % 12 or 12}.{nxt.minute:02d}" if nxt.minute else f"{nxt.hour % 12 or 12} o'clock"


def stem(when: datetime) -> str:
    return when.strftime("%Y-%m-%d_%H%M")


def _join(number: int, when: datetime, pieces: List[Dict[str, Any]], breaks: List[float], stop: Callable[[], bool], opening: int = 1, elsewhere: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """The pieces as one film, and what is in it. `elsewhere` is a folder for one that another channel shows."""
    folder = elsewhere or desk.home(number) / "editions"
    folder.mkdir(parents=True, exist_ok=True)
    import channels
    import continuity_tts as tts
    watched = channels.current_number() == number
    on = _goes_on(pieces, breaks)
    for i, p in enumerate(pieces):                          # how the music under it ends
        what = "on" if i + 1 in on else "fade" if p["spec"]["kind"] == "brief" else ""
        if what and "path" not in p and p["spec"]["kind"] in _BEDDED:
            p["spec"] = {**p["spec"], "ends": what}
    try:
        for i, p in enumerate(pieces):
            if "path" not in p:
                if stop():
                    return None
                if watched:
                    tts.news_turn(300)
                _drawing(number, [x for x in pieces[i:] if "path" not in x])
                p["path"] = str(make(number, p["spec"]))
    finally:
        _making.pop(number, None)
        if watched:
            tts.news_turn(0)
    out, listed = folder / f"{stem(when)}.mkv", folder / f".{stem(when)}.txt"
    part = folder / f".part-{out.name}"
    listed.write_text("".join(f"file '{Path(f).resolve()}'\n" for f in _run_on(number, pieces, on)))
    try:
        r = _run(["ionice", "-c3", "ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listed), "-map", "0", "-c", "copy", str(part)], 900)
    finally:
        listed.unlink(missing_ok=True)
    if r.returncode != 0:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"the half hour could not be put together: {(r.stderr or '')[-300:]}")
    wrong = _silent(part, [p["secs"] for p in pieces])
    if wrong:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"the half hour has no sound {wrong:.0f} seconds in, so it was not put out")
    t, strips, rows, words, cuts = 0.0, [], [], [], set(breaks)
    for p in pieces:
        end = t + p["secs"]
        if p["strip"]:
            upto = end if p["strip"] is True else min(end, t + p["strip"])
            if strips and abs(strips[-1][1] - t) < 0.1:
                strips[-1][1] = round(upto, 2)
            else:
                strips.append([round(t, 2), round(upto, 2)])
            if round(end, 2) in cuts:                       # down before the adverts are on
                strips[-1][1] = round(end - 0.7, 2)
        rows.append({"at": round(t, 1), "secs": round(p["secs"], 1), "kind": p["spec"]["kind"], "title": p["title"]})
        # A headline is written on the screen as it is read, just where subtitles go: all but
        # the greeting of the headlines, and the first thing said in a report.
        words += [(t + a, t + b, x) for a, b, x in p["said"][{"heads": slice(0, 1), "story": slice(1, None)}.get(p["spec"]["kind"], slice(None))]]
        t = end
    ed = {"file": str(out.resolve()), "at": stem(when), "made": time.time(), "secs": round(t, 2), "breaks": breaks, "strips": strips, "rows": rows, "opening": opening,
          "pieces": [{"path": str(p["path"]), "secs": p["secs"], "title": p["title"], "strip": p["strip"], "said": p["said"], "spec": {"kind": p["spec"]["kind"]}} for p in pieces]}
    out.with_suffix(".srt").write_text(_subtitles(words))
    part.replace(out)
    desk._write(out.with_suffix(".json"), ed)
    if not elsewhere:
        _stand_by(number, out)
    return ed


_BEDDED = ("heads", "brief")                 # what has music under it all through


def _goes_on(pieces: List[Dict[str, Any]], breaks: List[float]) -> Set[int]:
    """Which pieces are reports that come straight after the headlines or news in brief, with no
    adverts between."""
    out, t = set(), 0.0
    for i, (p, after) in enumerate(zip(pieces, pieces[1:]), 1):
        t += p["secs"]
        if p["spec"]["kind"] in _BEDDED and after["spec"]["kind"] == "story" and not any(abs(t - b) < 0.1 for b in breaks):
            out.add(i)
    return out


def _run_on(number: int, pieces: List[Dict[str, Any]], on: Set[int]) -> List[str]:
    """The film of each piece; of those of `on`, one with the music of what was before going
    away under it. The plain one will do if that fails."""
    out = [str(p["path"]) for p in pieces]
    for i in sorted(on):
        p, after = pieces[i - 1], pieces[i]
        spec = {"of": str(Path(after["path"]).resolve()), "kind": p["spec"]["kind"], "from": round(p["secs"], 2), **{k: v for k, v in _name(number).items() if k == "look"}}
        f = film(number, spec)
        try:
            if f.exists():
                os.utime(f)
            else:
                told = f.with_suffix(".json")
                told.write_text(json.dumps(spec))
                r = _run([sys.executable, "-m", "newsroom.draw", str(told), str(f)], 120)
                told.unlink(missing_ok=True)
                if r.returncode != 0 or not f.exists():
                    raise RuntimeError((r.stderr or "")[-200:])
            out[i] = str(f)
        except Exception as e:  # noqa: BLE001 - it only ends less gently
            logger.warning("News: the music could not go on under %r: %s", after["title"][:50], e)
    return out


def _silent(film: Path, secs: List[float]) -> float:
    """Where in a joined half hour the sound can't be played, or 0: two seconds of
    each of its first few pieces and its last, which is every way they are made."""
    starts = [sum(secs[:i]) for i in range(len(secs))]
    for at in sorted({*starts[1:6], *starts[-1:]}):
        r = _run(["ffmpeg", "-v", "error", "-ss", f"{at + 0.5:.2f}", "-t", "2", "-i", str(film), "-vn", "-f", "null", "-"], 60)
        if r.returncode != 0 or r.stderr:
            return at or 0.1
    return 0.0


def _subtitles(words: List[Tuple[float, float, str]]) -> str:
    """What is read, as subtitles of two lines at most."""
    def stamp(t):
        return f"{int(t // 3600):02d}:{int(t // 60 % 60):02d}:{int(t % 60):02d},{int(t * 1000 % 1000):03d}"
    out = []
    for a, b, text in words:
        bits: List[str] = []
        for w in text.split():
            if bits and len(bits[-1]) + len(w) < 74 and not (bits[-1][-1] in ".!?" and len(bits[-1]) > 24):
                bits[-1] += " " + w
            else:
                bits.append(w)
        total, at = sum(map(len, bits)) or 1, a
        for bit in bits:
            to = at + (b - a) * len(bit) / total
            half = bit if len(bit) <= 38 else "\n".join(_halves(bit))
            out.append(f"{len(out) + 1}\n{stamp(at)} --> {stamp(to)}\n{half}\n")
            at = to
    return "\n".join(out)


def _halves(text: str) -> List[str]:
    ws = text.split()
    n = min(range(1, len(ws)), key=lambda i: abs(len(" ".join(ws[:i])) - len(" ".join(ws[i:]))), default=1)
    return [" ".join(ws[:n]), " ".join(ws[n:])]


def editions(number: int) -> List[Dict[str, Any]]:
    """Those there are, the newest first."""
    out = []
    for f in sorted((desk.home(number) / "editions").glob("????-??-??_????.json"), reverse=True):
        try:
            ed = json.loads(f.read_text())
            if Path(ed["file"]).exists():
                out.append(ed)
        except (OSError, ValueError, KeyError):
            continue
    return out


def standby(number: int) -> Path:
    """A file that is always there, for the schedule to name: the last half hour made."""
    f = (desk.home(number) / "news.mkv").resolve()
    if not f.exists():
        if not _holding(number, f):
            import first_week
            first_week._clips()
            _stand_by(number, Path(first_week.PROGRAMME))
    return f


def cards(number: int) -> Optional[Path]:
    """What a news channel shows when it has no news: a file that is never put in place of
    another, as news.mkv is. The player ends a programme whose file has changed under it.
    The channel's own standby junction (standby.py), if somebody has made it one."""
    import standby
    own = standby.ready(number)
    if own:
        return own
    f, news = desk.home(number) / "cards.mkv", desk.home(number) / "news.mkv"
    if f.exists():
        return f.resolve()
    have = _ready({"kind": "holding", **_name(number)})
    if not news.exists() or have and editions(number):      # with an edition made, that one is news
        return have
    try:
        os.link(news, f)
    except OSError:
        return have or news.resolve()
    return f.resolve()


def _holding(number: int, f: Path) -> bool:
    """PDNN's own cards, round and round for half an hour, until there is news."""
    import subprocess
    have = _ready({"kind": "holding", **_name(number)})
    if not have:
        return False
    f.parent.mkdir(parents=True, exist_ok=True)
    part = f.with_name(".part-news.mkv")
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-stream_loop", "-1", "-i", str(have), "-t", "1620", "-c", "copy", str(part)], check=True, timeout=120)
        part.replace(f)
        return True
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("News: the holding cards could not be put up: %s", e)
        part.unlink(missing_ok=True)
        return False


def _stand_by(number: int, film_: Path) -> None:
    f = desk.home(number) / "news.mkv"
    f.parent.mkdir(parents=True, exist_ok=True)
    part = f.with_name(".part-news.mkv")
    part.unlink(missing_ok=True)
    try:
        os.link(film_, part)
    except OSError:
        shutil.copyfile(film_, part)
    part.replace(f)


def tidy(number: int, now: Optional[float] = None) -> None:
    """Drop what has gone out of use. Only in this channel's folder, only names made here."""
    now, home = now or time.time(), desk.home(number)
    for f in sorted((home / "editions").glob("????-??-??_????.json"), reverse=True)[_KEEP_EDITIONS:]:
        for end in (".mkv", ".srt", ".json"):
            f.with_suffix(end).unlink(missing_ok=True)
    for what in ("films", "voice", "pics"):
        for f in (home / what).glob("*"):
            try:
                if re.fullmatch(r"[0-9a-f]{20}\.(mkv|wav|jpg|json)", f.name) and now - max(f.stat().st_mtime, f.stat().st_atime) > _KEEP_DAYS * 86400:
                    f.unlink()
            except OSError:
                continue


def clear(number: int, now: Optional[datetime] = None) -> int:
    """Throw out all the news a channel has made and gathered, and start again. How many reports
    went. What the owner made or chose is kept: the settings, their own stories and their films.
    So is the half hour that is on, with what it is made of, for the player has it open: but it is
    not shown again ("cleared"), and the cards are up until there is new news. It was left to
    finish, and then put on again as the latest there was, and the clearing out looked not to
    have worked (2 January 2027). Only names made here are touched, as in tidy()."""
    home, start = desk.home(number), stem(now or datetime.now())
    eds = editions(number)
    on = next((e for e in eds if e["at"] <= start), None)
    kept = {Path(p["path"]).name for p in (on or {}).get("pieces") or []}
    desk._write(home / "stories.json", {"at": 0, "items": []})
    for name in ("shown.json", "own.json"):
        (home / name).unlink(missing_ok=True)
    for f in (home / "editions").glob("????-??-??_????.*"):
        if f.suffix in (".mkv", ".srt", ".json") and f.stem != (on or {}).get("at"):
            f.unlink(missing_ok=True)
    gone = 0
    for what in ("films", "voice", "pics"):
        for f in (home / what).glob("*"):
            if re.fullmatch(r"[0-9a-f]{20}\.(mkv|wav|jpg)", f.name) and f.name not in kept:
                f.unlink(missing_ok=True)
                gone += what == "films"
    if on:
        desk._write(home / "editions" / f"{on['at']}.json", {**on, "cleared": True})
        _stand_by(number, Path(on["file"]))
    _making.pop(number, None)
    logger.info("News: channel %s was cleared out: %d films", number, gone)
    return gone


# ----------------------------------------------------------------- round the clock
def tick(number: int, now: datetime, on_air: bool, stop: Callable[[], bool] = lambda: False) -> bool:
    """One piece of work for a news channel, the most wanted first. False if there is none."""
    from . import carry, wheel
    cfg = desk.load(number)
    have = desk.stories(number)
    every = cfg["refresh_minutes"] * 60 if on_air or cfg["always"] else 3 * 3600
    if number not in _asked and time.time() - max(have.get("tried", 0), have["at"]) > every:
        _say(number, "Asking the feeds")
        desk.gather(number, cfg)
        tidy(number)
        return True
    if carry.work(number, now, stop):                       # seconds' work, and another channel is waiting for it
        return True
    # The next half hour, when it is nearly due; the one on now, if it has none of its own.
    eds = editions(number)
    done, news = {e["at"] for e in eds}, [e for e in eds if not e.get("cleared")]
    old = not news or time.time() - news[0]["made"] > 3 * 3600      # kept fresh for whoever turns over to it
    soon = now + timedelta(seconds=_ROOM_TO_START[cfg["fresh"]])
    for slot in wheel.news_slots(number, now):
        if (slot["ends"] > now + timedelta(minutes=10) and slot["at"] <= soon and stem(slot["at"]) not in done and (on_air or cfg["always"] or old or carry.wanted(number, slot["at"], now))
                and (slot["at"] > now or not news)):
            _say(number, f"Putting together the {slot['at']:%H:%M} news")
            was = next((e for e in news if e["at"] == stem(slot["at"].replace(minute=0))), None) if is_repeat(slot["at"], cfg) else None
            if was and repeat(number, was, slot["at"], slot["need"], slot["breaks"], slot["then"], stop):
                return True
            if was and stop():
                return False
            return edition(number, slot["at"], slot["need"], slot["breaks"], slot["then"], stop) is not None
    who = newsreaders(cfg)
    for s in desk.to_film(order(number, cfg), cfg):
        if stop():
            return False
        if not made(number, s) or s["film"].get("of") != _wanted(s, cfg, who, _name(number)):
            _say(number, f"Filming: {s['title'][:70]}")
            try:
                if borrow(number, s, cfg, who) or film_story(number, s, cfg, who):
                    return True
            except Exception as e:  # noqa: BLE001 - the others can still be made
                logger.warning("News: %r could not be made: %s", s["title"][:60], e)
                _say(number, "", error=str(e)[:200])
    _say(number, "", error="")
    return False


_TURN = 2        # pieces for the channel being watched before another has one


def in_turn(numbers: List[int], watched: int, run: int, last: Dict[int, int]) -> List[int]:
    """Whose work is looked for first. The channel being watched, but after `_TURN` pieces
    of its own another has one: stories never stop coming, so it is never finished, and
    the other would wait for ever. `last`: when each last had a piece, as a count."""
    others = sorted((n for n in numbers if n != watched), key=lambda n: (last.get(n, 0), n))
    mine = [n for n in numbers if n == watched]
    return others + mine if run >= _TURN else mine + others


_player: Callable[[], Any] = lambda: None


def off_the_screen(number: int) -> bool:
    """After a clearing out: if that channel's news is what is being watched, on its own channel,
    look again at what should be on, which is the cards. A special report, teletext or another
    channel showing this news is left alone."""
    p = _player()
    if p is None or p._channel_number != number or not (p._news_playing() or (None,))[0]:
        return False
    p.rejoin()
    return True


def start_worker(player: Callable[[], Any], busy_when: Optional[Callable[[], bool]] = None) -> threading.Thread:
    """The newsroom itself: every channel with news on, whoever is being watched first."""
    import channels
    global _player
    _player = player

    def loop() -> None:
        run, count, last = 0, 0, {}
        while True:
            worked = False
            try:
                number_on = channels.current_number()
                for n in in_turn([c["number"] for c in channels.list_channels() if desk.on(c["number"])], number_on, run, last):
                    import picture_guard
                    import tts_prime_queue as prime
                    if n != number_on:
                        run = 0                             # its turn is used, even with nothing to do or if it goes wrong
                    prime._wait_while_busy(busy_when)
                    picture_guard.wait("the news", light_only=n != number_on)
                    with channels.scoped(n):
                        worked = tick(n, datetime.now(), n == number_on)
                    if worked:
                        count += 1
                        last[n] = count
                        run += n == number_on
                        break
            except Exception:  # noqa: BLE001
                logger.exception("The newsroom had trouble")
            time.sleep(1 if worked else 20)
    t = threading.Thread(target=loop, daemon=True, name="newsroom")
    t.start()
    return t
