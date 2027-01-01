"""Whizzbang, for children's programmes: a computer game of 1985, flown by a raspberry.
It is drawn 320 dots by 180 and shown four times the size. Made up, and drawn entirely
by this file."""
from __future__ import annotations

import math
import random
from functools import lru_cache

from ..badge import OWN, _RAYS, strap
from ..channel_coast.art import H, KIND, W, ease, font, ramp, spaced

NAME = "WHIZZBANG"
FACE = "PressStart2P-Regular.ttf"
PALE, GOLD, SECOND, DARK = (255, 255, 255), (255, 224, 56), (240, 60, 84), (18, 22, 62)
BANDS = ((18, 22, 62), (32, 112, 224), (56, 184, 72), (255, 224, 56), (255, 140, 32), (240, 60, 84))
DOT, LW, LH = 4, W // 4, H // 4
_CLEAR = (0, 0, 0, 0)


def edge(y, t):
    """Blocks."""
    import numpy as np
    n = np.floor(y / 40)
    return 40 * (((n * 7 + np.floor(t * 10)) * 5) % 4).astype(np.float32)


def big(im):
    """Four times the size, every dot still square."""
    from PIL import Image
    return im.resize((im.width * DOT, im.height * DOT), Image.NEAREST)


@lru_cache(maxsize=512)
def dots(text: str, colour, shade=None, size: int = 8):
    """Lettering in the console's own characters, eight dots square."""
    from PIL import Image, ImageDraw
    f = font(size, FACE)
    im = Image.new("1", (max(1, round(f.getlength(text))) + 2, size + 2), 0)
    ImageDraw.Draw(im).text((0, 0), text, font=f, fill=1)
    out = Image.new("RGBA", (im.width + 1, im.height + 1), _CLEAR)
    if shade:
        out.paste(tuple(shade) + (255,), (1, 1), im)
    out.paste(tuple(colour) + (255,), (0, 0), im)
    return out


# ----------------------------------------------------------------- the rocket
_SHIP = """
......................KKKKKKK............
....KKKKK..........KKKRRRRRRRKKK.........
....KRRRRKK......KKWWWRRRRRRRRRRKK.......
....KKRRRRRKKKKKKWWWWWWWWWWWWWWRRRKK.....
.....KRRRRRRWWWWWWWWWWWKKKKKKWWWRRRRKK...
......KKRRRWWWWWWWWWWKKCCCCCCKKWWRRRRRK..
KKKKK..KKKWWWWWWWWWWKCCCGGGCCCCKWWRRRRRK.
KSSSSKKSSWWWWWWWWWWKCCGGGGGGGCCCKWRRRRRRK
KSSSSSSSSYYYYYYYYYYKCPPWKPPWKPCCKYRRRRRRR
KSSSSSSSSYYYYYYYYYYKCPPWKPPWKPCCKYRRRRRRR
KSSSSKKSSWWWWWWWWWWKCPPKPPPKPPCCKWRRRRRRK
KKKKK..KKKWWWWWWWWWWKCPPKKKPPCCKWWRRRRRK.
......KKRRRWWWWWWWWWWKKPPPPPPKKWWRRRRRK..
.....KRRRRRRWWWWWWWWWWWKKKKKKWWWRRRRKK...
....KKRRRRRKKKKKKWWWWWWWWWWWWWWRRRKK.....
....KRRRRKK......KKWWWRRRRRRRRRRKK.......
....KKKKK..........KKKRRRRRRRKKK.........
......................KKKKKKK............
""".strip().splitlines()
_INK = {"K": (18, 22, 62), "R": (240, 60, 84), "W": (250, 250, 255), "C": (120, 220, 255), "G": (56, 184, 72),
        "P": (214, 36, 96), "Y": (255, 224, 56), "S": (142, 150, 190)}
SHIP_W, SHIP_H = 41, 18
_TAIL_W = 17


