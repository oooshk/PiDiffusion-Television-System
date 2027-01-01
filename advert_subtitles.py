"""Subtitles for adverts, written from what is said in them.

Nobody publishes subtitles for a 1985 biscuit advert, so these are made here
with the same speech tool as subtitle_queue, and left where playout already
looks: a .srt beside the video.

- What is wanted first: the breaks planned for today and tomorrow, on every
  channel, then whatever has been aired most.
- When: with nothing on air as fast as the machine allows; under a programme
  only while there are processors to spare and no big film is on. It stops for
  the same reasons as a film conversion: on 2026-12-25 a trial that only started
  in a quiet moment took 34 frames off Telly Addicts once the station got to
  work on the next break. Stopped for long, it gives the memory back and starts
  again later.
- Each advert once. One with music and no words is remembered as such.
- An advert that carries somebody else's subtitles loses them. In August 2026 the
  online search gave the Smash advert the film "Smash Palace", and four others
  likewise; a copy is kept in subtitle_backups/.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import textwrap
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import headroom
import subtitle_queue

logger = logging.getLogger(__name__)

_EVENTS = Path("logs/playout_events.jsonl")
_NOTES = Path("config/advert_subtitles.json")     # {path: "words" | "no words" | "failed"}
_ASIDE = Path("subtitle_backups/adverts")
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_LISTS = ("adverts", "junction_adverts", "gap_fill_adverts")
_LONGEST = 300.0            # seconds: anything longer is not an advert
_THREADS, _THREADS_CLOSED = 2, 3
_SPARE = 2.5                # processors idle before one is started under a programme
_ROOM = 1.5                 # processors the rest may use before one that is running stops
_LOOK = 5.0
_SETTLED = 60.0             # quiet for this long before it goes on
_HELD_MOST = 300.0          # the model takes most of a gigabyte: not kept waiting longer than this
_LINE = 84                  # characters: two lines on screen
_REST = 60.0                # seconds between looks when it is not the time for it
_NOTHING_LEFT = 30 * 60.0

_lock = threading.Lock()
_now: Dict[str, Any] = {"current": None, "why": "", "left": None}


# ------------------------------------------------------------------ which ones
def _notes() -> Dict[str, str]:
    try:
        return dict(json.loads(_NOTES.read_text()))
    except (OSError, ValueError):
        return {}


def _note(video: str, what: str) -> None:
    with _lock:
        n = _notes()
        n[video] = what
        part = _NOTES.with_suffix(".part")
        part.write_text(json.dumps(n, indent=1, ensure_ascii=False, sort_keys=True))
        os.replace(part, _NOTES)


def _advert_roots() -> List[str]:
    import channels
    try:
        data = json.loads((channels.CONFIG_DIR / "media_sources.json").read_text())
    except (OSError, ValueError):
        return []
    return [os.path.normpath(s["path"]) for s in data.get("sources", [])
            if str(s.get("type") or "").lower() in ("advert", "adverts") and s.get("path")]


def _planned(on: date) -> List[str]:
    """Every advert in the day's breaks, all channels, in the order they air."""
    import channels
    import dated_schedules
    out: List[Tuple[str, str]] = []
    for c in channels.list_channels():
        week = channels.config_path("schedule.json", c["number"])
        try:
            sched = json.loads(week.read_text())
            special = dated_schedules.get(dated_schedules.path_beside(week), on)
        except (OSError, ValueError):
            continue
        for slot in ((special.get("programs") if special else sched.get(_DAYS[on.weekday()])) or []):
            for part in [slot] + [b for b in slot.get("break_plan") or [] if isinstance(b, dict)]:
                for key in _LISTS:
                    out += [(str(slot.get("time") or ""), a) for a in part.get(key) or [] if isinstance(a, str)]
    return [a for _t, a in sorted(out, key=lambda x: x[0])]


def _aired() -> List[str]:
    """What has gone out, most often first."""
    n: Counter = Counter()
    try:
        with _EVENTS.open(encoding="utf-8") as fh:
            for line in fh:
                if '"advert"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("kind") == "advert" and e.get("path"):
                    n[e["path"]] += 1
    except OSError:
        pass
    return [p for p, _n in n.most_common()]


def waiting(today: Optional[date] = None) -> List[str]:
    """Adverts still without subtitles, most wanted first."""
    today = today or date.today()
    roots = [r + os.sep for r in _advert_roots()]
    notes = _notes()
    listing: Dict[str, set] = {}          # one listing a folder, not two looks a file over the network
    out: List[str] = []
    seen = set()
    for path in _planned(today) + _planned(today + timedelta(days=1)) + _aired():
        p = os.path.normpath(path)
        if p in seen:
            continue
        seen.add(p)
        if p in notes or not any(p.startswith(r) for r in roots):
            continue
        folder, name = os.path.split(p)
        if folder not in listing:
            try:
                listing[folder] = set(os.listdir(folder))
            except OSError:
                listing[folder] = set()
        if name in listing[folder] and os.path.splitext(name)[0] + ".srt" not in listing[folder]:
            out.append(p)
    return out


