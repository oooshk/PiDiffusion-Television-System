"""Nightwave's music: something out there on a dark road, and at the end of the night the same, going away."""
from pathlib import Path

from ..score import bell, boom, cymbal, gated, hat, kick, noise, pieces, saw, strings, sweep
from ..track import EARLY, cut, goodnight as _goodnight, silent


def _air(t, lands):
    t.add(sweep(lands), 0, 0.17, room=0.4)


def _hit(t, at, hard):
    t.add(boom(), at, 0.52 * hard, room=0.4)
    t.add(gated(), at, 0.18 * hard, room=0.6)
    t.add(cymbal(2.6, 19), at, 0.09 * hard, pan=-0.3, room=0.6)


def _groove(t, at, beat, swung, low, notes, b):
    for q in range(8):
        t.add(saw(low, beat * 0.34, 0.06, 4.0, 7.0), at + q * beat / 2, 0.30 if q % 2 == 0 else 0.22, room=0.05)
    up = [n[:-1] + str(int(n[-1]) + 1) for n in notes]
    up = [*notes, *up]
    for q in range(16):
        t.add(saw(up[(0, 2, 3, 4, 1, 3, 4, 5)[q % 8]], beat * 0.16, 0.10, 6.0, 9.0), at + q * beat / 4, 0.055, pan=0.6 if q % 2 else -0.6, room=0.4)
        if q % 2 == 0:
            t.add(hat(), at + q * beat / 4, 0.07 if q % 4 else 0.04, pan=0.2)
    for n in (0, 2):
        t.add(kick(), at + n * beat, 0.42, room=0.05)
    for n in (1, 3):
        t.add(gated(), at + n * beat, 0.17, room=0.35)


_AM, _F, _C, _G, _EM = ("A1", "C4 E4 A4"), ("F1", "C4 F4 A4"), ("C2", "C4 E4 G4"), ("G1", "B3 D4 G4"), ("E1", "B3 E4 G4")
SONG = {
    "A1": ((_AM, _F, _C, _G), (("E5", 0, 1.5), ("D5", 1.5, .5), ("C5", 2, 1), ("A4", 3, 1), ("C5", 4, 2.5), ("A4", 6.5, 1.4), ("G4", 8, 1.5),
                               ("C5", 9.5, .5), ("E5", 10, 2), ("D5", 12, 3), ("B4", 15, 1))),
    "A2": ((_AM, _F, _C, _G), (("E5", 0, 1.5), ("G5", 1.5, .5), ("A5", 2, 2), ("F5", 4, 1.5), ("E5", 5.5, .5), ("C5", 6, 2), ("E5", 8, 1.5),
                               ("G5", 9.5, .5), ("E5", 10, 2), ("D5", 12, 1.5), ("E5", 13.5, 2.4))),
    "B": ((_F, _G, _EM, _AM), (("A5", 0, 3), ("G5", 3, 1), ("B5", 4, 2), ("G5", 6, 2), ("E5", 8, 1.5), ("G5", 9.5, 1), ("B5", 10.5, 1.4),
                               ("A5", 12, 3.6)))}

PIECES = pieces(tune="A4 C5 E5 D5 A5", near=("F2 C3 A3 C4 E4", "G2 D3 B3 D4 G4"), home="A1 A2 E3 C4 E4 A4", away="F2 C3 G3 A3 E4",
                up="A3 C4 E4 A4 C5 E5 A5 C6", top="E5 A5 C6 E6 A6", lead=lambda n, s, r: saw(n, s, r, 7.0, 1.6), lead_level=0.20,
                soft=lambda n, s, r: strings(n, s, 0.15, r, 3.0), pluck=lambda n, s: bell(n, s, 2.0, 1.8), air=_air, hit=_hit,
                bpm=104, beats=4, song=SONG, parts=("A1", "A2", "B", "A1", "A2", "B", "A2"), groove=_groove)

# Its tune is "Nightwave Mystery", made with Suno for this station: 84 1/2 beats a minute. A fill
# from 7.82 s, a heavy landing at 8.54, something rising, and the last chord at 10.67.
_TRACK = Path(__file__).with_name("mystery.mp3")
_BEAT = 60 / 84.5
LANDS, LAST = 12 * _BEAT + 0.02, 15 * _BEAT + 0.02
# Where each piece begins in it, and so when the mark lands in the film of it.
STARTS = {"long": 0.03, "ident": 5.16, "short": 7.82, "out": 0.03, "in": LAST - _BEAT / 2}


def _piece(what, secs, until=14.3, fade=0.9):
    return lambda: cut(_TRACK, secs, (STARTS[what], min(until, STARTS[what] + secs + 0.1)), fade=fade)


def startup():
    """The body of it, twelve beats at a time, and its ending."""
    return cut(_TRACK, 9 * 12 * _BEAT + 5.3, *[(0.03, 0.03 + 12 * _BEAT)] * 9, (0.03 + 12 * _BEAT, 14.3), fade=1.0) * 1.4


def goodnight():
    """The body of it, slower and darker each time, to its own last chord."""
    return _goodnight(_TRACK, 0.85, *[(0.03, 0.03 + 12 * _BEAT)] * 5, (0.03 + 12 * _BEAT, 14.3), soft=(2600, 800))


PIECES.update({"ident": _piece("ident", 9.0), "short": _piece("short", 5.0), "out": silent, "in": silent,
               "long": _piece("long", 14.0), "startup": startup, "goodnight": goodnight})
