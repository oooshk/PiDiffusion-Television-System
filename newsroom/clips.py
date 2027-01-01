"""Library pictures: short films of a subject, such as Parliament or a stormy sea, to go under a
headline about it, as newsrooms did before there was a camera everywhere. They are the
station's own, or free for anyone to use, one folder to a subject in media/news-library; and
they say LIBRARY PICTURES, because they are not of the story itself."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

HOME = Path("media/news-library")
SECONDS = 12                                # as much of each as is ever wanted: a headline is over in six
W, H, FPS = 1280, 720, 25

# The folder, and the words of a headline it will do for. The first that fits has it, so what
# is most particular comes first.
SUBJECTS = {
    "fire": r"wildfires?|firefighters?|blaze|fire (?:crews?|engines?|brigade|service)", "ambulance": r"ambulances?|paramedics?|A&E|hospitals?|NHS",
    "police": r"police|arrest(?:s|ed)?|stabb(?:ed|ing)|murder|detectives?", "court": r"court|trial|judge|jury|jailed|sentenced",
    "parliament": r"parliament|MPs?|commons|westminster|lords|downing street|prime minister|chancellor|budget|by-election", "washington": r"white house|trump|congress|washington|senate",
    "russia": r"kremlin|putin|moscow|russian?", "ukraine": r"ukraine|ukrainian|kyiv", "un": r"united nations|UN",
    "power": r"energy|electricity|power (?:cuts?|supply|stations?|grid)|blackouts?|pylons?", "gas": r"gas", "wind": r"wind (?:farms?|turbines?|power)|renewables?", "oil": r"oil|petrol|diesel",
    "stocks": r"stock market|shares?|ftse|wall street|investors?", "money": r"bank of england|interest rates?|inflation|wages?|pay rise|taxe?s?|pensions?|mortgages?|debt",
    "snow": r"snow|ice|icy|blizzards?|freez(?:e|ing)|avalanche", "flood": r"floods?|flooding|flooded", "storm": r"storms?|gales?|hurricane|cyclone|tornado", "rain": r"rain(?:fall)?|showers|weather",
    "train": r"trains?|rail(?:way)?|tube", "road": r"traffic|motorway|drivers?|roads?", "plane": r"planes?|flights?|airports?|airlines?|aircraft", "ship": r"ships?|ferr(?:y|ies)|cargo|ports?|tariffs?",
    "space": r"space|astronauts?|nasa|satellites?|orbit|moon|mars", "science": r"scientists?|research(?:ers)?|laboratory|vaccines?|drugs? trial", "computer": r"cyber|hackers?|artificial intelligence|AI|software|data",
    "phone": r"phones?|social media|smartphones?|tiktok|instagram", "school": r"schools?|pupils|teachers?|classrooms?|GCSEs?|A-levels?", "farm": r"farm(?:s|ers?|ing)?|crops?|harvest",
    "wildlife": r"wildlife|birds?|species|animals?", "shops": r"supermarkets?|shops?|shoppers|high street|retail(?:ers?)?|food prices", "factory": r"factor(?:y|ies)|manufactur\w+|steel|car makers?",
    "football": r"football|premier league|fa cup", "music": r"concerts?|festival|singer|album|band", "theatre": r"theatre|west end|actors?|oscars?", "church": r"church|archbishop|bishop|pope|cathedral",
}


def subject(title: str) -> List[str]:
    """The folders that would do for a headline, the best first."""
    return [k for k, words in SUBJECTS.items()
            if any(re.search(rf"(?<![\w-])(?:{w})(?![\w-])", title, 0 if w.replace("&", "").replace("s?", "").isupper() else re.I) for w in _each(words))]


def _each(words: str) -> List[str]:
    """The alternatives of a pattern: split where it is not inside brackets."""
    out, deep, start = [], 0, 0
    for i, c in enumerate(words):
        deep += (c == "(") - (c == ")")
        if c == "|" and not deep:
            out.append(words[start:i])
            start = i + 1
    return [*out, words[start:]]


def choose(title: str, used: Optional[set] = None) -> str:
    """A film for a headline, or "". The same one for the same headline, and none twice in `used`."""
    used = used if used is not None else set()
    for k in subject(title):
        films = sorted(str(f) for f in (HOME / k).glob("*") if f.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov", ".ogv") and str(f) not in used)
        if films:
            f = films[int(hashlib.md5(title.encode()).hexdigest(), 16) % len(films)]
            used.add(f)
            return f
    return ""


def ready(path: str, run=subprocess.run) -> str:
    """The film cut to length and filling the screen, made once; "" if it will not open."""
    src = Path(path)
    try:
        st = src.stat()
        out = Path("cache/news/clips") / f"{hashlib.md5(f'{src}|{st.st_size}|{int(st.st_mtime)}'.encode()).hexdigest()[:16]}.mp4"
        if not out.exists():
            out.parent.mkdir(parents=True, exist_ok=True)
            part = out.with_suffix(f".{os.getpid()}.mp4")
            r = run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-nostdin", "-threads", "2", "-i", str(src), "-t", str(SECONDS), "-an", "-vf",
                     f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-threads", "2", str(part)],
                    capture_output=True, text=True, timeout=300)
            if r.returncode or not part.exists():
                part.unlink(missing_ok=True)
                raise RuntimeError((r.stderr or "")[-200:])
            part.replace(out)
        return str(out)
    except Exception as e:  # noqa: BLE001 - the story's own picture will do
        logger.warning("News: no library pictures from %s: %s", src.name, e)
        return ""


class Film:
    """A prepared film a frame at a time, in order; round again if it is not long enough."""
    def __init__(self, path: str):
        self.path, self.proc, self.at, self.im = path, None, -1, None

    def _open(self) -> None:
        self.close()
        self.proc = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-threads", "1", "-stream_loop", "-1", "-i", self.path, "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-"],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=W * H * 3)
        self.at = -1

    def frame(self, t: float) -> Optional[Any]:
        """The picture `t` seconds in; None if there is none to be had."""
        from PIL import Image
        n = max(0, int(t * FPS + 0.5))
        if self.proc is None or n < self.at:
            self._open()
        while self.at < n:
            raw = self.proc.stdout.read(W * H * 3)
            if len(raw) < W * H * 3:
                break
            self.at, self.im = self.at + 1, raw
        if self.im is None:
            return None
        return (Image.frombytes("RGB", (W, H), self.im) if isinstance(self.im, bytes) else self.im).convert("RGBA")

    def close(self) -> None:
        if self.proc:
            self.proc.stdout.close()
            self.proc.kill()
            self.proc.wait()
            self.proc = None

    __del__ = close


def have() -> Dict[str, int]:
    """How many films there are of each subject."""
    return {k: n for k in SUBJECTS for n in (sum(1 for f in (HOME / k).glob("*") if f.is_file()),) if n}
