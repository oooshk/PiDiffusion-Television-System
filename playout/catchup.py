"""Catch-up: a programme chosen from the guide, its progress bar and its adverts.

A held programme like any other (DirectPlayout.hold), but with somebody
watching THIS one: the skip and pause keys put up a bar saying how far in they
are, and there can be advert breaks, in the places the programme would have
them on air and one before it starts. guide_config's `catchup_adverts`:

  off        none
  skippable  they play, and the forward keys skip them; skipping the programme
             past a break leaves that break out
  locked     they play in full; skipping the programme past a break plays that
             break first and then lands where it was asked to

A break plays once. Winding back over one does not bring it round again.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import duration_cache
import film_speed

logger = logging.getLogger(__name__)

_POLL = 0.3
# How long the ident card (or a blank screen) may wait for the first adverts to
# be chosen before the programme simply starts without them.
_FIRST_BREAK_WAIT = 4.0


class CatchupMixin:
    """Mixed into DirectPlayout, whose mpv, hold and advert draw it uses."""

    def _catchup_now(self) -> Optional[Dict[str, Any]]:
        """The catch-up programme on screen, or None."""
        st = getattr(self, "_catchup", None)
        if st and self._hold_files is not None and st["gen"] == self._hold_gen:
            return st
        return None

    # ------------------------------------------------------------- playing
    def _play_catchup(self, files: List[str], gen: int, start: float,
                      info: Optional[dict]) -> bool:
        """Play the ident card (when starting from the top), then the programme
        with its breaks. True if it ran to its end."""
        info = info or {}
        st = self._catchup = {
            "gen": gen, "media": files[-1], "title": self._hold_label or "",
            "pos": max(0.0, start), "dur": (duration_cache.get_duration(files[-1]) or 0.0) * film_speed.speed_of(files[-1]),
            "mode": "off", "breaks": [], "had": list(info.get("done") or []),
            "channel": info.get("channel"), "ads": None, "jump": None, "up": False, "spans": [],
            "finished": False, "ready": threading.Event(), "lock": threading.Lock()}

        def live() -> bool:
            return (not self._stop.is_set() and self._hold_files is not None
                    and self._hold_gen == gen)

        threading.Thread(target=self._choose_catchup_adverts, args=(st, live),
                         daemon=True, name="catchup-adverts").start()
        if len(files) > 1 and start <= 1:
            self._catchup_clip(files[0], live)
        waited = time.monotonic()
        while live() and not st["ready"].is_set() and time.monotonic() - waited < _FIRST_BREAK_WAIT:
            time.sleep(0.1)
        for b in list(st["breaks"]):
            if b["at"] <= 0 and not b["done"]:
                self._play_catchup_break(st, [b], live)
        if not live():
            return False
        self._load_catchup(st)
        while live():
            if self.mpv.get("path") is None or self.mpv.get("eof-reached"):
                st["finished"] = True
                return True
            pos = self.mpv.get("time-pos")
            with st["lock"]:
                jump, st["jump"] = st["jump"], None
                if jump is not None:
                    st["pos"] = jump
                elif isinstance(pos, (int, float)):
                    st["pos"] = float(pos)
                due = [b for b in st["breaks"] if not b["done"] and 0 < b["at"] <= st["pos"]]
                if due:
                    st["up"] = False        # the skip keys now act on the adverts
            if due:
                self._play_catchup_break(st, due, live)
                if live():
                    self._load_catchup(st)
            elif jump is not None:
                self.mpv.command("seek", jump, "absolute")
            else:
                # Another channel's adverts left in the recording: with ours
                # going in at the same place, theirs are jumped, as on air.
                end = next((e for s, e in st["spans"] if s <= st["pos"] < e - 1), None)
                if end is not None:
                    self.mpv.command("seek", end, "absolute")
            self._hold_changed.wait(_POLL)
        return False

    def _load_catchup(self, st: Dict[str, Any]) -> None:
        self.mpv.loadfile(st["media"])
        self._log_step_air(st["media"], {"type": "hold"}, time.time(), "catch-up", finished=False)
        if st["pos"] > 0.5:
            self._seek_when_ready(st["pos"])
        else:
            self._wait_playing()
        self._set_dog()
        st["up"] = True

    def _catchup_clip(self, path: str, live, ads: Optional[dict] = None) -> None:
        """One card or advert, to its end or until it is skipped."""
        self.mpv.loadfile(path)
        self._log_step_air(path, {"type": "hold"}, time.time(), "catch-up", finished=False)
        self._wait_playing()
        self._set_dog()
        while live() and not (ads and (ads["next"] or ads["all"])):
            if self.mpv.get("path") is None or self.mpv.get("eof-reached"):
                return
            self._hold_changed.wait(_POLL)

    def _play_catchup_break(self, st: Dict[str, Any], due: List[dict], live) -> None:
        """The last of the breaks that are due; however many were skipped past,
        one is played and the rest are let off."""
        spots = [p for p in due[-1]["spots"] if self._safe_exists(p)]
        ads = {"n": len(spots), "i": 0, "next": False, "all": False}
        self._tape_unpause()        # a pause would freeze the first advert
        self._tape_osd_clear()
        st["ads"] = ads
        logger.info("Catch-up: %d advert(s) at %.0fs (%s)", len(spots), due[-1]["at"], st["mode"])
        try:
            for i, p in enumerate(spots):
                if not live() or ads["all"]:
                    break
                ads["i"], ads["next"] = i + 1, False
                self._catchup_clip(p, live, ads)
                self._tape_unpause()
        finally:
            st["ads"] = None
        if live():                  # left part way through, it is still owed
            for b in due:
                b["done"] = True

    # ------------------------------------------------------ choosing adverts
    def _choose_catchup_adverts(self, st: Dict[str, Any], live) -> None:
        """Where the breaks go and what is in them, worked out while the ident
        card is up. The first is ready to play before the rest are chosen."""
        try:
            import channels
            import guide_config
            import inserted_breaks
            from direct_playout import _load_advert_rules
            cfg = guide_config.load()
            if cfg["catchup_adverts"] == "off":
                return
            with channels.scoped(st["channel"]):
                rules = _load_advert_rules()    # a channel without adverts has none here
            if not rules.get("enabled"):
                return
            st["mode"] = cfg["catchup_adverts"]
            used: set = set()

            def add(at: float) -> None:
                if any(abs(at - h) < 1 for h in st["had"]):
                    return
                picks = self._pick_break_adverts(rules, cfg["catchup_advert_seconds"] + 3.0, by_hand=True)
                spots = [p for p in picks if p not in used]
                used.update(spots)
                if spots and live():
                    st["breaks"].append({"at": at, "spots": spots, "done": False})
            add(0.0)
            st["ready"].set()
            cmap = inserted_breaks.content_map(st["media"])
            st["spans"] = cmap.spans
            for t in self.predict_break_offsets(st["media"], st["media"], rules):
                if not live():
                    return
                add(cmap.to_file(t))
        except Exception:  # noqa: BLE001 — the programme matters, its adverts don't
            logger.exception("Could not choose the adverts for catch-up")
        finally:
            st["ready"].set()

    def _catchup_snapshot(self, st: Dict[str, Any]) -> dict:
        """What resume_previous needs to carry on from here, adverts still owed
        included."""
        jump = st["jump"]
        return {"at": st["pos"] if jump is None else jump,
                "catchup": {"channel": st["channel"],
                            "done": st["had"] + [b["at"] for b in st["breaks"] if b["done"]]}}

    # ----------------------------------------------------------- the keys
    def _catchup_seek(self, st: Dict[str, Any], seconds: float) -> dict:
        ads = st["ads"]
        if ads:
            if st["mode"] == "locked":
                self._catchup_bar(st, "ads")
                return {"status": "ignored", "reason": "these adverts can't be skipped"}
            if seconds >= 60:
                ads["all"] = True
            elif seconds > 0:
                ads["next"] = True
            else:
                self.mpv.command("seek", 0, "absolute")
            return {"status": "ok", "adverts": True}
        with st["lock"]:
            if not st["up"]:
                return {"status": "ignored", "reason": "the programme hasn't started yet"}
            pos, dur = self.mpv.get("time-pos"), self.mpv.get("duration")
            if st["jump"] is not None:
                pos = st["jump"]
            if not isinstance(pos, (int, float)):
                return {"error": "Nothing playing"}
            if isinstance(dur, (int, float)) and dur > 0:
                st["dur"] = float(dur)
            target = max(0.0, float(pos) + float(seconds))
            if st["dur"] > 0:
                target = min(target, st["dur"] - 1.0)
            crossed = [b for b in st["breaks"] if not b["done"] and 0 < b["at"] <= target]
            owed = bool(crossed) and st["mode"] == "locked"
            if not owed:
                for b in crossed:
                    b["done"] = True
            if owed or st["jump"] is not None:
                st["jump"] = target     # _play_catchup plays the break, then goes there
            else:
                self.mpv.command("seek", target, "absolute")
        logger.info("Catch-up: skip %+.0fs -> %.0fs%s", seconds, target, ", adverts first" if owed else "")
        self._catchup_bar(st, "ads" if owed else "ff" if seconds > 0 else "rew", target)
        return {"status": "ok", "position": round(target, 1), "duration": round(st["dur"], 1) or None,
                "adverts": owed}

    # -------------------------------------------------------------- the bar
    def _catchup_bar(self, st: Dict[str, Any], state: str, pos: Optional[float] = None) -> None:
        """How far into the programme we are, along the bottom of the picture.
        Goes by itself after a few seconds, or stays while paused. Shares the
        tape counter's overlay: there is only ever one of them."""
        try:
            from PIL import Image
            from playout.catchup_bar import render_bar
            from direct_playout import _EPG_FRAME_DIR
            if pos is None:
                p = self.mpv.get("time-pos") if st["up"] else None
                pos = float(p) if isinstance(p, (int, float)) else st["pos"]
            ads = st["ads"]
            note = (f"Advert {ads['i']} of {ads['n']}" if ads
                    else "Adverts first" if state == "ads" else "")
            img = render_bar(state, st["title"], pos, st["dur"],
                             [b["at"] for b in st["breaks"] if not b["done"] and b["at"] > 0], note)
            sw = int(self.mpv.get("osd-width") or 1920)
            sh = int(self.mpv.get("osd-height") or 1080)
            scale = min(sw * 0.9 / img.width, max(0.5, sh / 720.0))
            if abs(scale - 1.0) > 0.01:
                img = img.resize((int(img.width * scale), int(img.height * scale)), Image.BILINEAR)
            _EPG_FRAME_DIR.mkdir(parents=True, exist_ok=True)
            raw = self._overlay_bytes(Path(_EPG_FRAME_DIR) / "catchup_bar.bgra",
                                      img.convert("RGBA").tobytes("raw", "BGRA"))
            if self._catchup_now() is not st:
                return              # stopped while this was being drawn
            self._tape_osd_gen = gen = getattr(self, "_tape_osd_gen", 0) + 1
            self.mpv.command("overlay-add", self._TAPE_OSD_OVERLAY_ID, (sw - img.width) // 2,
                             sh - img.height - int(sh * 0.07), raw, 0, "bgra",
                             img.width, img.height, img.width * 4)
            if state != "pause":
                t = threading.Timer(self._TAPE_OSD_SECONDS, self._tape_osd_expire, args=(gen,))
                t.daemon = True
                t.start()
        except Exception:  # noqa: BLE001 — the bar must never cost the picture
            logger.debug("Could not draw the catch-up bar", exc_info=True)
