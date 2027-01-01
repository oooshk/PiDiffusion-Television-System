"""The newsreaders: newsroom/people/<who>.webp, which presenters.py puts at the desk. They are
made of light: dark glass, and glowing lines where a pen would draw them. Nobody real, and
neither a man nor a woman in particular. Run again when one is
changed; it takes a minute or two and every processor there is, so never on a Pi.

venv/bin/python scripts/draw_newsreaders.py [WHO ...], or --look FILE WHO MOUTH [head] [shut] for one still

A person is a shape made of distances (how far is this point from the nearest of them), and a
picture of one is what a ray from each pixel meets. Lengths are in half heads: the chin is at
-1, the top of the head near 1, and z is towards whoever is watching."""
from __future__ import annotations

import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from newsroom.presenters import HEAD, SHEET, TURNS, UNIT, WHOLE  # noqa: E402

OVER = 3                                    # drawn this much larger, and made small again
FAR = 16.0                                  # where the camera is
PEOPLE = {                                  # the colour of their lines, and how the hair is worn
    "a": ((112, 212, 255), 0), "b": ((255, 200, 120), 1), "c": ((150, 240, 210), 0), "d": ((255, 150, 176), 1)}


def _ell(x, y, z, c, r):
    a, b, d = (x - c[0]), (y - c[1]), (z - c[2])
    k0 = np.sqrt((a / r[0]) ** 2 + (b / r[1]) ** 2 + (d / r[2]) ** 2)
    k1 = np.sqrt((a / r[0] ** 2) ** 2 + (b / r[1] ** 2) ** 2 + (d / r[2] ** 2) ** 2)
    return k0 * (k0 - 1) / np.maximum(k1, 1e-9)


def _cap(x, y, z, a, b, ra, rb=None):
    """A rod from a to b, ra thick at one end and rb at the other."""
    a, b = np.array(a), np.array(b)
    ab = b - a
    h = np.clip(((x - a[0]) * ab[0] + (y - a[1]) * ab[1] + (z - a[2]) * ab[2]) / (ab @ ab), 0, 1)
    return np.sqrt((x - a[0] - ab[0] * h) ** 2 + (y - a[1] - ab[1] * h) ** 2 + (z - a[2] - ab[2] * h) ** 2) - (ra + ((rb if rb is not None else ra) - ra) * h)


def _join(a, b, k):
    h = np.maximum(k - np.abs(a - b), 0) / k
    return np.minimum(a, b) - h * h * k / 4


def _less(a, b, k):
    return -_join(-a, b, k)


SKIN, HAIR, EYE, JACKET, SHIRT, BROW, MOUTH, TEETH = range(8)
EYES = (0.285, 0.060, 0.590)


