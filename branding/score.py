"""The music of every ready-made brand but the first: one set of pieces, each brand
with its own notes, players and rhythm (its music.py). Like Coast's, it is
all arithmetic: no samples and no one else's tune.

The pieces land when the films do (kit.films): the ident on 3.6 s, the short one on
1.25 s, the bumpers just after half a second."""
from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any, Callable, Dict

from .channel_coast.music import RATE, Tape, _shape, bass, bell, hat, horn, hz, keys, kick, noise, snare, strings


# ------------------------------------------------------------------ more players
def timpani(note: str = "Eb2", secs: float = 1.6):
    import numpy as np
    t = np.arange(int(secs * RATE)) / RATE
    f = hz(note)
    out = sum(np.sin(2 * math.pi * f * k * t) * a * np.exp(-t * d) for k, a, d in ((1, 1, 2.6), (1.5, .5, 4), (1.99, .35, 5), (2.44, .2, 7)))
    return (out + 0.3 * noise(secs, 60, 500, 7) * np.exp(-t * 30)) * np.clip(t / 0.003, 0, 1) * np.clip((secs - t) / 0.1, 0, 1)


def cymbal(secs: float = 2.4, seed: int = 11):
    import numpy as np
    s = noise(secs, 4200, 13000, seed)
    t = np.arange(len(s)) / RATE
    return s * np.exp(-t * 2.2) * np.clip(t / 0.004, 0, 1)


def roll(secs: float, seed: int = 4):
    """A drum roll that grows until it stops."""
    import numpy as np
    s = noise(secs, 300, 5200, seed)
    t = np.arange(len(s)) / RATE
    return s * (0.55 + 0.45 * np.abs(np.sin(2 * math.pi * 11 * t))) * (t / secs) ** 2 * np.clip((secs - t) / 0.03, 0, 1)


def xylophone(note: str, secs: float = 0.7):
    import numpy as np
    t = np.arange(int(secs * RATE)) / RATE
    f = hz(note)
    out = np.sin(2 * math.pi * f * t) * np.exp(-t * 7) + 0.32 * np.sin(2 * math.pi * f * 3 * t) * np.exp(-t * 17)
    return (out + 0.12 * np.sin(2 * math.pi * f * 6.1 * t) * np.exp(-t * 40)) * np.clip(t / 0.002, 0, 1) * np.clip((secs - t) / 0.04, 0, 1)


def whistle(note: str, secs: float, release: float = 0.12):
    import numpy as np
    n = int((secs + release) * RATE)
    t = np.arange(n) / RATE
    f = hz(note)
    ph = 2 * math.pi * f * t + 0.9 * np.sin(2 * math.pi * 5.6 * t) * np.clip((t - 0.12) / 0.3, 0, 1)
    return (np.sin(ph) + 0.14 * np.sin(2 * ph) + 0.03 * noise((n + 2) / RATE, 1500, 6000, 6)[:n]) * _shape(n, 0.03, release, secs)


def slide(low: str, high: str, secs: float):
    """A swanee whistle."""
    import numpy as np
    t = np.arange(int(secs * RATE)) / RATE
    k = (1 - np.cos(math.pi * t / secs)) / 2
    f = hz(low) * (hz(high) / hz(low)) ** k
    ph = 2 * math.pi * np.cumsum(f) / RATE + 0.7 * np.sin(2 * math.pi * 6 * t)
    return (np.sin(ph) + 0.12 * np.sin(2 * ph)) * np.clip(t / 0.05, 0, 1) * np.clip((secs - t) / 0.06, 0, 1)


def brass(note: str, secs: float, release: float = 0.12):
    """A section of trumpets, with an edge to it."""
    import numpy as np
    n = int((secs + release) * RATE)
    t = np.arange(n) / RATE
    out = np.zeros(n)
    blown = np.clip(t / 0.035, 0, 1) * (0.75 + 0.25 * np.exp(-t * 5))
    for cents, p in ((-6, 0.0), (5, 1.3)):
        f = hz(note) * 2 ** (cents / 1200)
        ph = 2 * math.pi * f * t + 0.35 * np.sin(2 * math.pi * 5.5 * t) * np.clip((t - 0.2) / 0.3, 0, 1) + p
        for k in range(1, 15):
            if f * k < 10000:
                out += np.sin(ph * k) / k ** 0.75 * np.exp(-k / (1.0 + 6.5 * blown))
    return out * _shape(n, 0.02, release, secs) * 0.42


