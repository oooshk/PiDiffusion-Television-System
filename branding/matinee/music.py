"""Matinee's music: a tune without words, and for a big film a countdown to the picture that
says the station's name."""
from pathlib import Path

from ..track import EARLY, cut, goodnight as _goodnight, silent


# The long one is "Matinee Countdown", made with Suno for this station: 123 beats
# a minute, seven counts of two beats, a burst at 7.12 s, and a roll into its last chord at 16.11.
_TRACK = Path(__file__).with_name("countdown.mp3")


# The rest is "Channel Open", made with Suno too: 121.8 beats a minute from 0.14 s. Its last
# notes are two quick ones, at 31.20 and 31.45, and the chord at 31.94.
_OPEN = Path(__file__).with_name("open.mp3")
LANDS = 31.94 - 31.20 + EARLY               # when the picture comes in the short ident (film.py)


def _on(beat):
    return 0.14 + beat * 60 / 121.8


IDENT_LANDS = 31.94 - _on(56) + EARLY       # and in the ident


def _cut(secs, *parts, fade=0.6, track=_TRACK):
    return cut(track, secs, *parts, fade=fade)


def countdown(secs=20.0):
    """All of it: seven, six, five... and the picture."""
    return _cut(secs, (0.03, 20.0))


def ident(secs=9.0):
    """Its last eight beats, the two quick notes and the chord, just as they come."""
    return _cut(secs, (_on(56), 36.0), fade=0.9, track=_OPEN)


def short(secs=5.0):
    """How it ends."""
    return _cut(secs, (31.20, 36.0), fade=0.9, track=_OPEN)


def startup():
    """All of it, going round its middle twice more. (The 36 beats from the 17th come again at the 53rd.)"""
    return _cut(89.2, (0.14, _on(53)), *[(_on(17), _on(53))] * 2, (_on(17), 36.0), fade=1.0, track=_OPEN) * 1.4


def goodnight():
    """The same tune, slower, heard from the foyer: its first half, and then all but the beginning."""
    return _goodnight(_OPEN, 0.90, (0.14, _on(53)), (_on(17), 36.0))


PIECES = {"ident": ident, "short": short, "out": silent, "in": silent, "startup": startup, "goodnight": goodnight, "countdown": countdown}