def _head(x, y, z, mouth, shut, wear):
    """[(distance, what of)] of a head facing us."""
    s = np.abs(x)
    open_ = (0.0, 0.35, 0.68, 1.0)[mouth]
    drop = 0.085 * open_
    d = _ell(x, y, z, (0, 0.22, -0.12), (0.71, 0.80, 0.86))
    d = _join(d, _ell(x, y + drop * 0.5, z, (0, -0.30, 0.10), (0.545, 0.68, 0.64)), 0.25)
    d = _join(d, _ell(x, y + drop, z, (0, -0.83, 0.43), (0.19, 0.15, 0.17)), 0.26)
    d = _join(d, _ell(s, y, z, (0.36, -0.20, 0.44), (0.20, 0.17, 0.22)), 0.20)
    d = _less(d, _ell(s, y, z, (0.290, 0.070, 0.88), (0.205, 0.140, 0.17)), 0.13)
    d = _join(d, _cap(s, y, z, (0.14, 0.235, 0.685), (0.40, 0.25, 0.555), 0.045, 0.035), 0.12)
    nose = _cap(x, y, z, (0, 0.13, 0.72), (0, -0.19, 0.875), 0.052, 0.070)
    nose = _join(nose, _ell(x, y, z, (0, -0.215, 0.895), (0.080, 0.070, 0.075)), 0.07)
    nose = _join(nose, _ell(s, y, z, (0.082, -0.245, 0.815), (0.052, 0.048, 0.07)), 0.05)
    d = _join(d, nose, 0.10)
    d = _less(d, _ell(s, y, z, (0.042, -0.292, 0.865), (0.022, 0.016, 0.03)), 0.02)
    # the lips, and what is between them
    bow = 0.018 * np.exp(-(x / 0.045) ** 2)
    d = _join(d, _ell(x, y + bow + 0.30 * x * x, z + 0.9 * x * x, (0, -0.478, 0.735), (0.185, 0.036, 0.062)), 0.045)
    d = _join(d, _ell(x, y + drop - 0.25 * x * x, z + 0.9 * x * x, (0, -0.558, 0.725), (0.160, 0.046, 0.068)), 0.05)
    slit = _ell(x, y + 0.30 * x * x * (1 - open_), z, (0, -0.515 - drop * 0.48, 0.80), (0.165 - 0.03 * open_, 0.0035 + 0.047 * open_, 0.16))
    d = _less(d, slit, 0.016)
    d = _join(d, _ell(s, y, z, (0.715, -0.02, -0.06), (0.065, 0.19, 0.12)), 0.05)
    out = [(d, SKIN)]
    if open_ > 0.5:
        out.append((_ell(x, y, z, (0, -0.497, 0.60), (0.135, 0.030, 0.10)), TEETH))
    # eyes, and the lids over them
    ex, ey, ez = s - EYES[0], y - EYES[1], z - EYES[2]
    ball = np.sqrt(ex ** 2 + ey ** 2 + ez ** 2) - 0.165
    out.append((ball, EYE))
    half = np.maximum(0.0, 1 - ((ex - 0.004) / 0.158) ** 2)
    top, low = (0.076 if not shut else -0.030) * half ** 0.62, (0.062 if not shut else 0.034) * half ** 0.8
    gap = np.maximum(ey - 0.10 * ex - top, -(ey - 0.10 * ex) - low)
    lid = np.maximum(np.sqrt(ex ** 2 + ey ** 2 + ez ** 2) - 0.183, -np.maximum(gap, -(ez + 0.02)))
    out.append((_join(lid, d, 0.035), SKIN))
    brow = np.minimum(_cap(s, y, z, (0.140, 0.322, 0.735), (0.290, 0.352, 0.685), 0.018, 0.022), _cap(s, y, z, (0.290, 0.352, 0.685), (0.440, 0.298, 0.550), 0.022, 0.008))
    # the hair: a cap of it, cut away from the face, and how it falls
    h = x if wear else -x                   # parted on one side or the other
    cap = _ell(x, y, z, (0, 0.28, -0.18), (0.755, 0.775, 0.885))
    cap = _less(cap, _ell(x, y, z, (0, -0.36, 0.72), (0.680, 0.890, 0.80)), 0.05)
    cap = _join(cap, _ell(x, y - 0.10 * np.sin(h * 2.2 + 0.5), z, (0.02, 0.86, 0.10), (0.60, 0.25, 0.62)), 0.16)
    cap = np.maximum(cap, -(y + 0.10 + 0.5 * np.maximum(0, -z - 0.1)) - 0.10)
    if not wear:                            # a bob to the jaw, swept across from a parting
        cap = _join(_ell(x, y, z, (0, 0.24, -0.17), (0.835, 0.855, 0.945)), _ell(s, y, z, (0.690, -0.30, -0.06), (0.165, 0.56, 0.37)), 0.22)
        cap = _join(cap, _ell(x, y, z, (0, -0.20, -0.50), (0.74, 0.72, 0.48)), 0.15)
        cap = -_join(-cap, y + 0.735 + 0.10 * np.maximum(0, 0.62 - s), 0.05)
        across = -0.60 * (x - 0.34) + 0.80 * (y - 0.76)         # under the sweep of it is the face
        cap = _less(cap, -_join(-_ell(x, y, z, (0.02, -0.30, 0.86), (0.640, 1.150, 0.80)), -across, 0.05), 0.04)
    lock = 0.0012 * np.sin(15 * (h + 0.55 * y) + 5 * np.sin(2.1 * z + y)) + 0.0006 * np.sin(47 * (h + 0.5 * y) + 6 * np.sin(2 * y) + 3 * z)
    out.append((np.maximum(brow, 0.045 - cap), BROW))          # not through a fringe
    out.append(((cap + lock) * 0.86, HAIR))
    return out