def saw(note: str, secs: float, release: float = 0.25, bright: float = 9.0, falls: float = 3.0):
    """An analogue synthesiser with its filter closing."""
    import numpy as np
    n = int((secs + release) * RATE)
    t = np.arange(n) / RATE
    out = np.zeros(n)
    for cents, p in ((-9, 0.0), (0, 0.8), (9, 2.1)):
        f = hz(note) * 2 ** (cents / 1200)
        for k in range(1, 22):
            if f * k < 9500:
                out += np.sin(2 * math.pi * f * k * t + p * k) / k * np.exp(-k / (1.4 + bright * np.exp(-t * falls)))
    return out * _shape(n, 0.008, release, secs) * 0.34


def boom(secs: float = 2.6):
    import numpy as np
    t = np.arange(int(secs * RATE)) / RATE
    return np.sin(2 * math.pi * (36 * t + 11 * (1 - np.exp(-t * 7)))) * np.exp(-t * 1.9) * np.clip(t / 0.004, 0, 1) * np.clip((secs - t) / 0.2, 0, 1)


def gated():
    """The snare of the time: a big room, cut off short."""
    import numpy as np
    s = noise(0.24, 500, 7500, 13)
    t = np.arange(len(s)) / RATE
    return (s * (0.8 + 0.4 * np.exp(-t * 40)) + 0.5 * np.sin(2 * math.pi * 170 * t) * np.exp(-t * 20)) * np.clip((0.235 - t) / 0.02, 0, 1)


def sweep(secs: float, seed: int = 17):
    """Air rushing up to the moment it lands."""
    import numpy as np
    low, high = noise(secs, 200, 1200, seed), noise(secs, 2200, 9000, seed + 1)
    k = np.arange(len(low)) / len(low)
    return (low * k * (1 - k * 0.6) + high * k ** 3) * np.clip((1 - k) * secs / 0.04, 0, 1)


def applause(secs: float, seed: int = 23):
    """A full house, clapping."""
    import numpy as np
    rng = np.random.default_rng(seed)
    n = int(secs * RATE)
    clap = noise(0.03, 700, 4200, seed) * np.exp(-np.arange(int(0.03 * RATE)) / RATE * 150)
    hits = np.zeros(n)
    at = rng.integers(0, n, int(secs * 330))
    np.add.at(hits, at, rng.uniform(0.2, 1, len(at)))
    size = 1 << math.ceil(math.log2(n + len(clap)))
    out = np.fft.irfft(np.fft.rfft(hits, size) * np.fft.rfft(clap, size), size)[:n]
    k = np.arange(n) / n
    return out / np.abs(out).max() * np.clip(k / 0.12, 0, 1) * np.clip((1 - k) / 0.55, 0, 1)


