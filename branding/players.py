"""Instruments for the ready-made brands that a computer plays well, because they
were electronic or plucked to begin with. All arithmetic: no samples. Each gives one
note as an array; a Tape (channel_coast.music) puts them together."""
from __future__ import annotations

import math

from .channel_coast.music import RATE, _shape, hz, noise


def _time(secs: float):
    import numpy as np
    return np.arange(int(secs * RATE)) / RATE


def _soft(x, hertz: float):
    """The top taken off."""
    import numpy as np
    f = np.fft.rfft(x)
    return np.fft.irfft(f / (1 + (np.fft.rfftfreq(len(x), 1 / RATE) / hertz) ** 4), len(x))


def echo(tape, apart: float, again: float = 0.42, times: int = 4, among=None):
    """Repeats that cross from side to side, `apart` seconds. `among`: another tape to
    take them from, so that a lead can echo and the drums not."""
    import numpy as np
    src = (among or tape).dry.copy()
    for n in range(1, times + 1):
        i = int(n * apart * RATE)
        if i >= len(tape.dry):
            break
        part = src[:len(src) - i] * again ** n
        part = part[:, ::-1] if n % 2 else part
        tape.dry[i:i + len(part)] += part
        tape.wet[i:i + len(part)] += part * 0.5
    if among is not None:
        tape.dry += among.dry
        tape.wet += among.wet
    return tape


def pluck(note: str, secs: float = 2.0, bright: float = 0.5, ring: float = 0.996, seed: int = 1):
    """A plucked string: a burst of noise going round and round, a little duller
    every time (Karplus and Strong)."""
    import numpy as np
    f = hz(note)
    long = max(2, int(RATE / f - 0.5))
    n = int(secs * RATE * 1.1) // long + 3
    rng = np.random.default_rng(seed + int(f))
    row = rng.uniform(-1, 1, long)
    for _ in range(int(6 * (1 - bright)) + 1):              # a soft finger rather than a pick
        row = 0.5 * (row + np.roll(row, 1))
    row = row - np.roll(row, int(long * 0.18))              # where along it, it was plucked
    row = (row - row.mean()) / max(1e-6, np.abs(row).max())
    out, last = np.empty((n, long)), row[-1]
    out[0] = row
    for k in range(1, n):
        before = np.concatenate([[last], out[k - 1][:-1]])
        last = out[k - 1][-1]
        out[k] = ring * 0.5 * (out[k - 1] + before)
    flat = out.ravel()
    made = RATE / (long + 0.5)                              # in tune, whatever length that was
    at = np.arange(int(secs * RATE)) * f / made
    got = np.interp(at, np.arange(len(flat)), flat, right=0.0)
    t = _time(secs)[:len(got)]
    return got * np.clip(t / 0.0015, 0, 1) * np.clip((secs - t) / 0.08, 0, 1)


def piano(note: str, secs: float = 3.0, hard: float = 0.6):
    """Felt on strings: each note a touch sharp as it goes up, and dying in two stages."""
    import numpy as np
    t, f = _time(secs), hz(note)
    out = np.zeros(len(t))
    for k in range(1, 16):
        fk = f * k * math.sqrt(1 + 0.0004 * k * k)
        if fk > 9000:
            break
        a = math.exp(-k / (1.6 + 4.5 * hard)) * abs(math.sin(math.pi * k / 7.6))
        fall = 0.55 * np.exp(-t * (1.7 + 0.5 * k) * (f / 262) ** 0.4) + 0.45 * np.exp(-t * (0.42 + 0.16 * k) * (f / 262) ** 0.4)
        out += a * fall * (np.sin(2 * math.pi * fk * t) + np.sin(2 * math.pi * fk * 1.0009 * t + 0.7))
    thud = noise(secs, 80, 900, 31)[:len(t)] * np.exp(-t * 70) * 0.16
    return (out + thud) * np.clip(t / 0.003, 0, 1) * np.clip((secs - t) / 0.12, 0, 1)


