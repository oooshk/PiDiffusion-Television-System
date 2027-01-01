"""PDSN's music: three pieces made with Suno for this station.

"Titles", 123 beats a minute: a sport to each pair of bars, a drum fill, and a roll to the
finish at 10.04 s. "Ident": four great hits, a fill on the drums, and the chord it lands on
at 6.82. "Triumph in the Arena" is three minutes more, made from those two, for under a
voice and behind pages to be read: each use of it has a stretch of its own, at its own pace.
It is played rather than counted, at 125 to 126 beats a minute, so its bars are where they
were heard to be. It has an ending, which the start-up, the goodnight and the holding
cards all come to."""
from pathlib import Path

from ..channel_coast.music import RATE
from ..track import _below, cut, goodnight

_TITLES, _IDENT, _BED = (Path(__file__).with_name(f) for f in ("titles.mp3", "ident.mp3", "bed.mp3"))
ROLL, FINISH, END = 8.56, 10.04, 12.76
HITS, FILL, LAND, LAST, CLOSE = (0.20, 1.56, 2.82, 3.46), (5.16, 5.37, 5.58, 5.79, 6.20), 6.82, 9.54, 11.16
LANDS = {"short": 1.0, "out": 0.5, "in": 0.6}


def titles(secs=12.8):
    return cut(_TITLES, secs, (0.03, END), fade=0.1)


def hit(secs=4.96):
    """The chord the ident lands on, for after the headlines."""
    return cut(_IDENT, secs, (LAND - 0.62, CLOSE), fade=0.2)


def stab(secs=2.0):
    """The finish of the titles, for a card between two sports."""
    return cut(_TITLES, secs, (FINISH, END), fade=0.5)


BAR = 1.921                                         # of the bed, where the headlines have it
AGAIN, TURN, LONG = 11.57, 200.82, 205.5            # if it must go round it goes from TURN to AGAIN, both on a bar
# Where each use of it begins, and how loud it is (RMS): with a voice over it, or alone.
# The holding cards are 192 seconds, so they end as it does.
PARTS = {"holding": (13.5, 0.09), "heads": (AGAIN, 0.06), "brief": (55.75, 0.055), "count": (101.66, 0.07)}


def bed(secs, part="heads"):
    """As much as is wanted of it, from where that part of the news has it, as loud at one
    place as at another."""
    import numpy as np
    at, loud = PARTS.get(part, PARTS["heads"])
    spans, left = [], secs
    while left > 0:
        spans.append((at, at + left + 0.1 if at + left <= LONG else TURN))
        left, at = left - (spans[-1][1] - at), AGAIN
    a = cut(_BED, secs, *spans, fade=0.05)
    if part != "holding":                               # without its brightest part, which fights with speech
        a = _below(a, 4200)
    return a * loud / max(1e-6, float(np.sqrt((a ** 2).mean())))


PIECES = {"ident": lambda: cut(_IDENT, CLOSE, (0.03, CLOSE), fade=0.5),
          "short": lambda: cut(_IDENT, 5.0, (LAND - LANDS["short"], LAND + 4.0), fade=0.9),
          "out": lambda: cut(_IDENT, 2.4, (LAND - LANDS["out"], LAND + 1.95), fade=0.6),
          "in": lambda: cut(_IDENT, 2.4, (LAST - LANDS["in"], CLOSE), fade=0.4),
          "titles": titles, "hit": hit, "goodnight": lambda: goodnight(_BED, 1.0, (149.37, LONG)),
          "startup": lambda: cut(_BED, LONG, (0.03, LONG), fade=0.1) * 1.25}