def _body(x, y, z):
    y = y - 0.20
    s = np.abs(x)
    d = _ell(x, y, z, (0, -3.15, -0.28), (1.10, 1.75, 0.62))
    d = _join(d, _cap(s, y, z, (0.25, -1.86, -0.30), (1.16, -2.14, -0.30), 0.27, 0.325), 0.42)
    arm = _cap(s, y, z, (1.24, -2.20, -0.30), (1.38, -3.70, -0.30), 0.315, 0.250)
    arm = _join(arm, _cap(s, y, z, (1.38, -3.70, -0.30), (0.60, -4.52, 0.86), 0.245, 0.160), 0.18)
    d = _join(d, arm, 0.14)
    opening = 0.39 * np.clip((y + 4.35) / 2.55, 0, 1) ** 0.75        # the V of the jacket
    lapel = np.clip((opening + 0.30 * np.clip((y + 4.0) / 1.5, 0, 1) - s) / 0.02, 0, 1) * np.clip((s - opening) / 0.02, 0, 1) * (z > -0.1)
    fold = 0.012 * np.sin(9 * y + 6 * s) * np.exp(-((s - 1.45) / 0.35) ** 2) * np.clip((-2.6 - y), 0, 1)
    coat = np.maximum(d - 0.035 * lapel - fold, -np.maximum(s - opening, -(z + 0.05)))
    under = _join(d + 0.055, _cap(x, y, z, (0, -1.42, -0.16), (0, -1.95, -0.24), 0.375, 0.47), 0.14)
    under = np.maximum(under, y + 1.40 + 0.28 * np.maximum(z + 0.16, -0.4) * 0.6)
    neck = _cap(x, y, z, (0, -0.60, -0.20), (0, -1.80, -0.26), 0.300, 0.350)
    hand = _ell(s, y, z, (0.40, -4.56, 1.06), (0.26, 0.10, 0.17))
    return [(coat * 0.9, JACKET), (under, SHIRT), (neck, SKIN), (hand, SKIN)]


def scene(p, mouth, shut, turn, wear, only_head=False):
    """(distance, what of) at each of the points `p`."""
    x, y, z = p[:, 0], p[:, 1], p[:, 2]
    c, s = np.cos(turn), np.sin(turn)
    hx, hz = x * c - z * s, x * s + z * c
    parts = _head(hx, y, hz, mouth, shut, wear)
    rest = _body(x, y, z)
    parts[0] = (_join(parts[0][0], rest[2][0], 0.16), SKIN)
    parts += [r for i, r in enumerate(rest) if i != 2]
    d, m = parts[0][0].copy(), np.zeros(len(x), np.int8)
    for e, w in parts[1:]:
        near = e < d
        d[near], m[near] = e[near], w
    return d, m


def _soft(d, wide, edge=0.006):
    """1 within `wide` of a line, by how far off it each point is."""
    return np.clip((wide - np.abs(d)) / edge + 0.5, 0, 1)


