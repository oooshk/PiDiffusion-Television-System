"""Coast's ident: a lighthouse at dusk. Its light comes out as six bands, blue and gold,
that swirl round it, come in over the sea and curl up into the two Cs."""
from __future__ import annotations

import math
from functools import lru_cache
from typing import Tuple

from .art import BLUES, BOX, DEEP, GOLDS, H, NIGHT, PALE, W, _THICK, _path, ease, ramp

_TURN = 4 * 60 / 154                        # a bar of the tune
HORIZON = 0.70 * H
_NEAR, _BY = (470, 640, 2.05), (118, 560, 1.0)  # the foot of the tower and its size: close to, and standing by
_LAMP = 232                                 # the light's height over the foot, at size 1


# ------------------------------------------------------------------ the tower
@lru_cache(maxsize=2)
def _tower(over: int = 4):
    """It and its rock, at size 2.05 and `over`/2 times as large again; its foot is at (300, 290)."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter
    k = over
    im = Image.new("RGBA", (600 * k // 2, 420 * k // 2), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    p = lambda x, y: ((300 + x) * k / 2, (290 + y) * k / 2)          # noqa: E731
    rock = [(-300, 130), (-300, 34), (-236, 18), (-190, 22), (-130, 4), (-82, 7), (-52, -4), (44, -4), (74, 8), (112, 12), (136, 30), (176, 38), (206, 62), (262, 72), (292, 96), (300, 130)]
    d.polygon([p(*q) for q in rock], fill=(7, 16, 40, 255))
    for a, b in ((1, 7), (7, 15)):
        d.line([p(*q) for q in rock[a:b]], fill=(52, 88, 142, 255), width=k)
    half = lambda y: 27 - 11 * (-y / 196) ** 0.8 if y < 0 else 27    # noqa: E731  (a little waisted)
    ys = list(range(0, -197, -4))
    body = Image.new("L", im.size, 0)
    ImageDraw.Draw(body).polygon([p(-half(y), y) for y in ys] + [p(half(y), y) for y in reversed(ys)], fill=255)
    coat = Image.new("RGBA", im.size, (236, 238, 240, 255))
    c = ImageDraw.Draw(coat)
    for top, foot in ((-52, -18), (-122, -88), (-188, -158)):
        c.rectangle([*p(-40, top), *p(40, foot)], fill=(28, 82, 176, 255))
    shade = Image.new("L", im.size, 0)                                # round: lit on the seaward side
    s = ImageDraw.Draw(shade)
    for i in range(60):
        x = -30 + i
        s.rectangle([*p(x, -200), *p(x + 1.2, 2)], fill=int(190 * (1 - i / 60) ** 1.4 + 70 * max(0, i - 48) / 12))
    coat = Image.composite(Image.new("RGBA", im.size, (8, 18, 52, 255)), coat, shade)
    im.paste(coat, (0, 0), body)
    for x, y in ((3, -36), (1, -106), (-1, -140)):
        d.rounded_rectangle([*p(x - 3, y - 7), *p(x + 3, y + 3)], 2 * k, fill=(255, 214, 120, 255))
    dark = (14, 28, 70, 255)
    d.rectangle([*p(-7, -18), *p(7, 0)], fill=dark)
    d.polygon([p(-16, -196), p(16, -196), p(25, -206), p(-25, -206)], fill=dark)
    d.rectangle([*p(-27, -210), *p(27, -206)], fill=(200, 210, 226, 255))
    for x in range(-26, 27, 7):
        d.line([p(x, -222), p(x, -208)], fill=(170, 186, 212, 255), width=k // 2)
    d.line([p(-27, -222), p(27, -222)], fill=(200, 210, 226, 255), width=k // 2)
    d.rectangle([*p(-14, -250), *p(14, -210)], fill=(255, 226, 140, 255))
    for x in (-14, -5, 5, 14):
        d.line([p(x, -250), p(x, -210)], fill=dark, width=k // 2 + 1)
    d.pieslice([*p(-19, -268), *p(19, -232)], 180, 360, fill=(28, 82, 176, 255))
    d.rectangle([*p(-20, -252), *p(20, -248)], fill=dark)
    d.line([p(0, -266), p(0, -280)], fill=dark, width=k)
    d.ellipse([*p(-3, -273), *p(3, -267)], fill=dark)
    return im


def _stand(t: float) -> Tuple[float, float, float]:
    """Where the tower is: close at first, and then away to the left to leave room."""
    k = ease(ramp(t, 0.5 * _TURN, 2.1 * _TURN))
    return tuple(a + (b - a) * k for a, b in zip(_NEAR, _BY))


def lamp(t: float) -> Tuple[float, float]:
    x, y, size = _stand(t)
    return x, y - _LAMP * size


def _put_tower(c, t: float) -> None:
    from PIL import Image
    x, y, size = _stand(t)
    im = _tower()
    k = size / 2
    im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    at = (round(x - 300 * 2 * k), round(y - 290 * 2 * k))
    layer = Image.new("RGBA", c.size, (0, 0, 0, 0))
    layer.paste(im, at)
    c.alpha_composite(layer)


# ------------------------------------------------------------------- the light
def _rays(c, t: float, much: float):
    """Its two beams, turning once in two bars: across the sky, and then straight at you."""
    import numpy as np
    from PIL import Image
    q = 4
    lx, ly = (v / q for v in lamp(t))
    size = _stand(t)[2]
    y, x = np.mgrid[0:H // q, 0:W // q].astype(np.float32)
    dx, dy = x - lx, y - ly
    turn = math.pi * (t - 0.25 * _TURN) / _TURN
    out = np.zeros((H // q, W // q, 3), np.float32)
    for side, tint in ((1, (255, 226, 160)), (-1, (150, 206, 255))):
        across, toward = side * math.cos(turn), side * math.sin(turn)
        way = 1 if across > 0 else -1
        r = np.maximum(0.0, dx * way)
        reach = 20 + 320 * abs(across)
        wide = 1.5 * size + r * (0.045 + 0.10 * max(0.0, toward))
        beam = np.exp(-((dy + r * 0.05) / wide) ** 2) * np.exp(-r / reach) * (r > 0) * (0.35 + 0.65 * abs(across)) * (1.0 if toward > -0.3 else 0.6)
        out += beam[..., None] * np.array(tint, np.float32) * 0.85
        if toward > 0.55:                                            # it looks at you
            f = ((toward - 0.55) / 0.45) ** 2
            far = np.hypot(dx, dy)
            out += ((np.exp(-(far / (13 * size)) ** 1.1) + 0.5 * np.exp(-np.abs(dy) / (1.2 * size)) * np.exp(-np.abs(dx) / (70 * size))) * f)[..., None] * np.array(tint, np.float32)
    far = np.hypot(dx, dy)
    out += np.exp(-far / (5.5 * size))[..., None] * np.array((255, 220, 150), np.float32) * 0.9
    glow = Image.fromarray(np.clip(out * much, 0, 255).astype(np.uint8)).resize((W, H), Image.BICUBIC)
    return _screen(c, glow)


def _screen(c, light):
    from PIL import Image, ImageChops
    return ImageChops.screen(c.convert("RGB"), light).convert("RGBA")


# ------------------------------------------------------------------- the bands
@lru_cache(maxsize=8)
def _way(n: int, size: float, cx: float, cy: float):
    """The way band `n` goes, in pixels: round and round, out over the sea, and into its C.
    Points, the distance along them, how near each is (0 behind, 1 in front), where it
    stops being a stream from the lamp, and where its far end comes to rest."""
    import numpy as np
    gold, j = n >= 3, n % 3
    p, dist, stop = _path(gold, j)
    mark = np.stack([(p[:, 0] - (BOX[0] + BOX[2]) / 2) * size + cx, (p[:, 1] - (BOX[1] + BOX[3]) / 2) * size + cy], 1)
    k = int(np.searchsorted(dist, stop))
    end = mark[k]
    turns = 1.5 if gold else 2.0
    u = np.linspace(0, 1, 900)
    a = math.pi / 2 - 2 * math.pi * turns * (1 - u) ** 0.92
    wide = np.interp(u, (0, 0.10, 0.45, 0.72, 1), (0, 110, 400, 470, 300)) + np.interp(u, (0, 0.3, 1), (0, 1, 0)) * 34 * (1 - j)
    box = np.ones(61) / 61
    wide = np.convolve(np.pad(wide, 30, mode="edge"), box, "valid")
    wide[:40] *= np.linspace(0, 1, 40)
    flat = np.interp(u, (0, 0.5, 1), (0.30, 0.40, 0.34))
    slide = u * u * (3 - 2 * u)
    mid_x = np.interp(slide, (0, 0.55, 1), (0, 0.45, 1))
    # From the lamp (nought here: it moves, see _points) to where the band goes in.
    return {"u": u, "a": a, "wide": wide, "flat": flat, "slide": mid_x, "end": end, "mark": mark[k:], "rest": dist[k], "dist": dist[k:] - dist[k]}


def _points(n: int, t: float, size: float, cx: float, cy: float):
    import numpy as np
    w = _way(n, size, cx, cy)
    lx, ly = lamp(t)
    ex, ey = w["end"][0], w["end"][1] - w["wide"][-1] * w["flat"][-1]
    x = lx + (ex - lx) * w["slide"] + w["wide"] * np.cos(w["a"])
    y = ly + (ey - ly) * w["slide"] + w["wide"] * w["flat"] * np.sin(w["a"])
    near = 0.5 + 0.5 * np.sin(w["a"])
    near = near + (1 - near) * np.clip((w["u"] - 0.88) / 0.12, 0, 1)
    pts = np.concatenate([np.stack([x, y], 1), w["mark"][1:]])
    near = np.concatenate([near, np.ones(len(w["mark"]) - 1)])
    d = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(pts, axis=0).T))])
    return pts, d, near, d[len(x) - 1]


def bands(t: float, begin: float, lands: float, size: float, cx: float, cy: float, swell: float = 0.0):
    """The six of them on their way, as (behind the tower, in front of it)."""
    import numpy as np
    from PIL import Image, ImageDraw
    over = 2
    back, front = (Image.new("RGBA", (W * over, H * over), (0, 0, 0, 0)) for _ in range(2))
    db, df = ImageDraw.Draw(back), ImageDraw.Draw(front)
    for n in range(6):
        gold, j = n >= 3, n % 3
        pts, d, near, joins = _points(n, t, size, cx, cy)
        late = 0.10 * j + (0.12 if gold else 0.0)
        k = ramp(t, begin + late, lands - 0.10 * (2 - j) + (0.0 if gold else -0.12))
        head = d[-1] * (k ** 1.12 * (1 - 0.25 * k) / 0.75 if k < 1 else 1.0)
        tail = joins * ease(ramp(t, begin + 0.9 + late, lands + 0.35))
        if head - tail < 4:
            continue
        m = max(60, int((head - tail) / 7))
        s = np.linspace(tail, head, m)
        x, y, z = (np.interp(s, d, v) for v in (pts[:, 0], pts[:, 1], near))
        # On the swell it moves as the mark itself does (art.stripes).
        ux = (x - cx) / size + (BOX[0] + BOX[2]) / 2
        onsea = np.clip((s - joins + 260) / 260, 0, 1)
        y = y + onsea * np.clip((ux - (2.0 if gold else 0.0)) / 3.0, 0, 1) * (0.045 + 0.30 * swell) * size * np.sin(ux * 1.5 - t * 3.4 + 0.25 * j + (0.5 if gold else 0))
        dx, dy = np.gradient(x), np.gradient(y)
        ln = np.maximum(np.hypot(dx, dy), 1e-6)
        fresh = np.clip(s / 520, 0, 1) ** 0.8                          # thin where it leaves the lamp
        half = _THICK * size / 2 * (0.42 + 0.75 * z - 0.17 * np.clip((s - joins + 200) / 200, 0, 1)) * (0.10 + 0.90 * fresh)
        half = half * np.clip((head - s) / (0.8 * size), 0, 1) ** 0.75
        if tail > 1:
            half = half * np.clip((s - tail) / (2.1 * size), 0, 1) ** 0.7
        L = np.stack([x - dy / ln * half, y + dx / ln * half], 1) * over
        R = np.stack([x + dy / ln * half, y - dx / ln * half], 1) * over
        base = np.array((GOLDS if gold else BLUES)[j], np.float32)
        for i in range(0, m - 1, 3):
            e = min(m - 1, i + 4)
            up = float(-dy[i] / ln[i]) * 0.10
            hot = 0.45 * math.exp(-s[i] / 260)                          # whiter by the lamp
            c = base * (0.62 + 0.28 * z[i] + 0.10 * onsea[i] + up)
            c = c + (255 - c) * hot
            draw = db if z[i] < 0.5 and s[i] < joins - 60 else df
            draw.polygon([tuple(v) for v in L[i:e + 1]] + [tuple(v) for v in R[i:e + 1][::-1]], fill=tuple(int(max(0, min(255, v))) for v in c) + (255,))
    return tuple(im.resize((W, H), Image.LANCZOS) for im in (back, front))


def _shining(c, im, much: float):
    """A band, and the light it throws round it."""
    from PIL import Image, ImageFilter
    if much > 0.02:
        small = Image.new("RGB", (W // 4, H // 4), (0, 0, 0))
        less = im.resize((W // 4, H // 4), Image.BILINEAR)
        small.paste(less.convert("RGB"), (0, 0), less.getchannel("A"))
        glow = small.filter(ImageFilter.GaussianBlur(7)).point(lambda v: int(min(255, v * 1.15 * much))).resize((W, H), Image.BICUBIC)
        c = _screen(c, glow)
    c.alpha_composite(im)
    return c


def scene(c, t: float, begin: float, lands: float, size: float, cx: float, cy: float, mark, k: float):
    """All of it over the sea `c`. `mark` is the finished Cs, which take over from the bands
    once they have landed: `k` is how far they have."""
    from PIL import Image
    swell = 1 - ease(ramp(t, lands - 1.0, lands + 0.9))
    c = _rays(c, t, 1.0 - 0.45 * ease(ramp(t, lands - 0.6, lands + 0.4)))
    lit = 1 - 0.75 * ease(ramp(t, lands - 0.5, lands + 0.6))
    if k >= 1:
        _put_tower(c, t)
        return _shining(c, mark, lit)
    back, front = bands(t, begin, lands, size, cx, cy, swell)
    c = _shining(c, back, lit)
    _put_tower(c, t)
    return _shining(c, front if mark is None else Image.blend(front, mark, k), lit)