# -------------------------------------------------------------------- the pieces
def _level(a, want: float = 0.076, most: float = 0.8):
    """To one loudness, whoever plays: about -20 LUFS, as Coast's are."""
    import numpy as np
    step = int(0.4 * RATE)
    r = np.array([float(np.sqrt((a[i:i + step] ** 2).mean())) for i in range(0, max(1, len(a) - step), step // 2)])
    r = r[r > r.max() * 0.2]
    k = want / float(np.sqrt((r ** 2).mean()))
    return a * min(k, most / float(np.abs(a).max()))


def pieces(**notes: Any) -> Dict[str, Callable]:
    """A brand's music, from:
    tune      five notes, the last of them where it lands; `when` their share of the way there
    near      two chords on the way; home: where it lands; away: left hanging, before the adverts
    up, top   notes that run up to it, and that glitter after it
    lead, soft  who plays the tune, and who plays it at night: (note, secs, release)
    pluck     who plays the runs: (note, secs)
    air       what is heard behind: (tape, when it lands); hit: what marks the landing (tape, when, how hard)
    bpm, beats, swing, song (part -> bars of (bass, chord), tune of (note, beat, beats)), parts, groove, night"""
    s = SimpleNamespace(**{"lead_level": 0.24, "pad": strings, "pad_bright": 5.0, "swing": 0.5, "night": ("A1", "A2"),
                           "when": (0.0, 0.21, 0.42, 0.70, 1.0), **notes})

    def chord(t, what, at, secs, level, **kw):
        for i, n in enumerate(what.split()):
            t.add(s.pad(n, secs, **{"bright": s.pad_bright, **kw}), at, level, pan=(i / max(1, len(what.split()) - 1) - 0.5) * 0.9, room=0.5)

    def run(t, what, at, apart, level, ring=1.5):
        what = what.split()
        for i, n in enumerate(what):
            t.add(s.pluck(n, ring), at + i * apart, level * (0.75 + 0.25 * i / len(what)), pan=-0.7 + 1.4 * i / len(what), room=0.6)

    def arrive(t, begin, lands, long, last):
        gaps = [begin + (lands - begin) * w for w in s.when]
        for i, (n, at) in enumerate(zip(s.tune.split(), gaps)):
            t.add(s.lead(n, (gaps[i + 1] - at) * 0.9 if i < 4 else long, 0.12 if i < 4 else last), at, s.lead_level, room=0.5)

    def ident(secs=9.0):
        t = Tape(secs)
        s.air(t, 3.6)
        run(t, s.up, 0.9, 0.95 / len(s.up.split()), 0.13)
        chord(t, s.near[0], 1.95, 0.85, 0.15, attack=0.3)
        chord(t, s.near[1], 2.85, 0.70, 0.17, attack=0.08)
        chord(t, s.home, 3.6, 3.3, 0.19, attack=0.04, release=1.7)
        arrive(t, 1.95, 3.6, 2.1, 1.2)
        s.hit(t, 3.6, 1.0)
        run(t, s.top, 4.7, 0.09, 0.075, 2.2)
        return _level(t.mixed(0.15, 1.3))

    def short(secs=5.0):
        t = Tape(secs)
        run(t, s.up, 0.05, 0.5 / len(s.up.split()), 0.09)
        chord(t, s.near[1], 0.3, 0.85, 0.15, attack=0.08)
        chord(t, s.home, 1.25, 1.8, 0.19, attack=0.03, release=1.4)
        arrive(t, 0.35, 1.25, 1.4, 1.0)
        s.hit(t, 1.25, 0.8)
        run(t, s.top, 2.1, 0.09, 0.07, 1.9)
        return _level(t.mixed(0.03, 0.9))

    def out(secs=2.4):
        t = Tape(secs)
        run(t, " ".join(reversed(s.top.split())), 0.08, 0.11, 0.14, 1.2)
        chord(t, s.away, 0.55, 0.9, 0.18, attack=0.05, release=0.8)
        s.hit(t, 0.55, 0.45)
        return _level(t.mixed(0.02, 0.5))

    def back(secs=2.4):
        t = Tape(secs)
        run(t, s.top, 0.08, 0.11, 0.14, 1.2)
        chord(t, s.home, 0.55, 0.9, 0.18, attack=0.05, release=0.8)
        s.hit(t, 0.55, 0.45)
        return _level(t.mixed(0.02, 0.5))

    beat = 60 / s.bpm
    bar = beat * s.beats

    def swung(b: float) -> float:
        """Where a beat falls: the second half of each comes late if it swings."""
        whole, part = divmod(b, 1)
        return whole + (part / 0.5 * s.swing if part <= 0.5 else s.swing + (part - 0.5) / 0.5 * (1 - s.swing))

    def startup():
        """The tune played through, and it can go round again."""
        t = Tape((2 + sum(len(s.song[p][0]) for p in s.parts) + 4) * bar + 1.5)
        chord(t, s.home, 0, 1.7 * bar, 0.10, attack=0.8)
        run(t, s.up, bar, bar / len(s.up.split()) * 0.9, 0.10)
        at = 2 * bar
        for part in s.parts:
            bars, tune = s.song[part]
            for b, (low, notes) in enumerate(bars):
                chord(t, notes, at + b * bar, bar * 0.95, 0.075, attack=0.12, release=0.3)
                s.groove(t, at + b * bar, beat, swung, low, notes.split(), b)
            for n, when, much in tune:
                t.add(s.lead(n, much * beat * 0.92, 0.12), at + swung(when) * beat, s.lead_level * 0.85, room=0.45)
            at += len(bars) * bar
        chord(t, s.near[1], at, bar * 0.95, 0.13, attack=0.08)
        chord(t, s.home, at + bar, bar * 1.8, 0.16, attack=0.05, release=2.0)
        arrive(t, at, at + bar, bar * 1.6, 1.4)
        s.hit(t, at + bar, 0.8)
        return _level(t.mixed(0.3, 1.5), 0.16)

    def goodnight(secs=64.0):
        """The tune once more, slowly, and home before the lights are out."""
        t = Tape(secs)
        slow = 41.0 / (sum(len(s.song[p][0]) for p in s.night) * s.beats)
        at = 2.0
        for part in s.night:
            bars, tune = s.song[part]
            long = slow * s.beats
            for b, (low, notes) in enumerate(bars):
                chord(t, f"{low} {notes}", at + b * long, long * 0.97, 0.12, attack=min(0.5, long / 4), release=0.9, bright=3.2)
            for n, when, much in tune:
                t.add(s.soft(n, much * slow * 0.95, 0.5), at + when * slow, 0.17, room=0.8)
            at += len(bars) * long
        chord(t, s.home, at, 5.5, 0.13, attack=0.5, release=4.5, bright=3.2)
        t.add(s.soft(s.tune.split()[-1], 4.5, 3.0), at, 0.15, room=0.8)
        run(t, s.top, at + 1.5, 0.35, 0.05, 3.0)
        return _level(t.mixed(1.2, 5.0), 0.064)

    return {"ident": ident, "short": short, "out": out, "in": back, "startup": startup, "goodnight": goodnight}