# ------------------------------------------------------------------- the words
_TIME = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d+)\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d+)")
_NOISE = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|[♪♫]+")
# What the model says when it hears nothing it can make out.
_FILLER = {"you", "thank you", "thanks for watching", "thank you for watching", "bye", "the end"}


def cues(text: str) -> List[Tuple[float, float, str]]:
    out = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "")):
        m = _TIME.search(block)
        if m:
            g = [int(x) for x in m.groups()]
            said = " ".join(block[m.end():].split())
            out.append((g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000, g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000, said))
    return out


def spoken(found: List[Tuple[float, float, str]], secs: float) -> List[Tuple[float, float, str]]:
    """Only what is said: no [MUSIC], nothing past the end, no line over and over."""
    out: List[Tuple[float, float, str]] = []
    for start, end, said in found:
        said = " ".join(_NOISE.sub(" ", said).split()).strip("- ")
        if not re.search(r"\w", said) or start >= secs - 0.2:
            continue
        if out and out[-1][2].lower() == said.lower():
            continue
        out.append((start, max(start + 0.8, min(end, secs)), said))
    if all(re.sub(r"[^\w ]", "", s).lower().strip() in _FILLER for _a, _b, s in out):
        return []
    return [part for a, b, s in out for part in split(a, b, s)]


def split(start: float, end: float, said: str) -> List[Tuple[float, float, str]]:
    """Two lines on screen at a time, each part up for its share of the time."""
    parts = textwrap.wrap(said, _LINE)
    out: List[Tuple[float, float, str]] = []
    for p in parts:
        at = out[-1][1] if out else start
        out.append((at, at + (end - start) * len(p) / sum(len(x) for x in parts), p))
    return out


def srt(found: List[Tuple[float, float, str]]) -> str:
    def at(t: float) -> str:
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    return "".join(f"{i}\n{at(a)} --> {at(b)}\n{s}\n\n" for i, (a, b, s) in enumerate(found, 1))


def put(text: str, where: Path) -> None:
    """Never half a file at the real name: playout may look at any moment."""
    part = where.with_name(where.name + ".part")
    part.write_text(text, encoding="utf-8")
    os.replace(part, where)


def set_aside_strangers() -> int:
    """Move away a .srt that runs on long after its advert has ended. Ours are
    not looked at again: there will be a thousand of them."""
    import duration_cache
    moved, notes = 0, _notes()
    for root in _advert_roots():
        for folder, _dirs, names in os.walk(root):
            videos = {os.path.splitext(n)[0]: n for n in names if not n.lower().endswith((".srt", ".part"))}
            for n in names:
                stem, ext = os.path.splitext(n)
                video = os.path.normpath(os.path.join(folder, videos.get(stem, "")))
                if ext.lower() != ".srt" or stem not in videos or video in notes:
                    continue
                f = Path(folder) / n
                try:
                    found = cues(f.read_text(encoding="utf-8", errors="replace"))
                    secs = float(duration_cache.get_duration(video, raw=True) or 0)
                    if not found or secs <= 0 or found[-1][0] <= secs + 5:
                        continue
                    _ASIDE.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(f, _ASIDE / n)
                    f.unlink()
                    moved += 1
                    logger.info("Advert subtitles: '%s' had another film's subtitles; moved to %s", videos[stem], _ASIDE)
                except OSError:
                    logger.warning("Advert subtitles: could not check %s", f, exc_info=True)
    return moved


_IN_NAMES = re.compile(r"\[[^\]]*\]|\([^)]*\)|\b(19|20)\d\d'?s?\b|\b\d+ ?secs?\b"
                       r"|\b(uk|tv|television|retro|classic|old|british|adverts?|ads?|commercials?|trimmed|hd)\b", re.I)


def hint(video: str) -> str:
    """What the advert is for, off its file name: told beforehand, the model
    spells the brand. Without it Shake n' Vac came out as "Shaken Back"."""
    name = " ".join(re.sub(r"[^\w'&.!?]+", " ", _IN_NAMES.sub(" ", Path(video).stem)).split())
    return f"British television advert: {name}." if name else "British television advert."


class Later(Exception):
    """Stopped for the picture's sake for too long: this one goes back in the queue."""


def listen(cmd: List[str], limit: float, stop: Optional[Callable[[], bool]] = None) -> Tuple[int, str]:
    """Run the speech tool, standing still while the station needs the machine.
    `limit` counts only the time it is allowed to run."""
    import picture_guard
    import transcode_queue
    proc = subprocess.Popen(headroom.first_to_go(cmd), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=True)
    picture, other = picture_guard.Watch(), transcode_queue._OtherWork(proc.pid)
    ran, held, quiet, still = 0.0, 0.0, 0.0, False
    try:
        while True:
            began = time.monotonic()
            try:
                err = proc.communicate(timeout=_LOOK)[1]
                return proc.returncode, err or ""
            except subprocess.TimeoutExpired:
                pass
            took = time.monotonic() - began
            why = transcode_queue._in_the_way(picture, other.cores(), _ROOM)
            if why and picture_guard.heavy():
                # Not worth waiting for, and the film needs the memory: standing
                # still through the start of The Great Escape it kept a gigabyte.
                raise Later(why)
            if still:
                held, quiet = held + took, 0.0 if why else quiet + took
                if quiet >= _SETTLED or not picture_guard.showing():
                    os.killpg(proc.pid, signal.SIGCONT)
                    still, held = False, 0.0
                elif held >= _HELD_MOST:
                    raise Later(why or "the station is busy")
            else:
                ran += took
                if ran > limit:
                    raise subprocess.TimeoutExpired(cmd, limit)
                if why:
                    os.killpg(proc.pid, signal.SIGSTOP)
                    still, quiet = True, 0.0
            if stop and stop():
                raise Later("switched off")
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()


