"""PDNN's music: "Breaking News", made with Suno for this station, 120 beats a minute in F.

A bar is two seconds. The titles are the whole of it: a story on each bar from 2.04 s, the
letters on the big hit at 12.04, and the last stab at 16.04. "Breaking News Bed" is three
minutes more in the same time and key, for under a voice and behind pages to be read: each
use of it has a stretch of its own. Its goodnight is the end of the bed, slower and softer,
for a station that is made to close."""
from pathlib import Path

from ..channel_coast.music import RATE
from ..track import cut, goodnight

_TRACK, _BED = (Path(__file__).with_name(f) for f in ("breaking.mp3", "bed.mp3"))
BAR, HIT, STAB, END = 2.0, 12.04, 16.04, 17.58
LANDS = {"ident": 4.03, "short": 1.03, "out": 0.53, "in": 0.53}             # when the letters arrive in each
SHINES = {"ident": 8.03, "short": 3.03}


def titles(secs=18.0):
    return cut(_TRACK, secs, (0.03, END), fade=0.1)


def hit(secs=5.6):
    """The end of the titles, for after the headlines."""
    return cut(_TRACK, secs, (HIT, END), fade=0.15)


def stab(secs=2.0):
    """One stab, for a card between two kinds of news."""
    return cut(_TRACK, secs, (STAB, END), fade=0.5)


LONG = 199.0                                        # the bed's length; it changes only on a bar
# Where each use of it begins, and how loud it is (RMS): with a voice over it, or alone.
PARTS = {"holding": (6.0, 0.10), "heads": (6.0, 0.065), "brief": (40.0, 0.07), "count": (136.0, 0.07)}


def bed(secs, part="heads"):
    """As much as is wanted of the bed, from where that part of the news has it, as loud at
    one place as at another."""
    import numpy as np
    at, loud = PARTS.get(part, PARTS["heads"])
    spans, left = [], secs
    while left > 0:                                     # round again from the start, on a bar
        spans.append((at, min(LONG - 7, at + left + 0.1)))
        left, at = left - (spans[-1][1] - at), 6.0
    a = cut(_BED, secs, *spans, fade=0.05)
    if part == "holding":                               # nobody is talking
        return a * loud / max(1e-6, float(np.sqrt((a ** 2).mean())))
    f = np.fft.rfft(a, axis=0)                          # without its brightest part, which fights with speech
    f /= np.sqrt(1 + (np.fft.rfftfreq(len(a), 1 / RATE) / 5000) ** 8)[:, None]
    a = np.fft.irfft(f, len(a), axis=0)
    return a * loud / max(1e-6, float(np.sqrt((a ** 2).mean())))


PIECES = {"ident": lambda: cut(_TRACK, 9.0, (HIT - 4, END), fade=0.9),
          "short": lambda: cut(_TRACK, 5.0, (HIT - 1, HIT + 2), (STAB, END)),
          "out": lambda: cut(_TRACK, 2.4, (HIT - 0.5, HIT + 2.1), fade=0.5),
          "in": lambda: cut(_TRACK, 2.4, (STAB - 0.5, END)),
          "titles": titles, "hit": hit, "goodnight": lambda: goodnight(_BED, 0.85, (150.0, LONG), soft=(2600, 900)),
          "startup": lambda: cut(_BED, LONG, (0.0, LONG), fade=0.3) * 1.5}
