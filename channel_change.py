"""What the television does between one channel and the next.

One choice for the whole station, in config/channel_change.json:

  snow  the picture goes to snow at once, until the next channel is ready
  keep  the old channel carries on until the next one is ready, then a cut
  tune  a needle moves along a tuning scale: the old picture breaks up into
        snow as it leaves, and the next one comes up out of it on arrival

There is one player, so the next channel cannot be running already. The time
from the button to its picture is the same in all three, mostly two to five
seconds. What differs is what is seen meanwhile.

`Tuner` draws the third over whatever the player is showing, as mpv overlays.
The snow is a file of ready-made frames, so that a step of it costs the Pi one
short command and no drawing.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

CONFIG_PATH = Path("config/channel_change.json")
MODES: List[Dict[str, str]] = [
    {"id": "snow", "name": "Snow",
     "about": "The picture goes to snow straight away, until the next channel is ready."},
    {"id": "keep", "name": "Keep playing",
     "about": "The old channel carries on until the next one is ready, then it cuts across. "
              "The new channel's number shows as soon as the button is pressed."},
    {"id": "tune", "name": "Tuning bar",
     "about": "A needle moves along a tuning scale. The old channel breaks up into snow as it "
              "leaves, and the new one comes up out of the snow as it arrives."},
]


# What the tuning bar is marked in, and what its readout counts through as the needle
# goes: (what the set calls the place, the vision carrier in MHz).
_VHF = [(str(n), f) for n, f in enumerate((45.0, 51.75, 56.75, 61.75, 66.75, 179.75, 184.75, 189.75,
                                           194.75, 199.75, 204.75, 209.75, 214.75), 1)]
_UHF = [(str(n), 471.25 + 8 * (n - 21)) for n in range(21, 69)]
_CABLE = [(f"S{n}", 105.25 + 7 * (n - 1) if n <= 10 else 231.25 + 7 * (n - 11) if n <= 20 else 303.25 + 8 * (n - 21))
          for n in range(1, 42)]
BANDS = {"vhf": ("VHF", _VHF), "uhf": ("UHF", _UHF), "cable": ("CABLE", _CABLE)}
SCALES: List[Dict[str, str]] = [
    {"id": "channel", "name": "Channel numbers", "about": "Counts through the numbers from the old channel to the new."},
    {"id": "vhf", "name": "VHF", "about": "Channels 1 to 13, 45 to 215 MHz, as on a 1960s set."},
    {"id": "uhf", "name": "UHF", "about": "Channels 21 to 68, 471 to 847 MHz, as on a 1970s or 80s set."},
    {"id": "cable", "name": "Cable", "about": "S1 to S41, 105 to 463 MHz, as on an 80s or 90s cable set."},
]


def tidy(raw: Any) -> Dict[str, str]:
    raw = raw if isinstance(raw, dict) else {}
    return {"mode": raw.get("mode") if raw.get("mode") in [m["id"] for m in MODES] else "snow",
            "scale": raw.get("scale") if raw.get("scale") in [m["id"] for m in SCALES] else "channel"}


def load() -> Dict[str, str]:
    try:
        return tidy(json.loads(CONFIG_PATH.read_text()))
    except Exception:  # noqa: BLE001 — no file is the normal case
        return tidy(None)


def save(raw: Any) -> Dict[str, str]:
    kept = tidy(raw)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(kept, indent=2))
    tmp.replace(CONFIG_PATH)
    return kept


# ---- the snow ----
W, H = 480, 270
FRAME = W * H * 4
STEPS = 7               # from the first specks to nearly nothing but snow...
FULL = 6                # ...and this many different frames of nothing but snow
_SNOW = Path("cache/channel_change/snow_v1.bgra")
_making = threading.Lock()


def _snow_frame(level: float):
    """Specks that thicken: each point has its own moment of giving way."""
    from PIL import Image, ImageChops
    grey = Image.frombytes("L", (W, H), os.urandom(W * H))
    if level >= 1:
        alpha = Image.new("L", (W, H), 255)
    else:
        alpha = Image.frombytes("L", (W, H), os.urandom(W * H)).point(
            [int(max(0.0, min(1.0, (level * 1.35 - i / 255.0) * 4 + level * 0.3)) * 255) for i in range(256)])
        grey = ImageChops.multiply(grey, alpha)     # mpv wants the colour already thinned
    return Image.merge("RGBA", (grey, grey, grey, alpha))


def snow_file() -> str:
    """The frames, made once. Never rewritten: mpv may be reading it."""
    with _making:
        if not (_SNOW.exists() and _SNOW.stat().st_size == FRAME * (STEPS * 2 + FULL)):
            _SNOW.parent.mkdir(parents=True, exist_ok=True)
            tmp = _SNOW.with_suffix(".tmp")
            with open(tmp, "wb") as fh:
                for i in range(STEPS):
                    for _ in range(2):
                        fh.write(_snow_frame((i + 1) / (STEPS + 1)).tobytes())
                for _ in range(FULL):
                    fh.write(_snow_frame(1.0).tobytes())
            tmp.replace(_SNOW)
    return str(_SNOW.resolve())


def snow_index(level: float, tick: int) -> Optional[int]:
    """Which frame of the file shows this much snow; None for none at all."""
    if level >= 0.999:
        return STEPS * 2 + tick % FULL
    step = int(level * (STEPS + 1))
    return None if step <= 0 else (min(step, STEPS) - 1) * 2 + tick % 2


# ---- the scale ----
_GREEN = (86, 255, 96)      # as the channel number is drawn: DirectPlayout._CHANNEL_OSD_GREEN
_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"


def place(index: float, count: int) -> float:
    """Where along the scale, 0 to 1, a channel sits. None is at the very end."""
    return 0.5 if count < 2 else 0.1 + 0.8 * index / (count - 1)


_EDGE = 0.06        # how far in from the ends of the bar a band starts and stops


def readout(scale: str, numbers: List[int], at: float) -> str:
    """What the set says with the needle there: "UHF 36  591.25 MHz", or "CH 7"."""
    if scale in BANDS:
        name, band = BANDS[scale]
        along = (place(at, len(numbers)) - _EDGE) / (1 - 2 * _EDGE)
        which, mhz = band[round(max(0.0, min(1.0, along)) * (len(band) - 1))]
        return f"{name} {which}  {mhz:.2f} MHz"
    if not numbers:
        return ""
    i = max(0, min(len(numbers) - 1, int(at)))
    j = min(len(numbers) - 1, i + 1)
    return f"CH {round(numbers[i] + (numbers[j] - numbers[i]) * (max(0.0, at) - i))}"


def readout_image(text: str, sw: int, sh: int, longest: str):
    """The readout, over the scale. Always as wide as its `longest`, so that it stays put."""
    from PIL import Image, ImageDraw, ImageFont
    size = max(14, int(sh * 0.05))
    font = ImageFont.truetype(_FONT, size) if Path(_FONT).exists() else ImageFont.load_default()
    w = int(font.getlength(longest) + size)
    img = Image.new("RGBA", (w, int(size * 1.5)), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, img.width - 1, img.height - 1), int(size * 0.2), fill=(0, 0, 0, 165))
    d.text(((w - font.getlength(text)) / 2, size * 0.14), text, font=font, fill=_GREEN + (255,))
    return img


def scale_image(numbers: List[int], sw: int, sh: int, scale: str = "channel"):
    """The scale with the channel numbers on it, or a band's, and nothing moving."""
    from PIL import Image, ImageDraw, ImageFont
    w, h = int(sw * 0.62), int(sh * 0.12)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, w - 1, h - 1), int(h * 0.14), fill=(0, 0, 0, 165))
    size = max(12, int(h * 0.34))
    font = ImageFont.truetype(_FONT, size) if Path(_FONT).exists() else ImageFont.load_default()
    line, thick = int(h * 0.36), max(2, sh // 360)
    d.rectangle((int(w * 0.03), line - thick // 2, int(w * 0.97), line + thick // 2), fill=_GREEN + (255,))
    for i in range(41):
        x = int(w * (0.03 + 0.94 * i / 40))
        d.rectangle((x - thick // 2, line - int(h * (0.14 if i % 5 == 0 else 0.07)), x + thick // 2, line),
                    fill=_GREEN + (200,))
    marks = [(place(i, len(numbers)), str(n)) for i, n in enumerate(numbers)]
    if scale in BANDS:
        band = BANDS[scale][1]
        steps = min(6, len(band) - 1)
        marks = [(_EDGE + (1 - 2 * _EDGE) * k / (len(band) - 1), band[k][0])
                 for k in (round(i * (len(band) - 1) / steps) for i in range(steps + 1))]
    for at, text in marks:
        x = int(w * at)
        d.rectangle((x - thick, line, x + thick, line + int(h * 0.1)), fill=_GREEN + (255,))
        d.text((x - d.textlength(text, font=font) / 2, line + int(h * 0.12)), text, font=font, fill=_GREEN + (255,))
    return img


def needle_image(sh: int):
    from PIL import Image, ImageDraw
    w, h = max(6, sh // 90), int(sh * 0.075)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 255))
    e = max(1, w // 5)
    ImageDraw.Draw(img).rectangle((e, e, w - e - 1, h - e - 1), fill=(255, 92, 60, 255))
    return img


def _bgra(img) -> bytes:
    """As mpv takes it: blue first, and the colour thinned by the alpha."""
    from PIL import Image, ImageChops
    r, g, b, a = img.split()
    return Image.merge("RGBA", tuple(ImageChops.multiply(c, a) for c in (b, g, r)) + (a,)).tobytes()


class Tuner:
    """The needle, the scale and the snow, from the press until it has settled.

    `command` is mpv's. A second press while it is moving only gives it a new
    place to go: to(). `opaque` is set while there is nothing but snow to see,
    which is when the player may change files behind it; land() then says the
    next channel's picture is there."""

    SNOW, SCALE, NEEDLE, READOUT = 12, 13, 14, 15   # overlays, above every other one
    OUT, IN, LINGER = 0.8, 0.7, 0.7     # seconds: breaking up, clearing, the scale left on
    QUIET = 50.0                        # decibels down at full snow
    TICK = 0.05

    def __init__(self, command: Callable[..., Any], numbers: List[int], start: int, sw: int, sh: int, scale: str = "channel"):
        self._command, self.numbers, self.scale = command, list(numbers), scale
        self.sw, self.sh = sw, sh
        self.at = float(self._index(start))
        self.goal, self.level, self._since = self.at, 0.0, 0.0
        self._landed = False
        self.opaque = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def _index(self, number: int) -> int:
        return self.numbers.index(number) if number in self.numbers else 0

    def to(self, number: int) -> None:
        """Off to another channel, from wherever the needle is. Starts the
        drawing if it is not already going."""
        with self._lock:
            self.goal, self._landed = float(self._index(number)), False
            if self.level < 1:
                self.opaque.clear()
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name="tuner")
                self._thread.start()

    def land(self) -> None:
        with self._lock:
            self._landed = True

    def step(self, dt: float) -> bool:
        """Move everything on by `dt` seconds. False once it is all over."""
        with self._lock:
            # It never quite gets there by itself: it arrives with the picture.
            short = 0.0 if self._landed else 0.12 * (1 if self.goal > self.at else -1 if self.goal < self.at else 0)
            pull = 1 - math.exp(-dt / (0.18 if self._landed else 0.9))
            if abs(self.goal - self.at) > abs(short):
                self.at += (self.goal - short - self.at) * pull
                if self._landed and abs(self.goal - self.at) < 0.02:
                    self.at = self.goal         # it says 50, not 49, however far apart the two are
            self.level = (max(0.0, self.level - dt / self.IN) if self._landed
                          else min(1.0, self.level + dt / self.OUT))
            (self.opaque.set if self.level >= 1 else self.opaque.clear)()
            self._since = self._since + dt if self._landed and self.level <= 0 else 0.0
            if self._since > self.LINGER:
                self._thread = None
                return False
            return True

    def _put(self, n: int, x: int, y: int, path: str, offset: int, w: int, h: int, *shown) -> None:
        self._command("overlay-add", n, x, y, path, offset, "bgra", w, h, w * 4, *shown)

    def _run(self) -> None:
        try:
            snow = snow_file()
            scale, needle = scale_image(self.numbers, self.sw, self.sh, self.scale), needle_image(self.sh)
            still = {}
            for name, img in (("scale", scale), ("needle", needle)):
                p = Path(f"/tmp/tvstation-tuner-{name}.bgra")
                tmp = p.with_suffix(f".{threading.get_ident():x}.new")   # see DirectPlayout._overlay_bytes
                tmp.write_bytes(_bgra(img))
                tmp.replace(p)
                still[name] = str(p)
            sx, sy = (self.sw - scale.width) // 2, int(self.sh * 0.82)
            self._put(self.SCALE, sx, sy, still["scale"], 0, *scale.size)
            longest = max((readout(self.scale, self.numbers, k / 50 * max(0, len(self.numbers) - 1)) for k in range(51)), key=len)
            tick, then, drawn, moved, said = 0, time.monotonic(), None, None, None
            while True:
                now = time.monotonic()
                if not self.step(min(0.25, now - then)):
                    return
                then, tick = now, tick + 1
                i = snow_index(self.level, tick)
                if i is not None:
                    self._put(self.SNOW, 0, 0, snow, i * FRAME, W, H, self.sw, self.sh)
                elif drawn is not None:
                    self._command("overlay-remove", self.SNOW)
                if i is not None or drawn is not None:
                    self._command("set_property", "volume-gain", round(-self.QUIET * self.level, 1))
                drawn = i
                x = int(sx + scale.width * place(self.at, len(self.numbers)) - needle.width / 2)
                if x != moved:
                    self._put(self.NEEDLE, x, sy + int(self.sh * 0.006), still["needle"], 0, *needle.size)
                    moved = x
                text = readout(self.scale, self.numbers, self.at)
                if text != said:            # only when it says something new: a small picture, drawn and sent
                    img, p = readout_image(text, self.sw, self.sh, longest), Path("/tmp/tvstation-tuner-readout.bgra")
                    tmp = p.with_suffix(f".{threading.get_ident():x}.new")
                    tmp.write_bytes(_bgra(img))
                    tmp.replace(p)
                    self._put(self.READOUT, (self.sw - img.width) // 2, sy - img.height - int(self.sh * 0.015), str(p), 0, *img.size)
                    said = text
                time.sleep(max(0.005, self.TICK - (time.monotonic() - now)))
        except Exception:  # noqa: BLE001 — a decoration, never the picture
            logger.exception("The tuning bar failed")
        finally:
            with self._lock:
                again = self._thread is not None and self._thread is not threading.current_thread()
                if not again:
                    self._thread, self.level = None, 0.0
                    self.clear()        # inside the lock: to() cannot start another under it
                    self.opaque.set()   # nobody is left waiting for it

    def clear(self) -> None:
        for n in (self.SNOW, self.SCALE, self.NEEDLE, self.READOUT):
            try:
                self._command("overlay-remove", n)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._command("set_property", "volume-gain", 0)
        except Exception:  # noqa: BLE001
            pass

    @property
    def running(self) -> bool:
        return self._thread is not None
