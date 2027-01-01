"""The on-screen logo: when it shows, how strongly, and that it goes when told.

Asked for 2026-12-24: a logo that is there for the first minute of a programme
and then goes, or stays faintly, as well as the one that is always up. Found on
the way: the strength setting had never done anything, because mpv was handed
colours that were not multiplied by their alpha.
"""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image  # noqa: E402

import direct_playout as dp  # noqa: E402


class FakeMpv:
    def __init__(self):
        self.calls = []

    def command(self, *a):
        self.calls.append(a)

    def get(self, name):
        return {"osd-width": 1920, "osd-height": 1080}.get(name)


class Logo(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.gc = {"dog_mode": "image", "dog_image": self.image(), "dog_opacity": 1.0}
        p = self.p = object.__new__(dp.DirectPlayout)
        p.mpv = FakeMpv()
        p._stop = threading.Event()
        p._hold_files = None
        p._graphics_config = lambda: self.gc
        p._restore_mute_osd = lambda: None
        self.drawn = []          # the pixels behind each overlay-add, in order

        def staged(path, data):
            self.drawn.append(data)
            return path
        p._overlay_bytes = staged
        p._DOG_FADE_SECS = 0.02
        self.addCleanup(p._clear_dog)

    def image(self, frames=1, colour=(255, 255, 255, 255)):
        path = str(Path(self.dir.name) / f"logo{frames}{colour[3]}.{'png' if frames == 1 else 'gif'}")
        ims = [Image.new("RGBA", (40, 20), colour if i % 2 == 0 else (200, 0, 0, 255)) for i in range(frames)]
        ims[0].save(path, **({} if frames == 1 else dict(save_all=True, append_images=ims[1:], duration=20, loop=0)))
        return path

    def test_a_logo_drawn_once_is_ready_the_next_time(self):
        """Going back to a channel: 31 frames of TVS's were drawn again each time."""
        one, two = self.gc, {**self.gc, "dog_image": self.image(3)}
        first = self.p._prepare_dog_frames(one, 1920, 1080)
        other = self.p._prepare_dog_frames(two, 1920, 1080)
        self.assertIs(self.p._prepare_dog_frames(one, 1920, 1080), first)
        self.assertIs(self.p._prepare_dog_frames(two, 1920, 1080), other)
        self.assertEqual(len(other[4]), 3)

    def on(self):
        """Is the logo up, going by the last thing mpv was told?"""
        last = [c for c in self.p.mpv.calls if c[0] in ("overlay-add", "overlay-remove")]
        return bool(last) and last[-1][0] == "overlay-add"

    def strength(self):
        return self.drawn[-1][3]

    def minute_over(self):
        self.p._dog_minute_over(self.p._dog_gen)

    # -- strength ----------------------------------------------------------
    def test_colours_are_weakened_with_the_logo(self):
        self.gc["dog_opacity"] = 0.4
        self.p._set_dog()
        self.assertAlmostEqual(self.drawn[-1][3], 102, delta=2)       # alpha
        self.assertAlmostEqual(self.drawn[-1][0], 102, delta=2)       # white, scaled to match

    def test_a_see_through_corner_adds_nothing_to_the_picture(self):
        self.gc["dog_image"] = self.image(colour=(255, 255, 255, 0))
        self.p._set_dog()
        self.assertEqual(set(self.drawn[-1]), {0})

    def test_text_logo_keeps_its_old_look_and_follows_the_slider(self):
        self.gc.update(dog_mode="text", channel_short="ETV", dog_opacity=0.85)
        self.assertIn("&H45&", self.p._dog_ass(self.gc))
        self.gc["dog_opacity"] = 0.3
        self.assertNotIn("&H45&", self.p._dog_ass(self.gc))

    def test_bad_settings_fall_back(self):
        self.gc.update(dog_opacity="lots", dog_show="sometimes")
        self.p._set_dog()
        self.assertTrue(self.on())

    # -- settings changed while it is up -------------------------------------
    def test_a_new_strength_shows_at_once_and_its_minute_starts_again(self):
        self.gc.update(dog_show="first_faint", dog_faint_opacity=0.5, dog_opacity=0.3)
        self.p._set_dog(programme=True)
        self.minute_over()
        self.gc["dog_opacity"] = 1.0
        self.p.logo_changed()
        self.assertEqual(self.strength(), 255)
        self.gc["dog_faint_opacity"] = 0.8
        self.p.logo_changed()
        self.minute_over()
        self.assertAlmostEqual(self.strength(), 204, delta=3)

    def test_a_change_during_an_advert_or_off_air_puts_nothing_up(self):
        self.gc["dog_show"] = "first"
        self.p.logo_changed()
        self.assertEqual(self.p.mpv.calls, [])
        self.p._set_dog()                       # an advert
        self.p.logo_changed()
        self.assertFalse(self.on())
        self.gc["dog_show"] = "always"
        self.p._set_dog(programme=True)
        self.p._clear_dog()
        self.p.logo_changed()
        self.assertFalse(self.on())

    # -- on a curved set ------------------------------------------------------
    def curved(self, ml):
        from unittest import mock
        import picture_look as pl
        for m in (mock.patch.object(pl, "load", lambda n=None: pl.tidy({"curve": 50})),):
            m.start()
            self.addCleanup(m.stop)
        self.dims = {"ml": ml, "mr": ml, "mt": 0, "mb": 0}
        self.p.mpv.get = lambda n: {"osd-width": 1920, "osd-height": 1080, "osd-dimensions": self.dims}.get(n)

    def place(self):
        return [c for c in self.p.mpv.calls if c[0] == "overlay-add"][-1][2]

    def test_it_stands_inside_a_curved_picture_and_moves_when_the_shape_does(self):
        self.gc["dog_position"] = "top-left"
        self.curved(0)
        self.p._set_dog(programme=True)
        self.assertLess(self.place(), 100)
        self.dims.update(ml=240, mr=240)        # the 4:3 file's shape is known a moment later
        n = len(self.p.mpv.calls)
        self.p._dog_follow(self.p._dog_gen, 1)
        self.assertGreater(self.place(), 240)
        n = len(self.p.mpv.calls)
        self.p._dog_follow(self.p._dog_gen, 1)
        self.p._dog_follow(self.p._dog_gen - 1, 1)
        self.assertEqual(len(self.p.mpv.calls), n)

    # -- when --------------------------------------------------------------
    def test_all_the_time_is_what_you_get_until_you_choose(self):
        self.p._set_dog()                       # an advert, an ident
        self.assertTrue(self.on())
        self.p._set_dog(programme=True)
        self.assertTrue(self.on())
        self.assertFalse([t for t in threading.enumerate() if t.name == "dog-minute"])

    def test_first_minute_then_gone(self):
        self.gc["dog_show"] = "first"
        self.p._set_dog(programme=True)
        self.assertTrue(self.on())
        self.minute_over()
        self.assertFalse(self.on())

    def test_first_minute_then_faint(self):
        self.gc.update(dog_show="first_faint", dog_faint_opacity=0.2)
        self.p._set_dog(programme=True)
        self.assertEqual(self.strength(), 255)
        self.minute_over()
        self.assertTrue(self.on())
        self.assertAlmostEqual(self.strength(), 51, delta=2)

    def test_back_to_full_when_the_programme_returns(self):
        self.gc["dog_show"] = "first_faint"
        self.p._set_dog(programme=True)
        self.minute_over()
        self.p._set_dog()                       # the break
        self.assertFalse(self.on())
        self.p._set_dog(programme=True)
        self.assertEqual(self.strength(), 255)

    def test_the_timer_really_runs(self):
        self.gc.update(dog_show="first", dog_first_seconds=5)
        self.p._dog_number = lambda gc, key, d, lo, hi: 0.05 if key == "dog_first_seconds" else 1.0
        self.p._set_dog(programme=True)
        for _ in range(100):
            if not self.on():
                break
            time.sleep(0.02)
        self.assertFalse(self.on())

    def test_an_old_minute_does_not_touch_the_next_programme(self):
        self.gc["dog_show"] = "first"
        self.p._set_dog(programme=True)
        old = self.p._dog_gen
        self.p._set_dog(programme=True)
        self.p._dog_minute_over(old)
        self.assertTrue(self.on())

    def test_an_old_minute_does_not_bring_it_back_in_a_break(self):
        self.gc["dog_show"] = "first_faint"
        self.p._set_dog(programme=True)
        old = self.p._dog_gen
        self.p._set_dog()
        self.p._dog_minute_over(old)
        self.assertFalse(self.on())

    def test_set_back_to_always_during_the_minute(self):
        self.gc["dog_show"] = "first"
        self.p._set_dog(programme=True)
        self.gc["dog_show"] = "always"
        self.minute_over()
        self.assertTrue(self.on())

    # -- moving logos ------------------------------------------------------
    def test_a_moving_logo_fades_and_goes_and_stays_gone(self):
        self.gc.update(dog_image=self.image(frames=4), dog_show="first")
        self.p._set_dog(programme=True)
        time.sleep(0.1)
        self.assertTrue(self.on())
        self.minute_over()
        n = len(self.p.mpv.calls)
        time.sleep(0.1)
        self.assertEqual(len(self.p.mpv.calls), n)
        self.assertFalse(self.on())

    def test_a_moving_logo_goes_faint(self):
        self.gc.update(dog_image=self.image(frames=4), dog_show="first_faint", dog_faint_opacity=0.2)
        self.p._set_dog(programme=True)
        self.minute_over()
        time.sleep(0.1)
        self.assertAlmostEqual(self.strength(), 51, delta=2)


class Placed(unittest.TestCase):
    """Moved by hand from its corner."""
    setUp, image = Logo.setUp, Logo.image

    def at(self, **gc):
        self.gc.update(gc)
        return self.p._prepare_dog_frames(self.gc, 1920, 1080)[:4]

    def test_moved_up_and_across(self):
        x, y, w, h = self.at(dog_position="top-right")
        self.assertEqual(self.at(dog_shift_x=-0.05, dog_shift_y=-0.02), (x - 96, y - 22, w, h))
        self.assertEqual(self.at(dog_shift_x=0, dog_shift_y=0), (x, y, w, h))

    def test_stays_on_the_picture(self):
        for pos in ("top-left", "top-right", "bottom-left", "bottom-right"):
            for sx, sy in ((-1, -1), (1, 1), (9, -9)):
                x, y, w, h = self.at(dog_position=pos, dog_shift_x=sx, dog_shift_y=sy)
                self.assertEqual((x, y), (0 if sx < 0 else 1920 - w, 0 if sy < 0 else 1080 - h))

    def test_nonsense_moves_nothing(self):
        here = self.at()
        self.assertEqual(self.at(dog_shift_x="x", dog_shift_y=float("nan")), here)

    def test_moves_inside_a_narrow_picture(self):
        look = dict(self.p._dog_look(), curve=30)
        self.p._dog_look = lambda: look
        self.p._dog_picture = lambda sw, sh: (261, 21, 1398, 1059)
        x, y, w, h = self.at(dog_position="top-right", dog_shift_y=-1, dog_shift_x=1)
        self.assertGreaterEqual(x, 261)
        self.assertLessEqual(x + w, 261 + 1398)
        self.assertGreaterEqual(y, 21)


if __name__ == "__main__":
    unittest.main()
