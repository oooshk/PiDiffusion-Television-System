"""One of a brand's films or pieces of music, made to a file by a process of its
own: python -m branding.make '{"pack": "channel_coast", "what": "ident", "out": "ident.mp4"}'

The ones under a brand's own name come ready made (its ready/). They are only drawn again
for a station that puts another name on them."""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

from .channel_coast.art import FPS, H, W
from .channel_coast.music import write

SLOW = {"goodnight": 2, "programme": 2, "advert": 2}                 # nothing in it moves fast: every other frame is enough
LEVEL = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"]


def make(pack: str, what: str, out: str, name: Optional[str] = None, kind: Optional[str] = None) -> None:
    art, film, music = (importlib.import_module(f"branding.{pack}.{m}") for m in ("art", "film", "music"))
    name, kind = art.NAME if name is None else name, art.KIND if kind is None else kind
    out_file = Path(out)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    part = out_file.with_name(".part-" + out_file.name)
    with tempfile.TemporaryDirectory() as d:
        sound = write(what, Path(d) / "sound.wav", music.PIECES)
        head = ["ffmpeg", "-v", "error", "-y"]
        if what not in film.FILMS:
            subprocess.run([*head, "-i", str(sound), *LEVEL, str(part)], check=True)
        else:
            paint, secs = film.FILMS[what]
            rate = FPS / SLOW.get(what, 1)
            p = subprocess.Popen([*head, "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(rate), "-i", "-",
                                  "-i", str(sound), "-r", str(FPS), "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                                  "-pix_fmt", "yuv420p", "-threads", "2", *LEVEL, "-t", str(secs),
                                  "-movflags", "+faststart", str(part)], stdin=subprocess.PIPE)
            for i in range(round(secs * rate)):
                p.stdin.write(paint(i / rate, name, kind).convert("RGB").tobytes())
            p.stdin.close()
            if p.wait() != 0:
                raise SystemExit("ffmpeg failed")
    part.replace(out_file)


if __name__ == "__main__":
    make(**json.loads(sys.argv[1]))
