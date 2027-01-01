"""PiDiffusion's star, for the ready-made brands to wear: ten long rays and ten short
in the colours of the rainbow, with a raspberry in the middle.

Every station has a star of its own (OWN): the same shape, in the station's colours,
with its own sign where the raspberry is. So they can be told apart at a glance
and still belong together."""
from __future__ import annotations

import math
from functools import lru_cache

_RAYS = ((232, 140, 62), (226, 74, 66), (232, 82, 140), (206, 66, 178), (146, 98, 214),
         (74, 122, 224), (62, 160, 196), (52, 186, 150), (112, 176, 84), (222, 176, 62))

# station -> the colours its rays go through, its middle, and the sign on it.
OWN = {
    "coast": (((40, 122, 226), (92, 208, 240), (250, 186, 62), (244, 142, 34)), (16, 58, 128), "wave"),
    "whizzbang": (((240, 62, 84), (255, 148, 40), (255, 216, 54), (84, 206, 246)), (24, 24, 74), "rocket"),
    "matinee": (((226, 172, 74), (176, 34, 42), (246, 214, 140), (134, 20, 34)), (84, 14, 24), "reel"),
    "limelight": (((132, 208, 44), (236, 246, 150), (62, 150, 44), (255, 176, 58)), (16, 60, 30), "bow"),
    "nightwave": (((248, 74, 156), (150, 74, 224), (70, 226, 242), (255, 150, 104)), (40, 20, 88), "moon"),
    "pdnn": (((226, 40, 52), (255, 206, 84), (70, 150, 240), (236, 244, 255)), (12, 26, 84), "globe"),
    "pdsn": (((246, 138, 20), (255, 206, 84), (44, 186, 112), (236, 250, 240)), (6, 62, 38), "ball"),
}


def _sign(d, what: str, c: float, r: float) -> None:
    """A station's sign, in a circle of radius r about (c, c). Few and large shapes:
    it is often no more than twenty pixels across."""
    def at(*xy):
        return [(c + x * r, c + y * r) for x, y in xy]

    def disc(x, y, q, colour):
        d.ellipse([c + (x - q) * r, c + (y - q) * r, c + (x + q) * r, c + (y + q) * r], fill=colour)
    white = (255, 255, 255, 255)
    if what == "wave":
        disc(0.30, -0.30, 0.34, (255, 200, 70, 255))
        crest = [(-0.92 + i * 0.0368, 0.18 - 0.20 * math.sin(i / 50 * math.tau * 1.5)) for i in range(51)]
        for drop, colour in ((0.0, white), (0.34, (92, 208, 240, 255))):
            d.polygon(at(*[(x, y + drop) for x, y in crest], *[(x, y + drop + 0.22) for x, y in reversed(crest)]), fill=colour)
    elif what == "rocket":
        def tilted(*xy):                                    # going up to the right
            return at(*[((x - y) * 0.707, (x + y) * 0.707) for x, y in xy])
        d.polygon(tilted((-0.26, 0.46), (0.0, 1.0), (0.26, 0.46)), fill=(255, 176, 40, 255))
        d.polygon(tilted((-0.24, 0.0), (-0.56, 0.52), (0.56, 0.52), (0.24, 0.0)), fill=(240, 62, 84, 255))
        d.polygon(tilted((0.0, -0.92), (0.22, -0.60), (0.31, -0.20), (0.29, 0.48), (-0.29, 0.48), (-0.31, -0.20), (-0.22, -0.60)), fill=white)
        disc(0.17, -0.17, 0.17, (60, 170, 235, 255))
    elif what == "reel":
        disc(0, 0, 0.88, (240, 190, 92, 255))
        for i in range(5):
            a = i * math.tau / 5
            disc(0.52 * math.sin(a), -0.52 * math.cos(a), 0.225, (84, 14, 24, 255))
        disc(0, 0, 0.13, (84, 14, 24, 255))
    elif what == "bow":
        for side in (-1, 1):
            d.polygon(at((0, -0.12), (side * 0.86, -0.56), (side * 0.80, 0.0), (side * 0.86, 0.56), (0, 0.12)), fill=(164, 230, 62, 255))
        disc(0, 0, 0.24, white)
    elif what == "ball":
        disc(0, 0, 0.86, white)
        ink = (10, 40, 28, 255)
        star = [(0.34 * math.sin(i * math.tau / 5), -0.34 * math.cos(i * math.tau / 5)) for i in range(5)]
        d.polygon(at(*star), fill=ink)
        for x, y in star:
            d.line(at((x, y), (x * 2.4, y * 2.4)), fill=ink, width=max(1, round(r * 0.12)))
    elif what == "moon":
        disc(-0.06, 0, 0.74, (255, 226, 130, 255))
        disc(0.30, -0.14, 0.62, OWN["nightwave"][1] + (255,))
        disc(0.46, -0.30, 0.12, white)
        disc(0.30, 0.22, 0.08, (70, 226, 242, 255))
    elif what == "globe":
        q, wide = 0.8 * r, max(1, round(r * 0.13))
        for narrow in (1.0, 0.42):
            d.ellipse([c - q * narrow, c - q, c + q * narrow, c + q], outline=white, width=wide)
        d.line([c - q, c, c + q, c], fill=white, width=wide)


