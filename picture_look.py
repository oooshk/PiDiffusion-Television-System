"""What kind of television set the channel is seen on.

Each channel has its own: full colour, plain black and white, a 1950s 405-line
set, Baird's 30-line picture, or anything between with the sliders. It is put on
by the player as it plays (a GPU shader and mpv's own saturation control), so
programmes, films, adverts and cards all get it, nothing is re-encoded, and it
can be changed or taken off while something is on.

The old CRT effect darkened every other SCREEN row, which on a 1080-row picture
nobody can see, and only a restart could change it. Here the lines are counted
the way the television system drew them, and are as wide as that makes them.

The shader is written out for the settings in use, with only the parts that are
switched on in it: every texture read counts on a Raspberry Pi. Plain black and
white needs no shader at all. shader() is also what the page's preview runs.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

FILENAME = "picture_look.json"
_SHADER_DIR = Path("cache/picture_look")
# The size a look is drawn at, across and down: about the detail such a set could
# show, and a whole number of rows to each line, so that the lines stay even.
SIZE = {"none": (720, 720), "625": (520, 864), "525": (440, 720), "405": (400, 752),
        "405fine": (400, 1131), "240": (440, 720), "30": (960, 280)}

COLOURS = ("colour", "mono", "bluish", "neon")
# Picture lines as they are seen. A set drew half of them at a time, and it is
# that half which shows as lines on the screen.
LINES = {"none": 0, "625": 288, "525": 240, "405": 188, "405fine": 377, "240": 240, "30": 30}

# 0-100 each, except `lines` and `colour`.
DEFAULTS: Dict[str, Any] = {
    "look": "off", "colour": "colour", "lines": "none",
    "scanlines": 0, "soft": 0, "curve": 0, "glow": 0, "noise": 0, "vignette": 0, "flicker": 0,
    "hue": 0, "bleed": 0, "dots": 0, "setup": 0,
}
# What the American colour system did to a picture. It carried the colour as a
# tone hidden in the black and white signal. A small error in the tone's timing
# turned every tint ("Never The Same Color"), it had room for coarse colour only,
# and what a set failed to filter out crawled up the edges as dots, or turned a
# striped shirt into rainbows. Black was also sent a little above nothing (`setup`).
NTSC = ("hue", "bleed", "dots")
SLIDERS = ("scanlines", "soft", "curve", "glow", "noise", "vignette", "flicker", *NTSC, "setup")

LOOKS: List[Dict[str, Any]] = [
    {"id": "off", "name": "Clean picture", "about": "As the file is. No effect."},
    {"id": "mono", "name": "Black and white only", "about": "The colour taken out and nothing else.",
     "colour": "mono"},
    {"id": "colour_set", "name": "Colour set, 1980s", "about": "A curved glass screen with visible lines and a little glow.",
     "lines": "625", "scanlines": 45, "curve": 30, "glow": 25, "vignette": 30},
    {"id": "worn_set", "name": "Colour set, past its best", "about": "Softer, with snow in the picture and heavier lines.",
     "lines": "625", "scanlines": 55, "soft": 45, "curve": 45, "glow": 45, "noise": 25, "vignette": 45,
     "flicker": 15},
    {"id": "us_early", "name": "American colour set, 1960s", "about": "“Never The Same Color”: 525 lines, with tints that "
     "wander, colour that smears past its edges, and dots that crawl.",
     "lines": "525", "scanlines": 50, "soft": 30, "curve": 50, "glow": 25, "vignette": 40, "noise": 8,
     "hue": 70, "bleed": 70, "dots": 60, "setup": 60},
    {"id": "us_set", "name": "American colour set, 1970s and 80s", "about": "The same 525 lines with the faults mostly tamed.",
     "lines": "525", "scanlines": 50, "soft": 10, "curve": 35, "glow": 25, "vignette": 35,
     "hue": 25, "bleed": 40, "dots": 35, "setup": 50},
    {"id": "mono_625", "name": "Black and white portable", "about": "625 lines on a small monochrome set.",
     "colour": "mono", "lines": "625", "scanlines": 45, "soft": 15, "curve": 40, "glow": 20, "vignette": 35, "noise": 8},
    {"id": "mono_405", "name": "405 lines, 1950s", "about": "British television until 1964, and still on air until 1985.",
     "colour": "bluish", "lines": "405", "scanlines": 55, "soft": 45, "curve": 60, "glow": 35, "vignette": 50,
     "noise": 12, "flicker": 10},
    {"id": "mono_405_early", "name": "405 lines, Alexandra Palace 1936", "about": "The same system on a very early set.",
     "colour": "bluish", "lines": "405", "scanlines": 60, "soft": 75, "curve": 80, "glow": 55, "vignette": 70,
     "noise": 25, "flicker": 25},
    {"id": "mono_525", "name": "American black and white", "about": "525 lines, as in the 1950s and early 1960s.",
     "colour": "bluish", "lines": "525", "scanlines": 50, "soft": 35, "curve": 60, "glow": 30, "vignette": 45,
     "noise": 10, "flicker": 8},
    {"id": "baird", "name": "Baird, 30 lines, 1932", "about": "A narrow upright picture of thirty lines in the glow of a neon lamp. "
     "Only the middle of the programme fits in it.",
     "colour": "neon", "lines": "30", "scanlines": 55, "noise": 25, "vignette": 25, "flicker": 45},
]


def tidy(raw: Any) -> Dict[str, Any]:
    """Whatever was sent or stored, as settings that are safe to use."""
    out = dict(DEFAULTS)
    if not isinstance(raw, dict):
        return out
    if any(x["id"] == raw.get("look") for x in LOOKS) or raw.get("look") == "own":
        out["look"] = raw["look"]
    if raw.get("colour") in COLOURS:
        out["colour"] = raw["colour"]
    if str(raw.get("lines")) in LINES:
        out["lines"] = str(raw["lines"])
    for k in SLIDERS:
        try:
            out[k] = max(0, min(100, int(round(float(raw.get(k, 0))))))
        except (TypeError, ValueError, OverflowError):
            pass
    return out


def of_look(look_id: str) -> Dict[str, Any]:
    return tidy(next((dict(x, look=x["id"]) for x in LOOKS if x["id"] == look_id), None))


def load(number: Optional[int] = None) -> Dict[str, Any]:
    try:
        import channels
        return tidy(json.loads(Path(channels.config_path(FILENAME, number)).read_text()))
    except Exception:  # noqa: BLE001 — no file is the normal case
        return dict(DEFAULTS)


def save(settings: Any, number: Optional[int] = None) -> Dict[str, Any]:
    import channels
    kept = tidy(settings)
    p = Path(channels.config_write_path(FILENAME, number))
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(kept, indent=2))
    tmp.replace(p)
    return kept


def is_mono(s: Dict[str, Any]) -> bool:
    return s["colour"] != "colour"


def shader(s: Dict[str, Any]) -> str:
    """The shader for these settings, or "" if none is needed.

    A Raspberry Pi has 20 thousandths of a second for a picture and uses half of
    them without this. So it is never done at the full size of the screen: that
    took 33 on the television (30 December 2026), and one picture in five was
    lost. Whatever is soft (blur, glow, snow) is made on a small copy, and the
    look itself on one of SIZE. mpv then stretches it to the screen in the same
    step that it would have drawn it anyway."""
    n = {k: s[k] / 100.0 for k in SLIDERS}
    lines, baird = LINES[s["lines"]], s["lines"] == "30"
    if not baird and not lines:
        n["scanlines"] = 0.0
    ntsc = s["colour"] == "colour" and not baird and any(n[k] for k in NTSC)
    if not ntsc:
        n.update({k: 0.0 for k in NTSC})
    if not baird and s["colour"] in ("colour", "mono") and not any(n.values()):
        return ""
    f = lambda v: f"{v:.5f}"  # noqa: E731
    luma = "dot(c, vec3(0.299, 0.587, 0.114))"
    small = baird or ntsc or n["soft"] or n["glow"] or n["noise"]
    c: List[str] = []
    if small:
        # Baird: three wide by seven high out of the middle of the picture, thirty
        # upright lines of about seventy points.
        w, h = (30, 70) if baird else (480, 360)
        c += ["//!HOOK MAIN", "//!BIND HOOKED", "//!SAVE SMALL", f"//!WIDTH {w}", f"//!HEIGHT {h}",
              "//!DESC television set, small copy", "", "vec4 hook() {"]
        if baird:
            c += ["    float wide = target_size.y * 0.42857 / target_size.x;",
                  "    vec2 p = vec2((HOOKED_pos.x - 0.5) * wide + 0.5, HOOKED_pos.y);",
                  "    vec2 s = vec2(wide / 90.0, 0.00476);"]
        else:
            # Colour comes late as well as wide: it trails off to the right.
            c += [f"    vec2 p = HOOKED_pos - vec2({f(0.005 * n['bleed'])}, 0.0);",
                  f"    vec2 s = vec2({f(0.0022 + 0.009 * n['bleed'])}, 0.0018);"]
        # Spread evenly along the line when wide, or an edge would show twice.
        in_ = f"s.x * {f(1 - 0.667 * n['bleed'])}"
        c += [f"    vec3 c = (HOOKED_tex(p + s).rgb + HOOKED_tex(p - s).rgb + HOOKED_tex(p + vec2({in_}, -s.y)).rgb + HOOKED_tex(p + vec2(-{in_}, s.y)).rgb) * 0.25;"]
        if n["hue"]:
            # Slow, and never quite the same way twice: three waves that take
            # forty minutes to come round together. A turn about grey, and a
            # little more or less colour. The brightness is put back below.
            c += ["    float w = mod(float(frame), 60000.0) * 0.00010471976;",
                  f"    float a = (sin(w * 24.0) * 0.36 + sin(w * 105.0) * 0.2 + (p.y - 0.5) * 0.24) * {f(n['hue'])};",
                  "    float grey = dot(c, vec3(0.33333));",
                  f"    c = vec3(grey) + ((c - grey) * cos(a) + (c.brg - c.gbr) * (0.57735 * sin(a))) * (1.0 + sin(w * 41.0) * {f(0.3 * n['hue'])});"]
        if baird:
            c += ["    c = clamp((c - 0.08) * 1.35, 0.0, 1.0);"]
        c += ["    float z = 0.5;"]
        if n["noise"]:
            c += [f"    vec2 k = floor(HOOKED_pos * vec2({w}.0, {h}.0)) + vec2(random * 91.0, random * 57.0);",
                  "    z = fract(sin(dot(k, vec2(12.9898, 78.233))) * 4375.85);"]
        c += ["    return vec4(c, z);", "}", ""]
    c += ["//!HOOK MAIN", "//!BIND HOOKED"] + (["//!BIND SMALL"] if small else [])
    c += [f"//!WIDTH {SIZE[s['lines']][0]}", f"//!HEIGHT {SIZE[s['lines']][1]}"]
    c += ["//!DESC television set", "", "vec4 hook() {", "    vec2 p = HOOKED_pos;", "    float edge = 1.0;",
          "    vec2 d = p - vec2(0.5);"]
    if n["curve"]:
        k = n["curve"]
        c += [f"    p += d * (d.yx * d.yx * {f(0.32 * k)} - {f(0.018 * k)});",
              # Rounded corners, and a soft edge a couple of pixels wide.
              f"    vec2 b = max(abs(p - vec2(0.5)) - vec2({f(0.5 - 0.075 * k)}, {f(0.5 - 0.1 * k)}), 0.0) * vec2({f(1 / (0.075 * k))}, {f(1 / (0.1 * k))});",
              f"    edge = clamp((1.0 - dot(b, b)) * {f(22 * k)}, 0.0, 1.0);"]
    if baird:
        c += ["    d.x *= target_size.x / (target_size.y * 0.42857);",
              "    float at = (p.x - 0.5) * target_size.x / (target_size.y * 0.42857) + 0.5;",
              "    edge *= step(0.0, at) * step(at, 1.0);",
              "    vec4 m = SMALL_tex(vec2((floor(at * 30.0) + 0.5) / 30.0, p.y));",
              "    vec3 c = m.rgb;"]
    else:
        if small:
            c += ["    vec4 m = SMALL_tex(p);"]
        if ntsc:
            # The colour from the small copy, the detail from the real picture.
            c += ["    vec3 full = HOOKED_tex(p).rgb;",
                  "    float fine = dot(full - m.rgb, vec3(0.299, 0.587, 0.114));",
                  f"    vec3 c = m.rgb + fine * {f(1 - n['soft'])};"]
        elif n["soft"] >= 0.99:
            c += ["    vec3 c = m.rgb;"]
        elif n["soft"]:
            c += [f"    vec3 c = mix(HOOKED_tex(p).rgb, m.rgb, {f(n['soft'])});"]
        else:
            c += ["    vec3 c = HOOKED_tex(p).rgb;"]
        if n["glow"]:
            c += [f"    c += m.rgb * m.rgb * (vec3(1.0) - c) * {f(0.9 * n['glow'])};"]
        if n["dots"]:
            # 188 waves of the colour tone across the picture, half a wave out from
            # one line to the next, and moving on a quarter with every picture.
            c += [f"    float q = fract(p.x * 188.0 + floor(p.y * {lines or 240}.0) * 0.5 + mod(float(frame), 4.0) * 0.25) - 0.5;",
                  f"    c += (abs(q) * 4.0 - 1.0) * (abs(m.r - m.b) + abs(m.g - m.r)) * {f(0.16 * n['dots'])};",
                  f"    c += vec3(q, -0.4 * q, -q) * fine * {f(2.4 * n['dots'])};"]
    if n["scanlines"]:
        # A bright line is a wide one, so the gaps close up in the highlights
        # and the picture is not simply made darker.
        c += [f"    float g = fract({'at * 30.0' if baird else f'p.y * {lines}.0'}) * 2.0 - 1.0;",
              f"    c *= {f(1 + 0.62 * n['scanlines'])} - g * g * (1.3 - {luma}) * {f(1.05 * n['scanlines'])};"]
    if n["noise"]:
        c += [f"    c += (m.a - 0.5) * {f(0.34 * n['noise'])};"]
    if n["setup"]:
        c += [f"    c = c * {f(1 - 0.12 * n['setup'])} + {f(0.12 * n['setup'])};"]
    if n["vignette"]:
        c += [f"    edge *= 1.0 - dot(d, d) * {f((0.9 if baird else 1.3) * n['vignette'])};"]
    if n["flicker"]:
        c += [f"    edge *= 1.0 - random * {f(0.16 * n['flicker'])};"]
    if s["colour"] == "bluish":
        c += [f"    c = {luma} * vec3(0.93, 1.0, 1.07);"]
    elif s["colour"] == "neon":
        c += [f"    c = {luma} * vec3(1.15, 0.52, 0.28);"]
    c += ["    return vec4(c * edge, 1.0);", "}", ""]
    return "\n".join(c)


def logo_key(s: Dict[str, Any]) -> tuple:
    """What on_logo() goes by: the logo is drawn again when this changes."""
    return tuple(s[k] for k in ("colour", "lines", "scanlines", "soft", "glow", "curve"))


def on_logo(im, s: Dict[str, Any], top: int, screen_h: int):
    """The channel's logo as this set would show it. `im` is it at its size on
    screen, `top` its first row there.

    The logo is laid over the finished picture, where the shader does not reach:
    on a 4:3 programme it stood clean in the black border beside a picture with
    lines. So the look is put on the logo itself: its tint, the softness, the
    glow and the lines, which fall in the same places as the picture's. Moving
    parts (snow, flicker) are left out, and the curve is bend()'s. Costs nothing on air."""
    from PIL import Image
    lines, baird = LINES[s["lines"]], s["lines"] == "30"
    if s["colour"] == "mono" or baird:
        grey = im.convert("L")
        im = Image.merge("RGBA", (grey, grey, grey, im.getchannel("A")))
    drawn = {k: 0.0 if baird else s[k] / 100.0 for k in ("scanlines", "soft", "glow")}
    if not lines:
        drawn["scanlines"] = 0.0
    if not any(drawn.values()) and s["colour"] not in ("bluish", "neon"):
        return im
    try:
        import numpy as np
    except ImportError:      # a clean logo is better than none
        return im
    w, h = im.size
    a = np.asarray(im.convert("RGBa"), dtype=np.float32) / 255.0     # colours times alpha: how it is on black

    def smaller(across: float, down: float):
        size = (max(1, round(w * across)), max(1, round(h * down)))
        bands = [Image.fromarray(a[..., i]).resize(size, Image.BILINEAR).resize((w, h), Image.BILINEAR)
                 for i in range(4)]
        return np.stack([np.asarray(b) for b in bands], axis=-1)

    out = a
    if any(drawn.values()):
        # Drawn at the size the shader draws the picture at, on a screen of 4:3.
        out = smaller(min(1.0, SIZE[s["lines"]][0] / (screen_h * 4 / 3)),
                      min(1.0, SIZE[s["lines"]][1] / screen_h))
        if drawn["soft"] or drawn["glow"]:
            blur = smaller(480 / (screen_h * 8 / 3), 360 / (screen_h * 2))
            out = out + (blur - out) * drawn["soft"]
            out[..., :3] += blur[..., :3] ** 2 * (1.0 - out[..., :3]) * 0.9 * drawn["glow"]
    c = np.array(out[..., :3])
    luma = (c @ np.array([0.299, 0.587, 0.114], dtype=np.float32))[..., None]
    if drawn["scanlines"]:
        rows = (top + np.arange(h) + 0.5) / screen_h * lines
        g = ((rows % 1.0) * 2.0 - 1.0)[:, None, None]
        c *= 1 + 0.62 * drawn["scanlines"] - g * g * (1.3 - luma) * 1.05 * drawn["scanlines"]
    tint = {"bluish": (0.93, 1.0, 1.07), "neon": (1.15, 0.52, 0.28)}.get(s["colour"])
    if tint:
        c = (c @ np.array([0.299, 0.587, 0.114], dtype=np.float32))[..., None] * np.array(tint)
    # Back to plain colours, which is what the caller takes.
    alpha = np.clip(out[..., 3:], 0.0, 1.0)
    c = np.clip(np.divide(c, alpha, out=np.zeros_like(c), where=alpha > 0.002), 0.0, 1.0)
    return Image.fromarray((np.concatenate([c, alpha], axis=-1) * 255 + 0.5).astype("uint8"), "RGBA")


