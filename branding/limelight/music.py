"""Limelight's music: a show band with a joke to tell."""
from pathlib import Path

from ..track import EARLY, cut, goodnight as _goodnight, silent

# The tune is "Limelight Laughs", made with Suno for this station: 113 1/2 beats a minute from
# 0.50 s. The band lands on a long chord at 8.70, stops dead at 12.2, and has the last word: four
# quick notes from 12.69, the last of them at 13.10.
_TRACK = Path(__file__).with_name("laughs.mp3")
_BEAT = 60 / 113.5
CHORD, WORD, LAST = 8.70, 12.69, 13.10
_FROM = 5.27                                # where the ident begins
LANDS = CHORD - _FROM + EARLY               # when the name is lit in it (film.py)


def _on(beat):
    return 0.50 + beat * _BEAT


def _cut(secs, *parts, fade=0.6):
    return cut(_TRACK, secs, *parts, fade=fade)


def whole(secs=14.3):
    return _cut(secs, (EARLY, 14.35))


def ident(secs=9.0):
    """The second half of it, as it comes."""
    return _cut(secs, (_FROM, 14.35))


def short(secs=5.0):
    """Two beats, the chord, and the last word."""
    return _cut(secs, (_on(14), _on(18)), (_on(22), 14.35))


def startup():
    """The body of it, four bars at a time, and its ending."""
    return _cut(0.4 + 9 * 16 * _BEAT + 5.3, (0.13, _on(16)), *[(_on(0), _on(16))] * 8, (_on(16), 14.35)) * 1.4


def goodnight():
    """The band goes round four times more, slower, further off each time; and it still has the last word."""
    return _goodnight(_TRACK, 0.85, (EARLY, _on(16)), *[(_on(0), _on(16))] * 3, (_on(0), 14.35), soft=(3600, 1000))


PIECES = {"ident": ident, "short": short, "out": silent, "in": silent, "startup": startup, "goodnight": goodnight, "long": whole}
