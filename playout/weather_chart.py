"""The regional weather chart — a synoptic-looking map, drawn.

The station already has the country's shape: the teletext weather map's
outline grid, edited in the teletext editor and used by page 400. This draws
that same shape as broadcast graphics and puts a traditional TV forecast on
top of it — weather symbols, wind arrows, isobars — instead of teletext's
two-digit temperatures.

Everything is drawn with PIL primitives. No image assets, no icon font,
nothing from a share: the chart has to render when the NAS is away, same as
the rest of continuity.

**On the isobars, and how honest they are.** Real isobars come from a
numerical model over thousands of points. This has a dozen towns. The field
is interpolated between them (inverse distance weighting) and contoured, so
the lines are plausible and correctly placed relative to those towns, but
they are an illustration of the pressure pattern rather than an analysis of
it. That is the right trade for a card that airs for eight seconds between
programmes — and it is why the interval is a coarse 4 hPa, which is about the
resolution twelve stations can honestly support.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- palette
SEA = (12, 30, 62, 0)              # transparent — the card's own design shows through
LAND = (30, 78, 47, 255)
COAST = (92, 176, 114, 255)
INK = (233, 238, 243, 255)
SHADOW = (0, 0, 0, 225)
ISOBAR = (150, 178, 210, 190)
ISOBAR_LABEL = (185, 208, 232, 235)
HOME_RING = (240, 200, 60, 235)

SUN = (247, 202, 70, 255)
CLOUD = (226, 231, 236, 255)
CLOUD_DARK = (168, 178, 190, 255)
RAIN = (110, 178, 232, 255)
SNOW = (238, 246, 255, 255)
FROST = (168, 216, 238, 255)
MIST = (198, 208, 218, 235)
LIGHTNING = (250, 214, 92, 255)


def symbol_for(code: Optional[int], temp: Optional[float] = None) -> str:
    """WMO weather code -> the symbol a television forecast would use.

    Frost is not a WMO code: it is a clear sky and a temperature at or below
    freezing, which is exactly when a forecaster puts a frost symbol up."""
    try:
        code = int(code)
    except (TypeError, ValueError):
        return "cloud"
    if temp is not None and temp <= 0.5 and code in (0, 1, 2, 45, 48):
        return "frost"
    if code == 0:
        return "sun"
    if code in (1, 2):
        return "sun_cloud"
    if code == 3:
        return "overcast"
    if code in (45, 48):
        return "mist"
    if code in (51, 53, 55, 56, 57):
        return "drizzle"
    if code in (61, 63, 65, 66, 67):
        return "rain"
    if code in (80, 81, 82):
        return "showers"
    if code in (71, 73, 75, 77, 85, 86):
        return "snow"
    if code in (95, 96, 99):
        return "thunder"
    return "cloud"


# ------------------------------------------------------------- primitives
def _sun(d, x, y, r, colour=SUN):
    d.ellipse([x - r * 0.55, y - r * 0.55, x + r * 0.55, y + r * 0.55], fill=colour)
    for i in range(8):
        a = i * math.pi / 4
        x0, y0 = x + math.cos(a) * r * 0.72, y + math.sin(a) * r * 0.72
        x1, y1 = x + math.cos(a) * r * 1.02, y + math.sin(a) * r * 1.02
        d.line([x0, y0, x1, y1], fill=colour, width=max(2, int(r * 0.16)))


def _cloud(d, x, y, r, colour=CLOUD):
    """Three overlapping discs and a base — reads as a cloud at any size."""
    d.ellipse([x - r * 0.95, y - r * 0.18, x + r * 0.95, y + r * 0.62], fill=colour)
    d.ellipse([x - r * 0.72, y - r * 0.52, x - r * 0.02, y + r * 0.30], fill=colour)
    d.ellipse([x - r * 0.10, y - r * 0.70, x + r * 0.70, y + r * 0.26], fill=colour)


def _drops(d, x, y, r, n=3, colour=RAIN):
    for i in range(n):
        dx = (i - (n - 1) / 2) * r * 0.44
        d.line([x + dx, y + r * 0.62, x + dx - r * 0.12, y + r * 1.10],
               fill=colour, width=max(2, int(r * 0.15)))


def _flakes(d, x, y, r, n=3, colour=SNOW):
    for i in range(n):
        dx = (i - (n - 1) / 2) * r * 0.44
        cy = y + r * 0.86
        s = r * 0.20
        for a in (0, math.pi / 3, 2 * math.pi / 3):
            d.line([x + dx - math.cos(a) * s, cy - math.sin(a) * s,
                    x + dx + math.cos(a) * s, cy + math.sin(a) * s],
                   fill=colour, width=max(1, int(r * 0.09)))


def draw_symbol(d, kind: str, x: float, y: float, r: float) -> None:
    """One weather symbol, centred on (x, y), roughly 2r across."""
    if kind == "sun":
        _sun(d, x, y, r)
    elif kind == "sun_cloud":
        _sun(d, x + r * 0.42, y - r * 0.38, r * 0.66)
        _cloud(d, x - r * 0.16, y + r * 0.10, r * 0.86)
    elif kind == "overcast":
        _cloud(d, x, y - r * 0.10, r * 0.92, CLOUD_DARK)
        _cloud(d, x + r * 0.16, y + r * 0.16, r * 0.78, CLOUD)
    elif kind == "cloud":
        _cloud(d, x, y, r * 0.95)
    elif kind == "drizzle":
        _cloud(d, x, y - r * 0.22, r * 0.88)
        _drops(d, x, y - r * 0.22, r * 0.88, 2)
    elif kind == "rain":
        _cloud(d, x, y - r * 0.24, r * 0.90, CLOUD_DARK)
        _drops(d, x, y - r * 0.24, r * 0.90, 3)
    elif kind == "showers":
        _sun(d, x + r * 0.52, y - r * 0.50, r * 0.52)
        _cloud(d, x - r * 0.12, y - r * 0.12, r * 0.82)
        _drops(d, x - r * 0.12, y - r * 0.12, r * 0.82, 2)
    elif kind == "snow":
        _cloud(d, x, y - r * 0.24, r * 0.90, CLOUD)
        _flakes(d, x, y - r * 0.24, r * 0.90, 3)
    elif kind == "thunder":
        _cloud(d, x, y - r * 0.26, r * 0.90, CLOUD_DARK)
        d.polygon([(x + r * 0.10, y + r * 0.30), (x - r * 0.22, y + r * 0.98),
                   (x + r * 0.02, y + r * 0.92), (x - r * 0.14, y + r * 1.40),
                   (x + r * 0.34, y + r * 0.72), (x + r * 0.08, y + r * 0.76)],
                  fill=LIGHTNING)
    elif kind == "mist":
        for i in range(4):
            yy = y - r * 0.5 + i * r * 0.36
            inset = r * (0.20 if i % 2 else 0.0)
            d.line([x - r * 0.90 + inset, yy, x + r * 0.90 - inset, yy],
                   fill=MIST, width=max(2, int(r * 0.17)))
    elif kind == "frost":
        for a in (0, math.pi / 3, 2 * math.pi / 3):
            d.line([x - math.cos(a) * r * 0.85, y - math.sin(a) * r * 0.85,
                    x + math.cos(a) * r * 0.85, y + math.sin(a) * r * 0.85],
                   fill=FROST, width=max(2, int(r * 0.16)))
            for s in (-1, 1):
                bx = x + math.cos(a) * r * 0.85 * s
                by = y + math.sin(a) * r * 0.85 * s
                for b in (a + 2.4, a - 2.4):
                    d.line([bx, by, bx + math.cos(b) * r * 0.30, by + math.sin(b) * r * 0.30],
                           fill=FROST, width=max(1, int(r * 0.11)))
    else:
        _cloud(d, x, y, r * 0.95)


def draw_wind(d, x: float, y: float, r: float, speed: Optional[float],
              direction: Optional[float], font=None) -> None:
    """The wind as a forecaster draws it: a ring with an arrow through it
    showing which way the wind is BLOWING, and the speed beside it.

    Meteorological direction is the direction wind comes FROM, so the arrow
    is drawn pointing the opposite way — the mistake worth not making."""
    if speed is None:
        return
    d.ellipse([x - r, y - r, x + r, y + r], outline=INK, width=max(2, int(r * 0.16)))
    if direction is not None:
        to = math.radians((float(direction) + 180.0) % 360.0)
        # Screen y grows downward; north is up.
        dx, dy = math.sin(to), -math.cos(to)
        tipx, tipy = x + dx * r * 1.45, y + dy * r * 1.45
        tailx, taily = x - dx * r * 1.05, y - dy * r * 1.05
        d.line([tailx, taily, tipx, tipy], fill=INK, width=max(2, int(r * 0.20)))
        left = to + math.radians(150)
        right = to - math.radians(150)
        for a in (left, right):
            d.line([tipx, tipy,
                    tipx + math.sin(a) * r * 0.60, tipy - math.cos(a) * r * 0.60],
                   fill=INK, width=max(2, int(r * 0.20)))
    if font is not None:
        d.text((x + r * 1.7, y - r * 0.75), f"{round(float(speed))}", font=font, fill=INK,
               stroke_width=3, stroke_fill=SHADOW)


# ---------------------------------------------------------------- isobars
def _interpolate(stations: Sequence[Tuple[float, float, float]],
                 gw: int, gh: int, w: float, h: float) -> List[List[float]]:
    """Inverse-distance-weighted pressure field over a gw x gh grid.

    Power 2 with a small epsilon: high enough that a town dominates its own
    neighbourhood, low enough that the field between towns is smooth rather
    than a set of bullseyes."""
    field: List[List[float]] = []
    for j in range(gh):
        row = []
        py = (j + 0.5) * h / gh
        for i in range(gw):
            px = (i + 0.5) * w / gw
            num = den = 0.0
            for sx, sy, val in stations:
                d2 = (px - sx) ** 2 + (py - sy) ** 2 + 1e-6
                wgt = 1.0 / (d2 ** 1.0)
                num += wgt * val
                den += wgt
            row.append(num / den if den else 0.0)
        field.append(row)
    return field


def draw_isobars(d, stations: Sequence[Tuple[float, float, float]], w: float, h: float,
                 font=None, interval: float = 4.0) -> None:
    """Contour the interpolated pressure field with marching squares.

    Each grid cell is tested edge by edge and any crossing of a contour level
    is drawn as a short segment. Segments are not chained into polylines —
    at this grid resolution they abut closely enough to read as continuous
    lines, and chaining them would be a lot of code for no visible gain."""
    if len(stations) < 3:
        return
    gw, gh = 46, 34
    field = _interpolate(stations, gw, gh, w, h)
    lo = min(min(r) for r in field)
    hi = max(max(r) for r in field)
    if hi - lo < 0.4:          # a flat field has no isobars worth drawing
        return
    cw, ch = w / gw, h / gh
    level = math.ceil(lo / interval) * interval
    while level <= hi:
        labelled = False
        for j in range(gh - 1):
            for i in range(gw - 1):
                a, b = field[j][i], field[j][i + 1]
                c, e = field[j + 1][i], field[j + 1][i + 1]
                x0, y0 = (i + 0.5) * cw, (j + 0.5) * ch
                pts = []
                if (a - level) * (b - level) < 0:
                    pts.append((x0 + cw * (level - a) / (b - a), y0))
                if (c - level) * (e - level) < 0:
                    pts.append((x0 + cw * (level - c) / (e - c), y0 + ch))
                if (a - level) * (c - level) < 0:
                    pts.append((x0, y0 + ch * (level - a) / (c - a)))
                if (b - level) * (e - level) < 0:
                    pts.append((x0 + cw, y0 + ch * (level - b) / (e - b)))
                if len(pts) >= 2:
                    d.line([pts[0], pts[1]], fill=ISOBAR, width=2)
                    if font is not None and not labelled and 3 < i < gw - 8 and j % 7 == 3:
                        d.text((pts[0][0] + 4, pts[0][1] - 16), f"{int(level)}",
                               font=font, fill=ISOBAR_LABEL,
                               stroke_width=3, stroke_fill=SHADOW)
                        labelled = True
        level += interval
