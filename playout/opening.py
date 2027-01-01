"""The opening: what plays between closedown and the day's first programme.

A saved sequence set to "Start of day" (Presentation > Junctions). The closedown
stops early by its length, and it is timed BACKWARDS from the first programme:
every item is made and measured some minutes ahead, and the start-up caption at
the front takes up whatever is left, so the last item ends as the programme is
due. Joined late (a channel change, a restart), items are left out from the
front.

If it cannot be made, the day opens as it did before, on the ordinary junction.
"""

from __future__ import annotations

import hashlib
import logging
import random
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import duration_cache

logger = logging.getLogger(__name__)

CACHE_DIR = Path("cache/normalized/openings")
# Never part of an opening: adverts before the first programme, and the things
# that belong to the closedown itself.
_LEFT_OUT = ("advert_break", "closedown", "standby")
_MUSIC_FADE = 2.5


def _secs_now() -> float:
    n = datetime.now()
    return n.hour * 3600 + n.minute * 60 + n.second + n.microsecond / 1e6


def _mins(hhmm: Any) -> int:
    try:
        h, m = str(hhmm).split(":")[:2]
        return int(h) * 60 + int(m)
    except (ValueError, TypeError):
        return -1


def highlights(slots: List[dict], first: int) -> List[tuple]:
    """(title, "HH:MM") of up to two programmes worth naming at the start of the
    day whose first programme is slots[first]: the longest of the day and the
    longest of the evening. An 18 is not named at breakfast."""
    from playout.llm_script import sidecar
    from title_utils import clean_title
    opens = _mins(slots[first].get("time"))
    seen = {(clean_title(slots[first].get("title")) or "").lower()}
    day, evening = [], []
    for s in slots[first + 1:]:
        at = _mins(s.get("time"))
        if at <= opens or s.get("type") == "closedown":
            break
        title = (clean_title(s.get("title")) or "").strip()
        path = s.get("media") or s.get("path")
        if (not path or not title or title.lower() in seen or s.get("no_breaks") or s.get("disabled")
                or float(s.get("duration") or 0) < 25 or at < opens + 60):
            continue
        if str((sidecar(path) or {}).get("rating") or "").upper() in ("18", "R18", "X"):
            continue
        (evening if at >= 19 * 60 else day).append((float(s["duration"]), -at, title, s["time"]))
        seen.add(title.lower())
    # The evening means up to ten: nobody is told at breakfast about 1am.
    evening = [e for e in evening if -e[1] <= 22 * 60]
    return [(t, at) for _d, _a, t, at in ([max(day)] if day else []) + ([max(evening)] if evening else [])]


