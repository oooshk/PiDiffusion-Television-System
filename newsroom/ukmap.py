"""Britain and Ireland for the weather map: a few dozen points round the coast, smoothed."""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Dict, List

# (longitude, latitude)
GB = [(-5.7, 50.06), (-5.2, 49.96), (-5.05, 50.15), (-4.75, 50.33), (-4.2, 50.33), (-3.65, 50.22),
      (-3.5, 50.45), (-3.4, 50.62), (-2.95, 50.71), (-2.45, 50.53), (-1.95, 50.6), (-1.85, 50.72),
      (-1.3, 50.8), (-0.8, 50.73), (0.25, 50.74), (0.97, 50.92), (1.38, 51.15), (1.42, 51.38),
      (0.75, 51.45), (0.6, 51.5), (0.95, 51.6), (1.25, 51.85), (1.6, 52.1), (1.75, 52.5),
      (1.65, 52.75), (1.3, 52.93), (0.55, 52.97), (0.4, 52.8), (0.05, 52.9), (0.35, 53.15),
      (0.2, 53.45), (-0.1, 53.62), (-0.2, 53.95), (-0.08, 54.12), (-0.4, 54.28), (-0.6, 54.48),
      (-1.15, 54.65), (-1.35, 54.9), (-1.5, 55.25), (-1.65, 55.6), (-2.0, 55.8), (-2.15, 55.92),
      (-2.6, 56.05), (-3.1, 55.97), (-3.4, 56.0), (-2.6, 56.28), (-2.85, 56.42), (-2.45, 56.7),
      (-2.05, 57.15), (-1.78, 57.5), (-2.0, 57.68), (-3.0, 57.68), (-3.5, 57.68), (-4.1, 57.52),
      (-4.0, 57.7), (-3.8, 57.87), (-4.0, 57.95), (-3.4, 58.2), (-3.05, 58.5), (-3.05, 58.63),
      (-3.5, 58.6), (-4.4, 58.52), (-5.0, 58.62), (-5.15, 58.3), (-5.35, 58.1), (-5.4, 57.9),
      (-5.8, 57.8), (-5.8, 57.4), (-5.6, 57.25), (-5.7, 57.0), (-5.9, 56.75), (-6.2, 56.7),
      (-5.5, 56.5), (-5.6, 56.3), (-5.6, 55.95), (-5.75, 55.4), (-5.5, 55.4), (-5.4, 55.8),
      (-4.9, 55.9), (-4.7, 55.5), (-4.95, 55.2), (-5.1, 54.95), (-5.1, 54.7), (-4.85, 54.85),
      (-4.4, 54.7), (-3.9, 54.8), (-3.55, 54.9), (-3.1, 54.95), (-3.45, 54.75), (-3.6, 54.5),
      (-3.2, 54.1), (-2.85, 54.15), (-3.05, 53.85), (-3.05, 53.5), (-3.1, 53.35), (-3.35, 53.35),
      (-3.85, 53.33), (-4.15, 53.25), (-4.3, 53.42), (-4.6, 53.35), (-4.4, 53.15), (-4.35, 53.05),
      (-4.75, 52.8), (-4.2, 52.9), (-4.1, 52.6), (-4.1, 52.4), (-4.7, 52.1), (-5.1, 52.0),
      (-5.3, 51.87), (-5.05, 51.63), (-4.7, 51.65), (-4.3, 51.72), (-4.25, 51.55), (-3.85, 51.6),
      (-3.55, 51.4), (-3.15, 51.42), (-2.7, 51.58), (-3.0, 51.3), (-3.1, 51.2), (-3.6, 51.23),
      (-4.2, 51.2), (-4.25, 51.05), (-4.5, 51.0), (-4.6, 50.75), (-5.05, 50.45), (-5.3, 50.25),
      (-5.7, 50.15)]