@lru_cache(maxsize=32)
def ship(flame: int = 0, wink: bool = False):
    """The rocket with its pilot in the window, and one of four flames."""
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (_TAIL_W + SHIP_W, SHIP_H), _CLEAR)
    d, r = ImageDraw.Draw(im), random.Random(flame)
    for colour, long, half in (((240, 60, 84), 17, 5), ((255, 140, 32), 12, 4), ((255, 224, 56), 8, 3), ((255, 255, 255), 4, 2)):
        for y in range(-half, half + 1):
            n = max(1, round(long * (1 - (abs(y) / (half + 1)) ** 1.5) + r.randint(-3, 2)))
            d.line([_TAIL_W - n, 9 + y, _TAIL_W - 1, 9 + y], fill=colour + (255,))
    for y, row in enumerate(_SHIP):
        for x, ch in enumerate(row):
            if ch != ".":
                im.putpixel((_TAIL_W + x, y), _INK[ch] + (255,))
    if wink:
        for y, q in ((8, "P"), (9, "K")):
            for x in (27, 28):
                im.putpixel((_TAIL_W + x, y), _INK[q] + (255,))
    return im


@lru_cache(maxsize=16)
def pixel_star(turn: int = 0, r: int = 7):
    """PiDiffusion's star as the game has it: something to collect."""
    from PIL import Image, ImageDraw
    n, c = 2 * r + 3, r + 1
    im = Image.new("RGBA", (n, n), _CLEAR)
    d = ImageDraw.Draw(im)
    for ink, fat in ((DARK, 1), (None, 0)):                 # an outline first, to stand out from the sky
        for i in range(10):
            a, far = (i + turn / 4) * math.pi / 5, r if i % 2 == 0 else r * 0.75
            x, y = round(c + far * math.sin(a)), round(c - far * math.cos(a))
            for dx in range(-fat, fat + 1):
                for dy in range(-fat, fat + 1):
                    d.line([c + dx, c + dy, x + dx, y + dy], fill=(ink or tuple(min(255, v + 24) for v in _RAYS[i])) + (255,))
    q = max(1, r // 3)
    d.ellipse([c - q - 1, c - q - 1, c + q + 1, c + q + 1], fill=(255, 255, 255, 255))
    d.ellipse([c - q, c - q, c + q, c + q], fill=(214, 36, 96, 255))
    d.line([c - 1, c - q, c + 1, c - q], fill=(56, 184, 72, 255))
    return im


_ROCKET = ("...##", "..#o#", ".###.", "r##..", "yr...")
_ROCKET_INKS = {"#": (255, 255, 255), "o": (60, 170, 235), "r": (240, 62, 84), "y": (255, 200, 60)}


@lru_cache(maxsize=2)
def own_star():
    """Whizzbang's own version of the star (badge.OWN), in dots: what stands beside its line."""
    from PIL import Image, ImageDraw
    rays, middle, _sign = OWN["whizzbang"]
    im = Image.new("RGBA", (25, 25), _CLEAR)
    d = ImageDraw.Draw(im)
    for ink, fat in ((DARK, 1), (None, 0)):
        for i in range(10):
            a, far = i * math.pi / 5, 11 if i % 2 == 0 else 9
            x, y = round(12 + far * math.sin(a)), round(12 - far * math.cos(a))
            for dx in range(-fat, fat + 1):
                for dy in range(-fat, fat + 1):
                    d.line([12 + dx, 12 + dy, x + dx, y + dy], fill=(ink or rays[i % len(rays)]) + (255,))
    d.ellipse([6, 6, 18, 18], fill=(255, 236, 140, 255))
    d.ellipse([7, 7, 17, 17], fill=middle + (255,))
    for y, row in enumerate(_ROCKET):
        for x, dot in enumerate(row):
            if dot != ".":
                im.putpixel((10 + x, 10 + y), _ROCKET_INKS[dot] + (255,))
    return im


def put(c, im, x: float, y: float):
    """Laid on whole dots, its corner at (x, y), and cut off at the edges."""
    c.paste(im, (round(x), round(y)), im)


# ------------------------------------------------------------------ the world
def _mix(a, b, k: float):
    return tuple(int(u + (v - u) * k) for u, v in zip(a, b))


@lru_cache(maxsize=4)
def _hills(which: int):
    """A strip of the background as a mask, wide enough to go round."""
    from PIL import Image, ImageDraw
    im = Image.new("1", (LW * 2, LH), 0)
    d = ImageDraw.Draw(im)
    base, tall, long = ((128, 26, 80), (140, 16, 64))[which]
    for x in range(LW * 2):
        y = base - tall * abs(math.sin(x / long * math.pi / 2 + which)) ** (0.6 if which == 0 else 1.4)
        d.line([x, round(y / 2) * 2, x, LH], fill=1)
    return im


FLOOR = 156


def world(t: float, level: float = 1.0, speed: float = 22.0):
    """The land it comes home to, going by. `level`: 1 noon, 0 the middle of the night."""
    from PIL import Image, ImageDraw
    k = round(max(0.0, min(1.0, level)) * 6) / 6                # it had few colours, and changed them in steps
    im = Image.new("RGBA", (LW, LH), _mix((14, 14, 48), (74, 172, 252), k) + (255,))
    d = ImageDraw.Draw(im)
    for i, (y, c) in enumerate(((60, (110, 196, 255)), (90, (150, 216, 255)), (112, (196, 236, 255)))):
        d.rectangle([0, y, LW, LH], fill=_mix(((20, 20, 66), (30, 28, 88), (44, 38, 112))[i], c, k) + (255,))
        for x in range(0, LW, 2):                               # one shade into the next, by alternate dots
            d.point([x, y - 1], fill=_mix(((20, 20, 66), (30, 28, 88), (44, 38, 112))[i], c, k) + (255,))
    r = random.Random(4)
    for i in range(46):
        x, y = r.randrange(LW), r.randrange(100)
        if k < 0.7 and (int(t * 3) + i) % 7:
            d.point([x, y], fill=_mix((255, 255, 220), (74, 172, 252), k) + (255,))
    for i in range(5):                                          # clouds
        x, y, n = (r.randrange(LW + 80) - t * speed * (0.12 + 0.05 * i)) % (LW + 80) - 60, 12 + r.randrange(60), 7 + r.randrange(5)
        c = _mix((44, 44, 96), (255, 255, 255), k) + (255,)
        for bx, by, w, h in ((0, 5, 5, 5), (3, 2, 4, 8), (6, 0, 6, 10), (11, 3, 5, 7), (14, 5, 5, 5)):
            d.rectangle([round(x) + bx * n // 6, y + by, round(x) + (bx + w) * n // 6, y + by + h - 1], fill=c)
    for which, c, share in ((0, (64, 168, 120), 0.35), (1, (56, 184, 72), 0.6)):
        m, off = _hills(which), int(t * speed * share) % (80 if which == 0 else 64)
        im.paste(_mix((22, 32, 74), c, 0.12 + 0.88 * k) + (255,), (0, 0), m.crop((off, 0, off + LW, LH)))
    _floor(d, t, k, speed)
    return im


def _floor(d, t: float, k: float, speed: float, colours=((60, 200, 70), (30, 140, 56), (216, 124, 52), (150, 74, 34))):
    grass, under, brick, gap = (_mix((20, 24, 60), c, 0.18 + 0.82 * k) + (255,) for c in colours)
    d.rectangle([0, FLOOR, LW, LH], fill=brick)
    d.rectangle([0, FLOOR, LW, FLOOR + 3], fill=grass)
    d.line([0, FLOOR + 4, LW, FLOOR + 4], fill=under)
    off = int(t * speed)
    for x in range(-(off % 8), LW, 8):
        d.rectangle([x, FLOOR + 4, x + 3, FLOOR + 5], fill=under)
    for row in range(3):
        y = FLOOR + 6 + row * 8
        d.line([0, y + 7, LW, y + 7], fill=gap)
        for x in range(-((off + row * 8) % 16), LW, 16):
            d.line([x, y, x, y + 7], fill=gap)


def space(t: float, speed: float = 60.0):
    """Where it has been: stars going past at three speeds, and the moon."""
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (LW, LH), (10, 10, 34, 255))
    d, r = ImageDraw.Draw(im), random.Random(12)
    for i in range(90):
        x, y, z = r.randrange(LW), r.randrange(LH), i % 3
        x = (x - t * speed * (0.25 + 0.4 * z)) % LW
        d.line([round(x), y, round(x) + z, y], fill=((90, 90, 150), (160, 170, 220), (255, 255, 255))[z] + (255,))
    x = round(262 - t * 6)
    d.ellipse([x, 22, x + 38, 60], fill=(222, 222, 240, 255))
    d.ellipse([x + 5, 26, x + 38, 60], fill=(246, 246, 255, 255))
    for a, b, q in ((12, 34, 4), (24, 46, 5), (27, 30, 2), (12, 48, 2)):
        d.ellipse([x + a - q, b - q, x + a + q, b + q], fill=(196, 198, 224, 255))
    return im


def ground(t: float = 2.0, level: float = 1.0):
    return big(world(t, level))


def mark(size: float, cx: float, cy: float, k: float = 1.0, t: float = 0.0, glint=None, box=(W, H)):
    """The rocket, twice `size` high, flying in from the left as `k` goes to 1. Its
    pilot winks when a light would pass over another mark."""
    from PIL import Image
    im = Image.new("RGBA", box, _CLEAR)
    if k <= 0.01:
        return im
    s = ship(int(t * 12) % 4, glint is not None and 0.3 < glint < 0.7)
    u = 2 * size / SHIP_H
    if u >= 3:                              # dots stay dots, as long as there is room for them
        u = float(round(u - 0.2))
        s = s.resize((round(s.width * u), round(s.height * u)), Image.NEAREST)
    else:
        s = s.resize((s.width * 6, s.height * 6), Image.NEAREST).resize((max(1, round(s.width * u)), max(1, round(s.height * u))), Image.LANCZOS)
    e = min(1.0, k)
    x = cx + (EXTENT[0] + EXTENT[2]) / 2 * size - (1 - e) * (cx + size * 4) + max(0.0, k - 1) * size * 3
    y = cy - (abs(math.sin((1 - e) * 7)) * size * 0.9) * (1 - e) - (0 if k < 1 else round(math.sin(t * 5)) * size * 0.06)
    x, y = round(x - s.width / 2), round(y - s.height / 2)
    l, a = max(0, -x), max(0, -y)
    if l < s.width and a < s.height and x < box[0] and y < box[1]:
        im.alpha_composite(s.crop((l, a, s.width, s.height)), (x + l, y + a))
    return im


EXTENT = (-3.25, -1.06, 3.25, 1.06)

_SKY = ((255, 255, 255), (255, 244, 150), (255, 224, 56), (255, 176, 40), (255, 140, 32), (240, 96, 48), (240, 60, 84), (200, 36, 90))


@lru_cache(maxsize=128)
def letter(ch: str):
    """One letter of the title: eight dots, every row its own colour, a thick outline
    and a shadow. Twelve dots by thirteen."""
    from PIL import Image, ImageDraw
    m = Image.new("1", (8, 8), 0)
    ImageDraw.Draw(m).text((0, 0), ch, font=font(8, FACE), fill=1)
    im = Image.new("RGBA", (12, 13), _CLEAR)
    on = [(x, y) for y in range(8) for x in range(8) if m.getpixel((x, y))]
    for x, y in on:
        for dx in (0, 1, 2):
            for dy in (0, 1, 2, 3, 4):
                im.putpixel((x + 1 + dx - 0, y + dy), DARK + (255,))
    for x, y in on:
        im.putpixel((x + 2, y + 1), _SKY[y] + (255,))
    return im


def title(name: str):
    """The name, a letter at a time: (letter, where it goes), and how wide it all is."""
    out, x = [], 0
    for ch in name.upper():
        if ch != " ":
            out.append((letter(ch), x))
        x += 8 if ch != " " else 5
    return out, x + 4


def words(name: str, kind: str):
    from PIL import Image
    parts, wide = title(name)
    im = Image.new("RGBA", (wide, 13), _CLEAR)
    for s, x in parts:
        im.alpha_composite(s, (x, 0))
    im = im.crop(im.getbbox())
    im = im.resize((im.width * 12, im.height * 12), Image.NEAREST)
    if not kind:
        return im
    small = Image.new("RGBA", (8 * len(kind) + 4, 13), _CLEAR)
    line = dots(kind.upper(), PALE)
    for dx in (0, 1, 2):
        for dy in (0, 1, 2):
            put(small, dots(kind.upper(), DARK), dx, dy)
    put(small, line, 1, 1)
    small = small.crop(small.getbbox())
    star = own_star() if "PIDIFFUSION" in kind.upper() else None
    if star:
        both = Image.new("RGBA", (star.width + 3 + small.width, star.height), _CLEAR)
        both.alpha_composite(star, (0, 0))
        both.alpha_composite(small, (star.width + 3, (star.height - small.height) // 2))
        small = both
    small = small.resize((small.width * 4, small.height * 4), Image.NEAREST)
    wide = max(im.width, small.width)
    both = Image.new("RGBA", (wide, im.height + 24 + small.height), _CLEAR)
    both.alpha_composite(im, ((wide - im.width) // 2, 0))
    both.alpha_composite(small, ((wide - small.width) // 2, im.height + 24))
    return both


ON_MARK = (own_star, 0.12, -0.04, 0.22)                  # over its flame