def make(video: str, cfg: Dict[str, Any], stop: Optional[Callable[[], bool]] = None) -> str:
    """Listen to one advert and write its .srt. Returns what to note about it."""
    import picture_guard
    info = subtitle_queue.availability()
    tmp = Path(tempfile.mkdtemp(prefix="adsubs-"))
    try:
        wav = tmp / "a.wav"
        if not subtitle_queue._extract_audio(video, wav, timeout=300):
            return "failed"
        secs = wav.stat().st_size / 32000.0
        if secs > _LONGEST:
            return "failed"
        model = next((m["path"] for m in subtitle_queue.available_models() if m["name"] == cfg.get("advert_model")),
                     info["model"])
        threads = _THREADS if picture_guard.showing() else _THREADS_CLOSED
        try:
            code, err = listen(["nice", "-n", "19", info["binary"], "-m", model, "-f", str(wav), "-t", str(threads),
                                "--prompt", hint(video), "-osrt", "-of", str(tmp / "a")], max(1800.0, secs * 30), stop)
        except subprocess.TimeoutExpired:
            code, err = 1, "took far too long"
        if code != 0 or not (tmp / "a.srt").exists():
            logger.warning("Advert subtitles: nothing for %s: %s", Path(video).name, err.strip()[-200:])
            return "failed"
        found = spoken(cues((tmp / "a.srt").read_text(encoding="utf-8", errors="replace")), secs)
        if not found:
            return "no words"
        put(srt(found), Path(video).with_suffix(".srt"))
        return "words"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ----------------------------------------------------------------- when it may
def _idle_cores(over: float = 5.0) -> float:
    def read() -> Tuple[int, int]:
        with open("/proc/stat") as fh:
            t = [int(x) for x in fh.readline().split()[1:9]]
        return sum(t), t[3] + t[4]
    a = read()
    time.sleep(over)
    b = read()
    return (b[1] - a[1]) / max(1, b[0] - a[0]) * (os.cpu_count() or 1)


def in_the_way(busy_when: Optional[Callable[[], bool]] = None) -> Optional[str]:
    """Why not now, or None."""
    import picture_guard
    import promo_reels
    import tts_prime_queue
    if tts_prime_queue._worker_lock.locked() or promo_reels.making():
        return "tomorrow's announcements and trailers come first"
    if not picture_guard.showing():
        return None
    if picture_guard.heavy():
        return "a big film is on"
    if busy_when and busy_when():
        return "a break is being put together"
    if _idle_cores() < _SPARE:
        return "the station is busy"
    return None


def status() -> Dict[str, Any]:
    n = Counter(_notes().values())
    return {**_now, "done": n["words"], "no_words": n["no words"], "failed": n["failed"]}


def start_worker(busy_when: Optional[Callable[[], bool]] = None) -> threading.Thread:
    def on() -> bool:
        return bool(subtitle_queue.load_config().get("adverts"))

    def loop() -> None:
        queue: List[str] = []
        read = 0.0
        while True:
            pause = _REST
            try:
                if not on() or not subtitle_queue.availability()["ready"]:
                    _now.update(current=None, why="switched off", left=None)
                    queue = []
                else:
                    why = in_the_way(busy_when)
                    if why:
                        _now.update(current=None, why=why)
                    else:
                        if not queue or time.monotonic() - read > 3600:
                            set_aside_strangers()
                            queue, read = waiting(), time.monotonic()
                        _now.update(why="", left=len(queue))
                        if queue and not headroom.may_start("speech"):
                            _now.update(why="waiting for room in memory")
                        elif queue:
                            video = queue.pop(0)
                            _now.update(current=Path(video).name)
                            began = time.monotonic()
                            try:
                                what = make(video, subtitle_queue.load_config(), stop=lambda: not on())
                                _note(video, what)
                            except Later as e:
                                queue.insert(0, video)
                                what = f"put off, {e}"
                            logger.info("Advert subtitles: '%s': %s, %.0fs, %d to go", Path(video).name, what,
                                        time.monotonic() - began, len(queue))
                            _now.update(current=None, left=len(queue))
                            pause = 2.0
                        else:
                            pause = _NOTHING_LEFT
            except Exception:  # noqa: BLE001 - never worth more than a line in the log
                logger.exception("Advert subtitles")
                pause = _NOTHING_LEFT
            time.sleep(pause)

    t = threading.Thread(target=loop, daemon=True, name="advert-subtitles")
    t.start()
    return t