def bend(im, s: Dict[str, Any], x: int, y: int, picture: tuple):
    """A logo standing at x, y in a picture (left, top, width, height on the
    screen) as the curved glass shows it: moved, bent, and cut off by the rounded
    corner if it reaches that far. The sums are shader()'s own. Returns the new
    image and where it goes on the screen."""
    k = s["curve"] / 100.0
    if not k:
        return im, x, y
    import numpy as np
    from PIL import Image
    px, py, pw, ph = picture
    w, h = im.size
    # Room for it to move: the glass shifts nothing by more than this.
    rx, ry = int(0.045 * k * pw) + 2, int(0.045 * k * ph) + 2
    x0, y0 = max(px, x - rx), max(py, y - ry)
    x1, y1 = min(px + pw, x + w + rx), min(py + ph, y + h + ry)
    dx = ((np.arange(x0, x1) + 0.5 - px) / pw - 0.5)[None, :]
    dy = ((np.arange(y0, y1) + 0.5 - py) / ph - 0.5)[:, None]
    qx = dx + dx * (dy * dy * 0.32 * k - 0.018 * k)       # from the middle, as is dx
    qy = dy + dy * (dx * dx * 0.32 * k - 0.018 * k)
    bx = np.maximum(np.abs(qx) - (0.5 - 0.075 * k), 0.0) / (0.075 * k)
    by = np.maximum(np.abs(qy) - (0.5 - 0.1 * k), 0.0) / (0.1 * k)
    edge = np.clip((1.0 - bx * bx - by * by) * 22 * k, 0.0, 1.0)
    # What each point of the glass shows of the flat logo, between its pixels.
    a = np.pad(np.asarray(im.convert("RGBa"), dtype=np.float32), ((1, 1), (1, 1), (0, 0)))
    u = np.clip((qx + 0.5) * pw + px - x + 0.5, 0, w + 0.999)
    v = np.clip((qy + 0.5) * ph + py - y + 0.5, 0, h + 0.999)
    ui, vi = u.astype(int), v.astype(int)
    fu, fv = (u - ui)[..., None], (v - vi)[..., None]
    out = ((a[vi, ui] * (1 - fu) + a[vi, ui + 1] * fu) * (1 - fv)
           + (a[vi + 1, ui] * (1 - fu) + a[vi + 1, ui + 1] * fu) * fv) * edge[..., None]
    alpha = out[..., 3:]
    c = np.divide(out[..., :3] * 255.0, alpha, out=np.zeros_like(out[..., :3]), where=alpha > 0.5)
    both = np.concatenate([np.clip(c, 0, 255), alpha], axis=-1)
    return Image.fromarray((both + 0.5).astype("uint8"), "RGBA"), x0, y0