IE = [(-6.0, 53.0), (-6.1, 53.4), (-6.1, 53.95), (-5.6, 54.1), (-5.45, 54.4), (-5.55, 54.65),
      (-5.7, 54.77), (-6.05, 55.2), (-6.7, 55.2), (-7.3, 55.35), (-8.3, 55.15), (-8.7, 54.65),
      (-8.3, 54.5), (-8.6, 54.3), (-10.0, 54.25), (-10.0, 53.4), (-9.0, 53.2), (-9.9, 52.6),
      (-10.4, 52.1), (-9.8, 51.5), (-8.5, 51.6), (-7.5, 52.0), (-6.35, 52.18)]
# (longitude, latitude, half its width, half its height)
ISLES = [(-1.3, 50.67, 0.22, 0.09), (-4.5, 54.25, 0.16, 0.17), (-3.0, 59.0, 0.28, 0.16), (-6.3, 57.35, 0.32, 0.22), (-6.7, 58.15, 0.4, 0.2),
      (-7.35, 57.4, 0.12, 0.3), (-6.0, 56.45, 0.28, 0.14), (-6.2, 55.75, 0.14, 0.2), (-5.25, 55.58, 0.11, 0.16)]
_ACROSS, _TOP, _LEFT = 0.585, 59.25, -10.75         # a degree of longitude against one of latitude; the corner


def xy(lon: float, lat: float, scale: float):
    return (lon - _LEFT) * _ACROSS * scale, (_TOP - lat) * scale


def fits(towns: List[Dict[str, Any]]) -> bool:
    """Whether the towns are spread over this map, far enough apart for it to be worth showing."""
    return (len(towns) >= 4 and all(49.8 <= t["lat"] <= 59.0 and -10.5 <= t["lon"] <= 1.9 for t in towns)
            and max(t["lat"] for t in towns) - min(t["lat"] for t in towns) >= 4.5)


def _smooth(p, times: int = 2):
    for _ in range(times):
        p = [q for a, b in zip(p, p[1:] + p[:1]) for q in ((0.75 * a[0] + 0.25 * b[0], 0.75 * a[1] + 0.25 * b[1]), (0.25 * a[0] + 0.75 * b[0], 0.25 * a[1] + 0.75 * b[1]))]
    return p


@lru_cache(maxsize=2)
def draw(scale: int = 61):
    """Green land on nothing, lit from the top left, with a shadow. Ireland is fainter."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter
    over = 3
    w, h = int((2.0 - _LEFT) * _ACROSS * scale) + 30, int((_TOP - 49.8) * scale) + 20
    m = Image.new("L", (w * over, h * over), 0)
    d = ImageDraw.Draw(m)
    for coast, much in ((GB, 255), (IE, 150)):
        d.polygon([xy(a, b, scale * over) for a, b in _smooth(coast)], fill=much)
    for a, b, rx, ry in ISLES:
        x, y = xy(a, b, scale * over)
        d.ellipse([x - rx * _ACROSS * scale * over, y - ry * scale * over, x + rx * _ACROSS * scale * over, y + ry * scale * over], fill=255)
    m = m.resize((w, h), Image.LANCZOS)
    im, shadow, rim = (Image.new("RGBA", (w, h), c) for c in ((0, 0, 0, 0), (0, 0, 0, 0), (196, 240, 200, 255)))
    shadow.putalpha(m.filter(ImageFilter.GaussianBlur(7)).point(lambda v: int(v * 0.75)))
    im.alpha_composite(shadow.transform((w, h), Image.AFFINE, (1, 0, -7, 0, 1, -8)))
    rim.putalpha(m)
    im.alpha_composite(rim)
    y, x = np.linspace(0, 1, h)[:, None, None], np.linspace(0, 1, w)[None, :, None]
    green = (np.array((62, 150, 84)) * (1 - 0.35 * y) * (1.08 - 0.2 * x)).clip(0, 255)
    inner = np.asarray(m.filter(ImageFilter.MinFilter(3)))[..., None]
    im.alpha_composite(Image.fromarray(np.concatenate([np.broadcast_to(green, (h, w, 3)), inner], -1).astype(np.uint8), "RGBA"))
    return im
