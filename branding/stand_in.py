"""The generic "Programme" and "Advert": PiDiffusion's own, for any channel that has
nothing of its own to show yet. They come drawn (branding/stand_in/*.mp4); this
draws them again:

    python -m branding.stand_in programme|advert [OUT.mp4]

The programme goes round and round for as long as a programme lasts, so its picture
ends where it began, and its music is a whole tune."""
from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
WORDS = {"programme": ("PROGRAMME", "Your own programmes go here"), "advert": ("ADVERT", "Your own adverts go here")}
# Whose music, and how long.
SOUND = {"programme": (HERE / "nightwave/ready/startup.m4a", 80), "advert": (HERE / "channel_coast/ready/advert.mp4", 27)}
COLOURS = {"programme": ((9, 14, 40), (34, 58, 128)), "advert": ((40, 10, 44), (150, 48, 96))}


def ready(what: str) -> Path:
    return HERE / "stand_in" / f"{what}.mp4"


def painter(what: str, secs: float):
    """t -> the picture then."""
    import numpy as np
    from PIL import Image
    from .channel_coast.art import H, PALE, W, font, spaced
    from .badge import _RAYS
    word, under = WORDS[what]
    low, high = (np.array(c, float) for c in COLOURS[what])
    logo = Image.open(HERE.parent / "static/branding/pidiffusion.png").convert("RGBA")
    logo = logo.resize((round(logo.width * 330 / logo.height), 330), Image.LANCZOS)
    big = spaced(word, font(128, "TitilliumWeb-Bold.ttf"), (255, 206, 84) if what == "advert" else PALE, 16)
    small = spaced(under, font(38), PALE, 3)
    front = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    front.alpha_composite(logo, ((W - logo.width) // 2, 48))
    front.alpha_composite(big, ((W - big.width) // 2, 388))
    front.alpha_composite(small, ((W - small.width) // 2, 566))
    for i, c in enumerate(_RAYS):                                # the star's colours, along the foot
        front.paste(c + (255,), (i * W // 10, H - 14, (i + 1) * W // 10, H))
    yy, xx = np.mgrid[0:H // 8, 0:W // 8] / np.array([H / 8, W / 8]).reshape(2, 1, 1)

    def paint(t: float):
        a = 2 * math.pi * t / secs                                # a light that goes once round in the whole of it
        light = np.exp(-(((xx - 0.5 - 0.34 * math.sin(a)) / 0.42) ** 2 + ((yy - 0.42 - 0.12 * math.cos(2 * a)) / 0.52) ** 2))
        back = low + (high - low) * light[..., None]
        im = Image.fromarray(back.astype("uint8")).resize((W, H), Image.BICUBIC).convert("RGBA")
        im.alpha_composite(front)
        return im
    return paint


def make(what: str, out: str = "") -> Path:
    from .channel_coast.art import FPS, H, W
    tune, secs = SOUND[what]
    to, rate = Path(out) if out else ready(what), FPS / 2          # nothing in it moves fast
    to.parent.mkdir(parents=True, exist_ok=True)
    fades = f",fade=t=in:d=0.3,fade=t=out:st={secs - 0.5}:d=0.4" if what == "advert" else ""
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(rate), "-i", "-",
                          "-i", str(tune), "-map", "0:v", "-map", "1:a", "-vf", "noise=alls=3:allf=t" + fades,
                          "-af", f"volume={0.6 if what == 'programme' else 1.0},afade=t=in:d=0.3,afade=t=out:st={secs - 1.2}:d=1.1,apad",
                          "-r", str(FPS), "-c:v", "libx264", "-preset", "slow", "-crf", "24", "-pix_fmt", "yuv420p",
                          "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", "-t", str(secs), "-movflags", "+faststart", str(to)],
                         stdin=subprocess.PIPE)
    paint = painter(what, secs)
    for i in range(round(secs * rate)):
        p.stdin.write(paint(i / rate).convert("RGB").tobytes())
    p.stdin.close()
    if p.wait() != 0:
        raise SystemExit("ffmpeg failed")
    return to


if __name__ == "__main__":
    print(make(*sys.argv[1:]))
