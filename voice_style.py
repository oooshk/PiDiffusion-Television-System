"""How an announcer sounds: pitch, jumpiness and echo, done to a line once it is made.

The speech engines have a voice and a speed and nothing else, so the rest is done
here, on the finished sound. It costs a few hundredths of a second a line.

    pitch   semitones up or down (-8 to 8)
    jumpy   0 to 10: how far the voice leaps about from word to word
    echo    0 to 10

The same words always come out the same way, since a line is made once and kept.
"""
from __future__ import annotations

import zlib
from typing import Any, Dict, Optional

LIMITS = {"pitch": (-8, 8), "jumpy": (0, 10), "echo": (0, 10)}

MANNERS = [
    {"id": "plain", "label": "As recorded", "style": {}},
    {"id": "chirpy", "label": "Chirpy", "style": {"pitch": 2, "jumpy": 3}},
    {"id": "silly", "label": "Silly", "style": {"pitch": 4, "jumpy": 8}},
    {"id": "squeaky", "label": "Squeaky", "style": {"pitch": 7, "jumpy": 2}},
    {"id": "giant", "label": "Gentle giant", "style": {"pitch": -4}},
    {"id": "hall", "label": "Big hall", "style": {"pitch": -1, "echo": 5}},
]


def clean(style: Any) -> Dict[str, float]:
    """Only what is known, within its limits, and nothing that changes nothing."""
    out = {}
    for k, (lo, hi) in LIMITS.items():
        try:
            v = float((style or {}).get(k) or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if v == v and round(v, 1):                # not nan, and not nothing
            out[k] = round(min(hi, max(lo, v)), 1)
    return {k: v for k, v in out.items() if v}


def key(style: Any) -> str:
    """For the name a line is kept under; "" for a voice left as it is."""
    return ",".join(f"{k}{v:g}" for k, v in clean(style).items())


def engine_speed(style: Any, rate: Optional[float]) -> float:
    """The speed to ask the engine for. Pitch is raised by playing the line faster,
    so a raised one is spoken slower to begin with, and comes out the length it was."""
    return min(2.0, max(0.5, float(rate or 1.0) / 2 ** (clean(style).get("pitch", 0) / 12)))


def _leaps(x, rate: int, size: float, seed: int):
    """Semitones for every sample: a new height at each dip between syllables."""
    import numpy as np
    hop = max(1, rate // 100)
    n = len(x) // hop
    if n < 20:
        return np.zeros(len(x))
    loud = np.sqrt(np.mean(x[:n * hop].reshape(n, hop) ** 2, axis=1))
    loud = np.convolve(loud, np.hanning(7) / np.hanning(7).sum(), "same")
    cuts = [0]
    for i in range(1, n - 1):
        dip = loud[i] <= loud[i - 1] and loud[i] < loud[i + 1]
        if (dip and i - cuts[-1] >= 16) or i - cuts[-1] >= 45:
            cuts.append(i)
    rng, up, steps = np.random.default_rng(seed), 1, np.zeros(n)
    for a, b in zip(cuts, cuts[1:] + [n]):
        to = up * size * rng.uniform(0.35, 1.0)
        steps[a:b] = to + np.linspace(-0.2, 0.2, b - a) * size * rng.choice([-1, 1])
        up = -up if rng.random() < 0.8 else up
    steps = np.convolve(np.pad(steps, 3, "edge"), np.hanning(9)[1:-1] / np.hanning(9).sum(), "valid")
    return np.interp(np.arange(len(x)) / hop, np.arange(n) + 0.5, steps)


def apply(samples, rate: int, style: Any, text: str = ""):
    """The line in that manner. `samples` are floats from -1 to 1, one channel."""
    import numpy as np
    style, x = clean(style), np.asarray(samples, dtype=np.float64).reshape(-1)
    if not style or not len(x):
        return samples
    if "pitch" in style or "jumpy" in style:
        semis = np.full(len(x), float(style.get("pitch", 0)))
        if "jumpy" in style:
            leaps = _leaps(x, rate, 0.6 * style["jumpy"], zlib.crc32(text.encode()))
            semis += leaps - 12 * np.log2(np.mean(2 ** (leaps / 12)))        # as high as low, on the whole
        # Where in the line each moment of the new one comes from.
        when = np.concatenate([[0.0], np.cumsum(2 ** (-semis / 12))])
        at = np.interp(np.arange(int(when[-1])), when, np.arange(len(x) + 1))
        f = np.fft.rfft(x)
        fine = np.fft.irfft(np.concatenate([f, np.zeros(len(x) + 1 - len(f))]), 2 * len(x)) * 2      # twice the detail, to read between
        x = np.interp(at * 2, np.arange(len(fine)), fine)
    if "echo" in style:
        wet, gap = style["echo"] / 10, int(0.13 * rate)
        out = np.concatenate([x, np.zeros(gap * 4)])
        for k in range(1, 5):
            out[gap * k:gap * k + len(x)] += x * 0.75 * wet ** 0.7 * 0.55 ** (k - 1)
        x = out
    peak = float(np.max(np.abs(x)))
    was = float(np.max(np.abs(np.asarray(samples, dtype=np.float64)))) or 1.0
    if peak > min(0.97, was):
        x = x * (min(0.97, was) / peak)
    return x.astype(np.float32)


def apply_to_wav(path, style: Any, text: str = "") -> None:
    """The same, to a finished 16-bit one-channel .wav."""
    import wave
    import numpy as np
    if not clean(style):
        return
    with wave.open(str(path), "rb") as w:
        rate, wide, chans, raw = w.getframerate(), w.getsampwidth(), w.getnchannels(), w.readframes(w.getnframes())
    if wide != 2 or chans != 1:
        raise ValueError("not a 16-bit one-channel recording")
    x = apply(np.frombuffer(raw, "<i2") / 32768.0, rate, style, text)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