def _seen(p, v, m, d_of, turn, mouth, shut, wear):
    """(how much light falls on each point, how brightly it is drawn in line, what part of them it is,
    whether it is a pupil's highlight)"""
    e = 0.0022
    n = np.stack([d_of(p + np.eye(3)[i] * e)[0] - d_of(p - np.eye(3)[i] * e)[0] for i in range(3)], 1)
    n /= np.maximum(1e-9, np.linalg.norm(n, axis=1, keepdims=True))
    c, s = np.cos(turn), np.sin(turn)
    q = np.stack([p[:, 0] * c - p[:, 2] * s, p[:, 1], p[:, 0] * s + p[:, 2] * c], 1)
    x, y, z = np.abs(q[:, 0]), q[:, 1], q[:, 2]
    way = lambda *a: np.array(a, float) / np.linalg.norm(a)     # noqa: E731
    ao = np.ones(len(p))
    for h in (0.05, 0.13, 0.30, 0.60):
        ao -= np.clip(h - d_of(p + n * h)[0], 0, h) * (0.55 * 0.05 / h ** 0.85 * 6) * 0.45
    light = (0.55 * np.clip(n @ way(-0.55, 0.62, 0.80), 0, 1) + 0.25 * np.clip(0.5 + 0.5 * n[:, 1], 0, 1)) * np.clip(ao, 0.15, 1)
    light += 0.55 * (1 - np.clip(-(n * v).sum(1), 0, 1)) ** 2.5                       # glass is brightest at its edges
    face, line, part = (m == SKIN) & (z > 0.30) & (y > -1.05), np.zeros(len(p)), m.astype(np.int8).copy()
    open_ = (0.0, 0.35, 0.68, 1.0)[mouth]
    drop = 0.085 * open_
    # eyes
    ex, ey = x - EYES[0], y - EYES[1] - 0.10 * (x - EYES[0])
    half = np.maximum(0.0, 1 - ((ex - 0.004) / 0.166) ** 2)
    front = (z > 0.35) & ((m == SKIN) | (m == EYE))
    if shut:
        line = np.maximum(line, _soft(ey + 0.036 * half ** 0.8, 0.013) * (np.abs(ex) < 0.166) * front)
    else:
        line = np.maximum(line, _soft(ey - 0.080 * half ** 0.62, 0.015 + 0.009 * np.clip(ex / 0.13, 0, 1)) * (np.abs(ex) < 0.168) * front)
        line = np.maximum(line, 0.45 * _soft(ey + 0.066 * half ** 0.8, 0.006) * (np.abs(ex) < 0.14) * front)
    line = np.maximum(line, _soft(ey - 0.02 - 0.55 * (ex - 0.16), 0.012) * (ex > 0.145) * (ex < 0.205) * front)      # a lash, at the corner
    sx = q[:, 0] - np.sign(q[:, 0]) * EYES[0] + np.sign(q[:, 0]) * 0.006
    r, eye = np.hypot(sx, y - EYES[1] - 0.004), m == EYE
    iris = eye & (r < 0.090)
    part[iris] = 20
    part[iris & (r < 0.041)] = 21
    part[iris & (np.hypot(sx + 0.027, y - EYES[1] - 0.033) < 0.020)] = 22
    line = np.where(iris, 0, line) if not shut else line
    line[m == BROW] = 0.85
    # nose and mouth
    line = np.maximum(line, 0.75 * _soft(y + 0.300 - 3.2 * np.maximum(0, x - 0.030) ** 1.5, 0.009) * (x < 0.085) * face)
    if open_ == 0:
        line = np.maximum(line, _soft(y + 0.528 - 1.35 * x ** 2, 0.012) * np.clip((0.172 - x) / 0.03, 0, 1) * ((z > 0.3) & (m == SKIN)))
        line = np.maximum(line, 0.45 * _soft(y + 0.612 - 0.5 * x ** 2, 0.007) * (x < 0.055) * face)
    else:
        wide, mid = 0.168 - 0.022 * open_, -0.520 - drop * 0.42
        tall = (0.020 + 0.052 * open_) * np.maximum(0, 1 - (x / wide) ** 2) ** 0.7
        up = mid + tall * 0.55 + 0.9 * x ** 2
        low = mid - tall + 0.9 * x ** 2
        near = (z > 0.3) & (x < wide) & ((m == SKIN) | (m == TEETH))
        part[near & (y < up) & (y > low)] = 23
        line = np.where(near & (y < up) & (y > low), 0, line)
        line = np.maximum(line, near * np.maximum(_soft(y - up, 0.011), _soft(y - low, 0.011)))
        line = np.maximum(line, 0.45 * _soft(y + 0.625 + drop - 0.5 * x ** 2, 0.007) * (x < 0.050) * face)
    # hair, as it falls; and the jacket
    h = q[:, 0] if wear else -q[:, 0]
    fall = np.sin(8.5 * (h + 0.55 * y) + 3 * np.sin(1.7 * z + y))
    line = np.maximum(line, 0.34 * np.clip((fall - 0.955) / 0.02, 0, 1) * (m == HAIR))
    bx, by = np.abs(p[:, 0]), p[:, 1] - 0.20
    opening = 0.39 * np.clip((by + 4.35) / 2.55, 0, 1) ** 0.75
    lapel = opening + 0.30 * np.clip((by + 4.0) / 1.5, 0, 1)
    coat = (m == JACKET) & (p[:, 2] > -0.1)
    line = np.maximum(line, 0.65 * _soft(bx - lapel, 0.014) * coat * (by > -4.0) * (lapel - opening > 0.02))
    return light, line, part


