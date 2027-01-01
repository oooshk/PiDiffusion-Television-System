"""Coast's own music, made from nothing but arithmetic: no samples and
no one else's tune, so it can go out and be shipped with the station.

Everything grows from five notes, A B D' E' F#', which rise like the waves in
the mark. ident() is timed to the ident's picture (film.py).
"""
from __future__ import annotations

import math
import wave
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Tuple

from ..track import silent

RATE = 44100
_STEPS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def hz(note: str) -> float:
    """"F#5" as a frequency."""
    n = _STEPS[note[0]] + note.count("#") - note.count("b") + 12 * (int(note[-1]) + 1)
    return 440.0 * 2 ** ((n - 69) / 12)


class Tape:
    """A stereo recording being built up, a note at a time."""

    def __init__(self, secs: float):
        import numpy as np
        self.dry = np.zeros((int(secs * RATE), 2), np.float32)
        self.wet = np.zeros_like(self.dry)

    def add(self, sound, at: float, level: float, pan: float = 0.0, room: float = 0.3) -> None:
        import numpy as np
        i = int(at * RATE)
        n = min(len(sound), len(self.dry) - i)
        if n <= 0:
            return
        s = np.asarray(sound[:n], np.float32) * level
        both = np.stack([s * math.cos((pan + 1) * math.pi / 4), s * math.sin((pan + 1) * math.pi / 4)], 1) * 1.2
        self.dry[i:i + n] += both
        self.wet[i:i + n] += both * room

    def mixed(self, fade_in: float = 0.0, fade_out: float = 0.4, peak: float = 0.31):
        import numpy as np
        # The usual peak makes a piece about -20 LUFS, level with a station's other idents.
        out = self.dry + _hall(self.wet)
        n = len(out)
        t = np.arange(n) / RATE
        if fade_in:
            out *= np.clip(t / fade_in, 0, 1)[:, None]
        if fade_out:
            out *= (np.clip((n / RATE - t) / fade_out, 0, 1) ** 1.5)[:, None]
        out = np.tanh(out / max(1e-6, float(np.percentile(np.abs(out), 99.9))) * 0.9)
        return out / max(1e-6, float(np.abs(out).max())) * peak


def _hall(x, secs: float = 2.2):
    """The room it is played in."""
    import numpy as np
    n = int(secs * RATE)
    t = np.arange(n) / RATE
    rng = np.random.default_rng(12)
    size = 1 << math.ceil(math.log2(len(x) + n))
    out = np.zeros_like(x)
    for c in range(2):
        tail = rng.normal(0, 1, n) * np.exp(-t * 3.0) * np.clip(t / 0.02, 0, 1)
        f = np.fft.rfft(tail, size)
        f /= 1 + (np.fft.rfftfreq(size, 1 / RATE) / 3600) ** 2
        got = np.fft.irfft(np.fft.rfft(x[:, c], size) * f, size)[:len(x)]
        out[:, c] = got * 0.030
    return out


def _shape(n: int, attack: float, release: float, hold: float):
    import numpy as np
    t = np.arange(n) / RATE
    return np.clip(t / max(attack, 1e-4), 0, 1) * np.clip((hold + release - t) / max(release, 1e-4), 0, 1)


def strings(note: str, secs: float, attack: float = 0.35, release: float = 0.7, bright: float = 5.0):
    """A warm analogue pad: three players a hair out of tune."""
    import numpy as np
    n = int((secs + release) * RATE)
    t = np.arange(n) / RATE
    f, out = hz(note), np.zeros(n)
    for cents, ph in ((-7, 0.0), (0, 1.1), (6, 2.3)):
        g = f * 2 ** (cents / 1200)
        for k in range(1, 13):
            if g * k < 9000:
                out += np.sin(2 * math.pi * g * k * t + ph * k) / k * math.exp(-k / bright)
    return out * _shape(n, attack, release, secs) * 0.35


def horn(note: str, secs: float, release: float = 0.35):
    """The tune: soft brass that opens as it is blown."""
    import numpy as np
    n = int((secs + release) * RATE)
    t = np.arange(n) / RATE
    f = hz(note)
    ph = 2 * math.pi * f * t + 0.010 * f / 60 * np.sin(2 * math.pi * 5.2 * t) * np.clip((t - 0.25) / 0.4, 0, 1)
    blown = np.clip(t / 0.09, 0, 1) * (0.72 + 0.28 * np.exp(-t * 2.2))
    out = np.zeros(n)
    for k in range(1, 12):
        if f * k < 9000:
            out += (np.sin(ph * k) + 0.6 * np.sin(ph * k * 1.003 + 1)) / k ** 0.9 * np.exp(-k / (1.0 + 4.6 * blown))
    return out * _shape(n, 0.045, release, secs) * 0.55


