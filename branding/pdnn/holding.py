"""PDNN's holding cards, ready made: too much drawing for a Pi.

    python -m branding.pdnn.holding        makes branding/pdnn/ready/news/holding.mkv"""
import subprocess
import sys
import tempfile
import wave
from multiprocessing import Pool
from pathlib import Path

OUT = Path(__file__).parent / "ready/news/holding.mkv"
ROUNDS = 2                                  # of the cards, to one of the music


def _card(job):
    from newsroom import looks, pages
    n, out, look = job
    cards = looks.word("holding", look)
    spec = {"kind": "holding", "look": look, "secs": pages.HELD, "name": look.upper(), "from": n * pages.HELD, "cards": [cards[n % len(cards)]]}
    paint = pages.painter(spec)
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1280x720", "-r", "25", "-i", "-", "-c:v", "libx264", "-preset", "slow", "-crf", "30",
                          "-g", "100", "-bf", "0", "-pix_fmt", "yuv420p", "-threads", "2", out], stdin=subprocess.PIPE)
    for i in range(round(pages.HELD * 25)):
        p.stdin.write(paint(i / 25).convert("RGB").tobytes())
    p.stdin.close()
    if p.wait():
        raise SystemExit("ffmpeg failed")
    return out


def main(out: Path = OUT, look: str = "pdnn") -> None:
    import numpy as np
    from newsroom import draw, looks, pages
    n = len(looks.word("holding", look)) * ROUNDS
    with tempfile.TemporaryDirectory() as d:
        with Pool(min(n, 12)) as pool:
            films = pool.map(_card, [(i, f"{d}/{i:02d}.mkv", look) for i in range(n)])
        Path(f"{d}/list").write_text("".join(f"file '{f}'\n" for f in films))
        secs = n * pages.HELD
        with wave.open(f"{d}/a.wav", "wb") as w:
            w.setnchannels(2), w.setsampwidth(2), w.setframerate(draw.RATE)
            w.writeframes((draw.sound({"kind": "holding", "look": look, "secs": secs, "music": [{"what": "bed", "secs": secs}]}) * 32767).astype(np.int16).tobytes())
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", f"{d}/list", "-i", f"{d}/a.wav", "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                        "-t", str(secs), str(out)], check=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else OUT)
