"""A library film shown in a window on one of the station's own cards: the
national anthem on the goodnight card, say.

The card is a Producer design of the kind "film_window" (or the house design
below); the window is its picture whose content source is "film", so it is moved
and sized in the Producer like any other. A sequence step on a library file asks
for it with `window: true`.

Made once and kept, and made again only when the film or the design changes.
Whatever goes wrong, the caller has the film itself to play.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

KIND = "film_window"
CACHE_DIR = Path("cache/film_windows")
_FADE = 0.7
_END_FADE = 1.5
_LONGEST = 600.0            # a film longer than this is not for a window
_FONT = "fonts/clearfacegothic-bold.ttf"


def design(style: str = "blue", logo: str = "") -> Dict[str, Any]:
    """The house design. A channel with one of this kind in its Producer uses
    that; this is what a channel without gets."""
    bars = style == "bars"
    line = "#ffd100" if bars else "#6fb4ff"
    ground = (("#0b0f16", "#1d2633") if bars else ("#061338", "#1a56b0"))

    def rect(x: float, y: float, w: float, h: float, colour: str) -> Dict[str, Any]:
        return {"type": "rect", "x_frac": x, "y_frac": y, "w_frac": w, "h_frac": h,
                "fill_color": colour, "opacity": 1.0}
    # 4:3 on a 16:9 card: a width of 0.525 is a height of 0.70.
    window = {"x_frac": 0.2375, "y_frac": 0.07, "w_frac": 0.525, "h_frac": 0.70}
    return {
        "background": {"type": "color", "color1": ground[0], "color2": ground[1],
                       "direction": "vertical", "frame": False},
        "elements": [
            rect(0.2325, 0.0611, 0.535, 0.7178, line),
            {"type": "image", "source": "film", "image_path": "", "fit": "cover", **window},
            {"type": "logo", "fit": "contain", "image_path": logo,
             "x_frac": 0.07, "y_frac": 0.83, "w_frac": 0.13, "h_frac": 0.11},
            {"type": "text", "text": "Goodnight from {station_name}", "font_file": _FONT, "font_size": 54,
             "color": "#f5f0e1", "align": "center", "valign": "middle",
             "x_frac": 0.2, "y_frac": 0.82, "w_frac": 0.6, "h_frac": 0.13}],
    }


def _template() -> Dict[str, Any]:
    import producer
    import promo_reels
    own = [t for t in producer._load_registry() if KIND in (t.get("kinds") or [])]
    if own:
        return own[0]
    return design(promo_reels.house_style())


def _window(template: Dict[str, Any], width: int, height: int) -> Optional[Tuple[int, int, int, int, str]]:
    """x, y, w, h (even, inside the picture) and the fit of the design's window."""
    el = next((e for e in template.get("elements") or []
               if e.get("type") == "image" and e.get("source") == "film"), None)
    if not el:
        return None
    try:
        x, y = (max(0.0, float(el.get(k, 0))) for k in ("x_frac", "y_frac"))
        w, h = (float(el.get(k, 0)) for k in ("w_frac", "h_frac"))
    except (TypeError, ValueError):
        return None
    px, py = int(x * width) & ~1, int(y * height) & ~1
    pw, ph = min(int(w * width), width - px) & ~1, min(int(h * height), height - py) & ~1
    return (px, py, pw, ph, el.get("fit") or "cover") if pw >= 64 and ph >= 64 else None


def _run(cmd: List[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(["nice", "-n", "10"] + cmd, capture_output=True, text=True, timeout=timeout)


def _seconds(path: str) -> Tuple[float, float]:
    """Length of the film, and of its sound (0 if it has none)."""
    def ask(*what: str) -> float:
        r = _run(["ffprobe", "-v", "error", *what, "-of", "csv=p=0", path], 30)
        try:
            return float(r.stdout.split()[0].strip(","))
        except (ValueError, IndexError):
            return 0.0
    whole = ask("-show_entries", "format=duration")
    if not _run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type",
                 "-of", "csv=p=0", path], 30).stdout.strip():
        return whole, 0.0
    return whole, min(whole, ask("-select_streams", "a:0", "-show_entries", "stream=duration") or whole)


def look(log: str, secs: float, sound: float) -> Tuple[Optional[str], float]:
    """From ffmpeg's account of the film: the crop that takes off black bars,
    and where it ends, which is when both the picture has gone to black for
    good and the sound has stopped. An announcer may still have a word to say
    over the black: "don't forget to switch off the set" (TVS, 1985)."""
    crops = re.findall(r"crop=(\d+:\d+:\d+:\d+)", log)
    ends = secs
    blacks = re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", log)
    if blacks and float(blacks[-1][1]) >= secs - 1.0 and float(blacks[-1][0]) > secs / 2:
        quiet = re.findall(r"silence_start: ([\d.]+)", log)
        if quiet and len(re.findall(r"silence_end", log)) < len(quiet):
            sound = min(sound, float(quiet[-1]))        # silent to the end
        elif quiet and float(re.findall(r"silence_end: ([\d.]+)", log)[-1]) >= sound - 0.2:
            sound = min(sound, float(quiet[-1]))
        ends = min(secs, max(float(blacks[-1][0]), sound))
    return (crops[-1] if crops else None), ends