def guitar(note: str, secs: float, release: float = 0.35):
    """The tune: a nylon string, with a little of a synthesiser breathing behind it."""
    import numpy as np
    from ..players import pluck, swell
    a = pluck(note, max(1.6, secs + release + 0.5), 0.45, 0.9975) * 1.5
    b = swell(note, secs, release, 0.12, 3.5) * 0.42
    n = max(len(a), len(b))
    return np.pad(a, (0, n - len(a))) + np.pad(b, (0, n - len(b)))


def bell(note: str, secs: float = 1.8, ratio: float = 3.5, bite: float = 2.4):
    """A struck, glassy note, as a digital keyboard of the time made it."""
    import numpy as np
    n = int(secs * RATE)
    t = np.arange(n) / RATE
    f = hz(note)
    m = np.sin(2 * math.pi * f * ratio * t) * bite * np.exp(-t * 5)
    return np.sin(2 * math.pi * f * t + m) * np.exp(-t * 3.2 / secs * 1.6) * np.clip(t / 0.003, 0, 1) * np.clip((secs - t) / 0.05, 0, 1)


def keys(note: str, secs: float = 1.2):
    """An electric piano."""
    import numpy as np
    n = int(secs * RATE)
    t = np.arange(n) / RATE
    f = hz(note)
    body = np.sin(2 * math.pi * f * t + 1.1 * np.exp(-t * 3) * np.sin(2 * math.pi * f * t))
    tine = 0.28 * np.exp(-t * 11) * np.sin(2 * math.pi * f * 14 * t) if f * 14 < 14000 else 0
    return (body + tine) * np.exp(-t * 2.4) * np.clip(t / 0.004, 0, 1) * np.clip((secs - t) / 0.06, 0, 1)


def bass(note: str, secs: float):
    import numpy as np
    n = int((secs + 0.08) * RATE)
    t = np.arange(n) / RATE
    f = hz(note)
    out = sum(np.sin(2 * math.pi * f * k * t) * a for k, a in ((1, 1.0), (2, 0.42), (3, 0.16)))
    return out * _shape(n, 0.008, 0.08, secs) * (0.6 + 0.4 * np.exp(-t * 4))


def kick():
    import numpy as np
    t = np.arange(int(0.32 * RATE)) / RATE
    return np.sin(2 * math.pi * (46 * t + 9 * (1 - np.exp(-t * 26)))) * np.exp(-t * 11)


def noise(secs: float, low: float, high: float, seed: int = 1):
    """Hiss between two pitches."""
    import numpy as np
    n = int(secs * RATE)
    f = np.fft.rfft(np.random.default_rng(seed).normal(0, 1, n))
    at = np.fft.rfftfreq(n, 1 / RATE)
    f *= (at / max(low, 1)) ** 2 / (1 + (at / max(low, 1)) ** 2) / (1 + (at / high) ** 4)
    out = np.fft.irfft(f, n)
    return out / max(1e-6, float(np.abs(out).max()))


def snare():
    import numpy as np
    s = noise(0.28, 900, 7000, 3)
    t = np.arange(len(s)) / RATE
    return (s + 0.4 * np.sin(2 * math.pi * 190 * t)) * np.exp(-t * 15)


def hat():
    import numpy as np
    s = noise(0.08, 7000, 14000, 5)
    return s * np.exp(-np.arange(len(s)) / RATE * 60)


def surf(secs: float, peaks: Iterable[Tuple[float, float, float]], seed: int = 8):
    """Waves on shingle: each (when it breaks, how long it draws, how loud)."""
    import numpy as np
    t = np.arange(int(secs * RATE)) / RATE
    low, high = noise(secs, 120, 900, seed), noise(secs, 1200, 6000, seed + 1)
    a = np.zeros_like(t)
    for at, long, loud in peaks:
        a += loud * np.where(t < at, np.exp(-((at - t) / (long * 0.55)) ** 2), np.exp(-(t - at) / long))
    a = np.clip(a, 0, 1)
    return low * a * 0.75 + high * a ** 2 * 0.5


