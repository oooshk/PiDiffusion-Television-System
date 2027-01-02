"""The scrambled channel: what a satellite decoder showed when it lost its place, or its card.

Each channel has its own settings, in scrambler.json, and everything is off until it is
chosen:

  change  when somebody switches to the channel, a few seconds of it scrambled before
          it clears: never, sometimes (one time in three) or always
  air     during its programmes: never, now and then for a few seconds (rarely, sometimes,
          often), or always, until it is turned off
  seconds how long it stays each time, for both of those and for the button

The programme runs on underneath, so nothing is late and nothing is missed. The picture is
done by the player as it plays (shaders/scramble.glsl), the sound by a filter of its own,
and the static and the decoder's message are laid over the top. `Scrambler` does all four
and always puts them right again; playout/scrambled.py says when.
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

FILENAME = "scrambler.json"
SHADER = Path("shaders/scramble.glsl")
CHANGE: List[Dict[str, str]] = [
    {"id": "never", "name": "Never"},
    {"id": "sometimes", "name": "Sometimes: about one time in three"},
    {"id": "always", "name": "Every time"},
]
AIR: List[Dict[str, str]] = [
    {"id": "never", "name": "Never"},
    {"id": "rarely", "name": "Rarely: every hour or three"},
    {"id": "sometimes", "name": "Sometimes: two or three times an hour"},
    {"id": "often", "name": "Often: every five to fifteen minutes"},
    {"id": "always", "name": "All the time, until you turn it off"},
]
SOUND: List[Dict[str, str]] = [
    {"id": "muffled", "name": "Muffled"},
    {"id": "hiss", "name": "Mostly hiss"},
    {"id": "clear", "name": "Clear: only the picture is scrambled"},
]
DEFAULTS: Dict[str, Any] = {"change": "never", "air": "never", "sound": "muffled", "everything": False, "closedown": False, "seconds": 5,
                            "card": True, "line1": "CHANNEL SCRAMBLED", "line2": "PLEASE INSERT YOUR CARD"}
GAPS = {"rarely": (3600, 10800), "sometimes": (1200, 1800), "often": (300, 900)}     # seconds between them
SHORTEST, LONGEST = 2, 30      # seconds
LINE = 32                       # letters in a line of the message
_FILTER = {"muffled": "lowpass=f=420,volume=0.8",
           "hiss": "aformat=channel_layouts=stereo,lowpass=f=420,volume=0.3,"
                   "aeval=val(0)+0.05*random(0)-0.025|val(1)+0.05*random(1)-0.025:c=same"}


def tidy(raw: Any) -> Dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    for k, choices in (("change", CHANGE), ("air", AIR), ("sound", SOUND)):
        if raw.get(k) in [c["id"] for c in choices]:
            out[k] = raw[k]
    try:
        if not isinstance(raw.get("seconds"), bool):
            out["seconds"] = min(LONGEST, max(SHORTEST, round(float(raw["seconds"]))))
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    for k in ("everything", "closedown", "card"):
        if isinstance(raw.get(k), bool):
            out[k] = raw[k]
    for k in ("line1", "line2"):
        if isinstance(raw.get(k), str):
            out[k] = " ".join("".join(c for c in raw[k] if c.isprintable()).split())[:LINE].strip()
    return out


def load(number: Optional[int] = None) -> Dict[str, Any]:
    try:
        import channels
        return tidy(json.loads(Path(channels.config_path(FILENAME, number)).read_text()))
    except Exception:  # noqa: BLE001 — no file is the normal case
        return dict(DEFAULTS)


def save(raw: Any, number: Optional[int] = None) -> Dict[str, Any]:
    import channels
    kept = tidy(raw)
    p = Path(channels.config_write_path(FILENAME, number))
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(kept, indent=2))
    tmp.replace(p)
    return kept


def a_while(s: Dict[str, Any]) -> float:
    """How long it stays this time: about what was asked for, and not the same twice."""
    return s["seconds"] * random.uniform(0.9, 1.1)


def on_this_change(s: Dict[str, Any]) -> bool:
    return s["change"] == "always" or (s["change"] == "sometimes" and random.random() < 1 / 3)


_MONO = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"


def card_image(line1: str, line2: str, sw: int, sh: int):
    """The decoder's message: plain letters in a box, as its own little computer drew them."""
    from PIL import Image, ImageDraw, ImageFont
    lines = [t.upper() for t in (line1, line2) if t]
    if not lines:
        return None
    size = max(12, int(sh * 0.052))
    font = ImageFont.truetype(_MONO, size) if Path(_MONO).exists() else ImageFont.load_default()
    longest = max(font.getlength(t) for t in lines)
    if longest > sw * 0.8:
        size = int(size * sw * 0.8 / longest)
        font = ImageFont.truetype(_MONO, size) if Path(_MONO).exists() else font
        longest = max(font.getlength(t) for t in lines)
    w, step = int(longest + size * 2), int(size * 1.5)
    img = Image.new("RGBA", (w, step * len(lines) + size), (16, 24, 150, 255))
    d = ImageDraw.Draw(img)
    edge = max(2, size // 9)
    d.rectangle((edge, edge, w - edge - 1, img.height - edge - 1), outline=(240, 240, 240, 255), width=edge)
    for i, t in enumerate(lines):
        d.text(((w - font.getlength(t)) / 2, size * 0.62 + i * step), t, font=font,
               fill=(255, 232, 60, 255) if i == 0 and len(lines) > 1 else (240, 240, 240, 255))
    return img


class Scrambler:
    """Scrambles what the player shows, and puts it right again.

    `mpv` is the player; `may` says whether what is on just now may be scrambled, and is
    asked all the time; `logo(False)` takes the channel's logo off and `logo(True)` puts it
    back, for it is part of the picture and would stand clean in front of it."""

    STATIC, CARD = 16, 17           # overlays, above every other one
    TICK = 0.06
    BURST = 0.25                    # seconds of nothing but static as it comes and goes

    def __init__(self, mpv, may: Callable[[], bool], logo: Callable[[bool], None]):
        self.mpv, self.may, self.logo = mpv, may, logo
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._ends: Optional[float] = None      # on the monotonic clock; None = until stop()
        self._halt = threading.Event()
        self._armed = False

    @property
    def running(self) -> bool:
        return self._thread is not None

    def shader(self) -> Optional[str]:
        """For MpvIPC.look_apply, which asks as each file is loaded."""
        return str(SHADER.resolve()) if (self._armed or self.running) and not self._halt.is_set() and self.may() else None

    def arm(self) -> None:
        """The next file is to be scrambled from its first picture. start() or stop() must follow."""
        with self._lock:
            self._halt.clear()
            self._armed = True

    def start(self, s: Dict[str, Any], seconds: Optional[float] = None) -> bool:
        """Scramble what is on, for so long or until stop(). One that is going already is given the new time."""
        with self._lock:
            self._armed = False
            if not self.may():
                self.stop()
                return False
            self._ends = None if seconds is None else time.monotonic() + seconds
            self._halt.clear()
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, args=(dict(s),), daemon=True, name="scrambler")
                self._thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self._armed = False
            self._halt.set()
            if self._thread is None:
                self.mpv.look_apply()       # it may have been armed, and a file loaded since

    @classmethod
    def level(cls, since: float, left: Optional[float], burst: float) -> float:
        """How much static there is over the picture: all of it at each end, some in a burst."""
        if since < cls.BURST or (left is not None and left < cls.BURST):
            return 1.0
        return burst

    def _run(self, s: Dict[str, Any]) -> None:
        began, drawn, carded, burst, until, asked = time.monotonic(), None, False, 0.0, 0.0, 0.0
        sound, blank = None, False
        try:
            from channel_change import FRAME, H, W, _bgra, snow_file, snow_index
            snow = snow_file()
            sw, sh = int(self.mpv.get("osd-width") or 1920), int(self.mpv.get("osd-height") or 1080)
            card = card_image(s["line1"], s["line2"], sw, sh) if s["card"] else None
            raw = Path("/tmp/tvstation-scrambled.bgra")
            if card is not None:
                tmp = raw.with_suffix(f".{threading.get_ident():x}.new")     # see DirectPlayout._overlay_bytes
                tmp.write_bytes(_bgra(card))
                tmp.replace(raw)
            self.logo(False)
            tick = 0
            while not self._halt.is_set():
                now = time.monotonic()
                if now >= asked:        # not every time: it reads the settings
                    asked = now + 0.4
                    if not self.may():
                        break
                    blank = self.mpv.get("vid") in (False, "no")    # teletext is laid over no picture at all
                left = None if self._ends is None else self._ends - now
                if left is not None and left <= 0:
                    break
                if now >= until:        # the next spell: mostly none, or a little, now and then a lot
                    burst = random.choice((0.35, 0.5, 0.5, 0.8) if blank else (0.0, 0.0, 0.2, 0.35, 0.8))
                    until = now + (random.uniform(0.1, 0.3) if burst > 0.5 else random.uniform(0.4, 1.4))
                i = snow_index(self.level(now - began, left, burst), tick)
                if i is not None:
                    self.mpv.command("overlay-add", self.STATIC, 0, 0, snow, i * FRAME, "bgra", W, H, W * 4, sw, sh)
                elif drawn is not None:
                    self.mpv.command("overlay-remove", self.STATIC)
                drawn = i
                if tick == 0:           # behind the static
                    self.mpv.look_apply()
                    if s["sound"] in _FILTER:
                        sound = self.mpv.command("af", "add", f"@scrambled:lavfi=[{_FILTER[s['sound']]}]")
                # Without an end to it, the message comes for ten seconds in every two minutes.
                want = card is not None and now - began >= self.BURST and (self._ends is not None or (now - began) % 120 < 10)
                if want != carded:
                    if want:
                        self.mpv.command("overlay-add", self.CARD, (sw - card.width) // 2, int(sh * 0.44 - card.height / 2),
                                         str(raw), 0, "bgra", card.width, card.height, card.width * 4)
                    else:
                        self.mpv.command("overlay-remove", self.CARD)
                    carded = want
                tick += 1
                self._halt.wait(self.TICK)
        except Exception:  # noqa: BLE001 — a decoration, never the picture
            logger.exception("The scrambled picture failed")
        finally:
            with self._lock:
                self._halt.set()        # shader() says none from here
                for undo in ((self.mpv.look_apply,), (self.mpv.command, "overlay-remove", self.CARD),
                             (self.mpv.command, "af", "remove", "@scrambled") if sound else None,
                             (self.logo, True), (self.mpv.command, "overlay-remove", self.STATIC)):
                    try:
                        undo and undo[0](*undo[1:])
                    except Exception:  # noqa: BLE001
                        logger.exception("Could not put the picture right")
                self._thread = None
