"""PDSN's picture: PDNN's globe in green, with an orange orbit and five stripes of speed."""
from __future__ import annotations

from functools import lru_cache

from .. import badge
from ..channel_coast.art import H, W, font, spaced
from ..pdnn import art as news

NAME, KIND = "PDSN", "A PIDIFFUSION STATION"
WHOLE = "PI DIFFUSION SPORTS NETWORK"               # under the letters, while they are its own
FACE, BOLD = news.FACE, news.BOLD
GREEN, ORANGE = news.GREEN, news.ORANGE
PALE, GOLD, SECOND, DARK = (236, 246, 240), (255, 190, 60), ORANGE, (3, 26, 16)
RED, BLUE = ORANGE, GREEN                           # by what PDNN calls them: the newsroom's pages ask for either station's
BANDS = (ORANGE, GOLD, PALE, (44, 186, 112), GREEN, (4, 56, 36))
STRIPES = ((0.0, 250), (0.30, 340), (0.60, 400), (0.90, 330), (1.20, 230))      # how far down, and how long, for a globe 330 across
edge, lettered = news.edge, news.lettered


@lru_cache(maxsize=24)
def _ground(level: float):
    return news.green(news._ground(level))


def ground(t: float = 2.0, level: float = 1.0):
    return _ground(round(max(0.0, min(1.0, level)), 2)).copy()


@lru_cache(maxsize=400)
def _globe(n: int, turn: float):
    return news.green(news.globe(n, turn))


def globe(n: int, turn: float = -8.0):
    """The globe n across, with its orbit passing behind it and in front."""
    return _globe(n, round(turn * 2) / 2).copy()


@lru_cache(maxsize=32)
def tone(colour):
    """A blue of the newsroom's pages, in green."""
    from PIL import Image
    return news.green(Image.new("RGBA", (1, 1), colour if len(colour) == 4 else colour + (255,))).getpixel((0, 0))[:len(colour)]


@lru_cache(maxsize=64)
def stripe(long: int, tall: int, colour=ORANGE, solid: bool = False):
    """A streak of speed, fading away behind."""
    import numpy as np
    from PIL import Image
    a = np.zeros((max(1, tall), max(1, long), 4), np.uint8)
    a[..., :3] = colour
    a[..., 3] = 255 if solid else (np.linspace(0, 1, max(1, long)) ** 1.6 * 225)[None, :]
    return Image.fromarray(a, "RGBA")


EXTENT = (-0.86, -0.60, 0.86, 0.60)                 # the globe and its orbit: the stripes may go further, if there is room


def mark(size: float, cx: float, cy: float, k: float = 1.0, t: float = 0.0, glint=None, box=(W, H)):
    """The globe `size` across, and its stripes, which catch it up as it arrives (k)."""
    from PIL import Image
    im, n = Image.new("RGBA", box, (0, 0, 0, 0)), max(4, round(size))
    near = max(0.05, 0.30 + 0.70 * k)
    for i, (down, long) in enumerate(STRIPES):
        s = stripe(min(round(long * n / 330), round(cx - 0.43 * n)), max(2, round(14 * n / 330)))
        _put(im, s, cx - 0.43 * n - s.width - (1 - min(1.0, k)) * n * (2 + i * 0.3), cy + (down - 0.60) * n * 0.50)
    g = globe(n, -8 - (1 - min(1.0, k)) * 200 + max(0.0, t - 3.4) * 9)
    if near != 1.0:
        g = g.resize((max(1, round(g.width * near)), max(1, round(g.height * near))), Image.LANCZOS)
    _put(im, g, cx - g.width / 2, cy - g.height / 2)
    return im


def _put(c, im, x, y):
    from ..pdnn.film import put
    put(c, im, x, y)


def slabs(tall: int, letters: str = NAME):
    return news.slabs(tall, letters, (GREEN, ORANGE))


@lru_cache(maxsize=32)
def big(text: str, size: int = 128):
    """A word leaning forward, with an orange rule and a pale one under it."""
    return news.green(news.big(text, size))


@lru_cache(maxsize=8)
def title(name: str = NAME, tall: int = 136):
    return slabs(tall, name.upper()) if lettered(name) else big(name.upper())


def words(name: str, kind: str):
    from PIL import Image
    rows = [title(name)]
    if name == NAME:
        rows.append(spaced(WHOLE, font(38, "TitilliumWeb-Bold.ttf"), PALE, 7))
    if kind:
        rows.append(badge.strap(spaced(kind.upper(), font(24, "TitilliumWeb-Bold.ttf"), GOLD, 5), kind, tall=2.0, of="pdsn"))
    rows, gap = [r.crop(r.getbbox()) for r in rows], 20
    im = Image.new("RGBA", (max(r.width for r in rows), sum(r.height for r in rows) + gap * (len(rows) - 1)), (0, 0, 0, 0))
    y = 0
    for r in rows:
        im.alpha_composite(r, ((im.width - r.width) // 2, y))
        y += r.height + gap
    return im


def _star():
    return lambda n: badge.star(n, 1.3, of="pdsn")


ON_MARK = (_star, 0.93, 0.80, 0.15)                     # by the end of its orbit, clear of the globe
