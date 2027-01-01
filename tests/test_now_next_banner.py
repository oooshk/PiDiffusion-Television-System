"""The Now & Next button: one programme now, one next, in a band that stays small.

On 25 December 2026 it named three programmes on Channel 4, in print that grew
with every line until they lay on top of each other and off the screen."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

import direct_playout
import producer

Engine = next(c for c in vars(direct_playout).values() if isinstance(c, type) and "_aston_bgra" in vars(c))
SW, SH = 1920, 1080
TWO = "15:25  The Crystal Maze Christmas Special\n16:20  The Golden Girls: Have Yourself a Very Little Christmas"


def picture(raw):
    return Image.frombytes("RGBA", (SW, SH), raw, "raw", "BGRA")


def rows_of(img, colour):
    """The runs of screen rows with print of this colour in them."""
    r, g, b, _a = img.crop((40, 0, SW, SH)).split()     # past the coloured edge
    near = [ch.point(lambda v, c=c: 255 if abs(v - c) < 12 else 0) for ch, c in zip((r, g, b), colour)]
    from PIL import ImageChops
    m = ImageChops.multiply(ImageChops.multiply(near[0], near[1]), near[2])
    have = [m.crop((0, y, m.width, y + 1)).getbbox() is not None for y in range(SH)]
    runs, start = [], None
    for y, h in enumerate(have + [False]):
        if h and start is None:
            start = y
        elif not h and start is not None:
            runs.append((start, y))
            start = None
    return runs


class Band(unittest.TestCase):
    def setUp(self):
        self.engine = Engine.__new__(Engine)
        # The station's own typeface is not in the repository.
        font = str(Path(direct_playout.__file__).parent / "fonts" / "FiraSans-Bold.ttf")
        self.assertTrue(Path(font).exists())
        p = mock.patch.object(Engine, "_ASTON_FONT", font)
        p.start()
        self.addCleanup(p.stop)

    def test_two_lines_are_small_apart_and_on_the_screen(self):
        img = picture(self.engine._aston_bgra(TWO, SW, SH, eyebrow="NOW & NEXT"))
        top = img.getbbox()[1]
        self.assertLess((SH - top) / SH, 0.18)
        heading, lines = rows_of(img, Engine._ASTON_AMBER), rows_of(img, Engine._ASTON_CREAM)
        self.assertEqual(len(lines), 2, "two separate lines of print")
        self.assertLess(heading[-1][1], lines[0][0], "the heading is clear of them")
        self.assertLess(lines[-1][1], SH - 8, "nothing falls off the bottom")

    def test_coming_up_next_is_modest_and_clear_of_the_edge(self):
        tall = {}
        for size in ("small", "", "large"):
            with mock.patch.object(Engine, "_graphics_config", lambda _s: {"coming_up_aston_size": size}):
                img = picture(self.engine._aston_bgra("Coronation Street", SW, SH))
            name = rows_of(img, Engine._ASTON_CREAM)
            tall[size] = name[0][1] - name[0][0]
            self.assertLess(name[-1][1], SH * 0.985, "room under it, for a set that crops the edge")
            if not size:
                self.assertLess((SH - img.getbbox()[1]) / SH, 0.125)
        self.assertLess(tall["small"], tall[""])
        self.assertLess(tall[""], 0.7 * tall["large"])


class Rows(unittest.TestCase):
    def press(self, cur, after):
        e = Engine.__new__(Engine)
        shown = {}
        slots = [{"type": "programme", "title": t, "time": at, "media": "x"} for t, at in after]
        with mock.patch.object(Engine, "_todays_slots_now_idx", lambda s: (slots, -1)), \
                mock.patch.object(Engine, "_current_programme_slot", lambda s, *_a: cur), \
                mock.patch.object(Engine, "_upcoming_programme_slots", lambda s, sl, i, n: sl[:n]), \
                mock.patch.object(Engine, "_flash_aston",
                                  lambda s, text, eyebrow, secs: shown.update(text=text, eyebrow=eyebrow) or True):
            return e.show_now_next_aston(), shown

    def test_one_now_and_one_next(self):
        got, shown = self.press({"title": "The Crystal Maze", "time": "15:25"},
                                [("The Golden Girls", "16:20"), ("The Queen", "16:45")])
        self.assertEqual([l.split("  ")[1] for l in shown["text"].split("\n")], ["The Crystal Maze", "The Golden Girls"])
        self.assertEqual(shown["eyebrow"], "NOW & NEXT")
        self.assertEqual((got["now"], got["next"]), ("The Crystal Maze", "The Golden Girls"))

    def test_nothing_on_or_nothing_after(self):
        got, shown = self.press(None, [("The Queen", "16:45")])
        self.assertEqual((shown["eyebrow"], got["now"], got["next"]), ("COMING UP NEXT", None, "The Queen"))
        got, shown = self.press({"title": "The Queen", "time": "16:45"}, [])
        self.assertEqual((shown["eyebrow"], got["now"], got["next"]), ("ON NOW", "The Queen", None))


class Design(unittest.TestCase):
    def test_a_channels_own_design_gets_the_right_heading(self):
        words = [{"type": "text", "text": "COMING UP NEXT"}, {"type": "text", "text": "{title}"}]
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "t.json"
            f.write_text(json.dumps([{"id": "a", "elements": words}]))
            with mock.patch.object(producer, "_registry_path", lambda: f), \
                    mock.patch.object(producer, "render_bgra", lambda bg, el, ctx, w, h: [e["text"] for e in el]):
                self.assertEqual(producer.render_aston_bgra("a", "x", 4, 3, eyebrow="NOW & NEXT"), ["NOW & NEXT", "{title}"])
                self.assertEqual(producer.render_aston_bgra("a", "x", 4, 3), ["COMING UP NEXT", "{title}"])


if __name__ == "__main__":
    unittest.main()
