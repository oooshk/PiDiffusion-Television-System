"""The standby junction: what a channel shows when it has nothing to show.

A news channel waiting for its news, an Internet TV channel whose feed has stopped, a
channel with nothing scheduled, or any that is still getting its next thing ready. It is
made like every other junction (Presentation > Junctions > Standby or breakdown), of cards
from the Producer and idents, goes round until it is not wanted, and has an announcer now
and then. A card tagged "Standby" in the Producer is enough by itself.

It has to be there at once when something has gone wrong, so it is made ahead, as one film
kept in cache/standby/<channel>/. What moves is drawn over that as it is shown: a clock, and
a countdown to when the channel will be back (`Live`). With nothing made for it, everything
is as it was: each of those has a card of its own.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

MOMENT = "standby"
HOME = Path("cache/standby")
STEPS = ("producer", "card", "ident", "bumper", "testcard", "holder", "startup_caption", "caption",
         "promo", "programme", "film", "advert", "weather", "saved")
LIVE = ("clock", "countdown")           # what a card has that is drawn as it is shown
LINES = ["Please stand by. We will be with you as soon as we can.",
         "We are sorry for the delay. Programmes will continue shortly."]
MOST_LINES, LETTERS, EVERY = 6, 200, (1, 30)
CARD_SECS, LONGEST_STEP = 15.0, 180.0
_LENGTH = 1620                          # seconds of film: a half hour slot of news is filled by it
_VERSION = 1
_W, _H, _FPS = 1280, 720, 25
_X264 = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p", "-g", "50", "-r", str(_FPS)]


def clean_announce(raw: Any) -> Dict[str, Any]:
    """{lines, every}: what the announcer says, in turn, and how many minutes apart. {} for nobody."""
    if not isinstance(raw, dict):
        return {}
    lines = raw.get("lines")
    lines = lines.splitlines() if isinstance(lines, str) else lines if isinstance(lines, list) else []
    lines = [" ".join(str(x).split())[:LETTERS] for x in lines]
    lines = [x for x in lines if x][:MOST_LINES]
    try:
        every = min(EVERY[1], max(EVERY[0], int(float(raw.get("every", 3)))))
    except (TypeError, ValueError, OverflowError):
        every = 3
    return {"lines": lines, "every": every} if lines else {}


def unsuitable(steps: List[Dict[str, Any]]) -> Optional[str]:
    """What is wrong with these steps for a standby, in words; None if nothing is."""
    bad = next((s.get("type") for s in steps if s.get("type") not in STEPS), None)
    if bad:
        return (f"A standby is made ahead and goes round, so it can't have a step of this kind in it: {str(bad).replace('_', ' ')}. "
                "Use cards, idents, a test card or a short film. For a clock, put one on a card in the Producer.")
    return None


# ------------------------------------------------------------------ what it is to be
def _plan() -> Optional[Dict[str, Any]]:
    """For the channel in scope: its sequence for now, or its cards tagged "standby", or None."""
    import producer
    import saved_sequences
    seq = saved_sequences.sequence_for_moment(MOMENT)
    if seq and seq.get("steps"):
        return {"steps": seq["steps"], "music": seq.get("music") or {}, "announce": clean_announce(seq.get("announce"))}
    cards = [t for t in producer._load_registry() if MOMENT in (t.get("kinds") or [])]
    return {"steps": [{"type": "producer", "asset_id": t["id"]} for t in cards], "music": {}, "announce": {}} if cards else None


def _flat(steps: List[Dict[str, Any]], depth: int = 0) -> List[Dict[str, Any]]:
    """The steps, with those of any sequence inside it in its place."""
    import saved_sequences
    out: List[Dict[str, Any]] = []
    for s in steps:
        if s.get("type") == "saved":
            inner = saved_sequences.get_sequence(s.get("sequence_id") or s.get("id") or s.get("ref") or "")
            if inner and depth < 3:
                out += _flat(saved_sequences.resolve_choices(inner.get("steps") or []), depth + 1)
        elif s.get("type") in STEPS:
            out.append(s)
    return out


def _stamp(p: Any) -> Any:
    try:
        st = Path(str(p)).stat()
        return [str(p), st.st_mtime_ns, st.st_size]
    except OSError:
        return [str(p), 0, 0]


def _key(plan: Dict[str, Any]) -> str:
    """Changes when anything that is seen or heard does."""
    import channels
    import producer
    told: List[Any] = [_VERSION, plan, producer._station_name(), _stamp(channels.config_path("voiceover_config.json")), _stamp(producer._station_logo_path())]
    have = {t["id"]: t for t in producer._load_registry() if t.get("id")}
    for s in _flat(plan["steps"]):
        t = have.get(s.get("asset_id"))
        if t:
            told += [producer._template_version(t), producer._logo_cache_key(t), [_stamp(f) for f in producer._files_drawn(t)]]
        elif s.get("path"):
            told.append(_stamp(s["path"]))
        elif s.get("type") in ("testcard", "holder"):
            told += [producer._template_version(x) for x in have.values() if s["type"] in (x.get("kinds") or [])]
    return hashlib.sha1(json.dumps(told, sort_keys=True, default=str).encode()).hexdigest()[:20]


def folder(number: int) -> Path:
    import channels
    name = str((channels.get(number) or {}).get("id") or number)
    return HOME / (re.sub(r"[^A-Za-z0-9_-]", "_", name) or "channel")


def is_one(path: Any) -> bool:
    """Is this file one that was made here?"""
    p = Path(str(path or ""))
    return p.suffix == ".mkv" and p.parent.parent.name == HOME.name and bool(re.fullmatch(r"[0-9a-f]{20}", p.stem))


_told: Dict[int, tuple] = {}


def wanted(number: int) -> bool:
    """Whether the channel has a standby of its own. Looked up every ten seconds at most."""
    import channels
    at, yes = _told.get(number, (0.0, False))
    if not at or time.monotonic() - at > 10:
        try:
            with channels.scoped(number):
                yes = _plan() is not None
        except Exception:  # noqa: BLE001
            logger.warning("Could not look up channel %s's standby", number, exc_info=True)
            yes = False
        _told[number] = (time.monotonic(), yes)
    return yes


def ready(number: int) -> Optional[Path]:
    """The film, if the channel has a standby and it is made: the last one, while a changed one is being made."""
    if not wanted(number):
        return None
    try:
        f = folder(number) / json.loads((folder(number) / "now.json").read_text())["file"]
        return f.resolve() if is_one(f) and f.exists() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def is_made(number: int) -> bool:
    """Whether the film there is, is of the standby as it stands now."""
    import channels
    f = ready(number)
    if f is None:
        return False
    with channels.scoped(number):
        plan = _plan()
        return plan is None or f.stem == _key(plan)


_rows: Dict[str, Dict[str, Any]] = {}


def about(path: Any) -> Dict[str, Any]:
    """{round, rows: [{from, to, live}]} of a film made here."""
    k = str(path)
    if k not in _rows:
        try:
            got = json.loads(Path(k).with_suffix(".json").read_text())
        except (OSError, ValueError):
            got = {"round": 0, "rows": []}
        _rows.clear()
        _rows[k] = got
    return _rows[k]


def counts(path: Any) -> bool:
    """Whether it has a countdown of its own, so that nothing else need say when there will be something on."""
    return any(e.get("type") == "countdown" for r in about(path).get("rows") or [] for e in r["live"])


# ------------------------------------------------------------------ making it
def _run(args: List[str], secs: float = 900) -> None:
    r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-nostdin", "-y", *args], capture_output=True, text=True, timeout=secs)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "ffmpeg failed")[-300:])


def _length(f: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)], capture_output=True, text=True, timeout=60)
    return float(r.stdout.strip())


def _has_sound(f: str) -> bool:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", f], capture_output=True, text=True, timeout=60)
    return bool(r.stdout.strip())


def _piece(src: str, secs: Optional[float], out: Path, still: bool) -> float:
    """One step as film, all of them alike so that they join. How long it came out."""
    shape = f"scale={_W}:{_H}:force_original_aspect_ratio=decrease,pad={_W}:{_H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={_FPS}"
    sound = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    if still:
        args = ["-loop", "1", "-framerate", str(_FPS), "-i", src, *sound, "-map", "0:v", "-map", "1:a", "-t", f"{secs:.2f}", "-tune", "stillimage"]
    elif _has_sound(src):
        args = ["-i", src, "-map", "0:v:0", "-map", "0:a:0", "-af", "aresample=48000,apad", "-shortest", "-t", f"{min(secs or LONGEST_STEP, LONGEST_STEP):.2f}"]
    else:
        args = ["-i", src, *sound, "-map", "0:v:0", "-map", "1:a", "-shortest", "-t", f"{min(secs or LONGEST_STEP, LONGEST_STEP):.2f}"]
    _run([*args, "-vf", shape, *_X264, "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(out)])
    return _length(out)


def _say(text: str) -> Optional[str]:
    """The line, spoken by the channel's own announcer. None if that can't be done."""
    try:
        import voiceover_config
        f = voiceover_config.resolve_voice_audio(text, "sequence")
        return str(f) if f and Path(f).exists() else None
    except Exception:  # noqa: BLE001 - the card is shown without
        logger.warning("Standby: a line could not be spoken", exc_info=True)
        return None


def spoken_at(round_: float, rows: List[Dict[str, Any]], announce: Dict[str, Any]) -> tuple:
    """(how long it is before everything has been heard once, [(seconds, line)]): each card's own
    words every time it comes round, and the announcer's in turn, `every` minutes apart."""
    lines, apart = announce.get("lines") or [], 60.0 * announce.get("every", 3)
    need = max(round_, apart * len(lines))
    times = max(1, int(-(-need // round_)))
    whole = round_ * times
    own = [(r["from"] + n * round_ + 1.0, r["say"]) for n in range(times) for r in rows if r.get("say")]
    # Nobody is talked over: an announcement waits for a card that has words of its own to be done.
    out, taken = list(own), [(r["from"] + n * round_, r["to"] + n * round_) for n in range(times) for r in rows if r.get("say")]
    for i, line in enumerate(lines):
        at = 3.0 + i * apart
        for a, b in taken:
            if a - 8 < at < b:
                at = b + 1.0
        if at < whole - 2:
            out.append((at, line))
    return whole, sorted(out)


def make(number: int, build: Callable[[Dict[str, Any]], List[str]], scanner: Any = None) -> Optional[Path]:
    """Make the channel's standby, if it has one and it is not made. `build` is the player's own
    way of turning a step into files. None if there is nothing to do."""
    import channels
    import producer
    with channels.scoped(number):
        plan = _plan()
        if plan is None:
            return None
        key, home = _key(plan), folder(number)
        out = home / f"{key}.mkv"
        if out.exists() and out.with_suffix(".json").exists():
            if not ready(number) or ready(number).name != out.name:     # put back as it was before a change
                _now(home, out)
                return out
            return None
        began = time.time()
        work = home / f".making-{key}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            rows: List[Dict[str, Any]] = []
            films: List[Path] = []
            at = 0.0
            import saved_sequences
            have = {t["id"]: t for t in producer._load_registry() if t.get("id")}
            for s in _flat(saved_sequences.resolve_choices(plan["steps"])):
                t, f = have.get(s.get("asset_id")), work / f"{len(films):02d}.mkv"
                try:
                    if t:
                        live = [e for e in t.get("elements") or [] if e.get("type") in LIVE]
                        png = work / f"{len(films):02d}.png"
                        rest = {**t, "elements": [e if e not in live else {**e, "type": "nothing"} for e in t.get("elements") or []]}
                        producer._still(rest, {"station_name": producer._station_name()}, png)
                        secs = float(s.get("seconds") or 0) or float(t.get("hold_seconds") or 0) or CARD_SECS
                        say = (s.get("voiceover") or "").strip()
                        if say and _say(say):
                            secs = max(secs, _length(Path(_say(say))) + 2.0)
                        secs = _piece(str(png), min(LONGEST_STEP, max(3.0, secs)), f, True)
                        made = [(f, secs, live, say)]
                    else:
                        made = []
                        for i, src in enumerate(build(s)):
                            f = work / f"{len(films) + i:02d}.mkv"
                            made.append((f, _piece(src, None, f, False), [], ""))
                except Exception as e:  # noqa: BLE001 - the others can still be shown
                    logger.warning("Standby: channel %s's step %r was left out: %s", number, s.get("type"), e)
                    continue
                for f, secs, live, say in made:
                    films.append(f)
                    rows.append({"from": round(at, 3), "to": round(at + secs, 3), "live": live, **({"say": say} if say else {})})
                    at += secs
            if not films:
                logger.warning("Standby: channel %s's has nothing in it that can be shown", number)
                return None
            (work / "list.txt").write_text("".join(f"file '{f.name}'\n" for f in films))
            one = work / "round.mkv"
            _run(["-f", "concat", "-safe", "0", "-i", str(work / "list.txt"), "-c", "copy", str(one)])
            round_ = _length(one)
            whole, words = spoken_at(round_, rows, plan["announce"])
            part = work / "whole.mkv"
            _sound(one, round_, whole, words, plan["music"], scanner, part)
            part2 = work / "film.mkv"
            _run(["-stream_loop", str(max(0, int(_LENGTH // whole))), "-i", str(part), "-map", "0", "-c", "copy", str(part2)])
            out.with_suffix(".json").write_text(json.dumps({"round": round_, "rows": rows}))
            part2.replace(out)
            _now(home, out)
            logger.info("Standby: channel %s's is made, %.0fs round, in %.0fs", number, round_, time.time() - began)
            return out
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _sound(one: Path, round_: float, whole: float, words: List[tuple], music: Dict[str, Any], scanner: Any, out: Path) -> None:
    """The round as many times as it takes, with the music under it and the announcer over both."""
    from playout import music_bed
    times = round(whole / round_)
    args, graph, mix = ["-stream_loop", str(times - 1), "-i", str(one)], ["[0:a]anull[bed0]"], "[bed0]"
    n = 1
    track = music_bed.resolve_track(music, scanner) if music and music.get("enabled", True) else None
    if track:
        args += ["-stream_loop", "-1", "-i", track]
        graph.append(f"[{n}:a]aresample=48000,aformat=channel_layouts=stereo,volume={float(music.get('volume_db', -12.0)):.1f}dB,atrim=0:{whole:.2f}[m]")
        graph.append("[bed0][m]amix=inputs=2:duration=first:normalize=0[bed1]")
        mix, n = "[bed1]", n + 1
    made = [(at, f) for at, f in ((at, _say(text)) for at, text in words) if f]
    for i, (at, f) in enumerate(made):
        args += ["-i", f]
        graph.append(f"[{n + i}:a]aresample=48000,aformat=channel_layouts=stereo,adelay={int(at * 1000)}:all=1[v{i}]")
    if made:
        graph.append("".join(f"[v{i}]" for i in range(len(made))) + f"amix=inputs={len(made)}:duration=longest:normalize=0,apad=whole_dur={whole:.2f},asplit[v][key]")
        graph.append(f"{mix}[key]sidechaincompress=threshold=0.02:ratio=6:attack=80:release=900[under]")
        graph.append("[under][v]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")
    else:
        graph.append(f"{mix}anull[a]")
    _run([*args, "-filter_complex", ";".join(graph), "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "flac", "-ar", "48000", "-t", f"{whole:.3f}", str(out)])


def _now(home: Path, out: Path) -> None:
    tmp = home / ".now.json"
    tmp.write_text(json.dumps({"file": out.name}))
    tmp.replace(home / "now.json")
    # Those before it: the last two are kept, as one may be on the screen.
    for f in sorted(home.glob("*.mkv"), key=lambda p: p.stat().st_mtime, reverse=True)[3:]:
        if is_one(f) and f.name != out.name:
            f.unlink(missing_ok=True)
            f.with_suffix(".json").unlink(missing_ok=True)


# ------------------------------------------------------------------ what moves
def row_at(path: Any, pos: float) -> Optional[Dict[str, Any]]:
    a = about(path)
    if not a.get("round"):
        return None
    pos %= a["round"]
    return next((r for r in a["rows"] if r["from"] <= pos < r["to"]), None)


class Live:
    """Draws the clocks and countdowns of a standby card over it as it is shown. `due()` is
    when there will be something on, or None while nobody can say."""

    FIRST, MOST = 18, 4                 # overlays, above every other one

    def __init__(self, mpv: Any, stage: Callable[[str, bytes], str], due: Callable[[datetime], Optional[datetime]]):
        self.mpv, self.stage, self.due = mpv, stage, due
        self.up: Dict[int, Any] = {}
        self._asked, self._when = 0.0, None

    def tick(self, now: Optional[datetime] = None) -> bool:
        """False if there is no standby on, and nothing of one left on the screen."""
        file = self.mpv.last_file
        on = is_one(file) and self.mpv.get("path") is not None
        pos = self.mpv.get("time-pos") if on else None
        row = row_at(file, float(pos)) if pos is not None else None
        live = (row or {}).get("live") or []
        now = now or datetime.now()
        if any(e["type"] == "countdown" for e in live) and abs(time.monotonic() - self._asked) > 5:
            self._asked = time.monotonic()
            self._when = self.due(now)
        for i in range(self.MOST):
            e = live[i] if i < len(live) else None
            if e is None:
                if i in self.up:
                    self.mpv.command("overlay-remove", self.FIRST + i)
                    del self.up[i]
                continue
            left = max(0, int(self._when.timestamp() - now.timestamp() + 0.999)) if self._when else None
            what = (left or None, self._when) if e["type"] == "countdown" else now.replace(microsecond=0, **({} if e.get("show_seconds") else {"second": 0}))
            put = (json.dumps(e, sort_keys=True), what)
            if self.up.get(i) != put:
                self._draw(i, e, now, left or None)
                self.up[i] = put
        return on or bool(self.up)

    def _draw(self, i: int, e: Dict[str, Any], now: datetime, left: Optional[int]) -> None:
        from PIL import Image, ImageDraw
        import producer
        from channel_change import _bgra
        from newsroom.strip import box
        im = Image.new("RGBA", (producer.WIDTH, producer.HEIGHT), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        if e["type"] == "clock":
            producer._draw_clock_element(d, e, {"clock_dt": now})
        else:
            producer._draw_countdown_element(im, d, e, {"count_left": left, "count_at": self._when})
        x0, y0, x1, y1 = im.getbbox() or producer._box(e)
        im = im.crop((x0, y0, x1, y1))
        sw, sh = int(self.mpv.get("osd-width") or 1920), int(self.mpv.get("osd-height") or 1080)
        w = min(sw, round(sh * 16 / 9))
        h = round(w * 9 / 16)
        k, left_, top = w / producer.WIDTH, (sw - w) // 2, (sh - h) // 2
        im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))))
        raw = self.stage(f"/tmp/tvstation-standby-{i}.bgra", _bgra(im))
        self.mpv.command("overlay-add", self.FIRST + i, left_ + round(x0 * k), top + round(y0 * k), raw, 0, "bgra", im.width, im.height, im.width * 4)

    def run(self, stop: threading.Event) -> None:
        wait = 1.0
        while not stop.wait(wait):
            try:
                wait = 0.2 if self.tick() else 1.0
            except Exception:  # noqa: BLE001 - never at the cost of the picture
                logger.exception("The standby card's clock")
                wait = 10.0


# ------------------------------------------------------------------ one to start from
def starter(number: int) -> Dict[str, Any]:
    """A standby to start from: a card with the channel's logo and a countdown, and the sequence that shows it."""
    import channels
    import producer
    import saved_sequences
    text = {"type": "text", "font_file": "fonts/FiraSansCondensed-Bold.ttf", "align": "center", "valign": "middle"}
    with channels.scoped(number):
        name = producer._station_name()
        card = producer.create_producer_template(
            "Please stand by",
            [*([] if not producer._station_logo_path() else [{"type": "image", "source": "station_logo", "image_path": "", "fit": "contain", "x_frac": 0.35, "y_frac": 0.09, "w_frac": 0.30, "h_frac": 0.34}]),
             {**text, "text": "PLEASE STAND BY", "font_size": 76, "color": "#ffffff", "x_frac": 0.05, "y_frac": 0.46, "w_frac": 0.90, "h_frac": 0.14},
             {**text, "text": "{station_name} will be with you as soon as it can", "font_size": 34, "color": "#c8d4ea", "x_frac": 0.10, "y_frac": 0.60, "w_frac": 0.80, "h_frac": 0.08},
             {"type": "rect", "fill_color": "#0a1420", "opacity": 0.7, "border_color": "#f0a830", "border_width": 3, "radius": 12, "x_frac": 0.33, "y_frac": 0.73, "w_frac": 0.34, "h_frac": 0.15},
             {**text, "type": "countdown", "text": "{count}", "waiting": "SHORTLY", "font_size": 72, "color": "#f0a830", "x_frac": 0.34, "y_frac": 0.725, "w_frac": 0.32, "h_frac": 0.14}],
            background={"type": "color", "color1": "#0a1838", "color2": "#1c3a78", "direction": "vertical", "frame": False},
            hold_seconds=20.0, kinds=[MOMENT])
        seq = saved_sequences.save_sequence("Please stand by", [{"type": "producer", "asset_id": card["id"], "title": card["name"], "seconds": 20}],
                                            use_at=[MOMENT], announce={"lines": LINES, "every": 3})
    _told.pop(number, None)
    logger.info("Standby: a card and a sequence to start from were made for %s", name)
    return seq