@lru_cache(maxsize=32)
def star(tall: int, bold: float = 1.0, ink=None, of: str = ""):
    """The star, `tall` pixels high, on nothing. `bold`: fatter rays, for when it is
    small. `ink`: all its rays in one colour. `of`: a station's own (OWN)."""
    from PIL import Image, ImageDraw
    over = 4
    n = tall * over
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c, r = n / 2, n / 2 - 1
    rays, middle, sign = OWN.get(of) or (_RAYS, None, "")
    hub = r * ((0.36 if bold <= 1 else 0.46) if sign else 0.27 if bold <= 1 else 0.36)

    def ray(a: float, far: float, wide: float, colour):
        tip = (c + far * math.sin(a), c - far * math.cos(a))
        for side, k in ((-1, 0.72), (1, 1.18)):
            b = a + side * wide
            d.polygon([(c, c), (c + hub * 1.05 * math.sin(b), c - hub * 1.05 * math.cos(b)), tip],
                      fill=tuple(min(255, int(v * k + (26 if side > 0 else 0))) for v in colour) + (255,))
    for i in range(10):
        ray((i + 0.5) * math.pi / 5, r * 0.68, 0.17 * bold, ink or rays[(i + bool(sign)) % len(rays)])
    for i in range(10):
        ray(i * math.pi / 5, r, 0.20 * bold, ink or rays[i % len(rays)])
    d.ellipse([c - hub, c - hub, c + hub, c + hub], fill=(255, 255, 255, 255))
    q = hub * 0.88
    if sign:
        d.ellipse([c - q, c - q, c + q, c + q], fill=middle + (255,))
        _sign(d, sign, c, q * 0.94)
        return im.resize((tall, tall), Image.LANCZOS)
    d.ellipse([c - q, c - q, c + q, c + q], fill=(196, 208, 244, 255))
    s = hub * 0.70                                          # the raspberry
    bead = s * 0.30
    for row, count in enumerate((4, 5, 4, 3, 2)):
        for j in range(count):
            x, y = c + (j - (count - 1) / 2) * s * 0.40, c - s * 0.28 + row * s * 0.31
            d.ellipse([x - bead, y - bead, x + bead, y + bead], fill=(158, 18, 62, 255))
            d.ellipse([x - bead * 0.72, y - bead * 0.82, x + bead * 0.62, y + bead * 0.52], fill=(214, 40, 88, 255))
    for a in (-1.1, -0.55, 0, 0.55, 1.1):
        x, y = c + s * 0.85 * math.sin(a), c - s * 0.36 - s * 0.62 * math.cos(a)
        d.polygon([(c - s * 0.20, c - s * 0.40), (x, y), (c + s * 0.20, c - s * 0.40)], fill=(70, 176, 58, 255))
    return im.resize((tall, tall), Image.LANCZOS)


def beside(line, tall: float = 2.1, gap: float = 0.45, bold: float = 1.5, of: str = ""):
    """A line of lettering with the star in front of it, `tall` times its height."""
    from PIL import Image
    s = star(max(8, round(line.height * tall)), bold, of=of)
    space = round(line.height * gap)
    im = Image.new("RGBA", (s.width + space + line.width, s.height), (0, 0, 0, 0))
    im.alpha_composite(s, (0, 0))
    im.alpha_composite(line, (s.width + space, (s.height - line.height) // 2))
    return im


def strap(line, kind: str, **how):
    """`line` with the star if it says whose station this is, and as it was if not."""
    return beside(line, **how) if "PIDIFFUSION" in kind.upper() else line
