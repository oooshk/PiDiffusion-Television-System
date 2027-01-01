"""Whizzbang's music: a games console of 1985. Two square waves, a triangle and
some noise, playing something you could whistle, in C."""
from ..channel_coast.music import Tape
from ..players import chip, crackle, echo, leaner, pulse, steps
from ..score import _level

_BEAT = 60 / 150

STARS = (0.8, 1.2, 1.6, 2.0)                # when the rocket collects one (film.py)
BANG = 3.0


def _ping(t, at, high="E6", level=0.10):
    """Collecting something."""
    t.add(pulse("B5", 0.07, 0.5), at, level, pan=0.2, room=0.15)
    t.add(pulse(high, 0.34, 0.5, 9.0), at + 0.07, level, pan=0.2, room=0.25)


def _bang(t, at, hard=1.0):
    t.add(crackle(1.1, 9000, 500), at, 0.26 * hard, room=0.35)
    t.add(pulse("C3", 0.35, 0.5, 6.0, slide_to="C1"), at, 0.24 * hard, room=0.1)
    for i, n in enumerate(("C6", "G6", "E6", "C7", "G6", "E7")):
        t.add(pulse(n, 0.05, 0.25, 18.0), at + 0.10 + 0.06 * i, 0.05 * hard, pan=-0.7 + 0.28 * i, room=0.4)


def _drum(t, at, which, level=1.0):
    if which == "k":
        t.add(pulse("G2", 0.09, 0.5, 14.0, slide_to="C1"), at, 0.26 * level, room=0.02)
    elif which == "s":
        t.add(crackle(0.14, 14000, 7000, 5), at, 0.13 * level, room=0.12)
    else:
        t.add(crackle(0.035, 30000, 30000, 8), at, 0.05 * level, pan=0.3, room=0.05)


def _line(t, notes, at, beat, level=0.13, duty=0.5, second=0):
    for n, when, much in notes:
        t.add(pulse(n, much * beat * 0.86, duty, 1.6, 0.007), at + when * beat, level, pan=-0.12, room=0.15)
        if second:
            t.add(pulse(n, much * beat * 0.86, 0.125, 2.2, 0.009), at + when * beat + 0.012, level * second, pan=0.5, room=0.2)


_CHEER = (("C5", 0, .5), ("E5", .5, .5), ("G5", 1, .5), ("C6", 1.5, 1), ("A5", 2.5, .5), ("B5", 3, .5), ("C6", 3.5, 2.4))


def ident(secs=9.0):
    t = Tape(secs)
    t.add(crackle(BANG - 0.4, 2500, 16000, 11)[::1], 0.4, 0.035, pan=-0.3, room=0.1)       # its engine
    for i, at in enumerate(STARS):
        _ping(t, at, ("E6", "F6", "G6", "A6")[i])
    for i in range(6):                                      # it hops along
        t.add(steps(("C3", "G3")[i % 2], 0.16), 0.8 + i * 0.2 * 1.0, 0.22, room=0.03)
    t.add(pulse("C5", BANG - 2.2, 0.25, 0.0, 0.0, "C7"), 2.2, 0.08, room=0.2)
    _bang(t, BANG)
    at = BANG + 0.55
    lead = Tape(secs)
    _line(lead, _CHEER, at, _BEAT, 0.15, 0.5, 0.5)
    for b, (low, notes, long) in enumerate((("C3", "C4 E4 G4", 1.5), ("F2", "C4 F4 A4", 1.0), ("G2", "B3 D4 G4", 1.0), ("C3", "C4 E4 G4", 2.2))):
        now = at + (0, 1.5, 2.5, 3.5)[b] * _BEAT
        t.add(steps(low, long * _BEAT * 0.9), now, 0.30, room=0.03)
        t.add(chip(notes.split(), long * _BEAT * 0.9, 0.25, 1.5), now, 0.075, pan=0.4, room=0.2)
    for b, w in enumerate("k h s h k k s".split()):
        _drum(t, at + b * _BEAT / 2, w)
    for i, n in enumerate(("G6", "C7", "E7")):
        lead.add(pulse(n, 0.08, 0.25, 6.0), at + 6.4 * _BEAT + i * 0.08, 0.07, pan=-0.3 + 0.3 * i, room=0.4)
    return _level(echo(t, 0.2, 0.34, 4, lead).mixed(0.02, 0.8))