def swell(note: str, secs: float, release: float = 1.6, attack: float = 0.5, open_: float = 9.0):
    """The big analogue brass of the science fiction films: its filter opens as it is
    held, it wavers, and it takes its time to go."""
    import numpy as np
    t = _time(secs + release)
    f, out = hz(note), np.zeros(len(t))
    lift = np.clip(t / attack, 0, 1) * (0.45 + 0.55 * np.exp(-np.clip(t - attack, 0, None) * 0.8))
    waver = 0.004 * np.sin(2 * math.pi * 4.6 * t) * np.clip((t - 0.5) / 0.9, 0, 1)
    for cents, p in ((-8, 0.0), (7, 1.7)):
        ph = 2 * math.pi * np.cumsum(f * 2 ** (cents / 1200) * (1 + waver)) / RATE + p
        for k in range(1, 20):
            if f * k < 9000:
                out += np.sin(ph * k) / k * np.exp(-k / (1.0 + open_ * lift))
    return out * _shape(len(t), min(attack, 0.35), release, secs) * 0.36


def deep(note: str = "D1", secs: float = 4.0):
    """The blast at the start of a trailer: low brass, bent and gritty."""
    import numpy as np
    t, f = _time(secs), hz(note)
    out = np.zeros(len(t))
    for cents, p in ((-11, 0), (0, 1), (12, 2)):
        ph = 2 * math.pi * f * 2 ** (cents / 1200) * (t + 0.004 * np.exp(-t * 9)) + p
        for k in range(1, 26):
            out += np.sin(ph * k) / k * np.exp(-k / (2 + 13 * np.exp(-t * 1.5)))
    return np.tanh(out * 1.3) * np.clip(t / 0.03, 0, 1) * np.exp(-t * 0.75) * np.clip((secs - t) / 0.5, 0, 1)


def skin(size: float = 1.0, seed: int = 9):
    """A very large drum."""
    import numpy as np
    t = _time(1.9)
    body = np.sin(2 * math.pi * (52 / size * t + 5 * (1 - np.exp(-t * 16)))) * np.exp(-t * 3.4)
    ring = 0.35 * np.sin(2 * math.pi * 91 / size * t) * np.exp(-t * 6)
    return (body + ring + 0.35 * noise(1.9, 120, 1600, seed)[:len(t)] * np.exp(-t * 34)) * np.clip(t / 0.002, 0, 1) * np.clip((1.9 - t) / 0.1, 0, 1)


def projector(secs: float):
    """Film going through the gate, twenty-four times a second."""
    import numpy as np
    t = _time(secs)
    beat = (t * 24) % 1
    return noise(secs, 900, 5200, 41)[:len(t)] * (0.25 + 0.75 * np.exp(-beat * 9)) + 0.25 * np.sin(2 * math.pi * 120 * t)


def pulse(note: str, secs: float, duty: float = 0.5, falls: float = 0.0, wobble: float = 0.0, slide_to: str = "", release: float = 0.012):
    """A games console's square wave."""
    import numpy as np
    t = _time(secs + release)
    f = np.full(len(t), hz(note))
    if slide_to:
        f = f * (hz(slide_to) / hz(note)) ** np.clip(t / secs, 0, 1)
    f = f * (1 + wobble * np.sin(2 * math.pi * 6.2 * t) * np.clip((t - 0.12) / 0.1, 0, 1))
    ph, out = np.cumsum(f) / RATE, np.zeros(len(t))
    for k in range(1, 40):
        on = np.clip((11500 - f * k) / 900, 0, 1)
        if not on.any():
            break
        out += on * 2 / (math.pi * k) * math.sin(math.pi * k * duty) * np.cos(2 * math.pi * k * ph)
    # Its loudness goes down in sixteen steps, as theirs did.
    loud = np.ceil(16 * np.exp(-t * falls)) / 16
    return out * loud * _shape(len(t), 0.002, release, secs)