# --------------------------------------------------------------------- the pieces
TUNE = ("A4", "B4", "D5", "E5", "F#5")


def _chord(tape: Tape, notes: Sequence[str], at: float, secs: float, level: float, **kw) -> None:
    for i, n in enumerate(notes):
        tape.add(strings(n, secs, **kw), at, level, pan=(i / max(1, len(notes) - 1) - 0.5) * 0.9, room=0.5)


def _run(tape: Tape, notes: Sequence[str], at: float, apart: float, level: float, ring: float = 1.6) -> None:
    for i, n in enumerate(notes):
        tape.add(bell(n, ring), at + i * apart, level * (0.75 + 0.25 * i / len(notes)), pan=-0.7 + 1.4 * i / len(notes), room=0.6)


# Its tune is "Coast", made with Suno for this station: 154 beats a minute, bars from 0.24 s;
# a fill up to 12.71, a calm stretch, and the last chord at 15.82 with two knocks before it.
_TRACK = Path(__file__).with_name("coast.mp3")
_TURN = 4 * 60 / 154
CALM, LAST = 0.24 + 8 * _TURN, 0.24 + 10 * _TURN


def _cut(secs: float, *parts: Tuple[float, float], fade: float = 0.6):
    from ..track import cut                 # it is built on this file
    return cut(_TRACK, secs, *parts, fade=fade)


def whole(secs: float = 19.0):
    return _cut(secs, (0.03, 19.2), fade=1.0)


def ident(secs: float = 9.0):
    """The end of it as it comes: the fill, the calm, and the last chord."""
    return _cut(secs, (CALM - 2 * _TURN, 19.2), fade=1.2)


def short_ident(secs: float = 5.0):
    return _cut(secs, (LAST - _TURN, 19.2), fade=1.0)


def startup():
    """The body of it, eight bars at a time, for the captions before the day begins."""
    return _cut(6 * 8 * _TURN + 6.3, *[(0.24, CALM)] * 6, (CALM, 19.2), fade=1.5) * 1.4


_BAR = 4 * 60 / 96
_A = (("D2", "D3 A3 F#4"), ("C#2", "E3 A3 E4"), ("B1", "D3 A3 F#4"), ("G2", "D3 B3 G4"))
_B = (("G2", "D3 B3 F#4"), ("F#2", "E3 A3 C#4"), ("E2", "D3 B3 G4"), ("A2", "E3 A3 D4"))
_SONG = {"A1": (_A, (("A4", 0, 1), ("B4", 1, .5), ("D5", 1.5, 1.5), ("E5", 4, 1), ("C#5", 5, 1), ("A4", 6, 1.8),
                     ("B4", 8, 1), ("D5", 9, .5), ("F#5", 9.5, 2.2), ("G5", 12, 1), ("F#5", 13, 1), ("E5", 14, 1.8))),
         "A2": (_A, (("A4", 0, 1), ("B4", 1, .5), ("D5", 1.5, 1.5), ("E5", 4, 1), ("A5", 5, 2.4),
                     ("F#5", 8, 1), ("E5", 9, .5), ("D5", 9.5, 2.2), ("B4", 12, 1), ("D5", 13, 1), ("E5", 14, 1.8))),
         "B": (_B, (("B5", 0, 1.4), ("A5", 1.5, .5), ("F#5", 2, 1.8), ("E5", 4, 1.4), ("F#5", 5.5, .5), ("A5", 6, 1.8),
                    ("G5", 8, 1.4), ("F#5", 9.5, .5), ("D5", 10, 1.8), ("E5", 12, 3.4)))}