def short(secs=5.0):
    t, lead = Tape(secs), Tape(secs)
    t.add(crackle(0.8, 2500, 16000, 11), 0.05, 0.035, room=0.1)
    _ping(t, 0.25, "E6")
    _ping(t, 0.55, "G6")
    _bang(t, 0.95, 0.8)
    _line(lead, _CHEER, 1.25, _BEAT, 0.15, 0.5, 0.5)
    for low, notes, when, long in (("C3", "C4 E4 G4", 0, 1.5), ("F2", "C4 F4 A4", 1.5, 1), ("G2", "B3 D4 G4", 2.5, 1), ("C3", "C4 E4 G4", 3.5, 2.2)):
        t.add(steps(low, long * _BEAT * 0.9), 1.25 + when * _BEAT, 0.30, room=0.03)
        t.add(chip(notes.split(), long * _BEAT * 0.9, 0.25, 1.5), 1.25 + when * _BEAT, 0.075, pan=0.4, room=0.2)
    for b, w in enumerate("k h s h k k s".split()):
        _drum(t, 1.25 + b * _BEAT / 2, w)
    return _level(echo(t, 0.2, 0.30, 3, lead).mixed(0.01, 0.7))


def out(secs=2.4):
    """Paused."""
    t = Tape(secs)
    for i, n in enumerate(("G5", "E5", "C5", "D5")):
        t.add(pulse(n, 0.10, 0.5, 5.0), 0.08 + i * 0.11, 0.15, pan=-0.3 + 0.2 * i, room=0.25)
    t.add(chip(("G3", "B3", "F4"), 0.75, 0.25, 2.5), 0.55, 0.11, room=0.3)
    t.add(steps("G2", 0.6), 0.55, 0.30, room=0.05)
    _drum(t, 0.55, "k")
    return _level(echo(t, 0.2, 0.30, 3).mixed(0.01, 0.4))


def back(secs=2.4):
    """And ready again."""
    t = Tape(secs)
    for i, n in enumerate(("G4", "C5", "E5", "G5")):
        t.add(pulse(n, 0.10, 0.5, 5.0), 0.08 + i * 0.11, 0.15, pan=-0.3 + 0.2 * i, room=0.25)
    t.add(pulse("C6", 0.6, 0.5, 2.5, 0.008), 0.55, 0.14, room=0.3)
    t.add(chip(("C4", "E4", "G4"), 0.75, 0.25, 2.5), 0.55, 0.11, room=0.3)
    t.add(steps("C3", 0.6), 0.55, 0.30, room=0.05)
    _drum(t, 0.55, "k")
    _drum(t, 0.55, "s", 0.7)
    return _level(echo(t, 0.2, 0.30, 3).mixed(0.01, 0.4))


_C, _F, _G, _AM, _EM, _DM = ("C", "C4 E4 G4"), ("F", "C4 F4 A4"), ("G", "B3 D4 G4"), ("A", "C4 E4 A4"), ("E", "B3 E4 G4"), ("D", "D4 F4 A4")
_SONG = {
    "A": ((_C, _AM, _F, _G, _C, _AM, _DM, _G),
          (("E5", 0, .5), ("G5", .5, .5), ("C6", 1, 1), ("B5", 2, .5), ("G5", 2.5, 1.3), ("A5", 4, .5), ("C6", 4.5, .5), ("E6", 5, 1), ("C6", 6, .5),
           ("A5", 6.5, 1.3), ("A5", 8, .5), ("C6", 8.5, .5), ("F6", 9, 1), ("E6", 10, .5), ("C6", 10.5, 1), ("D6", 12, 1.5), ("B5", 13.5, .5),
           ("G5", 14, 1.5), ("E5", 16, .5), ("G5", 16.5, .5), ("C6", 17, 1), ("B5", 18, .5), ("G5", 18.5, 1.3), ("A5", 20, .5), ("C6", 20.5, .5),
           ("E6", 21, 1), ("G6", 22, 1.7), ("F6", 24, .5), ("E6", 24.5, .5), ("D6", 25, .5), ("A5", 25.5, 1), ("F5", 26.5, .5), ("A5", 27, .8),
           ("G5", 28, .5), ("A5", 28.5, .5), ("B5", 29, .5), ("D6", 29.5, .5), ("G6", 30, 1.5))),
    "B": ((_F, _G, _EM, _AM, _F, _G, _C, _C),
          (("C6", 0, 1.5), ("A5", 1.5, .5), ("F5", 2, 1), ("A5", 3, .8), ("B5", 4, 1.5), ("G5", 5.5, .5), ("D5", 6, 1), ("G5", 7, .8), ("G5", 8, .5),
           ("B5", 8.5, .5), ("E6", 9, 1.5), ("D6", 10.5, .5), ("B5", 11, .8), ("C6", 12, .5), ("B5", 12.5, .5), ("A5", 13, 2.5), ("C6", 16, 1.5),
           ("A5", 17.5, .5), ("F5", 18, .5), ("A5", 18.5, .5), ("C6", 19, .8), ("D6", 20, 1.5), ("B5", 21.5, .5), ("G5", 22, .5), ("B5", 22.5, .5),
           ("D6", 23, .8), ("E6", 24, .5), ("G6", 24.5, .5), ("E6", 25, .5), ("C6", 25.5, .5), ("G5", 26, .5), ("E5", 26.5, .5), ("C6", 27, 2.5)))}