def command(card: str, film: str, crop: Optional[str], secs: float,
            window: Tuple[int, int, int, int, str], out: str, sound: bool = True) -> List[str]:
    x, y, w, h, fit = window
    if fit == "contain":
        shape = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
    elif fit == "stretch":
        shape = f"scale={w}:{h}"
    else:
        shape = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    total = secs + _END_FADE
    graph = (f"[1:v]{'crop=' + crop + ',' if crop else ''}fps=25,{shape},setsar=1,"
             f"fade=t=out:st={max(0.0, secs - _FADE):.2f}:d={_FADE},"
             f"tpad=stop_mode=clone:stop_duration={_END_FADE + 1}[f];"
             f"[0:v]fps=25,setsar=1[c];[c][f]overlay={x}:{y}:eof_action=repeat,"
             f"fade=t=in:d={_FADE},fade=t=out:st={total - _END_FADE:.2f}:d={_END_FADE},format=yuv420p[v];"
             f"[{'1:a' if sound else '2:a'}]aresample=48000,aformat=channel_layouts=stereo,volume=-3dB,afade=t=in:d=0.3,"
             f"afade=t=out:st={max(0.0, secs - 1.0):.2f}:d=1,apad[a]")
    return ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-loop", "1", "-framerate", "25", "-i", card,
            "-i", film, *([] if sound else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]),
            "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-t", f"{total:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-threads", "3", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", out]


_making = threading.Lock()


def _file(film: str, template: Dict[str, Any]) -> Path:
    """Where it is kept: another place for another film, design, name or logo."""
    import producer
    st = Path(film).stat()
    sig = json.dumps([film, st.st_size, int(st.st_mtime), producer._station_name(), template.get("background"),
                      template.get("elements"), producer._logo_cache_key(template)],
                     sort_keys=True, default=str)
    return (CACHE_DIR / f"{hashlib.md5(sig.encode()).hexdigest()}.mp4").resolve()


def ready(film: str) -> Optional[str]:
    """The film in its window if that is made already. What is on air never waits for it:
    a changed logo had it made again behind minutes of blank screen (2 January 2027)."""
    try:
        out = _file(film, _template())
        return str(out) if out.exists() else None
    except Exception:  # noqa: BLE001
        logger.debug("Film window: could not look for %s", film, exc_info=True)
        return None


def ensure(film: str, spare: bool = False) -> Optional[str]:
    """The film in its window, ready to play; None if it could not be made.
    `spare`: with the time the picture can spare, standing still while it cannot."""
    with _making:
        return _make(film, _run_spare if spare else _run)


def _run_spare(cmd: List[str], timeout: float) -> subprocess.CompletedProcess:
    import picture_guard
    return picture_guard.run(["nice", "-n", "19"] + cmd, timeout, "the closedown film")


def _make(film: str, run: Any) -> Optional[str]:
    import producer
    from PIL import Image
    try:
        template = _template()
        out = _file(film, template)
        if out.exists():
            return str(out)
        secs, sound = _seconds(film)
        if not 1.0 < secs <= _LONGEST:
            logger.warning("Film window: %s is %.0fs long, so it is shown as it is", Path(film).name, secs)
            return None
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        card = out.with_suffix(".png")
        producer.render_still(KIND, {"station_name": producer._station_name()}, template, card)
        with Image.open(card) as im:
            window = _window(template, *im.size)
        if not window:
            logger.warning("Film window: the design has no picture set to 'Film', so the film is shown as it is")
            return None
        seen = run(["ffmpeg", "-hide_banner", "-nostdin", "-threads", "2", "-i", film,
                    "-vf", "fps=4,cropdetect=24:2:0,scale=320:-2,blackdetect=d=0.5:pix_th=0.12:pic_th=0.97",
                    *(["-af", "silencedetect=n=-50dB:d=1"] if sound else ["-an"]),
                    "-f", "null", "-"], 240)
        crop, ends = look(seen.stderr, secs, sound)
        part = out.with_suffix(".part.mp4")
        r = run(command(str(card), film, crop, ends, window, str(part), sound > 0), 600)
        if r.returncode != 0 or not part.exists():
            part.unlink(missing_ok=True)
            logger.warning("Film window: ffmpeg failed: %s", r.stderr.strip()[-300:])
            return None
        part.replace(out)
        logger.info("Film window: %s made, %.0fs", Path(film).name, ends + _END_FADE)
        return str(out)
    except Exception:  # noqa: BLE001 - the film itself is still there to play
        logger.exception("Film window: could not be made")
        return None