def chip(notes, secs: float, duty: float = 0.25, falls: float = 0.0, rate: float = 50.0):
    """A chord from one square wave, by playing its notes in turn very quickly."""
    import numpy as np
    n = int(RATE / rate)
    out = np.zeros(int(secs * RATE))
    waves = [pulse(x, secs, duty, falls) for x in notes]
    for i in range(0, len(out), n):
        w = waves[(i // n) % len(waves)]
        out[i:i + n] = w[i:i + n][:len(out) - i]
    return out * _shape(len(out), 0.002, 0.01, secs - 0.01)


def steps(note: str, secs: float):
    """The console's bass: a triangle drawn in sixteen steps."""
    import numpy as np
    t = _time(secs)
    p = (hz(note) * t) % 1
    tri = np.round((4 * np.abs(p - 0.5) - 1) * 7.5) / 7.5
    return _soft(tri, 5200) * _shape(len(t), 0.002, 0.012, secs - 0.012)


def crackle(secs: float, first: float, last: float, seed: int = 3):
    """The console's noise, held for longer and longer: a hat, a snare or a bang."""
    import numpy as np
    t = _time(secs)
    rate = first * (last / first) ** (t / secs)
    raw = np.random.default_rng(seed).choice((-1.0, 1.0), int(max(first, last) * secs) + 4)
    return _soft(raw[np.cumsum(rate / RATE).astype(int)], 9000) * np.ceil(15 * np.exp(-t * 4 / secs)) / 15 * np.clip((secs - t) / 0.01, 0, 1)


def thumb(note: str, secs: float, hard: float = 1.0):
    """An electric bass, hit with the thumb."""
    import numpy as np
    t, f = _time(secs + 0.03), hz(note)
    m = np.sin(2 * math.pi * f * t) * (0.7 + 3.2 * hard * np.exp(-t * 22)) + 0.5 * hard * np.sin(2 * math.pi * 3 * f * t) * np.exp(-t * 30)
    out = np.sin(2 * math.pi * f * t + m) + 0.45 * np.sin(2 * math.pi * 2 * f * t + 0.6 * m) * np.exp(-t * 9)
    return np.tanh(out * 1.2) * np.exp(-t * 2.6) * _shape(len(t), 0.002, 0.03, secs)


def clap(seed: int = 7):
    import numpy as np
    s = noise(0.30, 900, 5200, seed)
    t = np.arange(len(s)) / RATE
    hands = sum(np.where(t >= d, np.exp(-np.clip(t - d, 0, None) * r), 0) for d, r in ((0, 190), (0.011, 190), (0.023, 26)))
    return s * hands


def thump():
    """The bass drum of a dance record: a click and a short, round weight."""
    import numpy as np
    t = _time(0.34)
    return (np.sin(2 * math.pi * (50 * t + 4.2 * (1 - np.exp(-t * 38)))) * np.exp(-t * 9.5) + 0.25 * np.exp(-t * 420)) * np.clip((0.34 - t) / 0.03, 0, 1)


def sizzle(secs: float = 0.20, seed: int = 15):
    """An open hi-hat."""
    import numpy as np
    s = noise(secs, 6500, 15000, seed)
    t = np.arange(len(s)) / RATE
    return s * np.exp(-t * 11) * np.clip((secs - t) / 0.02, 0, 1)


def shaker(seed: int = 25):
    import numpy as np
    s = noise(0.10, 5000, 12000, seed)
    t = np.arange(len(s)) / RATE
    return s * np.clip(t / 0.03, 0, 1) * np.exp(-np.clip(t - 0.03, 0, None) * 55)


def rim():
    import numpy as np
    t = _time(0.09)
    return (np.sin(2 * math.pi * 1720 * t) + 0.6 * np.sin(2 * math.pi * 540 * t)) * np.exp(-t * 75)


def section(note: str, secs: float, release: float = 0.18, fall: bool = False):
    """Violins by the dozen, bowing hard. `fall`: sliding off the end of the note."""
    import numpy as np
    t = _time(secs + release)
    bend = 1 - 0.30 * np.clip((t - secs * 0.6) / (secs * 0.4 + release), 0, 1) ** 2 if fall else 1.0
    out = np.zeros(len(t))
    for i, cents in enumerate((-13, -5, 4, 12)):
        f = hz(note) * 2 ** (cents / 1200) * (1 + 0.0035 * np.sin(2 * math.pi * (5.2 + 0.3 * i) * t + i)) * bend
        ph = 2 * math.pi * np.cumsum(f * np.ones(len(t))) / RATE + i * 1.7
        for k in range(1, 16):
            if hz(note) * k < 11000:
                out += np.sin(ph * k) / k * math.exp(-k / 7)
    return out * _shape(len(t), 0.035, release, secs) * 0.24


def stab(note: str, secs: float = 0.22, open_: float = 12.0):
    """Synthesised brass, short and bright."""
    import numpy as np
    t = _time(secs + 0.10)
    out = np.zeros(len(t))
    for cents, p in ((-7, 0.0), (6, 1.0)):
        ph = 2 * math.pi * hz(note) * 2 ** (cents / 1200) * t + p
        for k in range(1, 22):
            if hz(note) * k < 11000:
                out += np.sin(ph * k) / k * np.exp(-k / (1.5 + open_ * np.clip(t / 0.02, 0, 1) * np.exp(-t * 5)))
    return out * _shape(len(t), 0.006, 0.10, secs) * 0.40


def brass(note: str, secs: float, release: float = 0.08, players: int = 4, hard: float = 1.0, end: str = "", grow: float = 0.0, low: bool = False, seed: int = 1):
    """A section of trumpets (`low`: trombones). Each comes in a hair early or late and
    slides up to the note, as lips do; the harder it is blown, the brighter. `end`:
    "fall" off the last of it or "shake" it. `grow`: from quiet, for that share of it."""
    import numpy as np
    t = _time(secs + release + 0.03)
    rng = np.random.default_rng(seed + int(hz(note)))
    f0, out = hz(note), np.zeros(len(t))
    peak = 700.0 if low else 1350.0                         # where the bell of it rings
    for _ in range(players):
        late, cents = rng.uniform(0, 0.014), rng.normal(0, 6.5)
        u = np.clip(t - late, 0, None)
        bend = -70 * np.exp(-u * 42) + cents + rng.uniform(4, 11) * np.sin(2 * math.pi * rng.uniform(4.9, 5.7) * u + rng.uniform(0, 6)) * np.clip((u - 0.22) / 0.3, 0, 1)
        if end == "shake":
            bend = bend + 170 * (0.5 + 0.5 * np.sign(np.sin(2 * math.pi * 7.2 * u))) * np.clip((u - 0.12) / 0.05, 0, 1)
        if end == "fall":
            bend = bend - 1100 * np.clip((u - secs * 0.55) / (secs * 0.45 + release), 0, 1) ** 1.6
        blown = np.clip(u / 0.022, 0, 1) * (0.72 + 0.42 * np.exp(-u * 9)) * hard
        if grow:
            blown = blown * (0.28 + 0.85 * np.clip(u / max(0.05, secs * grow), 0, 1) ** 1.7)
        ph = 2 * math.pi * np.cumsum(f0 * 2 ** (bend / 1200)) / RATE + rng.uniform(0, 6)
        for k in range(1, 26):
            fk = f0 * k
            if fk > 12500:
                break
            ring = 0.45 + 1.5 * math.exp(-((math.log2(fk / peak)) / 1.05) ** 2) + 0.35 * math.exp(-((math.log2(fk / (peak * 2.1))) / 0.5) ** 2)
            out += np.sin(ph * k) * ring / k ** 0.35 * np.exp(-k / (0.8 + (7.5 if low else 6.0) * blown)) * blown
    spit = noise(secs + release + 0.03, 1400, 7000, seed + 50)[:len(t)] * np.exp(-t * 55) * 0.5 * hard
    out = np.tanh((out / players + spit) * 0.55)
    fade = np.clip((secs + release - t) / release, 0, 1)
    if end == "fall":
        fade = fade * np.clip(1 - np.clip((t - secs * 0.55) / (secs * 0.5 + release), 0, 1), 0, 1) ** 0.8
    return out * fade


def saxes(note: str, secs: float, release: float = 0.07, seed: int = 2):
    """The reeds: odd harmonics, a buzz, and a wide slow waver."""
    import numpy as np
    t = _time(secs + release)
    rng = np.random.default_rng(seed + int(hz(note)))
    f0, out = hz(note), np.zeros(len(t))
    for _ in range(3):
        cents = rng.normal(0, 7) - 35 * np.exp(-t * 26) + 13 * np.sin(2 * math.pi * rng.uniform(4.6, 5.4) * t + rng.uniform(0, 6)) * np.clip((t - 0.15) / 0.2, 0, 1)
        ph = 2 * math.pi * np.cumsum(f0 * 2 ** (cents / 1200)) / RATE + rng.uniform(0, 6)
        for k in range(1, 20):
            fk = f0 * k
            if fk < 9000:
                ring = 0.4 + 1.2 * math.exp(-((math.log2(fk / 620)) / 0.7) ** 2) + 0.7 * math.exp(-((math.log2(fk / 1900)) / 0.45) ** 2)
                out += np.sin(ph * k) * ring / k ** 0.55 * (1.0 if k % 2 else 0.6) * np.exp(-k / 9)
    out = np.tanh((out / 3 + 0.12 * noise(secs + release, 2000, 7000, seed)[:len(t)]) * 0.5)
    return out * _shape(len(t), 0.022, release, secs)


def ride(seed: int = 14):
    """A stick on a big cymbal."""
    import numpy as np
    s = noise(0.6, 5000, 13000, seed)
    t = np.arange(len(s)) / RATE
    ping = np.sin(2 * math.pi * 3950 * t) * 0.25 + np.sin(2 * math.pi * 5210 * t) * 0.18
    return (s * 0.6 * np.exp(-t * 7) + ping * np.exp(-t * 16)) * np.clip((0.6 - t) / 0.05, 0, 1)


def crack(seed: int = 6):
    """A snare drum hit in the middle and on the rim at once."""
    import numpy as np
    s = noise(0.30, 1100, 9500, seed)
    t = np.arange(len(s)) / RATE
    shell = np.sin(2 * math.pi * (196 * t + 1.1 * (1 - np.exp(-t * 60)))) * np.exp(-t * 22) + 0.5 * np.sin(2 * math.pi * 331 * t) * np.exp(-t * 30)
    return (s * (0.75 * np.exp(-t * 19) + 0.5 * np.exp(-t * 90)) + 0.75 * shell) * np.clip((0.30 - t) / 0.02, 0, 1)


def tom(note: str = "A2"):
    import numpy as np
    t = _time(0.55)
    return (np.sin(2 * math.pi * (hz(note) * t + 2.0 * (1 - np.exp(-t * 28)))) * np.exp(-t * 7.5) + 0.2 * noise(0.55, 300, 3000, 8)[:len(t)] * np.exp(-t * 60)) * np.clip((0.55 - t) / 0.05, 0, 1)


def leaner(piece, down: float, under: float = 170.0):
    """The same piece with everything `under` that pitch turned down by `down` decibels,
    and as loud as before: a television has small speakers, and the tune is what matters."""
    def made(*a, **k):
        import numpy as np
        x = piece(*a, **k)
        f = np.fft.rfftfreq(len(x), 1 / RATE)
        cut = 10 ** (-down / 20)
        gain = cut + (1 - cut) / (1 + (under / np.maximum(f, 1)) ** 4)
        y = np.fft.irfft(np.fft.rfft(x, axis=0) * gain[:, None], len(x), axis=0)
        k = float(np.sqrt((x ** 2).mean()) / max(1e-9, np.sqrt((y ** 2).mean())))
        y = y * min(k, 1.6)
        most = min(0.8, float(np.abs(x).max()) * 1.5)
        return np.tanh(y / most * 0.95) * most
    return made