def _song(parts: Sequence[str]):
    """The older tune, which the spare advert still has."""
    beat = 60 / 96
    t = Tape(len(parts) * 4 * _BAR - 2 * _BAR + 1.5)
    from ..players import pluck, rim, shaker
    k = kick()
    long = len(t.dry) / RATE
    t.add(surf(long, [(1.5 + 8.6 * i, 2.6, 0.5 if i in (0, 1) else 0.16) for i in range(int(long / 8.6) + 1)]), 0, 0.30, room=0.1)
    at = 0.0
    for part in parts:
        if part == "intro":
            _chord(t, ("D3", "A3", "E4", "F#4"), at, 3.6 * _BAR / 2, 0.11, attack=1.4)
            _run(t, ("D4", "A4", "D5", "F#5", "A5", "D6"), at + _BAR, 0.16, 0.10)
            at += 2 * _BAR
            continue
        if part == "end":
            _chord(t, ("G2", "D3", "B3", "F#4"), at, _BAR * 0.95, 0.13, attack=0.1)
            _chord(t, ("D2", "A2", "F#3", "A3", "E4"), at + _BAR, _BAR * 1.6, 0.16, attack=0.1, release=2.4)
            for i, n in enumerate(TUNE):
                t.add(guitar(n, 0.5 if i < 4 else 2.6, 0.3 if i < 4 else 1.6), at + (i * beat * 0.95 if i < 4 else _BAR), 0.20, room=0.55)
            at += 4 * _BAR
            continue
        chords, tune = _SONG[part]
        for b, (low, notes) in enumerate(chords):
            start = at + b * _BAR
            _chord(t, notes.split(), start, _BAR * 0.96, 0.085, attack=0.18, release=0.4, bright=4.0)
            for beat_no, much in ((0, 1.4), (1.5, .45), (2, 1.0), (3.5, .45)):
                t.add(bass(low, much * beat * 0.9), start + beat_no * beat, 0.24, room=0.05)
            up = notes.split() + [notes.split()[1][:-1] + str(int(notes.split()[1][-1]) + 1)]
            for q in range(8):
                t.add(pluck(up[(0, 1, 2, 3, 2, 1, 2, 3)[q]], 1.3, 0.5), start + q * beat / 2, 0.125, pan=0.5 if q % 2 else -0.5, room=0.3)
                t.add(shaker(), start + q * beat / 2, 0.09 if q % 2 else 0.05, pan=0.25, room=0.1)
            for i, x in enumerate(notes.split()):
                t.add(keys(x, 1.6), start + beat * 0.02 * i, 0.07, pan=-0.3 + 0.3 * i, room=0.4)
                t.add(keys(x, 0.9), start + 2.5 * beat, 0.05, pan=0.3 - 0.3 * i, room=0.4)
            for beat_no in (0, 2.5):
                t.add(k, start + beat_no * beat, 0.26, room=0.05)
            for beat_no in (1, 3):
                t.add(rim(), start + beat_no * beat, 0.11, pan=-0.2, room=0.3)
        for n, when, much in tune:
            t.add(guitar(n, much * beat * 0.93, 0.22), at + when * beat, 0.19, room=0.5)
            if part == "B":
                t.add(bell(n, 1.4), at + when * beat, 0.05, pan=0.3, room=0.6)
        at += 4 * _BAR
    return t.mixed(0.4, 1.5, 0.72)


def goodnight(secs: float = 64.0):
    """Its tune once more, slower and softer as the sun goes down, to its own last chord; then only the sea."""
    from ..track import goodnight as slowly
    t = Tape(secs)
    t.add(surf(secs, [(3 + 7.4 * i, 3.2, 0.42 + 0.05 * i) for i in range(int(secs / 7.4) + 1)]), 0, 0.30, room=0.15)
    return slowly(_TRACK, 0.80, *[(0.24, CALM)] * 3, (CALM, 19.2), secs=secs, soft=(3400, 1200)) + t.mixed(1.5, 6.0, 0.10)


def programme(secs: float = 20.0):
    """Only the sea, as quiet at its end as at its beginning."""
    t = Tape(secs)
    t.add(surf(secs, [(5.0, 2.2, 0.5), (12.0, 2.4, 0.42)]), 0, 0.30, room=0.1)
    return t.mixed(1.0, 1.5, 0.12)


def advert(secs: float = 27.0):
    """A jingle: one time through the tune."""
    import numpy as np
    a = _song(("A1", "A2", "end"))[:int(secs * RATE)] * 0.6
    return np.concatenate([a, np.zeros((int(secs * RATE) - len(a), 2), a.dtype)])


PIECES = {"ident": ident, "short": short_ident, "out": silent, "in": silent, "startup": startup, "goodnight": goodnight,
          "programme": programme, "advert": advert, "long": whole}


def write(which: str, out: Path, pieces: Dict = PIECES) -> Path:
    import numpy as np
    a = pieces[which]()
    with wave.open(str(out), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(a, -1, 1) * 32767).astype("<i2").tobytes())
    return out