def shader_files(s: Dict[str, Any]) -> List[str]:
    """The shader written to disk, as a list for mpv. Named after what is in it:
    mpv keeps a shader by its path, so a changed one needs a new name."""
    text = shader(s)
    if not text:
        return []
    p = _SHADER_DIR / f"look_{hashlib.sha1(text.encode()).hexdigest()[:12]}.glsl"
    if not p.exists():
        _SHADER_DIR.mkdir(parents=True, exist_ok=True)
        for old in sorted(_SHADER_DIR.glob("look_*.glsl"), key=lambda x: x.stat().st_mtime)[:-20]:
            old.unlink(missing_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.replace(p)
    return [str(p.resolve())]


def is_fast(path: Optional[str]) -> bool:
    """Whether a file shows more than 40 pictures a second. Never reads the file."""
    try:
        import codec_cache
        return float(codec_cache.get_frame_rate(path, probe=False) or 0) > 40 if path else False
    except Exception:  # noqa: BLE001
        return False


def light(s: Dict[str, Any]) -> Dict[str, Any]:
    """The same look without the parts that take the time."""
    return s if s["lines"] == "30" else dict(s, soft=0, glow=0, noise=0, curve=0, hue=0, bleed=0, dots=0)


def for_player(number: Optional[int] = None, fast: bool = False) -> Dict[str, Any]:
    """What to tell mpv for this channel. Never raises: a look is not worth the picture."""
    try:
        s = light(load(number)) if fast else load(number)
        return {"shaders": shader_files(s), "saturation": -100 if is_mono(s) else 0}
    except Exception:  # noqa: BLE001
        logger.exception("Could not make the picture look; showing the picture clean")
        return {"shaders": [], "saturation": 0}