class OpeningMixin:
    """Mixed into DirectPlayout, whose step builder, clocks and mpv it uses."""

    # How long before its first item everything is made.
    _OPENING_BUILD_SECS = 1200         # 617 s on 2026-12-29, and it opened a minute late
    _OPENING_CAPTION_SECS = 120.0       # a caption step with no length of its own
    _OPENING_CAPTION_LEAST = 2.0

    # ------------------------------------------------------------ planning
    def _opening_for(self, opens_at: int, slots: List[dict], idx: int) -> Optional[Dict[str, Any]]:
        """The opening between closedown slot `idx` and the programme due at
        `opens_at`, or None: no sequence is set for it, or this closedown is not
        the end of a night (too short for one)."""
        if idx + 1 >= len(slots) or opens_at >= 24 * 3600:
            return None
        first = slots[idx + 1]
        if first.get("type") not in self._PROG_TYPES or not (first.get("media") or first.get("path")):
            return None
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        key = (midnight.date(), int(opens_at), self._channel_gen, first.get("media") or first.get("path"))
        have = getattr(self, "_opening", None)
        if have and have["key"] == key:
            return have
        try:
            import saved_sequences
            seq = saved_sequences.sequence_for_moment("startup", midnight + timedelta(seconds=opens_at))
        except Exception:  # noqa: BLE001
            logger.exception("Opening: could not read its sequence")
            return None
        steps = [s for s in (seq or {}).get("steps") or [] if s.get("type") not in _LEFT_OUT]
        if not steps:
            return None
        cap = next((i for i, s in enumerate(steps) if s.get("type") == "startup_caption"), None)
        # The cards that follow the caption belong to it: they come up one out
        # of another, over the same music.
        more = cap + 1 if cap is not None else 0
        while cap is not None and more < len(steps) and self._opening_plain_card(steps[more]):
            more += 1
        length = sum(self._opening_guess(s) for s in steps)
        row = _mins(slots[idx].get("time")) * 60
        if row >= 0 and (opens_at - row) % 86400 < 1.5 * length:
            return None
        self._opening = {
            "key": key, "name": seq.get("name") or "Opening", "steps": steps, "cap": cap,
            "cards": list(range(cap + 1, more)) if cap is not None else [],
            "music": seq.get("music") or {}, "opens": int(opens_at), "starts": int(opens_at - length),
            "epoch": midnight.timestamp() + opens_at, "slots": slots, "first": idx + 1,
            "parts": [], "caption": None, "ready": threading.Event(), "asked": False}
        return self._opening

    def _opening_plain_card(self, step: dict) -> bool:
        return (step.get("type") == "card" and bool(step.get("asset_id")) and step.get("pick") != "random"
                and self._step_voice(step) == "off" and not self._is_clock_card(step))

    def _opening_guess(self, step: dict) -> float:
        """How long a step will run, before it is made."""
        try:
            hold = float(step.get("hold") or 0)
        except (TypeError, ValueError):
            hold = 0.0
        if step.get("type") == "startup_caption":
            return hold if hold > 0 else self._OPENING_CAPTION_SECS
        if hold > 0:
            return hold
        if step.get("type") == "ident" and self._step_voice(step) != "off":
            return 20.0         # the good morning is longer than a "now on"
        return float(self._estimate_seq_step_seconds(step))

    def _prepare_opening(self, op: Dict[str, Any], slots: List[dict], idx: int) -> None:
        """Have it made in the background, starting some minutes before it airs."""
        if op["asked"]:
            return
        op["asked"] = True

        def make() -> None:
            began = time.time()
            try:
                self._make_opening(op)
                logger.info("Opening '%s' made in %.0fs: %d item(s), %02d:%02d:%02d to %02d:%02d",
                            op["name"], time.time() - began, len(op["parts"]),
                            op["starts"] // 3600, op["starts"] % 3600 // 60, op["starts"] % 60,
                            op["opens"] // 3600, op["opens"] % 3600 // 60)
            except Exception:  # noqa: BLE001: the day opens on the ordinary junction
                logger.exception("Opening: could not be made")
                op["parts"] = []
            finally:
                op["ready"].set()
        self._ready_for_opening(op["opens"], slots, idx, then=make,
                                lead=op["opens"] - op["starts"] + self._OPENING_BUILD_SECS)

    # ------------------------------------------------------------ making it
    def _make_opening(self, op: Dict[str, Any]) -> None:
        """Every item as a finished file with its real length: the clock last but
        one, because only then is the second it goes out known, and the
        caption's music last, because it ends where the rest begins."""
        from title_utils import clean_title
        slots, first = op["slots"], op["first"]
        title = clean_title(slots[first].get("title"))
        cap, cards = op["cap"], op.get("cards") or []
        if cap is not None:
            op["caption"] = self._opening_caption(op)
        made: List[Dict[str, Any]] = []
        self._junction_build_local.title = title
        try:
            # Joined late there is still time for a line while the card is up.
            with self._voiceover_due_by(max(op["starts"], _secs_now() + 45)):
                for i, step in enumerate(op["steps"]):
                    if self._stop.is_set() or self._channel_gen != op["key"][2]:
                        return
                    if i == cap or i in cards:
                        continue
                    if step.get("type") == "clock" or (step.get("type") == "card" and self._is_clock_card(step)):
                        made.append({"step": step, "clock": True, "file": None,
                                     "secs": self._opening_clock_voice(op, step, title)[1] + 0.6})
                        continue
                    files = self._opening_ident(op, step) if step.get("type") == "ident" \
                        else list(self._build_sequence_step(step) or [])
                    if not files:
                        logger.warning("Opening: nothing could be made for its %s", step.get("type"))
                    for f in files:
                        made.append({"step": step, "file": f, "secs": self._opening_length(step, f, len(files))})
        finally:
            self._junction_build_local.title = None
        # What is ahead of the caption (a fade, say) keeps its place in front.
        ahead = [i for i, s in enumerate(op["steps"]) if cap is not None and i < cap]
        for m in made:
            m["ahead"] = any(m["step"] is op["steps"][i] for i in ahead)
        rest = [m for m in made if not m["ahead"]]
        shown = max(0.0, op["opens"] - op["starts"] - sum(m["secs"] for m in made))
        music = self._opening_music(op) if op["caption"] or any(m.get("clock") for m in made) else None
        for i, m in enumerate(rest):
            if not m.get("clock"):
                continue
            airs = op["epoch"] - sum(x["secs"] for x in rest[i:])
            # Not a piece that has just come to its end with the cards.
            carry = music if i == 0 and op["caption"] and not self._opening_whole(op, music) else None
            m["file"] = self._opening_clock(op, m, airs, title, carry, shown)
            if m["file"] is None:
                logger.warning("Opening: no clock could be made")
        # The music dies away under the caption, or under the clock that follows it.
        clock_next = bool(rest and rest[0].get("clock") and rest[0]["file"] and rest[0].get("music"))
        if op["caption"] and shown > 0:
            film = self._opening_film(op, shown) if cards else None
            if music and self._opening_whole(op, music):
                music = self._opening_timed(music, shown)
            if film or music:
                scored = self._opening_scored(film or op["caption"], music, shown, fade=not clock_next)
                if scored:
                    op["caption"], op["scored"] = scored, shown
        op["parts"] = [m for m in made if m["file"]]

    def _opening_length(self, step: dict, f: str, of: int) -> float:
        try:
            hold = float(step.get("hold") or 0)
        except (TypeError, ValueError):
            hold = 0.0
        if hold > 0:
            return hold / of
        if step.get("type") == "fade":
            return self._estimate_seq_step_seconds(step) + 0.6
        return float(duration_cache.get_duration(f) or 10.0) + 0.6      # the changeover

    def _opening_caption(self, op: Dict[str, Any]) -> Optional[str]:
        """The start-up card, drawn for the day that is opening; it loops, so
        it carries no fades."""
        import producer
        from direct_playout import _RENDER_CACHE_DIR
        from playout.startup_caption import ensure_startup_caption
        try:
            card = producer.render_for_context(
                "startup", {"clock_dt": datetime.fromtimestamp(op["epoch"])}, _RENDER_CACHE_DIR,
                hold_seconds=20.0, fades=False)
        except Exception:  # noqa: BLE001
            logger.exception("Opening: the start-up card could not be drawn")
            card = None
        return self._manifest_to_file(card or ensure_startup_caption(_RENDER_CACHE_DIR))

    def _opening_film(self, op: Dict[str, Any], secs: float) -> Optional[str]:
        """The caption and the cards after it as ffmpeg's list of short clips:
        each card comes up out of the one before and is then held. A still is
        encoded once and repeated, so a quarter of an hour takes seconds."""
        import producer
        from playout.asset_pipeline import COLOR_ARGS
        context = {"clock_dt": datetime.fromtimestamp(op["epoch"]), "station_name": producer._station_name()}
        shown: List[tuple] = []
        for i in [op["cap"], *op["cards"]]:
            step = op["steps"][i]
            png = self._opening_file(".png", op["key"], i, step)
            try:
                if i == op["cap"]:
                    if not any("startup" in (t.get("kinds") or []) for t in producer._load_registry()):
                        continue            # the built-in slide is a clip, not a design
                    producer.render_still("startup", context, {}, png)
                elif not producer.render_still_by_id(step["asset_id"], context, png):
                    logger.info("Opening: a card with nothing to show is left out")
                    continue
                # Known by what is on it, so a card changed since is made again.
                shown.append((str(png.replace(self._opening_file(".png", png.read_bytes()))),
                              self._opening_guess(step)))
            except Exception:  # noqa: BLE001
                logger.exception("Opening: a card could not be drawn")
        if not shown:
            return None

        def clip(n: int, inputs: List[str], graph: str, *what: Any) -> Optional[str]:
            # Each picture is read and converted once, and then repeated.
            frames = 25 * (n + 1)
            stills = "".join(f"[{k}:v]scale=1280:720:out_color_matrix=bt709:out_range=tv,setsar=1,format=yuv420p,"
                             f"loop=loop={frames}:size=1,setpts=N/25/TB,fps=25,trim=end_frame={frames}[p{k}];"
                             for k in range(len(inputs)))
            out = self._opening_file(".mp4", n, inputs, graph, *what)
            return str(out) if out.exists() else self._opening_run(
                [*(a for f in inputs for a in ("-i", f)), "-filter_complex", f"{stills}{graph},format=yuv420p[v]",
                 "-map", "[v]", "-an", "-t", str(n), *COLOR_ARGS, "-c:v", "libx264", "-preset", "veryfast",
                 "-tune", "stillimage", "-crf", "17", "-bf", "0", "-g", "250", "-video_track_timescale", "12800"], out)
        lines, total, last = [], sum(h for _p, h in shown), None
        for k, (png, hold) in enumerate(shown):
            join = 4 if last is None else 2
            n = max(join + 1, round(secs * hold / total)) + (6 if k == len(shown) - 1 else 0)   # never run out
            up = clip(join, [png], "[p0]fade=t=in:d=3") if last is None else clip(
                join, [last, png], "[p0][p1]xfade=transition=fade:duration=1.6:offset=0.2")
            ten, one = clip(10, [png], "[p0]null"), clip(1, [png], "[p0]null")
            if not (up and ten and one):
                return None
            lines += [up] + [ten] * ((n - join) // 10) + [one] * ((n - join) % 10)
            last = png
        out = self._opening_file(".txt", lines)
        out.write_text("ffconcat version 1.0\n" + "".join(f"file '{f}'\n" for f in lines))
        return str(out)

    def _opening_ident(self, op: Dict[str, Any], step: dict) -> List[str]:
        """The ident, with the station's good morning over it (or the step's own
        words, or nothing)."""
        voice = self._step_voice(step)
        if voice == "custom":
            return list(self._build_sequence_step(step) or [])
        files = list(self._build_sequence_step({**step, "voice": "off", "voiceover": None}) or [])
        if files and voice == "default":
            text = self._opening_words(op)
            self._log_vo("opening", text)
            files[0] = self._clip_with_voiceover(files[0], text, ident=True) or files[0]
        return files

    def _opening_clock_voice(self, op: Dict[str, Any], step: dict, title: Optional[str]) -> tuple:
        """(its line or None, how long the clock is held). With no ident to say
        good morning over, the clock says it."""
        hold = self._clock_step_hold(step, step.get("type") == "card")
        if self._step_voice(step) == "off":
            vo = None
        elif any(s.get("type") == "ident" and self._step_voice(s) != "off" for s in op["steps"]):
            vo = self._clock_vo(title, op["epoch"], synth=True)
        else:
            if "greeting" not in op:
                op["greeting"] = self._opening_greeting(op)
            vo = op["greeting"]
        return vo, max(hold, self._VO_LEAD_SECONDS + vo["secs"] + 1.0) if vo else hold

    def _opening_greeting(self, op: Dict[str, Any]) -> Optional[dict]:
        """The good morning, spoken: {"audio", "secs"}."""
        try:
            import voiceover_config
            text = self._opening_words(op)
            audio = voiceover_config.resolve_voice_audio(text, "clock")
            secs = duration_cache.get_duration(str(audio)) if audio else None
            if secs:
                self._log_vo("opening", text)
                return {"audio": str(audio), "secs": float(secs)}
        except Exception:  # noqa: BLE001 - the clock airs silent
            logger.exception("Opening: its good morning could not be spoken")
        return None

    @staticmethod
    def _opening_words(op: Dict[str, Any]) -> str:
        from playout.continuity_script import opening_line
        slots, first = op["slots"], op["first"]
        return opening_line(slots[first].get("title"), highlights(slots, first),
                            int(op["opens"] // 3600), random.Random(str(op["key"])))

    def _opening_clock(self, op: Dict[str, Any], m: Dict[str, Any], airs: float, title: Optional[str],
                       music: Optional[tuple], played: float) -> Optional[str]:
        """The clock for the second it goes out, speaking its line or carrying on
        the caption's music."""
        from playout import clock_reel
        step = m["step"]
        vo, hold = self._opening_clock_voice(op, step, title)
        face = self._clock_face(step, step.get("asset_id") if step.get("type") == "card" else None)
        reel = self._clock_reel_for(face, airs - 20, airs + hold + 20) \
            or self._build_clock_reel(face, airs - 30, airs + hold + 30)
        if not reel:
            return None
        sound = None
        if vo:
            # Said so as to finish as the programme is about to begin.
            sound = clock_reel.voice_track(
                vo["audio"], max(self._VO_LEAD_SECONDS, hold - vo["secs"] - 2.5), hold)
        elif music:
            sound = self._opening_sound(music, played, hold)
            m["music"] = bool(sound)
        return clock_reel.make_edl(reel, hold, sound)

    # -------------------------------------------------------------- its music
    def _opening_music(self, op: Dict[str, Any]) -> Optional[tuple]:
        """(file, seconds into it, level in dB), a different stretch each day."""
        want = op["music"]
        if not want or want.get("enabled") is False:
            return None
        path = (want.get("path") or "").strip()
        if not path and want.get("source"):
            path = (self._pick_from_source(want["source"]) or {}).get("path") or ""
        if not path or not self._safe_exists(path):
            logger.warning("Opening: its music could not be found")
            return None
        spare = (duration_cache.get_duration(path) or 0.0) - (op["opens"] - op["starts"]) - 30
        at = random.Random(str(op["key"])).uniform(0, spare) if spare > 0 else 0.0
        return path, at, float(want.get("volume_db", -12.0))

    @staticmethod
    def _opening_whole(op: Dict[str, Any], music: Optional[tuple]) -> bool:
        """A tune no longer than the opening is played whole, not a stretch of it."""
        secs = duration_cache.get_duration(music[0]) if music else None
        return bool(secs) and secs <= op["opens"] - op["starts"]

    @staticmethod
    def _opening_timed(music: tuple, shown: float) -> tuple:
        """...and ends as the cards do. The time over, if there is much, has the
        end of an earlier playing of it; a few seconds are left quiet."""
        path, _at, level = music
        secs = duration_cache.get_duration(path)
        over = shown % secs
        return (path, secs - over, level) if over > 30 or shown < secs else (path, -over, level)

    @staticmethod
    def _opening_file(suffix: str, *what: Any) -> Path:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        for old in CACHE_DIR.iterdir():         # a day's are no use the day after
            if time.time() - old.stat().st_mtime > 2 * 86400:
                old.unlink(missing_ok=True)
        return (CACHE_DIR / (hashlib.md5(repr(what).encode()).hexdigest() + suffix)).resolve()

    @staticmethod
    def _opening_run(cmd: List[str], out: Path) -> Optional[str]:
        r = subprocess.run(["nice", "-n", "10", "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *cmd, str(out)],
                           capture_output=True, text=True, timeout=500)
        if r.returncode != 0 or not out.exists():
            logger.warning("Opening: ffmpeg failed: %s", r.stderr.strip()[-300:])
            out.unlink(missing_ok=True)
            return None
        return str(out)

    def _opening_scored(self, card: str, music: Optional[tuple], secs: float, fade: bool) -> Optional[str]:
        """The card's picture, looped (or the film of several) without
        re-encoding, with the music on it. A start before 0 is a wait."""
        out = self._opening_file(".mp4", card, music, secs, fade)
        # A little over, so the last frame is never waited on.
        tail = f",afade=t=out:st={max(0.0, secs - _MUSIC_FADE):.2f}:d={_MUSIC_FADE}" if fade else ""
        picture = ["-f", "concat", "-safe", "0", "-i", card] if card.endswith(".txt") \
            else ["-stream_loop", "-1", "-i", card]
        if music:
            path, at, level = music
            wait = f"adelay={int(-at * 1000)}:all=1," if at < 0 else ""
            # -vn: a music video's picture is not even read.
            sound = ["-vn", "-stream_loop", "-1", "-ss", f"{max(0.0, at):.2f}", "-i", path]
            heard = f"volume={level}dB,afade=t=in:d=1.5,{wait}anull{tail}"
        else:
            sound, heard = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"], "anull"
        return self._opening_run(
            [*picture, *sound, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-af", heard,
             "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", "-t", f"{secs + 5:.2f}",
             "-movflags", "+faststart"], out)

    def _opening_sound(self, music: tuple, played: float, secs: float) -> Optional[str]:
        """The next stretch of the music, dying away, for the clock."""
        path, at, level = music
        out = self._opening_file(".wav", music, played, secs)
        start, whole = at + played, duration_cache.get_duration(path) or 0.0
        if whole > 0:
            start %= whole              # a short track has come round again
        return self._opening_run(
            ["-vn", "-stream_loop", "-1", "-ss", f"{start:.2f}", "-i", path, "-map", "0:a:0", "-t", f"{secs:.2f}",
             "-af", f"volume={level}dB,afade=t=out:st={max(0.0, secs - _MUSIC_FADE):.2f}:d={_MUSIC_FADE}",
             "-ar", "48000", "-ac", "2"], out)

    # ------------------------------------------------------------- playing it
    def _play_opening(self, op: Dict[str, Any]) -> bool:
        """Put it out. False if there is nothing to put out, for the ordinary
        opening instead; True if it ran or somebody took the screen over."""
        def live() -> bool:
            return not self._stop.is_set() and self._hold_files is None
        opens = op["opens"]
        if live() and not op["ready"].is_set():
            # Joined late, or a slow night: the card waits for the rest.
            logger.info("Opening: waiting for it to be made")
            up = None
            while live() and not op["ready"].is_set() and _secs_now() < opens - 2:
                f = op["caption"] or self._testcard_file()
                # Not by asking mpv which file it has: it answers with the full
                # path, and the card was started again twice a second.
                if f and (f != up or self.mpv.get("path") is None):
                    up = f
                    self.mpv.loadfile(f)
                    self.mpv.command("set_property", "loop-file", "inf")
                op["ready"].wait(0.5)
        if not live():
            return True
        parts = list(op["parts"])
        if not op["ready"].is_set() or not parts:
            return False
        left = opens - _secs_now()
        while parts and sum(p["secs"] for p in parts) > left + 2:
            gone = parts.pop(0)
            logger.info("Opening: joined late, so its %s is left out", gone["step"].get("type"))
        if not parts:
            return False
        self._current_programme = None
        self._now = {"title": op["name"], "type": "startup"}
        self._mark_junction_aired_for(opens)
        logger.info("Opening '%s': %d item(s), %.0fs to the first programme", op["name"], len(parts), left)
        self.mpv.command("set_property", "loop-file", "no")
        shown = False
        for i, p in enumerate(parts):
            if not shown and not p.get("ahead"):
                shown = True
                if not self._opening_card_until(op, opens - sum(x["secs"] for x in parts[i:])):
                    return True
            if not live():
                return True
            step = p["step"]
            hold = p["secs"] if float(step.get("hold") or 0) > 0 else None
            # The last may finish what it is saying.
            self._play_seq_part(p["file"], hold, step, opens + self._closing_overrun_secs(), moment="startup")
        return True

    def _opening_card_until(self, op: Dict[str, Any], until: float) -> bool:
        """The caption (the test card, in a sequence without one), up to `until`:
        it takes up the time there is, so that the rest ends as the programme
        is due. False if the screen was taken over."""
        secs = until - _secs_now()
        card = op["caption"] or self._testcard_file()
        if secs < self._OPENING_CAPTION_LEAST or not card:
            return True
        started = time.time()
        # Joined late, it is taken up where it would have been: it is timed to
        # end with the music.
        late = (op.get("scored") or 0.0) - secs
        self._play_step_clip(card, int(until) + 1, secs, loop_held=True, **({"start": late} if late > 3 else {}))
        self._log_step_air(card, {"type": "startup_caption", "title": "Start-up caption"}, started, "startup")
        return not self._stop.is_set() and self._hold_files is None