def startup():
    beat, bar = _BEAT, 4 * _BEAT
    parts = ("A", "B", "A", "drop", "B", "A")
    t, lead = Tape((2 + 8 * len(parts) + 2) * bar + 0.8), Tape((2 + 8 * len(parts) + 2) * bar + 0.8)
    for i in range(4):
        _drum(t, (4 + i) * beat, "s", 0.5 + 0.15 * i)
    for i, n in enumerate(("C5", "E5", "G5", "C6", "E6", "G6", "E6", "C6") * 2):
        t.add(pulse(n, beat / 4, 0.25, 8.0), i * beat / 2 * 0.98, 0.06, pan=-0.5 if i % 2 else 0.5, room=0.3)
    at = 2 * bar
    for p, part in enumerate(parts):
        chords, tune = _SONG["A" if part == "drop" else part]
        thin = part == "drop"                               # the band drops out for a turn
        for b, (root, notes) in enumerate(chords):
            now, up = at + b * bar, notes.split()
            low, high = root + ("3" if root in "CDE" else "2"), root + ("4" if root in "CDE" else "3")
            for q in range(8):
                if not thin or q in (0, 3):
                    t.add(steps(high if q % 2 else low, beat * 0.42), now + q * beat / 2, 0.27, room=0.02)
            for q in (range(16) if thin else (2, 3, 6, 7, 10, 11, 14, 15)):
                if thin:
                    t.add(pulse((up + [up[0][:-1] + "5"])[(0, 1, 2, 3, 2, 1, 2, 3)[q % 8]], beat * 0.2, 0.25, 7.0), now + q * beat / 4, 0.075, pan=0.5 if q % 2 else -0.5, room=0.3)
                elif q % 4 == 2:
                    t.add(chip(up, beat * 0.42, 0.25, 4.0), now + q * beat / 4, 0.07, pan=0.45, room=0.15)
            if not thin:
                for q, w in enumerate("k h s h k k s h".split()):
                    _drum(t, now + q * beat / 2, w)
            elif b >= 6:
                for q in range(4 * (b - 5)):
                    _drum(t, now + q * bar / (4 * (b - 5)), "s", 0.4 + 0.05 * q)
        if not thin:
            _line(lead, tune, at, beat, 0.12, (0.5, 0.25)[p % 2], 0.45)
        at += 8 * bar
    _line(lead, _CHEER, at, beat, 0.14, 0.5, 0.5)
    t.add(steps("C3", 1.4 * beat), at, 0.27)
    t.add(steps("G2", 0.9 * beat), at + 2.5 * beat, 0.27)
    t.add(steps("C3", 2.4 * beat), at + 3.5 * beat, 0.27)
    t.add(chip(("C4", "E4", "G4"), 2.4 * beat, 0.25, 1.5), at + 3.5 * beat, 0.08, pan=0.4, room=0.2)
    _bang(t, at + 3.5 * beat, 0.45)
    return _level(echo(t, beat * 0.75, 0.24, 3, lead).mixed(0.05, 1.2), 0.13)


def goodnight(secs=64.0):
    """A musical box, with the batteries going."""
    t, lead = Tape(secs), Tape(secs)
    slow = 41.0 / 32
    chords, tune = _SONG["A"]
    down = lambda n: n[:-1] + str(int(n[-1]) - 1)
    for b, (root, notes) in enumerate(chords):
        now, up = 2 + b * 4 * slow, notes.split()
        t.add(steps(root + "2", 3.6 * slow), now, 0.16, room=0.3)
        for q in range(8):
            lead.add(pulse((*up, up[1])[q % 4], slow * 0.45, 0.25, 3.0), now + q * slow / 2, 0.035, pan=0.5 if q % 2 else -0.5, room=0.5)
    for n, when, much in tune:
        lead.add(pulse(down(n), much * slow * 0.9, 0.5, 1.6, 0.006), 2 + when * slow, 0.085, room=0.5)
    for i, n in enumerate(("C4", "E4", "G4", "C5", "E5", "G5", "C6")):
        lead.add(pulse(n, 2.2, 0.25, 1.5), 43.2 + i * 0.42, 0.06, pan=-0.6 + 0.2 * i, room=0.6)
    return _level(echo(t, slow * 0.75, 0.32, 4, lead).mixed(1.0, 6.0), 0.055)


PIECES = {"ident": ident, "short": short, "out": out, "in": back, "startup": startup, "goodnight": goodnight}
for _what, _down in {'ident': 9, 'short': 9, 'out': 9, 'in': 9, 'startup': 9, 'goodnight': 12}.items():
    PIECES[_what] = leaner(PIECES[_what], _down)