def draw(who, mouth=0, shut=False, turn=0, box=WHOLE, unit=UNIT, over=OVER):
    """A picture of `box` (left, top, right, bottom, in half heads, y down), as RGBA."""
    from PIL import Image
    from PIL import ImageChops, ImageFilter
    (colour, wear), turn, k, pad = PEOPLE[who], np.radians(turn), unit * over, 0.16
    w, h = round((box[2] - box[0]) * unit) * over, round((box[3] - box[1]) * unit) * over
    q = round(pad * unit) * over                                # the glow of what is just outside it shows too
    w, h = w + 2 * q, h + 2 * q
    px, py = np.meshgrid(box[0] + (np.arange(w) - q + 0.5) / k, -(box[1] + (np.arange(h) - q + 0.5) / k))
    eye = np.array((0.0, -0.9, FAR))
    v = np.stack([px.ravel(), py.ravel(), np.zeros(w * h)], 1) - eye
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    d_of = lambda p: scene(p, mouth, shut, turn, wear)          # noqa: E731
    t, hit, live = np.full(w * h, FAR - 2.2), np.zeros(w * h, bool), np.arange(w * h)
    for _ in range(90):
        d, _m = d_of(eye + v[live] * t[live, None])
        t[live] += d * 0.85
        done = d < 0.0011
        hit[live[done]] = True
        live = live[~done & (t[live] < FAR + 2.5)]
        if not len(live):
            break
    light, line, part, deep = np.zeros(w * h), np.zeros(w * h), np.full(w * h, -1, np.int8), np.full(w * h, FAR + 4)
    i = np.nonzero(hit)[0]
    p = eye + v[i] * t[i, None]
    light[i], line[i], part[i] = _seen(p, v[i], d_of(p)[1], d_of, turn, mouth, shut, wear)
    deep[i] = t[i]
    light, line, part, deep = (a.reshape(h, w) for a in (light, line, part, deep))
    # an edge: where one thing ends and another begins, or something stands in front
    kind = np.select([part == -1, part == HAIR, part == SHIRT, part == JACKET], [0, 1, 2, 3], 4)
    edge = np.zeros((h, w), bool)
    for ax in (0, 1):
        a, b = (slice(1, None), slice(None, -1))
        one, two = ((a, slice(None)), (b, slice(None))) if ax == 0 else ((slice(None), a), (slice(None), b))
        edge[one] |= (kind[one] != kind[two]) | (np.abs(deep[one] - deep[two]) > np.where(kind[one] == 4, 0.26, 0.14))
    edge = Image.fromarray((edge * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(2 * max(1, round(0.011 * k)) + 1))
    line = ImageChops.lighter(edge, Image.fromarray((np.clip(line, 0, 1) * 255).astype(np.uint8)))
    size = (w // over, h // over)
    glass = np.zeros((h, w, 3))
    c = np.array(colour, float)
    glass[:] = np.array((7, 17, 40))
    glass += np.clip(light, 0, 1.3)[..., None] * (c * 0.20 + np.array((6, 16, 34)))
    for n, what in ((EYE, c * 0.30 + 40), (20, np.clip(c * 0.95, 0, 255)), (21, np.array((6, 14, 34.))), (22, np.array((255, 255, 255.))), (23, np.array((4, 10, 26.)))):
        glass[part == n] = what
    body = Image.fromarray(np.dstack([np.clip(glass, 0, 255), (part >= 0) * 240.]).astype(np.uint8), "RGBA").resize(size, Image.BOX)
    line = line.resize(size, Image.BOX)
    bright = tuple(int(x + (255 - x) * 0.30) for x in colour)
    out = Image.new("RGBA", size, tuple(colour) + (0,))
    for wide, much in ((0.085, 1.15), (0.030, 0.9)):            # the glow, round them and on them
        g = line.filter(ImageFilter.GaussianBlur(wide * unit)).point(lambda a, m=much: min(255, int(a * m)))
        out = Image.alpha_composite(out, Image.merge("RGBA", [Image.new("L", size, x) for x in colour] + [g.point(lambda a: a * 150 // 255)]))
    out = Image.alpha_composite(out, body)
    g = line.filter(ImageFilter.GaussianBlur(0.045 * unit)).point(lambda a: min(255, int(a * 0.55)))
    out = Image.alpha_composite(out, Image.merge("RGBA", [Image.new("L", size, x) for x in colour] + [ImageChops.multiply(g, body.getchannel("A"))]))
    out = Image.alpha_composite(out, Image.merge("RGBA", [Image.new("L", size, x) for x in bright] + [line]))
    q //= over
    return out.crop((q, q, size[0] - q, size[1] - q))


def _job(a):
    return a, draw(a[0], *a[1:4], box=a[4])


def main():
    import os
    args = sys.argv[1:]
    if args[:1] == ["--look"]:              # --look FILE WHO MOUTH [head] [shut]
        big = "head" in args
        draw(args[2], int(args[3]), "shut" in args, 0, HEAD if big else WHOLE, 150 if big else 100, 2).save(args[1])
        return
    from PIL import Image
    who = args or list(PEOPLE)
    jobs = [(w, 0, False, 0, WHOLE) for w in who] + [(w, m, s, t, HEAD) for w in who for (m, s, t) in SHEET]
    made = {}
    with ProcessPoolExecutor(min(20, os.cpu_count() or 1), initializer=os.nice, initargs=(10,)) as x:
        for a, im in x.map(_job, jobs):
            made[a] = im
    for w in who:
        whole = made[(w, 0, False, 0, WHOLE)]
        heads = [made[(w, m, s, t, HEAD)] for (m, s, t) in SHEET]
        hw, hh = heads[0].size
        sheet = Image.new("RGBA", (whole.width + hw * len(TURNS), max(whole.height, hh * (len(heads) // len(TURNS)))), (0, 0, 0, 0))
        sheet.paste(whole, (0, 0))
        for i, im in enumerate(heads):
            sheet.paste(im, (whole.width + hw * (i % len(TURNS)), hh * (i // len(TURNS))))
        sheet.save(ROOT / "newsroom" / "people" / f"{w}.webp", quality=93, method=6, exact=True)
        print(w, sheet.size)


if __name__ == "__main__":
    main()
