"""One piece of the news, drawn and given its sound: a process of its own, so that it can be
held still while the picture on air needs the machine.

    python -m newsroom.draw SPEC.json OUT.mkv

What it makes all match, so a half hour is put together from them without making any of
it again. The sound is kept whole (FLAC) for the same reason."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any, Dict, Optional

FPS, W, H, RATE = 25, 1280, 720, 48000


def read_wav(path: str):
    """A recording as one channel at RATE."""
    import numpy as np
    with wave.open(str(path)) as w:
        rate, n, x = w.getframerate(), w.getnchannels(), np.frombuffer(w.readframes(w.getnframes()), "<i2")
    x = x.reshape(-1, n).mean(1) / 32768.0
    return x if rate == RATE else np.interp(np.arange(int(len(x) * RATE / rate)) * rate / RATE, np.arange(len(x)), x)


_BED = 150.0                                # seconds of each use of the bed that are kept ready


def bed(secs: float, part: str, keep: Optional[Path] = None):
    """As much as is wanted of the music under a page, at RATE. Got ready once and kept in
    `keep`: reading three minutes of it, and taking its edge off, was half a minute's work
    for a Pi at every page."""
    import numpy as np
    from .looks import music
    at, loud = music.PARTS.get(part, music.PARTS["heads"])
    if keep is None or secs > _BED:
        return _at_rate(music.bed(secs, part))
    st = music._BED.stat()
    f = keep / f"{part if part in music.PARTS else 'heads'}-{st.st_size:x}-{int(st.st_mtime):x}-{at:g}-{loud:g}.npy"
    if not f.exists():
        keep.mkdir(parents=True, exist_ok=True)
        for old in keep.glob(f"{f.name.split('-')[0]}-*.npy"):
            old.unlink()
        whole = _at_rate(music.bed(_BED, part))
        new = f.with_suffix(f".{os.getpid()}")
        with open(new, "wb") as out:
            np.save(out, (whole * 32767).clip(-32767, 32767).astype("<i2"))
        new.replace(f)
    a = np.load(f, mmap_mode="r")[:round(secs * RATE)] / 32767.0
    k = min(len(a), RATE // 20)
    a[-k:] *= np.linspace(1, 0, k)[:, None]
    return a * loud / max(1e-6, float(np.sqrt((a ** 2).mean())))


def _at_rate(a):
    import numpy as np
    from branding.channel_coast.music import RATE as THEIRS
    if THEIRS == RATE:
        return a
    at = np.arange(int(len(a) * RATE / THEIRS)) * THEIRS / RATE
    return np.stack([np.interp(at, np.arange(len(a)), a[:, c]) for c in (0, 1)], 1)


def sound(spec: Dict[str, Any], keep: Optional[Path] = None):
    """Its music, and over it the newsreader, for whom the music makes room."""
    from . import looks
    with looks.wearing(looks.of(spec)):
        return _sound(spec, keep)


def _sound(spec: Dict[str, Any], keep: Optional[Path]):
    import numpy as np
    from .looks import music
    n = round(spec["secs"] * RATE)
    out = np.zeros((n, 2))
    for m in spec.get("music") or []:
        on = TAIL if spec.get("ends") == "on" else 0        # as run_on() has it: no end to it here, and as loud
        a = bed(m["secs"] + on, spec["kind"], keep)[:round(m["secs"] * RATE)] if m["what"] == "bed" else _at_rate({"titles": music.titles, "hit": music.hit, "stab": music.stab}[m["what"]]())
        if m.get("from"):                                   # from the middle of it
            a = a[round(m["from"] * RATE):].copy()
            a[:RATE // 50] *= np.linspace(0, 1, RATE // 50)[:, None]
        i = round(m.get("at", 0) * RATE)
        out[i:i + len(a)] += a[:max(0, n - i)]
    voice = np.zeros(n)
    for v in spec.get("voices") or []:
        x, i = read_wav(v["path"]), round(v["at"] * RATE)
        voice[i:i + len(x)] += x[:max(0, n - i)]
    if spec.get("music") and voice.any():
        step = RATE // 100
        loud = np.convolve(np.abs(voice[::step]), np.ones(20) / 20, "same")
        room = np.repeat(1 - 0.45 * np.clip(loud / 0.03, 0, 1), step)[:n]
        out *= np.pad(room, (0, n - len(room)), constant_values=1)[:, None]
    out += voice[:, None]
    k = min(n, 240)
    out[:k] *= np.linspace(0, 1, k)[:, None]
    if spec.get("ends") != "on":                            # its music goes on under what follows: see run_on()
        k = min(n, round(1.2 * RATE)) if spec.get("ends") == "fade" else k
        out[-k:] *= np.linspace(1, 0, k)[:, None]
    peak = float(np.abs(out).max() or 1)
    return out * min(1.0, 0.9 / peak)


TAIL = 6.0                                  # seconds the music takes to go, under whoever speaks next


def run_on(spec: Dict[str, Any], out: Path) -> None:
    """A report with the music of what was before it going away underneath, from where that had
    got to. It used to stop dead as the newsreader came on. {of: the report, kind, from, look}.
    Its pictures are left as they are, so this takes seconds."""
    import numpy as np
    from . import looks
    got = subprocess.run(["ffmpeg", "-v", "error", "-i", spec["of"], "-map", "0:a:0", "-f", "f32le", "-ac", "2", "-ar", str(RATE), "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(got, dtype="<f4").reshape(-1, 2).astype(np.float64)
    with looks.wearing(looks.of(spec)):
        a = bed(spec["from"] + TAIL, spec["kind"], out.parent.parent / "music")[round(spec["from"] * RATE):][:len(x)]
    n = len(a)
    step = RATE // 100
    loud = np.convolve(np.abs(x[:n:step]).max(axis=1), np.ones(20) / 20, "same")
    room = np.repeat(1 - 0.45 * np.clip(loud / 0.03, 0, 1), step)[:n]
    a = a * np.pad(room, (0, n - len(room)), constant_values=1)[:, None] * (np.cos(np.linspace(0, np.pi, n)) / 2 + 0.5)[:, None]
    x = x.copy()
    x[:n] += a
    x *= min(1.0, 0.95 / float(np.abs(x).max() or 1))
    part = out.with_name(".part-" + out.name)
    with tempfile.TemporaryDirectory() as d:
        wav = Path(d) / "sound.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(2), w.setsampwidth(2), w.setframerate(RATE)
            w.writeframes((x * 32767).astype("<i2").tobytes())
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", spec["of"], "-i", str(wav), "-map", "0:v", "-map", "1:a", "-c:v", "copy",
                            "-c:a", "flac", "-frame_size", str(BLOCK), "-sample_fmt", "s16", "-f", "matroska", str(part)])
    if r.returncode != 0:
        part.unlink(missing_ok=True)
        raise SystemExit("ffmpeg failed")
    part.replace(out)


_LOOK = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-g", "50", "-bf", "0", "-pix_fmt", "yuv420p", "-threads", "2"]
BLOCK = 4608                                # samples to a block of sound: one edition of ffmpeg and the next choose differently, and pieces of two sizes can't be joined
_GROUP = 50                                 # frames from one whole picture to the next


def _runs(paint, n: int):
    """(picture, how many frames it is up for) of each thing `paint` shows in `n` frames."""
    i, im = 0, paint(0.0)
    while i < n:
        k, nxt = 1, None
        while i + k < n:
            nxt = paint((i + k) / FPS)
            if nxt is not im:
                break
            k += 1
        yield im, k
        i, im = i + k, nxt


def _frames(spec: Dict[str, Any], folder: Path) -> Path:
    """Its pictures, as a list of films to be put end to end, two seconds each. Most of a page
    that is read stands still, and two seconds of that are made once and used again: to make
    all of it took a Pi as long as it lasts, with the picture on air losing frames. One ffmpeg
    makes them all: starting two for a page took as long as what they did."""
    from . import pages
    pipe = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", *_LOOK,
                             "-keyint_min", str(_GROUP), "-sc_threshold", "0", "-f", "segment", "-segment_format", "matroska", "-segment_time", str(_GROUP / FPS),
                             "-segment_time_delta", "0.01", "-reset_timestamps", "1", str(folder / "%05d.mkv")], stdin=subprocess.PIPE)
    listed, made, filled, still = [], 0, 0, None            # still: the picture that is all of film made - 1
    try:
        for im, k in _runs(pages.painter(spec), round(spec["secs"] * FPS)):
            raw = None
            while k:
                if not filled:
                    if k >= _GROUP and still is im:
                        listed.append(made - 1)
                        k -= _GROUP
                        continue
                    listed.append(made)
                    made, still = made + 1, im if k >= _GROUP else None
                raw = raw or im.convert("RGB").tobytes()
                n = min(k, _GROUP - filled)
                for _ in range(n):
                    pipe.stdin.write(raw)
                k, filled = k - n, (filled + n) % _GROUP
        pipe.stdin.close()
    except BrokenPipeError:
        pass
    if pipe.wait() != 0 or len(list(folder.glob("?????.mkv"))) != made:
        raise SystemExit("ffmpeg failed")
    out = folder / "list"
    out.write_text("".join(f"file '{folder / f'{i:05d}.mkv'}'\n" for i in listed))
    return out


def make(spec: Dict[str, Any], out: Path) -> None:
    import numpy as np
    part = out.with_name(".part-" + out.name)
    with tempfile.TemporaryDirectory() as d:
        wav = Path(d) / "sound.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(2), w.setsampwidth(2), w.setframerate(RATE)
            w.writeframes((sound(spec, out.parent.parent / "music") * 32767).astype(np.int16).tobytes())
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(_frames(spec, Path(d))), "-i", str(wav), "-map", "0:v", "-map", "1:a", "-c:v", "copy",
                            "-c:a", "flac", "-frame_size", str(BLOCK), "-sample_fmt", "s16", "-f", "matroska", str(part)])
        if r.returncode != 0:
            part.unlink(missing_ok=True)
            raise SystemExit("ffmpeg failed")
    part.replace(out)


if __name__ == "__main__":
    told = json.loads(Path(sys.argv[1]).read_text())
    # (The countdown has an "of" as well: how many seconds it is of.)
    (run_on if isinstance(told.get("of"), str) else make)(told, Path(sys.argv[2]))
